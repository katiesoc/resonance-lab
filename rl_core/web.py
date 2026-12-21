"""Local web interface for Resonance Lab.

A tiny single-purpose HTTP server serving ``webui/`` (HTML/CSS/JS) plus a
small JSON + upload API.  By default it binds to 127.0.0.1 only.  With
LAN access enabled it listens on 0.0.0.0 instead, accepts Host headers for
local-network / Tailscale addresses and also speaks HTTPS on the same port
using a self-signed certificate (browsers only allow microphone recording in
a secure context, i.e. localhost or HTTPS).

    POST /api/process?name=<file>&theme=dark|light   raw file bytes as body
    GET  /api/job/<id>                               job status + result stats
    GET  /api/job/<id>/report.png[?raw=1]            rendered report (raw adds grey overlay)
    GET  /api/job/<id>/audio.mp3                     converted MP3 (download)
    GET  /api/jobs                                   recent jobs
    GET  /api/settings                               {"theme": ..., "session_token": ...}
    POST /api/theme                                  {"theme": "dark"|"light"}
    POST /api/bye                                    {"token": ...}  (page closed)

Privacy: every output file this server produces (the PNG reports and the
MP3 copies in the output folder) is tracked and deleted when the server
stops.  Closing the browser tab sends /api/bye, which shuts the server down
and wipes those files automatically.  Audio is never played back.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import signal
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import APP_NAME, network, render
from . import settings as rl_settings
from .media import MediaError
from .pipeline import Report, SessionFiles, analyze_file
from .pitch import PitchError, ZONES
from .settings import BASE_DIR, DEFAULT_OUTPUT_DIR, load_settings, save_settings

WEBUI_DIR = Path(__file__).resolve().parent / "webui"
ASSETS_DIR = BASE_DIR / "assets"
DEFAULT_PORT = 8765
MAX_UPLOAD = 4 * 1024 ** 3          # 4 GiB safety limit
JOB_PATH_RE = re.compile(r"^/api/job/([0-9a-f]{8,32})(?:/(report\.png|audio\.mp3))?$")

STATIC_FILES = {
    "/": (WEBUI_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (WEBUI_DIR / "index.html", "text/html; charset=utf-8"),
    "/style.css": (WEBUI_DIR / "style.css", "text/css; charset=utf-8"),
    "/app.js": (WEBUI_DIR / "app.js", "text/javascript; charset=utf-8"),
}


@dataclass
class Job:
    id: str
    filename: str
    state: str = "working"          # working | done | error
    stage: str = "Preparing…"
    error: str | None = None
    report: Report | None = None
    upload_dir: Path | None = None
    rev: int = 0
    created: float = 0.0


def _tildify(path: Path | str) -> str:
    try:
        return "~/" + str(Path(path).expanduser().resolve().relative_to(Path.home()))
    except Exception:
        return str(path)


def _safe_name(raw: str) -> str:
    """Turn a client-supplied filename into a safe basename."""
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip().strip(".")
    if not name:
        return "recording"
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 12:
            name = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            name = name[:120]
    return name


def _ascii_fallback(name: str) -> str:
    out = name.encode("ascii", "ignore").decode("ascii").replace('"', "").replace("\\", "")
    return out.strip() or "download"


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


class ResonanceLabWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, *, output_dir: Path, theme: str,
                 remote_access: bool = False, ssl_context: ssl.SSLContext | None = None):
        super().__init__(addr, handler)
        self.output_dir = Path(output_dir)
        self.theme = theme if theme in ("dark", "light") else "dark"
        self.remote_access = bool(remote_access)
        # When set, HTTPS and plain HTTP are both accepted on the same port:
        # a connection starting with a TLS handshake byte is wrapped in TLS.
        self.ssl_context = ssl_context
        self.tls_enabled = ssl_context is not None
        self.jobs: "OrderedDict[str, Job]" = OrderedDict()
        self.lock = threading.Lock()
        self.max_jobs = 24
        # Output files created by this server run — deleted when it stops.
        self.session_files = SessionFiles()
        # Secret embedded in the page; lets the browser tell us it was closed
        # (path /api/bye) without other local processes being able to trigger it.
        self.session_token = secrets.token_hex(12)
        self._idle_timer: threading.Timer | None = None
        self.idle_shutdown_delay = 2.0

    def get_request(self):
        sock, addr = super().get_request()
        if self.ssl_context is None:
            return sock, addr
        try:
            sock.settimeout(10)
            first = sock.recv(1, socket.MSG_PEEK)
            if first == b"\x16":            # TLS handshake record
                tls_sock = self.ssl_context.wrap_socket(sock, server_side=True)
                tls_sock.settimeout(None)
                return tls_sock, addr
            sock.settimeout(None)
            return sock, addr
        except (OSError, ssl.SSLError):
            try:
                sock.close()
            except OSError:
                pass
            raise OSError("connection setup failed")

    def handle_error(self, request, client_address):
        # Browsers (especially phones) drop keep-alive connections abruptly;
        # that is normal and should not spray tracebacks into the terminal.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                            TimeoutError, ssl.SSLError)):
            return
        super().handle_error(request, client_address)

    # -- close-the-tab shutdown ------------------------------------------- #

    def cancel_idle_shutdown(self) -> None:
        timer, self._idle_timer = self._idle_timer, None
        if timer is not None:
            timer.cancel()

    def schedule_idle_shutdown(self) -> None:
        """Stop the server shortly unless another request arrives first.

        The page sends /api/bye when it is unloaded; a reload sends a fresh
        request immediately (which cancels this), while closing the tab or
        browser window leaves it to fire — the server exits and wipes outputs.
        """
        self.cancel_idle_shutdown()
        timer = threading.Timer(self.idle_shutdown_delay, self._fire_idle_shutdown)
        timer.daemon = True
        timer.name = "resonance-lab-idle-shutdown"
        self._idle_timer = timer
        timer.start()

    def _fire_idle_shutdown(self) -> None:
        if self._idle_timer is threading.current_thread():
            self._idle_timer = None
            self.shutdown()


# --------------------------------------------------------------------------- #
#  Background job
# --------------------------------------------------------------------------- #

def _set_stage(server: ResonanceLabWebServer, job: Job, message: str) -> None:
    with server.lock:
        job.stage = message


def _run_job(server: ResonanceLabWebServer, job: Job, theme: str) -> None:
    upload_dir = job.upload_dir
    try:
        src = upload_dir / "src" / job.filename
        report = analyze_file(
            src,
            output_dir=server.output_dir,
            theme=theme,
            progress=lambda msg: _set_stage(server, job, msg),
        )
        # An uploaded MP3 is its own "converted" file — keep a copy in the output folder.
        if report.mp3_path is not None and _is_within(report.mp3_path, upload_dir):
            dest = Path(server.output_dir) / f"{(Path(job.filename).stem.strip() or 'recording')}.mp3"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(report.mp3_path, dest)
            report.mp3_path = dest
            server.session_files.track(dest)
        # Whatever this job wrote to the output folder is wiped when the app stops.
        server.session_files.track_report(report)
        with server.lock:
            job.report = report
            job.state = "done"
            job.stage = "Done"
    except (MediaError, PitchError, OSError) as exc:
        with server.lock:
            job.state = "error"
            job.error = str(exc)
    except Exception as exc:  # noqa: BLE001 — surfaced to the user in the page
        with server.lock:
            job.state = "error"
            job.error = f"Unexpected error: {exc}"
    finally:
        if upload_dir is not None:
            shutil.rmtree(upload_dir, ignore_errors=True)


def _rerender_done_jobs(server: ResonanceLabWebServer) -> None:
    """Re-render saved reports of finished jobs after a theme change."""
    with server.lock:
        done = [
            j for j in server.jobs.values()
            if j.state == "done" and j.report is not None and j.report.png_path is not None
        ]
    for job in done:
        try:
            render.render_report_png(
                job.report.png_path, job.report.result,
                filename=job.filename, theme=server.theme,
                generated_at=job.report.generated_at,
            )
            with server.lock:
                job.report.theme = server.theme
                job.rev += 1
        except OSError:
            continue


def apply_theme(server: ResonanceLabWebServer, theme: str) -> None:
    """Change the server's report theme and re-render finished jobs."""
    server.theme = theme
    _rerender_done_jobs(server)


def stop_server(server: ResonanceLabWebServer, thread: threading.Thread | None = None,
                timeout: float = 3.0) -> int:
    """Stop the server, close its socket and wipe every output it generated.

    Returns the number of temporary output files deleted.
    """
    server.cancel_idle_shutdown()
    if thread is None or thread.is_alive():
        try:
            server.shutdown()
        except Exception:
            pass
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    try:
        server.server_close()
    except Exception:
        pass
    removed = server.session_files.purge()
    with server.lock:
        leftovers = [j.upload_dir for j in server.jobs.values() if j.upload_dir is not None]
    for d in leftovers:
        shutil.rmtree(d, ignore_errors=True)
    return removed


# --------------------------------------------------------------------------- #
#  HTTP handler
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ResonanceLab"
    server: ResonanceLabWebServer  # type: ignore[assignment]

    # -- plumbing ---------------------------------------------------------- #

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, val in (extra or {}).items():
            self.send_header(key, val)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("["):
            hostname = host[1:host.find("]")] if "]" in host else host
        else:
            hostname = host.split(":")[0]
        return network.host_allowed(hostname, self.server.remote_access)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 64 * 1024:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _job_to_json(self, job: Job) -> dict:
        with self.server.lock:
            data: dict = {
                "id": job.id, "filename": job.filename, "state": job.state,
                "stage": job.stage, "error": job.error, "rev": job.rev,
                "created": job.created, "result": None,
            }
            rep = job.report
            if job.state == "done" and rep is not None:
                r = rep.result
                data["result"] = {
                    "median_hz": round(r.median_f0, 2),
                    "mean_hz": round(r.mean_f0, 2),
                    "p10_hz": round(r.p10, 2),
                    "p90_hz": round(r.p90, 2),
                    "min_hz": round(r.min_f0, 2),
                    "max_hz": round(r.max_f0, 2),
                    "voice_range": r.zone_name,
                    "zone_index": r.zone,
                    "zone_shares": {ZONES[i][0].lower(): round(r.zone_shares[i], 4) for i in range(3)},
                    "duration_s": round(r.duration, 2),
                    "voiced_seconds": round(r.voiced_seconds, 2),
                    "voiced_ratio": round(r.voiced_ratio, 4),
                    "warnings": list(r.warnings),
                    "theme": rep.theme,
                    "converted_to_mp3": rep.converted_to_mp3,
                    "source_was_mp3": rep.source_was_mp3,
                    "png_url": f"/api/job/{job.id}/report.png" if rep.png_path else None,
                    "png_name": rep.png_path.name if rep.png_path else None,
                    "png_path": _tildify(rep.png_path) if rep.png_path else None,
                    "mp3_url": f"/api/job/{job.id}/audio.mp3" if rep.mp3_path else None,
                    "mp3_name": rep.mp3_path.name if rep.mp3_path else None,
                    "mp3_path": _tildify(rep.mp3_path) if rep.mp3_path else None,
                }
        return data

    # -- GET --------------------------------------------------------------- #

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "Forbidden host."})
        # any request means the page is still alive
        self.server.cancel_idle_shutdown()
        path = urlparse(self.path).path

        if path in STATIC_FILES:
            file_path, ctype = STATIC_FILES[path]
            try:
                body = file_path.read_bytes()
            except OSError:
                return self._send(500, b"Web interface files are missing.", "text/plain; charset=utf-8")
            return self._send(200, body, ctype)

        if path == "/icon.png" or path == "/favicon.ico":
            icon = ASSETS_DIR / "icon.png"
            if not icon.exists():
                try:
                    render.make_icon(icon)
                except Exception:
                    return self._json(404, {"error": "No icon."})
            try:
                return self._send(200, icon.read_bytes(), "image/png")
            except OSError:
                return self._json(404, {"error": "No icon."})

        if path == "/api/settings":
            return self._json(200, {"theme": self.server.theme,
                                    "output_dir": _tildify(self.server.output_dir),
                                    "remote_access": self.server.remote_access,
                                    "session_token": self.server.session_token})

        if path == "/api/jobs":
            with self.server.lock:
                jobs = list(self.server.jobs.values())
            out = []
            for j in reversed(jobs):
                item = {"id": j.id, "filename": j.filename, "state": j.state, "created": j.created}
                if j.state == "done" and j.report is not None:
                    item["result"] = {
                        "median_hz": round(j.report.result.median_f0, 2),
                        "voice_range": j.report.result.zone_name,
                        "zone_index": j.report.result.zone,
                    }
                out.append(item)
            return self._json(200, {"jobs": out})

        m = JOB_PATH_RE.match(path)
        if m:
            job_id, asset = m.group(1), m.group(2)
            with self.server.lock:
                job = self.server.jobs.get(job_id)
                rep = job.report if job is not None else None
                state = job.state if job is not None else None
            if job is None:
                return self._json(404, {"error": "Unknown job."})
            if asset is None:
                return self._json(200, self._job_to_json(job))
            if state != "done" or rep is None:
                return self._json(404, {"error": "Result is not ready."})
            if asset == "report.png":
                raw_view = parse_qs(urlparse(self.path).query).get("raw", ["0"])[0].lower()
                if raw_view in ("1", "true", "yes", "on"):
                    # Rendered in memory only: the on-disk export stays the
                    # cleaned report, and the raw view leaves no extra file.
                    try:
                        body = render.report_png_bytes(
                            rep.result, filename=job.filename, theme=rep.theme,
                            generated_at=rep.generated_at, show_raw=True,
                        )
                    except Exception:
                        return self._json(500, {"error": "Could not render the raw view."})
                    return self._send(200, body, "image/png")
                target = rep.png_path
                if target is None or not Path(target).exists():
                    return self._json(404, {"error": "Report image is no longer available."})
                return self._send_file(Path(target), "image/png")
            if asset == "audio.mp3":
                target = rep.mp3_path
                if target is None or not Path(target).exists():
                    return self._json(404, {"error": "MP3 is no longer available."})
                return self._send_file(Path(target), "audio/mpeg", download_name=Path(target).name)

        return self._json(404, {"error": "Not found."})

    def _send_file(self, path: Path, ctype: str, download_name: str | None = None) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            return self._json(404, {"error": "File is no longer available."})
        extra = {}
        if download_name:
            extra["Content-Disposition"] = (
                f'attachment; filename="{_ascii_fallback(download_name)}"; '
                f"filename*=UTF-8''{quote(download_name)}"
            )
        return self._send(200, body, ctype, extra)

    # -- POST -------------------------------------------------------------- #

    def do_POST(self):  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "Forbidden host."})
        parsed = urlparse(self.path)

        if parsed.path == "/api/bye":
            # Sent by navigator.sendBeacon when the page unloads (beacons cannot
            # carry custom headers, so this one route authenticates by token).
            body = self._read_json()
            token = body.get("token")
            if not isinstance(token, str) or not secrets.compare_digest(token, self.server.session_token):
                return self._json(403, {"error": "Bad session token."})
            if self.server.remote_access:
                # Other devices may be connected: closing one tab must not stop
                # the server.  LAN access is switched off in the desktop app
                # (or with Ctrl+C for the standalone server).
                return self._json(200, {"ok": True, "shutdown_in": None})
            self.server.schedule_idle_shutdown()
            return self._json(200, {"ok": True, "shutdown_in": self.server.idle_shutdown_delay})

        # Custom header required on every other POST: cross-site pages cannot send
        # it without a CORS preflight, which this server never grants.
        if self.headers.get("X-Resonance-Lab") != "1":
            return self._json(403, {"error": "Missing X-Resonance-Lab header."})
        self.server.cancel_idle_shutdown()

        if parsed.path == "/api/theme":
            body = self._read_json()
            theme = body.get("theme")
            if theme not in ("dark", "light"):
                return self._json(400, {"error": "theme must be 'dark' or 'light'."})
            settings = load_settings()
            settings["theme"] = theme      # only the theme is a saved preference
            save_settings(settings)
            apply_theme(self.server, theme)
            return self._json(200, {"theme": theme})

        if parsed.path == "/api/process":
            return self._handle_process(parse_qs(parsed.query))

        return self._json(404, {"error": "Not found."})

    def _handle_process(self, qs: dict) -> None:
        name = _safe_name(qs.get("name", ["recording"])[0])
        theme = qs.get("theme", [""])[0]
        if theme not in ("dark", "light"):
            theme = self.server.theme
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json(411, {"error": "Missing Content-Length."})
        if length > MAX_UPLOAD:
            return self._json(413, {"error": "That file is too large (limit 4 GB)."})

        upload_dir = Path(tempfile.mkdtemp(prefix="resonance-lab-web-"))
        src_dir = upload_dir / "src"
        src_dir.mkdir()
        src_path = src_dir / name
        try:
            with open(src_path, "wb") as fh:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
        except OSError as exc:
            shutil.rmtree(upload_dir, ignore_errors=True)
            return self._json(500, {"error": f"Could not store the upload: {exc}"})
        if remaining != 0:
            shutil.rmtree(upload_dir, ignore_errors=True)
            return self._json(400, {"error": "The upload was interrupted. Please try again."})

        job = Job(id=uuid.uuid4().hex[:16], filename=name, upload_dir=upload_dir, created=time.time())
        with self.server.lock:
            self.server.jobs[job.id] = job
            while len(self.server.jobs) > self.server.max_jobs:
                self.server.jobs.popitem(last=False)
            self.server.theme = theme
        threading.Thread(
            target=_run_job, args=(self.server, job, theme),
            daemon=True, name=f"resonance-lab-job-{job.id}",
        ).start()
        return self._json(200, {"id": job.id})


# --------------------------------------------------------------------------- #
#  Entry point
# --------------------------------------------------------------------------- #

def _remote_ssl_context() -> ssl.SSLContext | None:
    """TLS context backed by a self-signed cert, or None if unavailable."""
    try:
        paths = network.ensure_remote_cert(rl_settings.config_path().parent)
    except Exception:
        paths = None
    if not paths:
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(paths[0]), str(paths[1]))
        return ctx
    except (OSError, ssl.SSLError):
        return None


def make_server(port: int = DEFAULT_PORT, *, output_dir: str | Path | None = None,
                theme: str | None = None,
                remote_access: bool | None = None) -> ResonanceLabWebServer:
    """Create a bound server (tries the next 10 ports if ``port`` is taken).

    LAN access is OFF unless ``remote_access`` is explicitly True: the server
    then listens on all interfaces (LAN / Tailscale), otherwise only on
    127.0.0.1.  It is never restored from saved settings.
    """
    settings = load_settings()
    remote_access = bool(remote_access)
    theme = theme if theme in ("dark", "light") else settings.get("theme", "dark")
    out_dir = Path(output_dir).expanduser() if output_dir else Path(
        settings.get("output_dir", str(DEFAULT_OUTPUT_DIR))).expanduser()
    bind_host = "0.0.0.0" if remote_access else "127.0.0.1"
    ssl_context = _remote_ssl_context() if remote_access else None
    candidates = [port + i for i in range(11)] + [0]
    last_exc: OSError | None = None
    for candidate in candidates:
        try:
            return ResonanceLabWebServer((bind_host, candidate), Handler,
                                       output_dir=out_dir, theme=theme,
                                       remote_access=remote_access, ssl_context=ssl_context)
        except OSError as exc:
            last_exc = exc
            continue
    raise last_exc if last_exc else OSError("Could not bind a local port.")


def run_web(port: int = DEFAULT_PORT, *, open_browser: bool = True,
            theme_override: str | None = None, output_dir: str | None = None,
            remote_access: bool | None = None) -> int:
    try:
        server = make_server(port, output_dir=output_dir, theme=theme_override,
                             remote_access=remote_access)
    except OSError as exc:
        print(f"error: could not start the web interface ({exc})", flush=True)
        return 1
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"{APP_NAME} web interface: {url}")
    if server.remote_access:
        scheme = "https" if server.tls_enabled else "http"
        remote = network.local_urls(actual_port, scheme=scheme)
        print("LAN is ON — also reachable from other devices:", flush=True)
        if remote:
            for item in remote:
                print(f"  {item.label:<28} {item.url}")
        else:
            print("  (no local network address found — is Wi-Fi or Tailscale connected?)")
        print("Anyone on that network with the address can use this page while it runs.")
        if server.tls_enabled:
            print("On another device, accept the one-time certificate warning to allow mic recording.")
        else:
            print("Microphone recording on other devices needs HTTPS (openssl was not found).")
        print("Temporary outputs are deleted when you stop the server (Ctrl+C).", flush=True)
    else:
        print("Local only (127.0.0.1). Nothing is played aloud.")
        print("Temporary outputs are deleted when you close the browser tab or press Ctrl+C.",
              flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    def _stop(signum, _frame):
        # SIGTERM / SIGHUP (terminal closed): stop the loop from another thread
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _stop)
        except Exception:
            pass

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        removed = stop_server(server)
        note = f" ({removed} temporary output file(s) deleted)" if removed else ""
        print(f"Resonance Lab web interface stopped{note}.", flush=True)
    return 0
