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
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import cairo  # noqa: E402

from . import APP_NAME, render  # noqa: E402
from .media import SUPPORTED_EXTENSIONS  # noqa: E402
from .pipeline import Report, SessionFiles, analyze_file  # noqa: E402
from .settings import BASE_DIR, load_settings, save_settings  # noqa: E402

ICON_PATH = BASE_DIR / "assets" / "icon.png"

# Extra widget colours that are not part of the report palette.
UI = {
    "dark": {
        "btn_bg": "#182036", "btn_hover": "#212c49", "btn_text": "#e6edf9",
        "chip_bg": "#141b2b", "sel_bg": "#2a3859",
        "accent_hover": "#66e9d4", "accent_active": "#2cc7ae",
        "ok": "#5fe3c4", "err": "#ff8d8d",
    },
    "light": {
        "btn_bg": "#ffffff", "btn_hover": "#eef2fa", "btn_text": "#22304a",
        "chip_bg": "#f1f4fa", "sel_bg": "#dfe6f5",
        "accent_hover": "#0c8a78", "accent_active": "#0a7566",
        "ok": "#0c8574", "err": "#c8323c",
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

        # Drag & drop anywhere on the window
        self.drag_dest_set(
            Gtk.DestDefaults.ALL,
            [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
            Gdk.DragAction.COPY,
        )
        self.connect("drag-data-received", self._on_drop)
        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, _widget) -> None:
        """Closing the app wipes every output file it generated this session."""
        try:
            self.session.purge()
        finally:
            Gtk.main_quit()

    # ------------------------------------------------------------------ UI -- #
    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.get_style_context().add_class("vs-root")
        self.add(root)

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
