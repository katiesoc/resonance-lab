"""Cairo renderer for the Resonance Lab report (1600×1000 design canvas).

The same drawing routine is used for the on-screen preview and for the
exported .png file.  Two themes are available: "dark" (default) and "light".
"""
from __future__ import annotations

import io
import math
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import cairo
import numpy as np

from .pitch import (
    PLOT_F0_MAX,
    PLOT_F0_MIN,
    ZONES,
    PitchResult,
    zone_index,
)

REPORT_W, REPORT_H = 1600, 1000
M = 48                      # outer margin
TAU = 2.0 * math.pi
ZONE_KEYS = ("masculine", "androgynous", "feminine")
WARNING_FONT_SIZE = 12.5    # same size as the stat-card sublabels
WARNING_LINE_HEIGHT = 17.5  # spacing between warning lines
WARNING_TOP_GAP = 14.0      # space between the stat cards and the warning block
WARNING_BOTTOM_GAP = 12.0   # space between the warning block and the chart box

THEMES: dict[str, dict] = {
    "dark": {
        # AMOLED: true black background, neutral graphite surfaces, white text
        "bg": "#000000",
        "card": "#0a0a0a",
        "card2": "#050505",
        "border": "#1f1f1f",
        "grid": "#161616",
        "track": "#121212",
        "text": "#ffffff",
        "text2": "#b3b3b3",
        "muted": "#787878",
        "accent": "#c084fc",
        "on_accent": "#1c0b2e",
        "masculine": "#4ea6ff",
        "androgynous": "#b58cff",
        "feminine": "#ff6db3",
        "zone_alpha": 0.11,
        "trace_alpha": 0.17,
    },
    "light": {
        "bg": "#eef1f8",
        "card": "#ffffff",
        "card2": "#f6f8fc",
        "border": "#d5ddeb",
        "grid": "#e4e9f3",
        "track": "#e3e8f2",
        "text": "#0e1628",
        "text2": "#4a5977",
        "muted": "#7887a1",
        "accent": "#0f9d8a",
        "on_accent": "#ffffff",
        "masculine": "#2f6fe8",
        "androgynous": "#7b48e8",
        "feminine": "#d92b7f",
        "zone_alpha": 0.085,
        "trace_alpha": 0.13,
    },
}


def _detect_font() -> str:
    try:
        if shutil.which("fc-match"):
            out = subprocess.run(
                ["fc-match", "-f", "%{family}", "Lato"],
                capture_output=True, text=True, timeout=3,
            ).stdout
            if "Lato" in out:
                return "Lato"
    except Exception:
        pass
    return "DejaVu Sans"


FONT = _detect_font()


# --------------------------------------------------------------------------- #
#  Small drawing helpers
# --------------------------------------------------------------------------- #

def _rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def _set(ctx: cairo.Context, color: str, alpha: float = 1.0) -> None:
    r, g, b = _rgb(color)
    ctx.set_source_rgba(r, g, b, alpha)


def _rounded_rect(ctx: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


def _top_rounded_rect(ctx: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h))
    ctx.new_sub_path()
    ctx.move_to(x, y + h)
    ctx.line_to(x, y + r)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.line_to(x + w - r, y)
    ctx.arc(x + w - r, y + r, r, 3 * math.pi / 2, TAU)
    ctx.line_to(x + w, y + h)
    ctx.close_path()


def _select_font(ctx: cairo.Context, size: float, bold: bool = False) -> None:
    ctx.select_font_face(
        FONT,
        cairo.FONT_SLANT_NORMAL,
        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL,
    )
    ctx.set_font_size(size)


def _text_width(ctx: cairo.Context, s: str, size: float, bold: bool = False) -> float:
    _select_font(ctx, size, bold)
    return ctx.text_extents(s).x_advance


def draw_text(
    ctx: cairo.Context,
    x: float,
    y: float,
    s: str,
    size: float,
    color: str,
    *,
    bold: bool = False,
    align: str = "left",
    valign: str = "baseline",
    alpha: float = 1.0,
    max_width: float | None = None,
) -> float:
    """Draw a single line of text and return its advance width.

    ``max_width`` shrinks the font size if needed so the text fits.
    """
    _select_font(ctx, size, bold)
    w = ctx.text_extents(s).x_advance
    if max_width is not None and w > max_width and w > 0:
        size = max(6.0, size * max_width / w)
        _select_font(ctx, size, bold)
        w = ctx.text_extents(s).x_advance
    if align == "right":
        x -= w
    elif align == "center":
        x -= w / 2.0
    if valign == "middle":
        asc, desc, _, _, _ = ctx.font_extents()
        y += (asc - desc) / 2.0
    _set(ctx, color, alpha)
    ctx.move_to(x, y)
    ctx.show_text(s)
    return w


def _ellipsize(ctx: cairo.Context, s: str, size: float, max_w: float, bold: bool = False) -> str:
    if _text_width(ctx, s, size, bold) <= max_w:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_width(ctx, s[:mid] + "…", size, bold) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo].rstrip() + "…"


def fmt_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total = int(seconds + 1e-9)
    m, s = divmod(total, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _axis_time(t: float, step: float) -> str:
    if step < 1:
        return f"{t:.1f}s"
    return fmt_time(t)


def _choose_step(duration: float, target: int = 9) -> float:
    steps = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]
    for s in steps:
        if duration / s <= target:
            return float(s)
    return float(steps[-1])


def _nice_ceil(v: float) -> float:
    if v <= 0:
        return 1.0
    exp = math.floor(math.log10(v))
    frac = v / (10 ** exp)
    for nice in (1.0, 1.2, 1.6, 2.0, 2.4, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if frac <= nice + 1e-9:
            return nice * (10 ** exp)
    return 10.0 * (10 ** exp)


def _decimate(times: np.ndarray, f0: np.ndarray, max_points: int) -> tuple[np.ndarray, np.ndarray]:
    """Reduce very long tracks to block medians for faster drawing.

    A block containing any unvoiced/dropped frame stays NaN, so thinning a
    long recording never draws a line across a gap that was in the track.
    """
    n = f0.size
    k = int(math.ceil(n / max_points))
    if k <= 1:
        return times, f0
    nb = n // k
    t_out = times[: nb * k].reshape(nb, k).mean(axis=1)
    blocks = f0[: nb * k].reshape(nb, k)
    voiced = ~np.isnan(blocks)
    f_out = np.full(nb, np.nan)
    complete = voiced.all(axis=1)
    f_out[complete] = np.median(blocks[complete], axis=1)
    return t_out, f_out


# --------------------------------------------------------------------------- #
#  Logo / hero art / app icon
# --------------------------------------------------------------------------- #

def draw_logo(ctx: cairo.Context, x: float, y: float, size: float, theme: str = "dark") -> None:
    pal = THEMES[theme]
    grad = cairo.LinearGradient(x, y, x + size, y + size)
    grad.add_color_stop_rgb(0.0, *_rgb(pal["masculine"]))
    grad.add_color_stop_rgb(0.5, *_rgb(pal["androgynous"]))
    grad.add_color_stop_rgb(1.0, *_rgb(pal["feminine"]))
    _rounded_rect(ctx, x, y, size, size, size * 0.27)
    ctx.set_source(grad)
    ctx.fill()
    pts = [(0.17, 0.64), (0.32, 0.43), (0.45, 0.58), (0.59, 0.27), (0.71, 0.52), (0.83, 0.41)]
    ctx.set_source_rgba(1, 1, 1, 0.97)
    ctx.set_line_width(size * 0.078)
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    for i, (px, py) in enumerate(pts):
        if i == 0:
            ctx.move_to(x + px * size, y + py * size)
        else:
            ctx.line_to(x + px * size, y + py * size)
    ctx.stroke()


def draw_hero(ctx: cairo.Context, w: float, h: float, theme: str = "dark") -> None:
    """Decorative mini pitch chart for the start screen."""
    pal = THEMES[theme]
    _rounded_rect(ctx, 0, 0, w, h, 14)
    _set(ctx, pal["card2"])
    ctx.fill_preserve()
    _set(ctx, pal["border"])
    ctx.set_line_width(1)
    ctx.stroke()

    ctx.save()
    _rounded_rect(ctx, 0, 0, w, h, 14)
    ctx.clip()

    def ymap(f: float) -> float:
        fc = min(max(f, 60.0), 360.0)
        return h - 12 - (fc - 60.0) / 300.0 * (h - 24)

    for zi, (_, lo, hi) in enumerate(ZONES):
        y1, y2 = ymap(hi), ymap(lo)
        _set(ctx, pal[ZONE_KEYS[zi]], pal["zone_alpha"] + 0.03)
        ctx.rectangle(0, y1, w, y2 - y1)
        ctx.fill()

    n = 150
    pts = []
    for k in range(n + 1):
        t = k / n
        f = 128 + 84 / (1 + math.exp(-(t - 0.42) * 9)) + 9 * math.sin(t * 21) + 4 * math.sin(t * 55 + 1.2)
        pts.append((12 + t * (w - 24), ymap(f), f))

    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    for glow in (True, False):
        paths: dict[int, list[tuple[float, float, float, float]]] = {0: [], 1: [], 2: []}
        for a in range(n):
            z = zone_index(0.5 * (pts[a][2] + pts[a + 1][2]))
            paths[z].append((pts[a][0], pts[a][1], pts[a + 1][0], pts[a + 1][1]))
        for z, segs in paths.items():
            if not segs:
                continue
            ctx.new_path()
            for x0, y0, x1, y1 in segs:
                ctx.move_to(x0, y0)
                ctx.line_to(x1, y1)
            if glow:
                _set(ctx, pal[ZONE_KEYS[z]], pal["trace_alpha"] + 0.02)
                ctx.set_line_width(8.0)
            else:
                _set(ctx, pal[ZONE_KEYS[z]], 1.0)
                ctx.set_line_width(2.6)
            ctx.stroke()
    ctx.restore()


def make_icon(path: str | Path, size: int = 128) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)
    ctx.scale(size / 128.0, size / 128.0)
    draw_logo(ctx, 4, 4, 120, "dark")
    surface.write_to_png(str(path))
    return path


# --------------------------------------------------------------------------- #
#  The report
# --------------------------------------------------------------------------- #

def _card(ctx: cairo.Context, pal: dict, x: float, y: float, w: float, h: float, r: float = 16) -> None:
    _rounded_rect(ctx, x, y, w, h, r)
    _set(ctx, pal["card"])
    ctx.fill_preserve()
    _set(ctx, pal["border"])
    ctx.set_line_width(1)
    ctx.stroke()


def _draw_trace(
    ctx: cairo.Context,
    times: np.ndarray,
    f0: np.ndarray,
    tx,
    ty,
    pal: dict,
) -> None:
    n = f0.size
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)

    i = 0
    while i < n:
        if np.isnan(f0[i]):
            i += 1
            continue
        j = i
        while j + 1 < n and not np.isnan(f0[j + 1]):
            j += 1
        if j == i:
            _set(ctx, pal[ZONE_KEYS[zone_index(float(f0[i]))]], 1.0)
            ctx.new_sub_path()
            ctx.arc(tx(float(times[i])), ty(float(f0[i])), 2.4, 0, TAU)
            ctx.fill()
        else:
            paths: dict[int, list[tuple[float, float, float, float]]] = {0: [], 1: [], 2: []}
            for a in range(i, j):
                z = zone_index(0.5 * (float(f0[a]) + float(f0[a + 1])))
                paths[z].append((tx(float(times[a])), ty(float(f0[a])),
                                 tx(float(times[a + 1])), ty(float(f0[a + 1]))))
            for z, segs in paths.items():
                if not segs:
                    continue
                color = pal[ZONE_KEYS[z]]
                ctx.new_path()
                for x0, y0, x1, y1 in segs:
                    ctx.move_to(x0, y0)
                    ctx.line_to(x1, y1)
                _set(ctx, color, pal["trace_alpha"])
                ctx.set_line_width(7.0)
                ctx.stroke_preserve()
                _set(ctx, color, 1.0)
                ctx.set_line_width(2.5)
                ctx.stroke()
        i = j + 1


def _draw_raw_trace(
    ctx: cairo.Context,
    times: np.ndarray,
    raw_f0: np.ndarray,
    tx,
    ty,
    pal: dict,
) -> None:
    """Uncleaned tracker frames as a faint grey line, with gaps left open."""
    n = min(times.size, raw_f0.size)
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    _set(ctx, pal["muted"], 0.55)
    ctx.set_line_width(1.2)
    i = 0
    while i < n:
        if np.isnan(raw_f0[i]):
            i += 1
            continue
        j = i
        while j + 1 < n and not np.isnan(raw_f0[j + 1]):
            j += 1
        x0, y0 = tx(float(times[i])), ty(float(raw_f0[i]))
        if j == i:
            ctx.new_sub_path()
            ctx.arc(x0, y0, 1.1, 0, TAU)
            ctx.fill()
        else:
            ctx.new_path()
            ctx.move_to(x0, y0)
            for a in range(i + 1, j + 1):
                ctx.line_to(tx(float(times[a])), ty(float(raw_f0[a])))
            ctx.stroke()
        i = j + 1


def draw_report(
    ctx: cairo.Context,
    width: float,
    height: float,
    result: PitchResult,
    *,
    filename: str = "recording",
    theme: str = "dark",
    generated_at: datetime | None = None,
    show_raw: bool = False,
) -> None:
    """Draw the complete report into the rectangle (0, 0, width, height)."""
    pal = THEMES.get(theme, THEMES["dark"])
    generated_at = generated_at or datetime.now()

    ctx.save()
    ctx.scale(width / REPORT_W, height / REPORT_H)

    # ---- background ------------------------------------------------------ #
    _set(ctx, pal["bg"])
    ctx.rectangle(0, 0, REPORT_W, REPORT_H)
    ctx.fill()

    zone_colors = [pal[k] for k in ZONE_KEYS]
    dur = max(result.duration, 0.1)

    # ===================================================================== #
    #  Header
    # ===================================================================== #
    draw_logo(ctx, M, 28, 50, theme)
    draw_text(ctx, M + 64, 52, "Resonance Lab", 28, pal["text"], bold=True)
    draw_text(ctx, M + 64, 76, "Private pitch analysis · nothing is ever played aloud", 13.5, pal["text2"])

    name_shown = _ellipsize(ctx, filename, 17, 700, bold=True)
    draw_text(ctx, REPORT_W - M, 52, name_shown, 17, pal["text"], bold=True, align="right")
    meta = f"{fmt_time(result.duration)} recording · analyzed {generated_at.strftime('%d %b %Y, %H:%M')}"
    draw_text(ctx, REPORT_W - M, 76, meta, 13, pal["text2"], align="right")

    # ===================================================================== #
    #  Stat tiles
    # ===================================================================== #
    tile_y, tile_h, gap = 112.0, 132.0, 18.0
    tile_w = (REPORT_W - 2 * M - 3 * gap) / 4.0
    tiles = [
        ("MEDIAN PITCH", f"{result.median_f0:.0f} Hz", pal["text"],
         f"mean {result.mean_f0:.0f} Hz · min {result.min_f0:.0f} · max {result.max_f0:.0f} Hz"),
        ("VOICE RANGE", f"{result.zone_name} range", zone_colors[result.zone],
         "where your median pitch sits"),
        ("TYPICAL SPREAD", f"{result.p10:.0f}–{result.p90:.0f} Hz", pal["text"],
         "10th–90th percentile of voiced pitch"),
        ("VOICED TIME", fmt_time(result.voiced_seconds), pal["text"],
         f"{result.voiced_ratio * 100:.0f}% of {fmt_time(result.duration)} was voiced"),
    ]
    for k, (label, value, color, sub) in enumerate(tiles):
        x = M + k * (tile_w + gap)
        _card(ctx, pal, x, tile_y, tile_w, tile_h, 16)
        pad = 22.0
        draw_text(ctx, x + pad, tile_y + 33, label, 12, pal["text2"], bold=True)
        draw_text(ctx, x + pad, tile_y + 82, value, 40, color, bold=True, max_width=tile_w - 2 * pad)
        draw_text(ctx, x + pad, tile_y + 110, sub, 12.5, pal["muted"], max_width=tile_w - 2 * pad)

    # Warning notes: one left-aligned block of text under the stat cards,
    # wrapped only at the line breaks already in warning_text.  When notes
    # are present the chart box starts below the whole block (and gets a
    # little shorter) so the notes never overlap it; with no notes the
    # layout is unchanged.
    chart_top = 262.0
    chart_bottom = 708.0
    note_lines = result.warning_text.split("\n") if result.warning_text else []
    if note_lines:
        note_top = tile_y + tile_h + WARNING_TOP_GAP
        for i, line in enumerate(note_lines):
            baseline = note_top + WARNING_FONT_SIZE + i * WARNING_LINE_HEIGHT
            draw_text(ctx, M, baseline, line, WARNING_FONT_SIZE, pal["text2"],
                      max_width=REPORT_W - 2 * M)
        last_baseline = note_top + WARNING_FONT_SIZE + (len(note_lines) - 1) * WARNING_LINE_HEIGHT
        note_bottom = last_baseline + 4.0  # room for descenders
        chart_top = note_bottom + WARNING_BOTTOM_GAP

    # ===================================================================== #
    #  Main pitch-over-time chart
    # ===================================================================== #
    cx0, cy0, cw, ch = float(M), chart_top, REPORT_W - 2.0 * M, chart_bottom - chart_top
    _card(ctx, pal, cx0, cy0, cw, ch, 18)
    draw_text(ctx, cx0 + 26, cy0 + 35, "Pitch over time", 17, pal["text"], bold=True)
    draw_text(ctx, cx0 + cw - 26, cy0 + 35, f"median {result.median_f0:.0f} Hz (dashed line)",
              12.5, pal["text2"], align="right")

    pl, pr = cx0 + 78.0, cx0 + cw - 26.0 - 118.0
    pt, pb = cy0 + 56.0, cy0 + ch - 38.0
    pw, ph = pr - pl, pb - pt

    def ty(f: float) -> float:
        fc = min(max(f, PLOT_F0_MIN), PLOT_F0_MAX)
        return pb - (fc - PLOT_F0_MIN) / (PLOT_F0_MAX - PLOT_F0_MIN) * ph

    # plot background (clipped, rounded)
    _rounded_rect(ctx, pl, pt, pw, ph, 10)
    _set(ctx, pal["card2"])
    ctx.fill_preserve()
    _set(ctx, pal["border"], 0.9)
    ctx.set_line_width(1)
    ctx.stroke()

    ctx.save()
    _rounded_rect(ctx, pl, pt, pw, ph, 10)
    ctx.clip()

    # zone bands
    for zi, (_, lo, hi) in enumerate(ZONES):
        y1, y2 = ty(hi), ty(lo)
        _set(ctx, zone_colors[zi], pal["zone_alpha"])
        ctx.rectangle(pl, y1, pw, y2 - y1)
        ctx.fill()

    # horizontal grid (labels are drawn after the clip is released)
    ylabels: list[tuple[float, str]] = []
    for tick in (80, 120, 160, 200, 240, 280, 320, 360):
        y = ty(tick)
        ylabels.append((y, f"{tick}"))
        if tick not in (360,):
            _set(ctx, pal["grid"])
            ctx.set_line_width(1)
            ctx.move_to(pl, y)
            ctx.line_to(pr, y)
            ctx.stroke()

    # zone boundaries
    for zi, edge in enumerate((ZONES[0][2], ZONES[1][2])):
        y = ty(edge)
        _set(ctx, zone_colors[zi], 0.45)
        ctx.set_line_width(1.2)
        ctx.move_to(pl, y)
        ctx.line_to(pr, y)
        ctx.stroke()

    # vertical time grid (labels are drawn after the clip is released)
    xlabels: list[tuple[float, str, str]] = []
    step = _choose_step(dur)
    k = 0
    while k * step <= dur + 1e-6:
        t = k * step
        x = pl + (t / dur) * pw
        _set(ctx, pal["grid"])
        ctx.set_line_width(1)
        ctx.move_to(x, pt)
        ctx.line_to(x, pb)
        ctx.stroke()
        label = _axis_time(t, step)
        if x - pl < 24:
            xlabels.append((max(pl + 2, x), label, "left"))
        elif pr - x < 24:
            xlabels.append((min(pr - 2, x), label, "right"))
        else:
            xlabels.append((x, label, "center"))
        k += 1
    if k <= 1:
        xlabels.append((pr, _axis_time(dur, step), "right"))

    # trace
    times, f0 = result.times, result.f0
    if f0.size > 4000:
        times, f0 = _decimate(times, f0, 4000)

    def tx(t: float) -> float:
        return pl + min(max(t / dur, 0.0), 1.0) * pw

    # The raw overlay is never decimated: glitches must stay visible.
    if show_raw and result.raw_f0 is not None:
        _draw_raw_trace(ctx, result.times, result.raw_f0, tx, ty, pal)

    _draw_trace(ctx, times, f0, tx, ty, pal)

    # median line
    ymed = ty(result.median_f0)
    ctx.set_dash([7.0, 5.0])
    _set(ctx, pal["accent"], 0.95)
    ctx.set_line_width(1.6)
    ctx.move_to(pl, ymed)
    ctx.line_to(pr, ymed)
    ctx.stroke()
    ctx.set_dash([])
    ctx.restore()  # end plot clip

    # axis labels (outside the plot clip)
    for y, label in ylabels:
        draw_text(ctx, pl - 12, y, label, 12.5, pal["muted"], align="right", valign="middle")
    # zone labels in the right-hand gutter, centred on their band
    gutter_w = cx0 + cw - 26.0 - (pr + 14.0)
    for zi, (name, lo, hi) in enumerate(ZONES):
        yc = (ty(hi) + ty(lo)) / 2.0
        draw_text(ctx, pr + 14.0, yc - 6.5, name.upper(), 11.5, zone_colors[zi],
                  bold=True, valign="middle", max_width=gutter_w)
        draw_text(ctx, pr + 14.0, yc + 8.5, f"{lo:.0f}–{hi:.0f} Hz", 11.5, pal["muted"],
                  valign="middle", max_width=gutter_w)
    for x, label, align in xlabels:
        if align == "left":
            draw_text(ctx, x, pb + 22, label, 12.5, pal["muted"])
        elif align == "right":
            draw_text(ctx, x, pb + 22, label, 12.5, pal["muted"], align="right")
        else:
            draw_text(ctx, x, pb + 22, label, 12.5, pal["muted"], align="center")

    # median chip in the left gutter
    med_txt = f"{result.median_f0:.0f}"
    tw = _text_width(ctx, med_txt, 12, bold=True)
    chip_w, chip_h = tw + 14, 20
    chip_x = pl - 10 - chip_w
    chip_y = min(max(ymed - chip_h / 2.0, pt - 4), pb - chip_h + 4)
    _rounded_rect(ctx, chip_x, chip_y, chip_w, chip_h, 6)
    _set(ctx, pal["accent"])
    ctx.fill()
    draw_text(ctx, chip_x + chip_w / 2.0, chip_y + chip_h / 2.0, med_txt, 12,
              pal["on_accent"], bold=True, align="center", valign="middle")

    # ===================================================================== #
    #  Bottom row: distribution histogram + range mix
    # ===================================================================== #
    by0, bh = 726.0, 226.0

    # ---- left card: histogram ------------------------------------------- #
    hx, hw = float(M), 880.0
    _card(ctx, pal, hx, by0, hw, bh, 18)
    draw_text(ctx, hx + 24, by0 + 34, "Pitch distribution", 17, pal["text"], bold=True)
    draw_text(ctx, hx + hw - 24, by0 + 34, "share of voiced frames · 10 Hz bins", 12, pal["text2"], align="right")

    hl, hr = hx + 70.0, hx + hw - 24.0
    ht, hb = by0 + 58.0, by0 + bh - 36.0
    hph, hpw = hb - ht, hr - hl

    edges = np.arange(PLOT_F0_MIN, PLOT_F0_MAX + 0.001, 10.0)
    voiced = result.voiced_f0
    clipped = np.clip(voiced, PLOT_F0_MIN, PLOT_F0_MAX - 1e-6)
    counts, _ = np.histogram(clipped, bins=edges)
    pct = counts.astype(np.float64) / max(voiced.size, 1) * 100.0
    ymax = _nice_ceil(float(pct.max()) if pct.size else 1.0)
    if ymax < 1.0:
        ymax = 1.0

    def hy(v: float) -> float:
        return hb - (v / ymax) * hph

    decimals = 0 if ymax >= 4 else 1
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        val = ymax * frac
        y = hy(val)
        if frac > 0:
            _set(ctx, pal["grid"])
            ctx.set_line_width(1)
            ctx.move_to(hl, y)
            ctx.line_to(hr, y)
            ctx.stroke()
        draw_text(ctx, hl - 10, y, f"{val:.{decimals}f}%", 11.5, pal["muted"], align="right", valign="middle")

    bin_w = hpw / (len(edges) - 1)
    for bi, cnt in enumerate(counts):
        if cnt <= 0:
            continue
        x = hl + bi * bin_w + 1.6
        w_bar = bin_w - 3.2
        h_bar = max(1.5, float(pct[bi]) / ymax * hph)
        center = 0.5 * (edges[bi] + edges[bi + 1])
        in_band = any(lo <= center < hi for _, lo, hi in ZONES)
        color = zone_colors[zone_index(float(center))] if in_band else pal["muted"]
        _top_rounded_rect(ctx, x, hb - h_bar, w_bar, h_bar, 3.5)
        _set(ctx, color, 0.95)
        ctx.fill()

    # median marker on the histogram
    xm = hl + (min(max(result.median_f0, PLOT_F0_MIN), PLOT_F0_MAX) - PLOT_F0_MIN) / (PLOT_F0_MAX - PLOT_F0_MIN) * hpw
    ctx.set_dash([5.0, 4.0])
    _set(ctx, pal["accent"], 0.95)
    ctx.set_line_width(1.5)
    ctx.move_to(xm, ht)
    ctx.line_to(xm, hb)
    ctx.stroke()
    ctx.set_dash([])

    # x ticks
    for tick in (80, 120, 160, 200, 240, 280, 320, 360):
        x = hl + (tick - PLOT_F0_MIN) / (PLOT_F0_MAX - PLOT_F0_MIN) * hpw
        if tick == 360:
            draw_text(ctx, hr, hb + 20, f"{tick} Hz", 12, pal["muted"], align="right")
        else:
            draw_text(ctx, x, hb + 20, f"{tick}", 12, pal["muted"], align="center")

    # ---- right card: range mix ------------------------------------------ #
    rx, rw = hx + hw + 18.0, REPORT_W - M - (hx + hw + 18.0)
    _card(ctx, pal, rx, by0, rw, bh, 18)
    x0 = rx + 24.0
    draw_text(ctx, x0, by0 + 34, "Where your voice sits", 17, pal["text"], bold=True)
    draw_text(ctx, rx + rw - 24, by0 + 34, "share of voiced time per range", 12, pal["text2"], align="right")

    for zi, (name, lo, hi) in enumerate(ZONES):
        cyc = by0 + 74.0 + zi * 41.0
        color = zone_colors[zi]
        share = result.zone_shares[zi]
        if zi == result.zone:
            _rounded_rect(ctx, x0 - 12, cyc - 17, rw - 24 + 12, 34, 10)
            _set(ctx, color, 0.07)
            ctx.fill_preserve()
            _set(ctx, color, 0.55)
            ctx.set_line_width(1.2)
            ctx.stroke()

        # dot
        _set(ctx, color)
        ctx.new_sub_path()
        ctx.arc(x0 + 6, cyc, 5.5, 0, TAU)
        ctx.fill()

        wn = draw_text(ctx, x0 + 22, cyc, name, 15.5, pal["text"], bold=True, valign="middle")
        wr = draw_text(ctx, x0 + 22 + wn + 9, cyc, f"{lo:.0f}–{hi:.0f} Hz", 12.5, pal["muted"], valign="middle")

        # bar
        tx0 = x0 + 22 + wn + 9 + wr + 16
        tx1 = rx + rw - 24 - 62
        tw_bar = max(40.0, tx1 - tx0)
        _rounded_rect(ctx, tx0, cyc - 4.5, tw_bar, 9, 4.5)
        _set(ctx, pal["track"])
        ctx.fill()
        if share > 0:
            fw = max(9.0, share * tw_bar)
            _rounded_rect(ctx, tx0, cyc - 4.5, min(fw, tw_bar), 9, 4.5)
            _set(ctx, color)
            ctx.fill()

        draw_text(ctx, rx + rw - 24, cyc, f"{share * 100:.0f}%", 17, color, bold=True, align="right", valign="middle")

    dom = int(np.argmax(result.zone_shares))
    insight = (f"Most of your voiced time ({result.zone_shares[dom] * 100:.0f}%) "
               f"lands in the {ZONES[dom][0]} range.")
    draw_text(ctx, x0, by0 + bh - 16, insight, 13, pal["text2"], max_width=rw - 48)

    # ===================================================================== #
    #  Footer
    # ===================================================================== #
    draw_text(ctx, M, 978, "Analyzed on this device — nothing was played aloud or uploaded.", 12.5, pal["muted"])
    draw_text(ctx, REPORT_W - M, 978,
              "Pitch is only one part of how a voice is perceived · self-monitoring tool, not a medical diagnosis",
              12.5, pal["muted"], align="right")

    ctx.restore()


def draw_report_surface(
    result: PitchResult,
    *,
    filename: str = "recording",
    theme: str = "dark",
    generated_at: datetime | None = None,
    width: int = REPORT_W,
    height: int = REPORT_H,
    show_raw: bool = False,
) -> cairo.ImageSurface:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    ctx = cairo.Context(surface)
    draw_report(ctx, width, height, result, filename=filename, theme=theme,
                generated_at=generated_at, show_raw=show_raw)
    surface.flush()
    return surface


def report_png_bytes(
    result: PitchResult,
    *,
    filename: str = "recording",
    theme: str = "dark",
    generated_at: datetime | None = None,
    width: int = REPORT_W,
    height: int = REPORT_H,
    show_raw: bool = False,
) -> bytes:
    """Render the report in memory (used for the web page's raw-track view)."""
    surface = draw_report_surface(result, filename=filename, theme=theme,
                                  generated_at=generated_at, width=width,
                                  height=height, show_raw=show_raw)
    buf = io.BytesIO()
    surface.write_to_png(buf)
    return buf.getvalue()


def render_report_png(
    path: str | Path,
    result: PitchResult,
    *,
    filename: str = "recording",
    theme: str = "dark",
    generated_at: datetime | None = None,
    width: int = REPORT_W,
    height: int = REPORT_H,
    show_raw: bool = False,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    surface = draw_report_surface(result, filename=filename, theme=theme,
                                  generated_at=generated_at, width=width, height=height,
                                  show_raw=show_raw)
    tmp = path.with_name(path.name + ".tmp")
    surface.write_to_png(str(tmp))
    os.replace(tmp, path)
    return path
