"""YIN fundamental-frequency (pitch) tracking and voice statistics.

Pure numpy, fully on-device.  The algorithm follows de Cheveigné & Kawahara
(2002): difference function -> cumulative mean normalised difference ->
first dip below threshold -> parabolic interpolation.  A short, conservative
post-filter removes octave errors and isolated blips.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

SR = 16000            # analysis sample rate (Hz)
HOP = 160             # frame hop  -> 10 ms
WIN = 640             # YIN integration window -> 40 ms
F0_MIN = 60.0         # lowest pitch searched (Hz)
F0_MAX = 500.0        # highest pitch searched (Hz)
YIN_THRESHOLD = 0.15  # first dip below this counts as a candidate
VOICED_MAX_APERIODICITY = 0.25  # dips above this are treated as unvoiced
RMS_GATE = 0.0025     # frames quieter than this (~ -52 dBFS) are unvoiced
MIN_VOICED_RUN = 3    # voiced islands shorter than 3 frames (30 ms) are dropped

# Pitch zones loosely following the colouring used by the Voice Tools app.
# (name, low Hz, high Hz) -- used for the coloured graph bands.
ZONES = (
    ("Masculine", 80.0, 160.0),
    ("Androgynous", 160.0, 180.0),
    ("Feminine", 180.0, 310.0),
)
# Boundaries used to classify a pitch value into one of the three zones.
ZONE_EDGES = (160.0, 180.0)
PLOT_F0_MIN = 60.0    # y-axis range of the pitch graph
PLOT_F0_MAX = 360.0


class PitchError(ValueError):
    """Raised when a recording cannot be analysed meaningfully."""


def zone_index(f0: float) -> int:
    """Return 0 (Masculine), 1 (Androgynous) or 2 (Feminine) for a pitch."""
    if f0 < ZONE_EDGES[0]:
        return 0
    if f0 < ZONE_EDGES[1]:
        return 1
    return 2


@dataclass
class PitchResult:
    """Pitch track (one value per 10 ms frame) plus summary statistics."""

    sample_rate: int
    hop: int
    times: np.ndarray            # seconds, centre of each analysis frame
    f0: np.ndarray               # Hz per frame; NaN where unvoiced
    aperiodicity: np.ndarray     # YIN CMNDF value at the chosen period
    rms: np.ndarray              # frame loudness (linear)
    duration: float              # seconds of audio analysed
    median_f0: float
    mean_f0: float
    p10: float
    p90: float
    min_f0: float
    max_f0: float
    voiced_seconds: float
    voiced_ratio: float
    zone_shares: tuple[float, float, float]  # share of voiced time per zone

    @property
    def voiced_mask(self) -> np.ndarray:
        return ~np.isnan(self.f0)

    @property
    def voiced_f0(self) -> np.ndarray:
        return self.f0[~np.isnan(self.f0)]

    @property
    def zone(self) -> int:
        """Zone of the median pitch."""
        return zone_index(self.median_f0)

    @property
    def zone_name(self) -> str:
        return ZONES[self.zone][0]


# --------------------------------------------------------------------------- #
#  Core YIN tracker
# --------------------------------------------------------------------------- #

def _frame_signal(x: np.ndarray, win_len: int, hop: int) -> np.ndarray:
    """Split ``x`` into overlapping frames of ``win_len`` samples."""
    n = len(x)
    if n < win_len:
        x = np.concatenate([x, np.zeros(win_len - n, dtype=x.dtype)])
        n = win_len
    frames = np.lib.stride_tricks.sliding_window_view(x, win_len)[::hop]
    return frames


def _prefilter(x: np.ndarray, sr: int) -> np.ndarray:
    """Remove DC and rumble below ~45 Hz with a gentle zero-phase ramp."""
    x = x - x.mean()
    if len(x) < 64:
        return x
    n = len(x)
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    gain = np.clip((freqs - 30.0) / (55.0 - 30.0), 0.0, 1.0)
    gain = 0.5 - 0.5 * np.cos(np.pi * gain)      # raised-cosine ramp
    return np.fft.irfft(spec * gain, n=n)


def yin_track(
    x: np.ndarray,
    sr: int = SR,
    *,
    f0_min: float = F0_MIN,
    f0_max: float = F0_MAX,
    win: int = WIN,
    hop: int = HOP,
    threshold: float = YIN_THRESHOLD,
    voiced_max: float = VOICED_MAX_APERIODICITY,
    rms_gate: float = RMS_GATE,
    chunk: int = 1024,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Run YIN over ``x``.

    Returns ``(times, f0, aperiodicity, rms)`` where ``f0`` is NaN for frames
    judged unvoiced.  Fully vectorised over frames (processed in chunks so
    memory stays small even for hour-long recordings).
    """
    x = np.asarray(x, dtype=np.float64)
    tau_min = max(2, int(math.floor(sr / f0_max)))
    tau_max = int(math.ceil(sr / f0_min))
    frame_len = win + tau_max + 1
    # nfft >= frame_len guarantees no circular wrap-around for the lags we read
    nfft = 1 << int(math.ceil(math.log2(frame_len)))

    frames = _frame_signal(x, frame_len, hop)
    n_frames = len(frames)
    times = (np.arange(n_frames) * hop + win / 2.0) / sr
    f0_out = np.full(n_frames, np.nan)
    aper_out = np.ones(n_frames)
    rms_out = np.zeros(n_frames)

    taus = np.arange(tau_max + 1)
    for start in range(0, n_frames, chunk):
        stop = min(start + chunk, n_frames)
        fc = np.array(frames[start:stop], dtype=np.float64)
        m = len(fc)
        fc -= fc.mean(axis=1, keepdims=True)

        # Windowed autocorrelation via FFT: r(tau) = sum_{j<win} x[j] x[j+tau]
        # (cross-correlation of the first `win` samples with the whole frame)
        spec_a = np.fft.rfft(fc[:, :win], n=nfft, axis=1)
        spec_b = np.fft.rfft(fc, n=nfft, axis=1)
        acf = np.fft.irfft(spec_b * np.conj(spec_a), n=nfft, axis=1)[:, : tau_max + 1]

        # Sliding-window energies: e1 = sum_{j<win} x[j]^2, e2(tau) = sum_{j=tau}^{tau+win-1} x[j]^2
        sq = fc * fc
        cs = np.cumsum(np.concatenate([np.zeros((m, 1)), sq], axis=1), axis=1)
        e1 = cs[:, win][:, None]
        e2 = cs[:, taus + win] - cs[:, taus]
        d = np.maximum(e1 + e2 - 2.0 * acf, 0.0)

        # Cumulative mean normalised difference function
        cum = np.cumsum(d[:, 1:], axis=1)
        dprime = np.ones_like(d)
        t = np.arange(1, tau_max + 1, dtype=np.float64)
        dprime[:, 1:] = d[:, 1:] * t / np.maximum(cum, 1e-12)

        rms = np.sqrt(e1[:, 0] / win)
        rows = np.arange(m)

        # First dip below the threshold, else the global minimum
        seg = dprime[:, tau_min: tau_max + 1]
        below = seg < threshold
        first = tau_min + np.argmax(below, axis=1)
        gmin = tau_min + np.argmin(seg, axis=1)
        tau = np.where(below.any(axis=1), first, gmin)

        # Walk downhill to the bottom of that dip
        for _ in range(tau_max - tau_min + 1):
            nxt = np.minimum(tau + 1, tau_max)
            step = (tau < tau_max) & (dprime[rows, nxt] < dprime[rows, tau])
            if not step.any():
                break
            tau = np.where(step, nxt, tau)

        aper = dprime[rows, tau]

        # Parabolic interpolation around the dip for sub-sample precision
        t0 = np.clip(tau, 1, tau_max - 1)
        a = dprime[rows, t0 - 1]
        b = dprime[rows, t0]
        c = dprime[rows, t0 + 1]
        den = a - 2.0 * b + c
        with np.errstate(divide="ignore", invalid="ignore"):
            delta = np.where(np.abs(den) > 1e-12, 0.5 * (a - c) / den, 0.0)
        delta = np.clip(delta, -0.5, 0.5)
        f0 = np.clip(sr / (t0 + delta), f0_min, f0_max)

        voiced = (aper < voiced_max) & (rms > rms_gate)
        f0_out[start:stop] = np.where(voiced, f0, np.nan)
        aper_out[start:stop] = aper
        rms_out[start:stop] = rms

    return times, f0_out, aper_out, rms_out


# --------------------------------------------------------------------------- #
#  Post-processing
# --------------------------------------------------------------------------- #

def _median_voiced(f0: np.ndarray, half: int = 2) -> np.ndarray:
    """NaN-aware median filter over a small window (voiced frames only)."""
    n = f0.size
    out = np.full(n, np.nan)
    for i in range(n):
        v = f0[i]
        if np.isnan(v):
            continue
        w = f0[max(0, i - half): min(n, i + half + 1)]
        w = w[~np.isnan(w)]
        out[i] = float(np.median(w)) if w.size >= 2 else float(v)
    return out


def _drop_short_runs(f0: np.ndarray, min_len: int = MIN_VOICED_RUN) -> np.ndarray:
    """Blank out voiced islands shorter than ``min_len`` frames."""
    n = f0.size
    voiced = ~np.isnan(f0)
    i = 0
    while i < n:
        if not voiced[i]:
            i += 1
            continue
        j = i
        while j < n and voiced[j]:
            j += 1
        if j - i < min_len:
            f0[i:j] = np.nan
        i = j
    return f0


def clean_track(f0: np.ndarray) -> np.ndarray:
    """Remove octave-error outliers and blips, then lightly smooth."""
    f0 = f0.copy()
    med = _median_voiced(f0, half=2)
    voiced = ~np.isnan(f0)
    with np.errstate(divide="ignore", invalid="ignore"):
        jump = np.abs(np.log2(f0 / med))
    outlier = voiced & (jump > 0.5)      # more than half an octave off neighbours
    f0[outlier] = np.nan
    f0 = _drop_short_runs(f0)
    return _median_voiced(f0, half=2)


# --------------------------------------------------------------------------- #
#  Public entry point
# --------------------------------------------------------------------------- #

def analyze_pitch(x: np.ndarray, sr: int = SR) -> PitchResult:
    """Track pitch in mono float audio ``x`` and compute summary statistics."""
    x = np.asarray(x, dtype=np.float64)
    if x.size == 0:
        raise PitchError("The audio is empty — there is nothing to analyse.")
    duration = x.size / float(sr)
    x = _prefilter(x, sr)

    times, raw_f0, aper, rms = yin_track(x, sr)
    f0 = clean_track(raw_f0)
    voiced = f0[~np.isnan(f0)]
    if voiced.size < 3:
        raise PitchError(
            "No voiced speech was detected in this recording. "
            "Try a clip where someone is speaking or singing clearly."
        )

    hop = HOP if sr == SR else max(1, int(round(sr * HOP / SR)))
    voiced_seconds = float(voiced.size * hop / sr)
    # Sanity: never report more voiced time than audio duration
    voiced_seconds = min(voiced_seconds, duration)

    z = np.where(voiced < ZONE_EDGES[0], 0, np.where(voiced < ZONE_EDGES[1], 1, 2))
    shares = tuple(float(np.mean(z == k)) for k in range(3))

    return PitchResult(
        sample_rate=sr,
        hop=hop,
        times=times,
        f0=f0,
        aperiodicity=aper,
        rms=rms,
        duration=float(duration),
        median_f0=float(np.median(voiced)),
        mean_f0=float(np.mean(voiced)),
        p10=float(np.percentile(voiced, 10)),
        p90=float(np.percentile(voiced, 90)),
        min_f0=float(np.min(voiced)),
        max_f0=float(np.max(voiced)),
        voiced_seconds=voiced_seconds,
        voiced_ratio=float(voiced_seconds / duration) if duration > 0 else 0.0,
        zone_shares=shares,  # type: ignore[arg-type]
    )
