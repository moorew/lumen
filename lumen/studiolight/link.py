"""GATT link to a SmallRig mesh light with bleak: provisioning (0x1827) and proxy (0x1828).

Port of SmallRigLink in vaultmastr/studio-lights web/smallrig.js.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import subprocess
import time

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from cryptography.hazmat.primitives.asymmetric import ec

from . import lq
from .mesh import PROXY_CONFIG, PROXY_NETWORK, PROXY_PROVISIONING, MeshNet, ProxyReassembler, Received, TransportReceiver, proxy_pdus
from .meshcrypto import ZERO16, aes_cmac, ccm_encrypt, k1, s1

log = logging.getLogger("lumen.light")


def _u(n: int) -> str:
    return f"0000{n:04x}-0000-1000-8000-00805f9b34fb"


PROV_SVC, PROV_IN, PROV_OUT = _u(0x1827), _u(0x2ADB), _u(0x2ADC)
PROXY_SVC, PROXY_IN, PROXY_OUT = _u(0x1828), _u(0x2ADD), _u(0x2ADE)
VENDOR_MODEL = bytes([0xF6, 0x03, 0x00, 0x10])  # 0x100003F6: CID 0x03F6 then model 0x1000, little-endian
PROV_STEPS = ["invite", "capabilities", "start", "public key", "input complete", "confirmation", "random", "data", "complete", "failed"]


class LightNotFound(Exception):
    pass


class MeshError(Exception):
    pass


async def scan(timeout: float = 10.0, want=None) -> list[tuple[BLEDevice, AdvertisementData]]:
    """Scan; `want(adv)` -> bool picks devices. Returns as soon as one matches (if want given)."""
    seen: dict[str, tuple[BLEDevice, AdvertisementData]] = {}
    hit = asyncio.Event()

    def cb(d: BLEDevice, adv: AdvertisementData):
        seen[d.address] = (d, adv)
        if want and want(adv):
            hit.set()

    async with BleakScanner(cb):
        try:
            await asyncio.wait_for(hit.wait(), timeout)
        except asyncio.TimeoutError:
            pass
    items = list(seen.values()) if not want else [x for x in seen.values() if want(x[1])]
    return sorted(items, key=lambda x: -x[1].rssi)


def is_unprovisioned(adv: AdvertisementData) -> bool:
    return PROV_SVC in adv.service_uuids or PROV_SVC in adv.service_data


def trust_device(address: str):
    """Trusted devices are not 'temporary' in BlueZ, so they survive disconnects and scan stops."""
    subprocess.run(["bluetoothctl", "trust", address], capture_output=True, timeout=10)


def forget_device(address: str):
    """Drop BlueZ's cached GATT table (the light swaps 0x1827 for 0x1828 after provisioning). No root needed."""
    subprocess.run(["bluetoothctl", "remove", address], capture_output=True, timeout=10)


class SmallRigLink:
    def __init__(self, net: MeshNet, name: str = "studio"):
        self.net, self.name = net, name
        self.client: BleakClient | None = None
        self.inbox: asyncio.Queue[Received] = asyncio.Queue()
        self._wlock = asyncio.Lock()
        self._rx: TransportReceiver | None = None
        self.on_disconnect = None

    @property
    def node(self) -> dict | None:
        return self.net.node(self.name)

    @property
    def connected(self) -> bool:
        return bool(self.client and self.client.is_connected)

    # ---------- finding the light ----------
    async def find_ours(self, timeout: float = 12.0) -> BLEDevice:
        def ours(adv):
            return self.net.is_our_proxy_adv(adv.service_data.get(PROXY_SVC, b""))

        found = await scan(timeout, ours)
        if not found:
            raise LightNotFound(
                "Light not found. Is it powered on, and not connected to a phone or another app?"
            )
        return found[0][0]

    # ---------- GATT ----------
    async def _connect(self, dev: BLEDevice | str) -> BleakClient:
        def gone(_c):
            log.info("light disconnected")
            if self.on_disconnect:
                self.on_disconnect()

        last = None
        target = dev
        for attempt in range(3):
            c = BleakClient(target, disconnected_callback=gone, timeout=20.0)
            try:
                await c.connect()
                self.client = c
                return c
            except Exception as e:  # BlueZ gives a mix of exception types for flaky links
                last = e
                log.info("connect attempt %d failed: %s", attempt + 1, e)
                # BlueZ drops unconnected devices soon after a scan stops: find it again.
                addr = dev if isinstance(dev, str) else dev.address
                target = await BleakScanner.find_device_by_address(addr, timeout=10.0) or addr
        raise LightNotFound(f"Could not connect to the light: {last}")

    async def disconnect(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = None

    def _has(self, uuid: str) -> bool:
        return self.client.services.get_service(uuid) is not None

    async def _write(self, char: str, pdus: list[bytes]):
        async with self._wlock:
            for p in pdus:
                await self.client.write_gatt_char(char, p, response=False)

    # ---------- provisioning (Mesh Profile §5.4) ----------
    async def provision(self, dev: BLEDevice) -> None:
        """Hand our network key to an unprovisioned light, then configure it over the proxy."""
        await self._connect(dev)
        if not self._has(PROV_SVC):
            await self.disconnect()
            raise MeshError("This device has no Mesh Provisioning service: it already belongs to a mesh. Remove it from SmallGoGo or factory-reset it.")
        q: asyncio.Queue[bytes] = asyncio.Queue()
        feed = ProxyReassembler()

        def on_note(_h, data: bytearray):
            m = feed.feed(bytes(data))
            if m and m[0] == PROXY_PROVISIONING:
                q.put_nowait(m[1])

        await self.client.start_notify(PROV_OUT, on_note)

        async def send(t: int, params: bytes):
            await self._write(PROV_IN, proxy_pdus(PROXY_PROVISIONING, bytes([t]) + params))

        async def recv(t: int) -> bytes:
            try:
                d = await asyncio.wait_for(q.get(), 15)
            except asyncio.TimeoutError:
                raise MeshError(f"Provisioning: the light stopped answering (waiting for {PROV_STEPS[t]}).")
            if d[0] == 0x09:
                raise MeshError(f"The light refused provisioning (error {d[1]}). Factory-reset it and try again.")
            if d[0] != t:
                raise MeshError(f"Provisioning: unexpected PDU {d[0]} (wanted {t})")
            return d[1:]

        invite = b"\x00"  # attention duration 0
        await send(0x00, invite)
        caps = await recv(0x01)
        elems = max(1, caps[0])
        log.info("capabilities: %s (elements=%d)", caps.hex(), elems)
        start = bytes(5)  # FIPS P-256, no OOB public key, no OOB authentication
        await send(0x02, start)
        priv = ec.generate_private_key(ec.SECP256R1())
        pn = priv.public_key().public_numbers()
        pub = pn.x.to_bytes(32, "big") + pn.y.to_bytes(32, "big")
        await send(0x03, pub)
        dev_pub = await recv(0x03)
        peer = ec.EllipticCurvePublicNumbers(int.from_bytes(dev_pub[:32], "big"), int.from_bytes(dev_pub[32:], "big"), ec.SECP256R1()).public_key()
        secret = priv.exchange(ec.ECDH(), peer)
        salt = s1(invite + caps + start + pub + dev_pub)
        conf_key = k1(secret, salt, "prck")
        rp = secrets.token_bytes(16)
        await send(0x05, aes_cmac(conf_key, rp + ZERO16))
        dev_conf = await recv(0x05)
        await send(0x06, rp)
        rd = await recv(0x06)
        if aes_cmac(conf_key, rd + ZERO16) != dev_conf:
            raise MeshError("Provisioning confirmation mismatch.")
        psalt = s1(salt + rp + rd)
        session_key = k1(secret, psalt, "prsk")
        session_nonce = k1(secret, psalt, "prsn")[3:]
        dev_key = k1(secret, psalt, "prdk")
        addr = self.net.alloc(elems)
        data = self.net.net_key + b"\x00\x00" + b"\x00" + self.net.iv.to_bytes(4, "big") + addr.to_bytes(2, "big")
        # Save the node before it receives the keys, so an interrupted run can be resumed.
        self.net.set_node(self.name, {
            "addr": addr, "elems": elems, "dev_key": dev_key.hex(), "elem": None,
            "configured": False, "prefix": None, "at": int(time.time()), "mac": dev.address,
        })
        await send(0x07, ccm_encrypt(session_key, session_nonce, data, 8))
        await recv(0x08)
        log.info("provisioned at 0x%04x", addr)
        try:
            await self.client.stop_notify(PROV_OUT)
        except Exception:
            pass
        await self.disconnect()
        forget_device(dev.address)

    # ---------- proxy ----------
    async def open(self, dev: BLEDevice | None = None):
        """Connect to our light as a mesh proxy, finishing configuration if needed."""
        if not self.node:
            raise MeshError("No light provisioned yet. Pair it on the Light page in Lumen")
        if dev is None and self.node.get("trusted") and self.node.get("mac"):
            try:  # BlueZ keeps the trusted light: connect straight away, no scan
                c = BleakClient(self.node["mac"], timeout=8.0, disconnected_callback=lambda _c: self.on_disconnect and self.on_disconnect())
                await c.connect()
                self.client = c
            except Exception as e:
                log.info("direct connect failed (%s), scanning", e)
                self.client = None
        if not self.client:
            dev = dev or await self.find_ours()
            await self._connect(dev)
        if not self._has(PROXY_SVC):
            self.client_address = self.client.address
            await self.disconnect()
            forget_device(self.client_address)
            raise MeshError("The light has no Mesh Proxy service (stale BlueZ cache?). Try again.")
        n = self.node
        self._rx = TransportReceiver(self.net, {n["addr"]: bytes.fromhex(n["dev_key"])})
        feed = ProxyReassembler()

        def on_note(_h, data: bytearray):
            m = feed.feed(bytes(data))
            if not m or m[0] != PROXY_NETWORK:
                return
            got, acks = self._rx.feed(m[1])
            if acks:
                asyncio.get_running_loop().create_task(self._write(PROXY_IN, [p for a in acks for p in proxy_pdus(PROXY_NETWORK, a)]))
            if got:
                log.debug("rx from 0x%04x akf=%d: %s", got.src, got.akf, got.access.hex())
                self.inbox.put_nowait(got)

        await self.client.start_notify(PROXY_OUT, on_note)
        # Proxy filter: Set Filter Type = reject list (empty) -> forward everything to us.
        cfg = self.net.encode_network(1, 0, 0x0000, b"\x00\x01", proxy=True)
        await self._write(PROXY_IN, proxy_pdus(PROXY_CONFIG, cfg))
        if n["mac"] != self.client.address or not n.get("trusted"):
            trust_device(self.client.address)
            self.net.set_node(self.name, {**n, "mac": self.client.address, "trusted": True})
        if not self.node["configured"]:
            await self.configure()
        if self.node["prefix"] is None:
            await self.probe_prefix()

    async def send_access(self, dst: int, access: bytes, dev_key: bool = False):
        key = bytes.fromhex(self.node["dev_key"]) if dev_key else None
        pdus = self.net.encode_access(dst, access, key)
        await self._write(PROXY_IN, [p for n in pdus for p in proxy_pdus(PROXY_NETWORK, n)])

    def _drain(self):
        while not self.inbox.empty():
            self.inbox.get_nowait()

    async def request(self, dst: int, access: bytes, dev_key: bool, match, tries: int = 3, wait: float = 4.0) -> bytes:
        for _ in range(tries):
            self._drain()
            await self.send_access(dst, access, dev_key)
            end = time.monotonic() + wait
            while (left := end - time.monotonic()) > 0:
                try:
                    m = await asyncio.wait_for(self.inbox.get(), left)
                except asyncio.TimeoutError:
                    break
                if dst <= m.src < dst + 8 and match(m.access):
                    return m.access
        raise MeshError("The light did not answer during setup. Move closer, power-cycle it and run the command again.")

    async def configure(self):
        """Config AppKey Add, then Model App Bind of the SmallRig vendor model on each element until one accepts."""
        n = self.node
        a = n["addr"]
        ks = await self.request(a, b"\x00" + b"\x00\x00\x00" + self.net.app_key, True, lambda x: x[:2] == b"\x80\x03")
        if ks[2] not in (0x00, 0x06):  # success / key already stored
            raise MeshError(f"The light refused the app key (status {ks[2]}).")
        bound = None
        for e in range(a, a + n["elems"]):
            st = await self.request(a, b"\x80\x3d" + e.to_bytes(2, "little") + b"\x00\x00" + VENDOR_MODEL, True, lambda x: x[:2] == b"\x80\x3e")
            log.info("bind on element 0x%04x: status %d", e, st[2])
            if st[2] == 0:
                bound = e
                break
        if bound is None:
            raise MeshError("This light has no SmallRig vendor model 0x100003F6 on any element.")
        self.net.set_node(self.name, {**self.node, "elem": bound, "configured": True})

    async def probe_prefix(self) -> dict | None:
        """SmallGoGo uses a 1-byte data opcode 0x24; some firmwares want the 3-byte vendor form. Keep the one that answers."""
        n = self.node
        for i, p in enumerate(lq.PREFIXES):
            self._drain()
            await self.send_access(n["elem"], p + lq.status_read())
            try:
                m = await asyncio.wait_for(self.inbox.get(), 2.0)
            except asyncio.TimeoutError:
                continue
            if m.akf:
                log.info("status reply with prefix %s: %s", p.hex(), m.access.hex())
                self.net.set_node(self.name, {**n, "prefix": i})
                return {"raw": m.access.hex()}
        log.warning("no status reply to either prefix; defaulting to 0x24")
        self.net.set_node(self.name, {**n, "prefix": 0, "prefix_guess": True})
        return None

    async def send_lq(self, frame: bytes):
        n = self.node
        await self.send_access(n["elem"], lq.PREFIXES[n["prefix"] or 0] + frame)

    async def status(self, wait: float = 2.0) -> tuple[bytes | None, dict | None]:
        self._drain()
        await self.send_lq(lq.status_read())
        try:
            m = await asyncio.wait_for(self.inbox.get(), wait)
        except asyncio.TimeoutError:
            return None, None
        return m.access, lq.find_status(m.access)
