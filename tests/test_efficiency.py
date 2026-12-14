"""Reduced-size MJPEG decoding and the cached/fused effect stages (no camera needed)."""
import cv2
import numpy as np
import pytest

from lumen import effects
from lumen.pipeline import RAW_MJPEG_FAILS, Pipeline
from lumen.settings import Settings


def _jpeg(w, h):
    y, x = np.mgrid[0:h, 0:w]
    img = np.dstack([x * 255 // w, y * 255 // h, (x + y) * 255 // (w + h)]).astype(np.uint8)
    return cv2.imencode(".jpg", img)[1].reshape(1, -1)


class FakeCap:
    """Stands in for cv2.VideoCapture with CONVERT_RGB off: read() gives the JPEG bytes."""

    def __init__(self, data):
        self.data = data

    def read(self):
        return True, self.data

    def release(self):
        pass


def _pipeline(jpeg, **settings):
    s = Settings()
    for k, v in settings.items():
        setattr(s, k, v)
    p = Pipeline(s)
    p._cap = FakeCap(jpeg)
    p._cap_key = (s.camera, s.capture_size)
    p._raw_mjpeg = True
    return p


def _sizes(p, n=4):
    out = []
    for _ in range(n):
        f = p._read()
        out.append(f.shape[1::-1])
        p.process(f, *map(int, p.s.output_size.split("x")))
    return out


def test_4k_to_1080p_decodes_at_half_size():
    p = _pipeline(_jpeg(3840, 2160), output_size="1920x1080", capture_size="3840x2160")
    assert _sizes(p)[-1] == (1920, 1080)


def test_4k_to_720p_decodes_at_half_size_not_quarter():
    # a quarter (960 px wide) would be softer than the 1280 px output
    p = _pipeline(_jpeg(3840, 2160), output_size="1280x720", capture_size="3840x2160")
    assert _sizes(p)[-1] == (1920, 1080)


def test_zoomed_in_decodes_full_size():
    p = _pipeline(_jpeg(3840, 2160), output_size="1920x1080", capture_size="3840x2160", zoom=2.5)
    assert _sizes(p)[-1] == (3840, 2160)


def test_same_size_camera_is_not_reduced():
    p = _pipeline(_jpeg(1920, 1080), output_size="1920x1080")
    assert set(_sizes(p)) == {(1920, 1080)}


def test_undecodable_frames_fall_back_to_opencv_decoder():
    p = _pipeline(np.zeros((1, 500), np.uint8))
    for _ in range(RAW_MJPEG_FAILS):
        p._decode(p._cap.read()[1])
    assert p._raw_disabled and p.reopen_camera.is_set()


def test_saturation_lut_matches_split_merge():
    rng = np.random.default_rng(0)
    img = rng.integers(0, 256, (90, 160, 3), np.uint8)
    lut3 = effects._sat_lut(30, 20)
    h, s, v = cv2.split(cv2.cvtColor(img, cv2.COLOR_BGR2HSV))
    old = cv2.cvtColor(cv2.merge((h, cv2.LUT(s, lut3[0, :, 1]), v)), cv2.COLOR_HSV2BGR)
    new = cv2.cvtColor(cv2.LUT(cv2.cvtColor(img, cv2.COLOR_BGR2HSV), lut3), cv2.COLOR_HSV2BGR)
    assert np.array_equal(old, new)


@pytest.mark.parametrize("spot,vig", [(60, 0), (0, 50), (40, 30)])
def test_light_cache_rebuilds_only_when_spot_moves(spot, vig):
    s = Settings()
    s.spotlight, s.vignette = spot, vig
    img = np.full((360, 640, 3), 128, np.uint8)
    st = effects.LightStage()
    a = st.apply(img, s, None)
    g = st._gain
    st.apply(img, s, None)
    assert st._gain is g                      # nothing moved: reused
    s.vignette = vig + 10
    b = st.apply(img, s, None)
    assert st._gain is not g and not np.array_equal(a, b)


@pytest.mark.parametrize("key", ["film", "teal_orange", "noir"])
def test_look_lookup_matches_reference(key):
    """The remap lookup gives exactly the table entry plus the sub-grid remainder."""
    rng = np.random.default_rng(1)
    img = rng.integers(0, 256, (72, 128, 3), np.uint8)
    flat = effects._to_flat(*effects.BUILTIN_LOOKS[key][1](*effects._grid_rgb()))
    q = img.astype(np.int32) >> 2
    ref = flat[(q[..., 0] << 12) | (q[..., 1] << 6) | q[..., 2]].astype(np.int32) + (img & 3)
    out = effects.LookStage.lookup(img, effects.LookStage().table(key))
    assert np.array_equal(out, np.clip(ref, 0, 255).astype(np.uint8))


@pytest.mark.parametrize("key", ["warm", "cool"])
@pytest.mark.parametrize("intensity", [100, 41, 7])
def test_separable_look_fast_path_matches_3d_lookup(key, intensity):
    rng = np.random.default_rng(2)
    img = rng.integers(0, 256, (72, 128, 3), np.uint8)
    st = effects.LookStage()
    assert st.curves(key) is not None
    full = effects.LookStage.lookup(img, st.table(key))
    if intensity < 100:
        a = intensity / 100.0
        full = cv2.addWeighted(img, 1 - a, full, a, 0)
    fast = st.apply(img, key, intensity)
    assert np.abs(fast.astype(int) - full.astype(int)).max() <= 1


def test_non_separable_looks_keep_the_3d_lookup():
    assert effects.LookStage().curves("film") is None


@pytest.mark.parametrize("amount", [6, 20, 60])
def test_low_light_matches_split_merge_reference(amount):
    rng = np.random.default_rng(3)
    img = cv2.GaussianBlur(rng.integers(0, 256, (120, 160, 3), np.uint8), (0, 0), 2)
    cs = effects.ColorStage()
    out = cs._low_light(img, amount)
    a = amount / 100.0
    y, cr, cb = cv2.split(cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb))
    lift = (255 * (np.arange(256) / 255.0) ** (1 - 0.35 * a)).astype(np.uint8)
    y = cv2.addWeighted(y, 1 - a, cv2.LUT(cs._clahe[round(a, 1)].apply(y), lift), a, 0)
    if a > 0.2:
        cr, cb = cv2.GaussianBlur(cr, (5, 5), 0), cv2.GaussianBlur(cb, (5, 5), 0)
    assert np.array_equal(out, cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2BGR))
