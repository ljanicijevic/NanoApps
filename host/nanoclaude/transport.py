"""Host transports: how the daemon reads and writes iPod RAM.

A transport moves whole 512-byte sectors. It knows nothing about frames; the
daemon does all protocol work through the ncproto binding.

    read(address, size)          any bytes (the transport reads whole sectors)
    write_page(address, data)    one whole, 512-byte-aligned sector
    bind_mailbox(address, nonce) tell the transport which mailbox writes go to
    find_mailbox()               newest NCMB publication in the trace ring

Safety (HANDOFF-nanoclaude.md, Safety rails; docs/protocol.md section 9.2):
the daemon never calls write_page itself. It writes host sectors only through
``ncproto.HostWriter.flush()``, whose ``write_sector`` callback is the only
caller of write_page. Each write is preceded by its own page 0 read that
passed the magic/version/nonce check and the heartbeat liveness check.

UsbTransport adds a second, independent guard inside the native helper
(tools/macos/ncmb_sg.c): the helper itself re-reads page 0 immediately before
every write, checks magic, version, page count and nonce, requires that it has
seen the heartbeat move within NCP_WRITE_LIVE_MS, and writes only to pages 1
to 7 of the mailbox it was bound to. Python code cannot ask it to write
anywhere else: it has no other write command.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
from pathlib import Path

from . import ncproto as n

SECTOR = n.PAGE_SIZE
RAM_LO, RAM_HI = 0x08000000, 0x0C000000   # 64 MiB SDRAM (sdk/hb_heap.c)

# The resident's boot report and trace ring (start: cmd_trace; docs/link.md).
BOOT_REPORT = 0x086C9B84
BOOT_MAGIC_OFF, BOOT_MAGIC = 0x2C, 0x32505452
TRACE_PTR_OFF = 0x150
TRACE_MAGIC = 0x48425452                  # 'HBTR'
TRACE_SLOTS = 256
TRACE_BYTES = 16 + 16 * TRACE_SLOTS
TRACE_LO = 0x08D00000
MAILBOX_TAG = "NCMB"


class TransportError(Exception):
    """The link failed. The transport is dead: the daemon must open a new one
    and run discovery again before any write (no silent reconnect)."""


class DiscoveryError(Exception):
    """The trace ring could not be read or makes no sense."""


def plausible_mailbox(address: int) -> bool:
    return (address % n.MAILBOX_ALIGN == 0
            and RAM_LO <= address <= RAM_HI - n.MAILBOX_SIZE)


def parse_trace_ring(data: bytes) -> list[tuple[str, int, int]]:
    """Entries of the resident's trace ring, oldest first, as (tag, v1, v2)."""
    if len(data) < TRACE_BYTES:
        raise DiscoveryError("short trace ring read")
    magic, idx, count, _ = struct.unpack_from("<IIII", data, 0)
    # The resident's own ring_valid() (sdk/hb_trace.c): magic, at least one
    # entry, write_idx < 256 and write_idx == count mod 256.
    if magic != TRACE_MAGIC or count == 0 or idx >= TRACE_SLOTS or count % TRACE_SLOTS != idx:
        raise DiscoveryError("trace ring header invalid")
    count = min(count, TRACE_SLOTS)
    out = []
    for k in range(count):
        slot = (idx - count + k) % TRACE_SLOTS
        o = 16 + 16 * slot
        tag = data[o:o + 8].rstrip(b" \0").decode("ascii", "replace")
        v1, v2 = struct.unpack_from("<II", data, o + 8)
        out.append((tag, v1, v2))
    return out


def newest_mailbox(entries) -> tuple[int, int] | None:
    """The newest NCMB (address, nonce) publication with a plausible address."""
    for tag, address, nonce in reversed(entries):
        if tag == MAILBOX_TAG:
            if nonce == 0 or not plausible_mailbox(address):
                return None
            return address, nonce
    return None


class Transport:
    """Interface. Subclasses implement read_sector, write_page and close."""

    def read_sector(self, address: int) -> bytes:
        raise NotImplementedError

    def read(self, address: int, size: int) -> bytes:
        """Read ``size`` bytes at ``address`` (whole sectors underneath)."""
        out = bytearray()
        base = address - address % SECTOR
        a = base
        while a < address + size:
            out += self.read_sector(a)
            a += SECTOR
        return bytes(out[address - base:address - base + size])

    def write_page(self, address: int, data: bytes) -> None:
        """Write one whole sector. Only HostWriter.flush() may call this."""
        raise NotImplementedError

    def bind_mailbox(self, address: int, nonce: int) -> None:
        """Called by the daemon at every attach, before any write."""

    def find_mailbox(self) -> tuple[int, int] | None:
        """Find the app's newest NCMB publication through the trace ring.

        Returns (address, nonce) or None. The caller must still read page 0
        and run ncproto.mailbox_check() before attaching."""
        report = self.read(BOOT_REPORT, TRACE_PTR_OFF + 4)
        if struct.unpack_from("<I", report, BOOT_MAGIC_OFF)[0] != BOOT_MAGIC:
            raise DiscoveryError("no boot report from the resident")
        ring = struct.unpack_from("<I", report, TRACE_PTR_OFF)[0]
        if ring % 16 or not TRACE_LO <= ring < RAM_HI - TRACE_BYTES:
            raise DiscoveryError(f"implausible trace ring pointer {ring:#x}")
        return newest_mailbox(parse_trace_ring(self.read(ring, TRACE_BYTES)))

    def close(self) -> None:
        pass


# ---- USB (macOS) -------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_SRC = REPO_ROOT / "tools" / "macos" / "ncmb_sg.c"
HELPER_BIN = REPO_ROOT / "build" / "ncmb_sg"


class HelperRefused(n.WriteRefused):
    """The native helper's own guard (or UsbTransport's address check)
    refused. ``code`` is None only for a stale heartbeat (transient, as in
    LivenessGuard); anything else is permanent for this mailbox."""

    def __init__(self, reason: str, code: int | None = n.E_ARG):
        super().__init__(reason, code)


_REFUSAL_CODES = {b"magic": n.E_MAGIC, b"version": n.E_VERSION, b"nonce": n.E_NONCE,
                  b"stale": None}


def _refusal(what: str, head: list[bytes]) -> HelperRefused:
    kind = head[1] if len(head) > 1 else b""
    if kind == b"latched" and len(head) > 2:
        kind = head[2]                     # the check that latched it
    code = _REFUSAL_CODES.get(kind, n.E_ARG)
    return HelperRefused(f"helper refused {what}: " + b" ".join(head[1:]).decode("ascii", "replace"),
                         code)


class UsbTransport(Transport):
    """The iPod over USB, through one persistent SCSI session.

    Talks to tools/macos/ncmb_sg, which opens the iPod's SCSI user client once
    (in the ejected state, as docs/link.md measured) and serves sector reads
    and guarded sector writes over a pipe. Nothing is opened or built until
    the object is created, so importing this module never touches a device.

    Reads use the ejected-state read command (c6 98 02 through the SCSI user
    client, the same command `peek_ejected` uses). Discovery reads the trace
    ring through it; it never runs `./start trace`, which would put an
    ejected iPod into Connected mode and close the app.

    No silent reconnect: any link failure raises TransportError and the
    helper exits. The daemon then needs a new UsbTransport and a new
    discovery before it may write again.
    """

    def __init__(self, dev: str = "auto", binary: str | os.PathLike | None = None):
        if binary is None:
            if sys.platform != "darwin":
                raise TransportError("UsbTransport needs macOS (tools/macos/ncmb_sg.c)")
            self.build()
            binary = HELPER_BIN
        self.binary = str(binary)
        self.bound: tuple[int, int] | None = None
        self.dead = False
        self.p = subprocess.Popen([self.binary, dev], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE)
        if self.p.stdout.readline().strip() != b"READY":
            self._die()
            raise TransportError("ncmb_sg did not open the iPod")

    @staticmethod
    def build() -> None:
        """Build the helper into build/ (once, and again when the source changes)."""
        if HELPER_BIN.is_file() and HELPER_BIN.stat().st_mtime >= HELPER_SRC.stat().st_mtime:
            return
        HELPER_BIN.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["xcrun", "clang", "-std=c11", "-O2", "-Wall", "-Wextra",
                        "-Wno-deprecated-declarations",
                        "-framework", "IOKit", "-framework", "CoreFoundation",
                        "-o", str(HELPER_BIN), str(HELPER_SRC)], check=True)

    # -- plumbing
    def _die(self) -> None:
        self.dead = True
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()

    def _command(self, line: bytes, data: bytes = b"") -> list[bytes]:
        if self.dead:
            raise TransportError("link is closed; open a new transport and rediscover")
        try:
            self.p.stdin.write(line + data)
            self.p.stdin.flush()
            head = self.p.stdout.readline()
        except (BrokenPipeError, OSError) as e:
            self._die()
            raise TransportError(f"ncmb_sg pipe: {e}") from None
        if not head.endswith(b"\n"):
            self._die()
            raise TransportError("ncmb_sg exited")
        return head.split()

    # -- Transport
    def read_sector(self, address: int) -> bytes:
        head = self._command(b"R %x\n" % address)
        if head[:1] != [b"OK"]:
            self._lost(b" ".join(head).decode("ascii", "replace"))
        data = self.p.stdout.read(SECTOR)
        if len(data) != SECTOR:
            self._die()
            raise TransportError("short read from ncmb_sg")
        return data

    def bind_mailbox(self, address: int, nonce: int) -> None:
        self.bound = None
        if not plausible_mailbox(address) or not nonce:
            raise HelperRefused(f"implausible mailbox {address:#x} nonce {nonce:#x}")
        head = self._command(b"M %x %x\n" % (address, nonce))
        if head[:1] == [b"REFUSED"]:
            raise _refusal("mailbox", head)
        if head[:1] != [b"OK"]:
            self._lost(b" ".join(head).decode("ascii", "replace"))
        self.bound = (address, nonce)

    def write_page(self, address: int, data: bytes) -> None:
        if len(data) != SECTOR:
            raise ValueError("write_page takes exactly one 512-byte sector")
        if self.bound is None:
            raise HelperRefused("no mailbox bound")
        page0, _ = self.bound
        k, rem = divmod(address - page0, SECTOR)
        if rem or not 1 <= k < n.MAILBOX_PAGES:
            raise HelperRefused(f"{address:#x} is not a host page of the bound mailbox")
        head = self._command(b"W %x\n" % k, bytes(data))
        if head[:1] == [b"REFUSED"]:
            raise _refusal("write", head)
        if head[:1] != [b"OK"]:
            self._lost(b" ".join(head).decode("ascii", "replace"))

    def _lost(self, why: str) -> None:
        self._die()
        raise TransportError(f"ncmb_sg: {why}")

    def close(self) -> None:
        if self.p.poll() is None:
            try:
                self.p.stdin.write(b"Q\n")
                self.p.stdin.flush()
                self.p.wait(timeout=5)
            except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                self.p.kill()
                self.p.wait()
        self.dead = True
        for f in (self.p.stdin, self.p.stdout):
            try:
                f.close()
            except OSError:
                pass
