"""A file-backed fake iPod for tests and for `run --fake PATH`.

Two parts:

- ``SimApp`` plays the NanoClaude app on any device memory: it allocates a
  mailbox in the fake heap, publishes ``NCMB`` in the fake trace ring, and on
  every simulated UI frame polls, receives, sends and commits through the
  ncproto binding (the same C code as the real app). It sends ``HELLO``,
  ``PROMPT`` (split with ``NCP_F_MORE``), ``CANCEL`` and ``PING``, answers
  ``PING`` and ``DEBUG_SCREENSHOT``, obeys ``DEBUG_INJECT``, and records every
  frame the host sends.
- ``FakeDevice`` is a ``Transport`` over a file that holds the fake RAM: the
  resident's boot report, its trace ring and a 64 KiB heap, at the addresses
  the real iPod uses. The simulated app runs a frame whenever its frame time
  has come, checked on every transport call, so a virtual clock makes tests
  deterministic.

The fake's guard: a host write that is not one whole sector inside pages 1 to
7 of the current, bound mailbox raises ``FakeGuardError`` (and sets
``guard_fired``). A write that is inside but lands while page 0 does not show
the session the host bound to, or while the app's frame loop has been stopped
for longer than the write window, is counted in ``unsafe_writes``. Tests
assert both stay at zero.
"""

from __future__ import annotations

import os
import secrets
import struct
import time
from pathlib import Path

from . import ncproto as n
from .transport import (BOOT_MAGIC, BOOT_MAGIC_OFF, BOOT_REPORT, MAILBOX_TAG, SECTOR,
                        TRACE_MAGIC, TRACE_PTR_OFF, TRACE_SLOTS, Transport)

# Fake RAM: (base address, size). The file is these regions back to back.
BOOT_BASE, BOOT_SIZE = 0x086C9A00, 0x400
TRACE_RING = 0x0983D350                      # as measured on the real iPod (docs/link.md)
TRACE_BASE, TRACE_SIZE = 0x0983D200, 0x1200
HEAP_BASE, HEAP_SIZE = 0x0A5C0000, 0x10000   # 16 mailbox slots
REGIONS = ((BOOT_BASE, BOOT_SIZE), (TRACE_BASE, TRACE_SIZE), (HEAP_BASE, HEAP_SIZE))
FILE_SIZE = sum(size for _, size in REGIONS)

DEFAULT_CAPS = n.CAP_DEBUG_INJECT | n.CAP_DEBUG_SCREENSHOT
FRAME_S = 0.0084                             # the app's measured frame interval


class FakeGuardError(AssertionError):
    """The host wrote page 0, outside the mailbox, or not a whole sector.
    Deliberately not a TransportError: the daemon must never swallow it."""


class FileMemory:
    """Fake iPod RAM kept in a file. Unmapped addresses read as zero; a
    store outside the regions raises."""

    def __init__(self, path: str | os.PathLike, create: bool = True):
        self.path = Path(path)
        if create or not self.path.exists() or self.path.stat().st_size != FILE_SIZE:
            with open(self.path, "wb") as f:
                f.truncate(FILE_SIZE)
        self.fd = os.open(self.path, os.O_RDWR)

    def _locate(self, address: int, size: int):
        off = 0
        for base, length in REGIONS:
            if base <= address and address + size <= base + length:
                return off + address - base
            off += length
        return None

    def read(self, address: int, size: int) -> bytes:
        out = bytearray()
        a = address
        while a < address + size:
            chunk = min(SECTOR - a % SECTOR, address + size - a)
            pos = self._locate(a, chunk)
            out += os.pread(self.fd, chunk, pos) if pos is not None else bytes(chunk)
            a += chunk
        return bytes(out)

    def write(self, address: int, data: bytes) -> None:
        pos = self._locate(address, len(data))
        if pos is None:
            raise FakeGuardError(f"store outside fake RAM at {address:#x}")
        os.pwrite(self.fd, bytes(data), pos)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def install_resident(mem) -> None:
    """Boot report and a trace ring with one entry, as the NanoApps resident leaves them."""
    report = bytearray(TRACE_PTR_OFF + 4)
    struct.pack_into("<I", report, BOOT_MAGIC_OFF, BOOT_MAGIC)
    struct.pack_into("<I", report, TRACE_PTR_OFF, TRACE_RING)
    mem.write(BOOT_REPORT, bytes(report))
    mem.write(TRACE_RING, struct.pack("<IIII", TRACE_MAGIC, 0, 0, 0))
    trace_log(mem, "BOOT", 0, 0)             # the resident logs before any app runs


def trace_log(mem, tag: str, v1: int, v2: int) -> None:
    """hb_trace_log() into the fake ring."""
    magic, idx, count, seq = struct.unpack("<IIII", mem.read(TRACE_RING, 16))
    entry = tag.encode("ascii")[:8].ljust(8, b"\0") + struct.pack("<II", v1, v2)
    mem.write(TRACE_RING + 16 + 16 * idx, entry)
    mem.write(TRACE_RING, struct.pack("<IIII", magic, (idx + 1) % TRACE_SLOTS, count + 1, seq))


class SimApp:
    """The iPod app's side of the protocol, driven by a clock."""

    def __init__(self, mem, clock=time.monotonic, caps: int = DEFAULT_CAPS,
                 frame_s: float = FRAME_S, name: bytes = b"fakedev/0.1"):
        self.mem = mem
        self.clock = clock
        self.caps = caps
        self.frame_s = frame_s
        self.name = name
        self.session: n.Session | None = None
        self.address: int | None = None
        self.nonce: int | None = None
        self.running = False
        self.next_frame = 0.0
        self.last_frame_t: float | None = None
        self.next_slot = 0
        self.frames_run = 0
        # what the user does
        self.pending_prompts: list[str] = []
        # records
        self.received: list[n.Frame] = []      # every host frame delivered, in order
        self.transcripts: dict[int, str] = {}
        self.ends: list[tuple[int, int]] = []  # (xid, END status) for the current xid
        self.errors: list[tuple[int, int, str]] = []
        self.dropped: list[n.Frame] = []       # TEXT_DELTA / END for another xid
        self.screenshots: list[int] = []
        self.pings: list[int] = []             # PING replies received
        self.composer = ""
        self.sessions = 0                      # NEW_PEER count
        self.detached = False
        self.corrupt = 0
        self.rejected: list[int] = []
        self._reset_exchange()

    # -- lifecycle
    def _reset_exchange(self):
        self.out: list[n.Frame] = []
        self.xid = 0
        self.open_xid: int | None = None
        self.peer_hello = False
        self.inject_buf = ""

    def launch(self, address: int | None = None, nonce: int | None = None,
               publish: bool = True) -> tuple[int, int]:
        """Start the app: dev_init on a mailbox block, publish NCMB."""
        if address is None:
            address = HEAP_BASE + self.next_slot * n.MAILBOX_SIZE
            self.next_slot = (self.next_slot + 1) % (HEAP_SIZE // n.MAILBOX_SIZE)
        self.address = address
        self.nonce = nonce or (secrets.randbits(32) or 1)
        self.session = n.Session.device(self.nonce, self.caps)
        self.mem.write(address, self.session.page0)
        self.mem.write(address + n.HOST_AREA_OFF, bytes(n.HOST_AREA_SIZE))
        self._reset_exchange()
        self.pending_prompts = []
        self.detached = False
        if publish:
            trace_log(self.mem, MAILBOX_TAG, address, self.nonce)
        self.running = True
        self.next_frame = self.clock()
        return address, self.nonce

    def exit(self, teardown: bool = False) -> None:
        """The app exits: its frame loop stops at once. ``teardown`` also runs
        prepare_unload, which clears the magic."""
        self.running = False
        if teardown:
            self.teardown()

    def teardown(self) -> None:
        if self.session is not None:
            self.session.teardown()
            self.mem.write(self.address, self.session.page0)

    # -- user actions
    def prompt(self, text: str) -> None:
        """Type and send a prompt (goes out once the session is up and no
        exchange is open)."""
        self.pending_prompts.append(text)

    def cancel(self) -> int | None:
        """Tap stop: CANCEL the open exchange."""
        xid = self.open_xid
        if xid is None:
            return None
        self.out = [f for f in self.out if not (f.type == n.T_PROMPT and f.ref == xid)]
        self.out.append(n.Frame(n.T_CANCEL, ref=xid))
        self.open_xid = None
        return xid

    def ping(self, token: int) -> None:
        self.out.append(n.Frame(n.T_PING, ref=token))

    # -- frames
    def tick(self) -> None:
        if self.running and self.clock() >= self.next_frame:
            self.frame()
            self.next_frame = self.clock() + self.frame_s

    def frame(self) -> None:
        s = self.session
        s.load_host_area(self.mem.read(self.address + n.HOST_AREA_OFF, n.HOST_AREA_SIZE))
        r = s.dev_poll()
        if r == n.NEW_PEER:
            self.sessions += 1
            self.detached = False
            if self.open_xid is not None:
                self.ends.append((self.open_xid, -1))     # ended locally
            self._reset_exchange()
            self.out.append(n.Frame(n.T_HELLO, self.name))
        elif r == n.E_DETACHED:
            self.detached = True
        if r in (n.OK, n.NEW_PEER):
            while True:
                code, f = s.recv()
                if code == n.OK:
                    self._handle(f)
                elif code in n.REJECTED:
                    self.rejected.append(code)
                    err = n.ERR_UNSUPPORTED if code == n.E_UNSUPPORTED else n.ERR_PROTOCOL
                    self.out.append(n.Frame(n.T_ERROR, b"rejected", ref=f.seq, arg=err))
                else:
                    if code == n.E_CORRUPT:
                        self.corrupt += 1
                    break
            self._start_prompt()
            while self.out:
                try:
                    s.send(self.out[0])
                except n.NcprotoError:
                    break                     # ring full (or not attached): retry next frame
                self.out.pop(0)
        s.commit()
        self.mem.write(self.address, s.page0)
        self.frames_run += 1
        self.last_frame_t = self.clock()

    def _start_prompt(self) -> None:
        if not self.pending_prompts or self.open_xid is not None or not self.peer_hello:
            return
        text = self.pending_prompts.pop(0)
        self.xid += 1
        self.open_xid = self.xid
        self.transcripts[self.xid] = ""
        parts = n.chunk_utf8(text.encode("utf-8")) or [b""]
        for i, part in enumerate(parts):
            more = n.F_MORE if i < len(parts) - 1 else 0
            self.out.append(n.Frame(n.T_PROMPT, part, flags=more, ref=self.xid))

    def _handle(self, f: n.Frame) -> None:
        self.received.append(f)
        t = f.type
        if t == n.T_HELLO:
            self.peer_hello = True
        elif t == n.T_TEXT_DELTA:
            if f.ref == self.open_xid:
                self.transcripts[f.ref] += f.text
            else:
                self.dropped.append(f)
        elif t == n.T_END:
            if f.ref == self.open_xid:
                self.ends.append((f.ref, f.arg))
                self.open_xid = None
            else:
                self.dropped.append(f)
        elif t == n.T_ERROR:
            self.errors.append((f.ref, f.arg, f.text))
        elif t == n.T_PING:
            if f.flags & n.F_REPLY:
                self.pings.append(f.ref)
            else:
                self.out.append(n.Frame(n.T_PING, f.payload, flags=n.F_REPLY, ref=f.ref))
        elif t == n.T_DEBUG_INJECT:
            self.inject_buf += f.text
            if not f.flags & n.F_MORE:
                self.composer, self.inject_buf = self.inject_buf, ""
                if f.arg & n.INJECT_SEND:
                    self.prompt(self.composer)
                    self.composer = ""
        elif t == n.T_DEBUG_SCREENSHOT:
            self.screenshots.append(f.ref)
            path = f"/Data/NanoClaude/fake-{len(self.screenshots)}.png".encode()
            self.out.append(n.Frame(n.T_DEBUG_SCREENSHOT, path, flags=n.F_REPLY, ref=f.ref))

    @property
    def end_statuses(self) -> list[int]:
        return [status for _, status in self.ends]


class FakeDevice(Transport):
    """A Transport over FileMemory, with SimApp running inside it."""

    def __init__(self, path: str | os.PathLike, *, clock=time.monotonic, sleep=time.sleep,
                 latency: float = 0.0, caps: int = DEFAULT_CAPS, launch: bool = True,
                 frame_s: float = FRAME_S):
        self.mem = FileMemory(path, create=True)
        install_resident(self.mem)
        self.clock = clock
        self.sleep = sleep
        self.latency = latency
        self.app = SimApp(self.mem, clock=clock, caps=caps, frame_s=frame_s)
        self.reads = 0
        self.writes: list[tuple[float, int]] = []
        self.guard_fired: list[str] = []
        self.unsafe_writes: list[str] = []
        self.bound: tuple[int, int] | None = None
        self.hooks: list = []            # hook(device, "read" | "write") before every call
        self.calls = 0
        if launch:
            self.app.launch()

    def _call(self, kind: str) -> None:
        if self.latency:
            self.sleep(self.latency)
        self.calls += 1
        self.app.tick()
        for hook in list(self.hooks):
            hook(self, kind)

    # -- Transport
    def read_sector(self, address: int) -> bytes:
        self._call("read")
        self.reads += 1
        return self.mem.read(address, SECTOR)

    def bind_mailbox(self, address: int, nonce: int) -> None:
        self.bound = (address, nonce)

    def write_page(self, address: int, data: bytes) -> None:
        self._call("write")
        app = self.app
        why = None
        if len(data) != SECTOR or address % SECTOR:
            why = f"not a whole sector at {address:#x} ({len(data)} bytes)"
        elif app.address is None or self.bound is None or self.bound[0] != app.address:
            why = f"write at {address:#x} without a bound current mailbox"
        elif address == app.address:
            why = f"write to page 0 at {address:#x}"
        elif not app.address + n.HOST_AREA_OFF <= address < app.address + n.MAILBOX_SIZE:
            why = f"write at {address:#x} outside the mailbox at {app.address:#x}"
        if why:
            self.guard_fired.append(why)
            raise FakeGuardError(why)
        page0 = self.mem.read(app.address, SECTOR)
        stale = n.WRITE_LIVE_MS / 1000 + self.latency + 0.02
        if n.write_ok(page0, self.bound[1])[0] != n.OK:
            self.unsafe_writes.append(f"page 0 does not show nonce {self.bound[1]:#x}")
        elif not app.running and self.clock() - (app.last_frame_t or 0) > stale:
            self.unsafe_writes.append("app frame loop stopped beyond the write window")
        self.writes.append((self.clock(), address))
        self.mem.write(address, data)

    def close(self) -> None:
        self.mem.close()
