"""Local-network helpers for Remote Access.

Finds this machine's reachable addresses (LAN, Tailscale, other interfaces),
labels them for display, decides which Host headers are acceptable, and
creates a self-signed certificate so browsers on other devices treat the page
as a secure context (needed for microphone recording).

Nothing here ever sends network traffic: only local interface queries and the
local ``ip`` / ``tailscale`` commands are used.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_LAN_V4 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_ULA_V6 = ipaddress.ip_network("fc00::/7")

_KIND_LABELS = {"lan": "Local network", "tailscale": "Tailscale", "network": "Network"}
_KIND_ORDER = {"lan": 0, "tailscale": 1, "network": 2}
_HOSTNAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")


@dataclass(frozen=True)
class LocalAddress:
    ip: str
    interface: str = ""
    kind: str = "network"          # lan | tailscale | network

    @property
    def label(self) -> str:
        base = _KIND_LABELS.get(self.kind, "Network")
        name = self.interface.strip()
        if name.lower().startswith("tailscale"):
            name = "tailscale"
        return f"{base} · {name}" if name else base


@dataclass(frozen=True)
class LocalURL:
    url: str
    ip: str
    interface: str
    kind: str
    label: str


def classify_address(ip: str, interface: str = "") -> str:
    """Label an address as ``lan``, ``tailscale`` or ``network``."""
    iface = (interface or "").lower()
    if iface.startswith("tailscale"):
        return "tailscale"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "network"
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in _CGNAT:
            return "tailscale"
        return "lan" if any(addr in net for net in _LAN_V4) else "network"
    if addr in _TAILSCALE_V6:
        return "tailscale"
    return "lan" if addr in _ULA_V6 else "network"


def _usable(ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return None
    return addr


def _from_ip_command() -> list[LocalAddress] | None:
    exe = shutil.which("ip")
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "-j", "addr", "show"], capture_output=True, timeout=3)
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "[]")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    out: list[LocalAddress] = []
    for link in data:
        if not isinstance(link, dict):
            continue
        ifname = str(link.get("ifname") or "")
        if not ifname or ifname == "lo":
            continue
        for info in link.get("addr_info") or []:
            if not isinstance(info, dict):
                continue
            if info.get("family") not in ("inet", "inet6"):
                continue
            if info.get("scope") in ("host", "link"):
                continue
            ip = str(info.get("local") or "")
            if _usable(ip) is None:
                continue
            out.append(LocalAddress(ip=ip, interface=ifname, kind=classify_address(ip, ifname)))
    return out


def _from_tailscale_cli() -> list[LocalAddress]:
    exe = shutil.which("tailscale")
    if not exe:
        return []
    out: list[LocalAddress] = []
    for flag in ("-4", "-6"):
        try:
            proc = subprocess.run([exe, "ip", flag], capture_output=True, timeout=2, text=True)
        except Exception:
            continue
        if proc.returncode != 0:
            continue
        for token in proc.stdout.split():
            if _usable(token) is None:
                continue
            out.append(LocalAddress(ip=token, interface="tailscale", kind="tailscale"))
    return out


def _fallback_addresses() -> list[LocalAddress]:
    """Used when the ``ip`` command is unavailable."""
    out: list[LocalAddress] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = str(info[4][0]).split("%")[0]
            if _usable(ip) is not None:
                out.append(LocalAddress(ip=ip, interface="", kind=classify_address(ip, "")))
    except OSError:
        pass
    # UDP connect picks the primary outbound address without sending any packet.
    for probe in ("192.168.0.1", "10.255.255.255", "8.8.8.8"):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((probe, 9))
            ip = sock.getsockname()[0]
        except OSError:
            continue
        finally:
            if sock is not None:
                sock.close()
        if _usable(ip) is not None:
            out.append(LocalAddress(ip=ip, interface="", kind=classify_address(ip, "")))
            break
    return out


def addresses() -> list[LocalAddress]:
    """All reachable non-loopback addresses of this machine, best first."""
    found = _from_ip_command()
    if found is None:
        found = _fallback_addresses()
    found = list(found) + _from_tailscale_cli()
    seen: set[str] = set()
    unique: list[LocalAddress] = []
    for item in found:
        addr = _usable(item.ip)
        if addr is None:
            continue
        key = addr.compressed
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=lambda item: (
        ipaddress.ip_address(item.ip).version,
        _KIND_ORDER.get(item.kind, 9),
        item.interface,
    ))
    return unique


def format_url(host: str, port: int, scheme: str = "http") -> str:
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}/"


def local_urls(port: int, scheme: str = "http") -> list[LocalURL]:
    """URLs other devices can use to reach a server bound on ``port``."""
    return [
        LocalURL(format_url(a.ip, port, scheme), a.ip, a.interface, a.kind, a.label)
        for a in addresses()
    ]


def host_allowed(hostname: str, remote_access: bool) -> bool:
    """Whether a ``Host`` header is acceptable.

    Localhost is always fine.  With Remote Access on, the request may also
    name any IP literal (LAN / Tailscale address), an mDNS ``.local`` name, a
    Tailscale MagicDNS ``.ts.net`` name, or this machine's own hostname.
    Arbitrary hostnames are refused, which keeps DNS-rebinding pages out.
    """
    host = (hostname or "").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if not remote_access:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host.endswith(".local") or host.endswith(".ts.net"):
        return True
    try:
        names = {
            socket.gethostname().lower().rstrip("."),
            socket.getfqdn().lower().rstrip("."),
        }
    except OSError:
        names = set()
    return host in names


# --------------------------------------------------------------------------- #
#  Self-signed certificate (for HTTPS / microphone access on other devices)
# --------------------------------------------------------------------------- #

def _cert_sans() -> list[str]:
    names = ["DNS:localhost", "IP:127.0.0.1", "IP:::1"]
    host = socket.gethostname().strip().lower().rstrip(".")
    fqdn = socket.getfqdn().strip().lower().rstrip(".")
    for name in (host, f"{host}.local", fqdn):
        entry = f"DNS:{name}"
        if name and _HOSTNAME_RE.match(name) and entry not in names:
            names.append(entry)
    for item in addresses():
        entry = f"IP:{item.ip}"
        if entry not in names:
            names.append(entry)
    return names


def ensure_remote_cert(cert_dir: Path | str) -> tuple[Path, Path] | None:
    """Return ``(cert, key)`` for a self-signed cert covering this machine.

    The certificate is generated with ``openssl`` into ``cert_dir`` and
    regenerated only when the set of local addresses changes.  Returns
    ``None`` when no certificate can be created (e.g. openssl is missing).
    """
    cert_dir = Path(cert_dir)
    cert = cert_dir / "remote-cert.pem"
    key = cert_dir / "remote-key.pem"
    meta_path = cert_dir / "remote-cert.json"

    sans = _cert_sans()
    signature = sorted(sans)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if cert.exists() and key.exists() and meta.get("names") == signature:
            return cert, key
    except (OSError, ValueError):
        pass

    openssl = shutil.which("openssl")
    if not openssl:
        return (cert, key) if cert.exists() and key.exists() else None

    try:
        cert_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    tmp_key = key.with_name(key.name + ".tmp")
    tmp_cert = cert.with_name(cert.name + ".tmp")
    cmd = [
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
        "-days", "825", "-subj", "/CN=Resonance Lab (self-signed)",
        "-addext", "subjectAltName=" + ",".join(sans),
        "-keyout", str(tmp_key), "-out", str(tmp_cert),
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if proc.returncode != 0 or not tmp_cert.exists() or not tmp_key.exists():
            raise OSError("openssl failed")
        try:
            os.chmod(tmp_key, 0o600)
        except OSError:
            pass
        tmp_key.replace(key)
        tmp_cert.replace(cert)
        meta_path.write_text(json.dumps({"names": signature}), encoding="utf-8")
        return cert, key
    except Exception:
        for tmp in (tmp_cert, tmp_key):
            try:
                tmp.unlink()
            except OSError:
                pass
        return (cert, key) if cert.exists() and key.exists() else None
