"""Tests for the transport interface and trace-ring discovery
(host/nanoclaude/transport.py). No device: a dict-backed RAM stands in."""

import struct
import unittest

from nanoclaude import ncproto as n
from nanoclaude import transport as t

from tests.test_daemon_support import build_ncproto


def setUpModule():
    build_ncproto()


class DictRam(t.Transport):
    def __init__(self):
        self.mem = {}
        self.sector_reads = []

    def poke(self, addr, data):
        for i, b in enumerate(data):
            self.mem[addr + i] = b

    def read_sector(self, address):
        assert address % 512 == 0
        self.sector_reads.append(address)
        return bytes(self.mem.get(address + i, 0) for i in range(512))


def ring(entries, idx=None):
    data = bytearray(t.TRACE_BYTES)
    for k, (tag, v1, v2) in enumerate(entries):
        o = 16 + 16 * (k % 256)
        data[o:o + 16] = tag.encode().ljust(8, b"\0") + struct.pack("<II", v1, v2)
    if idx is None:
        idx = len(entries) % 256
    struct.pack_into("<IIII", data, 0, t.TRACE_MAGIC, idx, len(entries), 1)
    return bytes(data)


class TransportTest(unittest.TestCase):
    def test_read_spans_sectors_unaligned(self):
        ram = DictRam()
        ram.poke(0x0A000000 + 500, bytes(range(30)))
        self.assertEqual(ram.read(0x0A000000 + 500, 30), bytes(range(30)))
        self.assertEqual(ram.sector_reads, [0x0A000000, 0x0A000200])

    def test_interface_has_no_default_writer(self):
        with self.assertRaises(NotImplementedError):
            t.Transport().write_page(0x0A000200, bytes(512))

    def test_plausible_mailbox(self):
        self.assertTrue(t.plausible_mailbox(0x0A5CB400))
        for bad in (0x0A5CB401, 0x0A5CB500 - 0x80, 0x07FFFE00, 0x0BFFF200, 0):
            self.assertFalse(t.plausible_mailbox(bad), hex(bad))

    def test_parse_and_newest(self):
        entries = [("APPADD", 1, 2), ("NCMB", 0x0A5C0000, 7), ("PKAPP", 0, 0),
                   ("NCMB", 0x0A5C1000, 9), ("XEXIT", 0, 0)]
        parsed = t.parse_trace_ring(ring(entries))
        self.assertEqual(parsed, entries)
        self.assertEqual(t.newest_mailbox(parsed), (0x0A5C1000, 9))
        self.assertIsNone(t.newest_mailbox([("NCMB", 0x0A5C1000, 0)]))
        self.assertIsNone(t.newest_mailbox([("NCMB", 0x0A5C1001, 3)]))
        self.assertIsNone(t.newest_mailbox([("NCLK", 0x0A5C1000, 3)]))

    def test_wrapped_ring_oldest_first(self):
        entries = [("E", i, 0) for i in range(300)]
        data = bytearray(t.TRACE_BYTES)
        for i, (tag, v1, v2) in enumerate(entries):
            o = 16 + 16 * (i % 256)
            data[o:o + 16] = tag.encode().ljust(8, b"\0") + struct.pack("<II", v1, v2)
        struct.pack_into("<IIII", data, 0, t.TRACE_MAGIC, 300 % 256, 300, 1)
        parsed = t.parse_trace_ring(bytes(data))
        self.assertEqual([v1 for _, v1, _ in parsed], list(range(44, 300)))

    def test_bad_ring(self):
        """As the resident's ring_valid(): magic, count != 0, write_idx < 256,
        write_idx == count % 256."""
        with self.assertRaises(t.DiscoveryError):
            t.parse_trace_ring(bytes(t.TRACE_BYTES))              # no magic
        with self.assertRaises(t.DiscoveryError):
            t.parse_trace_ring(ring([]))                          # count 0
        one = [("NCMB", 0x0A5CB400, 1)]
        self.assertEqual(t.parse_trace_ring(ring(one)), one)
        for idx, count in ((256, 256), (2, 1), (0, 1), (5, 300)):
            with self.subTest(idx=idx, count=count):
                bad = bytearray(ring(one))
                struct.pack_into("<II", bad, 4, idx, count)
                with self.assertRaises(t.DiscoveryError):
                    t.parse_trace_ring(bytes(bad))

    def test_find_mailbox(self):
        ram = DictRam()
        with self.assertRaises(t.DiscoveryError):
            ram.find_mailbox()                       # no boot report
        ram.poke(t.BOOT_REPORT + t.BOOT_MAGIC_OFF, struct.pack("<I", t.BOOT_MAGIC))
        ram.poke(t.BOOT_REPORT + t.TRACE_PTR_OFF, struct.pack("<I", 0x0A000000 - 16))
        ram.poke(0x0A000000 - 16, ring([("NCMB", 0x0A5CB400, 0x1234)]))
        self.assertEqual(ram.find_mailbox(), (0x0A5CB400, 0x1234))
        ram.poke(t.BOOT_REPORT + t.TRACE_PTR_OFF, struct.pack("<I", 0x08000000))
        with self.assertRaises(t.DiscoveryError):
            ram.find_mailbox()                       # implausible ring pointer
        ram.poke(t.BOOT_REPORT + t.TRACE_PTR_OFF, struct.pack("<I", 0x0A000000 - 8))
        ram.poke(0x0A000000 - 8, ring([("NCMB", 0x0A5CB400, 0x1234)]))
        with self.assertRaises(t.DiscoveryError):
            ram.find_mailbox()                       # not 16-byte aligned

    def test_usb_transport_is_lazy(self):
        # Importing and referencing the class opens nothing; only the
        # constructor starts the helper, and it refuses off macOS.
        self.assertTrue(callable(t.UsbTransport))
        self.assertTrue(str(t.HELPER_SRC).endswith("tools/macos/ncmb_sg.c"))

    def test_constants_match_protocol(self):
        self.assertEqual(t.SECTOR, n.PAGE_SIZE)


if __name__ == "__main__":
    unittest.main()
