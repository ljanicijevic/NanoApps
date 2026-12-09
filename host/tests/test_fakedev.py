"""Tests for host/nanoclaude/fakedev.py: the file-backed fake device, its
guard, and the simulated app driven by a host Session through HostWriter."""

import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from nanoclaude import ncproto as n
from nanoclaude.fakedev import (FILE_SIZE, HEAP_BASE, TRACE_RING, FakeDevice, FakeGuardError,
                                FileMemory, SimApp, install_resident, trace_log)
from nanoclaude.transport import parse_trace_ring

from tests.test_daemon_support import VirtualClock, build_ncproto


def setUpModule():
    build_ncproto()


class FakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-fakedev-test-")
        self.path = Path(self.tmp) / "fake.bin"
        self.clock = VirtualClock()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def device(self, **kw):
        dev = FakeDevice(self.path, clock=self.clock, sleep=self.clock.sleep, **kw)
        self.addCleanup(dev.close)
        return dev

    def attach(self, dev):
        """A host session on the fake, writing only through HostWriter."""
        addr, nonce = dev.find_mailbox()
        page0 = dev.read(addr, 512)
        self.assertEqual(n.mailbox_check(page0, nonce), n.OK)
        dev.bind_mailbox(addr, nonce)
        host = n.Session.host(page0, nonce, 0x5EED0001)
        writer = n.HostWriter(host, lambda: dev.read(addr, 512),
                              lambda off, block: dev.write_page(addr + off, block),
                              clock=self.clock, sleep=self.clock.sleep)
        writer.flush()
        return addr, host, writer

    def test_file_backed_layout(self):
        dev = self.device()
        self.assertEqual(os.path.getsize(self.path), FILE_SIZE)
        mem = FileMemory(self.path, create=False)
        self.addCleanup(mem.close)
        page0 = mem.read(dev.app.address, 512)
        self.assertEqual(page0, dev.app.session.page0)
        self.assertEqual(n.mailbox_check(page0, dev.app.nonce), n.OK)
        self.assertEqual(mem.read(0x0B000000, 16), bytes(16))   # unmapped reads as zero
        with self.assertRaises(FakeGuardError):
            mem.write(0x0B000000, b"x")

    def test_discovery_through_trace_ring(self):
        dev = self.device()
        self.assertEqual(dev.find_mailbox(), (dev.app.address, dev.app.nonce))
        for i in range(300):                  # wrap the 256-entry ring
            trace_log(dev.mem, "APPADD", i, 0)
        self.assertIsNone(dev.find_mailbox(), "publication scrolled out")
        addr, nonce = dev.app.launch()
        self.assertEqual(dev.find_mailbox(), (addr, nonce))
        entries = parse_trace_ring(dev.read(TRACE_RING, 16 + 16 * 256))
        self.assertEqual(len(entries), 256)
        self.assertEqual(entries[-1], ("NCMB", addr, nonce))

    def test_guard_raises_on_page0_and_outside(self):
        dev = self.device()
        addr, host, writer = self.attach(dev)
        block = bytes(512)
        for bad in (addr, addr - 512, addr + n.MAILBOX_SIZE, HEAP_BASE + 0x8000):
            with self.subTest(address=hex(bad)):
                with self.assertRaises(FakeGuardError):
                    dev.write_page(bad, block)
        with self.assertRaises(FakeGuardError):
            dev.write_page(addr + 512, b"short")
        with self.assertRaises(FakeGuardError):
            dev.write_page(addr + 513, block)
        self.assertEqual(len(dev.guard_fired), 6)

    def test_guard_requires_binding_to_current_mailbox(self):
        dev = self.device()
        addr = dev.app.address
        with self.assertRaises(FakeGuardError):
            dev.write_page(addr + 512, bytes(512))     # never bound
        dev.bind_mailbox(addr, dev.app.nonce)
        dev.app.exit(teardown=True)
        new, _ = dev.app.launch()
        with self.assertRaises(FakeGuardError):
            dev.write_page(addr + 512, bytes(512))     # old block, not current
        self.assertNotEqual(new, addr)

    def test_unsafe_writes_are_recorded(self):
        dev = self.device()
        addr, host, writer = self.attach(dev)
        self.assertEqual(dev.unsafe_writes, [])
        dev.bind_mailbox(addr, dev.app.nonce ^ 1)       # host bound to the wrong nonce
        dev.write_page(addr + 512, bytes(512))
        self.assertEqual(len(dev.unsafe_writes), 1)
        dev.bind_mailbox(addr, dev.app.nonce)
        dev.app.exit()
        self.clock.t += 1.0
        dev.write_page(addr + 512, bytes(512))
        self.assertEqual(len(dev.unsafe_writes), 2)

    def test_simulated_app_exchange(self):
        dev = self.device()
        addr, host, writer = self.attach(dev)

        def cycle():
            self.clock.sleep(0.02)
            code = host.host_poll(dev.read(addr, 512))
            frames, _ = host.recv_all() if code in (n.OK, n.NEW_PEER) else ([], code)
            return code, frames

        code, frames = cycle()
        while code == n.E_PENDING:
            code, frames = cycle()
        self.assertEqual(code, n.NEW_PEER)
        self.assertEqual([f.text for f in frames], ["fakedev/0.1"])
        host.send(n.Frame(n.T_HELLO, b"test-host"))
        host.send(n.Frame(n.T_DEBUG_INJECT, b"hi there", arg=n.INJECT_SEND))
        host.commit()
        writer.flush()
        prompt = []
        for _ in range(20):
            _, frames = cycle()
            prompt += frames
            if prompt:
                break
        self.assertEqual([(f.type, f.ref, f.text) for f in prompt], [(n.T_PROMPT, 1, "hi there")])
        host.send(n.Frame(n.T_TEXT_DELTA, "réponse".encode(), ref=1))
        host.send(n.Frame(n.T_END, ref=1, arg=n.END_OK))
        host.send(n.Frame(n.T_DEBUG_SCREENSHOT, ref=9))
        host.send(n.Frame(n.T_PING, b"p", ref=4))
        host.commit()
        writer.flush()
        replies = []
        for _ in range(20):
            _, frames = cycle()
            replies += frames
            if len(replies) >= 2:
                break
        self.assertEqual(dev.app.transcripts[1], "réponse")
        self.assertEqual(dev.app.ends, [(1, n.END_OK)])
        self.assertEqual(dev.app.screenshots, [9])
        self.assertEqual([(f.type, f.flags, f.ref) for f in replies],
                         [(n.T_DEBUG_SCREENSHOT, n.F_REPLY, 9), (n.T_PING, n.F_REPLY, 4)])
        self.assertEqual(dev.guard_fired, [])
        self.assertEqual(dev.unsafe_writes, [])

    def test_long_prompt_fragments_and_cancel(self):
        dev = self.device()
        app = dev.app
        addr, host, writer = self.attach(dev)
        app.prompt("ö" * 400)
        got = []
        hello = False
        for _ in range(100):
            self.clock.sleep(0.02)
            code = host.host_poll(dev.read(addr, 512))
            frames, _ = host.recv_all()
            if code == n.NEW_PEER or (frames and frames[0].type == n.T_HELLO and not hello):
                hello = True
                host.send(n.Frame(n.T_HELLO, b"h"))
            got += [f for f in frames if f.type == n.T_PROMPT]
            host.commit()
            writer.flush()
            if got and not got[-1].flags & n.F_MORE:
                break
        self.assertEqual([f.flags for f in got], [n.F_MORE, n.F_MORE, n.F_MORE, 0])
        self.assertEqual(b"".join(f.payload for f in got).decode(), "ö" * 400)
        self.assertEqual(app.cancel(), 1)
        self.assertIsNone(app.cancel())

    def test_frame_loop_stops_on_exit(self):
        dev = self.device()
        hb = struct.unpack_from("<I", dev.read(dev.app.address, 512), n.HDR_HEARTBEAT)[0]
        self.clock.sleep(0.1)
        dev.read(dev.app.address, 512)
        hb2 = struct.unpack_from("<I", dev.read(dev.app.address, 512), n.HDR_HEARTBEAT)[0]
        self.assertGreater(hb2, hb)
        dev.app.exit()
        self.clock.sleep(1.0)
        hb3 = struct.unpack_from("<I", dev.read(dev.app.address, 512), n.HDR_HEARTBEAT)[0]
        self.assertEqual(hb3, hb2)

    def test_sim_app_over_any_memory(self):
        class Mem(dict):
            def read(self, a, size):
                return bytes(self.get(a + i, 0) for i in range(size))

            def write(self, a, data):
                for i, b in enumerate(data):
                    self[a + i] = b
        mem = Mem()
        install_resident(mem)
        app = SimApp(mem, clock=self.clock)
        addr, nonce = app.launch()
        self.assertEqual(n.mailbox_check(mem.read(addr, 512), nonce), n.OK)


if __name__ == "__main__":
    unittest.main()
