#!/usr/bin/env python3
"""Read-only and refusal checks of the USB mailbox link, before the daemon
is trusted on hardware (docs/demo-runbook.md, step zero).

    python3 tools/devlock.py --timeout 60 -- python3 tools/ncmb_preflight.py check --out SNAP.json
    python3 tools/devlock.py --timeout 60 -- python3 tools/ncmb_preflight.py compare SNAP.json

Run it only with the NanoClaude app open on the iPod (installed with
`./start install claude --launch`), the iPod ejected, and no daemon running.
It talks to the guarded helper build/ncmb_sg (tools/macos/ncmb_sg.c) through
UsbTransport and never builds it: build it first (see the runbook).

`check`:
  1. the helper opens the iPod in the ejected state (READY);
  2. the resident's boot report shows RTP2 at 0x2C;
  3. discovery (the daemon's own find_mailbox) returns the app's NCMB entry;
  4. ncproto.mailbox_check passes on page 0 with that nonce;
  5. the heartbeat moves between reads about 100 ms apart (10 samples);
  6. page 0 read latency (200 reads);
  7. the helper refuses a write right after binding, before it has itself
     seen the heartbeat move ("REFUSED stale heartbeat");
  8. the helper refuses a write when bound with the wrong nonce, and keeps
     refusing (latched);
  9. pages 1 to 7 and the sectors just before page 0 and just after page 7
     are byte-identical before and after steps 7 and 8.
  The refused writes carry the exact bytes just read from page 1, so even a
  helper bug could not change device memory (no daemon may run meanwhile:
  the device lock guarantees it). Only reads are made otherwise.

`compare SNAP.json` (after an exchange, daemon stopped, app still open):
  re-reads the two neighbouring sectors recorded by `check` and reports
  whether they changed, and whether page 7 now carries a host header (NCHS).

Exit status: 0 all checks passed, 1 a check failed, 2 setup problem.
With --helper PATH a different helper binary is used (the tests pass the
-DNCMB_SG_TEST build, which has simulated RAM and no IOKit).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))

from nanoclaude import ncproto as n  # noqa: E402
from nanoclaude import transport as t  # noqa: E402

SECTOR = 512


class Checks:
    def __init__(self):
        self.failed = 0

    def ok(self, cond: bool, what: str) -> bool:
        print(f"{'PASS' if cond else 'FAIL'}  {what}", flush=True)
        if not cond:
            self.failed += 1
        return cond


def open_helper(path: str | None) -> t.UsbTransport:
    binary = Path(path) if path else t.HELPER_BIN
    if not binary.is_file():
        print(f"preflight: {binary} not found; build it first (docs/demo-runbook.md)",
              file=sys.stderr)
        raise SystemExit(2)
    return t.UsbTransport(binary=str(binary))


def neighbours(addr: int) -> dict[str, int]:
    out = {}
    if addr - SECTOR >= t.RAM_LO:
        out["before_page0"] = addr - SECTOR
    if addr + n.MAILBOX_SIZE <= t.RAM_HI - SECTOR:
        out["after_page7"] = addr + n.MAILBOX_SIZE
    return out


def snapshot(tr: t.UsbTransport, addr: int) -> dict[str, str]:
    snap = {name: tr.read_sector(a).hex() for name, a in neighbours(addr).items()}
    for k in range(1, n.MAILBOX_PAGES):
        snap[f"page{k}"] = tr.read_sector(addr + k * SECTOR).hex()
    return snap


def heartbeat(page0: bytes) -> int:
    return struct.unpack_from("<I", page0, n.HDR_HEARTBEAT)[0]


def refused(tr: t.UsbTransport, address: int, data: bytes) -> str | None:
    """The helper's refusal text, or None if the write was accepted."""
    try:
        tr.write_page(address, data)
    except t.HelperRefused as e:
        return str(e)
    return None


def cmd_check(args) -> int:
    c = Checks()
    try:
        tr = open_helper(args.helper)
    except t.TransportError as e:
        print(f"FAIL  helper did not open the iPod: {e}")
        return 1
    c.ok(True, "helper opened the iPod (READY)")
    try:
        report = tr.read(t.BOOT_REPORT, t.BOOT_MAGIC_OFF + 4)
        c.ok(struct.unpack_from("<I", report, t.BOOT_MAGIC_OFF)[0] == t.BOOT_MAGIC,
             "boot report shows RTP2 at 0x2C")
        try:
            found = tr.find_mailbox()
        except t.DiscoveryError as e:
            found = None
            print(f"      discovery error: {e}")
        if not c.ok(found is not None, f"discovery found the app's NCMB entry: {found and tuple(hex(v) for v in found)}"):
            return 1
        addr, nonce = found
        page0 = tr.read(addr, SECTOR)
        code = n.mailbox_check(page0, nonce)
        c.ok(code == n.OK, f"mailbox_check on page 0 = {n.CODE_NAMES.get(code, code)}")
        caps_hb = []
        prev = heartbeat(page0)
        for _ in range(10):
            time.sleep(0.1)
            cur = heartbeat(tr.read(addr, SECTOR))
            caps_hb.append((cur - prev) & 0xFFFFFFFF)
            prev = cur
        c.ok(all(d > 0 for d in caps_hb),
             f"heartbeat moved in every 100 ms interval: deltas {caps_hb}")
        lat = []
        for _ in range(200):
            t0 = time.perf_counter()
            tr.read_sector(addr)
            lat.append((time.perf_counter() - t0) * 1000)
        lat.sort()
        print(f"INFO  page 0 read round trip, n=200: median {statistics.median(lat):.3f} ms, "
              f"p99 {lat[197]:.3f} ms, max {lat[-1]:.3f} ms; slower than 10 ms: "
              f"{sum(1 for x in lat if x > 10)}")

        before = snapshot(tr, addr)
        page1 = bytes.fromhex(before["page1"])
        # 7: bound (M resets the helper's liveness), no page 0 read since.
        tr.bind_mailbox(addr, nonce)
        why = refused(tr, addr + SECTOR, page1)
        c.ok(why is not None and "stale" in why,
             f"write right after bind refused as stale: {why}")
        # 8: wrong nonce, twice (the second must be the latch).
        tr.bind_mailbox(addr, nonce ^ 1)
        why1 = refused(tr, addr + SECTOR, page1)
        why2 = refused(tr, addr + SECTOR, page1)
        c.ok(why1 is not None and "nonce" in why1, f"write with wrong nonce refused: {why1}")
        c.ok(why2 is not None and "latched" in why2, f"next write refused by the latch: {why2}")
        after = snapshot(tr, addr)
        # The sector after page 7 is live OS heap and may change by itself
        # (seen on the device, 9 Dec): recorded, not a stop. The sector
        # before page 0 is 8 bytes of heap plus our own alignment padding.
        changed = sorted(k for k in before if before[k] != after[k] and k != "after_page7")
        c.ok(not changed, "pages 1-7 and the sector before page 0 unchanged across the "
             f"refusal checks{'' if not changed else ': CHANGED ' + ', '.join(changed)}")
        if "after_page7" in before:
            same = before["after_page7"] == after["after_page7"]
            print(f"INFO  sector after page 7 (OS heap, not a stop): "
                  f"{'unchanged' if same else 'changed by itself'}")
        if args.out:
            Path(args.out).write_text(json.dumps({
                "address": addr, "nonce": nonce, "when": time.time(),
                "neighbours": {k: after[k] for k in neighbours(addr)},
                "pages_sha256": {k: hashlib.sha256(bytes.fromhex(after[k])).hexdigest()
                                 for k in after if k.startswith("page")},
            }, indent=1) + "\n")
            print(f"INFO  snapshot written to {args.out}")
    except t.TransportError as e:
        c.ok(False, f"link error: {e}")
    finally:
        tr.close()
    print("preflight: all checks passed" if not c.failed else f"preflight: {c.failed} check(s) FAILED")
    return 0 if not c.failed else 1


def cmd_compare(args) -> int:
    c = Checks()
    snap = json.loads(Path(args.snapshot).read_text())
    addr = snap["address"]
    tr = open_helper(args.helper)
    try:
        for name, a in neighbours(addr).items():
            now = tr.read_sector(a).hex()
            same = now == snap["neighbours"].get(name)
            if name == "after_page7":     # live OS heap: recorded only
                print(f"INFO  {name} sector {a:#x} (OS heap, not a stop): "
                      f"{'unchanged' if same else 'changed'} since the snapshot")
            else:
                c.ok(same, f"{name} sector {a:#x} unchanged since the snapshot")
        p7 = tr.read_sector(addr + 7 * SECTOR)
        magic = struct.unpack_from("<I", p7, n.HOST_HDR_OFF - 7 * SECTOR)[0]
        print(f"INFO  page 7 host header magic {magic:#010x} "
              f"({'NCHS: the daemon wrote its header' if magic == n.HOST_MAGIC else 'not NCHS'})")
        code = n.mailbox_check(tr.read_sector(addr), snap["nonce"])
        print(f"INFO  page 0 now: {n.CODE_NAMES.get(code, code)} for nonce {snap['nonce']:#x}")
    except t.TransportError as e:
        c.ok(False, f"link error: {e}")
    finally:
        tr.close()
    print("compare: unchanged" if not c.failed else "compare: CHANGED (see above)")
    return 0 if not c.failed else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="ncmb_preflight.py")
    p.add_argument("--helper", help="helper binary (default build/ncmb_sg)")
    sub = p.add_subparsers(dest="cmd", required=True)
    ch = sub.add_parser("check")
    ch.add_argument("--out", help="write a snapshot of the neighbouring sectors here")
    co = sub.add_parser("compare")
    co.add_argument("snapshot")
    args = p.parse_args(argv)
    return cmd_check(args) if args.cmd == "check" else cmd_compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
