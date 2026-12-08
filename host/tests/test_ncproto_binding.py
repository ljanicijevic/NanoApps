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
        self.host = n.Session.host(self.dev.page0, NONCE, epoch)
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
        self.assertEqual(link.host.host_poll(relaunched.page0), n.E_NONCE)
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
        self.assertTrue(guard.live())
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


if __name__ == "__main__":
    unittest.main()
