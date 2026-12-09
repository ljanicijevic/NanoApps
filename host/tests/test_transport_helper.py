"""Device-free tests for tools/macos/ncmb_sg.c (the native USB helper) and for
UsbTransport speaking to it, up to a full daemon exchange.

The helper is compiled with -DNCMB_SG_TEST, which replaces IOKit with a
sparse simulated RAM (sectors seeded with `S`; a write to an unseeded sector
aborts) and adds `T <ms>` to move the helper's clock. No iPod is opened:
UsbTransport is always given the test binary.
"""

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from nanoclaude import ncproto as n
from nanoclaude import transport as t
from nanoclaude.daemon import EXIT_OK, Daemon
from nanoclaude.fakedev import SimApp, install_resident

from tests.test_daemon_support import REPO, ScriptedBackend, build_ncproto

SRC = REPO / "tools" / "macos" / "ncmb_sg.c"
CC = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
PAGE0 = 0x0A5CB400
NONCE = 0x67B41602
_bin = None
_tmp = None


def setUpModule():
    global _bin, _tmp
    build_ncproto()
    if CC is None:
        return
    _tmp = tempfile.mkdtemp(prefix="ncmb-sg-test-")
    _bin = os.path.join(_tmp, "ncmb_sg_test")
    base = [CC, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror",
            "-DNCMB_SG_TEST", "-o", _bin, str(SRC)]
    san = ["-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"]
    if subprocess.run(base[:1] + san + base[1:], capture_output=True).returncode:
        subprocess.run(base, check=True)           # no sanitizer runtime here


def tearDownModule():
    if _tmp:
        shutil.rmtree(_tmp, ignore_errors=True)


def header(magic=n.DEV_MAGIC, version=1, pages=8, nonce=NONCE, hb=0):
    return struct.pack("<IHHII", magic, version, pages, nonce, hb).ljust(512, b"\0")


class Helper:
    """Interactive session with the test build."""

    def __init__(self):
        env = dict(os.environ, NCMB_SG_TRACE="1")
        self.err = tempfile.TemporaryFile()
        self.p = subprocess.Popen([_bin, "auto"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self.err, env=env)
        assert self.p.stdout.readline() == b"READY\n"

    def cmd(self, line, data=b""):
        self.p.stdin.write(line.encode() + b"\n" + data)
        self.p.stdin.flush()
        reply = self.p.stdout.readline().decode().strip()
        if line.startswith("R") and reply == "OK":
            return reply, self.p.stdout.read(512)
        return reply

    def seed(self, addr, data):
        assert self.cmd(f"S {addr:x}", data) == "OK"

    def advance(self, ms):
        assert self.cmd(f"T {ms:x}") == "OK"

    def mailbox(self, hb=1):
        self.seed(PAGE0, header(hb=hb))
        for k in range(1, 8):
            self.seed(PAGE0 + 512 * k, bytes(512))
        return self.cmd(f"M {PAGE0:x} {NONCE:x}")

    def make_live(self, hb=1):
        self.seed(PAGE0, header(hb=hb))
        self.cmd(f"R {PAGE0:x}")
        self.seed(PAGE0, header(hb=hb + 1))
        self.cmd(f"R {PAGE0:x}")

    def finish(self):
        """Close stdin; returns (exit code, list of written addresses, stderr)."""
        try:
            self.p.stdin.close()
        except BrokenPipeError:
            pass
        rc = self.p.wait(timeout=10)
        self.p.stdout.close()
        self.err.seek(0)
        err = self.err.read().decode()
        self.err.close()
        writes = [int(l.split()[1], 16) for l in err.splitlines() if l.startswith("WRITE ")]
        return rc, writes, err


@unittest.skipUnless(CC, "no C compiler")
class HelperGuardTest(unittest.TestCase):
    def setUp(self):
        self.h = Helper()

    def finish(self, rc=0):
        code, writes, err = self.h.finish()
        self.assertNotIn("Sanitizer", err)
        self.assertEqual(code, rc)
        return writes

    def test_live_write_lands_in_host_page_only(self):
        h = self.h
        self.assertEqual(h.mailbox(), "OK")
        h.make_live()
        data = bytes(range(256)) * 2
        self.assertEqual(h.cmd("W 3", data), "OK")
        self.assertEqual(h.cmd(f"R {PAGE0 + 3 * 512:x}"), ("OK", data))
        self.assertEqual(h.cmd("W 7", data), "OK")
        self.assertEqual(h.cmd("Q"), "")
        self.assertEqual(self.finish(), [PAGE0 + 3 * 512, PAGE0 + 7 * 512])

    def test_no_heartbeat_change_refuses(self):
        h = self.h
        h.mailbox()
        h.cmd(f"R {PAGE0:x}")
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        self.assertEqual(self.finish(), [])

    def test_change_between_reads_too_far_apart_does_not_count(self):
        h = self.h
        h.mailbox()
        h.cmd(f"R {PAGE0:x}")
        h.advance(300)
        h.seed(PAGE0, header(hb=2))
        h.cmd(f"R {PAGE0:x}")
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        self.assertEqual(self.finish(), [])

    def test_liveness_expires(self):
        h = self.h
        h.mailbox()
        h.make_live()
        self.assertEqual(h.cmd("W 1", bytes(512)), "OK")
        h.advance(250)                    # app stopped: heartbeat frozen
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        h.make_live(hb=10)                # frames again: writes resume
        self.assertEqual(h.cmd("W 1", bytes(512)), "OK")
        self.assertEqual(self.finish(), [PAGE0 + 512, PAGE0 + 512])

    def test_change_is_dated_at_the_earlier_read(self):
        """Review round 1, finding 5: a change seen between reads 150 ms
        apart dates from the earlier read, so 100 ms later it is 250 ms old."""
        h = self.h
        h.mailbox()
        h.cmd(f"R {PAGE0:x}")
        h.advance(150)
        h.seed(PAGE0, header(hb=2))
        h.cmd(f"R {PAGE0:x}")
        h.advance(100)
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        self.assertEqual(self.finish(), [])

    def test_stalled_earlier_read_proves_nothing(self):
        """Review round 1, finding 2: the earlier read was issued 300 ms
        before the later one completed. Dating by completion would make the
        change look fresh; dating by issue time does not count it at all."""
        h = self.h
        h.mailbox()
        self.assertEqual(h.cmd("D 12c"), "OK")          # next read takes 300 ms
        h.cmd(f"R {PAGE0:x}")
        h.seed(PAGE0, header(hb=2))
        h.cmd(f"R {PAGE0:x}")
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        self.assertEqual(self.finish(), [])

    def test_stalled_later_read_proves_nothing(self):
        h = self.h
        h.mailbox()
        h.cmd(f"R {PAGE0:x}")
        h.seed(PAGE0, header(hb=2))
        h.cmd("D 12c")
        h.cmd(f"R {PAGE0:x}")
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        self.assertEqual(self.finish(), [])

    def test_stalled_guard_read_refuses(self):
        h = self.h
        h.mailbox()
        h.make_live()
        h.cmd("D fa")                                   # the guard read takes 250 ms
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED stale heartbeat")
        h.make_live(hb=7)
        h.cmd("D 32")                                   # 50 ms: still inside the window
        self.assertEqual(h.cmd("W 1", bytes(512)), "OK")
        self.assertEqual(self.finish(), [PAGE0 + 512])

    def test_slow_reads_count_only_within_the_window(self):
        """Rule: a change counts if done(B) - issue(A) <= 200 ms."""
        for read_ms, expect in ((80, "OK"), (120, "REFUSED stale heartbeat")):
            with self.subTest(read_ms=read_ms):
                h = Helper()
                h.mailbox()
                h.cmd(f"D {read_ms:x}")
                h.cmd(f"R {PAGE0:x}")
                h.seed(PAGE0, header(hb=2))
                h.cmd(f"D {read_ms:x}")
                h.cmd(f"R {PAGE0:x}")          # done(B) - issue(A) = 2 * read_ms
                self.assertEqual(h.cmd("W 1", bytes(512)), expect)
                rc, writes, _ = h.finish()
                self.assertEqual(rc, 0)
                self.assertEqual(len(writes), 1 if expect == "OK" else 0)
        self.finish()

    def test_session_checks_latch(self):
        cases = {
            "magic": header(magic=0),
            "version": header(version=2),
            "pages": header(pages=7),
            "nonce": header(nonce=NONCE ^ 1),
        }
        for what, bad in cases.items():
            with self.subTest(what=what):
                h = Helper()
                h.mailbox()
                h.make_live()
                h.seed(PAGE0, bad)
                kind = "version" if what == "pages" else what
                self.assertTrue(h.cmd("W 2", bytes(512)).startswith(f"REFUSED {kind}"))
                h.make_live(hb=5)         # the right header is back...
                self.assertEqual(h.cmd("W 2", bytes(512)), f"REFUSED latched {kind}")
                self.assertEqual(h.cmd(f"M {PAGE0:x} {NONCE:x}"), "OK")   # ...rebinding resets
                h.make_live(hb=9)
                self.assertEqual(h.cmd("W 2", bytes(512)), "OK")
                rc, writes, _ = h.finish()
                self.assertEqual((rc, writes), (0, [PAGE0 + 1024]))
        self.finish()

    def test_bad_page0_seen_by_read_latches(self):
        h = self.h
        h.mailbox()
        h.make_live()
        h.seed(PAGE0, header(magic=0))
        h.cmd(f"R {PAGE0:x}")
        h.make_live(hb=3)
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED latched magic")
        self.assertEqual(self.finish(), [])

    def test_address_refusals(self):
        h = self.h
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED unbound")
        self.assertEqual(h.cmd(f"M {PAGE0 + 4:x} {NONCE:x}"), "REFUSED address")
        self.assertEqual(h.cmd("W 1", bytes(512)), "REFUSED unbound")
        self.assertEqual(h.cmd(f"M {PAGE0:x} 0"), "REFUSED nonce")
        self.assertEqual(h.cmd("M bffff200 1"), "REFUSED address")   # mailbox past SDRAM
        self.assertEqual(h.cmd("M 7fffe00 1"), "REFUSED address")
        h.mailbox()
        h.make_live()
        self.assertEqual(h.cmd("W 0", bytes(512)), "REFUSED page")     # page 0 is the device's
        self.assertEqual(h.cmd("W 8", bytes(512)), "REFUSED page")
        self.assertEqual(h.cmd("W ffffffff", bytes(512)), "REFUSED page")
        self.assertEqual(h.cmd("R 1"), "ERR range")
        self.assertEqual(self.finish(), [])

    def test_refused_write_data_is_never_parsed(self):
        h = self.h
        evil = (b"M %x %x\nW 1\n" % (PAGE0, NONCE)).ljust(512, b"\n")
        self.assertEqual(h.cmd("W 1", evil), "REFUSED unbound")
        self.assertEqual(h.cmd(f"R {PAGE0:x}")[0], "OK")
        self.assertEqual(self.finish(), [])

    def test_malformed_lines_end_the_helper(self):
        for line in ("W 1 2", "W", "W 0x1", "R", "R 1 2", "M 1", "X", "Q 1", "W 123456789"):
            with self.subTest(line=line):
                h = Helper()
                h.p.stdin.write(line.encode() + b"\n")
                h.p.stdin.flush()
                self.assertTrue(h.p.stdout.readline().startswith(b"ERR"))
                rc, writes, _ = h.finish()
                self.assertEqual((rc, writes), (3, []))
        h = Helper()
        h.p.stdin.write(b"R " + b"0" * 300 + b"\n")      # over-long line
        h.p.stdin.flush()
        self.assertTrue(h.p.stdout.readline().startswith(b"ERR"))
        self.assertEqual(h.finish()[0], 3)
        self.h.cmd("Q")
        self.finish()


# ---- UsbTransport over the test build ------------------------------------------

class HelperMemory:
    """Device-side access to the helper's simulated RAM (the app's own
    stores), through the test-only `S` command on the same pipe."""

    def __init__(self, tr):
        self.tr = tr

    def _sector(self, a):
        return t.UsbTransport.read_sector(self.tr, a)

    def read(self, addr, size):
        out = bytearray()
        base = addr - addr % 512
        a = base
        while a < addr + size:
            out += self._sector(a)
            a += 512
        return bytes(out[addr - base:addr - base + size])

    def write(self, addr, data):
        a = addr
        end = addr + len(data)
        while a < end:
            base = a - a % 512
            chunk = min(base + 512, end) - a
            if chunk == 512:
                sector = bytes(data[a - addr:a - addr + 512])
            else:
                cur = bytearray(self._sector(base))
                cur[a - base:a - base + chunk] = data[a - addr:a - addr + chunk]
                sector = bytes(cur)
            assert self.tr._command(b"S %x\n" % base, sector) == [b"OK"]
            a += chunk


class SimUsb(t.UsbTransport):
    """UsbTransport whose simulated app runs a frame when due, before each
    host call (the device runs concurrently on real hardware)."""

    app = None

    def read_sector(self, address):
        if self.app:
            self.app.tick()
        return super().read_sector(address)

    def write_page(self, address, data):
        if self.app:
            self.app.tick()
        self.host_writes.append(address)
        super().write_page(address, data)


@unittest.skipUnless(CC, "no C compiler")
class UsbTransportTest(unittest.TestCase):
    def transport(self):
        tr = SimUsb(binary=_bin)
        tr.host_writes = []
        self.addCleanup(tr.close)
        return tr

    def device(self, tr):
        mem = HelperMemory(tr)
        install_resident(mem)
        app = SimApp(mem)
        addr, nonce = app.launch()
        tr.app = app
        return app

    def test_off_macos_constructor_refuses(self):
        if sys.platform == "darwin":
            self.skipTest("on macOS the default constructor would build and open the real helper")
        with self.assertRaises(t.TransportError):
            t.UsbTransport()

    def test_read_and_discovery(self):
        tr = self.transport()
        app = self.device(tr)
        self.assertEqual(tr.find_mailbox(), (app.address, app.nonce))
        page0 = tr.read(app.address, 512)
        self.assertEqual(n.mailbox_check(page0, app.nonce), n.OK)

    def test_write_refusals_map_to_codes(self):
        tr = self.transport()
        app = self.device(tr)
        with self.assertRaises(t.HelperRefused) as cm:
            tr.write_page(app.address + 512, bytes(512))
        self.assertEqual(cm.exception.code, n.E_ARG)                  # not bound
        tr.bind_mailbox(app.address, app.nonce)
        for bad in (app.address, app.address + 4096, app.address + 600):
            with self.assertRaises(t.HelperRefused):
                tr.write_page(bad, bytes(512))
        with self.assertRaises(ValueError):
            tr.write_page(app.address + 512, b"x")
        app.running = False                                           # heartbeat frozen
        tr.read(app.address, 512)
        with self.assertRaises(t.HelperRefused) as cm:
            tr.write_page(app.address + 512, bytes(512))
        self.assertIsNone(cm.exception.code)                          # transient
        tr.bind_mailbox(app.address, app.nonce ^ 1)
        with self.assertRaises(t.HelperRefused) as cm:
            tr.write_page(app.address + 512, bytes(512))
        self.assertEqual(cm.exception.code, n.E_NONCE)               # permanent
        with self.assertRaises(t.HelperRefused):
            tr.bind_mailbox(app.address + 1, app.nonce)
        self.assertIsNone(tr.bound)

    def test_lost_helper_never_reconnects(self):
        tr = self.transport()
        self.device(tr)
        tr.p.kill()
        tr.p.wait()
        with self.assertRaises(t.TransportError):
            tr.read(t.BOOT_REPORT, 16)
        with self.assertRaises(t.TransportError):
            tr.read(t.BOOT_REPORT, 16)
        self.assertTrue(tr.dead)

    def test_daemon_exchange_through_helper(self):
        tr = self.transport()
        app = self.device(tr)
        backend = ScriptedBackend(["Hello through the guarded helper. " * 150], chunk=40)
        d = Daemon(tr, backend, inject="hi", exit_after_end=True)
        self.assertEqual(d.run(timeout=60), EXIT_OK)
        # END is in device memory; the app shows it on its next frames.
        for _ in range(100):
            if app.ends:
                break
            time.sleep(0.01)
            app.tick()
        self.assertEqual(app.transcripts[1], "Hello through the guarded helper. " * 150)
        self.assertEqual(app.end_statuses, [n.END_OK])
        self.assertGreater(d.stats["ring_full"], 0)
        self.assertTrue(tr.host_writes)
        for a in tr.host_writes:
            self.assertTrue(app.address + 512 <= a < app.address + 4096)

        # A bypass of HostWriter still meets the helper's own guard.
        app.exit()                                    # frame loop stops
        time.sleep(0.3)
        tr.read(app.address, 512)
        with self.assertRaises(t.HelperRefused) as cm:
            t.UsbTransport.write_page(tr, app.address + 512, bytes(512))
        self.assertIsNone(cm.exception.code)
        app.running = True
        app.launch(address=app.address, publish=False)   # same block, new nonce
        for _ in range(3):
            app.tick()
            tr.read(app.address, 512)
            time.sleep(0.01)
        with self.assertRaises(t.HelperRefused) as cm:
            t.UsbTransport.write_page(tr, app.address + 512, bytes(512))
        self.assertEqual(cm.exception.code, n.E_NONCE)


if __name__ == "__main__":
    unittest.main()
