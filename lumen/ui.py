"""GTK 4 / libadwaita user interface."""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
import cv2  # noqa: E402
import numpy as np  # noqa: E402
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import __version__, effects, settings as st, v4l2  # noqa: E402
from .pipeline import Pipeline  # noqa: E402
from .settings import Settings  # noqa: E402
from .studiolight.controller import KELVIN_MAX, KELVIN_MIN, Desired, LightController  # noqa: E402
from .studiolight.homeassistant import ENV_FILE, HomeAssistantBridge  # noqa: E402

APP_ID = "io.github.moorew.Lumen"
WEBSITE = "https://github.com/moorew/lumen"
SETUP_SCRIPT = Path(__file__).parent / "setup-virtual-camera.sh"
RUN_SH = Path(__file__).resolve().parent.parent / "run.sh"
WIDGET_ID = APP_ID + ".Controls"

CSS = """
.preview { background-color: #0b0c10; }
.status-pill { background-color: alpha(black, 0.6); color: white; border-radius: 999px;
               padding: 5px 12px; font-size: 0.9em; }
.live-dot { color: #ed4f4f; }
.idle-dot { color: #a0a0a0; }
.look-tile picture { border-radius: 8px; }
.look-tile { padding: 4px; border-radius: 10px; }
.slider-row { padding: 8px 12px 4px 12px; }
.value-label { font-feature-settings: "tnum"; min-width: 3.5em; }
.cct-row scale trough { background-image: linear-gradient(to right, #ff9a3c, #ffd2a1, #fff6ec, #d6e6ff, #a9c8ff);
                        min-height: 8px; }
.cct-row scale highlight { background: none; }
"""

OUTPUT_SIZES = [("1280x720", "1280×720 (HD)"), ("1920x1080", "1920×1080 (Full HD)"),
                ("960x540", "960×540"), ("640x360", "640×360"), ("1080x1920", "1080×1920 (portrait)"),
                ("720x1280", "720×1280 (portrait)")]
FPS_OPTIONS = [(30, "30 fps"), (24, "24 fps"), (25, "25 fps"), (15, "15 fps")]
BG_MODES = [("none", "Off"), ("portrait", "Portrait blur"), ("privacy", "Privacy blur"),
            ("image", "Image"), ("color", "Solid colour")]
SEPARATION = [("ai", "AI person detection"), ("chroma", "Green / blue screen")]
LIGHT_PRESETS = [("Warm", 30, 3000), ("Neutral", 60, 4300), ("Daylight", 100, 5600), ("Cool", 80, 6500)]
FRAMING = [("manual", "Manual"), ("follow", "Follow face"), ("auto_zoom", "Auto zoom")]
POSITIONS = [("bottom-left", "Bottom left"), ("bottom-right", "Bottom right"),
             ("top-left", "Top left"), ("top-right", "Top right")]
ROTATIONS = [(0, "None"), (90, "90° clockwise"), (180, "180°"), (270, "90° anticlockwise")]


def bgr_texture(frame: np.ndarray, max_w: int = 0) -> Gdk.Texture:
    h, w = frame.shape[:2]
    if 0 < max_w < w:
        # the preview is drawn smaller than the output: copy and upload only what is shown
        frame = cv2.resize(frame, (max_w, max(1, round(h * max_w / w))), interpolation=cv2.INTER_AREA)
        h, w = frame.shape[:2]
    data = GLib.Bytes.new(np.ascontiguousarray(frame).tobytes())
    return Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.B8G8R8, data, w * 3)


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Lumen", default_width=1320, default_height=800)
        self.s = Settings.load()
        self.refreshers: list = []
        self.visibility: list = []         # (widget, predicate)
        self._save_pending = False
        self._frame = None
        self._frame_queued = False
        self._hw: v4l2.Controls | None = None
        self._hw_rows: list = []
        self._hw_widgets: list = []
        self._cameras: list[v4l2.Device] = []
        self._modes: list[v4l2.Mode] = []
        self._look_tiles: dict[str, tuple] = {}
        self._building = False

        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.light = LightController(
            on_status=lambda state, detail: GLib.idle_add(self._on_light_status, state, detail),
            on_reading=lambda r: GLib.idle_add(self._on_light_reading, r))
        self.ha = HomeAssistantBridge(
            __version__,
            on_command=lambda cmd: GLib.idle_add(self._on_ha_command, cmd),
            on_status=lambda state, detail: GLib.idle_add(self._on_ha_status, state, detail))
        self._build()
        self._install_actions()
        if self.s.light_enabled:
            self.light.start(self._light_desired())
            if self.s.light_ha:
                self._ha_publish()
                self.ha.start()

        self.pipeline = Pipeline(self.s, on_frame=self._on_frame)
        self.pipeline.start()
        self.connect("notify::visible", self._update_preview_wanted)
        self.connect("notify::suspended", self._update_preview_wanted)
        self.connect("notify::is-active", self._on_active_changed)
        self._last_active = GLib.get_monotonic_time()
        self._update_preview_wanted()
        GLib.timeout_add_seconds(10, self._update_preview_wanted)
        GLib.timeout_add(500, self._tick_status)
        GLib.timeout_add(1500, self._tick_thumbnails)
        self.connect("close-request", self._on_close)

    # ================================================================ layout

    def _build(self):
        self.toasts = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        self.toasts.set_child(toolbar)
        self.set_content(self.toasts)

        self.stack = Adw.ViewStack()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))

        self.pause_btn = Gtk.ToggleButton(icon_name="camera-video-symbolic", tooltip_text="Turn camera off")
        self.pause_btn.connect("toggled", self._on_pause)
        header.pack_start(self.pause_btn)
        mirror_btn = Gtk.ToggleButton(icon_name="object-flip-horizontal-symbolic", tooltip_text="Mirror",
                                      active=self.s.mirror)
        mirror_btn.connect("toggled", lambda b: self.set("mirror", b.get_active()))
        self.refreshers.append(lambda: mirror_btn.set_active(self.s.mirror))
        header.pack_start(mirror_btn)
        self.light_btn_header = Gtk.ToggleButton(icon_name="display-brightness-symbolic",
                                                 tooltip_text="Studio light on/off", active=self.s.light_on)
        self.light_btn_header.connect("toggled", lambda b: self.set("light_on", b.get_active()))
        self.refreshers.append(lambda: self.light_btn_header.set_active(self.s.light_on))
        self._show_when(self.light_btn_header, lambda s: s.light_enabled)
        header.pack_start(self.light_btn_header)

        self.menu = Gio.Menu()
        self.presets_menu = Gio.Menu()
        self.delete_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append("Save Preset…", "win.save-preset")
        sec.append_submenu("Load Preset", self.presets_menu)
        sec.append_submenu("Delete Preset", self.delete_menu)
        self.menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Reset Picture", "win.reset")
        sec.append("Set Up Virtual Camera…", "win.setup-vcam")
        self.menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("About Lumen", "win.about")
        sec.append("Quit", "app.quit")
        self.menu.append_section(None, sec)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self.menu,
                                       tooltip_text="Main menu", primary=True))
        toolbar.add_top_bar(header)

        self.banner = Adw.Banner(title="Other apps can't see Lumen yet: the virtual camera isn't set up",
                                 button_label="Set Up…")
        self.banner.connect("button-clicked", lambda *_: self._setup_vcam_dialog())
        toolbar.add_top_bar(self.banner)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=False)
        paned.set_start_child(self._build_preview())
        paned.set_end_child(self.stack)
        paned.set_resize_end_child(False)
        paned.set_shrink_end_child(False)
        paned.set_shrink_start_child(False)
        self.stack.set_size_request(400, -1)
        toolbar.set_content(paned)

        self._page_image()
        self._page_background()
        self._page_framing()
        self._page_look()
        self._page_overlays()
        self._page_light()
        self._page_widget()
        self._page_camera()
        self._rebuild_preset_menus()
        self._update_visibility()

    def _build_preview(self):
        overlay = Gtk.Overlay(hexpand=True, vexpand=True)
        overlay.add_css_class("preview")
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True,
                                   hexpand=True, vexpand=True)
        self.picture.set_size_request(480, 270)
        overlay.set_child(self.picture)
        pill = Gtk.Box(spacing=8, halign=Gtk.Align.START, valign=Gtk.Align.END,
                       margin_start=14, margin_bottom=14)
        pill.add_css_class("status-pill")
        self.status_dot = Gtk.Label(label="●")
        self.status_label = Gtk.Label(label="Starting…")
        pill.append(self.status_dot)
        pill.append(self.status_label)
        overlay.add_overlay(pill)
        self.stats_label = Gtk.Label(halign=Gtk.Align.END, valign=Gtk.Align.END,
                                     margin_end=14, margin_bottom=14, visible=False)
        self.stats_label.add_css_class("status-pill")
        overlay.add_overlay(self.stats_label)
        return overlay

    # ================================================================ widget helpers

    def set(self, attr, value):
        if self._building:
            return
        if getattr(self.s, attr) == value:
            return
        setattr(self.s, attr, value)
        self._update_visibility()
        self._queue_save()
        if attr.startswith("light_"):
            self._light_changed(attr)
        if attr == "widget_enabled" and value:
            self._show_widget()
        self._sync_remote()

    def _show_when(self, widget, pred):
        self.visibility.append((widget, pred))

    def _update_visibility(self):
        for w, pred in self.visibility:
            w.set_visible(bool(pred(self.s)))

    def _page(self, name, title, icon):
        page = Adw.PreferencesPage()
        self.stack.add_titled_with_icon(page, name, title, icon)
        return page

    def _group(self, page, title=None, description=None):
        g = Adw.PreferencesGroup(title=title or "", description=description or "")
        page.add(g)
        return g

    def slider(self, group, title, attr, lo, hi, step=1.0, digits=0, unit="", subtitle=None):
        default = getattr(Settings(), attr)
        cast = float if isinstance(default, float) else int
        row, adj = self._slider_row(title, lo, hi, step, digits, unit, default, getattr(self.s, attr), subtitle)
        adj.connect("value-changed", lambda a: self.set(attr, cast(round(a.get_value(), digits))))
        self.refreshers.append(lambda: adj.set_value(getattr(self.s, attr)))
        group.add(row)
        return row

    def _slider_row(self, title, lo, hi, step, digits, unit, default, value, subtitle=None):
        row = Adw.PreferencesRow(activatable=False, title=title)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.add_css_class("slider-row")
        top = Gtk.Box(spacing=6)
        lab = Gtk.Label(label=title, xalign=0, hexpand=True)
        top.append(lab)
        val = Gtk.Label(xalign=1)
        val.add_css_class("dim-label")
        val.add_css_class("value-label")
        top.append(val)
        reset = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Reset", valign=Gtk.Align.CENTER)
        reset.add_css_class("flat")
        reset.add_css_class("circular")
        top.append(reset)
        box.append(top)
        if subtitle:
            sub = Gtk.Label(label=subtitle, xalign=0, wrap=True)
            sub.add_css_class("dim-label")
            sub.add_css_class("caption")
            box.append(sub)
        adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step, page_increment=step * 10, value=value)
        scale = Gtk.Scale(adjustment=adj, draw_value=False, digits=digits, hexpand=True)
        if lo < default < hi:
            scale.add_mark(default, Gtk.PositionType.BOTTOM, None)
        box.append(scale)
        row.set_child(box)

        def show(*_):
            v = adj.get_value()
            txt = f"{v:+.{digits}f}" if lo < 0 else f"{v:.{digits}f}"
            val.set_label(txt + unit)
            reset.set_opacity(0 if abs(v - default) < step / 2 else 1)
        adj.connect("value-changed", show)
        reset.connect("clicked", lambda *_: adj.set_value(default))
        show()
        return row, adj

    def combo(self, group, title, attr, options, on_change=None, subtitle=None):
        row = Adw.ComboRow(title=title, subtitle=subtitle or "",
                           model=Gtk.StringList.new([label for _, label in options]))
        keys = [k for k, _ in options]

        def sync():
            cur = getattr(self.s, attr)
            row.set_selected(keys.index(cur) if cur in keys else 0)
        sync()

        def changed(r, _p):
            i = r.get_selected()
            if 0 <= i < len(keys):
                self.set(attr, keys[i])
                if on_change:
                    on_change(keys[i])
        row.connect("notify::selected", changed)
        self.refreshers.append(sync)
        group.add(row)
        return row

    def switch(self, group, title, attr, subtitle=None):
        row = Adw.SwitchRow(title=title, subtitle=subtitle or "", active=getattr(self.s, attr))
        row.connect("notify::active", lambda r, _p: self.set(attr, r.get_active()))
        self.refreshers.append(lambda: row.set_active(getattr(self.s, attr)))
        group.add(row)
        return row

    def entry(self, group, title, attr):
        row = Adw.EntryRow(title=title, text=getattr(self.s, attr))
        row.connect("changed", lambda r: self.set(attr, r.get_text()))
        self.refreshers.append(lambda: row.get_text() != getattr(self.s, attr) and row.set_text(getattr(self.s, attr)))
        group.add(row)
        return row

    def color(self, group, title, attr):
        row = Adw.ActionRow(title=title)
        btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False), valign=Gtk.Align.CENTER)

        def sync():
            rgba = Gdk.RGBA()
            rgba.parse(getattr(self.s, attr))
            btn.set_rgba(rgba)
        sync()

        def changed(b, _p):
            c = b.get_rgba()
            self.set(attr, "#%02x%02x%02x" % (round(c.red * 255), round(c.green * 255), round(c.blue * 255)))
        btn.connect("notify::rgba", changed)
        row.add_suffix(btn)
        row.set_activatable_widget(btn)
        self.refreshers.append(sync)
        group.add(row)
        return row

    def file(self, group, title, attr, patterns, filter_name):
        row = Adw.ActionRow(title=title)
        clear = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Clear")
        clear.add_css_class("flat")
        pick = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
        row.add_suffix(clear)
        row.add_suffix(pick)

        def sync():
            p = getattr(self.s, attr)
            row.set_subtitle(GLib.markup_escape_text(Path(p).name) if p else "None")
            clear.set_visible(bool(p))
        sync()

        def done(dialog, result):
            try:
                f = dialog.open_finish(result)
            except GLib.Error:
                return
            if f and f.get_path():
                self.set(attr, f.get_path())
                sync()

        def choose(*_):
            flt = Gtk.FileFilter(name=filter_name)
            for p in patterns:
                flt.add_pattern(p)
            store = Gio.ListStore.new(Gtk.FileFilter)
            store.append(flt)
            dlg = Gtk.FileDialog(title=title, filters=store, default_filter=flt)
            cur = getattr(self.s, attr)
            if cur and Path(cur).parent.exists():
                dlg.set_initial_folder(Gio.File.new_for_path(str(Path(cur).parent)))
            else:
                pics = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
                if pics:
                    dlg.set_initial_folder(Gio.File.new_for_path(pics))
            dlg.open(self, None, done)

        pick.connect("clicked", choose)
        row.set_activatable_widget(pick)
        clear.connect("clicked", lambda *_: (self.set(attr, ""), sync()))
        self.refreshers.append(sync)
        group.add(row)
        return row

    # ================================================================ pages

    def _page_image(self):
        page = self._page("image", "Image", "image-x-generic-symbolic")
        g = self._group(page, "Light")
        self.slider(g, "Exposure", "exposure", -2, 2, 0.05, 2, " EV")
        self.slider(g, "Brightness", "brightness", -100, 100)
        self.slider(g, "Contrast", "contrast", -100, 100)
        self.slider(g, "Gamma", "gamma", -100, 100, subtitle="Lifts or deepens mid-tones")
        self.slider(g, "Low-light boost", "low_light", 0, 100,
                    subtitle="Brightens shadows and cleans up colour noise in dim rooms")
        self.switch(g, "Expose for my face", "face_exposure",
                    "Keeps your face well exposed when the light changes")
        g = self._group(page, "Colour")
        self.slider(g, "Temperature", "temperature", -100, 100, subtitle="Cooler ← → warmer")
        self.slider(g, "Tint", "tint", -100, 100, subtitle="Green ← → magenta")
        self.slider(g, "Saturation", "saturation", -100, 100)
        self.slider(g, "Vibrance", "vibrance", -100, 100, subtitle="Boosts muted colours, protects skin tones")
        g = self._group(page, "Detail")
        self.slider(g, "Sharpness", "sharpness", -100, 100, subtitle="Negative values soften (smooths skin)")

    def _page_background(self):
        page = self._page("background", "Background", "preferences-desktop-wallpaper-symbolic")
        g = self._group(page, "Background")
        self.combo(g, "Effect", "bg_mode", BG_MODES)
        r = self.slider(g, "Blur strength", "bg_strength", 0, 100)
        self._show_when(r, lambda s: s.bg_mode in ("portrait", "privacy"))
        r = self.file(g, "Image", "bg_image", ["*.jpg", "*.jpeg", "*.png", "*.webp", "*.bmp"], "Images")
        self._show_when(r, lambda s: s.bg_mode == "image")
        r = self.color(g, "Colour", "bg_color")
        self._show_when(r, lambda s: s.bg_mode == "color" or (s.bg_mode == "none" and s.separation == "chroma"))
        g = self._group(page, "Separation", "How Lumen tells you apart from your background")
        self.combo(g, "Method", "separation", SEPARATION)
        r = self.combo(g, "Screen colour", "chroma_key", [("green", "Green"), ("blue", "Blue")])
        self._show_when(r, lambda s: s.separation == "chroma")
        r = self.slider(g, "Key tolerance", "chroma_tolerance", 0, 100)
        self._show_when(r, lambda s: s.separation == "chroma")
        self.slider(g, "Edge softness", "edge_softness", 0, 100)

    def _page_framing(self):
        page = self._page("framing", "Framing", "zoom-fit-best-symbolic")
        g = self._group(page, "Framing", "Follow face keeps you centred. Auto zoom also zooms to suit your distance.")
        self.combo(g, "Mode", "framing", FRAMING)
        r = self.slider(g, "Zoom", "zoom", 1, 4, 0.05, 2, "×")
        self._show_when(r, lambda s: s.framing != "auto_zoom")
        r = self.slider(g, "Distance", "auto_distance", 0, 100, subtitle="Closer ← → wider")
        self._show_when(r, lambda s: s.framing == "auto_zoom")
        r = self.slider(g, "Pan horizontal", "pan_x", -1, 1, 0.01, 2)
        self._show_when(r, lambda s: s.framing == "manual")
        r = self.slider(g, "Pan vertical", "pan_y", -1, 1, 0.01, 2)
        self._show_when(r, lambda s: s.framing == "manual")
        r = self.slider(g, "Tracking speed", "tracking_speed", 0, 100)
        self._show_when(r, lambda s: s.framing != "manual")
        g = self._group(page, "Lighting")
        self.slider(g, "Spotlight", "spotlight", 0, 100, subtitle="Lights you and gently darkens the room")
        self.slider(g, "Vignette", "vignette", 0, 100)

    def _page_look(self):
        page = self._page("look", "Looks", "applications-graphics-symbolic")
        g = self._group(page, "Looks")
        imp = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Import .cube LUT…", valign=Gtk.Align.CENTER)
        imp.add_css_class("flat")
        imp.connect("clicked", self._import_lut)
        g.set_header_suffix(imp)
        self.looks_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.SINGLE, homogeneous=True,
                                     max_children_per_line=3, min_children_per_line=2,
                                     row_spacing=4, column_spacing=4, activate_on_single_click=True)
        self.looks_box.connect("child-activated", self._on_look_activated)
        frame = Gtk.Frame(child=self.looks_box)
        frame.add_css_class("view")
        g.add(frame)
        self._populate_looks()
        g = self._group(page)
        self.slider(g, "Intensity", "look_intensity", 0, 100, unit="%")
        self.refreshers.append(self._select_look)

    def _page_overlays(self):
        page = self._page("overlays", "Overlays", "insert-text-symbolic")
        g = self._group(page, "Name tag")
        self.switch(g, "Show name tag", "text_enabled")
        for r in (self.entry(g, "Title", "text_title"), self.entry(g, "Subtitle", "text_subtitle"),
                  self.combo(g, "Position", "text_position", POSITIONS), self.color(g, "Accent", "text_accent")):
            self._show_when(r, lambda s: s.text_enabled)
        g = self._group(page, "Logo")
        self.switch(g, "Show logo", "logo_enabled")
        rows = (self.file(g, "Image", "logo_path", ["*.png", "*.webp", "*.jpg", "*.jpeg", "*.svg"], "Images"),
                self.combo(g, "Position", "logo_position", POSITIONS),
                self.slider(g, "Size", "logo_size", 3, 50, unit="%"),
                self.slider(g, "Opacity", "logo_opacity", 5, 100, unit="%"))
        for r in rows:
            self._show_when(r, lambda s: s.logo_enabled)

    def _page_light(self):
        page = self._page("light", "Light", "display-brightness-symbolic")
        g = self._group(page, "Studio light",
                        "Control a SmallRig light from the SmallGoGo app (tested with the RC 120B) over Bluetooth")
        self.switch(g, "Control a studio light", "light_enabled")
        self.light_status_row = Adw.ActionRow(title="Status", subtitle="Off")
        self.light_action = Gtk.Button(label="Pair…", valign=Gtk.Align.CENTER, visible=False)
        self.light_action.connect("clicked", self._on_light_action)
        self.light_status_row.add_suffix(self.light_action)
        g.add(self.light_status_row)
        self._show_when(self.light_status_row, lambda s: s.light_enabled)

        g = self._group(page, "Light")
        self._show_when(g, lambda s: s.light_enabled)
        self.switch(g, "On", "light_on")
        self.slider(g, "Brightness", "light_brightness", 0, 100, 1, 0, " %")
        cct = self.slider(g, "Colour temperature", "light_kelvin", KELVIN_MIN, KELVIN_MAX, 100, 0, " K",
                          subtitle="Warm ← → cool")
        cct.add_css_class("cct-row")
        row = Adw.PreferencesRow(activatable=False)
        box = Gtk.Box(spacing=6, margin_top=10, margin_bottom=10, margin_start=12, margin_end=12,
                      homogeneous=True)
        for name, bri, k in LIGHT_PRESETS:
            b = Gtk.Button(label=f"{name}\n{bri} % · {k} K")
            b.get_child().set_justify(Gtk.Justification.CENTER)
            b.connect("clicked", lambda _b, bri=bri, k=k: self._light_preset(bri, k))
            box.append(b)
        row.set_child(box)
        g.add(row)

        g = self._group(page, "Home Assistant",
                        "Shows the light in Home Assistant through your MQTT broker. Lumen needs to be "
                        "running (it can run in the background).")
        self._show_when(g, lambda s: s.light_enabled)
        self.switch(g, "Share with Home Assistant", "light_ha",
                    f"Broker details are read from {str(ENV_FILE).replace(str(Path.home()), '~')}")
        self.ha_status_row = Adw.ActionRow(title="Status", subtitle="Off")
        g.add(self.ha_status_row)
        self._show_when(self.ha_status_row, lambda s: s.light_ha)

    def _page_widget(self):
        page = self._page("widget", "Widget", "view-app-grid-symbolic")
        g = self._group(page, "Lumen Controls",
                        "A floating pad to pan and zoom the shot and control the studio light during a call, "
                        "without this window. It stays above other windows; drag it by its edge.")
        self.switch(g, "Show Lumen Controls", "widget_enabled",
                    "Also opens with Lumen. The widget's × button turns this off.")
        self.slider(g, "Button size", "widget_size", 48, 200, 4, 0, " px",
                    subtitle="About 96 px or more suits a touchscreen")

    def _show_widget(self):
        """Start the widget unless it is already running (it closes itself when switched off)."""
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            owned = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                  "NameHasOwner", GLib.Variant("(s)", (WIDGET_ID,)), GLib.VariantType("(b)"),
                                  Gio.DBusCallFlags.NONE, 1000).unpack()[0]
            if not owned:
                Gio.Subprocess.new([str(RUN_SH), "--widget"], Gio.SubprocessFlags.NONE)
        except GLib.Error as e:
            print(f"lumen: could not start Lumen Controls: {e.message}")
        return False

    def _page_camera(self):
        page = self._page("camera", "Camera", "camera-web-symbolic")
        g = self._group(page, "Camera")
        self.cam_row = Adw.ComboRow(title="Device")
        self.cam_row.connect("notify::selected", self._on_camera_selected)
        g.add(self.cam_row)
        self.mode_row = Adw.ComboRow(title="Capture resolution",
                                     subtitle="Higher resolutions give sharper zoom and framing")
        self.mode_row.connect("notify::selected", self._on_mode_selected)
        g.add(self.mode_row)
        self.combo(g, "Rotation", "rotation", ROTATIONS)
        self.slider(g, "Straighten", "tilt", -15, 15, 0.5, 1, "°")

        g = self._group(page, "Virtual camera", "What video apps receive as “Lumen Camera”")
        self.vcam_row = Adw.ActionRow(title="Status")
        g.add(self.vcam_row)
        self.combo(g, "Output resolution", "output_size", OUTPUT_SIZES)
        self.combo(g, "Frame rate", "fps", FPS_OPTIONS)
        self.switch(g, "Show performance stats", "show_stats")

        g = self._group(page, "Background running",
                        "When Lumen runs in the background, your webcam only turns on while an app "
                        "is using Lumen Camera")
        self.switch(g, "Keep running when closed", "run_in_background",
                    "Lumen Camera stays available after you close this window")
        r = self.switch(g, "Start at login", "start_at_login", "Starts in the background, without a window")
        r.connect("notify::active", lambda r, _p: set_autostart(r.get_active()))

        self.hw_group = self._group(page, "Hardware controls", "Settings stored in the camera itself")
        reset = Gtk.Button(label="Defaults", valign=Gtk.Align.CENTER)
        reset.add_css_class("flat")
        reset.connect("clicked", self._hw_defaults)
        self.hw_group.set_header_suffix(reset)
        self._refresh_cameras()

    # ================================================================ camera page logic

    def _refresh_cameras(self):
        self._building = True
        self._cameras = v4l2.list_cameras()
        labels = [c.card.split(":")[0].strip() or c.path for c in self._cameras] or ["No camera found"]
        self.cam_row.set_model(Gtk.StringList.new(labels))
        idx = next((i for i, c in enumerate(self._cameras) if c.bus == self.s.camera), 0)
        self.cam_row.set_selected(idx)
        self._building = False
        self._refresh_modes()
        self._rebuild_hw_controls()

    def _current_camera(self) -> v4l2.Device | None:
        i = self.cam_row.get_selected()
        return self._cameras[i] if 0 <= i < len(self._cameras) else None

    def _on_camera_selected(self, row, _p):
        if self._building:
            return
        cam = self._current_camera()
        if cam and cam.bus != self.s.camera:
            self.s.camera = cam.bus
            self._queue_save()
            self.pipeline.reopen_camera.set()
            self._refresh_modes()
            self._rebuild_hw_controls()

    def _refresh_modes(self):
        self._building = True
        cam = self._current_camera()
        self._modes = v4l2.list_modes(cam.path) if cam else []
        labels = [m.label for m in self._modes] or ["Default"]
        self.mode_row.set_model(Gtk.StringList.new(labels))
        idx = next((i for i, m in enumerate(self._modes) if m.key == self.s.capture_size), None)
        if idx is None:
            idx = next((i for i, m in enumerate(self._modes) if m.width <= 1920), 0)
        self.mode_row.set_selected(idx)
        self._building = False

    def _on_mode_selected(self, row, _p):
        if self._building:
            return
        i = row.get_selected()
        if 0 <= i < len(self._modes):
            self.set("capture_size", self._modes[i].key)

    def _rebuild_hw_controls(self):
        for r in self._hw_rows:
            self.hw_group.remove(r)
        self._hw_rows, self._hw_widgets = [], []
        if self._hw:
            self._hw.close()
            self._hw = None
        cam = self._current_camera()
        if cam is None:
            return
        try:
            self._hw = v4l2.Controls(cam.path)
            controls = self._hw.list()
        except OSError:
            return
        saved = self.s.hw_controls.setdefault(cam.bus, {})
        for c in controls:
            value = self._hw.get(c.id)
            if value is None:
                continue
            if c.type == v4l2.T_BOOLEAN:
                row = Adw.SwitchRow(title=c.name, active=bool(value))
                row.connect("notify::active", lambda r, _p, c=c: self._hw_set(c, int(r.get_active())))
                setter = (lambda r: lambda v: r.set_active(bool(v)))(row)
            elif c.type in (v4l2.T_MENU, v4l2.T_INTEGER_MENU) and c.menu:
                row = Adw.ComboRow(title=c.name, model=Gtk.StringList.new([lab for _, lab in c.menu]))
                idxs = [i for i, _ in c.menu]
                row.set_selected(idxs.index(value) if value in idxs else 0)
                row.connect("notify::selected",
                            lambda r, _p, c=c, idxs=idxs: self._hw_set(c, idxs[r.get_selected()]))
                setter = (lambda r, idxs: lambda v: r.set_selected(idxs.index(v) if v in idxs else 0))(row, idxs)
            else:
                lo, hi = c.minimum, c.maximum
                row, adj = self._slider_row(c.name, lo, hi, max(1, c.step), 0, "",
                                            min(max(c.default, lo), hi), min(max(value, lo), hi))
                adj.connect("value-changed", lambda a, c=c: self._hw_set(c, int(round(a.get_value()))))
                setter = (lambda a: lambda v: a.set_value(v))(adj)
            self.hw_group.add(row)
            self._hw_rows.append(row)
            self._hw_widgets.append((c, row, setter))
        self._hw_update_flags()

    def _hw_set(self, c: v4l2.Control, value: int):
        if not self._hw or self._building:
            return
        self._hw.set(c.id, value)
        cam = self._current_camera()
        if cam:
            self.s.hw_controls.setdefault(cam.bus, {})[str(c.id)] = int(value)
            self._queue_save()
        self._hw_update_flags()

    def _hw_update_flags(self):
        if not self._hw:
            return
        for c, row, setter in self._hw_widgets:
            self._hw.refresh(c)
            row.set_sensitive(not c.inactive)

    def _hw_defaults(self, *_):
        if not self._hw:
            return
        cam = self._current_camera()
        # menus/switches (automatic modes) first, so dependent manual values apply
        order = sorted(self._hw_widgets, key=lambda w: 0 if w[0].type == v4l2.T_BOOLEAN or w[0].type == v4l2.T_MENU else 1)
        for c, row, setter in order:
            self._hw.set(c.id, c.default)
        if cam:
            self.s.hw_controls[cam.bus] = {}
            self._queue_save()
        self._building = True
        for c, row, setter in self._hw_widgets:
            v = self._hw.get(c.id)
            if v is not None:
                setter(v)
        self._building = False
        self._hw_update_flags()
        self.toasts.add_toast(Adw.Toast(title="Camera reset to its default settings", timeout=2))

    # ================================================================ looks

    def _look_entries(self):
        entries = [("none", "Original")] + [(k, v[0]) for k, v in effects.BUILTIN_LOOKS.items()]
        if st.LUTS_DIR.exists():
            for p in sorted(st.LUTS_DIR.glob("*.cube")):
                entries.append((f"lut:{p}", p.stem.replace("_", " ")))
        return entries

    def _populate_looks(self):
        while (child := self.looks_box.get_first_child()) is not None:
            self.looks_box.remove(child)
        self._look_tiles = {}
        for key, label in self._look_entries():
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.add_css_class("look-tile")
            pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
            pic.set_size_request(104, 58)
            lab = Gtk.Label(label=label, ellipsize=3, max_width_chars=12)
            lab.add_css_class("caption")
            box.append(pic)
            box.append(lab)
            child = Gtk.FlowBoxChild(child=box, tooltip_text=label)
            child.look_key = key
            self.looks_box.append(child)
            self._look_tiles[key] = (child, pic)
        self._select_look()

    def _select_look(self):
        tile = self._look_tiles.get(self.s.look) or self._look_tiles.get("none")
        if tile:
            self.looks_box.select_child(tile[0])

    def _on_look_activated(self, box, child):
        self.set("look", child.look_key)

    def _tick_thumbnails(self):
        raw = self.pipeline.raw_latest
        if raw is not None and self.stack.get_visible_child_name() == "look" and self.get_visible():
            small = cv2.resize(raw, (208, 117), interpolation=cv2.INTER_AREA)
            for key, (child, pic) in self._look_tiles.items():
                img = small
                if key != "none":
                    tab = self.pipeline.looks.table(key)
                    if tab is not None:
                        img = effects.LookStage.lookup(small, tab)
                pic.set_paintable(bgr_texture(img))
        return True

    def _import_lut(self, *_):
        flt = Gtk.FileFilter(name="3D LUT (.cube)")
        flt.add_pattern("*.cube")
        flt.add_pattern("*.CUBE")
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)
        dlg = Gtk.FileDialog(title="Import LUT", filters=store, default_filter=flt)

        def done(d, res):
            try:
                files = d.open_multiple_finish(res)
            except GLib.Error:
                return
            st.LUTS_DIR.mkdir(parents=True, exist_ok=True)
            added, last = 0, None
            for i in range(files.get_n_items()):
                src = Path(files.get_item(i).get_path())
                try:
                    effects.parse_cube(str(src))
                except (OSError, ValueError) as e:
                    self.toasts.add_toast(Adw.Toast(title=f"{src.name}: {e}"))
                    continue
                dst = st.LUTS_DIR / src.name
                shutil.copyfile(src, dst)
                added, last = added + 1, f"lut:{dst}"
            if added:
                self._populate_looks()
                self.set("look", last)
                self._select_look()
                self._tick_thumbnails()
                self.toasts.add_toast(Adw.Toast(title=f"Imported {added} look{'s' if added > 1 else ''}"))
        dlg.open_multiple(self, None, done)

    # ================================================================ frames & status

    def _on_frame(self, frame):
        # worker thread: hand the newest frame to the UI, dropping any not yet shown
        self._frame = frame
        if not self._frame_queued:
            self._frame_queued = True
            GLib.idle_add(self._show_frame, priority=GLib.PRIORITY_DEFAULT)

    def _show_frame(self):
        self._frame_queued = False
        f = self._frame
        if f is not None and self.get_mapped():
            width = self.picture.get_width() * self.picture.get_scale_factor()
            self.picture.set_paintable(bgr_texture(f, width))
        return False

    def _tick_status(self):
        stt = self.pipeline.status
        if self.s.paused:
            dot, text, live = "●", "Camera off", False
        elif stt.vcam:
            dot, text, live = "●", "Live as Lumen Camera", True
            if stt.consumers > 0:
                text += f" · in use by {stt.consumers} app{'s' if stt.consumers > 1 else ''}"
        elif stt.vcam_error == "not-installed":
            dot, text, live = "○", "Preview only", False
        else:
            dot, text, live = "○", "Preview only", False
        if stt.camera_error and not self.s.paused:
            text = stt.camera_error
        self.status_dot.set_label(dot)
        self.status_dot.set_css_classes(["live-dot" if live else "idle-dot"])
        self.status_label.set_label(text)
        self.banner.set_revealed(stt.vcam_error == "not-installed")
        if stt.vcam:
            self.vcam_row.set_subtitle(f"Streaming to {stt.vcam}")
        elif stt.vcam_error == "not-installed":
            self.vcam_row.set_subtitle("Not set up. Use the menu → Set Up Virtual Camera…")
        else:
            self.vcam_row.set_subtitle(GLib.markup_escape_text(stt.vcam_error or "Waiting…"))
        self.stats_label.set_visible(self.s.show_stats)
        if self.s.show_stats:
            self.stats_label.set_label(f"{stt.fps:.0f} fps · {stt.process_ms:.1f} ms · in {stt.capture}")
        return True

    # ================================================================ actions

    def _install_actions(self):
        def add(name, cb, param=None):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(param) if param else None)
            a.connect("activate", cb)
            self.add_action(a)
        add("save-preset", lambda *_: self._save_preset_dialog())
        add("load-preset", self._on_load_preset, "s")
        add("delete-preset", self._on_delete_preset, "s")
        add("reset", lambda *_: self._reset_picture())
        add("setup-vcam", lambda *_: self._setup_vcam_dialog())
        add("about", lambda *_: self._about())
        self._install_remote_actions()

    # ================================================================ remote control (desktop widget)

    def _install_remote_actions(self):
        """App actions for the Lumen Controls widget (lumen/widget.py). GApplication publishes app
        actions on the session bus, so the widget drives this process: the studio light keeps its
        one Bluetooth connection here and the camera settings stay in one place."""
        app = self.get_application()
        self._remote_light = Gio.SimpleAction.new_stateful(
            "light", None, GLib.Variant.new_boolean(self.s.light_on))
        # activating a boolean action with no parameter toggles it through change-state
        self._remote_light.connect("change-state", lambda a, v: self._remote_set("light_on", v.get_boolean()))
        self._remote_brightness = Gio.SimpleAction.new_stateful(
            "light-brightness", None, GLib.Variant.new_int32(self.s.light_brightness))
        self._remote_brightness.connect(
            "change-state", lambda a, v: self._remote_set("light_brightness", int(np.clip(v.get_int32(), 0, 100))))
        self._remote_kelvin = Gio.SimpleAction.new_stateful(
            "light-kelvin", None, GLib.Variant.new_int32(self.s.light_kelvin))
        self._remote_kelvin.connect(
            "change-state",
            lambda a, v: self._remote_set("light_kelvin", int(np.clip(v.get_int32(), KELVIN_MIN, KELVIN_MAX))))
        self._remote_zoom = Gio.SimpleAction.new_stateful(
            "zoom", GLib.VariantType.new("d"), GLib.Variant.new_double(self.s.zoom))
        self._remote_zoom.connect("activate", lambda _a, v: self._remote_frame(dzoom=v.get_double()))
        pan = Gio.SimpleAction.new("pan", GLib.VariantType.new("(dd)"))
        pan.connect("activate", lambda _a, v: self._remote_frame(*v.unpack()))
        reset = Gio.SimpleAction.new("reset-framing", None)
        reset.connect("activate", lambda *_: self._remote_frame(reset=True))
        # the widget's own settings: it follows these, and its × switches widget-visible off
        self._remote_widget = Gio.SimpleAction.new_stateful(
            "widget-visible", None, GLib.Variant.new_boolean(self.s.widget_enabled))
        self._remote_widget.connect("change-state", lambda a, v: self.set("widget_enabled", v.get_boolean()))
        self._remote_widget_size = Gio.SimpleAction.new_stateful(
            "widget-size", None, GLib.Variant.new_int32(self.s.widget_size))
        self._remote_widget_size.connect("change-state", lambda *_: None)    # read-only for the widget
        for a in (self._remote_light, self._remote_brightness, self._remote_kelvin, self._remote_zoom, pan, reset,
                  self._remote_widget, self._remote_widget_size):
            app.add_action(a)
        self._sync_remote()
        if self.s.widget_enabled:
            GLib.timeout_add(500, self._show_widget)

    def _sync_remote(self):
        if not hasattr(self, "_remote_light"):
            return
        self._remote_light.set_enabled(self.s.light_enabled)
        self._remote_light.set_state(GLib.Variant.new_boolean(self.s.light_on))
        for a, v in ((self._remote_brightness, self.s.light_brightness), (self._remote_kelvin, self.s.light_kelvin)):
            a.set_enabled(self.s.light_enabled)
            a.set_state(GLib.Variant.new_int32(int(v)))
        self._remote_zoom.set_state(GLib.Variant.new_double(round(self.s.zoom, 2)))
        self._remote_widget.set_state(GLib.Variant.new_boolean(self.s.widget_enabled))
        self._remote_widget_size.set_state(GLib.Variant.new_int32(int(self.s.widget_size)))

    def _remote_set(self, attr, value):
        """A change from the widget: apply it, then show it in this window's switches and sliders too."""
        self.set(attr, value)
        self._refresh_all()

    def _remote_frame(self, dx=0.0, dy=0.0, dzoom=0.0, reset=False):
        """Nudge the shot: dx/dy in pan units (-1..1 spans the frame), dzoom in zoom steps (×)."""
        s = self.s
        if reset:
            s.zoom, s.pan_x, s.pan_y = 1.0, 0.0, 0.0
        else:
            if s.framing == "auto_zoom" or (s.framing == "follow" and (dx or dy)):
                # take over from face tracking where it currently is, so the shot doesn't jump
                f = self.pipeline.framer
                s.zoom = float(np.clip(f.zoom, 1.0, 4.0))
                s.pan_x, s.pan_y = f.cx * 2 - 1, f.cy * 2 - 1
                s.framing = "manual"
            s.zoom = float(np.clip(round(s.zoom + dzoom, 2), 1.0, 4.0))
            if s.mirror:
                dx = -dx                   # "left" means left in the picture people see
            s.pan_x += dx
            s.pan_y += dy
        # keep pan within what this zoom can reach, so pressing past the edge doesn't pile up
        mx, my = self._pan_limits()
        s.pan_x = round(float(np.clip(s.pan_x, -mx, mx)), 3)
        s.pan_y = round(float(np.clip(s.pan_y, -my, my)), 3)
        self._refresh_all()

    def _pan_limits(self):
        size = self.pipeline.frame_size
        if not size:
            return 1.0, 1.0
        fw, fh = size
        ow, oh = map(int, self.s.output_size.lower().split("x"))
        base_w = min(fw, fh * ow / oh)
        cw = base_w / self.s.zoom
        ch = cw * oh / ow
        return max(0.0, 1 - cw / fw), max(0.0, 1 - ch / fh)

    def _refresh_all(self):
        self._building = True
        try:
            for r in self.refreshers:
                r()
        finally:
            self._building = False
        self._update_visibility()
        self._queue_save()
        self._sync_remote()

    def _reset_picture(self):
        self.s.reset_picture()
        self._refresh_all()
        self.toasts.add_toast(Adw.Toast(title="Picture settings reset", timeout=2))

    def _rebuild_preset_menus(self):
        self.presets_menu.remove_all()
        self.delete_menu.remove_all()
        names = st.list_presets()
        if not names:
            item = Gio.MenuItem.new("No presets yet", "win.none")
            self.presets_menu.append_item(item)
        for n in names:
            for menu, action in ((self.presets_menu, "win.load-preset"), (self.delete_menu, "win.delete-preset")):
                item = Gio.MenuItem.new(n, None)
                item.set_action_and_target_value(action, GLib.Variant.new_string(n))
                menu.append_item(item)

    def _save_preset_dialog(self):
        dlg = Adw.AlertDialog(heading="Save Preset",
                              body="Saves the current picture, background, framing, look and overlays.")
        entry = Gtk.Entry(placeholder_text="Preset name", activates_default=True)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("save", "Save")
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("save")
        dlg.set_close_response("cancel")

        def resp(d, r):
            name = entry.get_text().strip()
            if r == "save" and name:
                saved = st.save_preset(name, self.s)
                self._rebuild_preset_menus()
                self.toasts.add_toast(Adw.Toast(title=f"Saved preset “{saved}”", timeout=2))
        dlg.connect("response", resp)
        dlg.present(self)

    def _on_load_preset(self, _a, param):
        name = param.get_string()
        if st.load_preset(name, self.s):
            self._refresh_all()
            self.toasts.add_toast(Adw.Toast(title=f"Loaded “{name}”", timeout=2))

    def _on_delete_preset(self, _a, param):
        st.delete_preset(param.get_string())
        self._rebuild_preset_menus()

    def _on_pause(self, btn):
        off = btn.get_active()
        self.s.paused = off
        btn.set_icon_name("camera-disabled-symbolic" if off else "camera-video-symbolic")
        btn.set_tooltip_text("Turn camera on" if off else "Turn camera off")

    def _setup_vcam_dialog(self):
        cmd = f"sudo sh {SETUP_SCRIPT}"
        if not v4l2.loopback_module_available():
            body = ("Lumen sends its video to other apps through a virtual webcam, which needs the "
                    "v4l2loopback kernel module. It isn't installed. Install it with:\n\n"
                    "sudo apt install v4l2loopback-dkms\n\nthen come back here.")
            dlg = Adw.AlertDialog(heading="Virtual Camera", body=body)
            dlg.add_response("ok", "OK")
            dlg.present(self)
            return
        dlg = Adw.AlertDialog(
            heading="Set Up Virtual Camera",
            body="Lumen will create a webcam called “Lumen Camera” that Zoom, Meet, Teams, "
                 "Discord, OBS and browsers can use. This needs your password once and stays set up "
                 "after restarts.\n\nTo do it yourself instead, run:")
        lab = Gtk.Label(label=cmd, selectable=True, wrap=True, xalign=0)
        lab.add_css_class("monospace")
        lab.add_css_class("card")
        lab.set_margin_top(4)
        dlg.set_extra_child(lab)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("copy", "Copy Command")
        dlg.add_response("run", "Set Up")
        dlg.set_response_appearance("run", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("run")

        def resp(d, r):
            if r == "copy":
                self.get_clipboard().set(cmd)
                self.toasts.add_toast(Adw.Toast(title="Command copied", timeout=2))
            elif r == "run":
                self._run_setup()
        dlg.connect("response", resp)
        dlg.present(self)

    def _run_setup(self):
        def work():
            try:
                p = subprocess.run(["pkexec", "sh", str(SETUP_SCRIPT)], capture_output=True, text=True)
                ok, msg = p.returncode == 0, (p.stderr or p.stdout).strip()
                if p.returncode in (126, 127) and not msg:
                    msg = "Cancelled"
            except OSError as e:
                ok, msg = False, str(e)
            GLib.idle_add(done, ok, msg)

        def done(ok, msg):
            if ok:
                self.pipeline._vcam_retry = 0
                self.toasts.add_toast(Adw.Toast(title="Lumen Camera is ready", timeout=3))
            else:
                self.toasts.add_toast(Adw.Toast(title=f"Setup failed: {msg.splitlines()[-1] if msg else 'unknown error'}",
                                                timeout=6))
            return False
        threading.Thread(target=work, daemon=True).start()

    def _about(self):
        Adw.AboutDialog(application_name="Lumen", application_icon="camera-web", version=__version__,
                        comments="A webcam studio for Linux: adjust, frame and restyle your webcam, "
                                 "then use it in any video app.",
                        license_type=Gtk.License.MIT_X11, website=WEBSITE,
                        issue_url=f"{WEBSITE}/issues").present(self)

    # ================================================================ studio light

    def _light_desired(self) -> Desired:
        return Desired(self.s.light_on, self.s.light_brightness, self.s.light_kelvin)

    def _ha_publish(self):
        self.ha.publish_state(self.s.light_on, self.s.light_brightness, self.s.light_kelvin)

    def _light_changed(self, attr):
        ha_wanted = self.s.light_enabled and self.s.light_ha
        if attr in ("light_enabled", "light_ha"):
            if ha_wanted:
                self._ha_publish()
                self.ha.start()
            else:
                threading.Thread(target=self.ha.stop, daemon=True).start()
        if attr == "light_enabled":
            if self.s.light_enabled:
                self.light.start(self._light_desired())
            else:
                threading.Thread(target=self.light.stop, daemon=True).start()
        elif attr != "light_ha" and self.s.light_enabled:
            self.light.apply(self._light_desired())
            self._ha_publish()

    def _on_ha_command(self, cmd):
        if not self.s.light_enabled:
            return False
        self.s.light_on = cmd["on"]
        self.s.light_brightness = cmd.get("brightness", self.s.light_brightness)
        self.s.light_kelvin = cmd.get("kelvin", self.s.light_kelvin)
        self._refresh_all()
        self.light.apply(self._light_desired())
        self._ha_publish()
        return False

    def _on_ha_status(self, state, detail):
        self.ha_status_row.set_subtitle(GLib.markup_escape_text(detail or state.capitalize()))
        return False

    def _light_preset(self, bri, k):
        self.s.light_on, self.s.light_brightness, self.s.light_kelvin = True, bri, k
        self._refresh_all()
        if self.s.light_enabled:
            self.light.apply(self._light_desired())
            self._ha_publish()

    def _on_light_reading(self, r):
        self.s.light_brightness, self.s.light_kelvin = r["brightness"], r["kelvin"]
        self._refresh_all()
        self._ha_publish()
        return False

    def _on_light_status(self, state, detail):
        texts = {
            "off": "Off",
            "unpaired": "No light paired yet",
            "searching": "Looking for the light…",
            "connected": "Connected",
        }
        actions = {"unpaired": "Pair…", "pairing-failed": "Try Again", "unavailable": "Retry"}
        self.light_status_row.set_subtitle(GLib.markup_escape_text(texts.get(state) or detail or state))
        self.light_action.set_label(actions.get(state, ""))
        self.light_action.set_visible(state in actions)
        self.ha.set_available(state == "connected")
        self.light_btn_header.set_tooltip_text(
            "Studio light on/off" + ("" if state == "connected" else f" ({texts.get(state) or 'not connected'})"))
        return False

    def _on_light_action(self, *_):
        if self.light.state == "unavailable":
            self.light.reconnect()
            return
        dlg = Adw.AlertDialog(
            heading="Pair a studio light",
            body="A light can only belong to one app. First remove it in SmallGoGo (or factory-reset it), "
                 "keep it powered on, and close SmallGoGo on your phone. Pairing takes about 20 seconds.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("pair", "Pair")
        dlg.set_response_appearance("pair", Adw.ResponseAppearance.SUGGESTED)
        dlg.connect("response", lambda _d, r: r == "pair" and self.light.pair())
        dlg.present(self)

    # ================================================================ persistence / shutdown

    def _queue_save(self):
        if not self._save_pending:
            self._save_pending = True
            GLib.timeout_add(800, self._save)

    def _save(self):
        self._save_pending = False
        try:
            self.s.save()
        except OSError as e:
            print(f"lumen: could not save settings: {e}")
        return False

    def _on_active_changed(self, *_):
        self._last_active = GLib.get_monotonic_time()
        self._update_preview_wanted()

    def _update_preview_wanted(self, *_):
        """The preview keeps the webcam on, so only while someone may be looking at it.
        A window left open behind others counts as on screen, so after PREVIEW_IDLE
        unfocused seconds the preview pauses (an app using Lumen Camera keeps it running);
        focusing the window resumes it."""
        shown = self.get_visible() and not self.is_suspended()
        attended = self.is_active() or GLib.get_monotonic_time() - self._last_active < PREVIEW_IDLE * 1e6
        self.pipeline.preview_wanted = shown and attended
        self.pipeline.preview_idle = shown and not attended
        return True

    def _on_close(self, *_):
        app = self.get_application()
        if self.s.run_in_background and not getattr(app, "quitting", False):
            self.set_visible(False)
            self._save()
            if not self.s.background_notice_shown:
                self.s.background_notice_shown = True
                self._queue_save()
                n = Gio.Notification.new("Lumen is still running")
                n.set_body("Lumen Camera stays available to your apps. Your webcam only turns on when "
                           "an app uses it. Open Lumen to change settings or quit.")
                n.add_button("Quit Lumen", "app.quit")
                app.send_notification("background", n)
            return True
        self.shutdown()
        return False

    def shutdown(self):
        self.ha.stop()
        self.light.stop()
        if self.pipeline.is_alive():
            self.pipeline.stop()
            self.pipeline.join(timeout=3)
        if self._hw:
            self._hw.close()
            self._hw = None
        self._save()


PREVIEW_IDLE = 120   # seconds


AUTOSTART_FILE = Path(GLib.get_user_config_dir()) / "autostart" / f"{APP_ID}.desktop"


def set_autostart(enabled: bool):
    if not enabled:
        AUTOSTART_FILE.unlink(missing_ok=True)
        return
    run = Path(__file__).resolve().parent.parent / "run.sh"
    AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_FILE.write_text(
        "[Desktop Entry]\nType=Application\nName=Lumen\nComment=Lumen Camera in the background\n"
        f"Exec={run} --background\nIcon=camera-web\nTerminal=false\nNoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n")


class LumenApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.win = None
        self.quitting = False
        self.add_main_option("background", ord("b"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start without a window (Lumen Camera stays available)", None)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit_fully())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Ctrl>q"])
        self.set_accels_for_action("win.save-preset", ["<Ctrl>s"])

    def quit_fully(self):
        self.quitting = True
        if self.win:
            self.win.shutdown()
        self.quit()

    def do_command_line(self, cmdline):
        opts = cmdline.get_options_dict().end().unpack()
        if opts.get("background"):
            if self.win is None:
                self.win = Window(self)   # created hidden: the pipeline runs, no window shown
        else:
            self.activate()
        return 0

    def do_activate(self):
        if self.win is None:
            self.win = Window(self)
        self.win.present()
