"""Capture → effects → virtual camera, on a worker thread."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

from . import effects, v4l2
from .settings import Settings


STANDBY_LINGER = 8.0   # seconds the webcam stays on after the last viewer leaves
# OpenCV defaults to one worker per CPU (16 here). Each 1080p frame is a chain of small
# operations, and the extra workers mostly spin waiting for work: measured on a Ryzen with
# 16 threads, 4 threads take the same time per frame for about a third of the CPU.
CV_THREADS = 4
FACE_EVERY = 3         # with manual framing the face only drives exposure/spotlight: every 3rd frame is plenty
FACE_EVERY_TRACKING = 2  # follow/auto zoom ease the crop towards the face, so every 2nd frame is enough
# MJPEG frames are decoded by Lumen rather than OpenCV, so that a camera frame bigger than the
# output can be decoded straight at 1/2 or 1/4 size (libjpeg-turbo scales in the DCT, which skips
# most of the decoding work and the resize afterwards). 4K → 1080p: ~34 ms → ~22 ms per frame.
RAW_MJPEG_FAILS = 5    # undecodable raw frames in a row before falling back to OpenCV's decoder
_REDUCED = {1: cv2.IMREAD_COLOR, 2: cv2.IMREAD_REDUCED_COLOR_2, 4: cv2.IMREAD_REDUCED_COLOR_4}


@dataclass
class Status:
    camera: str = ""            # human-readable camera name, "" if none
    camera_error: str = ""
    capture: str = ""           # e.g. "1920×1080 MJPG"
    vcam: str | None = None     # device path when streaming to the virtual camera
    vcam_error: str = ""
    consumers: int = -1         # apps streaming from the virtual camera; -1 = unknown
    standby: bool = False       # webcam closed because nobody is watching
    fps: float = 0.0
    process_ms: float = 0.0


def _size(s: str, fallback=(1280, 720)):
    try:
        w, h = s.lower().split("x")
        return int(w), int(h)
    except ValueError:
        return fallback


class Pipeline(threading.Thread):
    def __init__(self, settings: Settings, on_frame=None):
        super().__init__(daemon=True, name="lumen-pipeline")
        self.s = settings
        self.on_frame = on_frame
        self.status = Status()
        self.latest: np.ndarray | None = None      # last output frame (BGR)
        self.raw_latest: np.ndarray | None = None  # last framed frame before colour/look, for thumbnails
        self.latest_input: np.ndarray | None = None  # last decoded camera frame
        self.frame_size: tuple[int, int] | None = None  # camera frame size after rotation
        self._halt = threading.Event()
        self._cap = None
        self._cap_key = None
        self._vcam = None
        self._vcam_key = None
        self._vcam_retry = 0.0
        self.face = None
        self.color = effects.ColorStage()
        self.looks = effects.LookStage()
        self.background = effects.BackgroundStage()
        self.framer = effects.Framer()
        self.light = effects.LightStage()
        self.overlays = effects.OverlayStage()
        self._msg_cache = {}
        self.reopen_camera = threading.Event()
        self.preview_wanted = False    # set by the UI while its preview is on screen
        self.preview_idle = False      # set by the UI when it paused an unattended preview
        self._face_n = 0
        self._raw_mjpeg = False        # reading undecoded MJPEG from the camera
        self._raw_fails = 0
        self._raw_disabled = False     # this camera's raw frames could not be decoded
        self._reduce = 1               # JPEG decode reduction (1, 2 or 4) for the next frame
        self._frame_reduce = 1         # reduction the current frame was decoded with
        self._usage: v4l2.UsageMonitor | None = None
        self._last_wanted = -1e9
        self._usage_unsupported = False

    # ---------------------------------------------------------------- lifecycle

    def stop(self):
        self._halt.set()

    def run(self):
        try:
            self._loop()
        finally:
            self._close_capture()
            self._close_vcam()
            self.background.close()
            if self.face:
                self.face.close()

    def _loop(self):
        cv2.setNumThreads(CV_THREADS)
        frames, t_fps = 0, time.monotonic()
        while not self._halt.is_set():
            s = self.s
            out_w, out_h = _size(s.output_size)
            t0 = time.monotonic()
            consumers = self._poll_usage()
            # with no window and nobody watching the virtual camera, release the webcam
            # (an unknown count, i.e. an old v4l2loopback, keeps it on)
            # a driver too old to report viewers keeps the webcam on; otherwise "unknown" = nobody yet
            idle = not self.preview_wanted and (consumers == 0 or (consumers < 0 and not self._usage_unsupported))
            now = time.monotonic()
            if not idle:
                self._last_wanted = now
            # linger a few seconds: apps often close and reopen a camera, and the webcam is slow to start
            standby = not s.paused and idle and now - self._last_wanted > STANDBY_LINGER
            self.status.standby = standby
            if standby:
                self._close_capture()
                out = (self._message(out_w, out_h, "Preview paused", "Click here to turn the camera back on")
                       if self.preview_idle else
                       self._message(out_w, out_h, "Lumen Camera", "Starting camera…"))
                time.sleep(0.2)
            elif s.paused:
                self._close_capture()
                out = self._message(out_w, out_h, "Camera paused", "Lumen is not using your camera")
                time.sleep(1 / 15)
            else:
                frame = self._read()
                if frame is None:
                    out = self._message(out_w, out_h, "No camera",
                                        self.status.camera_error or "Connect a webcam to continue")
                    time.sleep(0.5)
                else:
                    out = self.process(frame, out_w, out_h)
            self.status.process_ms = self.status.process_ms * 0.9 + (time.monotonic() - t0) * 1000 * 0.1
            self._send(out, out_w, out_h)
            self.latest = out
            if self.on_frame:
                self.on_frame(out)
            frames += 1
            now = time.monotonic()
            if now - t_fps >= 1.0:
                self.status.fps = frames / (now - t_fps)
                frames, t_fps = 0, now

    # ---------------------------------------------------------------- processing

    def process(self, frame, out_w, out_h):
        s = self.s
        if s.rotation == 90:
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        elif s.rotation == 180:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        elif s.rotation == 270:
            frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
        fh, fw = frame.shape[:2]
        # in full-resolution pixels (a reduced decode is the same picture), for the widget's pan limits
        self.frame_size = (fw * self._frame_reduce, fh * self._frame_reduce)

        need_face = s.framing != "manual" or s.face_exposure or s.spotlight
        face = None
        if need_face:
            if self.face is None:
                self.face = effects.FaceTracker()
            self._face_n += 1
            if self._face_n % (FACE_EVERY if s.framing == "manual" else FACE_EVERY_TRACKING):
                face = self.face.box           # last detection; the box moves slowly
            else:
                face = self.face.detect(frame)

        crop = self.framer.update(s, fw, fh, face, out_w / out_h)
        img = self.framer.render(frame, crop, out_w, out_h, s.tilt)

        # face box in output coordinates
        out_face = None
        if face is not None:
            cx, cy, cw, ch = crop
            k = out_w / cw
            x, y, w, h = face
            out_face = (int((x - (cx - cw / 2)) * k), int((y - (cy - ch / 2)) * k), int(w * k), int(h * k))

        self.raw_latest = img
        img = self.color.apply(img, s, out_face)
        img = self.background.apply(img, s)
        img = self.looks.apply(img, s.look, s.look_intensity)
        face_norm = None
        if out_face is not None:
            face_norm = ((out_face[0] + out_face[2] / 2) / out_w, (out_face[1] + out_face[3] / 2) / out_h)
        img = self.light.apply(img, s, face_norm)
        if s.mirror:
            img = cv2.flip(img, 1)
        if img is frame or img is self.raw_latest or not img.flags.writeable:
            img = img.copy()
        img = self.overlays.apply(img, s)
        return img

    def _message(self, w, h, title, sub):
        key = (w, h, title, sub)
        m = self._msg_cache.get(key)
        if m is None:
            self._msg_cache.clear()
            m = self._msg_cache[key] = effects.message_frame(w, h, title, sub)
        return m

    # ---------------------------------------------------------------- capture

    def _pick_camera(self):
        cams = v4l2.list_cameras()
        if not cams:
            return None
        for c in cams:
            if self.s.camera and c.bus == self.s.camera:
                return c
        return cams[0]

    def _open_capture(self):
        self._close_capture()
        cam = self._pick_camera()
        if cam is None:
            self.status.camera = ""
            self.status.camera_error = "No webcam found"
            return
        w, h = _size(self.s.capture_size, (1920, 1080))
        modes = v4l2.list_modes(cam.path)
        mode = next((m for m in modes if (m.width, m.height) == (w, h)), None)
        if mode is None and modes:
            # closest mode not larger than requested, else the smallest
            fitting = [m for m in modes if m.width <= w and m.height <= h]
            mode = fitting[0] if fitting else modes[-1]
        cap = cv2.VideoCapture(cam.path, cv2.CAP_V4L2)
        if not cap.isOpened():
            self.status.camera = cam.card
            self.status.camera_error = "Camera is busy or unavailable"
            return
        if mode:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*mode.fourcc))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, mode.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, mode.height)
            cap.set(cv2.CAP_PROP_FPS, min(mode.fps or 30, max(self.s.fps, 30)))
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        aw, ah = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fcc = int(cap.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, "little").decode(errors="replace")
        # hand us the JPEG bytes instead of a full-size decoded frame (see _decode)
        self._raw_mjpeg = (fcc == "MJPG" and not self._raw_disabled
                           and bool(cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)))
        self._raw_fails = 0
        self._reduce = 1
        self._cap = cap
        self._cap_key = (cam.bus, self.s.capture_size)
        self.status.camera = cam.card.split(":")[0].strip()
        self.status.camera_error = ""
        self.status.capture = f"{aw}×{ah} {fcc}"
        self.apply_hw_controls(cam)

    def apply_hw_controls(self, cam=None):
        cam = cam or self._pick_camera()
        if cam is None:
            return
        saved = self.s.hw_controls.get(cam.bus) or {}
        if not saved:
            return
        try:
            ctl = v4l2.Controls(cam.path)
        except OSError:
            return
        try:
            # automatic modes first, so manual values that depend on them can be set
            items = sorted(saved.items(), key=lambda kv: 0 if int(kv[0]) in (0x98090C, 0x9A0901, 0x9A090C) else 1)
            for cid, val in items:
                ctl.set(int(cid), int(val))
        finally:
            ctl.close()

    def _close_capture(self):
        if self._cap is not None:
            self._cap.release()
            self._cap = None
            self._cap_key = None

    def _read(self):
        want = (self.s.camera, self.s.capture_size)
        if self.reopen_camera.is_set() or self._cap is None or (
                self._cap_key and (self._cap_key[1] != want[1] or (want[0] and self._cap_key[0] != want[0]))):
            self.reopen_camera.clear()
            if self._cap is None and getattr(self, "_next_open", 0) > time.monotonic():
                return None
            self._open_capture()
            if self._cap is None:
                self._next_open = time.monotonic() + 2.0
                return None
        ok, frame = self._cap.read()
        if not ok or frame is None:
            self.status.camera_error = "Camera disconnected"
            self._close_capture()
            self._next_open = time.monotonic() + 1.0
            return None
        if self._raw_mjpeg and (frame.ndim == 2 and frame.shape[0] == 1 or frame.ndim == 1):
            return self._decode(frame)
        self._frame_reduce = 1
        return frame

    def _decode(self, jpeg):
        """Decode a raw MJPEG frame, at reduced size when the output doesn't need every pixel."""
        frame = cv2.imdecode(jpeg, _REDUCED[self._reduce])
        if frame is None:
            # a corrupt frame now and then is normal over USB; a camera whose frames never decode
            # (e.g. one that leaves out the Huffman tables) goes back to OpenCV's own decoder
            self._raw_fails += 1
            if self._raw_fails >= RAW_MJPEG_FAILS:
                self._raw_disabled = True
                self.reopen_camera.set()
            return self.latest_input
        self._raw_fails = 0
        self._frame_reduce = self._reduce
        fh, fw = frame.shape[:2]
        r = self._pick_reduce(fw * self._reduce, fh * self._reduce)
        if r != self._reduce and self.face is not None and self.face.box is not None:
            k = self._reduce / r       # the next frame has a different size: keep the face box in step
            self.face.box = tuple(int(v * k) for v in self.face.box)
        self._reduce = r
        self.latest_input = frame
        return frame

    def _pick_reduce(self, full_w, full_h):
        """Largest decode reduction (1, 2 or 4) that still gives the crop at least as many pixels
        as the output, so reducing never costs sharpness."""
        s = self.s
        out_w, out_h = _size(s.output_size)
        if s.rotation in (90, 270):
            full_w, full_h = full_h, full_w
        aspect = out_w / out_h
        base_w = min(full_w, full_h * aspect)
        # the crop is as small as the most zoomed-in of now and where framing is heading
        zoom = max(self.framer.zoom, self.framer.target[2], s.zoom if s.framing == "manual" else 1.0, 1.0)
        if abs(s.tilt) >= 0.05:
            zoom *= 1.25               # straightening zooms in further to hide the corners
        crop_w = base_w / zoom
        for r in (4, 2):
            if crop_w / r >= out_w - 1:
                return r
        return 1

    # ---------------------------------------------------------------- virtual camera

    def _send(self, frame, w, h):
        if self._vcam is not None and self._vcam_key != (w, h, self.s.fps):
            self._close_vcam()
        if self._vcam is None:
            if time.monotonic() < self._vcam_retry:
                return
            self._vcam_retry = time.monotonic() + 3.0
            dev = v4l2.find_virtual_camera()
            if dev is None:
                self.status.vcam = None
                self.status.vcam_error = "not-installed"
                return
            try:
                self._vcam = v4l2.LoopbackWriter(dev, w, h, self.s.fps)
                self._vcam_key = (w, h, self.s.fps)
                self.status.vcam = dev
                self.status.vcam_error = ""
            except Exception as e:  # device busy, wrong format, ...
                self.status.vcam = None
                self.status.vcam_error = str(e)
                return
        try:
            self._vcam.send(np.ascontiguousarray(frame))
        except Exception as e:
            self.status.vcam_error = str(e)
            self._close_vcam()

    def _poll_usage(self) -> int:
        if self._usage is None and self.status.vcam:
            try:
                self._usage = v4l2.UsageMonitor(self.status.vcam)
                self._usage_unsupported = False
            except OSError:
                self._usage = None
                self._usage_unsupported = True
        if self._usage is None:
            self.status.consumers = -1
        else:
            self.status.consumers = self._usage.poll()
        return self.status.consumers

    def _close_vcam(self):
        if self._usage is not None:
            self._usage.close()
            self._usage = None
        if self._vcam is not None:
            try:
                self._vcam.close()
            except Exception:
                pass
            self._vcam = None
            self._vcam_key = None
            self.status.vcam = None
