"""SmallGoGo "Lq" application frames (com.iton.meshlib.rtk.lq.*).

Source: poncho-dlv/klixa-lan-devices devices/smallrig/src/ble/lq-protocol.js and
RM75_SPEC_DEV.md §9; identical in vaultmastr/studio-lights web/smallrig.js.
Control frame: [opcode][len][xor(payload)][payload...]. Read frame: [opcode].
Over the mesh the access payload is [0x24] + frame (or the 3-byte vendor opcode form).
"""
OP_HSI = 0x33
OP_CCT = 0x34
OP_LUM = 0x42  # brightness 0-100, or 0xFE00 = on, 0xFC00 = off
OP_STATUS = 0x43

# Access-layer prefixes: SmallGoGo's 1-byte data opcode, then the 3-byte vendor form.
PREFIXES = [b"\x24", b"\xe4\xf6\x03"]


def _clamp(v, lo, hi) -> int:
    return max(lo, min(hi, int(round(v))))


def frame(op: int, payload: bytes) -> bytes:
    x = 0
    for b in payload:
        x ^= b
    return bytes([op, len(payload), x]) + payload


def cct(kelvin: int, brightness: int, gm: int = 0) -> bytes:
    k = _clamp(kelvin, 0, 0xFFFF)
    return frame(OP_CCT, bytes([k >> 8, k & 0xFF, _clamp(brightness, 0, 100), (_clamp(gm, -10, 10) + 10) * 5]))


def hsi(hue: int, sat: int, brightness: int) -> bytes:
    h = _clamp(hue, 0, 360)
    return frame(OP_HSI, bytes([h >> 8, h & 0xFF, _clamp(sat, 0, 100), _clamp(brightness, 0, 100)]))


def power(on: bool) -> bytes:
    return frame(OP_LUM, b"\xfe\x00" if on else b"\xfc\x00")


def brightness(pct: int) -> bytes:
    return frame(OP_LUM, bytes([0, _clamp(pct, 0, 100)]))


def status_read() -> bytes:
    return bytes([OP_STATUS])


def decode_status(b: bytes) -> dict | None:
    """Status reply [mode][len][xor][values]. Mode 4 = CCT, 3 = HSI. Prefix may be stripped by caller."""
    for p in (b"AT+DATAX@0001=", b"AT+DATA@0001="):
        if b.startswith(p):
            b = b[len(p):]
    if len(b) < 3 or len(b) != 3 + b[1]:
        return None
    vals = b[3:]
    x = 0
    for v in vals:
        x ^= v
    if x != b[2]:
        return None
    mode = b[0]
    if mode in (4, OP_CCT) and len(vals) == 4:
        return {"mode": "cct", "kelvin": (vals[0] << 8) | vals[1], "brightness": vals[2], "gm": vals[3] // 5 - 10}
    if mode in (3, OP_HSI) and len(vals) == 4:
        return {"mode": "hsi", "hue": (vals[0] << 8) | vals[1], "sat": vals[2], "brightness": vals[3]}
    return {"mode": mode, "raw": vals.hex()}


def find_status(reply: bytes) -> dict | None:
    """The RC 120B answers 24 43 3a | 34 04 xx kk kk bb gg | 30: find the first valid CCT/HSI frame in it."""
    for i in range(len(reply) - 2):
        n = reply[i + 1]
        st = decode_status(reply[i : i + 3 + n]) if i + 3 + n <= len(reply) else None
        if st and st["mode"] in ("cct", "hsi"):
            return st
    return None
