"""Studio light command line, for setup and troubleshooting (quit Lumen first: one connection at a time).

  python -m lumen.studiolight scan                         show mesh devices nearby
  python -m lumen.studiolight provision [--address MAC]    join an unprovisioned light to our mesh
  python -m lumen.studiolight on | off
  python -m lumen.studiolight set [--brightness 0-100] [--kelvin 2700-6500]
  python -m lumen.studiolight status
"""
import argparse
import asyncio
import json
import logging
import sys

from . import lq
from .link import PROXY_SVC, LightNotFound, MeshError, SmallRigLink, is_unprovisioned, scan
from .mesh import MeshNet

KMIN, KMAX = 2700, 6500


async def cmd_scan(net: MeshNet, args):
    found = await scan(args.timeout)
    any_mesh = False
    for d, adv in found:
        tags = []
        if is_unprovisioned(adv):
            tags.append("UNPROVISIONED (0x1827)")
        if PROXY_SVC in adv.service_uuids or PROXY_SVC in adv.service_data:
            ours = net.is_our_proxy_adv(adv.service_data.get(PROXY_SVC, b""))
            tags.append("PROXY (0x1828) " + ("= OUR MESH" if ours else "= other mesh (SmallGoGo?)"))
        if tags or args.all:
            any_mesh |= bool(tags)
            print(f"{d.address}  rssi={adv.rssi:4d}  name={adv.local_name!r}  {' '.join(tags)}")
            for u, v in adv.service_data.items():
                print(f"    service data {u[4:8]}: {v.hex()}")
    if not any_mesh:
        print("No Bluetooth Mesh devices seen. Is the light powered and SmallGoGo closed on the phone?")


async def cmd_provision(net: MeshNet, args):
    link = SmallRigLink(net)
    if link.node and link.node.get("configured") and not args.force:
        sys.exit("A light is already provisioned in ~/.config/lumen/studio-light/mesh.json. Use --force to replace it.")
    if link.node and not link.node.get("configured"):
        print("Resuming: the light has our keys but is not configured yet.")
    else:
        print("Looking for an unprovisioned light...")
        found = await scan(args.timeout, (lambda a: is_unprovisioned(a)) if not args.address else None)
        found = [x for x in found if is_unprovisioned(x[1]) and (not args.address or x[0].address.upper() == args.address.upper())]
        if not found:
            sys.exit("No unprovisioned light found. Remove it from SmallGoGo (or factory-reset it) and make sure it is powered.")
        if len(found) > 1 and not args.address:
            print("Several unprovisioned devices; using the strongest. Pick one with --address:")
            for d, adv in found:
                print(f"   {d.address} rssi={adv.rssi} {adv.local_name!r}")
        dev, adv = found[0]
        print(f"Provisioning {dev.address} ({adv.local_name!r}, rssi {adv.rssi})...")
        if link.node:
            net.drop_node(link.name)
        await link.provision(dev)
        print(f"Provisioned as 0x{link.node['addr']:04x} ({link.node['elems']} element(s)). Waiting for it to restart as a proxy...")
        await asyncio.sleep(3)
    print("Configuring (app key + vendor model bind)...")
    await link.open()
    n = link.node
    print(f"Done. Vendor model bound on element 0x{n['elem']:04x}, opcode prefix {lq.PREFIXES[n['prefix']].hex()}"
          + (" (guessed: the light did not answer status)" if n.get("prefix_guess") else ""))
    await link.disconnect()


async def with_link(net: MeshNet, fn):
    link = SmallRigLink(net)
    await link.open()
    try:
        return await fn(link)
    finally:
        await asyncio.sleep(0.3)  # let the last write leave before dropping the link
        await link.disconnect()


async def cmd_power(net, args, on: bool):
    await with_link(net, lambda l: l.send_lq(lq.power(on)))
    print("on" if on else "off")


async def cmd_set(net, args):
    if args.brightness is None and args.kelvin is None:
        sys.exit("Give --brightness and/or --kelvin")
    st_path = net.path.with_name("state.json")
    last = json.loads(st_path.read_text()) if st_path.exists() else {"brightness": 50, "kelvin": 4300}
    b = last["brightness"] if args.brightness is None else max(0, min(100, args.brightness))
    k = last["kelvin"] if args.kelvin is None else max(KMIN, min(KMAX, args.kelvin))
    await with_link(net, lambda l: l.send_lq(lq.cct(k, b)))
    st_path.write_text(json.dumps({"brightness": b, "kelvin": k}))
    print(f"brightness {b}%  {k} K")


async def cmd_status(net, args):
    async def go(l):
        raw, st = await l.status()
        print("raw reply:", raw.hex() if raw else None)
        print("decoded:  ", st)
    await with_link(net, go)


async def cmd_raw(net, args):
    """Send an arbitrary Lq frame (hex, without prefix), for protocol experiments."""
    await with_link(net, lambda l: l.send_lq(bytes.fromhex(args.hex)))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan"); s.add_argument("--timeout", type=float, default=10); s.add_argument("--all", action="store_true")
    s = sub.add_parser("provision"); s.add_argument("--address"); s.add_argument("--timeout", type=float, default=15); s.add_argument("--force", action="store_true")
    sub.add_parser("on"); sub.add_parser("off"); sub.add_parser("status")
    s = sub.add_parser("set"); s.add_argument("--brightness", "-b", type=int); s.add_argument("--kelvin", "-k", type=int)
    s = sub.add_parser("raw"); s.add_argument("hex")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if not args.verbose:
        logging.getLogger("lumen.light").setLevel(logging.INFO)
    net = MeshNet()
    fn = {
        "scan": cmd_scan, "provision": cmd_provision, "status": cmd_status, "set": cmd_set, "raw": cmd_raw,
        "on": lambda n, a: cmd_power(n, a, True), "off": lambda n, a: cmd_power(n, a, False),
    }[args.cmd]
    try:
        asyncio.run(fn(net, args))
    except (LightNotFound, MeshError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
