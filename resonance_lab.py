#!/usr/bin/env python3
"""Resonance Lab — private voice pitch analyzer.

Usage:
    python3 resonance_lab.py                       launch the desktop app
    python3 resonance_lab.py --open clip.mp4       launch the app and analyse a file
    python3 resonance_lab.py --theme light         launch with the light theme for this session
    python3 resonance_lab.py web                   launch the local web interface (browser UI)
    python3 resonance_lab.py analyze FILE [...]    analyse headlessly (no window)

Audio is never played aloud and never leaves this device.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from rl_core import APP_NAME, APP_TAGLINE, __version__  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resonance-lab",
        description=f"{APP_NAME} {__version__} — {APP_TAGLINE}. Nothing is ever played aloud.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument(
        "--open", dest="open_file", metavar="FILE",
        help="launch the app and immediately analyse FILE",
    )
    parser.add_argument(
        "--theme", choices=("dark", "light"), default=None,
        help="theme for this session only (default: your saved preference, dark initially)",
    )

    sub = parser.add_subparsers(dest="command")
    an = sub.add_parser("analyze", help="analyse a file without opening the window")
    an.add_argument("file", help="audio or video file (ffmpeg reads almost anything)")
    an.add_argument("--theme", choices=("dark", "light"), dest="sub_theme", default=None,
                    help="PNG theme (default: saved preference)")
    an.add_argument("--out", metavar="DIR", default=None,
                    help="folder for the PNG/MP3 (default: saved output folder)")
    an.add_argument("--no-mp3", action="store_true", help="skip the automatic MP3 conversion")
    an.add_argument("--no-png", action="store_true", help="skip saving the PNG report")
    an.add_argument("--json", action="store_true", help="print the results as JSON")

    web = sub.add_parser("web", help="run the local web interface (pick a file in your browser)")
    web.add_argument("--port", type=int, default=8765,
                     help="port (default 8765; the next free port is used if busy)")
    web.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    web.add_argument("--out", metavar="DIR", default=None,
                     help="folder for the PNG/MP3 (default: saved output folder)")
    web.add_argument("--theme", choices=("dark", "light"), dest="sub_theme", default=None,
                     help="initial report theme (default: saved preference)")
    remote = web.add_mutually_exclusive_group()
    remote.add_argument("--remote", dest="remote_access", action="store_true", default=None,
                        help="allow access from your phone or other devices (LAN / Tailscale) "
                             "for this run; LAN is off by default")
    remote.add_argument("--local", dest="remote_access", action="store_false", default=None,
                        help="listen on 127.0.0.1 only (the default)")
    return parser


def cmd_web(args: argparse.Namespace) -> int:
    from rl_core.web import run_web

    return run_web(
        port=args.port,
        open_browser=not args.no_browser,
        theme_override=args.sub_theme or args.theme,
        output_dir=args.out,
        remote_access=args.remote_access,
    )


def cmd_analyze(args: argparse.Namespace) -> int:
    from rl_core.media import MediaError
    from rl_core.pipeline import analyze_file
    from rl_core.pitch import PitchError, ZONES
    from rl_core.settings import load_settings

    settings = load_settings()
    theme = args.sub_theme or args.theme or settings.get("theme", "dark")
    out_dir = Path(args.out).expanduser() if args.out else Path(settings["output_dir"]).expanduser()

    def progress(msg: str) -> None:
        print(f"  … {msg}", file=sys.stderr)

    try:
        report = analyze_file(
            args.file,
            output_dir=out_dir,
            theme=theme,
            make_mp3=not args.no_mp3,
            save_png=not args.no_png,
            progress=None if args.json else progress,
        )
    except (MediaError, PitchError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    r = report.result
    if args.json:
        data = {
            "source": str(report.source),
            "duration_s": round(r.duration, 3),
            "median_hz": round(r.median_f0, 2),
            "mean_hz": round(r.mean_f0, 2),
            "p10_hz": round(r.p10, 2),
            "p90_hz": round(r.p90, 2),
            "min_hz": round(r.min_f0, 2),
            "max_hz": round(r.max_f0, 2),
            "voice_range": r.zone_name,
            "zone_shares": {ZONES[i][0].lower(): round(r.zone_shares[i], 4) for i in range(3)},
            "voiced_seconds": round(r.voiced_seconds, 2),
            "voiced_ratio": round(r.voiced_ratio, 4),
            "warnings": list(r.warnings),
            "theme": report.theme,
            "png": str(report.png_path) if report.png_path else None,
            "mp3": str(report.mp3_path) if report.mp3_path else None,
            "converted_to_mp3": report.converted_to_mp3,
        }
        print(json.dumps(data, indent=2))
        return 0

    print(f"{APP_NAME} — {report.source.name}")
    print(f"  Duration         {r.duration:.1f} s  ({r.voiced_seconds:.1f} s voiced, {r.voiced_ratio * 100:.0f}%)")
    print(f"  Median pitch     {r.median_f0:.1f} Hz   ->  {r.zone_name} range")
    print(f"  Mean pitch       {r.mean_f0:.1f} Hz")
    print(f"  Typical spread   {r.p10:.1f} – {r.p90:.1f} Hz  (10th–90th percentile)")
    print(f"  Min / max        {r.min_f0:.1f} / {r.max_f0:.1f} Hz")
    print("  Time in range    " + "  ·  ".join(
        f"{ZONES[i][0]} {r.zone_shares[i] * 100:.0f}%" for i in range(3)))
    for note in r.warnings:
        print(f"  Note             {note}")
    if report.png_path:
        print(f"  PNG report       {report.png_path}")
    if report.converted_to_mp3 and report.mp3_path:
        print(f"  MP3 converted    {report.mp3_path}")
    elif report.source_was_mp3:
        print("  MP3              source is already MP3 — no conversion needed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "analyze":
        return cmd_analyze(args)
    if args.command == "web":
        return cmd_web(args)
    try:
        from rl_core.gui import run_gui
    except Exception as exc:  # pragma: no cover — depends on desktop environment
        print(f"error: could not start the graphical interface ({exc}).\n"
              f"Use 'python3 resonance_lab.py analyze FILE' for the command-line mode.", file=sys.stderr)
        return 1
    return run_gui(open_file=args.open_file, theme_override=args.theme)


if __name__ == "__main__":
    sys.exit(main())
