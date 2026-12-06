"""Minimal V4L2 helpers: device discovery, supported modes and hardware controls.

Talks to /dev/videoN directly with ioctls so no external tools (v4l2-ctl) are needed.
"""
from __future__ import annotations

import ctypes
import fcntl
import glob
import os
import struct
from dataclasses import dataclass, field


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("V") << 8) | nr


_R, _RW = 2, 3
VIDIOC_QUERYCAP = _ioc(_R, 0, 104)
VIDIOC_ENUM_FMT = _ioc(_RW, 2, 64)
VIDIOC_G_CTRL = _ioc(_RW, 27, 8)
VIDIOC_S_CTRL = _ioc(_RW, 28, 8)
VIDIOC_QUERYCTRL = _ioc(_RW, 36, 68)
VIDIOC_QUERYMENU = _ioc(_RW, 37, 44)
VIDIOC_ENUM_FRAMESIZES = _ioc(_RW, 74, 44)
VIDIOC_ENUM_FRAMEINTERVALS = _ioc(_RW, 75, 52)

CAP_VIDEO_CAPTURE = 0x00000001
CAP_DEVICE_CAPS = 0x80000000
CTRL_FLAG_NEXT_CTRL = 0x80000000
FLAG_DISABLED, FLAG_READ_ONLY, FLAG_INACTIVE, FLAG_WRITE_ONLY = 0x1, 0x4, 0x10, 0x40
T_INTEGER, T_BOOLEAN, T_MENU, T_BUTTON, T_CLASS, T_INTEGER_MENU = 1, 2, 3, 4, 6, 9

LOOPBACK_DRIVER = "v4l2 loopback"
VIRTUAL_CAMERA_LABEL = "Lumen Camera"


def _fourcc(s: str) -> int:
    return struct.unpack("<I", s.encode())[0]


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode(errors="replace").strip()


@dataclass
class Device:
    path: str
    card: str
    driver: str
    bus: str

    @property
    def is_loopback(self) -> bool:
        return self.driver == LOOPBACK_DRIVER


def _ioctl(fd: int, req: int, buf: bytearray) -> bool:
    try:
        fcntl.ioctl(fd, req, buf, True)
        return True
    except OSError:
        return False


def query_device(path: str) -> Device | None:
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        buf = bytearray(104)
        if not _ioctl(fd, VIDIOC_QUERYCAP, buf):
            return None
        driver, card, bus = _cstr(buf[0:16]), _cstr(buf[16:48]), _cstr(buf[48:80])
        caps, dev_caps = struct.unpack_from("<II", buf, 84)
        effective = dev_caps if caps & CAP_DEVICE_CAPS else caps
        if not effective & CAP_VIDEO_CAPTURE:
            return None  # metadata node, output-only node, ...
        return Device(path, card, driver, bus)
    finally:
        os.close(fd)


def _sorted_nodes() -> list[str]:
    return sorted(glob.glob("/dev/video*"), key=lambda p: int(p[10:]) if p[10:].isdigit() else 999)


def list_cameras() -> list[Device]:
    """Real capture devices (loopback devices excluded)."""
    out = []
    for p in _sorted_nodes():
        d = query_device(p)
        if d and not d.is_loopback:
            out.append(d)
    return out


def find_virtual_camera() -> str | None:
    """Path of the Lumen loopback device, or any loopback device as a fallback."""
    fallback = None
    for p in _sorted_nodes():
        name_file = f"/sys/class/video4linux/{os.path.basename(p)}/name"
        try:
            name = open(name_file).read().strip()
        except OSError:
            continue
        if name == VIRTUAL_CAMERA_LABEL:
            return p
        if fallback is None:
            try:
                fd = os.open(p, os.O_RDWR | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                buf = bytearray(104)
                if _ioctl(fd, VIDIOC_QUERYCAP, buf) and _cstr(buf[0:16]) == LOOPBACK_DRIVER:
                    fallback = p
            finally:
                os.close(fd)
    return fallback


def loopback_module_available() -> bool:
    import subprocess
    try:
        return subprocess.run(["modinfo", "v4l2loopback"], capture_output=True).returncode == 0
    except OSError:
        return False


# ---------------------------------------------------------------- modes

@dataclass(frozen=True)
class Mode:
    width: int
    height: int
    fps: float
    fourcc: str

    @property
    def label(self) -> str:
        return f"{self.width}×{self.height} · {self.fps:g} fps"

    @property
    def key(self) -> str:
        return f"{self.width}x{self.height}"


def list_modes(path: str) -> list[Mode]:
    """Discrete capture sizes with the best frame rate, preferring MJPG over raw formats."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return []
    best: dict[tuple[int, int], Mode] = {}
    try:
        formats = []
        for i in range(32):
            buf = bytearray(64)
            struct.pack_into("<II", buf, 0, i, 1)  # V4L2_BUF_TYPE_VIDEO_CAPTURE
            if not _ioctl(fd, VIDIOC_ENUM_FMT, buf):
                break
            formats.append(struct.unpack_from("<I", buf, 44)[0])
        for pf in formats:
            fcc = struct.pack("<I", pf).decode(errors="replace")
            for j in range(64):
                buf = bytearray(44)
                struct.pack_into("<II", buf, 0, j, pf)
                if not _ioctl(fd, VIDIOC_ENUM_FRAMESIZES, buf):
                    break
                ftype = struct.unpack_from("<I", buf, 8)[0]
                if ftype != 1:  # only discrete sizes
                    break
                w, h = struct.unpack_from("<II", buf, 12)
                fps = 0.0
                for k in range(32):
                    ib = bytearray(52)
                    struct.pack_into("<IIIII", ib, 0, k, pf, w, h, 0)
                    if not _ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, ib):
                        break
                    if struct.unpack_from("<I", ib, 16)[0] == 1:
                        num, den = struct.unpack_from("<II", ib, 20)
                        if num:
                            fps = max(fps, den / num)
                m = Mode(w, h, round(fps, 2), fcc)
                old = best.get((w, h))
                # prefer higher fps, then MJPG (cheaper over USB at high res)
                if old is None or (m.fps, fcc == "MJPG") > (old.fps, old.fourcc == "MJPG"):
                    best[(w, h)] = m
    finally:
        os.close(fd)
    return sorted(best.values(), key=lambda m: (m.width * m.height, m.fps), reverse=True)


# ---------------------------------------------------------------- controls

@dataclass
class Control:
    id: int
    type: int
    name: str
    minimum: int
    maximum: int
    step: int
    default: int
    flags: int
    menu: list[tuple[int, str]] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return not self.flags & (FLAG_DISABLED | FLAG_READ_ONLY | FLAG_WRITE_ONLY) and self.type in (
            T_INTEGER, T_BOOLEAN, T_MENU, T_INTEGER_MENU)

    @property
    def inactive(self) -> bool:
        return bool(self.flags & FLAG_INACTIVE)


class Controls:
    """Hardware controls of one capture device. Safe to use while another fd is streaming."""

    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __del__(self):
        self.close()

    def _query(self, cid: int) -> Control | None:
        buf = bytearray(68)
        struct.pack_into("<I", buf, 0, cid)
        if not _ioctl(self.fd, VIDIOC_QUERYCTRL, buf):
            return None
        cid, ctype = struct.unpack_from("<II", buf, 0)
        name = _cstr(buf[8:40])
        mn, mx, st, df, fl = struct.unpack_from("<iiiiI", buf, 40)
        return Control(cid, ctype, name, mn, mx, st, df, fl)

    def list(self) -> list[Control]:
        out, cid = [], CTRL_FLAG_NEXT_CTRL
        while True:
            c = self._query(cid)
            if c is None:
                break
            cid = c.id | CTRL_FLAG_NEXT_CTRL
            if c.type in (T_MENU, T_INTEGER_MENU):
                for idx in range(c.minimum, c.maximum + 1):
                    mb = bytearray(44)
                    struct.pack_into("<II", mb, 0, c.id, idx)
                    if _ioctl(self.fd, VIDIOC_QUERYMENU, mb):
                        if c.type == T_MENU:
                            label = _cstr(mb[8:40])
                        else:
                            label = str(struct.unpack_from("<q", mb, 8)[0])
                        c.menu.append((idx, label))
            if c.usable:
                out.append(c)
        return out

    def refresh(self, c: Control) -> Control:
        n = self._query(c.id)
        if n:
            c.flags = n.flags
        return c

    def get(self, cid: int) -> int | None:
        buf = bytearray(struct.pack("<Ii", cid, 0))
        if _ioctl(self.fd, VIDIOC_G_CTRL, buf):
            return struct.unpack("<Ii", buf)[1]
        return None

    def set(self, cid: int, value: int) -> bool:
        buf = bytearray(struct.pack("<Ii", cid, int(value)))
        return _ioctl(self.fd, VIDIOC_S_CTRL, buf)


# ---------------------------------------------------------------- loopback client usage

VIDIOC_DQEVENT = _ioc(_R, 89, 136)
VIDIOC_SUBSCRIBE_EVENT = _ioc(1, 90, 32)
EVENT_CLIENT_USAGE = 0x08000000 + 0x08E00000 + 1   # v4l2loopback ≥ 0.12.6
SUB_FL_SEND_INITIAL = 1


class UsageMonitor:
    """Reports how many apps are currently streaming from a v4l2loopback device."""

    def __init__(self, path: str):
        self.count = 0
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        buf = bytearray(struct.pack("<III20x", EVENT_CLIENT_USAGE, 0, SUB_FL_SEND_INITIAL))
        try:
            fcntl.ioctl(self.fd, VIDIOC_SUBSCRIBE_EVENT, buf)
        except OSError:
            os.close(self.fd)
            raise

    def poll(self) -> int:
        import select
        while True:
            _, _, ready = select.select([], [], [self.fd], 0)
            if not ready:
                return self.count
            buf = bytearray(136)
            try:
                fcntl.ioctl(self.fd, VIDIOC_DQEVENT, buf)
            except OSError:
                return self.count
            if struct.unpack_from("<I", buf, 0)[0] == EVENT_CLIENT_USAGE:
                self.count = struct.unpack_from("<I", buf, 8)[0]

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


# ---------------------------------------------------------------- loopback output

VIDIOC_S_FMT = _ioc(_RW, 5, 208)
VIDIOC_S_PARM = _ioc(_RW, 22, 204)
BUF_TYPE_VIDEO_OUTPUT = 2
FIELD_NONE = 1
COLORSPACE_SRGB = 8


class LoopbackWriter:
    """Feeds BGR frames to a v4l2loopback device as I420 (YU12), the format browsers and
    conferencing apps accept most widely."""

    def __init__(self, path: str, width: int, height: int, fps: float):
        if width % 2 or height % 2:
            raise ValueError("I420 needs even frame dimensions")
        self.path, self.width, self.height = path, width, height
        self.fd = os.open(path, os.O_RDWR)
        try:
            fmt = bytearray(208)
            struct.pack_into("<I", fmt, 0, BUF_TYPE_VIDEO_OUTPUT)
            struct.pack_into("<IIIIIII", fmt, 8, width, height, _fourcc("YU12"), FIELD_NONE,
                             width, width * height * 3 // 2, COLORSPACE_SRGB)
            fcntl.ioctl(self.fd, VIDIOC_S_FMT, fmt, True)
            parm = bytearray(204)
            struct.pack_into("<IIIII", parm, 0, BUF_TYPE_VIDEO_OUTPUT, 0, 0, 1000, int(round(fps * 1000)))
            try:
                fcntl.ioctl(self.fd, VIDIOC_S_PARM, parm, True)
            except OSError:
                pass  # frame rate is advisory
        except OSError as e:
            os.close(self.fd)
            raise OSError(e.errno, f"{path} is not usable as a virtual camera output ({e.strerror})") from e

    def send(self, frame_bgr):
        import cv2
        yuv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2YUV_I420)
        os.write(self.fd, memoryview(yuv).cast("B"))

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
