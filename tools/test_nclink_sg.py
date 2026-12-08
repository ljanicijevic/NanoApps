"""Device-free tests for tools/macos/nclink_sg.c: command parsing and the
write guard, plus nclink_bench.HelperTransport speaking to the helper.

The helper is compiled with -DNCLINK_SG_TEST, which swaps IOKit for a
simulated 2 MiB RAM window at 0x0A500000 and logs every write to stderr as
"WRITE <addr>"; a write outside the window aborts. No iPod is touched.

    python3 -m unittest tools/test_nclink_sg.py
"""
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nclink_bench as nb  # noqa: E402

SRC = os.path.join(HERE, "macos", "nclink_sg.c")
PAGE0 = 0x0A5CB400
NONCE = 0x67B41602
CC = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")


def header(magic=nb.NCLK_MAGIC, nonce=NONCE, version=nb.NCLK_VERSION):
    return struct.pack("<3I", magic, nonce, version).ljust(512, b"\0")


def seed(addr, data):
    return b"S %x\n" % addr + data


def write(page0, nonce, data):
    return b"W %x %x\n" % (page0, nonce) + data


@unittest.skipUnless(CC, "no C compiler")
class HelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.bin = os.path.join(cls.tmp, "nclink_sg_test")
        base = [CC, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror",
                "-DNCLINK_SG_TEST", "-o", cls.bin, SRC]
        san = ["-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"]
        if subprocess.run(base[:1] + san + base[1:], capture_output=True).returncode:
            subprocess.run(base, check=True)       # no sanitizer runtime here

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_helper(self, stdin):
        p = subprocess.run([self.bin, "auto"], input=stdin, capture_output=True, timeout=30)
        writes = [int(l.split()[1], 16) for l in p.stderr.decode().splitlines()
                  if l.startswith("WRITE ")]
        self.assertNotIn("Sanitizer", p.stderr.decode())
        return p.returncode, p.stdout, writes

    def replies(self, out):
        return [l for l in out.split(b"\n") if l[:2] in (b"OK", b"RE", b"ER")]

    def test_valid_write_lands_on_page1_only(self):
        data = bytes(range(256)) * 2
        rc, out, writes = self.run_helper(seed(PAGE0, header()) + write(PAGE0, NONCE, data)
                                          + b"R %x\n" % (PAGE0 + 512) + b"Q\n")
        self.assertEqual(rc, 0)
        self.assertEqual(writes, [PAGE0 + 512])
        self.assertIn(data, out)

    def test_guard_refusals(self):
        cases = {
            "wrong nonce": (header(), NONCE ^ 1, b"REFUSED guard"),
            "zero nonce": (header(nonce=0), 0, b"REFUSED nonce"),
            "wrong magic": (header(magic=0), NONCE, b"REFUSED guard"),
            "wrong version": (header(version=1), NONCE, b"REFUSED guard"),
        }
        for name, (hdr, nonce, want) in cases.items():
            with self.subTest(name):
                rc, out, writes = self.run_helper(seed(PAGE0, hdr) + write(PAGE0, nonce, bytes(512))
                                                  + b"Q\n")
                self.assertEqual(rc, 0)
                self.assertEqual(writes, [])
                self.assertTrue(self.replies(out)[-1].startswith(want), out)

    def test_address_refusals(self):
        for page0 in (PAGE0 + 4, 0x07FFFE00, 0x0BFFFE00):
            with self.subTest(hex(page0)):
                rc, out, writes = self.run_helper(write(page0, NONCE, bytes(512)) + b"Q\n")
                self.assertEqual((rc, writes), (0, []))
                self.assertIn(b"REFUSED address", out)

    def test_malformed_lines_end_the_helper(self):
        payload = write(PAGE0, NONCE, bytes(512))       # would be a valid write if parsed
        bad = {
            "nine hex digits": b"W 10a5cb400 %x\n" % NONCE,
            "sign": b"W -a5cb400 %x\n" % NONCE,
            "0x prefix": b"W 0xa5cb400 %x\n" % NONCE,
            "missing nonce": b"W %x\n" % PAGE0,
            "trailing token": b"W %x %x 1\n" % (PAGE0, NONCE),
            "no space": b"W%x %x\n" % (PAGE0, NONCE),
            "line over 255 bytes": b"W %x %x" % (PAGE0, NONCE) + b" " * 300 + b"\n",
            "NUL in line": b"W %x\0 %x\n" % (PAGE0, NONCE),
            "unknown command": b"X 1\n",
            "malformed read": b"R zz\n",
        }
        for name, line in bad.items():
            with self.subTest(name):
                rc, out, writes = self.run_helper(seed(PAGE0, header()) + line + payload)
                self.assertEqual(rc, 3, out)
                self.assertEqual(writes, [])

    def test_payload_is_never_parsed(self):
        inner = write(PAGE0, NONCE, b"")                 # "W <page0> <nonce>\n" as data
        data = (inner * 40)[:512]
        rc, out, writes = self.run_helper(seed(PAGE0, header()) + write(PAGE0, NONCE, data)
                                          + b"Q\n")
        self.assertEqual((rc, writes), (0, [PAGE0 + 512]))

    def test_short_payload(self):
        rc, out, writes = self.run_helper(seed(PAGE0, header()) + write(PAGE0, NONCE, b"x" * 100))
        self.assertEqual((rc, writes), (3, []))

    def test_read_range(self):
        rc, out, writes = self.run_helper(b"R 7fffe00\nR c000000\nR bfffe00\nR 8000001\nQ\n")
        self.assertEqual(rc, 0)
        self.assertEqual(out.count(b"ERR range"), 4)

    def test_helper_transport_against_helper(self):
        tr = nb.HelperTransport("auto", binary=self.bin)
        try:
            tr.p.stdin.write(seed(PAGE0, header()))
            tr.p.stdin.flush()
            self.assertEqual(tr.p.stdout.readline(), b"OK\n")
            data = bytes(range(256)) * 2
            tr.write(PAGE0, NONCE, data)
            self.assertEqual(tr.read(PAGE0 + 512)[0], data)
            with self.assertRaises(nb.GuardError):
                tr.write(PAGE0, NONCE ^ 1, data)
            with self.assertRaises(nb.LinkError):
                tr.read(0x0C000000)
        finally:
            tr.close()
        self.assertEqual(tr.p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
