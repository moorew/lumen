"""Bluetooth Mesh network state and PDU encoding (network, lower/upper transport, proxy).

Ported from vaultmastr/studio-lights web/smallrig.js, Mesh Profile 1.0.1 §3.4-3.6, §6.
No Bluetooth here: link.py moves the bytes.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .meshcrypto import aes_ecb, ccm_decrypt, ccm_encrypt, k2, k3, k4, node_identity_hash

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "lumen" / "studio-light"
DEFAULT_TTL = 5

# ---------- proxy PDU framing (§6.3) ----------
PROXY_NETWORK, PROXY_BEACON, PROXY_CONFIG, PROXY_PROVISIONING = 0, 1, 2, 3


def proxy_pdus(ptype: int, data: bytes, mtu: int = 20) -> list[bytes]:
    room = mtu - 1
    if len(data) <= room:
        return [bytes([ptype]) + data]
    out = []
    for i in range(0, len(data), room):
        sar = 1 if i == 0 else 3 if i + room >= len(data) else 2
        out.append(bytes([(sar << 6) | ptype]) + data[i : i + room])
    return out


class ProxyReassembler:
    def __init__(self):
        self.parts: list[bytes] | None = None
        self.ptype = 0

    def feed(self, b: bytes) -> tuple[int, bytes] | None:
        sar, ptype, d = b[0] >> 6, b[0] & 0x3F, bytes(b[1:])
        if sar == 0:
            return ptype, d
        if sar == 1:
            self.parts, self.ptype = [d], ptype
            return None
        if self.parts is None or ptype != self.ptype:
            return None
        self.parts.append(d)
        if sar == 3:
            data, self.parts = b"".join(self.parts), None
            return ptype, data
        return None


# ---------- network state ----------
@dataclass
class Received:
    src: int
    dst: int
    akf: bool
    access: bytes


class MeshNet:
    """Keys, addresses and the sequence number, saved in mesh.json (mode 600).

    The sequence number is written to disk *before* each use: a light silently drops
    any message whose sequence number is not higher than the last one it saw from us.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else CONFIG_DIR / "mesh.json"
        if self.path.exists():
            self.st = json.loads(self.path.read_text())
        else:
            self.st = {
                "net_key": secrets.token_hex(16),
                "app_key": secrets.token_hex(16),
                "iv_index": 0,
                "seq": 0,
                "src": 0x0001,
                "next_addr": 0x0002,
                "nodes": {},
            }
            self.save()
        self._derive()

    def _derive(self):
        self.net_key = bytes.fromhex(self.st["net_key"])
        self.app_key = bytes.fromhex(self.st["app_key"])
        self.nid, self.enc_key, self.priv_key = k2(self.net_key)
        self.aid = k4(self.app_key)
        self.network_id = k3(self.net_key)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".mesh-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.st, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @property
    def src(self) -> int:
        return self.st["src"]

    @property
    def iv(self) -> int:
        return self.st["iv_index"]

    def next_seq(self) -> int:
        # Re-read the stored value under a lock, so Lumen and the command-line tool can share
        # one network without ever reusing a sequence number.
        with open(self.path.with_name(".seq.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                disk = json.loads(self.path.read_text()).get("seq", 0)
            except (OSError, ValueError):
                disk = 0
            s = max(self.st["seq"], disk)
            if s >= 0xFFFFFF:
                raise RuntimeError("Mesh sequence number exhausted (IV update not implemented)")
            self.st["seq"] = s + 1
            self.save()
        return s

    def alloc(self, elems: int) -> int:
        a = self.st["next_addr"]
        self.st["next_addr"] = a + max(1, elems)
        self.save()
        return a

    def node(self, name: str) -> dict | None:
        return self.st["nodes"].get(name)

    def set_node(self, name: str, n: dict):
        self.st["nodes"][name] = n
        self.save()

    def drop_node(self, name: str):
        self.st["nodes"].pop(name, None)
        self.save()

    # ---- recognising our light in proxy advertisements (§7.2.2.2) ----
    def is_our_proxy_adv(self, svc_data: bytes) -> bool:
        if not svc_data:
            return False
        if svc_data[0] == 0x00 and len(svc_data) >= 9:
            return svc_data[1:9] == self.network_id
        if svc_data[0] == 0x01 and len(svc_data) >= 17:
            h, rnd = svc_data[1:9], svc_data[9:17]
            return any(
                node_identity_hash(self.net_key, rnd, a) == h
                for n in self.st["nodes"].values()
                for a in range(n["addr"], n["addr"] + n.get("elems", 1))
            )
        return False

    # ---------- network layer (§3.4.6) ----------
    def encode_network(self, ctl: int, ttl: int, dst: int, transport: bytes, seq: int | None = None, proxy: bool = False) -> bytes:
        if seq is None:
            seq = self.next_seq()
        iv, src = self.iv, self.src
        if proxy:
            nonce = bytes([0x03, 0x00]) + seq.to_bytes(3, "big") + src.to_bytes(2, "big") + b"\0\0" + iv.to_bytes(4, "big")
        else:
            nonce = bytes([0x00, (ctl << 7) | ttl]) + seq.to_bytes(3, "big") + src.to_bytes(2, "big") + b"\0\0" + iv.to_bytes(4, "big")
        enc = ccm_encrypt(self.enc_key, nonce, dst.to_bytes(2, "big") + transport, 8 if ctl else 4)
        pecb = aes_ecb(self.priv_key, bytes(5) + iv.to_bytes(4, "big") + enc[:7])
        hdr = bytes([(ctl << 7) | ttl]) + seq.to_bytes(3, "big") + src.to_bytes(2, "big")
        obf = bytes(a ^ b for a, b in zip(hdr, pecb))
        return bytes([((iv & 1) << 7) | self.nid]) + obf + enc

    def decode_network(self, pdu: bytes) -> dict | None:
        if len(pdu) < 14 or (pdu[0] & 0x7F) != self.nid:
            return None
        iv = self.iv
        enc = pdu[7:]
        pecb = aes_ecb(self.priv_key, bytes(5) + iv.to_bytes(4, "big") + enc[:7])
        hdr = bytes(a ^ b for a, b in zip(pdu[1:7], pecb))
        ctl = hdr[0] >> 7
        mic_len = 8 if ctl else 4
        nonce = bytes([0x00]) + hdr + b"\0\0" + iv.to_bytes(4, "big")
        plain = ccm_decrypt(self.enc_key, nonce, enc, mic_len)
        if plain is None:
            return None
        return {
            "ctl": ctl,
            "ttl": hdr[0] & 0x7F,
            "seq": int.from_bytes(hdr[1:4], "big"),
            "src": int.from_bytes(hdr[4:6], "big"),
            "dst": int.from_bytes(plain[:2], "big"),
            "transport": plain[2:],
        }

    # ---------- upper/lower transport, outgoing (§3.5, §3.6) ----------
    def encode_access(self, dst: int, access: bytes, dev_key: bytes | None = None, ttl: int = DEFAULT_TTL) -> list[bytes]:
        """Encrypt an access message and return the network PDUs to send (1, or several segments)."""
        seq = self.next_seq()
        akf = 0 if dev_key else 1
        aid = 0 if dev_key else self.aid
        key = dev_key or self.app_key
        nonce = bytes([0x02 if dev_key else 0x01, 0x00]) + seq.to_bytes(3, "big") + self.src.to_bytes(2, "big") + dst.to_bytes(2, "big") + self.iv.to_bytes(4, "big")
        upper = ccm_encrypt(key, nonce, access, 4)
        if len(upper) <= 15:
            return [self.encode_network(0, ttl, dst, bytes([(akf << 6) | aid]) + upper, seq)]
        seg_n = (len(upper) + 11) // 12 - 1
        seq_zero = seq & 0x1FFF
        out = []
        for o in range(seg_n + 1):
            hdr = bytes([
                0x80 | (akf << 6) | aid,
                (seq_zero >> 6) & 0x7F,
                ((seq_zero & 0x3F) << 2) | (o >> 3),
                ((o & 7) << 5) | seg_n,
            ])
            out.append(self.encode_network(0, ttl, dst, hdr + upper[o * 12 : o * 12 + 12], seq if o == 0 else None))
        return out


class TransportReceiver:
    """Reassembles incoming (possibly segmented) access messages addressed to us.

    `feed` returns (Received | None, list of ack network PDUs to send back).
    """

    def __init__(self, net: MeshNet, dev_keys: dict[int, bytes]):
        self.net = net
        self.dev_keys = dev_keys  # node unicast address -> device key
        self.segs: dict[tuple[int, int], dict[int, bytes]] = {}

    def feed(self, pdu: bytes) -> tuple[Received | None, list[bytes]]:
        n = self.net
        m = n.decode_network(pdu)
        if not m or m["ctl"] or m["dst"] != n.src:
            return None, []
        tp, seq, src = m["transport"], m["seq"], m["src"]
        akf = (tp[0] >> 6) & 1
        acks = []
        if tp[0] & 0x80:
            seq_zero = ((tp[1] & 0x7F) << 6) | (tp[2] >> 2)
            seg_o = ((tp[2] & 3) << 3) | (tp[3] >> 5)
            seg_n = tp[3] & 0x1F
            seq_auth = seq - ((seq - seq_zero) & 0x1FFF)
            got = self.segs.setdefault((src, seq_zero), {})
            got[seg_o] = tp[4:]
            block = 0
            for i in got:
                block |= 1 << i
            acks.append(n.encode_network(1, DEFAULT_TTL, src, bytes([0x00, (seq_zero >> 6) & 0x7F, (seq_zero & 0x3F) << 2]) + block.to_bytes(4, "big")))
            if len(got) != seg_n + 1:
                return None, acks
            del self.segs[(src, seq_zero)]
            upper = b"".join(got[i] for i in range(seg_n + 1))
        else:
            seq_auth = seq
            upper = tp[1:]
        if akf:
            key = n.app_key
        else:
            key = next((k for a, k in self.dev_keys.items() if a <= src < a + 8), None)
            if key is None:
                return None, acks
        nonce = bytes([0x01 if akf else 0x02, 0x00]) + seq_auth.to_bytes(3, "big") + src.to_bytes(2, "big") + m["dst"].to_bytes(2, "big") + n.iv.to_bytes(4, "big")
        access = ccm_decrypt(key, nonce, upper, 4)
        if access is None:
            return None, acks
        return Received(src, m["dst"], bool(akf), access), acks
