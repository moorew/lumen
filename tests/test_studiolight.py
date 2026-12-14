"""Mesh Profile 1.0.1 §8 sample data and RFC 4493 test vectors."""
import json

import pytest

from lumen.studiolight import lq
from lumen.studiolight.mesh import MeshNet, ProxyReassembler, TransportReceiver, proxy_pdus
from lumen.studiolight.meshcrypto import aes_cmac, k1, k2, k3, k4, s1

H = bytes.fromhex


def test_rfc4493_cmac():
    key = H("2b7e151628aed2a6abf7158809cf4f3c")
    assert aes_cmac(key, b"").hex() == "bb1d6929e95937287fa37d129b756746"
    assert aes_cmac(key, H("6bc1bee22e409f96e93d7e117393172a")).hex() == "070a16b46b4d4144f79bdd9dd04a287c"


def test_s1():  # §8.1.1
    assert s1("test").hex() == "b73cefbd641ef2ea598c2b6efb62f79c"


def test_k1():  # §8.1.2
    out = k1(H("3216d1509884b533248541792b877f98"), H("2ba14ffa0df84a2831938d57d276cab4"), H("5a09d60797eeb4478aada59db3352a0d"))
    assert out.hex() == "f6ed15a8934afbe7d83e8dcb57fcf5d7"


def test_k2_master():  # §8.1.3
    nid, enc, priv = k2(H("f7a2a44f8e8a8029064f173ddc1e2b00"), b"\x00")
    assert nid == 0x7F
    assert enc.hex() == "9f589181a0f50de73c8070c7a6d27f46"
    assert priv.hex() == "4c715bd4a64b938f99b453351653124f"


def test_k3():  # §8.1.5
    assert k3(H("f7a2a44f8e8a8029064f173ddc1e2b00")).hex() == "ff046958233db014"


def test_k4():  # §8.1.6
    assert k4(H("3216d1509884b533248541792b877f98")) == 0x38


@pytest.fixture
def sample_net(tmp_path):
    """Network from §8.2: NetKey 7dd7..., IV index 0x12345678."""
    p = tmp_path / "mesh.json"
    p.write_text(json.dumps({
        "net_key": "7dd7364cd842ad18c17c2b820c84c3d6",
        "app_key": "63964771734fbd76e3b40519d1d94a48",
        "iv_index": 0x12345678, "seq": 1, "src": 0x1201, "next_addr": 2, "nodes": {},
    }))
    return MeshNet(p)


def test_derived_keys(sample_net):  # §8.2.2-8.2.4
    assert sample_net.nid == 0x68
    assert sample_net.enc_key.hex() == "0953fa93e7caac9638f58820220a398e"
    assert sample_net.priv_key.hex() == "8b84eedec100067d670971dd2aa700cf"
    assert sample_net.aid == 0x26


def test_message1_network_pdu(sample_net):  # §8.3.1: control message, CTL=1 TTL=0
    pdu = sample_net.encode_network(1, 0, 0xFFFD, H("034b50057e400000010000"), seq=1)
    assert pdu.hex() == "68eca487516765b5e5bfdacbaf6cb7fb6bff871f035444ce83a670df"


def test_network_roundtrip(sample_net):
    pdu = sample_net.encode_network(0, 5, 0x0002, b"\x66" + bytes(10), seq=42)
    m = sample_net.decode_network(pdu)
    assert (m["ctl"], m["ttl"], m["seq"], m["src"], m["dst"]) == (0, 5, 42, 0x1201, 0x0002)


def test_seq_persisted_before_use(tmp_path):
    p = tmp_path / "mesh.json"
    n = MeshNet(p)
    assert n.next_seq() == 0
    assert json.loads(p.read_text())["seq"] == 1
    assert MeshNet(p).next_seq() == 1
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_segmented_access_roundtrip(tmp_path):
    """A node sends us a segmented app-key message; we reassemble it and ack."""
    me = MeshNet(tmp_path / "a.json")
    other_state = dict(me.st, src=0x0002, seq=500)
    (tmp_path / "b.json").write_text(json.dumps(other_state))
    node = MeshNet(tmp_path / "b.json")
    msg = bytes(range(30))
    pdus = node.encode_access(me.src, msg)
    assert len(pdus) == 3
    rx = TransportReceiver(me, {})
    results = [rx.feed(p) for p in pdus]
    assert all(acks for _, acks in results)
    got = results[-1][0]
    assert got and got.akf and got.src == 0x0002 and got.access == msg


def test_proxy_sar():
    data = bytes(range(50))
    parts = proxy_pdus(0, data)
    assert [p[0] >> 6 for p in parts] == [1, 2, 3]
    r = ProxyReassembler()
    out = [r.feed(p) for p in parts]
    assert out[-1] == (0, data)


def test_lq_frames():
    assert lq.cct(4300, 50).hex() == "3404" + format(0x10 ^ 0xCC ^ 50 ^ 50, "02x") + "10cc3232"
    assert lq.power(True).hex() == "4202fefe00"
    assert lq.power(False).hex() == "4202fcfc00"
    st = lq.decode_status(bytes([4, 4, 0x10 ^ 0xCC ^ 80 ^ 50, 0x10, 0xCC, 80, 50]))
    assert st == {"mode": "cct", "kelvin": 4300, "brightness": 80, "gm": 0}


def test_rc120b_status_reply():  # captured from the real light: 3000 K, 18 %
    st = lq.find_status(bytes.fromhex("24433a3404a10bb8120030"))
    assert st["mode"] == "cct" and st["kelvin"] == 3000 and st["brightness"] == 18


def test_seq_shared_between_processes(tmp_path):
    p = tmp_path / "mesh.json"
    a = MeshNet(p)
    b = MeshNet(p)
    assert [a.next_seq(), b.next_seq(), a.next_seq()] == [0, 1, 2]


def test_ha_commands():
    from lumen.studiolight.homeassistant import parse_command, state_payload, discovery_payload
    assert parse_command(b'{"state":"OFF"}') == {"on": False}
    assert parse_command(b'{"state":"ON","brightness":42,"color_temp":5000}') == {"on": True, "brightness": 42, "kelvin": 5000}
    assert parse_command(b'{"state":"ON","color_temp":9000}') == {"on": True, "kelvin": 6500}
    assert parse_command(b'{"state":"ON","brightness":0}') == {"on": False}
    assert parse_command(b"garbage") is None
    assert json.loads(state_payload(True, 50, 4300)) == {"state": "ON", "brightness": 50, "color_mode": "color_temp", "color_temp": 4300}
    d = discovery_payload("1.0")
    assert d["unique_id"] == "smallrig_rc120b_studio" and d["device"]["name"] == "Studio Light Control"
    assert (d["min_kelvin"], d["max_kelvin"], d["brightness_scale"]) == (2700, 6500, 100)
