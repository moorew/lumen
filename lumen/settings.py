"""User settings, persisted as JSON in ~/.config/lumen."""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "lumen"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
PRESETS_DIR = CONFIG_DIR / "presets"
LUTS_DIR = CONFIG_DIR / "luts"


@dataclass
class Settings:
    # source / output
    camera: str = ""               # bus id of the preferred camera ("" = first one found)
    capture_size: str = "1920x1080"
    output_size: str = "1280x720"
    fps: int = 30
    paused: bool = False
    mirror: bool = False
    rotation: int = 0              # 0, 90, 180, 270
    tilt: float = 0.0              # fine rotation in degrees
    hw_controls: dict = field(default_factory=dict)   # {camera bus: {control id: value}}

    # image
    exposure: float = 0.0          # EV, -2..2
    brightness: int = 0            # -100..100
    contrast: int = 0
    gamma: int = 0
    saturation: int = 0
    vibrance: int = 0
    temperature: int = 0
    tint: int = 0
    sharpness: int = 0             # negative = soften
    low_light: int = 0             # 0..100
    face_exposure: bool = False

    # background
    bg_mode: str = "none"          # none, portrait, privacy, image, color
    bg_strength: int = 50
    bg_image: str = ""
    bg_color: str = "#24273a"
    separation: str = "ai"         # ai, chroma
    chroma_key: str = "green"      # green, blue
    chroma_tolerance: int = 40
    edge_softness: int = 35

    # framing
    framing: str = "manual"        # manual, follow, auto_zoom
    zoom: float = 1.0
    pan_x: float = 0.0
    pan_y: float = 0.0
    auto_distance: int = 50
    tracking_speed: int = 50

    # look & light
    look: str = "none"
    look_intensity: int = 100
    spotlight: int = 0
    vignette: int = 0

    # overlays
    text_enabled: bool = False
    text_title: str = ""
    text_subtitle: str = ""
    text_position: str = "bottom-left"
    text_accent: str = "#8aadf4"
    logo_enabled: bool = False
    logo_path: str = ""
    logo_position: str = "top-right"
    logo_size: int = 15
    logo_opacity: int = 90

    # studio light (SmallRig SmallGoGo, Bluetooth Mesh)
    light_enabled: bool = False
    light_on: bool = True
    light_brightness: int = 50     # %
    light_kelvin: int = 4300       # 2700..6500
    light_ha: bool = False         # share with Home Assistant over MQTT (credentials in mqtt.env)

    show_stats: bool = False
    run_in_background: bool = True
    # Lumen Controls desktop widget (lumen/widget.py)
    widget_enabled: bool = False   # show the floating controls
    widget_size: int = 96          # button size in px
    start_at_login: bool = False
    background_notice_shown: bool = False

    # keys that describe the picture (saved in presets); device/output keys are left out
    PRESET_EXCLUDE = ("camera", "capture_size", "output_size", "fps", "paused", "hw_controls", "show_stats",
                      "run_in_background", "start_at_login", "background_notice_shown",
                      "light_enabled", "light_on", "light_brightness", "light_kelvin", "light_ha",
                      "widget_enabled", "widget_size")

    def to_dict(self, preset: bool = False) -> dict:
        d = dataclasses.asdict(self)
        if preset:
            for k in self.PRESET_EXCLUDE:
                d.pop(k, None)
        return d

    def update(self, d: dict):
        names = {f.name: f for f in dataclasses.fields(self)}
        for k, v in d.items():
            if k in names:
                cur = getattr(self, k)
                try:
                    if isinstance(cur, bool):
                        v = bool(v)
                    elif isinstance(cur, int):
                        v = int(v)
                    elif isinstance(cur, float):
                        v = float(v)
                except (TypeError, ValueError):
                    continue
                setattr(self, k, v)

    def reset_picture(self):
        fresh = Settings()
        self.update(fresh.to_dict(preset=True))

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        try:
            s.update(json.loads(SETTINGS_FILE.read_text()))
        except (OSError, ValueError):
            pass
        s.paused = False
        return s

    def save(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2))
        tmp.replace(SETTINGS_FILE)


def list_presets() -> list[str]:
    if not PRESETS_DIR.exists():
        return []
    return sorted(p.stem for p in PRESETS_DIR.glob("*.json"))


def save_preset(name: str, s: Settings):
    PRESETS_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in name if c not in "/\\\0").strip() or "Preset"
    (PRESETS_DIR / f"{safe}.json").write_text(json.dumps(s.to_dict(preset=True), indent=2))
    return safe


def load_preset(name: str, s: Settings) -> bool:
    try:
        d = json.loads((PRESETS_DIR / f"{name}.json").read_text())
    except (OSError, ValueError):
        return False
    s.reset_picture()
    s.update(d)
    return True


def delete_preset(name: str):
    try:
        (PRESETS_DIR / f"{name}.json").unlink()
    except OSError:
        pass
