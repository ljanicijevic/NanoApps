"""Unit tests for the nclink bench write guard. No device: an in-memory fake.

    python3 -m unittest tools/test_nclink_bench.py
"""
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nclink_bench as nb  # noqa: E402

BLOCK = 0x09345600            # 512-aligned, inside SDRAM
NONCE = 0x5EED1234
RING = 0x09100000


class FakeTransport:
    """Sparse 512-byte-sector RAM. Its write() does NOT check anything, so any
    refusal in these tests comes from nclink_bench.Mailbox itself."""

    def __init__(self):
        self.mem = {}
        self.log = []              # ("R"|"W", addr)
        self.tick_heartbeat = True

    def sector(self, addr):
        return bytearray(self.mem.get(addr, bytes(nb.SECTOR)))

    def put(self, addr, data):
        for i in range(0, len(data), nb.SECTOR):
            a = addr + i
            s = self.sector(a & ~511)
            chunk = data[i:i + nb.SECTOR]
            s[0:len(chunk)] = chunk
            self.mem[a] = bytes(s)

    def put_word(self, addr, value):
        base = addr & ~511
        s = self.sector(base)
        struct.pack_into("<I", s, addr - base, value)
        self.mem[base] = bytes(s)

    def read(self, addr):
        self.log.append(("R", addr))
        if addr == BLOCK and self.tick_heartbeat:     # the device is alive
            s = self.sector(BLOCK)
            hb = struct.unpack_from("<I", s, 12)[0]
            struct.pack_into("<I", s, 12, hb + 1)
            self.mem[BLOCK] = bytes(s)
        return self.sector(addr), 7

    def write(self, page0, nonce, data):
        addr = page0 + nb.SECTOR
        self.log.append(("W", addr))
        self.mem[addr] = bytes(data)
        return 1, 2


def make_device(publish=True, extra=()):
    tr = FakeTransport()
    # boot report: magic and trace ring pointer
    tr.put_word(nb.BOOT_REPORT + nb.BOOT_MAGIC_OFF, nb.BOOT_MAGIC)
    tr.put_word(nb.BOOT_REPORT + nb.TRACE_PTR_OFF, RING)
    entries = [("BOOTLIVE", 1, 0)]
    if publish:
        entries.append(("NCLK", BLOCK, NONCE))
    entries.extend(extra)
    ring = bytearray(nb.TRACE_BYTES)
    struct.pack_into("<IIII", ring, 0, nb.TRACE_MAGIC, len(entries), len(entries), 1)
    for i, (tag, v1, v2) in enumerate(entries):
        o = 16 + 16 * i
        ring[o:o + 8] = tag.encode().ljust(8)
        struct.pack_into("<II", ring, o + 8, v1, v2)
    tr.put(RING, bytes(ring))
    page0 = bytearray(nb.SECTOR)
    struct.pack_into("<4I", page0, 0, nb.NCLK_MAGIC, NONCE, nb.NCLK_VERSION, 0)
    tr.mem[BLOCK] = bytes(page0)
    return tr


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tr = make_device()
        self.clock = Clock()
        self.mb = nb.Mailbox.discover(self.tr, clock=self.clock, sleep=lambda s: None)

    def writes(self):
        return [a for op, a in self.tr.log if op == "W"]

    def test_discovery_finds_published_block(self):
        self.assertEqual((self.mb.page0, self.mb.page1, self.mb.nonce),
                         (BLOCK, BLOCK + 512, NONCE))

    def test_write_goes_to_page1_after_a_page0_read(self):
        self.tr.log.clear()
        self.mb.write_page1(nb.page1_payload(1))
        self.mb.write_page1(nb.page1_payload(2))
        self.assertEqual(self.tr.log, [("R", BLOCK), ("W", BLOCK + 512)] * 2)
        self.assertEqual(struct.unpack_from("<I", self.tr.mem[BLOCK + 512])[0], 2)

    def test_refuses_after_magic_mismatch_and_stays_refused(self):
        self.mb.write_page1(nb.page1_payload(1))
        self.tr.put_word(BLOCK, 0)                 # device cleared the magic
        n = len(self.writes())
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(2))
        self.tr.put_word(BLOCK, nb.NCLK_MAGIC)     # even if it reappears
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(3))
        self.assertEqual(len(self.writes()), n)

    def test_refuses_after_version_mismatch(self):
        self.tr.put_word(BLOCK + 8, nb.NCLK_VERSION - 1)
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(1))
        self.assertEqual(self.writes(), [])

    def test_refuses_after_nonce_mismatch(self):
        self.tr.put_word(BLOCK + 4, NONCE ^ 1)     # a new app instance
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(1))
        self.assertEqual(self.writes(), [])

    def test_refuses_nonce_that_differs_only_in_one_upper_byte(self):
        # A guard comparing only the low byte (or low half) would pass these.
        for flip in (0x00000100, 0x00010000, 0x01000000, 0x80000000):
            with self.subTest(flip=hex(flip)):
                tr = make_device()
                mb = nb.Mailbox.discover(tr, clock=Clock(), sleep=lambda s: None)
                tr.put_word(BLOCK + 4, NONCE ^ flip)
                with self.assertRaises(nb.GuardError):
                    mb.write_page1(nb.page1_payload(1))
                self.assertNotIn("W", [op for op, _ in tr.log])

    def test_refuses_when_heartbeat_stops(self):
        self.mb.write_page1(nb.page1_payload(1))
        self.tr.tick_heartbeat = False             # app torn down, block not yet freed
        self.clock.t += 0.1
        self.mb.write_page1(nb.page1_payload(2))   # first frozen read starts the clock
        self.clock.t += 0.3
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(3))
        self.assertEqual(len(self.writes()), 2)

    def test_refuses_when_page0_read_fails(self):
        def boom(addr):
            raise nb.LinkError("usb gone")
        self.tr.read = boom
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(1))
        self.assertEqual(self.writes(), [])

    def test_failed_page0_read_latches(self):
        # After one failed read the mailbox stays refused, even once reads
        # work again and page 0 looks perfect.
        real = self.tr.read

        def boom(addr):
            raise nb.LinkError("usb gone")
        self.tr.read = boom
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(1))
        self.tr.read = real
        self.assertEqual(nb.parse_page0(real(BLOCK)[0])["magic"], nb.NCLK_MAGIC)
        with self.assertRaises(nb.GuardError):
            self.mb.write_page1(nb.page1_payload(2))
        self.assertIn("page 0 read failed", self.mb.refused)
        self.assertEqual(self.writes(), [])

    def test_rejects_partial_sector(self):
        with self.assertRaises(ValueError):
            self.mb.write_page1(b"\0" * 4)
        self.assertEqual(self.writes(), [])

    def _write_fails_once(self, exc):
        real = self.tr.write
        calls = []

        def failing(page0, nonce, data):
            calls.append(page0)
            if len(calls) == 1:
                raise exc
            return real(page0, nonce, data)
        self.tr.write = failing
        with self.assertRaises(type(exc)):
            self.mb.write_page1(nb.page1_payload(1))
        with self.assertRaises(nb.GuardError):      # page 0 still looks fine
            self.mb.write_page1(nb.page1_payload(2))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.writes(), [])

    def test_helper_refusal_latches(self):
        self._write_fails_once(nb.GuardError("helper refused: guard"))

    def test_write_error_latches(self):
        self._write_fails_once(nb.LinkError("write: ERR scsi"))


class LivenessTests(unittest.TestCase):
    def test_no_write_until_heartbeat_seen_to_move(self):
        tr = make_device()
        tr.tick_heartbeat = False
        clock = Clock()
        mb = nb.Mailbox(tr, BLOCK, NONCE, clock=clock)
        for _ in range(3):                       # same heartbeat, no time passes
            with self.assertRaises(nb.NotLive):
                mb.write_page1(nb.page1_payload(1))
        self.assertNotIn("W", [op for op, _ in tr.log])
        self.assertIsNone(mb.refused)            # not latched: the app may be starting
        tr.tick_heartbeat = True                 # the app's frame loop runs
        mb.write_page1(nb.page1_payload(2))
        self.assertEqual([a for op, a in tr.log if op == "W"], [BLOCK + 512])

    def test_discover_refuses_a_frozen_block(self):
        tr = make_device()
        tr.tick_heartbeat = False
        with self.assertRaises(nb.GuardError):
            nb.Mailbox.discover(tr, clock=Clock(), sleep=lambda s: None)
        self.assertNotIn("W", [op for op, _ in tr.log])


class DiscoveryTests(unittest.TestCase):
    def test_no_publication(self):
        with self.assertRaises(nb.LinkError):
            nb.Mailbox.discover(make_device(publish=False))

    def test_freed_block_is_not_used(self):
        tr = make_device(extra=[("NCLKFREE", BLOCK, NONCE)])
        with self.assertRaises(nb.LinkError):
            nb.Mailbox.discover(tr, sleep=lambda s: None)

    def test_discovery_with_wrong_magic_refuses(self):
        tr = make_device()
        tr.put_word(BLOCK, 0x12345678)
        with self.assertRaises(nb.GuardError):
            nb.Mailbox.discover(tr, sleep=lambda s: None)
        self.assertNotIn("W", [op for op, _ in tr.log])

    def test_rejects_unaligned_or_out_of_range_address(self):
        for bad in (BLOCK + 4, 0x07FFFE00, 0x0BFFFE00, 0x0C000000):
            with self.assertRaises(nb.LinkError):
                nb.Mailbox(FakeTransport(), bad, NONCE)

    def test_newest_publication_wins(self):
        newer = BLOCK + 0x1000
        tr = make_device(extra=[("NCLKFREE", BLOCK, NONCE), ("NCLK", newer, 7)])
        self.assertEqual(nb.find_published(nb.trace_entries(tr)), (newer, 7))


if __name__ == "__main__":
    unittest.main()
