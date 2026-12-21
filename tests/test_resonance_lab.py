"""Tests for Resonance Lab core: pitch tracking, media conversion, rendering, CLI.

Run with:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.client
import json
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cairo  # noqa: E402

from rl_core import media, network, pipeline, pitch, render, settings, web  # noqa: E402
from rl_core.pipeline import analyze_file  # noqa: E402

SR = pitch.SR
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


# --------------------------------------------------------------------------- #
#  Synthetic voice helpers (no real recordings are ever used)
# --------------------------------------------------------------------------- #

def synth_voice(f0: float | np.ndarray, dur: float, sr: int = 16000,
                noise: float = 0.012, seed: int = 0) -> np.ndarray:
    """Harmonic voice-like signal with optional noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(dur * sr)) / sr
    f0_arr = np.full(t.size, float(f0)) if np.isscalar(f0) else np.asarray(f0, dtype=float)
    phase = 2 * np.pi * np.cumsum(f0_arr) / sr
    x = np.zeros_like(t)
    for k in range(1, 16):
        if k * f0_arr.max() > sr / 2 - 500:
            break
        x += (1.0 / k ** 1.25) * np.sin(k * phase + 0.3 * k)
    x *= 0.25
    x += noise * rng.standard_normal(t.size)
    return x


def synth_voice_with_octave_bursts(f0: float = 166.0, dur: float = 10.0,
                                   every: float = 0.9, burst: float = 0.07,
                                   sr: int = 16000, seed: int = 7) -> np.ndarray:
    """Voice-like harmonics with brief sub-harmonic bursts (octave errors)."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(dur * sr)) / sr
    f_curve = f0 + 3.0 * np.sin(2 * np.pi * 0.17 * t)
    phase = 2 * np.pi * np.cumsum(f_curve) / sr
    x = np.zeros_like(t)
    for k in range(1, 16):
        if k * f_curve.max() > sr / 2 - 500:
            break
        x += (1.0 / k ** 1.2) * np.sin(k * phase + 0.25 * k)
    x *= 0.22
    sub = np.zeros_like(t)
    for start in np.arange(0.8, dur - 0.5, every):
        a = (t >= start) & (t < start + burst)
        w = np.clip((t - start) / 0.005, 0, 1) * np.clip((start + burst - t) / 0.005, 0, 1)
        sub += a * w * np.sin(0.5 * phase)
    x = x + 0.85 * 0.22 * sub
    x += 0.008 * rng.standard_normal(t.size)
    return x


def track_stats(f0: np.ndarray) -> dict:
    """Summary numbers for a synthetic pitch track (NaN = unvoiced)."""
    v = f0[~np.isnan(f0)]
    z = np.where(v < pitch.ZONE_EDGES[0], 0, np.where(v < pitch.ZONE_EDGES[1], 1, 2))
    return {
        "frames": int(v.size),
        "min": float(v.min()),
        "p10": float(np.percentile(v, 10)),
        "p90": float(np.percentile(v, 90)),
        "masculine_pct": float(np.mean(z == 0) * 100.0),
    }


def contour_track(frames: int = 1500) -> np.ndarray:
    """15 s smooth 170-260 Hz contour (10 ms frames) with three gaps."""
    phase = np.linspace(0.0, 2.0 * np.pi, frames)
    f0 = 215.0 - 45.0 * np.cos(phase)
    for start, stop in ((300, 330), (700, 760), (1100, 1130)):
        f0[start:stop] = np.nan
    return f0


def write_wav(path: Path, x: np.ndarray, sr: int = 16000) -> Path:
    pcm = (np.clip(x, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


# --------------------------------------------------------------------------- #
#  Pitch tracking
# --------------------------------------------------------------------------- #

class PitchTests(unittest.TestCase):
    def test_steady_tones_across_range(self):
        expected = {80.0: "Masculine", 110.0: "Masculine", 150.0: "Masculine",
                    170.0: "Androgynous", 220.0: "Feminine", 300.0: "Feminine",
                    390.0: "Feminine"}
        for f, zone in expected.items():
            with self.subTest(f0=f):
                r = pitch.analyze_pitch(synth_voice(f, 1.5, seed=int(f)))
                self.assertAlmostEqual(r.median_f0, f, delta=max(0.5, f * 0.01))
                self.assertEqual(r.zone_name, zone)
                self.assertGreater(r.voiced_ratio, 0.85)

    def test_search_range_is_75_to_400(self):
        self.assertEqual((pitch.F0_MIN, pitch.F0_MAX), (75.0, 400.0))
        x = pitch._prefilter(synth_voice(65.0, 1.0, seed=65), SR)
        _t, raw, _a, _r = pitch.yin_track(x, SR)
        finite = raw[~np.isnan(raw)]
        if finite.size:
            self.assertGreaterEqual(float(finite.min()), 75.0)
            self.assertLessEqual(float(finite.max()), 400.0)
        with self.assertRaises(pitch.PitchError):
            pitch.analyze_pitch(synth_voice(65.0, 1.0, seed=65))

    def test_clean_track_drops_octave_glitches_but_keeps_real_low_notes(self):
        # 7-frame (70 ms) plunge to half the pitch is an octave error
        f = np.full(100, 165.0)
        f[45:52] = 82.5
        clean = pitch.clean_track(f, np.full(100, 0.02))
        self.assertFalse(np.any(clean[~np.isnan(clean)] < 140.0))
        self.assertTrue(np.all(np.isnan(clean[45:52])))
        self.assertGreater(np.sum(~np.isnan(clean)), 85)

        # a genuine low note held for 500 ms surrounded by higher speech stays
        f = np.concatenate([np.full(40, 165.0), np.full(50, 88.0), np.full(40, 165.0)])
        clean = pitch.clean_track(f, np.zeros(f.size))
        self.assertEqual(int(np.sum(clean[~np.isnan(clean)] < 120.0)), 50)
        self.assertAlmostEqual(float(np.median(clean[40:90])), 88.0, places=3)

        # 35% rule: 32% off is kept, 36% off is dropped
        f = np.full(60, 170.0)
        f[20] = 170.0 * 0.68
        f[40] = 170.0 * 0.64
        clean = pitch.clean_track(f, np.zeros(60))
        self.assertFalse(np.isnan(clean[20]))
        self.assertTrue(np.isnan(clean[40]))

    def test_clean_track_drops_low_confidence_frames(self):
        f = np.full(40, 170.0)
        aper = np.full(40, 0.05)
        aper[10:16] = pitch.CLEAN_MAX_APERIODICITY + 0.02
        clean = pitch.clean_track(f, aper)
        self.assertTrue(np.all(np.isnan(clean[10:16])))
        self.assertTrue(np.all(~np.isnan(clean[:10])))
        self.assertTrue(np.all(~np.isnan(clean[16:])))

    def test_glitchy_track_statistics_use_cleaned_frames(self):
        x = synth_voice_with_octave_bursts(f0=166.0, dur=10.0)
        r = pitch.analyze_pitch(x)
        # the raw tracker really does produce sub-harmonic readings ...
        raw = r.raw_f0[~np.isnan(r.raw_f0)]
        self.assertGreater(int(np.sum(raw < 130.0)), 20)
        # ... but none of them reach the cleaned track or the statistics
        self.assertGreater(float(r.min_f0), 150.0)
        self.assertAlmostEqual(r.median_f0, 166.0, delta=2.0)
        self.assertGreater(r.p10, 150.0)
        self.assertAlmostEqual(r.mean_f0, 166.0, delta=2.0)
        self.assertEqual(r.zone_shares[0], 0.0)
        self.assertLess(r.voiced_seconds, 10.0)
        self.assertAlmostEqual(r.voiced_seconds, float(np.sum(~np.isnan(r.f0))) * 0.01, places=6)

    def test_low_real_voice_above_75_is_kept(self):
        r = pitch.analyze_pitch(synth_voice(82.0, 2.0, seed=82))
        self.assertAlmostEqual(r.median_f0, 82.0, delta=1.0)
        self.assertGreaterEqual(r.min_f0, 75.0)
        self.assertEqual(r.zone_name, "Masculine")

    def test_short_sample_and_low_voiced_share_warnings(self):
        short = pitch.analyze_pitch(synth_voice(200.0, 2.0, seed=12))
        self.assertEqual(short.warnings, (pitch.SHORT_SAMPLE_NOTE,))
        self.assertEqual(short.warning_text, pitch.SHORT_SAMPLE_NOTE)
        self.assertIn("short sample: results may vary. try a clip with 20+ seconds of speaking.",
                      short.warnings)

        mostly_empty = pitch.analyze_pitch(np.concatenate([
            np.zeros(int(6.0 * SR)), synth_voice(170.0, 1.2, seed=13), np.zeros(int(1.0 * SR)),
        ]))
        self.assertEqual(mostly_empty.warnings,
                         (pitch.SHORT_SAMPLE_NOTE, pitch.LOW_VOICED_SHARE_NOTE))
        self.assertEqual(mostly_empty.warning_text,
                         pitch.SHORT_SAMPLE_NOTE + "\n" + pitch.LOW_VOICED_SHARE_NOTE)
        self.assertIn("most of this clip had no detectable voice.", mostly_empty.warnings[1])

        long_enough = pitch.analyze_pitch(synth_voice(180.0, 22.0, seed=14))
        self.assertEqual(long_enough.warnings, ())
        self.assertEqual(long_enough.warning_text, "")

    def test_very_short_clip_does_not_crash(self):
        r = pitch.analyze_pitch(synth_voice(210.0, 0.8, seed=15))
        self.assertAlmostEqual(r.median_f0, 210.0, delta=3.0)
        self.assertLess(r.duration, 2.0)
        self.assertLess(r.voiced_seconds, 5.0)
        self.assertEqual(r.warnings, (pitch.SHORT_SAMPLE_NOTE,))
        self.assertEqual(r.warning_text, pitch.SHORT_SAMPLE_NOTE)
        # a short voiced synthetic track survives cleanup intact, while a clip
        # with no voiced frames cleans to all-NaN without crashing
        short_track = np.full(120, 205.0)
        self.assertEqual(int(np.sum(~np.isnan(pitch.clean_track(short_track)))), 120)
        self.assertTrue(np.all(np.isnan(pitch.clean_track(np.full(1500, np.nan)))))
        with self.assertRaises(pitch.PitchError) as ctx:
            pitch.analyze_pitch(np.zeros(int(0.5 * SR)))
        self.assertIn("No voiced speech was detected", str(ctx.exception))

    def test_synthetic_contour_spikes_removed_and_stats_updated(self):
        raw = contour_track()
        self.assertEqual(raw.size, 1500)            # ~15 s at 10 ms per frame
        gaps = ((300, 330), (700, 760), (1100, 1130))
        for pos, hz in ((150, 80.0), (500, 85.0), (900, 90.0)):
            raw[pos] = hz
        clean = pitch.clean_track(raw)

        # the three single-frame spikes are gone, gaps stay gaps
        self.assertTrue(np.all(np.isnan(clean[[150, 500, 900]])))
        for start, stop in gaps:
            self.assertTrue(np.all(np.isnan(clean[start:stop])))
        self.assertFalse(np.any(clean[~np.isnan(clean)] < 160.0))
        raw_voiced = int(np.sum(~np.isnan(raw)))
        clean_voiced = int(np.sum(~np.isnan(clean)))
        self.assertEqual(raw_voiced - clean_voiced, 3)
        self.assertEqual(raw_voiced, 1500 - sum(b - a for a, b in gaps))

        before, after = track_stats(raw), track_stats(clean)
        self.assertEqual(before["min"], 80.0)
        self.assertGreaterEqual(after["min"], 169.0)
        self.assertLess(after["min"], 172.0)
        self.assertGreater(after["p10"], before["p10"])
        self.assertGreater(before["masculine_pct"], 0.0)
        self.assertEqual(after["masculine_pct"], 0.0)

    def test_synthetic_contour_keeps_half_second_low_stretch(self):
        raw = contour_track()
        raw[100:150] = 120.0                        # 0.5 s steady low stretch
        clean = pitch.clean_track(raw)
        low = clean[100:150]
        self.assertTrue(np.all(~np.isnan(low)))
        self.assertAlmostEqual(float(np.median(low)), 120.0, delta=0.5)
        track_median = float(np.median(clean[~np.isnan(clean)]))
        self.assertGreater(abs(120.0 - track_median) / track_median, 0.35)
        # no other low frames were dropped or created around the stretch
        self.assertEqual(int(np.sum(clean[~np.isnan(clean)] < 150.0)), 50)

    def test_short_segments_and_short_outlier_segments_are_dropped(self):
        nan = np.nan
        # 50 ms (5 frames) short segment is dropped; 60 ms (6 frames) is kept
        f = np.concatenate([
            np.full(10, nan), np.full(5, 200.0), np.full(10, nan),
            np.full(6, 200.0), np.full(10, nan), np.full(80, 200.0),
        ])
        clean = pitch.clean_track(f)
        self.assertTrue(np.all(np.isnan(clean[:25])))
        self.assertTrue(np.all(~np.isnan(clean[25:31])))
        self.assertTrue(np.all(~np.isnan(clean[41:121])))

        # segments under 300 ms far from the track median are dropped;
        # a 300 ms segment (30 frames) and a 500 ms low stretch are kept
        parts = [np.full(80, 215.0)]
        for length in (12, 29, 30, 50):
            parts += [np.full(10, nan), np.full(length, 100.0)]
        parts += [np.full(10, nan), np.full(80, 215.0)]
        f = np.concatenate(parts)
        clean = pitch.clean_track(f)
        idx = 80
        for length in (12, 29, 30, 50):
            idx += 10
            seg = clean[idx:idx + length]
            if length < 30:
                self.assertTrue(np.all(np.isnan(seg)), length)
            else:
                self.assertTrue(np.all(~np.isnan(seg)), length)
                self.assertAlmostEqual(float(np.median(seg)), 100.0, delta=0.5)
            idx += length

    def test_noise_only_clip_raises_clear_error(self):
        rng = np.random.default_rng(16)
        with self.assertRaises(pitch.PitchError) as ctx:
            pitch.analyze_pitch(0.05 * rng.standard_normal(int(1.5 * SR)))
        self.assertIn("No voiced speech", str(ctx.exception))

    def test_vibrato_track_follows_contour(self):
        sr = SR
        t = np.arange(int(2.0 * sr)) / sr
        f_curve = 215 + 6 * np.sin(2 * np.pi * 5.5 * t)
        r = pitch.analyze_pitch(synth_voice(f_curve, 2.0, sr=sr, seed=1))
        self.assertAlmostEqual(r.median_f0, 215.0, delta=2.0)
        self.assertAlmostEqual(r.p10, 209.5, delta=2.5)
        self.assertAlmostEqual(r.p90, 220.5, delta=2.5)

    def test_silence_and_noise_are_unvoiced(self):
        sr = SR
        rng = np.random.default_rng(2)
        silence = np.zeros(int(0.6 * sr))
        noise = 0.05 * rng.standard_normal(int(0.6 * sr))
        voiced = synth_voice(170.0, 1.5, seed=3)
        r = pitch.analyze_pitch(np.concatenate([silence, noise, voiced, silence]))
        self.assertAlmostEqual(r.median_f0, 170.0, delta=1.5)
        self.assertEqual(r.zone_name, "Androgynous")
        # only the 1.5 s voiced section (with short fade margins) counts as voiced
        self.assertGreater(r.voiced_seconds, 1.2)
        self.assertLess(r.voiced_seconds, 1.65)
        self.assertLess(r.voiced_ratio, 0.65)
        # no voiced frames inside the pure silence
        self.assertTrue(np.all(np.isnan(r.f0[r.times < 0.55])))

    def test_weak_fundamental_not_octave_up(self):
        sr = SR
        t = np.arange(3 * sr) / sr
        ph = 2 * np.pi * 120 * t
        x = (0.1 * np.sin(ph) + 0.5 * np.sin(2 * ph + 0.4) + 0.35 * np.sin(3 * ph + 1.1)
             + 0.2 * np.sin(4 * ph) + 0.015 * np.random.default_rng(9).standard_normal(t.size))
        r = pitch.analyze_pitch(x)
        self.assertAlmostEqual(r.median_f0, 120.0, delta=2.0)

    def test_glide_crosses_zones(self):
        sr = SR
        t = np.arange(int(3.0 * sr)) / sr
        f_curve = np.interp(t, [0, 1.5, 3.0], [130, 130, 240])
        r = pitch.analyze_pitch(synth_voice(f_curve, 3.0, seed=4))
        self.assertAlmostEqual(sum(r.zone_shares), 1.0, places=6)
        self.assertGreater(r.zone_shares[0], 0.4)   # starts masculine
        self.assertGreater(r.zone_shares[2], 0.2)   # ends feminine
        self.assertLess(r.p10, 145)
        self.assertGreater(r.p90, 210)

    def test_stats_consistency(self):
        r = pitch.analyze_pitch(synth_voice(185.0, 2.0, seed=5))
        v = r.voiced_f0
        self.assertEqual(v.size, int(np.sum(~np.isnan(r.f0))))
        self.assertAlmostEqual(r.median_f0, float(np.median(v)), places=6)
        self.assertLessEqual(r.min_f0, r.p10)
        self.assertLessEqual(r.p10, r.median_f0)
        self.assertLessEqual(r.median_f0, r.p90)
        self.assertLessEqual(r.p90, r.max_f0)
        self.assertLessEqual(r.voiced_seconds, r.duration)
        self.assertEqual(len(r.times), r.f0.size)
        self.assertAlmostEqual(sum(r.zone_shares), 1.0, places=6)

    def test_no_voiced_speech_raises(self):
        with self.assertRaises(pitch.PitchError):
            pitch.analyze_pitch(np.zeros(SR))
        with self.assertRaises(pitch.PitchError):
            pitch.analyze_pitch(np.zeros(0))

    def test_stereo_is_downmixed_by_decoder_not_here(self):
        # analyze_pitch works on any 1-D signal; a 2-D array must raise cleanly
        with self.assertRaises(Exception):
            pitch.analyze_pitch(np.zeros((2, 1600)))


# --------------------------------------------------------------------------- #
#  Media handling
# --------------------------------------------------------------------------- #

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="resonance-lab-test-")
        cls.dir = Path(cls.tmp.name)
        sr = 44100
        t = np.arange(int(4.0 * sr)) / sr
        f = 205 + 8 * np.sin(2 * np.pi * 3 * t)
        cls.wav = write_wav(cls.dir / "voice_femme.wav", synth_voice(f, 4.0, sr=sr, seed=11), sr)
        # MP4 with a video track + AAC audio (like a phone recording)
        cls.mp4 = cls.dir / "clip.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y",
             "-f", "lavfi", "-i", "color=c=0x203040:s=160x120:r=15:d=4",
             "-i", str(cls.wav), "-shortest",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
             str(cls.mp4)],
            check=True,
        )
        # MP3 version
        cls.mp3 = cls.dir / "voice_femme.mp3"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(cls.wav),
             "-c:a", "libmp3lame", "-b:a", "128k", str(cls.mp3)],
            check=True,
        )
        # Video with no audio track
        cls.silent_mp4 = cls.dir / "silent.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
             "-i", "color=c=black:s=64x64:r=10:d=1", "-c:v", "libx264",
             str(cls.silent_mp4)],
            check=True,
        )
        cls.junk = cls.dir / "not_media.txt"
        cls.junk.write_text("this is not a media file")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_probe_mp4(self):
        info = media.probe(self.mp4)
        self.assertTrue(info.has_audio)
        self.assertTrue(info.has_video)
        self.assertAlmostEqual(info.duration, 4.0, delta=0.25)
        self.assertEqual(info.audio_codec, "aac")

    def test_probe_mp3_ignores_cover_art(self):
        info = media.probe(self.mp3)
        self.assertTrue(info.has_audio)
        self.assertFalse(info.has_video)

    def test_decode_length(self):
        x = media.decode_mono(self.mp4)
        self.assertEqual(x.dtype, np.float64)
        self.assertAlmostEqual(x.size / SR, 4.0, delta=0.15)
        self.assertLess(np.max(np.abs(x)), 1.5)

    def test_mp4_to_mp3_conversion(self):
        dest = self.dir / "converted" / "clip.mp3"
        media.convert_to_mp3(self.mp4, dest)
        self.assertTrue(dest.exists())
        info = media.probe(dest)
        self.assertTrue(info.has_audio)
        self.assertFalse(info.has_video)               # video track stripped
        self.assertIn("mp3", (info.container or ""))
        self.assertAlmostEqual(info.duration, 4.0, delta=0.25)
        # decoded copy has the same length as the source
        a = media.decode_mono(self.mp4)
        b = media.decode_mono(dest)
        self.assertAlmostEqual(a.size / SR, b.size / SR, delta=0.1)

    def test_silent_video_has_no_audio(self):
        info = media.probe(self.silent_mp4)
        self.assertFalse(info.has_audio)
        self.assertTrue(info.has_video)
        with self.assertRaises(media.MediaError):
            media.decode_mono(self.silent_mp4)

    def test_junk_file_raises_media_error(self):
        with self.assertRaises(media.MediaError):
            media.probe(self.junk)


# --------------------------------------------------------------------------- #
#  Rendering
# --------------------------------------------------------------------------- #

class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="resonance-lab-render-")
        cls.dir = Path(cls.tmp.name)
        t = np.arange(int(3.0 * SR)) / SR
        f = np.interp(t, [0, 1.5, 3.0], [135, 170, 235])
        cls.result = pitch.analyze_pitch(synth_voice(f, 3.0, seed=21))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def _bg_pixel(path: Path) -> tuple[int, int, int]:
        surface = cairo.ImageSurface.create_from_png(str(path))
        data = surface.get_data()
        b, g, r, _a = data[0:4]            # ARGB32 is B,G,R,A on little-endian
        return r, g, b

    def test_png_created_dark_and_light(self):
        for theme, expected_bg in (("dark", (0x00, 0x00, 0x00)), ("light", (0xee, 0xf1, 0xf8))):
            with self.subTest(theme=theme):
                out = self.dir / f"report_{theme}.png"
                render.render_report_png(out, self.result, filename="voice_clip.mp4", theme=theme)
                self.assertTrue(out.exists())
                self.assertEqual(out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
                surface = cairo.ImageSurface.create_from_png(str(out))
                self.assertEqual((surface.get_width(), surface.get_height()), (1600, 1000))
                self.assertEqual(self._bg_pixel(out), expected_bg)

    def test_long_track_decimation_path(self):
        long = pitch.analyze_pitch(synth_voice(200.0, 45.0, seed=22))
        self.assertGreater(long.f0.size, 4000)
        out = self.dir / "long.png"
        render.render_report_png(out, long, filename="long_recording.wav", theme="dark")
        self.assertTrue(out.exists())

    def test_warning_notes_and_raw_overlay_render(self):
        x = np.concatenate([np.zeros(int(6.0 * SR)), synth_voice(170.0, 1.2, seed=23),
                            np.zeros(int(1.0 * SR))])
        warned = pitch.analyze_pitch(x)
        self.assertEqual(len(warned.warnings), 2)
        clean_png = self.dir / "warned_clean.png"
        raw_png = self.dir / "warned_raw.png"
        render.render_report_png(clean_png, warned, filename="short.wav", theme="dark")
        render.render_report_png(raw_png, warned, filename="short.wav", theme="dark", show_raw=True)
        self.assertEqual(clean_png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(raw_png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        # the raw overlay changes the image (faint grey trace in the chart)
        self.assertNotEqual(clean_png.read_bytes(), raw_png.read_bytes())
        # the raw bytes renderer used by the web page works in both themes
        for theme in ("dark", "light"):
            data = render.report_png_bytes(warned, filename="short.wav", theme=theme, show_raw=True)
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        # default export and raw view both render cleanly for a plain clip
        plain = pitch.analyze_pitch(synth_voice(190.0, 2.0, seed=24))
        plain_png = self.dir / "plain_plain.png"
        plain_raw = self.dir / "plain_raw.png"
        render.render_report_png(plain_png, plain, filename="plain.wav")
        render.render_report_png(plain_raw, plain, filename="plain.wav", show_raw=True)
        self.assertEqual(plain_png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(plain_raw.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_long_track_raw_overlay_renders(self):
        long = pitch.analyze_pitch(synth_voice(200.0, 45.0, seed=25))
        out = self.dir / "long_raw.png"
        render.render_report_png(out, long, filename="long.wav", show_raw=True)
        self.assertEqual(out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_decimation_keeps_gaps_open(self):
        times = np.arange(100) * 0.01
        f0 = np.full(100, 180.0)
        f0[42:48] = np.nan
        t2, f2 = render._decimate(times, f0, max_points=20)
        self.assertTrue(np.any(np.isnan(f2)))
        # every thinned point that is drawn came only from voiced frames
        self.assertTrue(np.all((f2[~np.isnan(f2)] > 179.0) & (f2[~np.isnan(f2)] < 181.0)))
        self.assertLess(int(np.sum(~np.isnan(f2))), int(np.sum(~np.isnan(f0))))

    def test_icon(self):
        icon = render.make_icon(self.dir / "icon.png", 128)
        self.assertEqual(icon.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


# --------------------------------------------------------------------------- #
#  Session outputs are wiped when the app closes
# --------------------------------------------------------------------------- #

class SessionFilesTests(unittest.TestCase):
    def test_track_purge_keeps_user_files(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="resonance-lab-session-") as tmp:
            d = Path(tmp)
            png = d / "clip_pitch.png"
            mp3 = d / "clip.mp3"
            src_mp3 = d / "my_source.mp3"
            kept = d / "saved_copy.png"
            for p, data in ((png, b"png"), (mp3, b"mp3"), (src_mp3, b"src"), (kept, b"keep")):
                p.write_bytes(data)

            session = pipeline.SessionFiles()
            # generated PNG + converted MP3 -> tracked
            session.track_report(SimpleNamespace(png_path=png, mp3_path=mp3, converted_to_mp3=True))
            # an MP3 the user supplied is NOT app output -> never tracked
            session.track_report(SimpleNamespace(png_path=None, mp3_path=src_mp3, converted_to_mp3=False))
            # an explicit "Save PNG as" copy is untracked again
            session.track(kept)
            session.untrack(kept)

            tracked = session.files()
            self.assertIn(png, tracked)
            self.assertIn(mp3, tracked)
            self.assertNotIn(src_mp3, tracked)
            self.assertNotIn(kept, tracked)

            self.assertEqual(session.purge(), 2)
            self.assertFalse(png.exists())
            self.assertFalse(mp3.exists())
            self.assertTrue(src_mp3.exists())
            self.assertTrue(kept.exists())
            self.assertEqual(session.files(), [])
            self.assertEqual(session.purge(), 0)   # second purge is a no-op


# --------------------------------------------------------------------------- #
#  Pipeline + CLI
# --------------------------------------------------------------------------- #

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class PipelineCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="resonance-lab-pipe-")
        cls.dir = Path(cls.tmp.name)
        sr = 44100
        wav = write_wav(cls.dir / "talk.wav", synth_voice(215.0, 4.0, sr=sr, seed=31), sr)
        cls.mp4 = cls.dir / "talk.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=96x96:r=10:d=4",
             "-i", str(wav), "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(cls.mp4)],
            check=True,
        )
        cls.mp3 = cls.dir / "talk.mp3"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-c:a", "libmp3lame", str(cls.mp3)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_mp4_pipeline_produces_png_and_mp3(self):
        out_dir = self.dir / "out1"
        stages: list[str] = []
        report = analyze_file(self.mp4, output_dir=out_dir, theme="dark", progress=stages.append)
        self.assertTrue(report.png_path and report.png_path.exists())
        self.assertTrue(report.mp3_path and report.mp3_path.exists())
        self.assertEqual(report.mp3_path.name, "talk.mp3")
        self.assertEqual(report.png_path.name, "talk_pitch.png")
        self.assertTrue(report.converted_to_mp3)
        self.assertEqual(report.theme, "dark")
        self.assertAlmostEqual(report.result.median_f0, 215.0, delta=3.0)
        self.assertEqual(report.result.zone_name, "Feminine")
        self.assertIn("Converting to MP3…", stages)
        self.assertIn("Done", stages)
        # converted MP3 is real MP3 audio
        info = media.probe(report.mp3_path)
        self.assertTrue(info.has_audio and not info.has_video)

    def test_mp3_source_is_not_reconverted(self):
        out_dir = self.dir / "out2"
        report = analyze_file(self.mp3, output_dir=out_dir)
        self.assertFalse(report.converted_to_mp3)
        self.assertTrue(report.source_was_mp3)
        self.assertEqual(report.mp3_path, self.mp3)
        self.assertTrue(report.png_path.exists())

    def test_skip_options(self):
        out_dir = self.dir / "out3"
        report = analyze_file(self.mp4, output_dir=out_dir, make_mp3=False, save_png=False)
        self.assertIsNone(report.mp3_path)
        self.assertIsNone(report.png_path)
        self.assertFalse(out_dir.exists() and any(out_dir.iterdir()))

    def test_light_theme(self):
        out_dir = self.dir / "out4"
        report = analyze_file(self.mp4, output_dir=out_dir, theme="light")
        surface = cairo.ImageSurface.create_from_png(str(report.png_path))
        data = surface.get_data()
        self.assertEqual(tuple(data[0:3][::-1]), (0xee, 0xf1, 0xf8))

    def test_cli_json(self):
        out_dir = self.dir / "out5"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "resonance_lab.py"), "analyze", str(self.mp4),
             "--out", str(out_dir), "--theme", "dark", "--json"],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertAlmostEqual(data["median_hz"], 215.0, delta=3.0)
        self.assertEqual(data["voice_range"], "Feminine")
        self.assertTrue(data["converted_to_mp3"])
        self.assertTrue(Path(data["png"]).exists())
        self.assertTrue(Path(data["mp3"]).exists())
        self.assertAlmostEqual(sum(data["zone_shares"].values()), 1.0, places=3)
        self.assertEqual(data["warnings"], [pitch.SHORT_SAMPLE_NOTE])

    def test_cli_missing_file(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "resonance_lab.py"), "analyze", str(self.dir / "nope.mp4")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("doesn't exist", proc.stderr)

    def test_cli_version(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "resonance_lab.py"), "--version"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("Resonance Lab", proc.stdout)


# --------------------------------------------------------------------------- #
#  Local web interface
# --------------------------------------------------------------------------- #

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="resonance-lab-web-test-")
        cls.dir = Path(cls.tmp.name)
        # keep the real user settings file untouched
        cls._orig_config_path = settings.config_path
        settings.config_path = lambda: cls.dir / "settings.json"

        sr = 44100
        wav_path = write_wav(cls.dir / "src.wav", synth_voice(215.0, 3.0, sr=sr, seed=41), sr)
        cls.wav_bytes = wav_path.read_bytes()
        mp3_path = cls.dir / "src.mp3"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(wav_path), "-c:a", "libmp3lame", str(mp3_path)],
            check=True,
        )
        cls.mp3_bytes = mp3_path.read_bytes()
        cls.out_dir = cls.dir / "output"

        cls.server = web.make_server(0, output_dir=cls.out_dir, theme="dark")
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        settings.config_path = cls._orig_config_path
        cls.tmp.cleanup()

    # -- helpers ----------------------------------------------------------- #

    def _req(self, method, path, data=None, headers=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers or {},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _post_json(self, path, obj, with_header=True):
        headers = {"Content-Type": "application/json"}
        if with_header:
            headers["X-Resonance-Lab"] = "1"
        return self._req("POST", path, json.dumps(obj).encode(), headers)

    def _upload(self, name, payload, theme="dark"):
        status, _h, body = self._req(
            "POST", f"/api/process?name={urllib.request.quote(name)}&theme={theme}",
            data=payload, headers={"X-Resonance-Lab": "1", "Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 200, body)
        return json.loads(body)["id"]

    def _wait(self, job_id, timeout=40.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, _h, body = self._req("GET", f"/api/job/{job_id}")
            self.assertEqual(status, 200)
            job = json.loads(body)
            if job["state"] != "working":
                return job
            time.sleep(0.1)
        self.fail("job did not finish in time")

    # -- tests ------------------------------------------------------------- #

    def test_static_pages(self):
        status, headers, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"Results Finished", body)
        self.assertIn(b">Process<", body)
        self.assertIn(b"Resonance Lab", body)
        self.assertIn(b"btn-mic", body)                       # microphone recording option
        self.assertIn(b"Speak into the microphone", body)
        self.assertIn(b'toggle-raw', body)                    # raw-track switch
        self.assertIn(b"Show raw track", body)
        self.assertIn(b'id="result-warnings"', body)
        # no external resources: everything is served locally
        self.assertNotIn(b"http://", body)
        self.assertNotIn(b"https://", body)
        for path, ctype in (("/style.css", "text/css"), ("/app.js", "text/javascript"),
                            ("/icon.png", "image/png")):
            status, headers, body = self._req("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(ctype, headers["Content-Type"])
            self.assertGreater(len(body), 100)
            if path == "/app.js":
                self.assertIn(b"getUserMedia", body)          # asks the browser for mic permission
                self.assertIn(b"MediaRecorder", body)
        # nothing else is exposed (no directory traversal / source files)
        for path in ("/../rl_core/gui.py", "/rl_core/gui.py", "/api/nope"):
            status, _h, _b = self._req("GET", path)
            self.assertEqual(status, 404, path)

    def test_host_and_header_guards(self):
        # foreign Host header (DNS-rebinding style) is refused
        status, _h, _b = self._req("GET", "/api/settings", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        # POSTs without the custom header are refused
        status, _h, _b = self._req("POST", "/api/theme", json.dumps({"theme": "light"}).encode(),
                                   headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _h, _b = self._req("POST", "/api/process?name=x.wav", data=b"123",
                                   headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 403)
        # empty upload is rejected
        status, _h, _b = self._req("POST", "/api/process?name=x.wav", data=b"",
                                   headers={"X-Resonance-Lab": "1"})
        self.assertEqual(status, 411)

    def test_settings_reports_saved_theme(self):
        status, _h, body = self._req("GET", "/api/settings")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["theme"], "dark")
        self.assertIn("output", data["output_dir"])

    def test_process_wav_end_to_end(self):
        job_id = self._upload("my voice.wav", self.wav_bytes, theme="dark")
        job = self._wait(job_id)
        self.assertEqual(job["state"], "done", job.get("error"))
        r = job["result"]
        self.assertAlmostEqual(r["median_hz"], 215.0, delta=3.0)
        self.assertEqual(r["voice_range"], "Feminine")
        self.assertEqual(r["zone_index"], 2)
        self.assertTrue(r["converted_to_mp3"])
        self.assertTrue(r["png_url"].endswith("/report.png"))
        self.assertTrue(r["mp3_url"].endswith("/audio.mp3"))
        self.assertEqual(r["png_name"], "my voice_pitch.png")
        self.assertEqual(r["mp3_name"], "my voice.mp3")
        # 3-second clip -> short-sample note is passed to the page
        self.assertEqual(r["warnings"], [pitch.SHORT_SAMPLE_NOTE])
        # files really exist in the output folder
        self.assertTrue((self.out_dir / "my voice_pitch.png").exists())
        self.assertTrue((self.out_dir / "my voice.mp3").exists())

        # report image (cleaned export)
        status, headers, png = self._req("GET", r["png_url"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(png, (self.out_dir / "my voice_pitch.png").read_bytes())
        png_path = self.dir / "downloaded.png"
        png_path.write_bytes(png)
        surface = cairo.ImageSurface.create_from_png(str(png_path))
        self.assertEqual((surface.get_width(), surface.get_height()), (1600, 1000))

        # raw-track view: rendered on demand, different from the clean PNG,
        # and leaves the on-disk export (and output folder) untouched
        files_before = sorted(p.name for p in self.out_dir.iterdir())
        status, headers, raw_png = self._req("GET", r["png_url"] + "?raw=1")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(raw_png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertNotEqual(raw_png, png)
        self.assertEqual((self.out_dir / "my voice_pitch.png").read_bytes(), png)
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), files_before)

        # converted mp3 download
        status, headers, mp3 = self._req("GET", r["mp3_url"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        mp3_path = self.dir / "downloaded.mp3"
        mp3_path.write_bytes(mp3)
        info = media.probe(mp3_path)
        self.assertTrue(info.has_audio and not info.has_video)
        self.assertIn("mp3", info.container or "")

        # recent jobs list mentions it
        status, _h, body = self._req("GET", "/api/jobs")
        jobs = json.loads(body)["jobs"]
        mine = [j for j in jobs if j["id"] == job_id]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["result"]["voice_range"], "Feminine")

    def test_process_mp3_source_keeps_copy(self):
        job_id = self._upload("already.mp3", self.mp3_bytes)
        job = self._wait(job_id)
        self.assertEqual(job["state"], "done", job.get("error"))
        r = job["result"]
        self.assertTrue(r["source_was_mp3"])
        self.assertFalse(r["converted_to_mp3"])
        self.assertTrue((self.out_dir / "already.mp3").exists())
        status, _h, body = self._req("GET", r["mp3_url"])
        self.assertEqual(status, 200)
        self.assertEqual(body, self.mp3_bytes)

    def test_bad_upload_reports_friendly_error(self):
        job_id = self._upload("notes.txt", b"definitely not audio")
        job = self._wait(job_id)
        self.assertEqual(job["state"], "error")
        self.assertIn("Could not read this file", job["error"])

    def test_silence_upload_reports_clear_error_without_crashing(self):
        silent = self.dir / "silent_clip.wav"
        write_wav(silent, np.zeros(int(1.2 * SR)))
        job_id = self._upload("silent_clip.wav", silent.read_bytes())
        job = self._wait(job_id)
        self.assertEqual(job["state"], "error")
        self.assertIn("No voiced speech was detected", job["error"])

    def test_outputs_are_tracked_for_privacy_wipe(self):
        job_id = self._upload("wipe_check.wav", self.wav_bytes)
        job = self._wait(job_id)
        self.assertEqual(job["state"], "done")
        tracked = {p.name for p in self.server.session_files.files()}
        self.assertIn("wipe_check_pitch.png", tracked)
        self.assertIn("wipe_check.mp3", tracked)
        # the source recordings of the test suite are never tracked
        self.assertNotIn("src.wav", tracked)
        self.assertNotIn("src.mp3", tracked)

    def test_bye_shuts_down_server_and_outputs_are_purged(self):
        out_dir = self.dir / "out_throwaway"
        srv = web.make_server(0, output_dir=out_dir, theme="dark")
        srv.idle_shutdown_delay = 0.5
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()

        def req(method, path, data=None, headers=None):
            r = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(r, timeout=30) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        try:
            # the page gets a secret session token with its settings
            status, body = req("GET", "/api/settings")
            self.assertEqual(status, 200)
            token = json.loads(body)["session_token"]
            self.assertGreaterEqual(len(token), 16)

            # run a job -> outputs exist and are tracked
            status, body = req(
                "POST", "/api/process?name=bye_test.wav", data=self.wav_bytes,
                headers={"X-Resonance-Lab": "1", "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(status, 200)
            job_id = json.loads(body)["id"]
            deadline = time.time() + 30
            while time.time() < deadline:
                status, body = req("GET", f"/api/job/{job_id}")
                if json.loads(body)["state"] != "working":
                    break
                time.sleep(0.1)
            self.assertEqual(json.loads(body)["state"], "done")
            png = out_dir / "bye_test_pitch.png"
            mp3 = out_dir / "bye_test.mp3"
            self.assertTrue(png.exists() and mp3.exists())
            self.assertEqual({png, mp3}, set(srv.session_files.files()))

            # wrong token: refused, server keeps running
            status, _b = req("POST", "/api/bye", json.dumps({"token": "wrong"}).encode(),
                             headers={"Content-Type": "application/json"})
            self.assertEqual(status, 403)
            time.sleep(0.7)
            self.assertTrue(thread.is_alive())

            # a tab RELOAD sends bye then immediately loads the page again -> stays up
            status, _b = req("POST", "/api/bye", json.dumps({"token": token}).encode(),
                             headers={"Content-Type": "application/json"})
            self.assertEqual(status, 200)
            time.sleep(0.1)
            status, _b = req("GET", "/")
            self.assertEqual(status, 200)
            time.sleep(0.8)
            self.assertTrue(thread.is_alive(), "a fresh page load must cancel the shutdown")

            # closing the tab: bye with no follow-up request -> server stops itself
            status, _b = req("POST", "/api/bye", json.dumps({"token": token}).encode(),
                             headers={"Content-Type": "application/json"})
            self.assertEqual(status, 200)
            thread.join(timeout=6)
            self.assertFalse(thread.is_alive(), "server should stop after /api/bye")

            # run_web's finally block then wipes the tracked outputs
            self.assertEqual(srv.session_files.purge(), 2)
            self.assertFalse(png.exists())
            self.assertFalse(mp3.exists())
        finally:
            srv.cancel_idle_shutdown()
            srv.server_close()

    def test_theme_change_rerenders_reports(self):
        job_id = self._upload("theme_test.wav", self.wav_bytes, theme="dark")
        job = self._wait(job_id)
        self.assertEqual(job["state"], "done")
        rev_before = job["rev"]
        png_file = self.out_dir / "theme_test_pitch.png"

        def bg():
            surface = cairo.ImageSurface.create_from_png(str(png_file))
            data = surface.get_data()
            b, g, r, _a = data[0:4]
            return r, g, b

        self.assertEqual(bg(), (0x00, 0x00, 0x00))
        status, _h, body = self._post_json("/api/theme", {"theme": "light"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["theme"], "light")
        self.assertEqual(bg(), (0xee, 0xf1, 0xf8))
        saved = json.loads((self.dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["theme"], "light")
        # a per-run --out test folder must never be persisted as the output folder
        self.assertNotEqual(saved.get("output_dir"), str(self.out_dir))
        status, _h, body = self._req("GET", f"/api/job/{job_id}")
        self.assertGreater(json.loads(body)["rev"], rev_before)
        # invalid theme rejected
        status, _h, _b = self._post_json("/api/theme", {"theme": "neon"})
        self.assertEqual(status, 400)
        # restore dark for any later tests
        status, _h, _b = self._post_json("/api/theme", {"theme": "dark"})
        self.assertEqual(status, 200)
        self.assertEqual(bg(), (0x00, 0x00, 0x00))


# --------------------------------------------------------------------------- #
#  Remote Access (LAN / Tailscale reachability, HTTPS for the microphone)
# --------------------------------------------------------------------------- #

class NetworkHelperTests(unittest.TestCase):
    def test_classify_address(self):
        self.assertEqual(network.classify_address("192.168.1.20", "wlan0"), "lan")
        self.assertEqual(network.classify_address("10.0.0.5", "eth0"), "lan")
        self.assertEqual(network.classify_address("100.101.102.103", "tailscale0"), "tailscale")
        self.assertEqual(network.classify_address("100.64.1.2", "eth0"), "tailscale")
        self.assertEqual(network.classify_address("8.8.8.8", "eth0"), "network")
        self.assertEqual(network.classify_address("fd7a:115c:a1e0::1", "eth0"), "tailscale")
        self.assertEqual(network.classify_address("2001:db8::1", "eth0"), "network")

    def test_host_allowed(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertTrue(network.host_allowed(host, False))
            self.assertTrue(network.host_allowed(host, True))
        for host in ("192.168.0.8", "100.118.81.119", "fd7a:115c:a1e0::1"):
            self.assertFalse(network.host_allowed(host, False))
            self.assertTrue(network.host_allowed(host, True))
        self.assertTrue(network.host_allowed("my-pc.tail1234.ts.net", True))
        self.assertTrue(network.host_allowed("my-pc.local", True))
        # arbitrary hostnames (DNS-rebinding style) stay refused
        self.assertFalse(network.host_allowed("evil.example", True))
        self.assertFalse(network.host_allowed("evil.example", False))
        self.assertFalse(network.host_allowed("", True))

    def test_format_url(self):
        self.assertEqual(network.format_url("192.168.0.8", 8765, "https"), "https://192.168.0.8:8765/")
        self.assertEqual(network.format_url("fd7a::1", 8765), "http://[fd7a::1]:8765/")

    def test_self_signed_cert_covers_local_addresses(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl not installed")
        with tempfile.TemporaryDirectory(prefix="resonance-lab-cert-") as tmp:
            paths = network.ensure_remote_cert(tmp)
            self.assertIsNotNone(paths)
            cert, key = paths
            self.assertTrue(cert.exists() and key.exists())
            self.assertEqual(key.stat().st_mode & 0o077, 0)
            mtime = cert.stat().st_mtime_ns
            self.assertEqual(network.ensure_remote_cert(tmp), (cert, key))
            self.assertEqual(cert.stat().st_mtime_ns, mtime)
            san = subprocess.run(
                ["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("IP Address:127.0.0.1", san)
            self.assertIn("DNS:localhost", san)


class RemoteAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="resonance-lab-remote-test-")
        cls.dir = Path(cls.tmp.name)
        cls._orig_config_path = settings.config_path
        settings.config_path = lambda: cls.dir / "settings.json"

    @classmethod
    def tearDownClass(cls):
        settings.config_path = cls._orig_config_path
        cls.tmp.cleanup()

    def _start(self, remote: bool):
        srv = web.make_server(0, output_dir=self.dir / "out", theme="dark", remote_access=remote)
        port = srv.server_address[1]
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        self.addCleanup(lambda: web.stop_server(srv, thread))
        return srv, port, thread

    @staticmethod
    def _http(port, method, path, host="127.0.0.1", body=None, headers=None):
        hdrs = dict(headers or {})
        hdrs["Host"] = host
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_lan_off_by_default_and_never_restored(self):
        self.assertFalse(settings.default_settings().get("remote_access", False))
        # an old or hand-edited settings file asking for LAN access is ignored
        (self.dir / "settings.json").write_text(json.dumps({"remote_access": True}),
                                                encoding="utf-8")
        self.assertFalse(settings.load_settings().get("remote_access", False))
        srv = web.make_server(0, output_dir=self.dir / "out", theme="dark")
        try:
            self.assertEqual(srv.server_address[0], "127.0.0.1")
            self.assertFalse(srv.remote_access)
        finally:
            srv.server_close()
        # saving preferences never writes LAN access back either
        settings.save_settings({**settings.default_settings(), "theme": "light"})
        saved = json.loads((self.dir / "settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("remote_access", saved)
        settings.save_settings({**settings.default_settings(), "theme": "dark"})

    def test_web_cli_remote_flags(self):
        import resonance_lab
        parser = resonance_lab.build_parser()
        self.assertIsNone(parser.parse_args(["web"]).remote_access)
        self.assertTrue(parser.parse_args(["web", "--remote"]).remote_access)
        self.assertFalse(parser.parse_args(["web", "--local"]).remote_access)
        with self.assertRaises(SystemExit):
            parser.parse_args(["web", "--remote", "--local"])

    def test_remote_server_binds_all_interfaces_and_guards_hosts(self):
        srv, port, thread = self._start(True)
        self.assertEqual(srv.server_address[0], "0.0.0.0")
        self.assertTrue(srv.remote_access)
        # a phone reaching the LAN / Tailscale IP sends that IP as Host
        status, body = self._http(port, "GET", "/api/settings", host=f"192.168.1.50:{port}")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["remote_access"])
        status, _body = self._http(port, "GET", "/api/settings", host=f"100.64.0.7:{port}")
        self.assertEqual(status, 200)
        # arbitrary hostnames (DNS rebinding) are still refused
        status, _body = self._http(port, "GET", "/api/settings", host="evil.example")
        self.assertEqual(status, 403)
        # closing one browser tab must not stop a server shared with other devices
        srv.idle_shutdown_delay = 0.2
        status, body = self._http(
            port, "POST", "/api/bye", host="127.0.0.1",
            body=json.dumps({"token": data["session_token"]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["shutdown_in"])
        time.sleep(0.5)
        self.assertTrue(thread.is_alive())

    def test_local_server_stays_localhost_only(self):
        srv, port, _thread = self._start(False)
        self.assertEqual(srv.server_address[0], "127.0.0.1")
        self.assertFalse(srv.remote_access)
        status, _body = self._http(port, "GET", "/api/settings", host="192.168.1.50")
        self.assertEqual(status, 403)
        status, body = self._http(port, "GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["remote_access"])

    def test_same_port_serves_https_and_http(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl not installed")
        srv, port, _thread = self._start(True)
        if not srv.tls_enabled:
            self.skipTest("self-signed certificate could not be created")
        ctx = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=10)
        try:
            conn.request("GET", "/api/settings", headers={"Host": f"192.168.1.50:{port}"})
            resp = conn.getresponse()
            data = json.loads(resp.read())
        finally:
            conn.close()
        self.assertEqual(resp.status, 200)
        self.assertTrue(data["remote_access"])
        # plain HTTP on the very same port still works for this computer
        status, _body = self._http(port, "GET", "/api/settings")
        self.assertEqual(status, 200)

    def test_stop_server_wipes_tracked_outputs(self):
        out = self.dir / "stop_out"
        out.mkdir(exist_ok=True)
        temp_png = out / "temp_pitch.png"
        temp_png.write_bytes(b"png")
        srv = web.make_server(0, output_dir=out, theme="dark", remote_access=False)
        srv.session_files.track(temp_png)
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        removed = web.stop_server(srv, thread)
        self.assertEqual(removed, 1)
        self.assertFalse(temp_png.exists())
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
