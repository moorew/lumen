"""Lumen Controls: a small floating square to pan and zoom the shot and switch the studio light,
without opening Lumen's window.

It is a remote for the Lumen that is already running: Lumen publishes its "light", "light-brightness",
"light-kelvin", "zoom", "pan" and "reset-framing" actions on the session bus (GApplication does this for app actions), and the
buttons here are bound to them. The light keeps its single Bluetooth connection in Lumen, and the
widget needs only GTK, so it starts fast and uses next to no memory or CPU.

Run it with `lumen --widget` (or `python -m lumen.widget`).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

# GNOME on Wayland doesn't let a window keep itself above others; through XWayland it can.
if os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY") and "GDK_BACKEND" not in os.environ:
    os.environ["GDK_BACKEND"] = "x11"

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

try:
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11  # noqa: E402
except (ValueError, ImportError):
    GdkX11 = None

LUMEN_ID = os.environ.get("LUMEN_APP_ID", "io.github.moorew.Lumen")   # overridable for tests
LUMEN_PATH = "/" + LUMEN_ID.replace(".", "/")
APP_ID = "io.github.moorew.Lumen.Controls"
RUN_SH = Path(__file__).resolve().parent.parent / "run.sh"
STATE_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "lumen" / "widget.json"

PAN_STEP = 0.05        # pan units per press (-1..1 spans the frame)
ZOOM_STEP = 0.1        # × per press
REPEAT_DELAY = 350     # ms before a held button starts repeating
REPEAT_EVERY = 70      # ms between repeats

# the light's sliders: (action, tooltip, low, high, step, value format, extra CSS class)
KELVIN_MIN, KELVIN_MAX = 2700, 6500     # as lumen/studiolight/controller.py (not imported: it needs bleak)
SLIDERS = (("light-brightness", "Light brightness", 0, 100, 1, "{} %", "brightness"),
           ("light-kelvin", "Light colour (warm ↓ ↑ cool)", KELVIN_MIN, KELVIN_MAX, 100, "{} K", "tone"))
ECHO_GRACE = 0.6       # s: ignore Lumen's echo of a slider while it's being moved

DEFAULT_SIZE = 96      # button size in px: comfortable for a fingertip (Lumen → Widget, or --size)
MIN_SIZE, MAX_SIZE = 32, 200


def _css(size: int) -> str:
    """Everything scales with the button size, so the pad stays square and in proportion."""
    r = lambda k: max(1, round(size * k))     # noqa: E731
    return f"""
window.lumen-controls {{ background: none; }}
.pad {{ background-color: alpha(#15161c, 0.88); border-radius: {r(0.42)}px; padding: {r(0.16)}px;
       border: 1px solid alpha(white, 0.08); }}
.pad button {{ min-width: {size}px; min-height: {size}px; padding: 0; border-radius: {r(0.28)}px;
              color: white; background: alpha(white, 0.07); -gtk-icon-size: {r(0.4)}px; }}
.pad button:hover {{ background: alpha(white, 0.14); }}
.pad button:active, .pad button.held {{ background: alpha(white, 0.28); }}
.pad button:disabled {{ color: alpha(white, 0.3); background: alpha(white, 0.03); }}
.pad button.light {{ border-radius: 999px; -gtk-icon-size: {r(0.5)}px; }}
.pad button.light:checked {{ background: #f5c451; color: #1a1408; }}
.pad button.subtle {{ background: none; color: alpha(white, 0.55); -gtk-icon-size: {r(0.32)}px; }}
.pad button.subtle:hover {{ color: white; background: alpha(white, 0.1); }}
.pad scale {{ padding: 0; min-width: {r(0.5)}px; }}
.pad scale trough {{ min-width: {r(0.22)}px; border-radius: 999px; background-color: alpha(white, 0.1); }}
.pad scale highlight, .pad scale trough highlight {{ min-width: {r(0.22)}px; border-radius: 999px; background: #f5c451; }}
.pad scale slider {{ min-width: {r(0.46)}px; min-height: {r(0.46)}px; margin: -{r(0.12)}px;
                    border-radius: 999px; background: white; box-shadow: 0 1px 4px alpha(black, 0.5); }}
.pad scale.tone trough {{ background-image: linear-gradient(to top, #ff9a3c, #ffd2a1, #fff6ec, #d6e6ff, #a9c8ff); }}
.pad scale.tone highlight {{ background: none; }}
.pad scale:disabled {{ opacity: 0.35; }}
.pad .value {{ color: alpha(white, 0.7); font-size: {r(0.15)}px; font-feature-settings: "tnum"; }}
"""


# ------------------------------------------------------------------ X11 window manager hints

class _X11:
    """Just enough Xlib (via ctypes) to ask the window manager to keep the widget above other
    windows on every workspace, out of the taskbar, and to move it to where it was left."""

    def __init__(self):
        import ctypes
        import ctypes.util
        c = ctypes
        x = c.cdll.LoadLibrary(c.util.find_library("X11") or "libX11.so.6")
        x.XOpenDisplay.restype = c.c_void_p
        x.XOpenDisplay.argtypes = [c.c_char_p]
        x.XInternAtom.restype = c.c_ulong
        x.XInternAtom.argtypes = [c.c_void_p, c.c_char_p, c.c_int]
        x.XDefaultRootWindow.restype = c.c_ulong
        x.XDefaultRootWindow.argtypes = [c.c_void_p]
        x.XSendEvent.argtypes = [c.c_void_p, c.c_ulong, c.c_int, c.c_long, c.c_void_p]
        x.XMoveWindow.argtypes = [c.c_void_p, c.c_ulong, c.c_int, c.c_int]
        x.XTranslateCoordinates.argtypes = [c.c_void_p, c.c_ulong, c.c_ulong, c.c_int, c.c_int,
                                            c.POINTER(c.c_int), c.POINTER(c.c_int), c.POINTER(c.c_ulong)]
        x.XFlush.argtypes = [c.c_void_p]
        self.c, self.x = c, x
        self.dpy = x.XOpenDisplay(None)
        if not self.dpy:
            raise OSError("cannot open the X display")
        self.root = x.XDefaultRootWindow(self.dpy)

        class ClientMessage(c.Structure):
            _fields_ = [("type", c.c_int), ("serial", c.c_ulong), ("send_event", c.c_int),
                        ("display", c.c_void_p), ("window", c.c_ulong), ("message_type", c.c_ulong),
                        ("format", c.c_int), ("data", c.c_long * 5)]

        class XEvent(c.Union):
            _fields_ = [("xclient", ClientMessage), ("pad", c.c_long * 24)]
        self.XEvent = XEvent

    def atom(self, name):
        return self.x.XInternAtom(self.dpy, name.encode(), 0)

    def add_state(self, xid, a, b=None):
        ev = self.XEvent()
        m = ev.xclient
        m.type, m.send_event, m.window, m.format = 33, 1, xid, 32        # ClientMessage
        m.message_type = self.atom("_NET_WM_STATE")
        m.data[0], m.data[1], m.data[2], m.data[3] = 1, self.atom(a), self.atom(b) if b else 0, 1  # ADD
        mask = (1 << 20) | (1 << 19)          # SubstructureRedirect | SubstructureNotify
        self.x.XSendEvent(self.dpy, self.root, 0, mask, self.c.byref(ev))
        self.x.XFlush(self.dpy)

    def move(self, xid, x, y):
        self.x.XMoveWindow(self.dpy, xid, int(x), int(y))
        self.x.XFlush(self.dpy)

    def position(self, xid):
        c = self.c
        x, y, child = c.c_int(), c.c_int(), c.c_ulong()
        self.x.XTranslateCoordinates(self.dpy, xid, self.root, 0, 0, c.byref(x), c.byref(y), c.byref(child))
        return x.value, y.value


# ------------------------------------------------------------------ the widget

def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict):
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass


class ControlsWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Lumen Controls", decorated=False, resizable=False)
        self.add_css_class("lumen-controls")
        self.group: Gio.DBusActionGroup | None = None
        self._x11 = None
        self._state = _load_state()
        self._repeat_id = 0

        self._css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self._css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        grid = self._grid = Gtk.Grid(row_homogeneous=True, column_homogeneous=True)
        self._sliders_box = Gtk.Box()
        pad = self._pad = Gtk.Box()
        pad.add_css_class("pad")
        pad.append(grid)
        pad.append(self._sliders_box)
        self.apply_size()
        b = self._button
        grid.attach(b("zoom-out-symbolic", "Zoom out", "lumen.zoom", GLib.Variant.new_double(-ZOOM_STEP)), 0, 0, 1, 1)
        grid.attach(b("go-up-symbolic", "Pan up", "lumen.pan", GLib.Variant("(dd)", (0, -PAN_STEP))), 1, 0, 1, 1)
        grid.attach(b("zoom-in-symbolic", "Zoom in", "lumen.zoom", GLib.Variant.new_double(ZOOM_STEP)), 2, 0, 1, 1)
        grid.attach(b("go-previous-symbolic", "Pan left", "lumen.pan", GLib.Variant("(dd)", (-PAN_STEP, 0))), 0, 1, 1, 1)
        grid.attach(b("go-next-symbolic", "Pan right", "lumen.pan", GLib.Variant("(dd)", (PAN_STEP, 0))), 2, 1, 1, 1)
        grid.attach(b("go-down-symbolic", "Pan down", "lumen.pan", GLib.Variant("(dd)", (0, PAN_STEP))), 1, 2, 1, 1)
        self.reset_btn = b("zoom-original-symbolic", "Reset framing", "lumen.reset-framing", repeat=False)
        self.reset_btn.add_css_class("subtle")
        grid.attach(self.reset_btn, 0, 2, 1, 1)
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Close (Lumen keeps running)")
        close.add_css_class("subtle")
        close.connect("clicked", self._on_close_clicked)
        grid.attach(close, 2, 2, 1, 1)

        # centre: the light switch, or a start button while Lumen isn't running
        self.light_btn = Gtk.ToggleButton(icon_name="display-brightness-symbolic", action_name="lumen.light",
                                          tooltip_text="Studio light on/off")
        self.light_btn.add_css_class("light")
        start = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Lumen isn't running: start it")
        start.connect("clicked", self._start_lumen)
        self.center = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.center.add_named(self.light_btn, "light")
        self.center.add_named(start, "start")
        self.center.set_visible_child_name("start")
        grid.attach(self.center, 1, 1, 1, 1)

        # the light's brightness and colour, beside the pad
        self.sliders: dict[str, Gtk.Scale] = {}
        self._labels: dict[str, Gtk.Label] = {}
        self._moved_at: dict[str, float] = {}
        for name, tip, lo, hi, step, fmt, css in SLIDERS:
            adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step, page_increment=step * 10, value=lo)
            scale = Gtk.Scale(orientation=Gtk.Orientation.VERTICAL, adjustment=adj, inverted=True,
                              draw_value=False, vexpand=True, tooltip_text=tip, sensitive=False)
            scale.add_css_class(css)
            scale.set_increments(step, step * 10)
            label = Gtk.Label(label="–", width_chars=6)
            label.add_css_class("value")
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            col.append(scale)
            col.append(label)
            self._sliders_box.append(col)
            scale.connect("value-changed", self._on_slider, name, step, fmt)
            self.sliders[name], self._labels[name] = scale, label
        self._quiet = False         # set while showing Lumen's value, so it isn't sent back

        # dragging anywhere between the buttons moves the widget
        self.set_child(Gtk.WindowHandle(child=pad))

        Gio.bus_watch_name(Gio.BusType.SESSION, LUMEN_ID, Gio.BusNameWatcherFlags.NONE,
                           self._lumen_appeared, self._lumen_vanished)
        self.connect("map", self._on_map)
        self.connect("close-request", self._on_close)

    def _button(self, icon, tip, action, target=None, repeat=True):
        btn = Gtk.Button(icon_name=icon, tooltip_text=tip, action_name=action)
        if target is not None:
            btn.set_action_target_value(target)
        if repeat:
            # Act the moment the button is pressed and keep going while it's held, like a remote.
            # A drag gesture (unlike a click) isn't abandoned when a fingertip wobbles, and claiming
            # the press keeps the button's own click from acting a second time on release.
            g = Gtk.GestureDrag(propagation_phase=Gtk.PropagationPhase.CAPTURE)

            def pressed(gesture, *_):
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                btn.add_css_class("held")
                self._start_repeat(action, target)

            def done(*_):
                btn.remove_css_class("held")
                self._stop_repeat()
            g.connect("drag-begin", pressed)
            g.connect("drag-end", done)
            g.connect("cancel", done)
            btn.add_controller(g)
        return btn

    def apply_size(self, size: int | None = None):
        if size is None:
            size = self._state.get("button_size", DEFAULT_SIZE)
        size = int(min(MAX_SIZE, max(MIN_SIZE, size)))
        self._css.load_from_string(_css(size))
        gap = max(2, round(size * 0.12))
        self._grid.set_row_spacing(gap)
        self._grid.set_column_spacing(gap)
        self._pad.set_spacing(gap)
        self._sliders_box.set_spacing(max(1, gap // 2))
        if self.get_mapped():
            GLib.timeout_add(150, self._keep_on_screen)   # after the window has taken its new size

    def _keep_on_screen(self):
        """Grown past the edge of its screen: slide back inside it."""
        xid = self._xid()
        if xid is None or self._x11 is None:
            return False
        mon = self.get_display().get_monitor_at_surface(self.get_surface())
        if mon is None:
            return False
        g = mon.get_geometry()
        x, y = self._x11.position(xid)
        w, h = self.get_width(), self.get_height()
        nx = min(max(x, g.x), g.x + max(0, g.width - w))
        ny = min(max(y, g.y), g.y + max(0, g.height - h))
        if (nx, ny) != (x, y):
            self._x11.move(xid, nx, ny)
        return False

    def _on_slider(self, scale, name, step, fmt):
        value = int(round(scale.get_value() / step) * step)
        self._labels[name].set_label(fmt.format(value))
        if self._quiet or self.group is None or not self.group.get_action_enabled(name):
            return
        self._moved_at[name] = time.monotonic()
        state = self.group.get_action_state(name)
        if state is None or state.get_int32() != value:
            self.group.change_action_state(name, GLib.Variant.new_int32(value))

    def _show_slider(self, name, value):
        # while a finger is on it, Lumen's replies lag behind the finger: don't pull it back
        if time.monotonic() - self._moved_at.get(name, 0) < ECHO_GRACE:
            return
        self._quiet = True
        try:
            self.sliders[name].set_value(value)
        finally:
            self._quiet = False

    def _update_sliders(self):
        g = self.group
        for name, scale in self.sliders.items():
            scale.set_sensitive(g is not None and g.has_action(name) and g.get_action_enabled(name))

    def _start_repeat(self, action, target):
        self._stop_repeat()
        name = action.split(".", 1)[1]

        def tick():
            if self.group is None or not self.group.get_action_enabled(name):
                self._repeat_id = 0
                return False
            self.group.activate_action(name, target)
            return True

        def begin():
            self._repeat_id = GLib.timeout_add(REPEAT_EVERY, tick) if tick() else 0
            return False
        if tick():                       # once straight away, then repeat while held
            self._repeat_id = GLib.timeout_add(REPEAT_DELAY, begin)

    def _stop_repeat(self):
        if self._repeat_id:
            GLib.source_remove(self._repeat_id)
            self._repeat_id = 0

    # -------------------------------------------------------------- Lumen connection

    def _lumen_appeared(self, conn, _name, _owner):
        self.group = Gio.DBusActionGroup.get(conn, LUMEN_ID, LUMEN_PATH)
        self.group.connect("action-state-changed", self._on_state)
        self.group.connect("action-added", self._on_action_added)
        self.group.connect("action-enabled-changed", lambda *_: (self._update_light_tip(), self._update_sliders()))
        self.insert_action_group("lumen", self.group)
        self.group.list_actions()        # starts fetching the actions; buttons enable as they arrive
        self.center.set_visible_child_name("light")

    def _lumen_vanished(self, *_):
        self.group = None
        self._stop_repeat()
        self.insert_action_group("lumen", None)
        self.center.set_visible_child_name("start")
        self._update_sliders()

    def _on_action_added(self, g, name):
        if name == "widget-visible" and not g.get_action_state(name).get_boolean():
            # opened from the menu or the command line: tell Lumen's "Show Lumen Controls" switch
            g.change_action_state(name, GLib.Variant.new_boolean(True))
        elif name in ("zoom", "widget-size") or name in self.sliders:
            self._on_state(g, name, g.get_action_state(name))
            self._update_sliders()

    def _on_state(self, _g, name, value):
        if value is None:
            return
        if name == "zoom":
            self.reset_btn.set_tooltip_text(f"Reset framing (now {value.get_double():.1f}×)")
        elif name in self.sliders:
            self._show_slider(name, value.get_int32())
        elif name == "widget-size":
            size = value.get_int32()
            if size != self._state.get("button_size"):
                self._state["button_size"] = size
                _save_state(self._state)          # so it opens at this size without Lumen too
                self.apply_size()
        elif name == "widget-visible" and not value.get_boolean():
            self.close()                          # switched off in Lumen
        self._update_light_tip()

    def _on_close_clicked(self, *_):
        g = self.group
        if g is not None and g.has_action("widget-visible"):
            g.change_action_state("widget-visible", GLib.Variant.new_boolean(False))
        self.close()

    def _update_light_tip(self):
        g = self.group
        if g is not None and g.has_action("light") and not g.get_action_enabled("light"):
            self.light_btn.set_tooltip_text("Turn on studio light control in Lumen first (Light page)")
        else:
            self.light_btn.set_tooltip_text("Studio light on/off")

    def _start_lumen(self, *_):
        try:
            Gio.Subprocess.new([str(RUN_SH), "--background"], Gio.SubprocessFlags.NONE)
        except GLib.Error as e:
            print(f"lumen-controls: could not start Lumen: {e.message}", file=sys.stderr)

    # -------------------------------------------------------------- placement

    def _xid(self):
        surf = self.get_surface()
        if GdkX11 is None or not isinstance(surf, GdkX11.X11Surface):
            return None
        return surf.get_xid()

    def _on_map(self, *_):
        xid = self._xid()
        if xid is None:
            return                       # Wayland: the compositor decides; GNOME's window menu has "Always on Top"
        try:
            self._x11 = _X11()
        except OSError:
            return
        surf = self.get_surface()
        surf.set_skip_taskbar_hint(True)
        surf.set_skip_pager_hint(True)

        def place():
            self._x11.add_state(xid, "_NET_WM_STATE_ABOVE", "_NET_WM_STATE_STICKY")
            pos = self._state.get("position")
            if pos:
                self._x11.move(xid, *pos)
            else:
                mon = self.get_display().get_monitors().get_item(0)
                if mon is not None:
                    g = mon.get_geometry()
                    self._x11.move(xid, g.x + g.width - self.get_width() - 32, g.y + 96)
            return False
        # the window manager takes over the window shortly after it is mapped
        GLib.timeout_add(120, place)
        GLib.timeout_add_seconds(4, self._remember_position)

    def _remember_position(self):
        xid = self._xid()
        if xid is None or self._x11 is None:
            return False
        pos = list(self._x11.position(xid))
        if pos != self._state.get("position"):
            self._state["position"] = pos
            _save_state(self._state)
        return True

    def _on_close(self, *_):
        self._remember_position()
        return False


class ControlsApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.win = None

    def do_activate(self):
        if self.win is None:
            Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
            self.win = ControlsWindow(self)
        else:
            # launched again (perhaps with --size): pick up the saved size
            self.win._state["button_size"] = _load_state().get("button_size", DEFAULT_SIZE)
            self.win.apply_size()
        self.win.present()


def main(argv=None):
    """`lumen --widget [--size PX]`: --size sets the button size in pixels (default 72) and is remembered."""
    argv = list(argv if argv is not None else sys.argv)
    if "--size" in argv:
        k = argv.index("--size")
        try:
            size = int(argv[k + 1])
        except (IndexError, ValueError):
            print("lumen --widget --size needs a number of pixels, e.g. --size 96", file=sys.stderr)
            return 2
        state = _load_state()
        state["button_size"] = int(min(MAX_SIZE, max(MIN_SIZE, size)))
        _save_state(state)
    GLib.set_prgname(APP_ID)           # window class, so the desktop matches it to its menu entry
    return ControlsApp().run(argv[:1])


if __name__ == "__main__":
    sys.exit(main())
