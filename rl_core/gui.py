"""GTK3 desktop interface for Resonance Lab.

Select (or drag & drop) a voice/video file -> it is decoded, analysed,
converted to MP3 when needed and rendered as a PNG report.  The app never
touches an audio output device: nothing is played aloud.
"""
from __future__ import annotations

import html
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import cairo  # noqa: E402

from . import APP_NAME, network, render, web  # noqa: E402
from .media import SUPPORTED_EXTENSIONS  # noqa: E402
from .pipeline import Report, SessionFiles, analyze_file  # noqa: E402
from .settings import BASE_DIR, load_settings, save_settings  # noqa: E402

ICON_PATH = BASE_DIR / "assets" / "icon.png"

# Extra widget colours that are not part of the report palette.
UI = {
    "dark": {
        # AMOLED: neutral graphite controls on true black
        "btn_bg": "#111111", "btn_hover": "#1f1f1f", "btn_text": "#f5f5f5",
        "chip_bg": "#0d0d0d", "sel_bg": "#242424",
        "accent_hover": "#d2a2ff", "accent_active": "#aa74f0",
        "ok": "#4ade80", "err": "#ff7b7b",
        "backdrop": "rgba(0, 0, 0, 0.72)",
        "copy_bg": "#15803d",
    },
    "light": {
        "btn_bg": "#ffffff", "btn_hover": "#eef2fa", "btn_text": "#22304a",
        "chip_bg": "#f1f4fa", "sel_bg": "#dfe6f5",
        "accent_hover": "#0c8a78", "accent_active": "#0a7566",
        "ok": "#0c8574", "err": "#c8323c",
        "backdrop": "rgba(14, 22, 40, 0.42)",
        "copy_bg": "#15803d",
    },
}

_TAG_RE = re.compile(r"<[^>]+>")


def _build_css(theme: str) -> str:
    p = render.THEMES[theme]
    u = UI[theme]
    return f"""
    window.vs {{ background-color: {p['bg']}; }}
    .vs-root {{ background-color: {p['bg']}; }}
    .header {{ background-color: {p['card']}; border-bottom: 1px solid {p['border']}; padding: 10px 18px; }}
    .brand-title {{ color: {p['text']}; font-size: 19px; font-weight: bold; }}
    .brand-sub {{ color: {p['text2']}; font-size: 12px; }}
    .statusbar {{ background-color: {p['bg']}; padding: 8px 22px 2px 22px; }}
    .status-info {{ color: {p['text2']}; font-size: 13px; }}
    .status-ok {{ color: {u['ok']}; font-size: 13px; }}
    .status-err {{ color: {u['err']}; font-size: 13px; font-weight: bold; }}
    button.primary-btn {{ background-image: none; background-color: {p['accent']}; color: {p['on_accent']};
        font-weight: bold; font-size: 15px; padding: 11px 26px; border-radius: 12px; border: none;
        box-shadow: none; text-shadow: none; }}
    button.primary-btn:hover {{ background-image: none; background-color: {u['accent_hover']}; }}
    button.primary-btn:active {{ background-image: none; background-color: {u['accent_active']}; }}
    button.primary-btn.small {{ font-size: 13px; padding: 7px 16px; border-radius: 9px; }}
    button.ghost {{ background-image: none; background-color: {u['btn_bg']}; color: {u['btn_text']};
        font-size: 13px; padding: 6px 12px; border-radius: 8px; border: 1px solid {p['border']};
        box-shadow: none; text-shadow: none; }}
    button.ghost:hover {{ background-image: none; background-color: {u['btn_hover']}; }}
    button.ghost:disabled {{ color: {p['muted']}; background-image: none; background-color: {u['btn_bg']}; }}
    button.ghost:checked {{ background-image: none; background-color: {p['accent']}; color: {p['on_accent']};
        font-weight: bold; border-color: {p['accent']}; }}
    button.ghost:checked:hover {{ background-image: none; background-color: {u['accent_hover']}; }}
    .lan-backdrop {{ background-color: {u['backdrop']}; }}
    .lan-card {{ background-color: {p['card']}; border: 1px solid {p['border']};
        border-radius: 16px; padding: 18px 22px 20px 22px; }}
    .lan-title {{ color: {p['text']}; font-size: 16px; font-weight: bold; }}
    .lan-note {{ color: {p['muted']}; font-size: 12px; }}
    .lan-label {{ color: {p['text2']}; font-size: 12.5px; font-weight: bold; }}
    entry.lan-url {{ background-image: none; background-color: {u['chip_bg']}; color: {p['text']};
        border: 1px solid {p['border']}; border-radius: 7px; padding: 3px 8px;
        font-family: monospace; font-size: 12.5px; min-height: 24px; box-shadow: none; }}
    button.lan-close {{ background-image: none; background-color: transparent; color: {p['text2']};
        border: 1px solid transparent; border-radius: 8px; padding: 1px 10px; font-size: 16px;
        font-weight: bold; min-height: 0; min-width: 0; box-shadow: none; text-shadow: none; }}
    button.lan-close:hover {{ background-image: none; background-color: {u['btn_hover']};
        color: {p['text']}; border-color: {p['border']}; }}
    .theme-toggle button {{ background-image: none; background-color: {u['btn_bg']}; color: {p['text2']};
        font-size: 12.5px; padding: 5px 13px; border: 1px solid {p['border']}; box-shadow: none; text-shadow: none; }}
    .theme-toggle button:checked {{ background-image: none; background-color: {u['sel_bg']}; color: {p['text']}; font-weight: bold; }}
    .theme-toggle button:hover {{ background-image: none; }}
    .heading {{ color: {p['text']}; font-size: 23px; font-weight: bold; }}
    .body {{ color: {p['text2']}; font-size: 14.5px; }}
    .hint {{ color: {p['muted']}; font-size: 12.5px; }}
    .chip {{ background-color: {u['chip_bg']}; color: {p['text2']}; border: 1px solid {p['border']};
        border-radius: 999px; padding: 5px 13px; font-size: 12px; }}
    """


def _tildify(path: Path | str) -> str:
    try:
        return "~/" + str(Path(path).expanduser().resolve().relative_to(Path.home()))
    except Exception:
        return str(path)


def _esc(s: str) -> str:
    return GLib.markup_escape_text(s)


def _plain(markup: str) -> str:
    return html.unescape(_TAG_RE.sub("", markup))


# --------------------------------------------------------------------------- #
#  Small cairo widgets
# --------------------------------------------------------------------------- #

class LogoArt(Gtk.DrawingArea):
    def __init__(self, app: "ResonanceLabWindow", size: int = 40):
        super().__init__()
        self.app = app
        self.size = size
        self.set_size_request(size, size)
        self.connect("draw", self._on_draw)

    def _on_draw(self, _w, ctx):
        render.draw_logo(ctx, 0, 0, self.size, self.app.theme)
        return True


class HeroArt(Gtk.DrawingArea):
    def __init__(self, app: "ResonanceLabWindow", w: int = 480, h: int = 116):
        super().__init__()
        self.app = app
        self.set_size_request(w, h)
        self.connect("draw", self._on_draw)

    def _on_draw(self, _w, ctx):
        alloc = self.get_allocation()
        render.draw_hero(ctx, alloc.width, alloc.height, self.app.theme)
        return True


class ReportView(Gtk.DrawingArea):
    """Shows the rendered report card scaled to fit the widget."""

    def __init__(self):
        super().__init__()
        self.report: Report | None = None
        self.theme = "dark"
        self._surface: cairo.ImageSurface | None = None
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_size_request(480, 300)
        self.connect("draw", self._on_draw)

    def set_report(self, report: Report | None, theme: str):
        self.report = report
        self.theme = theme
        self._surface = None
        self.queue_draw()

    def set_theme(self, theme: str):
        if theme != self.theme:
            self.theme = theme
            self._surface = None
            self.queue_draw()

    def _ensure_surface(self) -> cairo.ImageSurface | None:
        if self._surface is None and self.report is not None:
            self._surface = render.draw_report_surface(
                self.report.result,
                filename=self.report.source.name,
                theme=self.theme,
                generated_at=self.report.generated_at,
            )
        return self._surface

    def _on_draw(self, _w, ctx):
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        pal = render.THEMES[self.theme]
        r, g, b = render._rgb(pal["bg"])
        ctx.set_source_rgb(r, g, b)
        ctx.paint()
        surface = self._ensure_surface()
        if surface is None or w <= 0 or h <= 0:
            return False
        scale = min(w / render.REPORT_W, h / render.REPORT_H)
        rw, rh = render.REPORT_W * scale, render.REPORT_H * scale
        ox, oy = (w - rw) / 2.0, (h - rh) / 2.0
        ctx.save()
        ctx.translate(ox, oy)
        ctx.scale(scale, scale)
        ctx.set_source_surface(surface, 0, 0)
        ctx.get_source().set_filter(cairo.FILTER_GOOD)
        ctx.paint()
        ctx.restore()
        return True


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #

class ResonanceLabWindow(Gtk.Window):
    def __init__(self, settings: dict, theme_override: str | None = None):
        super().__init__(title=f"{APP_NAME} — Private Pitch Analyzer")
        self.settings = settings
        self.theme = theme_override if theme_override in ("dark", "light") else settings.get("theme", "dark")
        self.output_dir = Path(settings.get("output_dir", str(BASE_DIR / "output"))).expanduser()
        self.report: Report | None = None
        self.session = SessionFiles()      # auto-saved outputs, wiped on close
        self._job = 0
        self._last_dir: Path | None = None
        self._syncing_theme = False
        self._web_server: web.ResonanceLabWebServer | None = None
        self._web_thread: threading.Thread | None = None
        self._syncing_lan = False

        self.set_default_size(1220, 730)
        self.set_size_request(960, 640)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.get_style_context().add_class("vs")

        if ICON_PATH.exists():
            try:
                self.set_icon_from_file(str(ICON_PATH))
            except GLib.Error:
                pass

        self._css_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self._build_ui()
        self._apply_theme(self.theme, persist=False)

        # LAN is a saved setting: re-open it (and show its address popup) at startup.
        if settings.get("remote_access"):
            self._sync_lan_button(True)
            if not self._enable_lan(persist=False):
                self._sync_lan_button(False)

        # Drag & drop anywhere on the window
        self.drag_dest_set(
            Gtk.DestDefaults.ALL,
            [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
            Gdk.DragAction.COPY,
        )
        self.connect("drag-data-received", self._on_drop)
        self.connect("key-press-event", self._on_key_press)
        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, _widget) -> None:
        """Closing the app stops LAN access and wipes every output it generated."""
        try:
            self._disable_lan(persist=False, announce=False)
        finally:
            try:
                self.session.purge()
            finally:
                Gtk.main_quit()

    # ------------------------------------------------------------------ UI -- #
    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.get_style_context().add_class("vs-root")
        self.overlay = Gtk.Overlay()
        self.overlay.add(root)
        self.add(self.overlay)

        # ---- header ------------------------------------------------------ #
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.get_style_context().add_class("header")
        root.pack_start(header, False, False, 0)

        self.logo = LogoArt(self, 40)
        header.pack_start(self.logo, False, False, 0)

        brand = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        brand.set_valign(Gtk.Align.CENTER)
        title = Gtk.Label(label=APP_NAME, xalign=0)
        title.get_style_context().add_class("brand-title")
        sub = Gtk.Label(label="Private pitch analysis · nothing is ever played aloud", xalign=0)
        sub.get_style_context().add_class("brand-sub")
        brand.pack_start(title, False, False, 0)
        brand.pack_start(sub, False, False, 0)
        header.pack_start(brand, False, False, 0)
        header.pack_start(Gtk.Box(hexpand=True), True, True, 0)

        toggle_box = Gtk.Box(spacing=0)
        toggle_box.get_style_context().add_class("linked")
        toggle_box.get_style_context().add_class("theme-toggle")
        self.btn_dark = Gtk.ToggleButton(label="Dark")
        self.btn_light = Gtk.ToggleButton(label="Light")
        self.btn_dark.set_tooltip_text("Dark mode report")
        self.btn_light.set_tooltip_text("Light mode report")
        toggle_box.pack_start(self.btn_dark, False, False, 0)
        toggle_box.pack_start(self.btn_light, False, False, 0)
        self.btn_dark.connect("toggled", self._on_theme_toggled, "dark")
        self.btn_light.connect("toggled", self._on_theme_toggled, "light")
        header.pack_start(toggle_box, False, False, 4)

        self.btn_remote = Gtk.ToggleButton(label="LAN: OFF")
        self.btn_remote.get_style_context().add_class("ghost")
        self.btn_remote.set_valign(Gtk.Align.CENTER)
        self.btn_remote.set_tooltip_text(
            "LAN access: let your phone or another device open the web interface over your "
            "local network or Tailscale — handy for recording with its microphone"
        )
        self.btn_remote.connect("toggled", self._on_lan_toggled)
        header.pack_start(self.btn_remote, False, False, 0)

        self.btn_addresses = self._ghost_button("Addresses…", "Show the LAN addresses again")
        self.btn_addresses.set_no_show_all(True)
        self.btn_addresses.connect("clicked", lambda *_: self._show_lan_popup())
        header.pack_start(self.btn_addresses, False, False, 0)

        self.btn_output = self._ghost_button("Output…", "Choose where MP3 and PNG files are saved")
        self.btn_output.connect("clicked", self._on_choose_output)
        header.pack_start(self.btn_output, False, False, 0)

        self.btn_open_folder = self._ghost_button("Open folder", "Open the output folder")
        self.btn_open_folder.connect("clicked", self._on_open_folder)
        header.pack_start(self.btn_open_folder, False, False, 0)

        # ---- status bar -------------------------------------------------- #
        self.status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.status_box.get_style_context().add_class("statusbar")
        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        self.status_box.pack_start(self.spinner, False, False, 0)
        self.status_label = Gtk.Label(xalign=0, hexpand=True)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_box.pack_start(self.status_label, True, True, 0)
        root.pack_start(self.status_box, False, False, 0)

        # ---- pages ------------------------------------------------------- #
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(180)
        root.pack_start(self.stack, True, True, 0)

        self.stack.add_named(self._build_start_page(), "start")
        self.stack.add_named(self._build_result_page(), "result")
        self.stack.set_visible_child_name("start")

        self._set_status(_esc("Ready — choose a voice file to analyse."), "info", spinner=False)

        # ---- LAN address popup (in-app overlay, hidden until LAN is on) -- #
        self._build_lan_popup()
        self.overlay.add_overlay(self.lan_backdrop)

    def _build_lan_popup(self) -> None:
        self.lan_backdrop = Gtk.EventBox()
        self.lan_backdrop.get_style_context().add_class("lan-backdrop")
        self.lan_backdrop.set_no_show_all(True)

        self.lan_wrap = Gtk.Grid()
        self.lan_wrap.set_hexpand(True)
        self.lan_wrap.set_vexpand(True)

        self.lan_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.lan_card.get_style_context().add_class("lan-card")
        self.lan_card.set_hexpand(True)
        self.lan_card.set_vexpand(True)
        self.lan_card.set_halign(Gtk.Align.CENTER)
        self.lan_card.set_valign(Gtk.Align.CENTER)
        self.lan_card.set_size_request(640, -1)
        self.lan_card.set_margin_start(16)
        self.lan_card.set_margin_end(16)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.lan_title = Gtk.Label(
            label="LAN: ON — open one of these addresses on your phone or another device",
            xalign=0,
        )
        self.lan_title.get_style_context().add_class("lan-title")
        self.lan_title.set_line_wrap(True)
        self.lan_title.set_max_width_chars(52)
        self.lan_title.set_hexpand(True)
        head.pack_start(self.lan_title, True, True, 0)
        self.btn_lan_close = Gtk.Button(label="✕")
        self.btn_lan_close.get_style_context().add_class("lan-close")
        self.btn_lan_close.set_tooltip_text("Close (LAN stays on)")
        self.btn_lan_close.set_valign(Gtk.Align.START)
        self.btn_lan_close.connect("clicked", lambda *_: self._close_lan_popup())
        head.pack_start(self.btn_lan_close, False, False, 0)
        self.lan_card.pack_start(head, False, False, 0)

        self.lan_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.lan_card.pack_start(self.lan_rows, False, False, 0)

        self.lan_note = Gtk.Label(xalign=0, wrap=True, max_width_chars=72)
        self.lan_note.get_style_context().add_class("lan-note")
        self.lan_card.pack_start(self.lan_note, False, False, 0)

        hint = Gtk.Label(
            label="Closing this panel keeps LAN on — switch it off with the “LAN: ON” button.",
            xalign=0,
        )
        hint.get_style_context().add_class("lan-note")
        self.lan_card.pack_start(hint, False, False, 0)

        self.lan_wrap.attach(self.lan_card, 0, 0, 1, 1)
        self.lan_backdrop.add(self.lan_wrap)

    def _ghost_button(self, label: str, tip: str) -> Gtk.Button:
        b = Gtk.Button(label=label)
        b.get_style_context().add_class("ghost")
        b.set_valign(Gtk.Align.CENTER)
        b.set_tooltip_text(tip)
        return b

    def _build_start_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        page.set_margin_start(24)
        page.set_margin_end(24)
        page.set_margin_bottom(16)

        self.hero = HeroArt(self, 480, 116)
        page.pack_start(self.hero, False, False, 0)

        heading = Gtk.Label(label="Check your voice pitch — privately.")
        heading.get_style_context().add_class("heading")
        heading.set_margin_top(6)
        page.pack_start(heading, False, False, 0)

        body = Gtk.Label(label=(
            "Pick a voice or video file. Resonance Lab measures your pitch on this device "
            "and saves a PNG graph — nothing is ever played aloud."
        ))
        body.get_style_context().add_class("body")
        body.set_line_wrap(True)
        body.set_max_width_chars(64)
        body.set_justify(Gtk.Justification.CENTER)
        page.pack_start(body, False, False, 0)

        self.btn_choose = Gtk.Button(label="Choose a voice file…")
        self.btn_choose.get_style_context().add_class("primary-btn")
        self.btn_choose.set_halign(Gtk.Align.CENTER)
        self.btn_choose.set_margin_top(8)
        self.btn_choose.set_tooltip_text("Pick an audio or video recording to analyse")
        self.btn_choose.connect("clicked", self._on_choose_file)
        page.pack_start(self.btn_choose, False, False, 0)

        hint = Gtk.Label(label="or drag and drop a file here  ·  MP4 · MOV · MP3 · WAV · M4A · OGG · FLAC · WEBM")
        hint.get_style_context().add_class("hint")
        page.pack_start(hint, False, False, 0)

        chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        chips.set_halign(Gtk.Align.CENTER)
        chips.set_margin_top(4)
        for text in ("✓  Never played aloud", "✓  100% on this device",
                     "✓  MP4 → MP3 automatic", "✓  Outputs wiped on close"):
            chip = Gtk.Label(label=text)
            chip.get_style_context().add_class("chip")
            chips.pack_start(chip, False, False, 0)
        page.pack_start(chips, False, False, 0)
        return page

    def _build_result_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        page.set_margin_start(18)
        page.set_margin_end(18)
        page.set_margin_top(0)
        page.set_margin_bottom(14)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hint = Gtk.Label(label=(
            "Temporary outputs — deleted when you close Resonance Lab. "
            "Use “Save PNG as…” to keep a copy."
        ))
        hint.get_style_context().add_class("hint")
        hint.set_ellipsize(Pango.EllipsizeMode.END)
        hint.set_xalign(0)
        hint.set_hexpand(True)
        hint.set_margin_end(10)
        row.pack_start(hint, True, True, 0)
        self.btn_save_as = self._ghost_button("Save PNG as…", "Save a permanent copy of the graph report anywhere")
        self.btn_save_as.set_sensitive(False)
        self.btn_save_as.connect("clicked", self._on_save_as)
        row.pack_start(self.btn_save_as, False, False, 0)
        self.btn_again = Gtk.Button(label="Choose another file…")
        self.btn_again.get_style_context().add_class("primary-btn")
        self.btn_again.get_style_context().add_class("small")
        self.btn_again.connect("clicked", self._on_choose_file)
        row.pack_start(self.btn_again, False, False, 0)
        page.pack_start(row, False, False, 0)

        self.report_view = ReportView()
        page.pack_start(self.report_view, True, True, 0)
        return page

    # --------------------------------------------------------------- theme -- #
    def _on_theme_toggled(self, btn: Gtk.ToggleButton, name: str) -> None:
        if self._syncing_theme:
            return
        if btn.get_active():
            self._apply_theme(name, persist=True)
        else:
            # keep one of the two buttons always selected
            if self.theme == name:
                self._syncing_theme = True
                btn.set_active(True)
                self._syncing_theme = False

    def _apply_theme(self, name: str, persist: bool) -> None:
        self.theme = name
        self._css_provider.load_from_data(_build_css(name).encode("utf-8"))
        try:
            Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", name == "dark")
        except Exception:
            pass
        self._syncing_theme = True
        self.btn_dark.set_active(name == "dark")
        self.btn_light.set_active(name == "light")
        self._syncing_theme = False
        self.logo.queue_draw()
        self.hero.queue_draw()
        self.report_view.set_theme(name)
        if self._web_server is not None:
            web.apply_theme(self._web_server, name)

        if persist:
            self.settings["theme"] = name
            save_settings(self.settings)
            # keep the auto-saved PNG in sync with the chosen preference
            if self.report is not None and self.report.png_path is not None:
                try:
                    render.render_report_png(
                        self.report.png_path, self.report.result,
                        filename=self.report.source.name, theme=name,
                        generated_at=self.report.generated_at,
                    )
                    self._show_done_status(self.report, note=f"report re-saved in {name} theme")
                except OSError as exc:
                    self._set_status(_esc(f"Could not update {self.report.png_path.name}: {exc}"), "err")

    # --------------------------------------------------------------- LAN -- #
    def _on_lan_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_lan:
            return
        if btn.get_active():
            if not self._enable_lan(persist=True):
                self._sync_lan_button(False)
        else:
            self._disable_lan(persist=True, announce=True)

    def _sync_lan_button(self, on: bool) -> None:
        self._syncing_lan = True
        try:
            self.btn_remote.set_active(on)
            self.btn_remote.set_label("LAN: ON" if on else "LAN: OFF")
        finally:
            self._syncing_lan = False

    def _enable_lan(self, persist: bool) -> bool:
        if self._web_server is not None:
            self._sync_lan_button(True)
            self._show_lan_popup()
            return True
        try:
            server = web.make_server(
                port=web.DEFAULT_PORT, output_dir=self.output_dir,
                theme=self.theme, remote_access=True,
            )
        except OSError as exc:
            self._set_status(_esc(f"✕ Could not enable LAN access: {exc}"), "err")
            return False
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.1},
            daemon=True, name="resonance-lab-lan-web",
        )
        self._web_server = server
        self._web_thread = thread
        thread.start()
        self._sync_lan_button(True)
        self.btn_addresses.show()
        if persist:
            self.settings["remote_access"] = True
            save_settings(self.settings)
        self._show_lan_popup()
        if persist:
            self._set_status(
                _esc("LAN is on — open an address from the popup on your phone or another device."),
                "ok",
            )
        return True

    def _disable_lan(self, persist: bool, announce: bool) -> None:
        server, thread = self._web_server, self._web_thread
        self._web_server = None
        self._web_thread = None
        removed = 0
        if server is not None:
            try:
                removed = web.stop_server(server, thread)
            except Exception as exc:  # noqa: BLE001
                if announce:
                    self._set_status(_esc(f"Could not stop the web server cleanly: {exc}"), "err")
        self._sync_lan_button(False)
        self.btn_addresses.hide()
        self.lan_backdrop.hide()
        if persist:
            self.settings["remote_access"] = False
            save_settings(self.settings)
        if announce:
            note = f" ({removed} temporary web output file(s) deleted)" if removed else ""
            self._set_status(_esc(f"LAN is off — the web server stopped{note}."), "ok")

    def _show_lan_popup(self, *_args) -> None:
        if self._web_server is None:
            return
        self._refresh_lan_popup()
        # lan_backdrop has no_show_all set (so the window's show_all never
        # reveals it while off), so show it and its children explicitly.
        self.lan_wrap.show_all()
        self.lan_backdrop.show()

    def _close_lan_popup(self) -> None:
        self.lan_backdrop.hide()

    def _on_key_press(self, _widget, event) -> bool:
        if self.lan_backdrop.get_visible() and event.keyval == Gdk.KEY_Escape:
            self._close_lan_popup()
            return True
        return False

    def _refresh_lan_popup(self) -> None:
        server = self._web_server
        if server is None:
            return
        for child in self.lan_rows.get_children():
            child.destroy()
        port = server.server_address[1]
        scheme = "https" if server.tls_enabled else "http"
        rows = [(network.format_url("127.0.0.1", port, "http"), "This computer", "")]
        for item in network.local_urls(port, scheme=scheme):
            rows.append((item.url, item.label, ""))
        if len(rows) == 1:
            rows.append(("", "No network address found", "is Wi-Fi or Tailscale connected?"))
        for url, label, hint in rows:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(label=label, xalign=0)
            lbl.get_style_context().add_class("lan-label")
            lbl.set_size_request(190, -1)
            row.pack_start(lbl, False, False, 0)
            if url:
                entry = Gtk.Entry()
                entry.set_text(url)
                entry.set_editable(False)
                entry.set_hexpand(True)
                entry.get_style_context().add_class("lan-url")
                entry.connect("focus-in-event", self._on_lan_entry_focus)
                row.pack_start(entry, True, True, 0)
                copy_btn = self._ghost_button("Copy", f"Copy {url}")
                copy_btn.set_size_request(84, -1)   # room for the wider "Copied" label
                copy_btn.connect("clicked", self._on_copy_url, url)
                row.pack_start(copy_btn, False, False, 0)
            else:
                h = Gtk.Label(label=hint, xalign=0)
                h.get_style_context().add_class("hint")
                row.pack_start(h, True, True, 0)
            self.lan_rows.pack_start(row, False, False, 0)
        if server.tls_enabled:
            note = ("Use an https:// address on another device and accept the browser's one-time "
                    "certificate warning (self-signed) to allow microphone recording. "
                    "Anyone on that network can use this page while LAN is on.")
        else:
            note = ("Anyone on that network can use this page while LAN is on. "
                    "Microphone recording on another device needs HTTPS (openssl was not found).")
        self.lan_note.set_text(note)

    @staticmethod
    def _on_lan_entry_focus(entry: Gtk.Entry, _event) -> bool:
        GLib.idle_add(entry.select_region, 0, -1)
        return False

    def _on_copy_url(self, btn: Gtk.Button, url: str) -> None:
        try:
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(url, -1)
        except Exception as exc:  # noqa: BLE001
            self._set_status(_esc(f"Could not copy the address: {exc}"), "err")
            return
        self._set_status(_esc(f"Copied {url}"), "ok")
        self._flash_copied(btn)

    # "Copied" feedback on a copy button: white text on a button whose
    # background fades in and out green.
    _COPY_FADE_IN = 0.18
    _COPY_HOLD = 0.95
    _COPY_FADE_OUT = 0.45

    def _flash_copied(self, btn: Gtk.Button) -> None:
        self._cancel_copy_flash(btn)
        provider = Gtk.CssProvider()
        ctx = btn.get_style_context()
        ctx.add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        ctx.add_class("copied-flash")
        btn.set_label("Copied")
        base = render._rgb(UI[self.theme]["btn_bg"])
        green = render._rgb(UI[self.theme]["copy_bg"])
        fade_in, hold, fade_out = self._COPY_FADE_IN, self._COPY_HOLD, self._COPY_FADE_OUT
        total = fade_in + hold + fade_out
        started = time.monotonic()

        def paint(alpha: float) -> None:
            r, g, b = (round((base[i] + (green[i] - base[i]) * alpha) * 255) for i in range(3))
            css = ("button.ghost.copied-flash { background-image: none; "
                   f"background-color: rgb({r}, {g}, {b}); color: #ffffff; }}")
            provider.load_from_data(css.encode("utf-8"))

        def tick() -> bool:
            try:
                alive = btn.get_realized() and btn.get_mapped()
            except Exception:
                alive = False
            if not alive:
                btn._copied_timer = None
                try:
                    self._cancel_copy_flash(btn)   # popup closed / rows rebuilt
                except Exception:
                    pass
                return False
            t = time.monotonic() - started
            if t >= total:
                self._cancel_copy_flash(btn)
                return False
            if t < fade_in:
                a = t / fade_in
            elif t < fade_in + hold:
                a = 1.0
            else:
                a = max(0.0, 1.0 - (t - fade_in - hold) / fade_out)
            a = max(0.0, min(1.0, a * a * (3.0 - 2.0 * a)))   # smoothstep
            paint(a)
            return True

        paint(0.0)
        btn._copied_provider = provider
        btn._copied_timer = GLib.timeout_add(30, tick)

    def _cancel_copy_flash(self, btn: Gtk.Button) -> None:
        timer = getattr(btn, "_copied_timer", None)
        if timer:
            GLib.source_remove(timer)
        btn._copied_timer = None
        provider = getattr(btn, "_copied_provider", None)
        if provider is not None:
            try:
                btn.get_style_context().remove_provider(provider)
            except Exception:
                pass
        btn._copied_provider = None
        try:
            btn.get_style_context().remove_class("copied-flash")
            btn.set_label("Copy")
        except Exception:
            pass

    # -------------------------------------------------------------- status -- #
    def _set_status(self, markup: str, kind: str = "info", spinner: bool = False) -> None:
        ctx = self.status_label.get_style_context()
        for c in ("status-info", "status-ok", "status-err"):
            ctx.remove_class(c)
        ctx.add_class({"info": "status-info", "ok": "status-ok", "err": "status-err"}.get(kind, "status-info"))
        self.status_label.set_markup(markup)
        self.status_label.set_tooltip_text(_plain(markup))
        if spinner:
            self.spinner.show()
            self.spinner.start()
        else:
            self.spinner.stop()
            self.spinner.hide()

    def _show_done_status(self, report: Report, note: str | None = None) -> None:
        r = report.result
        parts = [
            f"✓ <b>{_esc(report.source.name)}</b>",
            f"median <b>{r.median_f0:.0f} Hz</b>",
            f"{r.zone_name} range",
        ]
        if report.png_path is not None and note is None:
            parts.append(f"PNG (temp) → {_esc(_tildify(report.png_path))}")
        if report.converted_to_mp3 and report.mp3_path is not None:
            parts.append(f"MP3 (temp) → {_esc(_tildify(report.mp3_path))}")
        if report.source_was_mp3:
            parts.append("already MP3 (no conversion needed)")
        if note:
            parts.append(_esc(note))
        else:
            parts.append("outputs wiped when you close")
        self._set_status("  ·  ".join(parts), "ok", spinner=False)

    # ------------------------------------------------------------- choosing -- #
    def _on_choose_file(self, _btn) -> None:
        dlg = Gtk.FileChooserNative.new(
            "Choose a voice or video file", self, Gtk.FileChooserAction.OPEN, "_Open", "_Cancel",
        )
        flt = Gtk.FileFilter()
        flt.set_name("Audio and video files")
        for ext in SUPPORTED_EXTENSIONS:
            flt.add_pattern("*" + ext)
            flt.add_pattern("*" + ext.upper())
        for mime in ("audio/*", "video/*"):
            flt.add_mime_type(mime)
        dlg.add_filter(flt)
        flt_all = Gtk.FileFilter()
        flt_all.set_name("All files")
        flt_all.add_pattern("*")
        dlg.add_filter(flt_all)
        if self._last_dir is not None and self._last_dir.exists():
            try:
                dlg.set_current_folder(str(self._last_dir))
            except Exception:
                pass
        response = dlg.run()
        filename = dlg.get_filename() if response == Gtk.ResponseType.ACCEPT else None
        dlg.destroy()
        if filename:
            path = Path(filename)
            self._last_dir = path.parent
            self._begin_analysis(path)

    def _on_drop(self, _widget, context, _x, _y, data, _info, time) -> None:
        Gtk.drag_finish(context, True, False, time)
        try:
            uris = data.get_uris() or []
        except Exception:
            uris = []
        for uri in uris:
            if uri.startswith("file://"):
                try:
                    path = Path(GLib.filename_from_uri(uri)[0])
                except Exception:
                    continue
                if path.is_file():
                    self._begin_analysis(path)
                    break

    # -------------------------------------------------------------- output -- #
    def _on_choose_output(self, _btn) -> None:
        dlg = Gtk.FileChooserNative.new(
            "Choose where MP3 and PNG files are saved", self,
            Gtk.FileChooserAction.SELECT_FOLDER, "_Select", "_Cancel",
        )
        try:
            if self.output_dir.exists():
                dlg.set_current_folder(str(self.output_dir))
        except Exception:
            pass
        response = dlg.run()
        folder = dlg.get_filename() if response == Gtk.ResponseType.ACCEPT else None
        dlg.destroy()
        if folder:
            self.output_dir = Path(folder)
            self.settings["output_dir"] = str(self.output_dir)
            save_settings(self.settings)
            if self._web_server is not None:
                self._web_server.output_dir = self.output_dir
            self._set_status(_esc(f"Output folder set to {_tildify(self.output_dir)}"), "ok")

    def _on_open_folder(self, _btn) -> None:
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(
                ["xdg-open", str(self.output_dir)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            self._set_status(_esc(f"Could not open the output folder: {exc}"), "err")

    def _on_save_as(self, _btn) -> None:
        if self.report is None:
            return
        dlg = Gtk.FileChooserNative.new(
            "Save pitch report as PNG", self, Gtk.FileChooserAction.SAVE, "_Save", "_Cancel",
        )
        dlg.set_do_overwrite_confirmation(True)
        dlg.set_current_name(f"{self.report.source.stem}_pitch.png")
        try:
            # deliberately NOT the temp output folder: a copy saved here is kept
            dlg.set_current_folder(str(Path.home()))
        except Exception:
            pass
        response = dlg.run()
        filename = dlg.get_filename() if response == Gtk.ResponseType.ACCEPT else None
        dlg.destroy()
        if not filename:
            return
        path = Path(filename)
        if path.suffix.lower() != ".png":
            path = path.with_name(path.name + ".png")
        try:
            render.render_report_png(
                path, self.report.result, filename=self.report.source.name,
                theme=self.theme, generated_at=self.report.generated_at,
            )
            # the user explicitly asked for this copy — it survives closing the app
            self.session.untrack(path)
            self._set_status(
                _esc(f"✓ Saved a permanent copy to {_tildify(path)} (kept after closing)"), "ok")
        except OSError as exc:
            self._set_status(_esc(f"Could not save the report: {exc}"), "err")

    # ------------------------------------------------------------ analysis -- #
    def _begin_analysis(self, path: Path) -> None:
        path = Path(path).expanduser()
        if not path.exists() or not path.is_file():
            self._set_status(_esc(f"✕ That file doesn't exist: {path}"), "err")
            return
        self._last_dir = path.parent
        self._job += 1
        job = self._job
        self._set_status(_esc(f'Analysing "{path.name}"…'), "info", spinner=True)

        def progress(msg: str) -> None:
            GLib.idle_add(self._progress_cb, job, msg)

        def worker() -> None:
            try:
                report = analyze_file(
                    path, output_dir=self.output_dir, theme=self.theme, progress=progress,
                )
            except Exception as exc:  # noqa: BLE001 — every failure is shown to the user
                GLib.idle_add(self._error_cb, job, str(exc))
            else:
                GLib.idle_add(self._done_cb, job, report)

        threading.Thread(target=worker, name="resonance-lab-analysis", daemon=True).start()

    def _progress_cb(self, job: int, msg: str) -> bool:
        if job == self._job:
            self._set_status(_esc(msg) + "…", "info", spinner=True)
        return False

    def _done_cb(self, job: int, report: Report) -> bool:
        if job != self._job:
            return False
        self.report = report
        self.session.track_report(report)      # wiped when the window closes
        self.report_view.set_report(report, self.theme)
        self.btn_save_as.set_sensitive(True)
        self.stack.set_visible_child_name("result")
        self._show_done_status(report)
        return False

    def _error_cb(self, job: int, message: str) -> bool:
        if job != self._job:
            return False
        self._set_status(_esc("✕ " + message), "err", spinner=False)
        return False

    # -------------------------------------------------------------- startup -- #
    def startup(self, open_file: str | None) -> None:
        if open_file:
            path = Path(open_file).expanduser()
            GLib.idle_add(lambda: (self._begin_analysis(path), False)[1])


def run_gui(open_file: str | None = None, theme_override: str | None = None) -> int:
    settings = load_settings()
    try:
        Gdk.set_program_class("ResonanceLab")
    except Exception:
        pass
    if not ICON_PATH.exists():
        try:
            render.make_icon(ICON_PATH)
        except Exception:
            pass
    win = ResonanceLabWindow(settings, theme_override=theme_override)
    win.show_all()
    win.startup(open_file)

    def _quit(*_args):
        # window destroy -> session outputs are wiped -> Gtk.main_quit
        try:
            win.destroy()
        except Exception:
            Gtk.main_quit()
        return False

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, _quit)
        except Exception:
            pass

    Gtk.main()
    return 0
