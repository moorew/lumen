"""Bluetooth Mesh crypto (Mesh Profile 1.0.1 §3.8) on top of `cryptography`.

AES-CMAC, AES-CCM and P-256 ECDH come from the library; this module only adds the
mesh key derivation functions. Checked against the spec's sample data in tests/.
"""
from cryptography.hazmat.primitives import cmac as _cmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.exceptions import InvalidTag

ZERO16 = bytes(16)


def aes_ecb(key: bytes, block: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def aes_cmac(key: bytes, msg: bytes) -> bytes:
    c = _cmac.CMAC(algorithms.AES(key))
    c.update(msg)
    return c.finalize()


def ccm_encrypt(key: bytes, nonce: bytes, pt: bytes, mic_len: int) -> bytes:
    """Returns ciphertext || MIC."""
    return AESCCM(key, tag_length=mic_len).encrypt(nonce, pt, None)


def ccm_decrypt(key: bytes, nonce: bytes, ct_mic: bytes, mic_len: int) -> bytes | None:
    try:
        return AESCCM(key, tag_length=mic_len).decrypt(nonce, ct_mic, None)
    except InvalidTag:
        return None


def s1(m: bytes | str) -> bytes:
    if isinstance(m, str):
        m = m.encode()
    return aes_cmac(ZERO16, m)


def k1(n: bytes, salt: bytes, p: bytes | str) -> bytes:
    if isinstance(p, str):
        p = p.encode()
    return aes_cmac(aes_cmac(salt, n), p)


def k2(n: bytes, p: bytes = b"\x00") -> tuple[int, bytes, bytes]:
    """Returns (NID, EncryptionKey, PrivacyKey)."""
    t = aes_cmac(s1("smk2"), n)
    t1 = aes_cmac(t, p + b"\x01")
    t2 = aes_cmac(t, t1 + p + b"\x02")
    t3 = aes_cmac(t, t2 + p + b"\x03")
    return t1[15] & 0x7F, t2, t3


def k3(n: bytes) -> bytes:
    """Network ID (8 bytes), advertised by proxies of this network."""
    return aes_cmac(aes_cmac(s1("smk3"), n), b"id64\x01")[8:]


def k4(n: bytes) -> int:
    """AID of an application key."""
    return aes_cmac(aes_cmac(s1("smk4"), n), b"id6\x01")[15] & 0x3F


def identity_key(net_key: bytes) -> bytes:
    return k1(net_key, s1("nkik"), b"id128\x01")


def node_identity_hash(net_key: bytes, random8: bytes, addr: int) -> bytes:
    """Hash a provisioned node advertises with Node Identity (proxy adv type 0x01)."""
    return aes_ecb(identity_key(net_key), bytes(6) + random8 + addr.to_bytes(2, "big"))[8:]
