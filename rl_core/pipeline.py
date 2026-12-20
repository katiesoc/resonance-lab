"""End-to-end analysis pipeline shared by the desktop app, web UI and CLI.

    probe -> decode (ffmpeg pipe) -> YIN pitch analysis
          -> automatic MP3 conversion (unless already MP3)
          -> PNG report

Audio is never played back anywhere in this module.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import media
from .media import MediaError
from .pitch import SR, PitchResult, analyze_pitch
from .render import render_report_png
from .settings import DEFAULT_OUTPUT_DIR

ProgressFn = Optional[Callable[[str], None]]


@dataclass
class Report:
    source: Path
    result: PitchResult
    png_path: Path | None
    mp3_path: Path | None
    converted_to_mp3: bool
    source_was_mp3: bool
    theme: str
    generated_at: datetime


class SessionFiles:
    """Output files created by a running app session, wiped when the app closes.

    Only files the app generated itself are tracked: the rendered PNG report,
    an MP3 produced by conversion, and (for the web UI) the MP3 copy of an
    uploaded MP3.  A user's own source file is never tracked, and copies the
    user explicitly downloads or saves elsewhere are theirs to keep.
    """

    def __init__(self) -> None:
        self._files: set[Path] = set()
        self._lock = threading.Lock()

    def track(self, path: str | Path | None) -> None:
        if path is None:
            return
        with self._lock:
            self._files.add(Path(path))

    def track_report(self, report: "Report") -> None:
        """Track the auto-generated outputs of ``report``."""
        self.track(report.png_path)
        if report.converted_to_mp3:
            self.track(report.mp3_path)

    def untrack(self, path: str | Path | None) -> None:
        """Stop tracking ``path`` (e.g. the user explicitly saved a copy there)."""
        if path is None:
            return
        with self._lock:
            self._files.discard(Path(path))

    def files(self) -> list[Path]:
        with self._lock:
            return sorted(self._files)

    def purge(self) -> int:
        """Delete every tracked file that still exists; return the count removed."""
        with self._lock:
            files = list(self._files)
            self._files.clear()
        removed = 0
        for path in files:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed


def _emit(progress: ProgressFn, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:
            pass


def analyze_file(
    src: str | Path,
    *,
    output_dir: str | Path | None = None,
    theme: str = "dark",
    make_mp3: bool = True,
    save_png: bool = True,
    progress: ProgressFn = None,
    generated_at: datetime | None = None,
) -> Report:
    """Analyse ``src`` completely on-device and return a :class:`Report`."""
    src = Path(src).expanduser()
    if not src.exists():
        raise MediaError("That file doesn't exist anymore.")
    if src.is_dir():
        raise MediaError("Please choose a file, not a folder.")

    out_dir = Path(output_dir).expanduser() if output_dir else DEFAULT_OUTPUT_DIR
    theme = theme if theme in ("dark", "light") else "dark"
    generated_at = generated_at or datetime.now()

    _emit(progress, "Reading file…")
    info = media.probe(src)
    if not info.has_audio:
        raise MediaError("This file has no audio track. Choose a voice or audio file.")

    _emit(progress, "Decoding audio…")
    samples = media.decode_mono(src, SR)

    _emit(progress, "Analysing pitch…")
    result = analyze_pitch(samples, SR)

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = src.stem.strip() or "recording"

    # --- automatic MP3 conversion ---------------------------------------- #
    mp3_path: Path | None = None
    converted = False
    source_was_mp3 = media.is_mp3(src)
    if make_mp3:
        if source_was_mp3:
            mp3_path = src
        else:
            dest = out_dir / f"{stem}.mp3"
            if dest.resolve() != src.resolve():
                _emit(progress, "Converting to MP3…")
                media.convert_to_mp3(src, dest)
            mp3_path = dest
            converted = dest.resolve() != src.resolve()

    # --- PNG report ------------------------------------------------------- #
    png_path: Path | None = None
    if save_png:
        _emit(progress, "Rendering graph…")
        png_path = out_dir / f"{stem}_pitch.png"
        render_report_png(
            png_path, result,
            filename=src.name, theme=theme, generated_at=generated_at,
        )

    _emit(progress, "Done")
    return Report(
        source=src,
        result=result,
        png_path=png_path,
        mp3_path=mp3_path,
        converted_to_mp3=converted,
        source_was_mp3=source_was_mp3,
        theme=theme,
        generated_at=generated_at,
    )
