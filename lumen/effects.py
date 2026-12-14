"""Image processing: colour, looks, background separation, framing, lighting, overlays."""
from __future__ import annotations

import math
import os
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

MODELS = Path(__file__).parent / "models"


# =============================================================== colour adjustments

@lru_cache(maxsize=32)
def _tone_lut(exposure, brightness, contrast, gamma, temperature, tint):
    x = np.arange(256, dtype=np.float32) / 255.0
    x = x * (2.0 ** exposure)
    t, ti = temperature / 100.0 * 0.22, tint / 100.0 * 0.18
    ch = np.stack([x * (1 - t), x * (1 - ti), x * (1 + t)])      # B, G, R
    ch = ch + brightness / 100.0 * 0.25
    if contrast:
        c = contrast / 100.0
        if c > 0:  # blend toward a smooth S-curve, plus a linear stretch
            s = np.clip(ch, 0, 1)
            curve = s * s * (3 - 2 * s)
            ch = (s * (1 - c) + curve * c - 0.5) * (1 + c * 0.35) + 0.5
        else:
            ch = (ch - 0.5) * (1 + c * 0.7) + 0.5
    ch = np.clip(ch, 0, 1)
    if gamma:
        ch = ch ** (2.0 ** (-gamma / 100.0))
    lut = np.clip(ch * 255 + 0.5, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(lut.T.reshape(1, 256, 3))


@lru_cache(maxsize=16)
def _sat_lut(saturation, vibrance):
    s = np.arange(256, dtype=np.float32) / 255.0
    s = s * (1 + saturation / 100.0)
    v = vibrance / 100.0
    s = s + v * 1.6 * s * (1 - np.clip(s, 0, 1)) if v > 0 else s * (1 + v * 0.6 * (1 - s))
    sat = np.clip(s * 255 + 0.5, 0, 255).astype(np.uint8)
    ident = np.arange(256, dtype=np.uint8)
    # applied to all three HSV channels in one pass: hue and value pass through unchanged
    return np.ascontiguousarray(np.stack([ident, sat, ident], -1).reshape(1, 256, 3))


class ColorStage:
    def __init__(self):
        self.face_ev = 0.0
        self._clahe = {}

    def measure_face(self, frame, box):
        """Track a gain that brings the face to a pleasant mid-tone."""
        if box is None:
            self.face_ev *= 0.97
            return
        x, y, w, h = box
        roi = frame[max(0, y):y + h, max(0, x):x + w]
        if roi.size == 0:
            return
        luma = float(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).mean()) + 1.0
        want = float(np.clip(math.log2(120.0 / luma), -1.5, 1.5))
        self.face_ev += (want - self.face_ev) * 0.06

    def apply(self, img, s, face_box=None):
        if s.face_exposure:
            self.measure_face(img, face_box)
        else:
            self.face_ev = 0.0
        ev = round(s.exposure + self.face_ev, 2)
        if s.low_light:
            img = self._low_light(img, s.low_light)
        if ev or s.brightness or s.contrast or s.gamma or s.temperature or s.tint:
            img = cv2.LUT(img, _tone_lut(ev, s.brightness, s.contrast, s.gamma, s.temperature, s.tint))
        if s.saturation or s.vibrance:
            hsv = cv2.LUT(cv2.cvtColor(img, cv2.COLOR_BGR2HSV), _sat_lut(s.saturation, s.vibrance))
            img = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        if s.sharpness > 0:
            a = s.sharpness / 100.0 * 1.5
            blur = cv2.GaussianBlur(img, (0, 0), 1.6)
            img = cv2.addWeighted(img, 1 + a, blur, -a, 0)
        elif s.sharpness < 0:
            # edge-preserving soften (skin smoothing-ish)
            a = -s.sharpness / 100.0
            small = cv2.resize(img, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
            sm = cv2.bilateralFilter(small, 7, 30 + 40 * a, 7)
            sm = cv2.resize(sm, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_LINEAR)
            img = cv2.addWeighted(img, 1 - a * 0.8, sm, a * 0.8, 0)
        return img

    def _low_light(self, img, amount):
        a = amount / 100.0
        key = round(a, 1)
        clahe = self._clahe.get(key)
        if clahe is None:
            clahe = self._clahe[key] = cv2.createCLAHE(clipLimit=1.0 + 2.5 * key, tileGridSize=(8, 8))
        ycc = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
        y = cv2.extractChannel(ycc, 0)
        y2 = clahe.apply(y)
        # also lift shadows a little
        lift = (255 * (np.arange(256) / 255.0) ** (1 - 0.35 * a)).astype(np.uint8)
        y2 = cv2.LUT(y2, lift)
        y = cv2.addWeighted(y, 1 - a, y2, a, 0)
        if a <= 0.2:
            # only luma changes: write it back in place (half the cost of split + merge)
            cv2.insertChannel(y, ycc, 0)
            return cv2.cvtColor(ycc, cv2.COLOR_YCrCb2BGR)
        _, cr, cb = cv2.split(ycc)
        # denoise chroma, which gets ugly when boosting a dark image
        if a > 0.2:
            cr = cv2.GaussianBlur(cr, (5, 5), 0)
            cb = cv2.GaussianBlur(cb, (5, 5), 0)
        return cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2BGR)


# =============================================================== looks (3D LUTs)

GRID = 64  # 6-bit grid, nearest lookup with residual correction


def _luma(r, g, b):
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _sat(r, g, b, k):
    y = _luma(r, g, b)
    return y + (r - y) * k, y + (g - y) * k, y + (b - y) * k


def _scurve(x, k):
    x = np.clip(x, 0, 1)
    return x + k * (x * x * (3 - 2 * x) - x)


def _fade(x, lo, hi):
    return lo + x * (hi - lo)


def _look_warm(r, g, b):
    return r * 1.07 + 0.01, g * 1.01, b * 0.88


def _look_cool(r, g, b):
    return r * 0.9, g * 1.0, b * 1.08 + 0.01


def _look_mono(r, g, b):
    y = _scurve(_luma(r, g, b), 0.5)
    return y, y, y


def _look_noir(r, g, b):
    y = _luma(r * 1.1, g, b * 0.8)
    y = _scurve(np.clip((y - 0.06) * 1.2, 0, 1), 1.0)
    return y, y, y


def _look_vivid(r, g, b):
    r, g, b = _sat(r, g, b, 1.45)
    return _scurve(r, 0.35), _scurve(g, 0.35), _scurve(b, 0.35)


def _look_film(r, g, b):
    r, g, b = _sat(r, g, b, 0.85)
    y = _luma(r, g, b)
    sh = np.clip(1 - y * 2, 0, 1)        # shadow weight
    hi = np.clip(y * 2 - 1, 0, 1)        # highlight weight
    r = r - 0.03 * sh + 0.04 * hi
    g = g + 0.01 * sh + 0.01 * hi
    b = b + 0.04 * sh - 0.04 * hi
    return (_fade(_scurve(r, 0.6), 0.035, 0.97), _fade(_scurve(g, 0.6), 0.03, 0.97),
            _fade(_scurve(b, 0.6), 0.04, 0.95))


def _look_bleach(r, g, b):
    y = _luma(r, g, b)
    r, g, b = (x * 0.45 + y * 0.55 for x in (r, g, b))
    return _scurve(r, 0.9), _scurve(g, 0.9), _scurve(b, 0.9)


def _look_seventies(r, g, b):
    r, g, b = _sat(r, g, b, 0.75)
    r, g, b = r * 1.06, g * 1.02, b * 0.82
    return _fade(r, 0.09, 0.95), _fade(g, 0.08, 0.93), _fade(b, 0.1, 0.85)


def _look_golden(r, g, b):
    y = _luma(r, g, b)
    hi = np.clip(y * 1.6 - 0.3, 0, 1)
    r = r + 0.08 * hi
    g = g + 0.04 * hi
    b = b - 0.05 * hi
    r, g, b = _sat(r, g, b, 1.1)
    return _fade(r, 0.02, 1), _fade(g, 0.015, 1), _fade(b, 0.03, 0.97)


def _look_teal_orange(r, g, b):
    y = _luma(r, g, b)
    # how "skin-like" (warm) a colour is
    warm = np.clip((r - b) * 3, 0, 1)
    tr, tg, tb = y * 0.75, y * 1.0 + 0.02, y * 1.12 + 0.04     # teal
    orr, og, ob = y * 1.25 + 0.02, y * 0.95, y * 0.7           # orange
    k = 0.5
    r = r * (1 - k) + (orr * warm + tr * (1 - warm)) * k
    g = g * (1 - k) + (og * warm + tg * (1 - warm)) * k
    b = b * (1 - k) + (ob * warm + tb * (1 - warm)) * k
    return _scurve(r, 0.4), _scurve(g, 0.4), _scurve(b, 0.4)


def _look_two_strip(r, g, b):
    gb = (g + b) * 0.5
    r, g, b = r * 1.02, gb * 0.98 + 0.01, gb * 1.04
    return _scurve(r, 0.3), _scurve(g, 0.3), _scurve(b, 0.3)


def _look_cyber(r, g, b):
    y = _luma(r, g, b)
    sh = np.clip(1 - y * 1.8, 0, 1)
    hi = np.clip(y * 1.8 - 0.8, 0, 1)
    r = r + 0.07 * sh + 0.05 * hi
    g = g - 0.04 * sh
    b = b + 0.12 * sh - 0.02 * hi
    r, g, b = _sat(r, g, b, 1.25)
    return _scurve(r, 0.3), _scurve(g, 0.3), _scurve(b, 0.3)


BUILTIN_LOOKS = {
    "warm": ("Warm", _look_warm),
    "cool": ("Cool", _look_cool),
    "vivid": ("Vivid", _look_vivid),
    "film": ("Film", _look_film),
    "golden": ("Golden Hour", _look_golden),
    "teal_orange": ("Teal & Orange", _look_teal_orange),
    "seventies": ("Seventies", _look_seventies),
    "bleach": ("Bleach Bypass", _look_bleach),
    "two_strip": ("Two-Strip", _look_two_strip),
    "cyber": ("Neon Night", _look_cyber),
    "mono": ("Mono", _look_mono),
    "noir": ("Noir", _look_noir),
}


def _grid_rgb():
    v = (np.arange(GRID, dtype=np.float32) * (256 // GRID)) / 255.0
    b, g, r = np.meshgrid(v, v, v, indexing="ij")   # index order [b][g][r]
    return r, g, b


def _to_flat(r, g, b):
    out = np.stack([b, g, r], axis=-1).reshape(-1, 3)
    return np.clip(out * 255 + 0.5, 0, 255).astype(np.uint8)


def parse_cube(path: str) -> np.ndarray:
    """Parse an Adobe/Resolve .cube 3D LUT, resample to our grid (trilinear)."""
    size, rows, dmin, dmax = None, [], np.zeros(3), np.ones(3)
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            up = line.upper()
            if up.startswith("LUT_3D_SIZE"):
                size = int(line.split()[1])
            elif up.startswith("DOMAIN_MIN"):
                dmin = np.array([float(x) for x in line.split()[1:4]])
            elif up.startswith("DOMAIN_MAX"):
                dmax = np.array([float(x) for x in line.split()[1:4]])
            elif up[0].isalpha():
                continue
            else:
                parts = line.split()
                if len(parts) >= 3:
                    rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
    if not size or len(rows) < size ** 3:
        raise ValueError("Not a 3D .cube LUT")
    cube = np.array(rows[: size ** 3], dtype=np.float32).reshape(size, size, size, 3)  # [b][g][r] -> rgb
    r, g, b = _grid_rgb()
    pts = [((c - dmin[i]) / (dmax[i] - dmin[i])) * (size - 1) for i, c in enumerate((r, g, b))]
    i0 = [np.clip(np.floor(p).astype(np.int32), 0, size - 2) for p in pts]
    fr = [np.clip(p - i, 0, 1)[..., None] for p, i in zip(pts, i0)]
    ri, gi, bi = i0
    rf, gf, bf = fr
    out = 0
    for db in (0, 1):
        wb = bf if db else 1 - bf
        for dg in (0, 1):
            wg = gf if dg else 1 - gf
            for dr in (0, 1):
                wr = rf if dr else 1 - rf
                out = out + cube[bi + db, gi + dg, ri + dr] * (wb * wg * wr)
    return _to_flat(out[..., 0], out[..., 1], out[..., 2])


class LookStage:
    def __init__(self):
        self._cache: dict[str, np.ndarray | None] = {}
        self._curves: dict = {}        # key -> per-channel curves if the look is separable, else None
        self._lut1d = (None, None)     # ((key, intensity), 1D LUT with the intensity mixed in)

    def table(self, key: str):
        if key in self._cache:
            return self._cache[key]
        tab = None
        try:
            if key in BUILTIN_LOOKS:
                tab = _to_flat(*BUILTIN_LOOKS[key][1](*_grid_rgb()))
            elif key.startswith("lut:"):
                tab = parse_cube(key[4:])
        except (OSError, ValueError) as e:
            print(f"lumen: could not load look {key}: {e}")
        packed = self.pack(tab) if tab is not None else None
        self._cache[key] = packed
        return packed

    # grid coordinates per pixel for cv2.remap: x = r>>2, y = (b>>2)*64 + (g>>2)
    _v = np.arange(256, dtype=np.int16) >> 2
    _SHIFT = np.ascontiguousarray(np.stack([_v << 6, _v, _v], -1).reshape(1, 256, 3))
    _TO_XY = np.array([[0, 0, 1], [1, 1, 0]], np.float32)

    @staticmethod
    def pack(tab):
        # the 64³ table as a 4096×64 image (row = b*64 + g, column = r)
        return np.ascontiguousarray(tab.reshape(GRID * GRID, GRID, 3))

    @classmethod
    def lookup(cls, img, packed):
        # a nearest-neighbour remap is the table lookup, multithreaded and vectorised by OpenCV
        # (twice as fast as numpy.take on the packed table, with identical output)
        xy = cv2.transform(cv2.LUT(img, cls._SHIFT), cls._TO_XY)
        out = cv2.remap(packed, xy, None, cv2.INTER_NEAREST)
        # add back the sub-grid remainder so gradients don't band
        return cv2.add(out, cv2.bitwise_and(img, (3, 3, 3, 0)))

    def curves(self, key):
        """For a look where each output channel depends only on the same input channel (Warm,
        Cool, many .cube files) the 3D table is three curves: return them as a 256-entry lookup
        per channel giving exactly what lookup() gives, else None."""
        if key not in self._curves:
            tab = self.table(key)
            res = None
            if tab is not None:
                t = tab.reshape(GRID, GRID, GRID, 3)          # [b][g][r] -> BGR
                if (np.ptp(t[..., 0], axis=(1, 2)).max() == 0 and np.ptp(t[..., 1], axis=(0, 2)).max() == 0
                        and np.ptp(t[..., 2], axis=(0, 1)).max() == 0):
                    x = np.arange(256)
                    grids = (t[:, 0, 0, 0], t[0, :, 0, 1], t[0, 0, :, 2])
                    res = np.stack([np.minimum(g.astype(np.int32)[x >> 2] + (x & 3), 255) for g in grids], -1)
            self._curves[key] = res
        return self._curves[key]

    def apply(self, img, key, intensity):
        if key == "none" or intensity <= 0:
            return img
        tab = self.table(key)
        if tab is None:
            return img
        curves = self.curves(key)
        if curves is not None:
            # one pass of cv2.LUT, intensity included: ~1 ms instead of ~15 ms at 1080p
            if self._lut1d[0] != (key, intensity):
                a = min(intensity, 100) / 100.0
                x = np.arange(256, dtype=np.float64)[:, None]
                lut = np.clip(np.rint(x * (1 - a) + curves * a), 0, 255).astype(np.uint8)
                self._lut1d = ((key, intensity), np.ascontiguousarray(lut.reshape(1, 256, 3)))
            return cv2.LUT(img, self._lut1d[1])
        out = self.lookup(img, tab)
        if intensity >= 100:
            return out
        a = intensity / 100.0
        return cv2.addWeighted(img, 1 - a, out, a, 0)


# =============================================================== detection

def _quiet_mediapipe():
    os.environ.setdefault("GLOG_minloglevel", "2")
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")


class FaceTracker:
    """Finds the main face (largest, most confident) in a frame."""

    def __init__(self):
        _quiet_mediapipe()
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision
        self._mp = mp
        self.det = vision.FaceDetector.create_from_options(vision.FaceDetectorOptions(
            base_options=BaseOptions(model_asset_path=str(MODELS / "face_detector.tflite")),
            min_detection_confidence=0.5))
        self.box = None          # x, y, w, h in the analysed frame's pixels
        self.missing = 0

    def detect(self, frame):
        h, w = frame.shape[:2]
        scale = min(1.0, 640.0 / w)
        small = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else frame
        img = self._mp.Image(image_format=self._mp.ImageFormat.SRGB,
                             data=cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
        dets = self.det.detect(img).detections
        if not dets:
            self.missing += 1
            if self.missing > 15:
                self.box = None
            return self.box
        self.missing = 0
        d = max(dets, key=lambda d: d.bounding_box.width * d.bounding_box.height * d.categories[0].score)
        bb = d.bounding_box
        self.box = (int(bb.origin_x / scale), int(bb.origin_y / scale),
                    int(bb.width / scale), int(bb.height / scale))
        return self.box

    def close(self):
        try:
            self.det.close()
        except Exception:
            pass


SEG_EVERY = 2   # run person segmentation on every 2nd frame


class PersonSegmenter:
    def __init__(self):
        _quiet_mediapipe()
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision
        self._mp = mp
        self.seg = vision.ImageSegmenter.create_from_options(vision.ImageSegmenterOptions(
            base_options=BaseOptions(model_asset_path=str(MODELS / "selfie_segmenter.tflite")),
            output_confidence_masks=True, output_category_mask=False))
        self.prev = None
        self._n = 0

    def mask(self, frame):
        """Like mask_now, but only runs the model every SEG_EVERY frames and reuses the last
        mask in between (the person barely moves in 1/30 s; Google Meet does the same)."""
        self._n += 1
        if self.prev is not None and self._n % SEG_EVERY:
            return self.prev
        return self.mask_now(frame)

    def mask_now(self, frame):
        """Person confidence, float32 0..1 at reduced resolution (temporally smoothed)."""
        h, w = frame.shape[:2]
        scale = 384.0 / max(w, h)
        small = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        img = self._mp.Image(image_format=self._mp.ImageFormat.SRGB,
                             data=cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
        m = self.seg.segment(img).confidence_masks[0].numpy_view()
        m = np.array(m, dtype=np.float32).reshape(small.shape[:2])
        if self.prev is not None and self.prev.shape == m.shape:
            # follow quick changes, but damp flicker
            diff = np.abs(m - self.prev)
            k = np.clip(0.45 + diff * 1.5, 0, 1)
            m = self.prev + (m - self.prev) * k
        self.prev = m
        return m

    def close(self):
        try:
            self.seg.close()
        except Exception:
            pass


def chroma_mask(frame, key: str, tolerance: int):
    """Foreground (1) / background (0) by key colour, float32 at reduced size."""
    h, w = frame.shape[:2]
    scale = 480.0 / max(w, h)
    small = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV).astype(np.float32)
    hue = 60.0 if key == "green" else 112.0      # OpenCV hue: 0..180
    width = 10 + tolerance * 0.35
    dh = np.abs(hsv[..., 0] - hue)
    dh = np.minimum(dh, 180 - dh)
    hue_match = np.clip(1 - (dh - width * 0.6) / (width * 0.4 + 1e-3), 0, 1)
    sat_ok = np.clip((hsv[..., 1] - 50) / 50, 0, 1)
    val_ok = np.clip((hsv[..., 2] - 35) / 40, 0, 1)
    bg = hue_match * sat_ok * val_ok
    return 1.0 - bg


def despill(img, key):
    b, g, r = cv2.split(img)
    if key == "green":
        g = np.minimum(g, cv2.max(r, b))
    else:
        b = np.minimum(b, cv2.max(r, g))
    return cv2.merge((b, g, r))


# =============================================================== background

def _hex_bgr(hexstr):
    h = hexstr.lstrip("#")
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        r, g, b = 36, 39, 58
    return b, g, r


def cover_fit(img, w, h):
    ih, iw = img.shape[:2]
    s = max(w / iw, h / ih)
    nw, nh = max(w, int(round(iw * s))), max(h, int(round(ih * s)))
    img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    x, y = (nw - w) // 2, (nh - h) // 2
    return img[y:y + h, x:x + w]


class BackgroundStage:
    def __init__(self):
        self.segmenter: PersonSegmenter | None = None
        self._bg_cache = (None, None)

    def close(self):
        if self.segmenter:
            self.segmenter.close()

    def _image(self, path, w, h):
        key = (path, w, h, os.path.getmtime(path) if os.path.exists(path) else 0)
        if self._bg_cache[0] == key:
            return self._bg_cache[1]
        img = cv2.imread(path, cv2.IMREAD_COLOR) if path else None
        out = cover_fit(img, w, h) if img is not None else None
        self._bg_cache = (key, out)
        return out

    def apply(self, img, s):
        if s.bg_mode == "none" and s.separation != "chroma":
            if self.segmenter:
                self.segmenter.prev = None
            return img
        h, w = img.shape[:2]
        if s.separation == "chroma":
            m = chroma_mask(img, s.chroma_key, s.chroma_tolerance)
            img = despill(img, s.chroma_key)
        else:
            if self.segmenter is None:
                self.segmenter = PersonSegmenter()
            m = self.segmenter.mask(img)
        if s.bg_mode == "none":
            bg = np.empty_like(img)
            bg[:] = _hex_bgr(s.bg_color)  # chroma with no background chosen: plain colour
        else:
            bg = None

        # edge shaping on the small mask: soften, then pull to a sharper transition
        soft = s.edge_softness / 100.0
        k = 1 + int(soft * 4) * 2
        m = cv2.GaussianBlur(m, (k, k), 0)
        gain = 8.0 - 6.0 * soft
        m = np.clip((m - 0.5) * gain + 0.5, 0, 1)
        small_mask = m
        m = cv2.resize(m, (w, h), interpolation=cv2.INTER_LINEAR)

        if bg is None:
            if s.bg_mode in ("portrait", "privacy"):
                bg = self._blurred(img, small_mask, s.bg_strength, privacy=s.bg_mode == "privacy")
            elif s.bg_mode == "image":
                bg = self._image(s.bg_image, w, h)
                if bg is None:
                    bg = np.empty_like(img)
                    bg[:] = _hex_bgr(s.bg_color)
            else:
                bg = np.empty_like(img)
                bg[:] = _hex_bgr(s.bg_color)
        return cv2.blendLinear(img, bg, m, 1.0 - m)

    @staticmethod
    def _blurred(img, small_mask, strength, privacy):
        """Background blur that doesn't let the person bleed into it (normalised blur)."""
        h, w = img.shape[:2]
        a = strength / 100.0
        sigma = (2.0 + 10.0 * a) if not privacy else (6.0 + 14.0 * a)
        # sigma is in 1/4-size pixels; a wide blur looks the same computed at 1/8 size, for 1/4 of the work
        div = 8 if privacy or sigma >= 6 else 4
        if div == 8 and not privacy:
            sigma /= 2
        sw, sh = max(8, w // div), max(8, h // div)
        small = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
        wgt = 1.0 - cv2.resize(small_mask, (sw, sh), interpolation=cv2.INTER_AREA)
        wgt = np.clip(wgt * 1.4 - 0.2, 0, 1) + 1e-3
        num = cv2.GaussianBlur(small * wgt[..., None], (0, 0), sigma)
        den = cv2.GaussianBlur(wgt, (0, 0), sigma)
        out = num / den[..., None]
        if privacy:
            out = out * 0.85 + 18
        out = np.clip(out, 0, 255).astype(np.uint8)
        return cv2.resize(out, (w, h), interpolation=cv2.INTER_LINEAR)


# =============================================================== framing

class Framer:
    """Chooses a crop of the camera frame (zoom/pan/face tracking) and renders it at output size."""

    def __init__(self):
        self.cx = self.cy = 0.5
        self.zoom = 1.0
        self.target = (0.5, 0.5, 1.0)
        self.no_face = 0

    def update(self, s, frame_w, frame_h, face, out_aspect):
        base_w = min(frame_w, frame_h * out_aspect)          # crop width at zoom 1
        speed = 0.015 + s.tracking_speed / 100.0 * 0.12
        tx, ty, tz = self.target
        if s.framing == "manual" or (face is None and self.no_face > 45):
            tz = s.zoom
            tx = 0.5 + s.pan_x * 0.5
            ty = 0.5 + s.pan_y * 0.5
            speed = 0.35 if s.framing == "manual" else 0.03
        if face is not None:
            self.no_face = 0
            fx, fy, fw, fh = face
            if s.framing == "auto_zoom":
                frac = 0.32 - s.auto_distance / 100.0 * 0.22      # face width / crop width
                tz = float(np.clip((base_w * frac) / max(fw, 1), 1.0, 4.0))
            elif s.framing == "follow":
                tz = max(s.zoom, 1.3)
            if s.framing != "manual":
                crop_h = base_w / tz / out_aspect
                nx = (fx + fw / 2) / frame_w
                ny = (fy + fh / 2 + crop_h * 0.12) / frame_h     # keep eyes in the upper third
                ox, oy, oz = self.target
                crop_wn = base_w / tz / frame_w
                # dead zone: ignore small movements so the shot stays calm
                if abs(nx - ox) > crop_wn * 0.06 or abs(ny - oy) > crop_wn * 0.06 or abs(tz - oz) / oz > 0.08:
                    tx, ty = nx, ny
                else:
                    tx, ty, tz = ox, oy, oz
        else:
            self.no_face += 1
        self.target = (tx, ty, tz)
        self.cx += (tx - self.cx) * speed
        self.cy += (ty - self.cy) * speed
        self.zoom += (tz - self.zoom) * speed

        cw = base_w / self.zoom
        ch = cw / out_aspect
        cx = float(np.clip(self.cx * frame_w, cw / 2, frame_w - cw / 2))
        cy = float(np.clip(self.cy * frame_h, ch / 2, frame_h - ch / 2))
        return cx, cy, cw, ch

    def render(self, frame, crop, out_w, out_h, tilt):
        cx, cy, cw, ch = crop
        fh, fw = frame.shape[:2]
        if abs(tilt) < 0.05 and abs(cw - fw) < 1 and abs(ch - fh) < 1 and (fw, fh) == (out_w, out_h):
            return frame
        scale = out_w / cw
        if abs(tilt) >= 0.05:
            # zoom in enough that the rotated crop has no empty corners
            t = math.radians(abs(tilt))
            scale *= math.cos(t) + math.sin(t) * max(cw / ch, ch / cw)
        m = cv2.getRotationMatrix2D((cx, cy), tilt, scale)
        m[0, 2] += out_w / 2 - cx
        m[1, 2] += out_h / 2 - cy
        interp = cv2.INTER_AREA if scale < 0.7 else cv2.INTER_LINEAR
        if interp == cv2.INTER_AREA and abs(tilt) < 0.05:
            iw, ih = min(fw, int(round(cw))), min(fh, int(round(ch)))
            x0 = int(np.clip(round(cx - cw / 2), 0, fw - iw))
            y0 = int(np.clip(round(cy - ch / 2), 0, fh - ih))
            return cv2.resize(frame[y0:y0 + ih, x0:x0 + iw], (out_w, out_h),
                              interpolation=cv2.INTER_AREA)
        return cv2.warpAffine(frame, m, (out_w, out_h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


# =============================================================== lighting

class LightStage:
    def __init__(self):
        self.center = (0.5, 0.45)
        self._key = None
        self._gain = None

    def apply(self, img, s, face_norm):
        if not s.spotlight and not s.vignette:
            return img
        if s.spotlight and face_norm is not None:
            tx, ty = face_norm
            cx, cy = self.center
            self.center = (cx + (tx - cx) * 0.1, cy + (ty - cy) * 0.1)
        h, w = img.shape[:2]
        # building the gain image costs ~10 ms at 1080p; the light only needs rebuilding once
        # the spot has drifted by a few pixels (1/400 of the width)
        key = (w, h, s.vignette, s.spotlight,
               round(self.center[0] * 400) if s.spotlight else 0, round(self.center[1] * 400) if s.spotlight else 0)
        if key != self._key:
            self._key = key
            self._gain = self._build(w, h, s)
        return cv2.multiply(img, self._gain, scale=1 / 128.0)

    def _build(self, w, h, s):
        gw, gh = 160, max(2, int(160 * h / w))
        ys, xs = np.mgrid[0:gh, 0:gw].astype(np.float32)
        xs, ys = xs / (gw - 1), ys / (gh - 1)
        aspect = w / h
        gain = np.ones((gh, gw), np.float32)
        if s.vignette:
            d = np.sqrt(((xs - 0.5) * aspect) ** 2 + (ys - 0.5) ** 2) / math.sqrt((aspect / 2) ** 2 + 0.25)
            gain *= 1 - (s.vignette / 100.0) * 0.75 * np.clip((d - 0.45) / 0.55, 0, 1) ** 1.6
        if s.spotlight:
            cx, cy = self.center
            d = np.sqrt(((xs - cx) * aspect) ** 2 + (ys - cy - 0.15) ** 2)
            a = s.spotlight / 100.0
            fall = np.clip((d - 0.28) / 0.55, 0, 1)
            fall = fall * fall * (3 - 2 * fall)
            gain *= (1 + 0.12 * a) - a * 0.65 * fall
        g = cv2.resize(gain, (w, h), interpolation=cv2.INTER_LINEAR)
        g8 = np.clip(g * 128, 0, 255).astype(np.uint8)
        return cv2.merge((g8, g8, g8))


# =============================================================== overlays

def _cairo():
    import cairo
    return cairo


class OverlayStage:
    def __init__(self):
        self._key = None
        self._layers: list[tuple[int, int, np.ndarray]] = []   # (x, y, premultiplied BGRA)

    def _build(self, s, w, h):
        cairo = _cairo()
        layers = []
        margin = int(h * 0.05)
        if s.text_enabled and (s.text_title or s.text_subtitle):
            ts, ss = h * 0.045, h * 0.03
            pad = int(h * 0.022)
            probe = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
            probe.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            probe.set_font_size(ts)
            tw = probe.text_extents(s.text_title).x_advance if s.text_title else 0
            probe.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            probe.set_font_size(ss)
            sw = probe.text_extents(s.text_subtitle).x_advance if s.text_subtitle else 0
            bar = max(4, int(h * 0.008))
            bw = int(max(tw, sw) + pad * 2 + bar + pad * 0.5)
            lines_h = (ts * 1.15 if s.text_title else 0) + (ss * 1.3 if s.text_subtitle else 0)
            bh = int(lines_h + pad * 1.6)
            bw = min(bw, w - margin * 2)
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, bw, bh)
            cr = cairo.Context(surf)
            r = bh * 0.14
            cr.new_sub_path()
            cr.arc(bw - r, r, r, -math.pi / 2, 0)
            cr.arc(bw - r, bh - r, r, 0, math.pi / 2)
            cr.arc(r, bh - r, r, math.pi / 2, math.pi)
            cr.arc(r, r, r, math.pi, 3 * math.pi / 2)
            cr.close_path()
            cr.set_source_rgba(0.06, 0.07, 0.1, 0.72)
            cr.fill_preserve()
            cr.clip()
            b, g, rr = _hex_bgr(s.text_accent)
            cr.set_source_rgb(rr / 255, g / 255, b / 255)
            cr.rectangle(0, 0, bar, bh)
            cr.fill()
            x = bar + pad
            y = pad * 0.8
            if s.text_title:
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(ts)
                y += ts
                cr.set_source_rgb(1, 1, 1)
                cr.move_to(x, y)
                cr.show_text(s.text_title)
                y += ts * 0.15
            if s.text_subtitle:
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(ss)
                y += ss * 1.15
                cr.set_source_rgba(1, 1, 1, 0.82)
                cr.move_to(x, y)
                cr.show_text(s.text_subtitle)
            surf.flush()
            arr = np.ndarray((bh, surf.get_stride() // 4, 4), np.uint8, surf.get_data())[:, :bw].copy()
            layers.append((*self._place(s.text_position, w, h, bw, bh, margin), arr))

        if s.logo_enabled and s.logo_path:
            logo = cv2.imread(s.logo_path, cv2.IMREAD_UNCHANGED)
            if logo is not None:
                if logo.ndim == 2:
                    logo = cv2.cvtColor(logo, cv2.COLOR_GRAY2BGRA)
                elif logo.shape[2] == 3:
                    logo = cv2.cvtColor(logo, cv2.COLOR_BGR2BGRA)
                lw = max(8, int(w * s.logo_size / 100.0))
                lh = max(8, int(logo.shape[0] * lw / logo.shape[1]))
                logo = cv2.resize(logo, (lw, lh), interpolation=cv2.INTER_AREA)
                a = logo[..., 3:4].astype(np.float32) / 255.0 * (s.logo_opacity / 100.0)
                pm = np.concatenate([logo[..., :3] * a, a * 255], axis=2).astype(np.uint8)
                layers.append((*self._place(s.logo_position, w, h, lw, lh, margin), pm))
        return layers

    @staticmethod
    def _place(pos, w, h, ow, oh, margin):
        x = margin if "left" in pos else w - ow - margin
        y = margin if "top" in pos else h - oh - margin
        return max(0, x), max(0, y)

    def apply(self, img, s):
        if not (s.text_enabled or s.logo_enabled):
            return img
        h, w = img.shape[:2]
        key = (w, h, s.text_enabled, s.text_title, s.text_subtitle, s.text_position, s.text_accent,
               s.logo_enabled, s.logo_path, s.logo_position, s.logo_size, s.logo_opacity,
               os.path.getmtime(s.logo_path) if s.logo_path and os.path.exists(s.logo_path) else 0)
        if key != self._key:
            self._key = key
            self._layers = self._build(s, w, h)
        for x, y, layer in self._layers:
            lh, lw = layer.shape[:2]
            lh, lw = min(lh, h - y), min(lw, w - x)
            if lh <= 0 or lw <= 0:
                continue
            roi = img[y:y + lh, x:x + lw]
            lay = layer[:lh, :lw]
            inv = 255 - lay[..., 3:4].astype(np.uint16)
            img[y:y + lh, x:x + lw] = (lay[..., :3] + (roi.astype(np.uint16) * inv + 127) // 255).clip(0, 255)
        return img


def message_frame(w, h, title, subtitle=""):
    """A dark card with a message, used while paused or when no camera is present."""
    cairo = _cairo()
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(surf)
    grad = cairo.LinearGradient(0, 0, w, h)
    grad.add_color_stop_rgb(0, 0.09, 0.1, 0.14)
    grad.add_color_stop_rgb(1, 0.05, 0.05, 0.08)
    cr.set_source(grad)
    cr.paint()
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(h * 0.055)
    ext = cr.text_extents(title)
    cr.set_source_rgb(0.92, 0.93, 0.96)
    cr.move_to((w - ext.width) / 2 - ext.x_bearing, h * 0.5)
    cr.show_text(title)
    if subtitle:
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(h * 0.03)
        ext = cr.text_extents(subtitle)
        cr.set_source_rgba(0.92, 0.93, 0.96, 0.6)
        cr.move_to((w - ext.width) / 2 - ext.x_bearing, h * 0.5 + h * 0.07)
        cr.show_text(subtitle)
    surf.flush()
    arr = np.ndarray((h, surf.get_stride() // 4, 4), np.uint8, surf.get_data())[:, :w, :3]
    return np.ascontiguousarray(arr)
