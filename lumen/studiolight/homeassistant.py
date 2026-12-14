"""Home Assistant bridge: publishes the studio light over MQTT discovery as a light entity.

Credentials come from ~/.config/lumen/mqtt.env (keep it mode 600), never from settings.json:

    MQTT_HOST=192.168.1.10
    MQTT_PORT=1883
    MQTT_USER=lumen
    MQTT_PASSWORD=...
    # optional: MQTT_DISCOVERY_PREFIX=homeassistant

Uses the JSON schema: HA sends {"state": "ON", "brightness": 0-100, "color_temp": kelvin} and
Lumen reports the same shape. Availability is "online" only while Lumen is connected to the light,
and the broker publishes "offline" for us if Lumen goes away (last will).
"""
from __future__ import annotations

import json
import logging
import os
import socket
from pathlib import Path

from .controller import KELVIN_MAX, KELVIN_MIN

log = logging.getLogger("lumen.ha")

ENV_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "lumen" / "mqtt.env"
UNIQUE_ID = "smallrig_rc120b_studio"
BASE = "lumen/studio_light"
STATE_T, SET_T, AVAIL_T = f"{BASE}/state", f"{BASE}/set", f"{BASE}/availability"


def load_env(path: Path = ENV_FILE) -> dict | None:
    try:
        text = path.read_text()
    except OSError:
        return None
    env = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env if env.get("MQTT_HOST") else None


def discovery_payload(version: str) -> dict:
    return {
        "name": None,  # entity takes the device name: "Studio Light Control"
        "unique_id": UNIQUE_ID,
        "schema": "json",
        "command_topic": SET_T,
        "state_topic": STATE_T,
        "availability_topic": AVAIL_T,
        "brightness": True,
        "brightness_scale": 100,
        "supported_color_modes": ["color_temp"],
        "color_temp_kelvin": True,
        "min_kelvin": KELVIN_MIN,
        "max_kelvin": KELVIN_MAX,
        "icon": "mdi:spotlight-beam",
        "device": {
            "identifiers": [UNIQUE_ID],
            "name": "Studio Light Control",
            "manufacturer": "SmallRig",
            "model": "RC 120B",
        },
        "origin": {"name": "Lumen", "sw_version": version, "support_url": "https://github.com/moorew/lumen"},
    }


def parse_command(payload: bytes) -> dict | None:
    """HA JSON command -> {"on": bool, "brightness"?: int, "kelvin"?: int}."""
    try:
        d = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("state") not in ("ON", "OFF"):
        return None
    out = {"on": d["state"] == "ON"}
    if "brightness" in d:
        b = max(0, min(100, int(round(float(d["brightness"])))))
        if b == 0:
            out["on"] = False
        else:
            out["brightness"] = b
    if "color_temp" in d:
        out["kelvin"] = max(KELVIN_MIN, min(KELVIN_MAX, int(round(float(d["color_temp"])))))
    return out


def state_payload(on: bool, brightness: int, kelvin: int) -> str:
    return json.dumps({"state": "ON" if on else "OFF", "brightness": brightness,
                       "color_mode": "color_temp", "color_temp": kelvin})


class HomeAssistantBridge:
    """Thin wrapper around a paho client running its own network thread.

    on_command(dict) and on_status(state, detail) are called on that thread.
    """

    def __init__(self, version: str, on_command, on_status):
        self.version, self.on_command, self.on_status = version, on_command, on_status
        self.client = None
        self._available = False
        self._state: str | None = None

    def start(self) -> bool:
        if self.client:
            return True
        env = load_env()
        if not env:
            self.on_status("no-config", f"Add your broker details to {ENV_FILE}")
            return False
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self.on_status("no-config", "Missing Python package paho-mqtt. Run ./install.sh again.")
            return False
        self.prefix = env.get("MQTT_DISCOVERY_PREFIX", "homeassistant")
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"lumen-{socket.gethostname()}")
        if env.get("MQTT_USER"):
            c.username_pw_set(env["MQTT_USER"], env.get("MQTT_PASSWORD") or None)
        c.will_set(AVAIL_T, "offline", qos=1, retain=True)
        c.reconnect_delay_set(2, 60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self.host = f"{env['MQTT_HOST']}:{env.get('MQTT_PORT', '1883')}"
        self.on_status("connecting", f"Connecting to {self.host}…")
        c.connect_async(env["MQTT_HOST"], int(env.get("MQTT_PORT", 1883)), keepalive=60)
        c.loop_start()
        self.client = c
        return True

    def stop(self):
        c, self.client = self.client, None
        if c:
            try:
                c.publish(AVAIL_T, "offline", qos=1, retain=True).wait_for_publish(2)
            except Exception:
                pass
            c.disconnect()
            c.loop_stop()
        self.on_status("off", "")

    def set_available(self, available: bool):
        self._available = available
        if self.client and self.client.is_connected():
            self.client.publish(AVAIL_T, "online" if available else "offline", qos=1, retain=True)

    def publish_state(self, on: bool, brightness: int, kelvin: int):
        self._state = state_payload(on, brightness, kelvin)
        if self.client and self.client.is_connected():
            self.client.publish(STATE_T, self._state, qos=1, retain=True)

    # ---- paho callbacks (network thread)

    def _announce(self):
        c = self.client
        c.publish(f"{self.prefix}/light/{UNIQUE_ID}/config", json.dumps(discovery_payload(self.version)),
                  qos=1, retain=True)
        c.publish(AVAIL_T, "online" if self._available else "offline", qos=1, retain=True)
        if self._state:
            c.publish(STATE_T, self._state, qos=1, retain=True)

    def _on_connect(self, c, _ud, _flags, rc, _props):
        if rc.is_failure:
            self.on_status("error", f"Broker refused the connection: {rc}")
            return
        c.subscribe([(SET_T, 1), (f"{self.prefix}/status", 1)])
        self._announce()
        self.on_status("connected", f"Connected to {self.host}")

    def _on_disconnect(self, _c, _ud, _flags, rc, _props):
        if self.client:
            self.on_status("connecting", f"Lost the broker ({rc}), retrying…")

    def _on_message(self, _c, _ud, msg):
        if msg.topic == SET_T:
            cmd = parse_command(msg.payload)
            if cmd:
                self.on_command(cmd)
        elif msg.topic.endswith("/status") and msg.payload == b"online":
            self._announce()  # Home Assistant restarted: send discovery again
