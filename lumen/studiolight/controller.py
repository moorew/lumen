"""Keeps one Bluetooth link to the studio light and applies the settings the UI asks for.

Runs its own asyncio loop on a thread. The UI calls apply()/pair()/reconnect() from any
thread and gets status and readings back through callbacks (called on this thread).
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass

log = logging.getLogger("lumen.light")

KELVIN_MIN, KELVIN_MAX = 2700, 6500
DEBOUNCE = 0.15        # seconds to gather slider movements into one command
POLL = 20.0            # seconds between status reads while idle (keeps the link honest)
BACKOFF = (3, 6, 12, 30)
POWER_ON_SETTLE = 0.6  # seconds


@dataclass
class Desired:
    on: bool = True
    brightness: int = 50
    kelvin: int = 4300


class LightController:
    def __init__(self, on_status, on_reading):
        """on_status(state, detail): state is one of off, missing-deps, unpaired, searching,
        connected, unavailable, pairing. on_reading({"brightness", "kelvin"}) reports the light's own values."""
        self.on_status, self.on_reading = on_status, on_reading
        self._lock = threading.Lock()
        self._want = Desired()
        self._dirty = False
        self._pair_requested = False
        self._stop = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self.state = "off"
        self.paired = False

    # ---------------------------------------------------------------- thread-safe API

    def start(self, want: Desired):
        if self._thread and self._thread.is_alive():
            if not self._stop:
                return
            self._thread.join(timeout=5)  # switched off and on again quickly
        with self._lock:
            self._want, self._dirty, self._stop = want, False, False
        self._thread = threading.Thread(target=self._run, name="studio-light", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        self._kick()
        if self._thread:
            self._thread.join(timeout=5)
        self._thread = None
        self._status("off")

    def apply(self, want: Desired):
        with self._lock:
            self._want, self._dirty = want, True
        self._kick()

    def pair(self):
        self._pair_requested = True
        self._kick()

    def reconnect(self):
        self._kick()

    # ---------------------------------------------------------------- internals

    def _kick(self):
        if self._loop and self._wake:
            self._loop.call_soon_threadsafe(self._wake.set)

    def _status(self, state, detail=""):
        self.state = state
        try:
            self.on_status(state, detail)
        except Exception:
            log.exception("status callback")

    def _run(self):
        try:
            from . import link as _  # noqa: F401  (bleak and cryptography)
        except ImportError as e:
            self._status("missing-deps", f"Missing Python package: {e.name}. Run ./install.sh again.")
            return
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        except Exception as e:
            log.exception("light controller crashed")
            self._status("unavailable", f"Internal error: {e}")
        finally:
            self._loop.close()
            self._loop = None

    async def _sleep(self, seconds: float | None):
        """Wait for a kick (or the timeout). Returns True if kicked."""
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._wake.clear()

    async def _main(self):
        from .link import LightNotFound, MeshError, SmallRigLink
        from .mesh import MeshNet

        self._wake = asyncio.Event()
        net = MeshNet()
        attempt = 0
        while not self._stop:
            if self._pair_requested:
                self._pair_requested = False
                await self._pair(net)
                attempt = 0
                continue
            node = net.node("studio")
            self.paired = bool(node)
            if not node:
                self._status("unpaired")
                await self._sleep(None)
                continue

            self._status("searching", "Looking for the light…")
            link = SmallRigLink(net)
            link.on_disconnect = self._kick
            try:
                await link.open()
            except (LightNotFound, MeshError) as e:
                await link.disconnect()
                self._status("unavailable", str(e))
                await self._sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                attempt += 1
                continue
            except Exception as e:  # BlueZ/D-Bus errors
                await link.disconnect()
                log.info("connect failed: %r", e)
                self._status("unavailable", f"Bluetooth error: {e}")
                await self._sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                attempt += 1
                continue

            attempt = 0
            self.paired = True
            self._status("connected")
            try:
                await self._session(link)
            except Exception as e:
                log.info("link lost: %r", e)
            await link.disconnect()
            if not self._stop:
                self._status("unavailable", "Lost the connection to the light")

    async def _session(self, link):
        from . import lq

        sent: Desired | None = None
        with self._lock:
            dirty = self._dirty
        if not dirty:
            # Fresh connection with nothing pending: take the light's own values (someone may
            # have used its knobs, or the plug restored it).
            _raw, st = await link.status()
            if st and st.get("mode") == "cct":
                self.on_reading({"brightness": st["brightness"], "kelvin": st["kelvin"]})
                with self._lock:
                    sent = Desired(self._want.on, st["brightness"], st["kelvin"])
                    self._want = Desired(self._want.on, st["brightness"], st["kelvin"])
        misses = 0
        while not self._stop and not self._pair_requested and link.connected:
            with self._lock:
                dirty = self._dirty
            if not dirty:
                kicked = await self._sleep(POLL)
                if not link.connected or self._stop or self._pair_requested:
                    return
                if not kicked:
                    _raw, st = await link.status()
                    misses = 0 if st else misses + 1
                    if misses >= 2:
                        return  # the light stopped answering: reconnect
                continue
            await asyncio.sleep(DEBOUNCE)
            with self._lock:
                want, self._dirty = self._want, False
            if want.on:
                if sent is None or not sent.on:
                    await link.send_lq(lq.power(True))
                    # The RC 120B drops a CCT frame that arrives right after power-on.
                    await asyncio.sleep(POWER_ON_SETTLE)
                if sent is None or not sent.on or (want.brightness, want.kelvin) != (sent.brightness, sent.kelvin):
                    await link.send_lq(lq.cct(want.kelvin, want.brightness))
            elif sent is None or sent.on:
                await link.send_lq(lq.power(False))
            sent = want

    async def _pair(self, net):
        from .link import MeshError, SmallRigLink, is_unprovisioned, scan

        self._status("pairing", "Looking for a light that is ready to pair…")
        found = await scan(20.0, is_unprovisioned)
        if not found:
            self._status("pairing-failed", "No light ready to pair. Remove it from SmallGoGo (or factory-reset it), "
                                           "make sure it is powered and that no phone is connected to it.")
            await self._sleep(None)
            return
        dev, adv = found[0]
        link = SmallRigLink(net)
        try:
            old = net.node("studio")
            if old:
                net.drop_node("studio")
            self._status("pairing", f"Pairing {adv.local_name or dev.address}…")
            await link.provision(dev)
            self._status("pairing", "Setting up the light…")
            await asyncio.sleep(3)
            await link.open()
            self.paired = True
            self._status("pairing", "Paired")
        except (MeshError, Exception) as e:
            log.info("pairing failed: %r", e)
            self._status("pairing-failed", f"Pairing failed: {e}")
            await link.disconnect()
            await self._sleep(None)
            return
        await link.disconnect()
        with self._lock:
            self._dirty = True  # apply the app's settings to the newly paired light
