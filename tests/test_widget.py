"""The Lumen Controls widget driving Lumen's remote actions over the session bus.

Uses Lumen's real action code on a stand-in window (no camera, no pipeline) under a test-only bus
name, and the real widget window, which is created but never shown."""
import os
import time
from types import SimpleNamespace

import pytest

if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    pytest.skip("needs a desktop session", allow_module_level=True)

TEST_ID = f"io.github.moorew.LumenTest{os.getpid()}"   # never the real Lumen's name
os.environ["LUMEN_APP_ID"] = TEST_ID

from gi.repository import Gio, GLib  # noqa: E402

from lumen import widget  # noqa: E402
from lumen.settings import Settings  # noqa: E402
from lumen.ui import Window  # noqa: E402


class FakeLumen:
    """Just the parts of Lumen's Window that the remote actions use."""
    _install_remote_actions = Window._install_remote_actions
    _sync_remote = Window._sync_remote
    _remote_frame = Window._remote_frame
    _remote_set = Window._remote_set
    _pan_limits = Window._pan_limits
    set = Window.set

    def __init__(self, app):
        self.app = app
        self.s = Settings()
        self.s.light_enabled = True
        self.s.light_on = False
        self._building = False
        self.pipeline = SimpleNamespace(frame_size=(1920, 1080),
                                        framer=SimpleNamespace(zoom=1.6, cx=0.6, cy=0.5))
        self.light_changes = []

    def get_application(self):
        return self.app

    def _show_widget(self):
        self.widget_started = True

    def _update_visibility(self):
        pass

    def _queue_save(self):
        pass

    def _light_changed(self, attr):
        self.light_changes.append((attr, getattr(self.s, attr)))

    def _refresh_all(self):
        self._sync_remote()


def spin(pred, timeout=3.0):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        ctx.iteration(False)
        time.sleep(0.005)
    return pred()


@pytest.fixture(scope="module")
def rig():
    lumen_app = Gio.Application(application_id=TEST_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
    lumen = FakeLumen(lumen_app)
    lumen._install_remote_actions()
    lumen_app.register(None)
    wapp = widget.Adw.Application(application_id=TEST_ID + ".Controls",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
    wapp.register(None)
    win = widget.ControlsWindow(wapp)            # never presented: nothing appears on screen
    assert spin(lambda: win.light_btn.get_sensitive()), "widget never saw Lumen's actions"
    yield lumen, win
    win.destroy()


def _click(btn, lumen, pred):
    btn.emit("clicked")
    assert spin(pred), "action did not reach Lumen"


def _button(win, tip):
    grid = win._grid
    for child in grid:
        if child.get_tooltip_text() == tip:
            return child
    raise LookupError(tip)


def test_light_toggles_both_ways(rig):
    lumen, win = rig
    assert win.center.get_visible_child_name() == "light"
    _click(win.light_btn, lumen, lambda: lumen.s.light_on)
    assert ("light_on", True) in lumen.light_changes
    assert spin(lambda: win.light_btn.get_active())
    _click(win.light_btn, lumen, lambda: not lumen.s.light_on)


def test_light_follows_changes_made_in_lumen(rig):
    lumen, win = rig
    lumen.set("light_on", True)
    assert spin(lambda: win.light_btn.get_active())
    lumen.set("light_on", False)
    assert spin(lambda: not win.light_btn.get_active())


def test_zoom_and_pan(rig):
    lumen, win = rig
    lumen.s.framing, lumen.s.zoom, lumen.s.pan_x, lumen.s.pan_y = "manual", 2.0, 0.0, 0.0
    _click(_button(win, "Zoom in"), lumen, lambda: lumen.s.zoom == pytest.approx(2.1))
    _click(_button(win, "Pan right"), lumen, lambda: lumen.s.pan_x > 0)
    _click(_button(win, "Pan up"), lumen, lambda: lumen.s.pan_y < 0)
    assert spin(lambda: "2.1" in (win.reset_btn.get_tooltip_text() or ""))


def test_pan_is_clamped_to_reachable_range(rig):
    lumen, _ = rig
    lumen.s.framing, lumen.s.zoom, lumen.s.pan_x = "manual", 2.0, 0.0
    for _ in range(40):
        lumen._remote_frame(dx=0.05)
    assert lumen.s.pan_x == pytest.approx(0.5)        # at 2× the crop centre can move half the frame
    lumen._remote_frame(dzoom=-1.0)                    # back to 1×: nowhere left to pan
    assert lumen.s.zoom == 1.0 and lumen.s.pan_x == 0.0


def test_mirror_keeps_left_meaning_left(rig):
    lumen, _ = rig
    lumen.s.framing, lumen.s.zoom, lumen.s.pan_x, lumen.s.mirror = "manual", 2.0, 0.0, True
    lumen._remote_frame(dx=-0.05)                      # "pan left" in the mirrored picture
    assert lumen.s.pan_x > 0
    lumen.s.mirror = False


def test_panning_takes_over_from_face_tracking_without_a_jump(rig):
    lumen, _ = rig
    lumen.s.framing = "follow"
    lumen._remote_frame(dy=0.05)
    assert lumen.s.framing == "manual"
    assert lumen.s.zoom == pytest.approx(1.6) and lumen.s.pan_x == pytest.approx(0.2, abs=0.01)


def test_reset_framing(rig):
    lumen, win = rig
    lumen.s.zoom, lumen.s.pan_x = 2.5, 0.3
    _click(win.reset_btn, lumen, lambda: lumen.s.zoom == 1.0 and lumen.s.pan_x == 0.0)


def test_light_disabled_in_lumen_greys_out_the_switch(rig):
    lumen, win = rig
    lumen.s.light_enabled = False
    lumen._sync_remote()
    assert spin(lambda: not win.light_btn.get_sensitive())
    lumen.s.light_enabled = True
    lumen._sync_remote()
    assert spin(lambda: win.light_btn.get_sensitive())


def test_press_acts_at_once_and_repeats_while_held(rig):
    lumen, win = rig
    lumen.s.framing, lumen.s.zoom, lumen.s.pan_x = "manual", 4.0, -0.7
    target = GLib.Variant("(dd)", (0.01, 0))
    win._start_repeat("lumen.pan", target)            # what pressing an arrow does
    assert spin(lambda: lumen.s.pan_x > -0.7, 0.3)    # moved before any repeat delay
    first = lumen.s.pan_x
    spin(lambda: False, widget.REPEAT_DELAY / 1000 + 0.4)
    held = lumen.s.pan_x
    assert held > first + 0.02                         # kept going while held
    win._stop_repeat()                                 # finger lifted
    spin(lambda: False, 0.3)
    after = lumen.s.pan_x
    spin(lambda: False, 0.3)
    assert lumen.s.pan_x == after


def test_size_scales_and_is_clamped(rig):
    _, win = rig
    win.apply_size(96)
    assert win._grid.get_row_spacing() == round(96 * 0.12)
    win.apply_size(5000)
    assert win._grid.get_row_spacing() == round(widget.MAX_SIZE * 0.12)
    win.apply_size(widget.DEFAULT_SIZE)


def test_size_option_is_validated(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "STATE_FILE", tmp_path / "widget.json")
    assert widget.main(["lumen", "--size", "big"]) == 2
    assert not (tmp_path / "widget.json").exists()


def test_widget_follows_lumens_size_setting(rig, tmp_path, monkeypatch):
    lumen, win = rig
    monkeypatch.setattr(widget, "STATE_FILE", tmp_path / "widget.json")
    lumen.set("widget_size", 132)
    assert spin(lambda: win._grid.get_row_spacing() == round(132 * 0.12))
    assert '"button_size": 132' in (tmp_path / "widget.json").read_text()


def test_opening_the_widget_turns_lumens_switch_on(rig):
    lumen, _ = rig
    assert spin(lambda: lumen.s.widget_enabled)       # the rig's widget announced itself


def test_close_button_and_lumens_switch(rig, monkeypatch, tmp_path):
    lumen, _ = rig
    monkeypatch.setattr(widget, "STATE_FILE", tmp_path / "widget.json")
    app = widget.Adw.Application(application_id=TEST_ID + ".Controls2", flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.register(None)
    # the widget's x: Lumen's setting goes off
    w1 = widget.ControlsWindow(app)
    assert spin(lambda: w1.group is not None and w1.group.has_action("widget-visible"))
    w1._on_close_clicked()
    assert spin(lambda: not lumen.s.widget_enabled)
    # switched off in Lumen: an open widget closes itself
    lumen.set("widget_enabled", True)
    w2 = widget.ControlsWindow(app)
    closed = []
    w2.close = lambda: closed.append(True)            # never shown, so watch the call itself
    assert spin(lambda: w2.group is not None and w2.group.has_action("widget-visible"))
    lumen.set("widget_enabled", False)
    assert spin(lambda: closed)


def test_light_sliders_set_lumen(rig):
    lumen, win = rig
    lumen.s.light_enabled = True
    lumen._sync_remote()
    bri, tone = win.sliders["light-brightness"], win.sliders["light-kelvin"]
    assert spin(lambda: bri.get_sensitive() and tone.get_sensitive())
    bri.set_value(73)
    assert spin(lambda: lumen.s.light_brightness == 73)
    assert ("light_brightness", 73) in lumen.light_changes
    tone.set_value(3240)                                  # snaps to the light's 100 K steps
    assert spin(lambda: lumen.s.light_kelvin == 3200)
    assert win._labels["light-kelvin"].get_label() == "3200 K"


def test_light_sliders_follow_lumen(rig):
    lumen, win = rig
    win._moved_at.clear()
    lumen.s.light_brightness, lumen.s.light_kelvin = 20, 6000   # e.g. from Home Assistant
    lumen._refresh_all()
    assert spin(lambda: win.sliders["light-brightness"].get_value() == 20
                and win.sliders["light-kelvin"].get_value() == 6000)
    assert win._labels["light-brightness"].get_label() == "20 %"


def test_light_sliders_grey_out_without_light_control(rig):
    lumen, win = rig
    lumen.s.light_enabled = False
    lumen._sync_remote()
    assert spin(lambda: not win.sliders["light-brightness"].get_sensitive())
    lumen.s.light_enabled = True
    lumen._sync_remote()
    assert spin(lambda: win.sliders["light-kelvin"].get_sensitive())
