"""Shared harness for the daemon tests (fake device, virtual clock, scripted
backend), plus a few checks of the harness itself.

Nothing here opens a device, the network or `claude`: the device is
nanoclaude.fakedev over a temporary file, and the backends are scripted.
"""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from nanoclaude import ncproto as n
from nanoclaude.daemon import Daemon
from nanoclaude.fakedev import FakeDevice

REPO = Path(__file__).resolve().parents[2]


def build_ncproto():
    if os.environ.get("NCPROTO_LIB"):
        return
    make = shutil.which("make")
    if make is None:
        raise RuntimeError("make not found; build lib/ncproto first")
    subprocess.run([make, "-s", "-C", str(REPO / "lib" / "ncproto"), "shared"], check=True)
    n.load()


def setUpModule():
    build_ncproto()


# ---- every host write must come from HostWriter.flush() ---------------------

_flush_depth = threading.local()


def _install_flush_tracker():
    if getattr(n.HostWriter.flush, "_tracked", False):
        return
    original = n.HostWriter.flush

    def flush(self):
        _flush_depth.n = getattr(_flush_depth, "n", 0) + 1
        try:
            return original(self)
        finally:
            _flush_depth.n -= 1
    flush._tracked = True
    n.HostWriter.flush = flush


_install_flush_tracker()


def in_flush() -> bool:
    return getattr(_flush_depth, "n", 0) > 0


class VirtualClock:
    """Monotonic clock for tests: sleep() advances it at once."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, s)
        time.sleep(0)                  # let backend threads run


class CheckedFakeDevice(FakeDevice):
    """FakeDevice that also logs every transport operation and records any
    write made outside HostWriter.flush()."""

    def __init__(self, *a, **kw):
        self.ops = []
        self.outside_flush = []
        self.fail_reads_after = None
        super().__init__(*a, **kw)

    def read_sector(self, address):
        if self.fail_reads_after is not None and self.reads >= self.fail_reads_after:
            from nanoclaude.transport import TransportError
            raise TransportError("simulated USB disconnect")
        data = super().read_sector(address)
        self.ops.append(("r", address, self._passes_guard(address, data)))
        return data

    def _passes_guard(self, address, data):
        """Would this read let a host write go ahead? It must be the bound
        mailbox's page 0, show the bound session (magic, version, pages,
        nonce), and the app must have committed a frame within the write
        window (plus this link's latency) of the read."""
        if self.bound is None or address != self.bound[0]:
            return False
        if n.write_ok(data, self.bound[1])[0] != n.OK:
            return False
        last = self.app.last_frame_t
        return last is not None and self.clock() - last <= n.WRITE_LIVE_MS / 1000 + self.latency

    def write_page(self, address, data):
        if not in_flush():
            self.outside_flush.append(address)
        super().write_page(address, data)
        self.ops.append(("w", address, None))


class ScriptedBackend:
    """Backend stand-in. ``replies`` are returned in turn (a str, or an
    Exception instance to raise). ``chunk`` sets the chunk size. With
    ``block_after`` set, stream() yields that many chunks and then waits
    until cancel()."""

    def __init__(self, replies=None, chunk=7, block_after=None, clock=None, pace=0.0):
        self.replies = list(replies or [])
        self.chunk = chunk
        self.block_after = block_after
        self.clock = clock            # with pace: one chunk per ``pace`` virtual seconds
        self.pace = pace
        self.prompts = []
        self.cancels = 0
        self.resets = 0
        self.history = []
        self.cancelled = threading.Event()
        self.blocked = threading.Event()
        self.finished = threading.Event()

    def stream(self, prompt):
        self.cancelled.clear()
        self.finished.clear()
        self.prompts.append(prompt)
        self.history.append(prompt)
        reply = self.replies.pop(0) if self.replies else f"echo {len(self.history)}: {prompt}"
        try:
            if isinstance(reply, Exception):
                raise reply
            for i in range(0, len(reply), self.chunk):
                if self.cancelled.is_set():
                    return
                if self.block_after is not None and i // self.chunk >= self.block_after:
                    self.blocked.set()
                    self.cancelled.wait(10)
                    return
                yield reply[i:i + self.chunk]
                if self.pace:
                    due = self.clock() + self.pace
                    while self.clock() < due and not self.cancelled.is_set():
                        time.sleep(0.0001)
        finally:
            self.finished.set()

    def cancel(self):
        self.cancels += 1
        self.cancelled.set()

    def reset(self):
        self.resets += 1
        self.history = []


class CaptureLog:
    """FrameLog stand-in that keeps records in memory."""

    def __init__(self):
        self.records = []

    def frame(self, direction, f, code=n.OK, epoch=None):
        self.records.append(("frame", direction, n.Frame(f.type, bytes(f.payload), f.flags,
                                                          f.ref, f.arg, f.seq), code))

    def event(self, event, **kw):
        self.records.append(("event", event, kw))

    def sent(self, frame_type=None):
        return [r[2] for r in self.records if r[0] == "frame" and r[1] == "tx"
                and (frame_type is None or r[2].type == frame_type)]

    def events(self, name):
        return [r[2] for r in self.records if r[0] == "event" and r[1] == name]


class Rig:
    """A daemon, a checked fake device and a backend on one virtual clock."""

    def __init__(self, tmpdir, backend=None, latency=0.0, caps=None, daemon_kw=None,
                 launch=True):
        self.clock = VirtualClock()
        kw = {} if caps is None else {"caps": caps}
        self.dev = CheckedFakeDevice(Path(tmpdir) / "fake.bin", clock=self.clock,
                                     sleep=self.clock.sleep, latency=latency,
                                     launch=launch, **kw)
        self.app = self.dev.app
        if callable(backend) and not hasattr(backend, "stream"):
            backend = backend(self.clock)
        self.backend = backend or ScriptedBackend()
        self.epochs = []

        def randbits(k):
            import secrets
            e = secrets.randbits(k)
            self.epochs.append(e)
            return e
        self.log = CaptureLog()
        self.daemon = Daemon(self.dev, self.backend, clock=self.clock, sleep=self.clock.sleep,
                             randbits=randbits, log=self.log, **(daemon_kw or {}))

    def step(self):
        interval = self.daemon.step()
        self.clock.sleep(interval)
        return interval

    def run_until(self, cond, max_s=30.0, what="condition"):
        end = self.clock.t + max_s
        while not cond():
            if self.clock.t > end:
                raise AssertionError(f"timed out waiting for {what} "
                                     f"(state {self.daemon.state}, ends {self.app.ends})")
            self.step()

    def run_until_real(self, cond, real_s=10.0, what="condition"):
        """For conditions that need real time to pass (backend threads)."""
        end = time.monotonic() + real_s
        while not cond():
            if time.monotonic() > end:
                raise AssertionError(f"timed out (real time) waiting for {what}")
            self.step()
            time.sleep(0.002)

    def run_for(self, seconds):
        end = self.clock.t + seconds
        while self.clock.t < end:
            self.step()

    def handshake(self):
        self.run_until(lambda: self.daemon.state == "active" and self.daemon.peer_hello
                       and self.app.peer_hello, what="handshake")

    def exchange(self, text, max_s=30.0):
        before = len(self.app.ends)
        self.app.prompt(text)
        self.run_until(lambda: len(self.app.ends) > before, max_s, what=f"END for {text!r}")
        return self.app.ends[-1]

    def writes_since(self, mark):
        return self.dev.writes[mark:]

    def assert_clean(self, tc):
        tc.assertEqual(self.dev.guard_fired, [], "the fake device's guard fired")
        tc.assertEqual(self.dev.unsafe_writes, [], "a write landed outside a live session")
        tc.assertEqual(self.dev.outside_flush, [], "a write bypassed HostWriter.flush()")
        # Every write is immediately preceded by a read of that mailbox's
        # page 0 that passed the guard: right session, app proven alive.
        for i, (kind, addr, _) in enumerate(self.dev.ops):
            if kind == "w":
                tc.assertGreater(i, 0)
                page0 = addr - addr % n.MAILBOX_SIZE
                tc.assertEqual(self.dev.ops[i - 1], ("r", page0, True),
                               f"write {i} at {addr:#x} not preceded by a passing page 0 read")

    def close(self):
        self.daemon.runner.cancel()
        self.dev.close()


class RigTestCase(unittest.TestCase):
    """Creates rigs in a temporary directory and checks each one is clean."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-daemon-test-")
        self.rigs = []

    def tearDown(self):
        try:
            for rig in self.rigs:
                rig.assert_clean(self)
        finally:
            for rig in self.rigs:
                rig.close()
            shutil.rmtree(self.tmp, ignore_errors=True)

    def rig(self, **kw):
        sub = Path(self.tmp) / f"rig{len(self.rigs)}"
        sub.mkdir()
        r = Rig(sub, **kw)
        self.rigs.append(r)
        return r


class HarnessTest(RigTestCase):
    def test_virtual_clock_and_handshake(self):
        rig = self.rig()
        rig.handshake()
        self.assertEqual(rig.app.sessions, 1)
        self.assertEqual(rig.daemon.stats["attaches"], 1)
        self.assertGreater(len(rig.dev.writes), 0)

    def test_tracker_sees_writes_outside_flush(self):
        rig = self.rig()
        rig.handshake()
        addr = rig.app.address + n.HOST_AREA_OFF
        rig.dev.write_page(addr, rig.dev.mem.read(addr, n.PAGE_SIZE))
        self.assertEqual(rig.dev.outside_flush, [addr])
        rig.dev.outside_flush.clear()
        rig.dev.ops.clear()


if __name__ == "__main__":
    unittest.main()
