"""ffmpeg / ffprobe helpers: probing, decoding and automatic MP3 conversion.

Nothing here ever plays audio — ffmpeg is only used to read, decode and
write files.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

# Extensions offered in the file picker (ffmpeg itself accepts far more).
AUDIO_EXTENSIONS = (
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac",
    ".wma", ".aiff", ".aif", ".amr", ".mka",
)
VIDEO_EXTENSIONS = (
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".flv", ".wmv",
    ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".ogv",
)
SUPPORTED_EXTENSIONS = AUDIO_EXTENSIONS + VIDEO_EXTENSIONS


class MediaError(RuntimeError):
    """A user-presentable problem while reading or converting a file."""


@dataclass
class MediaInfo:
    duration: float
    has_audio: bool
    has_video: bool
    audio_codec: str | None
    container: str | None
    sample_rate: int | None
    channels: int | None


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise MediaError(
            f"{name} was not found on this system. Install ffmpeg to analyse files."
        )
    return path


def _stderr_tail(raw: bytes, lines: int = 3) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return "unknown error"
    return " | ".join(text.splitlines()[-lines:])


def probe(path: Path | str) -> MediaInfo:
    """Return basic information about a media file via ffprobe."""
    path = Path(path)
    cmd = [
        _tool("ffprobe"), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise MediaError(
            "Could not read this file — it may be damaged or not an audio/video file."
        )
    try:
        data = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError as exc:
        raise MediaError("Could not read this file's media information.") from exc

    streams = data.get("streams", [])
    fmt = data.get("format", {})
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video_streams = [
        s for s in streams
        if s.get("codec_type") == "video"
        and not s.get("disposition", {}).get("attached_pic", 0)
    ]

    duration = 0.0
    for candidate in [fmt.get("duration")] + [s.get("duration") for s in streams]:
        try:
            val = float(candidate)
        except (TypeError, ValueError):
            continue
        if val > duration:
            duration = val

    audio = audio_streams[0] if audio_streams else {}
    return MediaInfo(
        duration=duration,
        has_audio=bool(audio_streams),
        has_video=bool(video_streams),
        audio_codec=audio.get("codec_name"),
        container=fmt.get("format_name"),
        sample_rate=int(audio["sample_rate"]) if audio.get("sample_rate") else None,
        channels=int(audio["channels"]) if audio.get("channels") else None,
    )


def decode_mono(path: Path | str, sr: int = 16000) -> np.ndarray:
    """Decode the first audio stream to mono float64 at ``sr`` Hz.

    ffmpeg writes raw samples to stdout, so no temporary files are created.
    """
    cmd = [
        _tool("ffmpeg"), "-v", "error", "-nostdin", "-i", str(path),
        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(sr),
        "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout:
        msg = _stderr_tail(proc.stderr)
        if "matches no streams" in msg.lower() or "does not contain any stream" in msg.lower():
            raise MediaError("This file has no audio track to analyse.")
        raise MediaError(f"Could not decode the audio in this file ({msg}).")
    samples = np.frombuffer(proc.stdout, dtype="<f4").astype(np.float64)
    if not np.all(np.isfinite(samples)):
        samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    return samples


def is_mp3(path: Path | str) -> bool:
    return Path(path).suffix.lower() == ".mp3"


def convert_to_mp3(src: Path | str, dest: Path | str) -> Path:
    """Convert any audio/video file to MP3 (192 kbps) — video tracks are dropped."""
    src = Path(src)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _tool("ffmpeg"), "-v", "error", "-nostdin", "-y", "-i", str(src),
        "-vn", "-map", "0:a:0", "-map_metadata", "0",
        "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3",
        str(dest),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise MediaError(f"Could not convert this file to MP3 ({_stderr_tail(proc.stderr)}).")
    return dest
