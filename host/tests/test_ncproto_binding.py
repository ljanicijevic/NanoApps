"""Tests for host/nanoclaude/ncproto.py, the ctypes binding over lib/ncproto.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host

The shared library is built with `make -C lib/ncproto shared` before the
tests load it (skipped when NCPROTO_LIB points at a prebuilt library).
"""

import ctypes
import os
import re
import shutil
import subprocess
import unittest
import zlib
from pathlib import Path

from nanoclaude import ncproto as n

REPO = Path(__file__).resolve().parents[2]
HEADER = REPO / "lib" / "ncproto" / "ncproto.h"
DOC = REPO / "docs" / "protocol.md"
NONCE = 0x12345678


def setUpModule():
    if os.environ.get("NCPROTO_LIB"):
        return
    make = shutil.which("make")
    if make is None:
        raise RuntimeError("make not found; build lib/ncproto first")
    subprocess.run([make, "-s", "-C", str(REPO / "lib" / "ncproto"), "shared"], check=True)
    n.load()


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Link:
    """Plays the USB link between a device Session and a host Session.

    Every host write goes through HostWriter. The device "renders a frame"
    (commits, so its heartbeat moves) every 8 ms of fake time while alive.
    """

    def __init__(self, dev_caps=n.CAP_DEBUG_INJECT | n.CAP_DEBUG_SCREENSHOT, epoch=0x5EED0001):
        self.clock = FakeClock()
        self.alive = True
        self.next_frame = self.clock.t
        self.dev = n.Session.device(NONCE, dev_caps)
        self.write_log = []
        self.read_log = []
        self.attach(epoch)

    def attach(self, epoch):
        self.host = n.Session.host(self.dev.page0, NONCE, epoch, clock=self.clock)
        self.writer = n.HostWriter(self.host, self.read_page0, self.write_sector,
                                   clock=self.clock, sleep=self.clock.sleep)
        self.h2d_write()

    def read_page0(self):
        self.clock.t += 0.0002                     # a read takes 0.2 ms
        if self.alive and self.clock.t >= self.next_frame:
            self.dev.commit()
            self.next_frame = self.clock.t + 0.008
        self.read_log.append(len(self.write_log))
        return self.dev.page0

    def write_sector(self, offset, block):
        self.clock.t += 0.0002
        self.dev.write_sector(offset, block)
        self.write_log.append(offset)

    def h2d_write(self):
        """The host writes its dirty sectors, each after a guarded read."""
        self.writer.flush()

    def dev_cycle(self):
        r = self.dev.dev_poll()
        frames, last = self.dev.recv_all()
        return r, frames, last

    def host_cycle(self):
        r = self.host.host_poll(self.dev.page0)
        frames, last = self.host.recv_all()
        return r, frames, last

    def host_commit_write(self):
        self.host.commit()
        self.h2d_write()

    def handshake(self):
        r, _, _ = self.dev_cycle()
        assert r == n.NEW_PEER, r
        self.dev.send(n.Frame(n.T_HELLO, b"ipod"))
        self.dev.commit()
        r, frames, _ = self.host_cycle()
        assert r == n.NEW_PEER, r
        assert [f.type for f in frames] == [n.T_HELLO]
        self.host.send(n.Frame(n.T_HELLO, b"nanoclaude"))
        self.host_commit_write()
        r, frames, _ = self.dev_cycle()
        assert r == n.OK and [f.type for f in frames] == [n.T_HELLO]


class ConstantsTest(unittest.TestCase):
    def test_every_header_constant_is_mirrored(self):
        pattern = re.compile(r"^\s*#\s*define\s+NCP_(\w+)\s+\(?\s*(-?(?:0x[0-9A-Fa-f]+|\d+))u?\s*\)?")
        found = 0
        for line in HEADER.read_text().splitlines():
            m = pattern.match(line)
            if not m:
                continue
            name, value = m.group(1), int(m.group(2), 0)
            with self.subTest(name=name):
                self.assertTrue(hasattr(n, name), f"ncproto.py lacks {name}")
                self.assertEqual(getattr(n, name), value)
            found += 1
        self.assertGreater(found, 90)

    def test_struct_sizes(self):
        lib = n.load()
        self.assertEqual(lib.ncp_info_size(), 14 * 4)
        self.assertGreater(lib.ncp_session_size(), 0)

    def test_type_and_code_names(self):
        self.assertEqual(len(n.TYPE_NAMES), 9)
        self.assertEqual(n.CODE_NAMES[n.E_FULL], "E_FULL")


class HelpersTest(unittest.TestCase):
    def test_crc32_matches_zlib(self):
        for data in (b"", b"123456789", bytes(range(256)) * 3):
            self.assertEqual(n.crc32(data), zlib.crc32(data))
        self.assertEqual(n.crc32(b"6789", n.crc32(b"12345")), 0xCBF43926)

    def test_utf8(self):
        self.assertTrue(n.utf8_valid("café € \U0001F600".encode()))
        self.assertFalse(n.utf8_valid(b"\xc0\xaf"))
        self.assertFalse(n.utf8_valid(b"a\x00b"))
        euro = "ab€c".encode()
        self.assertEqual(n.utf8_cut(euro, 4), 2)
        text = ("é" * 200).encode()           # 400 bytes of 2-byte code points
        chunks = n.chunk_utf8(text, 255)
        self.assertEqual(b"".join(chunks), text)
        self.assertTrue(all(len(c) <= 255 and n.utf8_valid(c) for c in chunks))

    def test_seq_check(self):
        self.assertEqual(n.seq_check(1, 1), (n.SEQ_OK, 2, 0))
        self.assertEqual(n.seq_check(2, 1), (n.SEQ_DUP, 2, 0))
        self.assertEqual(n.seq_check(2, 6), (n.SEQ_GAP, 7, 4))
        self.assertEqual(n.seq_check(0xFFFFFFFF, 0xFFFFFFFF), (n.SEQ_OK, 0, 0))

    def test_ring_math_and_direction(self):
        self.assertEqual(n.ring_free(0, 0, n.D2H_RING_SIZE), 447)
        self.assertEqual(n.ring_used(10, 440, 448), 18)
        self.assertEqual(n.check_dir(n.T_PROMPT, 0, n.ROLE_DEVICE), n.OK)
        self.assertEqual(n.check_dir(n.T_PROMPT, 0, n.ROLE_HOST), n.E_DIR)

    def test_host_writes_order(self):
        area = bytearray(n.HOST_AREA_SIZE)
        self.assertEqual([o for o, _ in n.host_writes(None, bytes(area))],
                         [512, 1024, 1536, 2048, 2560, 3072, 3584])
        new = bytearray(area)
        new[0] = 1          # page 1
        new[2600] = 1       # page 6
        offs = [o for o, _ in n.host_writes(bytes(area), bytes(new))]
        self.assertEqual(offs, [512, 3072, 3584])       # data ascending, header page last
        self.assertEqual([o for o, _ in n.host_writes(bytes(area), bytes(area))], [3584])


class FrameCodecTest(unittest.TestCase):
    def test_round_trip_every_type(self):
        for t in n.TYPE_NAMES:
            for payload in (b"", "héllo".encode()):
                with self.subTest(type=t, payload=payload):
                    f = n.Frame(t, payload, 0, ref=0xDEADBEEF, arg=7, seq=0xFFFFFFFE)
                    data = n.encode(f)
                    self.assertEqual(len(data), n.FRAME_HDR_SIZE + len(payload))
                    g, used = n.decode(data + b"trailing")
                    self.assertEqual(used, len(data))
                    self.assertEqual(g, f)

    def test_oversize_and_errors(self):
        with self.assertRaises(n.NcprotoError) as cm:
            n.encode(n.Frame(n.T_TEXT_DELTA, b"x" * (n.MAX_PAYLOAD + 1)))
        self.assertEqual(cm.exception.code, n.E_TOO_BIG)
        n.encode(n.Frame(n.T_TEXT_DELTA, b"x" * n.MAX_PAYLOAD))
        with self.assertRaises(n.NcprotoError) as cm:
            n.encode(n.Frame(n.T_TEXT_DELTA, b"x" * 70000))
        self.assertEqual(cm.exception.code, n.E_TOO_BIG)
        with self.assertRaises(n.NcprotoError) as cm:
            n.encode(n.Frame(0x42))
        self.assertEqual(cm.exception.code, n.E_TYPE)
        with self.assertRaises(n.NcprotoError) as cm:
            n.encode(n.Frame(n.T_PROMPT, b"\xff"))
        self.assertEqual(cm.exception.code, n.E_UTF8)
        data = bytearray(n.encode(n.Frame(n.T_PROMPT, b"hi")))
        data[-1] ^= 1
        with self.assertRaises(n.NcprotoError) as cm:
            n.decode(bytes(data))
        self.assertEqual(cm.exception.code, n.E_TORN)

    def test_str_payload_is_utf8(self):
        self.assertEqual(n.decode(n.encode(n.Frame(n.T_PROMPT, "€")))[0].payload, "€".encode())


class DocExamplesTest(unittest.TestCase):
    """The bytes shown in docs/protocol.md section 17 are what the library produces."""

    def test_frame_examples(self):
        text = DOC.read_text()
        pattern = re.compile(
            r'<!-- ncp-example: nonce=(\S+) epoch=(\S+) type=(\S+) flags=(\S+) seq=(\S+) ref=(\S+) '
            r'arg=(\S+) payload="([^"]*)" -->\s*```text\n(.*?)```', re.S)
        found = 0
        for m in pattern.finditer(text):
            nonce, epoch, t, fl, seq, ref, arg = (int(m.group(i), 0) for i in range(1, 8))
            frame = n.Frame(t, m.group(8).encode(), fl, ref, arg, seq)
            shown = bytes.fromhex(m.group(9).replace("\n", " "))
            seed = n.frame_seed(nonce, epoch)
            with self.subTest(example=m.group(0)[:80]):
                self.assertEqual(n.encode(frame, seed), shown)
                # Independent check: CRC-32 of le32(nonce) le32(epoch) header[0:16] payload.
                body = nonce.to_bytes(4, "little") + epoch.to_bytes(4, "little") + shown[:16] + shown[20:]
                self.assertEqual(int.from_bytes(shown[16:20], "little"), zlib.crc32(body))
            found += 1
        self.assertEqual(found, 5)

    def test_header_example(self):
        text = DOC.read_text()
        m = re.search(r"<!-- ncp-example-header: nonce=(\S+) caps=(\S+) -->\s*```text\n(.*?)```", text, re.S)
        self.assertIsNotNone(m)
        dev = n.Session.device(int(m.group(1), 0), int(m.group(2), 0))
        self.assertEqual(dev.page0[:n.HDR_SIZE], bytes.fromhex(m.group(3).replace("\n", " ")))

    def test_worked_example_offsets(self):
        link = Link(epoch=0x5EED0001)
        self.assertEqual(link.host.info().heartbeat, 1)
        link.handshake()
        self.assertEqual(link.dev.info().epoch, 0x5EED0001)
        self.assertEqual(link.host.info().peer_caps, 3)
        link.dev.send(n.Frame(n.T_PROMPT, b"Hi", ref=1))
        link.dev.commit()
        self.assertEqual(int.from_bytes(link.dev.page0[n.HDR_HEAD:n.HDR_HEAD + 4], "little"), 46)
        r, frames, _ = link.host_cycle()
        self.assertEqual([(f.type, f.seq, f.ref, f.payload) for f in frames], [(n.T_PROMPT, 2, 1, b"Hi")])
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"Hello!", ref=1))
        link.host.send(n.Frame(n.T_END, ref=1, arg=n.END_OK))
        link.write_log.clear()
        link.host_commit_write()
        self.assertEqual(link.write_log, [512, 3584])        # page 1, then page 7
        hdr = link.host.host_area[n.HOST_HDR_OFF - n.HOST_AREA_OFF:]
        self.assertEqual(int.from_bytes(hdr[n.HDR_HEAD:n.HDR_HEAD + 4], "little"), 76)
        self.assertEqual(int.from_bytes(hdr[n.HDR_TAIL:n.HDR_TAIL + 4], "little"), 46)
        r, frames, last = link.dev_cycle()
        self.assertEqual([(f.type, f.seq, f.payload, f.arg) for f in frames],
                         [(n.T_TEXT_DELTA, 2, b"Hello!", 0), (n.T_END, 3, b"", n.END_OK)])
        self.assertEqual(last, n.E_EMPTY)


class SessionTest(unittest.TestCase):
    def test_pending_until_device_adopts(self):
        dev = n.Session.device(NONCE)
        host = n.Session.host(dev.page0, NONCE, 7)
        self.assertEqual(host.host_poll(dev.page0), n.E_PENDING)
        self.assertEqual(host.recv(), (n.E_PENDING, None))
        with self.assertRaises(n.NcprotoError) as cm:
            host.send(n.Frame(n.T_HELLO))
        self.assertEqual(cm.exception.code, n.E_PENDING)
        self.assertEqual(dev.dev_poll(), n.E_DETACHED)

    def test_full_exchange_with_fragments_cancel_ping_debug(self):
        link = Link()
        link.handshake()
        # A long prompt in fragments, chunked on code points.
        prompt = ("Tell me about the iPod nano é " * 20).encode()
        chunks = n.chunk_utf8(prompt)
        self.assertGreater(len(chunks), 1)
        received = []
        pending = [n.Frame(n.T_PROMPT, c, n.F_MORE if i < len(chunks) - 1 else 0, ref=1)
                   for i, c in enumerate(chunks)]
        for _ in range(20):
            while pending:
                try:
                    link.dev.send(pending[0])
                except n.NcprotoError as e:
                    self.assertEqual(e.code, n.E_FULL)   # backpressure: retry next cycle
                    break
                pending.pop(0)
            link.dev.commit()
            _, frames, _ = link.host_cycle()
            received += frames
            link.host_commit_write()
            link.dev_cycle()
            if not pending:
                break
        self.assertEqual(b"".join(f.payload for f in received), prompt)
        self.assertEqual(received[-1].flags, 0)
        self.assertTrue(all(f.flags == n.F_MORE for f in received[:-1]))

        # Stream a reply, cancel half way.
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"The iPod nano ", ref=1))
        link.host_commit_write()
        _, frames, _ = link.dev_cycle()
        self.assertEqual(frames[0].text, "The iPod nano ")
        link.dev.send(n.Frame(n.T_CANCEL, ref=1))
        link.dev.commit()
        _, frames, _ = link.host_cycle()
        self.assertEqual([(f.type, f.ref) for f in frames], [(n.T_CANCEL, 1)])
        link.host.send(n.Frame(n.T_END, ref=1, arg=n.END_CANCELLED))

        # PING both ways.
        link.host.send(n.Frame(n.T_PING, ref=99))
        link.host_commit_write()
        _, frames, _ = link.dev_cycle()
        self.assertEqual([(f.type, f.arg) for f in frames[:1]], [(n.T_END, n.END_CANCELLED)])
        self.assertEqual((frames[1].type, frames[1].ref, frames[1].flags), (n.T_PING, 99, 0))
        link.dev.send(n.Frame(n.T_PING, ref=99, flags=n.F_REPLY))
        link.dev.commit()
        _, frames, _ = link.host_cycle()
        self.assertEqual((frames[0].type, frames[0].flags, frames[0].ref), (n.T_PING, n.F_REPLY, 99))

        # Debug frames (the device advertised both capabilities).
        link.host.send(n.Frame(n.T_DEBUG_INJECT, b"Hello", ref=0, arg=n.INJECT_SEND))
        link.host.send(n.Frame(n.T_DEBUG_SCREENSHOT, ref=5))
        link.host_commit_write()
        _, frames, _ = link.dev_cycle()
        self.assertEqual([f.type for f in frames], [n.T_DEBUG_INJECT, n.T_DEBUG_SCREENSHOT])
        self.assertEqual(frames[0].arg, n.INJECT_SEND)
        link.dev.send(n.Frame(n.T_DEBUG_SCREENSHOT, b"/Data/NanoClaude/shot.png", n.F_REPLY, ref=5))
        link.dev.commit()
        _, frames, _ = link.host_cycle()
        self.assertEqual((frames[0].type, frames[0].ref, frames[0].arg), (n.T_DEBUG_SCREENSHOT, 5, 0))
        info = link.dev.info()
        self.assertEqual(info.rx_torn, 0)

    def test_debug_frames_need_capability(self):
        link = Link(dev_caps=0)
        link.handshake()
        with self.assertRaises(n.NcprotoError) as cm:
            link.host.send(n.Frame(n.T_DEBUG_SCREENSHOT, ref=1))
        self.assertEqual(cm.exception.code, n.E_UNSUPPORTED)

    def test_full_ring_raises_and_keeps_state(self):
        link = Link()
        link.handshake()
        sent = 0
        before = None
        while True:
            before = link.host.host_area
            try:
                link.host.send(n.Frame(n.T_TEXT_DELTA, b"y" * n.MAX_PAYLOAD, ref=1))
            except n.NcprotoError as e:
                self.assertEqual(e.code, n.E_FULL)
                break
            sent += 1
        self.assertEqual(sent, (n.H2D_RING_SIZE - 1) // n.FRAME_MAX)
        self.assertEqual(before, link.host.host_area)
        link.host_commit_write()
        _, frames, _ = link.dev_cycle()
        self.assertEqual(len(frames), sent)

    def test_teardown_and_new_nonce_stop_the_host(self):
        link = Link()
        link.handshake()
        link.dev.teardown()
        self.assertEqual(link.dev.page0, bytes(n.PAGE_SIZE))
        self.assertEqual(link.host.host_poll(link.dev.page0), n.E_MAGIC)
        self.assertIn(n.E_MAGIC, n.FATAL_HOST_POLL)
        self.assertEqual(n.write_ok(link.dev.page0, NONCE)[0], n.E_MAGIC)
        with self.assertRaises(n.WriteRefused) as cm:
            n.require_write_ok(link.dev.page0, NONCE)
        self.assertEqual(cm.exception.code, n.E_MAGIC)
        with self.assertRaises(n.WriteRefused):
            link.host.commit()
            link.h2d_write()
        self.assertEqual(n.mailbox_check(link.dev.page0, NONCE), n.E_MAGIC)

        relaunched = n.Session.device(NONCE + 1)
        # The session latched its first fatal code (issue #18) ...
        self.assertEqual(link.host.fatal, n.E_MAGIC)
        self.assertEqual(link.host.host_poll(relaunched.page0), n.E_MAGIC)
        # ... and a session that had not failed yet sees the new nonce.
        other = Link()
        other.handshake()
        self.assertEqual(other.host.host_poll(relaunched.page0), n.E_NONCE)
        self.assertEqual(n.write_ok(relaunched.page0, NONCE)[0], n.E_NONCE)

    def test_daemon_restart_reattaches(self):
        link = Link(epoch=1)
        link.handshake()
        link.dev.send(n.Frame(n.T_PROMPT, b"lost", ref=1))
        link.dev.commit()
        link.attach(2)
        r, _, _ = link.dev_cycle()
        self.assertEqual(r, n.NEW_PEER)
        self.assertEqual(link.dev.info().tx_seq, 1)
        link.dev.send(n.Frame(n.T_HELLO, b"ipod"))
        link.dev.commit()
        r, frames, _ = link.host_cycle()
        self.assertEqual(r, n.NEW_PEER)
        self.assertEqual([(f.type, f.seq) for f in frames], [(n.T_HELLO, 1)])

    def test_page_ownership_through_binding(self):
        link = Link()
        page0 = link.host.page0
        link.host.host_poll()            # no new read: image page 0 unchanged
        link.host.commit()
        self.assertEqual(link.host.page0, page0)
        area = link.dev.host_area
        link.dev.dev_poll()
        link.dev.send(n.Frame(n.T_HELLO))
        link.dev.commit()
        link.dev.recv_all()
        link.dev.teardown()
        self.assertEqual(link.dev.host_area, area)

    def test_device_over_external_buffer(self):
        memory = bytearray(n.MAILBOX_SIZE)
        dev = n.Session.device(NONCE, buffer=memory)
        self.assertEqual(memory[:4], b"NCMB")
        self.assertEqual(n.mailbox_check(bytes(memory[:n.PAGE_SIZE]), NONCE), n.OK)
        self.assertEqual(dev.info().role, n.ROLE_DEVICE)

    def test_rejected_frame_is_returned(self):
        link = Link()
        link.handshake()
        # Device sends a frame the host must reject: a PING with REPLY is fine,
        # so smuggle a wrong-direction frame by encoding it into the ring.
        frame = n.Frame(n.T_TEXT_DELTA, b"x", seq=link.dev.info().tx_seq)
        data = n.encode(frame, link.host.seed)
        mem = bytearray(link.dev.page0)
        head = int.from_bytes(mem[n.HDR_HEAD:n.HDR_HEAD + 4], "little")
        start = n.D2H_RING_OFF + head
        mem[start:start + len(data)] = data
        new_head = head + len(data)
        mem[n.HDR_HEAD:n.HDR_HEAD + 4] = new_head.to_bytes(4, "little")
        mem[n.HDR_CRC:n.HDR_CRC + 4] = zlib.crc32(bytes(mem[:n.HDR_CRC])).to_bytes(4, "little")
        self.assertEqual(link.host.host_poll(bytes(mem)), n.OK)
        code, f = link.host.recv()
        self.assertEqual(code, n.E_DIR)
        self.assertIn(code, n.REJECTED)
        self.assertEqual(f.type, n.T_TEXT_DELTA)


class WriteGuardTest(unittest.TestCase):
    """docs/protocol.md section 9.2: every host write needs a fresh page 0
    read showing this session and a heartbeat seen moving within
    WRITE_LIVE_MS."""

    def test_every_write_follows_its_own_read(self):
        link = Link()
        link.handshake()
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"x" * 200, ref=1))
        link.host.commit()
        link.read_log.clear()
        link.write_log.clear()
        link.h2d_write()
        self.assertEqual(link.write_log[-1], n.HOST_AREA_OFF + 6 * n.PAGE_SIZE)   # header page last
        # Before write k there is at least one read made after write k-1.
        for k in range(len(link.write_log)):
            self.assertIn(k, link.read_log)

    def test_frozen_heartbeat_refuses(self):
        link = Link()
        link.handshake()
        link.alive = False                         # app exited: frame loop stopped
        link.clock.t += 1.0
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"late", ref=1))
        link.host.commit()
        link.write_log.clear()
        start = link.clock.t
        with self.assertRaises(n.WriteRefused) as cm:
            link.h2d_write()
        self.assertIsNone(cm.exception.code)
        self.assertEqual(link.write_log, [])
        self.assertLessEqual(link.clock.t - start, 2 * n.WRITE_LIVE_MS / 1000 + 0.01)
        # Magic and nonce alone would have passed.
        self.assertEqual(n.write_ok(link.dev.page0, NONCE)[0], n.OK)
        # The heartbeat moves again: the pending sectors go out.
        link.alive = True
        link.h2d_write()
        _, frames, _ = link.dev_cycle()
        self.assertEqual([f.payload for f in frames], [b"late"])

    def test_change_must_be_recent(self):
        clock = FakeClock()
        dev = n.Session.device(NONCE)
        guard = n.LivenessGuard(NONCE, clock=clock)
        guard.observe(dev.page0)
        self.assertFalse(guard.live())             # no change seen yet
        clock.t += 1.0
        dev.commit()
        guard.observe(dev.page0)                   # changed, but reads 1 s apart
        self.assertFalse(guard.live())
        clock.t += 0.01
        dev.commit()
        guard.observe(dev.page0)
        # Without issue times the read at +1 s is taken to have been issued
        # as early as the read before it (+0 s): too old to date the change.
        self.assertFalse(guard.live())
        clock.t += 0.01
        dev.commit()
        guard.observe(dev.page0)
        self.assertTrue(guard.live())
        # Dated at the earlier read's earliest possible issue: +1.0 s.
        self.assertAlmostEqual(guard.change_t, 101.0)
        clock.t += n.WRITE_LIVE_MS / 1000 + 0.02
        self.assertFalse(guard.live())
        with self.assertRaises(n.WriteRefused):
            guard.check()

    def test_session_change_latches(self):
        link = Link()
        link.handshake()
        link.dev = n.Session.device(NONCE + 7, buffer=None)   # relaunch, new nonce
        link.host.commit()
        with self.assertRaises(n.WriteRefused) as cm:
            link.h2d_write()
        self.assertEqual(cm.exception.code, n.E_NONCE)
        self.assertEqual(link.writer.guard.refused, n.E_NONCE)
        with self.assertRaises(n.WriteRefused):
            link.h2d_write()                       # stays refused: rediscover

    def test_partial_flush_resumes(self):
        link = Link()
        link.handshake()
        for _ in range(6):
            link.host.send(n.Frame(n.T_TEXT_DELTA, b"y" * 250, ref=1))
        link.host.commit()
        pending = [i for i, _ in link.writer.pending()]
        self.assertGreater(len(pending), 2)
        # Freeze the device after the first sector is written.
        orig = link.write_sector

        def write_then_freeze(offset, block):
            orig(offset, block)
            link.alive = False
            link.clock.t += 1.0
        link.writer.write_sector = write_then_freeze
        link.write_log.clear()
        with self.assertRaises(n.WriteRefused):
            link.h2d_write()
        self.assertEqual(len(link.write_log), 1)
        link.writer.write_sector = orig
        link.alive = True
        link.write_log.clear()
        link.h2d_write()
        self.assertEqual(len(link.write_log), len(pending) - 1)
        _, frames, _ = link.dev_cycle()
        self.assertEqual(len(frames), 6)

    def test_frame_layout_checked(self):
        self.assertEqual(n.load().ncp_frame_size(), ctypes.sizeof(n._CFrame))


class SessionBindingTest(unittest.TestCase):
    def test_frame_from_other_session_is_torn(self):
        a = n.encode(n.Frame(n.T_PROMPT, b"hi", seq=2, ref=1), n.frame_seed(NONCE, 1))
        n.decode(a, n.frame_seed(NONCE, 1))
        with self.assertRaises(n.NcprotoError) as cm:
            n.decode(a, n.frame_seed(NONCE, 2))
        self.assertEqual(cm.exception.code, n.E_TORN)

    def test_stale_lap_frame_not_consumed(self):
        """Reviewer scenario 1 through the binding: new header, old ring bytes."""
        link = Link()
        link.handshake()
        for i in range(40):                        # 28-byte frames
            link.dev.send(n.Frame(n.T_PROMPT, b"oldprmpt", ref=i + 1))
            link.dev.commit()
            link.host_cycle()
            link.host_commit_write()
            link.dev_cycle()
        link.dev.commit()
        old = link.dev.page0
        link.dev.send(n.Frame(n.T_PROMPT, b"new!new!", ref=99))
        link.dev.commit()
        new = link.dev.page0
        mixed = new[:n.HDR_SIZE] + old[n.HDR_SIZE:]
        self.assertEqual(link.host.host_poll(mixed), n.OK)
        self.assertEqual(link.host.recv(), (n.E_TORN, None))
        self.assertEqual(link.host.host_poll(new), n.OK)
        code, f = link.host.recv()
        self.assertEqual((code, f.ref, f.payload), (n.OK, 99, b"new!new!"))


def damaged(page0, offset):
    """A page 0 read in which one ring byte is still stale (frame CRC fails)."""
    mem = bytearray(page0)
    mem[offset] ^= 0x01
    return bytes(mem)


class HardeningTest(unittest.TestCase):
    """Issue #18: review round 2 minors on the binding and the library."""

    def replace_host(self, link, epoch):
        """A second daemon B attaches; the device adopts it. Returns (B, B's writer)."""
        b = n.Session.host(link.dev.page0, NONCE, epoch, clock=link.clock)
        wb = n.HostWriter(b, link.read_page0, link.write_sector,
                          clock=link.clock, sleep=link.clock.sleep)
        wb.flush()
        self.assertEqual(link.dev.dev_poll(), n.NEW_PEER)
        link.dev.send(n.Frame(n.T_HELLO, b"ipod"))
        link.dev.commit()
        return b, wb

    # -- Old daemon still writing (finding 1)
    def test_old_host_after_detached_makes_no_writes(self):
        link = Link(epoch=0xA0A0)
        link.handshake()
        a, wa = link.host, link.writer
        for _ in range(6):                          # A has a long reply queued
            a.send(n.Frame(n.T_TEXT_DELTA, b"a" * 250, ref=1))
        a.commit()
        self.replace_host(link, 0xB0B0)
        self.assertEqual(a.host_poll(link.dev.page0), n.E_DETACHED)
        self.assertEqual(a.fatal, n.E_DETACHED)
        link.write_log.clear()
        with self.assertRaises(n.WriteRefused) as cm:
            wa.flush()                              # Round 2: wrote 5 sectors
        self.assertEqual(cm.exception.code, n.E_DETACHED)
        self.assertTrue(cm.exception.permanent)
        self.assertEqual(link.write_log, [])
        # It stays that way: later polls, receives and sends agree.
        self.assertEqual(a.host_poll(link.dev.page0), n.E_DETACHED)
        self.assertEqual(a.recv(), (n.E_DETACHED, None))
        with self.assertRaises(n.NcprotoError) as cm2:
            a.send(n.Frame(n.T_TEXT_DELTA, b"late", ref=1))
        self.assertEqual(cm2.exception.code, n.E_DETACHED)
        a.commit()
        with self.assertRaises(n.WriteRefused):
            wa.flush()
        self.assertEqual(link.write_log, [])

    def test_replaced_host_refused_before_it_polls(self):
        """The guard read itself shows another acknowledged epoch."""
        link = Link(epoch=0xA0A0)
        link.handshake()
        a, wa = link.host, link.writer
        b, wb = self.replace_host(link, 0xB0B0)
        a.send(n.Frame(n.T_TEXT_DELTA, b"stale", ref=1))
        a.commit()
        link.write_log.clear()
        with self.assertRaises(n.WriteRefused) as cm:
            wa.flush()
        self.assertEqual((cm.exception.code, cm.exception.permanent), (n.E_DETACHED, True))
        self.assertEqual(link.write_log, [])
        self.assertEqual(a.fatal, n.E_DETACHED)
        # B is unharmed.
        self.assertEqual(b.host_poll(link.dev.page0), n.NEW_PEER)
        frames, last = b.recv_all()
        self.assertEqual([f.type for f in frames], [n.T_HELLO])
        b.send(n.Frame(n.T_HELLO, b"B"))
        b.send(n.Frame(n.T_TEXT_DELTA, b"for B", ref=1))
        b.commit()
        wb.flush()
        self.assertEqual(link.dev.dev_poll(), n.OK)
        frames, last = link.dev.recv_all()
        self.assertEqual([f.payload for f in frames], [b"B", b"for B"])
        self.assertEqual(last, n.E_EMPTY)

    def test_every_fatal_poll_latches(self):
        for code in sorted(n.FATAL_HOST_POLL):
            with self.subTest(code=n.CODE_NAMES[code]):
                link = Link()
                link.handshake()
                link.host._lib = _FixedPoll(link.host._lib, code)
                self.assertEqual(link.host.host_poll(link.dev.page0), code)
                link.host._lib = link.host._lib.inner
                self.assertEqual(link.host.fatal, code)
                self.assertEqual(link.host.host_poll(link.dev.page0), code)
                link.host.commit()
                link.write_log.clear()
                with self.assertRaises(n.WriteRefused) as cm:
                    link.writer.flush()
                self.assertEqual((cm.exception.code, cm.exception.permanent), (code, True))
                self.assertEqual(link.write_log, [])
        link = Link()                               # non-fatal codes do not latch
        link.handshake()
        self.assertEqual(link.host.host_poll(damaged(link.dev.page0, n.HDR_HEARTBEAT)), n.E_TORN)
        self.assertIsNone(link.host.fatal)

    def test_reattach_after_fatal(self):
        link = Link(epoch=0xA0A0)
        link.handshake()
        self.replace_host(link, 0xB0B0)
        self.assertEqual(link.host.host_poll(link.dev.page0), n.E_DETACHED)
        link.attach(0xC0C0)                         # new Session, new HostWriter
        self.assertIsNone(link.host.fatal)
        self.assertEqual(link.dev.dev_poll(), n.NEW_PEER)

    # -- WriteRefused: transient or permanent (finding 5a)
    def test_write_refused_kinds(self):
        link = Link()
        link.handshake()
        link.alive = False
        link.clock.t += 1.0
        link.host.commit()
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()
        self.assertIsNone(cm.exception.code)
        self.assertFalse(cm.exception.permanent)
        link.alive = True
        link.writer.flush()                         # transient: it passes by itself
        link.dev.teardown()
        link.host.commit()
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()
        self.assertEqual(cm.exception.code, n.E_MAGIC)
        self.assertTrue(cm.exception.permanent)
        doc = n.__doc__
        self.assertIn("e.permanent", doc)
        self.assertIn("FATAL_RECV", doc)

    # -- Epoch uniqueness (finding 3)
    def test_new_epoch(self):
        epochs = [n.new_epoch() for _ in range(64)]
        self.assertEqual(len(set(epochs)), 64)      # not constant, not a counter collision
        self.assertNotIn(0, epochs)
        self.assertTrue(all(0 < e <= 0xFFFFFFFF for e in epochs))
        draws = iter([b"\0\0\0\0", (7).to_bytes(4, "little"), (9).to_bytes(4, "little")])
        orig = n.os.urandom
        n.os.urandom = lambda k: next(draws)
        try:
            self.assertEqual(n.new_epoch(exclude=7), 9)   # skips 0 and the excluded epoch
        finally:
            n.os.urandom = orig

    def test_host_picks_a_random_epoch(self):
        dev = n.Session.device(NONCE)
        a = n.Session.host(dev.page0, NONCE)
        b = n.Session.host(dev.page0, NONCE)
        self.assertNotEqual(a.info().epoch, 0)
        self.assertNotEqual(a.info().epoch, b.info().epoch)

    # -- Torn-retry budget (finding 4)
    def torn_link(self):
        link = Link()
        link.handshake()
        link.dev.send(n.Frame(n.T_PROMPT, b"slow cache line", ref=1))
        link.dev.commit()
        start = n.D2H_RING_OFF + int.from_bytes(
            link.host.host_area[n.HOST_HDR_OFF - n.HOST_AREA_OFF + n.HDR_TAIL:][:4], "little")
        return link, damaged(link.dev.page0, start + n.FRAME_HDR_SIZE)

    def test_tight_polling_does_not_exhaust_torn_budget(self):
        link, stale = self.torn_link()
        for _ in range(3 * n.TORN_RETRIES):         # a daemon polling in a tight loop
            link.clock.t += 0.0002
            self.assertEqual(link.host.host_poll(stale), n.OK)
            self.assertEqual(link.host.recv(), (n.E_TORN, None))   # Round 2: E_CORRUPT at poll 33
        self.assertIsNone(link.host.fatal)
        link.clock.t += 0.025                       # the line lands 25 ms later
        self.assertEqual(link.host.host_poll(link.dev.page0), n.OK)
        code, f = link.host.recv()
        self.assertEqual((code, f.payload), (n.OK, b"slow cache line"))

    def test_persistent_torn_is_corrupt_after_polls_and_time(self):
        link, stale = self.torn_link()
        t0 = link.clock.t
        codes = []
        while True:
            link.clock.t += 0.002
            self.assertEqual(link.host.host_poll(stale), n.OK)
            code, _ = link.host.recv()
            codes.append(code)
            if code != n.E_TORN:
                break
        self.assertEqual(code, n.E_CORRUPT)
        self.assertIn(n.E_CORRUPT, n.FATAL_RECV)
        self.assertGreater(len(codes), n.TORN_RETRIES)
        self.assertGreaterEqual(link.clock.t - t0, n.TORN_MIN_MS / 1000)
        # recv and host_poll now agree, and nothing more is written.
        self.assertEqual(link.host.fatal, n.E_CORRUPT)
        self.assertEqual(link.host.host_poll(link.dev.page0), n.E_CORRUPT)
        self.assertEqual(link.host.recv(), (n.E_CORRUPT, None))
        link.host.commit()
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()
        self.assertEqual((cm.exception.code, cm.exception.permanent), (n.E_CORRUPT, True))

    def test_torn_budget_counts_polls_too(self):
        link, stale = self.torn_link()
        link.clock.t += 5.0                         # time alone is not enough
        for _ in range(n.TORN_RETRIES):
            link.host.host_poll(stale)
            self.assertEqual(link.host.recv(), (n.E_TORN, None))
            link.clock.t += 1.0
        link.host.host_poll(stale)
        self.assertEqual(link.host.recv(), (n.E_CORRUPT, None))

    # -- host_writes is not part of the recommended surface (finding 5c)
    def test_host_writes_documented_as_unguarded(self):
        self.assertIn("unguarded", n.host_writes.__doc__.lower())
        text = DOC.read_text()
        section16 = text[text.index("## 16. Library API"):text.index("## 17.")]
        self.assertNotIn("host_writes", section16)
        self.assertIn("new_epoch()", section16)


def documented_handling(e):
    """What the module docstring tells a daemon to do with a WriteRefused."""
    if e.replaced:
        return "give up on this mailbox"
    if e.permanent:
        return "rediscover"
    return "retry"


class ReplacedTest(unittest.TestCase):
    """Review round 1 of PR #21: E_DETACHED means another host owns the
    mailbox. The host must not re-attach to it, or it would take the device
    back from the host that replaced it."""

    def two_hosts(self):
        link = Link(epoch=0xA0A0)
        link.handshake()
        a, wa = link.host, link.writer
        b = n.Session.host(link.dev.page0, NONCE, 0xB0B0, clock=link.clock)
        wb = n.HostWriter(b, link.read_page0, link.write_sector,
                          clock=link.clock, sleep=link.clock.sleep)
        wb.flush()
        self.assertEqual(link.dev.dev_poll(), n.NEW_PEER)
        link.dev.send(n.Frame(n.T_HELLO, b"ipod"))
        link.dev.commit()
        return link, a, wa, b, wb

    def test_replaced_set_and_attributes(self):
        self.assertEqual(n.REPLACED, frozenset({n.E_DETACHED}))
        self.assertTrue(n.REPLACED <= n.FATAL_HOST_POLL)
        self.assertTrue(n.WriteRefused("x", n.E_DETACHED).replaced)
        for code in (n.E_MAGIC, n.E_NONCE, n.E_VERSION, n.E_CORRUPT, None):
            self.assertFalse(n.WriteRefused("x", code).replaced)

    def test_guard_refusal_says_replaced_and_daemon_gives_up(self):
        """Another host is adopted while this one is inside flush()."""
        link, a, wa, b, wb = self.two_hosts()
        a.send(n.Frame(n.T_TEXT_DELTA, b"late", ref=1))
        a.commit()
        link.write_log.clear()
        with self.assertRaises(n.WriteRefused) as cm:
            wa.flush()
        e = cm.exception
        self.assertEqual((e.code, e.permanent, e.replaced), (n.E_DETACHED, True, True))
        self.assertTrue(a.replaced)
        self.assertEqual(documented_handling(e), "give up on this mailbox")
        self.assertEqual(link.write_log, [])
        # B keeps the device.
        self.assertEqual(b.host_poll(link.dev.page0), n.NEW_PEER)
        self.assertEqual(link.dev.info().epoch, 0xB0B0)

    def test_poll_detached_is_replaced(self):
        link, a, wa, b, wb = self.two_hosts()
        self.assertEqual(a.host_poll(link.dev.page0), n.E_DETACHED)
        self.assertIn(n.E_DETACHED, n.REPLACED)
        self.assertTrue(a.replaced)

    def test_other_permanent_refusals_are_not_replaced(self):
        link = Link()
        link.handshake()
        link.dev.teardown()
        link.host.commit()
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()
        self.assertFalse(cm.exception.replaced)
        self.assertEqual(documented_handling(cm.exception), "rediscover")
        self.assertFalse(link.host.replaced)

    def test_docs_say_do_not_reattach(self):
        doc = n.__doc__
        self.assertIn("if e.replaced:", doc)
        self.assertIn("if code in REPLACED:", doc)
        self.assertIn("NOT re-attach", n.WriteRefused.__doc__)
        text = DOC.read_text()
        self.assertIn("MUST NOT attach to the same address and nonce again", text)

    # -- Review round 1 finding 3: two hosts attaching at once
    def test_pending_host_sees_other_host_win(self):
        dev = n.Session.device(NONCE, 3)
        a = n.Session.host(dev.page0, NONCE, 0xA1)
        b = n.Session.host(dev.page0, NONCE, 0xB2)
        self.assertEqual(a.host_poll(dev.page0), n.E_PENDING)
        dev.load_host_area(b.host_area)                 # B's sectors land last
        self.assertEqual(dev.dev_poll(), n.NEW_PEER)
        dev.commit()
        self.assertEqual(a.host_poll(dev.page0), n.E_DETACHED)   # was E_PENDING
        self.assertTrue(a.replaced)
        self.assertEqual(b.host_poll(dev.page0), n.NEW_PEER)

    def test_pending_host_guard_refuses(self):
        clock = FakeClock()
        dev = n.Session.device(NONCE, 3)
        writes = []

        def read():
            clock.t += 0.0002
            dev.commit()
            return dev.page0

        a = n.Session.host(dev.page0, NONCE, 0xA1, clock=clock)
        wa = n.HostWriter(a, read, lambda off, blk: writes.append(off), clock=clock, sleep=clock.sleep)
        b = n.Session.host(dev.page0, NONCE, 0xB2, clock=clock)
        dev.load_host_area(b.host_area)
        self.assertEqual(dev.dev_poll(), n.NEW_PEER)
        dev.commit()
        a.commit()
        with self.assertRaises(n.WriteRefused) as cm:   # A never polled
            wa.flush()
        self.assertTrue(cm.exception.replaced)
        self.assertEqual(writes, [])


class LivenessTimingTest(unittest.TestCase):
    """Review of PR #20 item A: a change is dated at the earlier read's issue
    time, counts only if the later read completed within WRITE_LIVE_MS of
    that, and liveness is re-checked right before each write."""

    LIVE = n.WRITE_LIVE_MS / 1000

    def test_stalled_first_read_explicit(self):
        clock = FakeClock()
        dev = n.Session.device(NONCE)
        g = n.LivenessGuard(NONCE, clock=clock)
        g.observe(dev.page0, issued_at=100.0, completed_at=105.0)    # stalled 5 s
        dev.commit()
        g.observe(dev.page0, issued_at=105.0, completed_at=105.0002)
        clock.t = 105.001
        self.assertFalse(g.live())          # old rule: live, dated at 105.0
        dev.commit()
        g.observe(dev.page0, issued_at=105.001, completed_at=105.0012)
        self.assertTrue(g.live())
        self.assertEqual(g.change_t, 105.0)

    def test_stalled_second_read_explicit(self):
        clock = FakeClock()
        dev = n.Session.device(NONCE)
        g = n.LivenessGuard(NONCE, clock=clock)
        g.observe(dev.page0, issued_at=100.0, completed_at=100.0002)
        dev.commit()
        g.observe(dev.page0, issued_at=100.001, completed_at=105.0)  # stalled 5 s
        clock.t = 105.0
        self.assertFalse(g.live())

    def frozen_link(self):
        link = Link()
        link.handshake()
        link.alive = False                  # the app's last frame comes below
        link.clock.t += 1.0
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"late", ref=1))
        link.host.commit()
        link.write_log.clear()
        return link

    def test_stalled_first_read_through_writer(self):
        link = self.frozen_link()
        calls = {"n": 0}

        def read():
            calls["n"] += 1
            if calls["n"] == 1:
                sample = link.dev.page0     # the read samples page 0 ...
                link.dev.commit()           # ... the app renders one last frame ...
                link.clock.t += 5.0         # ... and the read takes 5 s to complete
                return sample
            link.clock.t += 0.0002
            return link.dev.page0
        link.writer.read_page0 = read
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()             # old rule: wrote, 5 s after the last frame
        self.assertIsNone(cm.exception.code)
        self.assertEqual(link.write_log, [])

    def test_stalled_second_read_through_writer(self):
        link = self.frozen_link()
        calls = {"n": 0}

        def read():
            calls["n"] += 1
            link.clock.t += 0.0002
            if calls["n"] == 1:
                sample = link.dev.page0
                link.dev.commit()           # last frame right after the first read
                return sample
            if calls["n"] == 2:
                link.clock.t += 5.0         # second read stalls 5 s
            return link.dev.page0
        link.writer.read_page0 = read
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()
        self.assertIsNone(cm.exception.code)
        self.assertEqual(link.write_log, [])

    def test_pause_between_guard_read_and_write(self):
        link = Link()
        link.handshake()
        link.host.send(n.Frame(n.T_TEXT_DELTA, b"x", ref=1))
        link.host.commit()
        orig = link.writer._guarded_read

        def read_then_pause():
            orig()
            link.alive = False
            link.clock.t += 0.3             # the process is paused after the guard read
        link.writer._guarded_read = read_then_pause
        link.write_log.clear()
        with self.assertRaises(n.WriteRefused) as cm:
            link.writer.flush()             # old: wrote 300 ms after the proof
        self.assertIsNone(cm.exception.code)
        self.assertEqual(link.write_log, [])

    def test_writer_passes_issue_and_completion_times(self):
        link = Link()
        link.handshake()
        seen = []
        orig = link.writer.guard.observe

        def spy(page0, issued_at=None, completed_at=None):
            seen.append((issued_at, completed_at))
            return orig(page0, issued_at=issued_at, completed_at=completed_at)
        link.writer.guard.observe = spy
        link.host.commit()
        link.writer.flush()
        self.assertTrue(seen)
        self.assertTrue(all(i is not None and c is not None and c >= i for i, c in seen))


class ClockTest(unittest.TestCase):
    """Review of PR #20 item B: the default clock keeps counting in sleep."""

    class FakeTime:
        def __init__(self, **ids):
            for k, v in ids.items():
                setattr(self, k, v)
            self.calls = []

        def clock_gettime(self, cid):
            self.calls.append(cid)
            if cid == "bad":
                raise OSError("unsupported")
            return 42.0

        def monotonic(self):
            return 7.0

    def test_darwin_uses_clock_monotonic(self):
        t = self.FakeTime(CLOCK_MONOTONIC=6, CLOCK_UPTIME_RAW=8)
        name, fn = n.select_clock("darwin", t)
        self.assertEqual(name, "CLOCK_MONOTONIC")
        self.assertEqual(fn(), 42.0)
        self.assertEqual(t.calls[-1], 6)

    def test_linux_uses_boottime(self):
        t = self.FakeTime(CLOCK_MONOTONIC=1, CLOCK_BOOTTIME=7)
        name, fn = n.select_clock("linux", t)
        self.assertEqual(name, "CLOCK_BOOTTIME")
        fn()
        self.assertEqual(t.calls[-1], 7)

    def test_fallbacks(self):
        self.assertEqual(n.select_clock("linux", self.FakeTime(CLOCK_MONOTONIC=1))[0], "time.monotonic")
        self.assertEqual(n.select_clock("win32", self.FakeTime(CLOCK_MONOTONIC=1))[0], "time.monotonic")
        name, fn = n.select_clock("darwin", self.FakeTime(CLOCK_MONOTONIC="bad"))
        self.assertEqual((name, fn()), ("time.monotonic", 7.0))

    def test_this_platform_default(self):
        import sys as _sys
        expected = {"darwin": "CLOCK_MONOTONIC"}.get(_sys.platform,
                                                       "CLOCK_BOOTTIME" if _sys.platform.startswith("linux")
                                                       else "time.monotonic")
        self.assertEqual(n.DEFAULT_CLOCK_NAME, expected)
        a = n.default_clock()
        self.assertLessEqual(a, n.default_clock())
        dev = n.Session.device(NONCE)
        self.assertIs(n.LivenessGuard(NONCE).clock, n.default_clock)
        self.assertIs(n.Session.host(dev.page0, NONCE).clock, n.default_clock)


class _FixedPoll:
    """Wraps the loaded library so ncp_host_poll returns one code once."""

    def __init__(self, inner, code):
        self.inner = inner
        self.code = code

    def ncp_host_poll(self, s):
        return self.code

    def __getattr__(self, name):
        return getattr(self.inner, name)


if __name__ == "__main__":
    unittest.main()
