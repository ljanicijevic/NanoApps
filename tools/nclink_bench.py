#!/usr/bin/env python3
"""Measure the USB RAM link (C6/98 read/write) against the apps/nclink echo app.

The device side (apps/nclink) allocates a 512-byte-aligned two-page block,
fills page 0 (device-owned) with a magic, a random nonce and a heartbeat, and
publishes the address with hb_trace_log("NCLK", address, nonce). It copies the
counter the host writes into page 1 (host-owned) back into page 0.

This bench finds the block through the resident's trace ring (boot report
0x086c9b84 + 0x150, as `./start trace` does), confirms magic and nonce, and
before EVERY write re-reads page 0 and refuses on a mismatch (Mailbox.check).
It writes only page 1. After one refused write the mailbox stays refused.

    python3 tools/devlock.py -- python3 tools/nclink_bench.py --state ejected run --out R.json
    python3 tools/nclink_bench.py --state connected probe

Run every device command under tools/devlock.py. Unit tests (no device):
python3 -m unittest tools/test_nclink_bench.py
"""
import argparse
import json
import statistics
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECTOR = 512
RAM_LO, RAM_HI = 0x08000000, 0x0C000000   # 64 MiB SDRAM (sdk/hb_heap.c)

BOOT_REPORT = 0x086C9B84
BOOT_MAGIC_OFF, BOOT_MAGIC = 0x2C, 0x32505452
TRACE_PTR_OFF = 0x150
TRACE_MAGIC = 0x48425452          # 'HBTR'
TRACE_BYTES = 16 + 16 * 256

NCLK_MAGIC = 0x4B4C434E           # 'NCLK' as a little-endian word
NCLK_VERSION = 2
TAG_ALLOC = "NCLK"
TAG_FREE = "NCLKFREE"

# Page 0 (device-owned) word offsets, see apps/nclink/nclink.c.
P0 = struct.Struct("<12I")
P0_FIELDS = ("magic", "nonce", "version", "heartbeat", "echo_counter", "echo_sum",
             "heap_largest", "heap_free", "uptime_ms", "echo_count", "max_gap_ms",
             "torn")


class GuardError(RuntimeError):
    """A write was refused because page 0 no longer proves the block is ours."""


class LinkError(RuntimeError):
    pass


def sum32(data):
    return sum(struct.unpack("<128I", data)) & 0xFFFFFFFF


def parse_page0(data):
    return dict(zip(P0_FIELDS, P0.unpack_from(data, 0)))


# ---------------------------------------------------------------- transport ---
class HelperTransport:
    """Talks to tools/macos/nclink_sg (built into build/ on first use), which
    keeps the iPod's SCSI user client open for the whole run."""

    SRC = ROOT / "tools/macos/nclink_sg.c"
    BIN = ROOT / "build/nclink_sg"

    def __init__(self, dev="auto", binary=None):
        """`binary` overrides the helper (tests use a -DNCLINK_SG_TEST build)."""
        if binary is None:
            self.build()
        self.p = subprocess.Popen([str(binary or self.BIN), dev], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE)
        line = self.p.stdout.readline()
        if line.strip() != b"READY":
            self.p.kill()
            raise LinkError("nclink_sg did not open the iPod")

    @classmethod
    def build(cls):
        if cls.BIN.is_file() and cls.BIN.stat().st_mtime >= cls.SRC.stat().st_mtime:
            return
        cls.BIN.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["xcrun", "clang", "-O2", "-Wall", "-Wno-deprecated-declarations",
                        "-framework", "IOKit", "-framework", "CoreFoundation",
                        "-o", str(cls.BIN), str(cls.SRC)], check=True)

    def read(self, addr):
        """One 512-byte read. Returns (data, device_us)."""
        self.p.stdin.write(b"R %x\n" % addr)
        self.p.stdin.flush()
        head = self.p.stdout.readline().split()
        if not head or head[0] != b"OK":
            raise LinkError(f"read {addr:#x}: {b' '.join(head).decode()}")
        data = self.p.stdout.read(SECTOR)
        if len(data) != SECTOR:
            raise LinkError("short read")
        return data, int(head[1])

    def write(self, page0, nonce, data):
        """One 512-byte write to page0 + 512. The helper re-reads page 0 and
        refuses unless it holds the NCLink magic, version and this nonce.
        Returns (guard_us, write_us)."""
        assert len(data) == SECTOR
        self.p.stdin.write(b"W %x %x\n" % (page0, nonce) + data)
        self.p.stdin.flush()
        head = self.p.stdout.readline().split()
        if head and head[0] == b"REFUSED":
            raise GuardError("helper refused: " + b" ".join(head[1:]).decode())
        if not head or head[0] != b"OK":
            raise LinkError(f"write {page0 + SECTOR:#x}: {b' '.join(head).decode()}")
        return int(head[1]), int(head[2])

    def close(self):
        if self.p.poll() is None:
            try:
                self.p.stdin.write(b"Q\n")
                self.p.stdin.flush()
                self.p.wait(timeout=5)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.p.kill()
                self.p.wait()
        for f in (self.p.stdin, self.p.stdout):
            f.close()


# ----------------------------------------------------------------- mailbox ---
def read_span(tr, addr, size):
    base = addr & ~(SECTOR - 1)
    out = bytearray()
    a = base
    while a < addr + size:
        out += tr.read(a)[0]
        a += SECTOR
    return bytes(out[addr - base:addr - base + size])


def trace_entries(tr):
    """Return the resident's trace ring, oldest first, as (tag, v1, v2)."""
    report = tr.read(BOOT_REPORT & ~(SECTOR - 1))[0]
    off = BOOT_REPORT & (SECTOR - 1)
    report += tr.read((BOOT_REPORT & ~(SECTOR - 1)) + SECTOR)[0]
    if struct.unpack_from("<I", report, off + BOOT_MAGIC_OFF)[0] != BOOT_MAGIC:
        raise LinkError("no boot report")
    ring = struct.unpack_from("<I", report, off + TRACE_PTR_OFF)[0]
    if not 0x08D00000 <= ring < RAM_HI - TRACE_BYTES:
        raise LinkError(f"implausible trace ring pointer {ring:#x}")
    data = read_span(tr, ring, TRACE_BYTES)
    magic, idx, count, _ = struct.unpack_from("<IIII", data, 0)
    if magic != TRACE_MAGIC or idx >= 256:
        raise LinkError("trace ring header invalid")
    n = min(count, 256)
    out = []
    for k in range(n):
        s = (idx - n + k) % 256
        o = 16 + 16 * s
        tag = data[o:o + 8].rstrip(b" \0").decode("ascii", "replace")
        v1, v2 = struct.unpack_from("<II", data, o + 8)
        out.append((tag, v1, v2))
    return out


def find_published(entries):
    """Newest NCLK publication not followed by an NCLKFREE for the same block."""
    for i in range(len(entries) - 1, -1, -1):
        tag, v1, v2 = entries[i]
        if tag == TAG_ALLOC:
            if any(t == TAG_FREE and a == v1 for t, a, _ in entries[i + 1:]):
                return None
            return v1, v2
    return None


class NotLive(GuardError):
    """The heartbeat has not been seen to move yet. Refuses the write but does
    not latch: liveness is proven by a later check."""


class Mailbox:
    """Guarded view of one published block. check() runs before every write."""

    def __init__(self, tr, page0, nonce, stale_s=0.2, clock=time.monotonic,
                 sleep=time.sleep):
        if page0 % SECTOR or not RAM_LO <= page0 <= RAM_HI - 2 * SECTOR:
            raise LinkError(f"published address {page0:#x} is not a valid block")
        self.tr, self.page0, self.page1, self.nonce = tr, page0, page0 + SECTOR, nonce
        self.stale_s, self.clock, self.sleep = stale_s, clock, sleep
        self.refused = None           # latched reason once any check fails
        self.last_hb = None
        self.last_hb_change = None
        self.writes = 0

    @classmethod
    def discover(cls, tr, **kw):
        found = find_published(trace_entries(tr))
        if not found:
            raise LinkError("no live NCLK publication in the trace ring")
        mb = cls(tr, *found, **kw)
        mb.wait_live()                # magic, nonce, version and a moving heartbeat
        return mb

    def wait_live(self, tries=50, interval=0.01):
        """check() until the heartbeat has been seen to move (about 0.5 s)."""
        for _ in range(tries):
            try:
                return self.check()
            except NotLive:
                self.sleep(interval)
        return self.check()

    def read_page0(self):
        data, us = self.tr.read(self.page0)
        return parse_page0(data), data, us

    def check(self):
        """Re-read page 0. Raise GuardError (and latch it) unless magic,
        nonce and version match and the heartbeat moved within stale_s.
        Until a heartbeat change has been observed, raise NotLive."""
        if self.refused:
            raise GuardError("mailbox refused earlier: " + self.refused)
        try:
            p, _, _ = self.read_page0()
        except Exception as e:
            self.refused = f"page 0 read failed ({e})"
            raise GuardError(self.refused)
        now = self.clock()
        why = None
        if p["magic"] != NCLK_MAGIC:
            why = f"magic {p['magic']:#010x}"
        elif p["nonce"] != self.nonce:
            why = f"nonce {p['nonce']:#010x} != {self.nonce:#010x}"
        elif p["version"] != NCLK_VERSION:
            why = f"version {p['version']}"
        else:
            if self.last_hb is None:
                self.last_hb = p["heartbeat"]
            elif p["heartbeat"] != self.last_hb:
                self.last_hb, self.last_hb_change = p["heartbeat"], now
            if self.last_hb_change is None:
                raise NotLive(f"heartbeat not yet seen to move (at {p['heartbeat']})")
            if now - self.last_hb_change > self.stale_s:
                why = f"heartbeat stuck at {p['heartbeat']} for {now - self.last_hb_change:.2f} s"
        if why:
            self.refused = why
            raise GuardError(why)
        return p

    def write_page1(self, data):
        """The only write path: check page 0, then write page 1."""
        if len(data) != SECTOR:
            raise ValueError("page 1 writes are whole sectors")
        self.check()
        try:
            r = self.tr.write(self.page0, self.nonce, data)
        except Exception as e:
            # A refusal by the helper or a failed write: stop writing for good.
            self.refused = f"write failed or refused ({e})"
            raise
        self.writes += 1
        return r


def page1_payload(counter, fill=0):
    words = [counter] + [(fill + i * 0x9E3779B1) & 0xFFFFFFFF for i in range(1, 128)]
    return struct.pack("<128I", *words)


# ------------------------------------------------------------------- bench ---
def pct(xs):
    s = sorted(xs)
    if not s:
        return {}
    def q(p):
        return s[min(len(s) - 1, int(round(p * (len(s) - 1))))]
    return {"n": len(s), "median_ms": round(statistics.median(s), 3),
            "p95_ms": round(q(0.95), 3), "max_ms": round(s[-1], 3),
            "min_ms": round(s[0], 3)}


def bench_latency(mb, n):
    tr = mb.tr
    reads, reads_dev = [], []
    for _ in range(n):
        t = time.perf_counter()
        _, us = tr.read(mb.page0)
        reads.append((time.perf_counter() - t) * 1e3)
        reads_dev.append(us / 1e3)
    writes, writes_raw, echoes = [], [], []
    echo_ok = torn = 0
    p = mb.check()
    counter = p["echo_counter"] + 1
    for i in range(n):
        data = page1_payload(counter, fill=i)
        t = time.perf_counter()
        _, wus = mb.write_page1(data)          # page 0 check + guarded write
        t_w = time.perf_counter()
        writes.append((t_w - t) * 1e3)
        writes_raw.append(wus / 1e3)
        deadline = t_w + 2.0
        while time.perf_counter() < deadline:
            q = parse_page0(tr.read(mb.page0)[0])
            if q["echo_counter"] == counter:
                echoes.append((time.perf_counter() - t) * 1e3)
                echo_ok += 1
                if q["echo_sum"] != sum32(data):
                    torn += 1
                break
        counter += 1
    return {"read_roundtrip": pct(reads), "read_scsi_only": pct(reads_dev),
            "guarded_write_roundtrip": pct(writes), "write_scsi_only": pct(writes_raw),
            "echo_roundtrip": pct(echoes), "echo_ok": echo_ok, "echo_sum_mismatch": torn}


def bench_sustained(mb, seconds, direction):
    tr = mb.tr
    ops = 0
    t0 = time.perf_counter()
    end = t0 + seconds
    if direction == "read":
        while time.perf_counter() < end:
            tr.read(mb.page0)
            ops += 1
        dt = time.perf_counter() - t0
        return {"seconds": round(dt, 2), "reads": ops,
                "bytes_per_s": round(ops * SECTOR / dt)}
    p = mb.check()
    counter = p["echo_counter"] + 1
    last = None
    while time.perf_counter() < end:
        last = page1_payload(counter, fill=counter)
        mb.write_page1(last)
        counter += 1
        ops += 1
    dt = time.perf_counter() - t0
    time.sleep(0.5)
    q = mb.check()
    return {"seconds": round(dt, 2), "writes": ops,
            "payload_bytes_per_s": round(ops * SECTOR / dt),
            "note": "each write includes its page 0 guard read",
            "final_echo_matches": q["echo_counter"] == counter - 1 and q["echo_sum"] == sum32(last),
            "device_echo_count": q["echo_count"], "device_torn": q["torn"]}


def oneshot_read_latency(n):
    """Latency of the existing one-process-per-read path (peek_ejected)."""
    import tempfile
    sg = ROOT / "tools/macos/ipod_sg_raw"
    if not sg.is_file():
        return None
    xs = []
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "b"
        for _ in range(n):
            t = time.perf_counter()
            subprocess.run([str(sg), "-r", "512", "-o", str(out), "auto", "c6", "98", "02",
                            *(f"{b:02x}" for b in (BOOT_REPORT & ~(SECTOR - 1)).to_bytes(4, "big"))],
                           check=True)
            xs.append((time.perf_counter() - t) * 1e3)
    return pct(xs)


def observe(mb, seconds):
    """Heartbeat / frame rate / heap over a short window (reads only)."""
    a = parse_page0(mb.tr.read(mb.page0)[0])
    t = time.perf_counter()
    time.sleep(seconds)
    b = parse_page0(mb.tr.read(mb.page0)[0])
    dt = time.perf_counter() - t
    return {"heartbeat_per_s": round((b["heartbeat"] - a["heartbeat"]) / dt, 2),
            "device_uptime_ms_delta": b["uptime_ms"] - a["uptime_ms"],
            "heap_largest": b["heap_largest"], "heap_free": b["heap_free"],
            "max_gap_ms": b["max_gap_ms"], "page0": b}


def open_transport(state):
    if state == "ejected":
        return HelperTransport("auto")
    sys.path.insert(0, str(ROOT / "tools"))
    from macos_transport import devices
    found = devices()
    if len(found) != 1:
        raise LinkError(f"connected state needs one iPod disk, found {len(found)}")
    disk = "/dev/" + found[0][0]["DeviceIdentifier"]
    subprocess.run(["diskutil", "unmountDisk", disk], check=True, capture_output=True)
    return HelperTransport(disk)


def main(argv=None):
    ap = argparse.ArgumentParser(description="NCLink USB RAM link bench")
    ap.add_argument("--state", choices=("ejected", "connected"), default="ejected")
    ap.add_argument("--out")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("what", choices=("probe", "latency", "sustained", "run"))
    a = ap.parse_args(argv)
    res = {"state": a.state, "time": time.strftime("%Y-%m-%dT%H:%M:%S")}
    tr = open_transport(a.state)
    try:
        entries = trace_entries(tr)
        res["trace_tail"] = [f"{t} {v1:#010x} {v2:#010x}" for t, v1, v2 in entries[-12:]]
        found = find_published(entries)
        res["published"] = None if not found else {"address": hex(found[0]), "nonce": hex(found[1])}
        if not found:
            print(json.dumps(res, indent=1))
            return 3
        mb = Mailbox(tr, *found)
        try:
            mb.wait_live()
            res["guard"] = "ok"
        except GuardError as e:
            res["guard"] = f"refused: {e}"
        res["observe"] = observe(mb, 2.0)
        if a.what in ("latency", "run") and res["guard"] == "ok":
            res["latency"] = bench_latency(mb, a.n)
        if a.what in ("sustained", "run") and res["guard"] == "ok":
            res["sustained_read"] = bench_sustained(mb, a.seconds, "read")
            res["sustained_write"] = bench_sustained(mb, a.seconds, "write")
        if a.what == "probe" and res["guard"] != "ok":
            # Reads still work; measure them so the state is characterised.
            xs = []
            for _ in range(a.n):
                t = time.perf_counter(); tr.read(mb.page0); xs.append((time.perf_counter() - t) * 1e3)
            res["read_roundtrip"] = pct(xs)
        res["writes_done"] = mb.writes
        res["observe_end"] = observe(mb, 1.0)
    except GuardError as e:
        res["guard_error"] = str(e)
    finally:
        tr.close()
    if a.state == "ejected" and a.what in ("latency", "run"):
        res["oneshot_ipod_sg_raw_read"] = oneshot_read_latency(50)
    text = json.dumps(res, indent=1)
    print(text)
    if a.out:
        Path(a.out).write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
