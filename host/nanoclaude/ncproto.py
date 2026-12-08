"""ctypes binding over lib/ncproto, the protocol core shared with the iPod app.

The daemon uses the same C code as the device, so framing, ring and sequence
logic exist in exactly one place. The normative description is
docs/protocol.md; the constants below mirror lib/ncproto/ncproto.h without
the ``NCP_`` prefix (host/tests/test_ncproto_binding.py checks they match).

Build the library first with ``make -C lib/ncproto shared``. Set
``NCPROTO_LIB`` to load it from somewhere else.

Typical host cycle (docs/protocol.md section 9.2)::

    # Attach with a fresh random epoch (new_epoch(), section 9.2 step 1).
    s = Session.host(page0=read(addr, 512), nonce=nonce)
    writer = HostWriter(s, read_page0=lambda: read(addr, 512),
                        write_sector=lambda off, block: write(addr + off, block))
    writer.flush()                             # every page of the host area
    while running:
        code = s.host_poll(read(addr, 512))
        if code in FATAL_HOST_POLL:            # latched in s.fatal; writer refuses
            rediscover()                       # new Session.host(), new HostWriter
        if code == E_TORN: continue            # write nothing this cycle
        frames, last = s.recv_all()
        if last in FATAL_RECV:                 # E_CORRUPT: latched like the above
            rediscover()
        ...
        s.send(Frame(T_TEXT_DELTA, b"...", ref=xid))
        s.commit()
        try:
            writer.flush()
        except WriteRefused as e:
            if e.permanent:                    # e.code set: this session is gone
                rediscover()
            # else (e.code None): heartbeat not seen moving yet. Transient:
            # keep polling; the next flush() sends what is still pending.

Never write host sectors any other way: HostWriter does the fresh page 0
read, the magic/version/nonce check, the epoch check, the heartbeat liveness
check and the write ordering for every sector, and refuses for good once the
session has failed. host_writes() is an unguarded helper, not a write path.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# ---- Constants (mirror ncproto.h) ------------------------------------------

PROTO_VERSION = 1

PAGE_SIZE = 512
MAILBOX_PAGES = 8
MAILBOX_SIZE = 4096
MAILBOX_ALIGN = 512

DEV_MAGIC = 0x424D434E
HOST_MAGIC = 0x5348434E

DEV_AREA_OFF = 0
DEV_AREA_SIZE = 512
HOST_AREA_OFF = 512
HOST_AREA_SIZE = 3584

HDR_SIZE = 64
DEV_HDR_OFF = 0
D2H_RING_OFF = 64
D2H_RING_SIZE = 448
H2D_RING_OFF = 512
H2D_RING_SIZE = 3520
HOST_HDR_OFF = 4032

HDR_MAGIC = 0
HDR_VERSION = 4
HDR_PAGES = 6
HDR_NONCE = 8
HDR_HEARTBEAT = 12
HDR_HEAD = 16
HDR_TAIL = 20
HDR_EPOCH = 24
HDR_RESERVED = 28
HDR_CRC = 60

FRAME_HDR_SIZE = 20
FRAME_TYPE = 0
FRAME_FLAGS = 1
FRAME_LEN = 2
FRAME_SEQ = 4
FRAME_REF = 8
FRAME_ARG = 12
FRAME_CRC = 16
MAX_PAYLOAD = 256
FRAME_MAX = 276

T_HELLO = 0x01
T_PROMPT = 0x02
T_TEXT_DELTA = 0x03
T_END = 0x04
T_ERROR = 0x05
T_CANCEL = 0x06
T_PING = 0x07
T_DEBUG_INJECT = 0x08
T_DEBUG_SCREENSHOT = 0x09

F_MORE = 0x01
F_REPLY = 0x02

CAP_DEBUG_INJECT = 0x0001
CAP_DEBUG_SCREENSHOT = 0x0002

INJECT_SEND = 0x0001

END_OK = 0
END_CANCELLED = 1
END_ERROR = 2
END_TRUNCATED = 3
END_REJECTED = 4

ERR_PROTOCOL = 1
ERR_VERSION = 2
ERR_UNSUPPORTED = 3
ERR_BACKEND = 4
ERR_BUSY = 5
ERR_TOO_LONG = 6
ERR_INTERNAL = 7

ROLE_DEVICE = 1
ROLE_HOST = 2

SEQ_OK = 0
SEQ_DUP = 1
SEQ_GAP = 2

DEV_COMMIT_MS = 50
WRITE_LIVE_MS = 200
HOST_COMMIT_MS = 1000
ATTACH_TIMEOUT_MS = 2000
PEER_TIMEOUT_MS = 5000
PING_INTERVAL_MS = 10000
TORN_RETRIES = 32
TORN_MIN_MS = 500
RETIRED_EPOCHS = 4
PROMPT_MAX = 4096

OK = 0
NEW_PEER = 1
E_ARG = -1
E_MAGIC = -2
E_VERSION = -3
E_NONCE = -4
E_TORN = -5
E_FULL = -6
E_EMPTY = -7
E_TOO_BIG = -8
E_TYPE = -9
E_FLAGS = -10
E_UTF8 = -11
E_CORRUPT = -12
E_DETACHED = -13
E_PENDING = -14
E_DIR = -15
E_UNSUPPORTED = -16
E_PROTO = -17

TYPE_NAMES = {
    T_HELLO: "HELLO", T_PROMPT: "PROMPT", T_TEXT_DELTA: "TEXT_DELTA",
    T_END: "END", T_ERROR: "ERROR", T_CANCEL: "CANCEL", T_PING: "PING",
    T_DEBUG_INJECT: "DEBUG_INJECT", T_DEBUG_SCREENSHOT: "DEBUG_SCREENSHOT",
}

CODE_NAMES = {
    OK: "OK", NEW_PEER: "NEW_PEER", E_ARG: "E_ARG",
    E_MAGIC: "E_MAGIC", E_VERSION: "E_VERSION", E_NONCE: "E_NONCE",
    E_TORN: "E_TORN", E_FULL: "E_FULL", E_EMPTY: "E_EMPTY",
    E_TOO_BIG: "E_TOO_BIG", E_TYPE: "E_TYPE", E_FLAGS: "E_FLAGS",
    E_UTF8: "E_UTF8", E_CORRUPT: "E_CORRUPT", E_DETACHED: "E_DETACHED",
    E_PENDING: "E_PENDING", E_DIR: "E_DIR", E_UNSUPPORTED: "E_UNSUPPORTED",
    E_PROTO: "E_PROTO",
}

# host_poll results after which the host must stop writing to this mailbox.
FATAL_HOST_POLL = frozenset({E_MAGIC, E_NONCE, E_VERSION, E_DETACHED, E_CORRUPT})

# recv results after which the host must stop writing and re-attach. The
# binding returns E_CORRUPT only once a frame position has stayed invalid for
# TORN_RETRIES polls and TORN_MIN_MS (docs/protocol.md section 8).
FATAL_RECV = frozenset({E_CORRUPT})

# recv results for a frame that was consumed but rejected (answer with ERROR).
REJECTED = frozenset({E_TYPE, E_DIR, E_FLAGS, E_UTF8, E_PROTO, E_UNSUPPORTED, E_VERSION})


class NcprotoError(Exception):
    """A library call failed. ``code`` is the NCP_E_* value."""

    def __init__(self, code: int, what: str = "", frame: "Frame | None" = None):
        self.code = code
        self.name = CODE_NAMES.get(code, str(code))
        self.frame = frame
        super().__init__(f"{what}: {self.name} ({code})" if what else f"{self.name} ({code})")


class WriteRefused(Exception):
    """The write guard refused a host write. Nothing was written by the
    refused step.

    - ``permanent`` True, ``code`` set: the session is over. ``code`` is
      E_MAGIC, E_VERSION or E_NONCE (page 0 no longer shows this session),
      E_DETACHED (the device acknowledged another host's epoch), or any code
      the session latched from host_poll/recv (``Session.fatal``). Stop
      writing to this address, rediscover and re-attach with a new Session.
    - ``permanent`` False, ``code`` None: transient. The device heartbeat has
      not been seen moving within WRITE_LIVE_MS (app busy, hung or exited).
      Keep polling; a later flush() writes what is pending once it moves.
    """

    def __init__(self, reason: str, code: int | None = None):
        self.code = code
        self.reason = reason
        super().__init__(reason)

    @property
    def permanent(self) -> bool:
        return self.code is not None


@dataclass
class Frame:
    type: int
    payload: bytes = b""
    flags: int = 0
    ref: int = 0
    arg: int = 0
    seq: int = 0

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8")

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type, f"0x{self.type:02x}")


# ---- Library loading --------------------------------------------------------

class _CFrame(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint8),
        ("flags", ctypes.c_uint8),
        ("len", ctypes.c_uint16),
        ("seq", ctypes.c_uint32),
        ("ref", ctypes.c_uint32),
        ("arg", ctypes.c_uint32),
        ("payload", ctypes.c_void_p),
    ]


class Info(ctypes.Structure):
    """Mirror of ncp_info."""

    _fields_ = [(name, ctypes.c_uint32) for name in (
        "role", "attached", "nonce", "epoch", "heartbeat", "peer_heartbeat",
        "peer_version", "peer_caps", "tx_free", "rx_used", "tx_seq", "rx_seq",
        "rx_torn", "hello_rx",
    )]

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name, _ in self._fields_}


REPO_ROOT = Path(__file__).resolve().parents[2]
LIB_DIR = REPO_ROOT / "lib" / "ncproto"


def library_path() -> Path:
    """Where the shared library is expected (``NCPROTO_LIB`` overrides)."""
    env = os.environ.get("NCPROTO_LIB")
    if env:
        return Path(env)
    name = "libncproto.dylib" if sys.platform == "darwin" else "libncproto.so"
    return LIB_DIR / "build" / name


_lib = None


def load() -> ctypes.CDLL:
    """Load (once) and type the shared library."""
    global _lib
    if _lib is not None:
        return _lib
    path = library_path()
    if not path.exists():
        raise OSError(f"{path} not found; build it with `make -C lib/ncproto shared`")
    lib = ctypes.CDLL(str(path))
    u8p = ctypes.POINTER(ctypes.c_uint8)
    u32p = ctypes.POINTER(ctypes.c_uint32)
    sp = ctypes.c_void_p
    fp = ctypes.POINTER(_CFrame)
    sigs = {
        "ncp_crc32": (ctypes.c_uint32, [ctypes.c_uint32, u8p, ctypes.c_size_t]),
        "ncp_utf8_valid": (ctypes.c_bool, [u8p, ctypes.c_size_t]),
        "ncp_utf8_cut": (ctypes.c_size_t, [u8p, ctypes.c_size_t, ctypes.c_size_t]),
        "ncp_seq_check": (ctypes.c_int, [u32p, ctypes.c_uint32, u32p]),
        "ncp_ring_used": (ctypes.c_uint32, [ctypes.c_uint32] * 3),
        "ncp_ring_free": (ctypes.c_uint32, [ctypes.c_uint32] * 3),
        "ncp_frame_check_dir": (ctypes.c_int, [ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint32]),
        "ncp_frame_seed": (ctypes.c_uint32, [ctypes.c_uint32, ctypes.c_uint32]),
        "ncp_frame_encode": (ctypes.c_int, [u8p, ctypes.c_size_t, fp, ctypes.c_uint32]),
        "ncp_frame_decode": (ctypes.c_int, [u8p, ctypes.c_size_t, fp, ctypes.c_uint32]),
        "ncp_mailbox_check": (ctypes.c_int, [u8p, ctypes.c_uint32]),
        "ncp_host_write_ok": (ctypes.c_int, [u8p, ctypes.c_uint32, u32p]),
        "ncp_dev_init": (ctypes.c_int, [sp, u8p, ctypes.c_uint32, ctypes.c_uint32]),
        "ncp_dev_poll": (ctypes.c_int, [sp]),
        "ncp_dev_teardown": (None, [sp]),
        "ncp_host_attach": (ctypes.c_int, [sp, u8p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]),
        "ncp_host_poll": (ctypes.c_int, [sp]),
        "ncp_send": (ctypes.c_int, [sp, fp]),
        "ncp_recv": (ctypes.c_int, [sp, u8p, ctypes.c_size_t, fp]),
        "ncp_commit": (ctypes.c_int, [sp]),
        "ncp_session_size": (ctypes.c_size_t, []),
        "ncp_info_size": (ctypes.c_size_t, []),
        "ncp_frame_size": (ctypes.c_size_t, []),
        "ncp_session_info": (None, [sp, ctypes.POINTER(Info)]),
    }
    for name, (res, args) in sigs.items():
        fn = getattr(lib, name)
        fn.restype = res
        fn.argtypes = args
    if lib.ncp_info_size() != ctypes.sizeof(Info):
        raise OSError("ncp_info layout mismatch between ncproto.h and ncproto.py")
    if lib.ncp_frame_size() != ctypes.sizeof(_CFrame):
        raise OSError("ncp_frame layout mismatch between ncproto.h and ncproto.py")
    _lib = lib
    return lib


def _u8(data: bytes):
    """A C copy of data (kept alive by the caller) and its pointer."""
    buf = (ctypes.c_uint8 * max(len(data), 1)).from_buffer_copy(bytes(data) or b"\0")
    return buf, ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))


def _to_c(frame: Frame):
    payload = frame.payload.encode("utf-8") if isinstance(frame.payload, str) else bytes(frame.payload)
    buf, ptr = _u8(payload)
    cf = _CFrame(frame.type, frame.flags, min(len(payload), 0xFFFF), frame.seq & 0xFFFFFFFF,
                 frame.ref & 0xFFFFFFFF, frame.arg & 0xFFFFFFFF,
                 ctypes.cast(ptr, ctypes.c_void_p) if payload else None)
    # A payload over 0xFFFF bytes keeps len at 0xFFFF, still > MAX_PAYLOAD,
    # so the library rejects it with E_TOO_BIG.
    return cf, buf


def _from_c(cf: _CFrame) -> Frame:
    payload = ctypes.string_at(cf.payload, cf.len) if cf.len else b""
    return Frame(cf.type, payload, cf.flags, cf.ref, cf.arg, cf.seq)


# ---- Stateless helpers ------------------------------------------------------

def crc32(data: bytes, crc: int = 0) -> int:
    buf, ptr = _u8(data)
    return load().ncp_crc32(crc, ptr, len(data))


def utf8_valid(data: bytes) -> bool:
    buf, ptr = _u8(data)
    return bool(load().ncp_utf8_valid(ptr, len(data)))


def utf8_cut(data: bytes, limit: int) -> int:
    """Largest prefix length <= limit that does not split a UTF-8 sequence."""
    buf, ptr = _u8(data)
    return load().ncp_utf8_cut(ptr, len(data), limit)


def chunk_utf8(data: bytes, limit: int = MAX_PAYLOAD) -> list[bytes]:
    """Split UTF-8 data into payloads of at most limit bytes on code-point boundaries."""
    out = []
    while data:
        n = utf8_cut(data, limit)
        if n == 0:
            raise ValueError("limit smaller than one code point")
        out.append(data[:n])
        data = data[n:]
    return out


def seq_check(expected: int, seq: int) -> tuple[int, int, int]:
    """Returns (SEQ_OK | SEQ_DUP | SEQ_GAP, new expected, gap)."""
    exp = ctypes.c_uint32(expected)
    gap = ctypes.c_uint32(0)
    r = load().ncp_seq_check(ctypes.byref(exp), seq & 0xFFFFFFFF, ctypes.byref(gap))
    return r, exp.value, gap.value


def ring_used(head: int, tail: int, size: int) -> int:
    return load().ncp_ring_used(head, tail, size)


def ring_free(head: int, tail: int, size: int) -> int:
    return load().ncp_ring_free(head, tail, size)


def check_dir(frame_type: int, flags: int, sender_role: int) -> int:
    return load().ncp_frame_check_dir(frame_type, flags, sender_role)


def new_epoch(exclude=()) -> int:
    """A host epoch for one attach (docs/protocol.md section 9.2, step 1):
    32 bits from the operating system's cryptographic random source, never
    0 and never in ``exclude`` (an int or an iterable, e.g. the epoch the
    device header shows). Call it for every attach and every retry."""
    if isinstance(exclude, int):
        exclude = (exclude,)
    excluded = {e & 0xFFFFFFFF for e in exclude}
    while True:
        epoch = int.from_bytes(os.urandom(4), "little")
        if epoch and epoch not in excluded:
            return epoch


def frame_seed(nonce: int, epoch: int) -> int:
    """CRC seed binding frames to a session: crc32(le32(nonce) + le32(epoch))."""
    return load().ncp_frame_seed(nonce & 0xFFFFFFFF, epoch & 0xFFFFFFFF)


def encode(frame: Frame, seed: int = 0) -> bytes:
    """Encode a frame (seq included). Raises NcprotoError."""
    cf, keep = _to_c(frame)
    out = (ctypes.c_uint8 * FRAME_MAX)()
    n = load().ncp_frame_encode(out, FRAME_MAX, ctypes.byref(cf), seed)
    if n < 0:
        raise NcprotoError(n, "encode")
    return bytes(out[:n])


def decode(data: bytes, seed: int = 0) -> tuple[Frame, int]:
    """Decode one frame from the start of data. Returns (frame, bytes consumed)."""
    buf, ptr = _u8(data)
    cf = _CFrame()
    n = load().ncp_frame_decode(ptr, len(data), ctypes.byref(cf), seed)
    if n < 0:
        raise NcprotoError(n, "decode")
    return _from_c(cf), n


def mailbox_check(page0: bytes, nonce: int = 0) -> int:
    """Validate a device page read from the iPod. Returns OK or an E_* code."""
    if len(page0) < PAGE_SIZE:
        return E_ARG
    buf, ptr = _u8(page0[:PAGE_SIZE])
    return load().ncp_mailbox_check(ptr, nonce)


def write_ok(page0: bytes, nonce: int) -> tuple[int, int]:
    """Write guard, part 1, on a fresh page 0 read: (OK | E_MAGIC | E_VERSION
    | E_NONCE, heartbeat as read). Part 2, liveness, is LivenessGuard's."""
    if len(page0) < PAGE_SIZE:
        return E_ARG, 0
    buf, ptr = _u8(page0[:PAGE_SIZE])
    hb = ctypes.c_uint32(0)
    r = load().ncp_host_write_ok(ptr, nonce, ctypes.byref(hb))
    return r, hb.value


def require_write_ok(page0: bytes, nonce: int) -> int:
    """Raising form of write_ok: returns the heartbeat or raises WriteRefused."""
    code, hb = write_ok(page0, nonce)
    if code != OK:
        raise WriteRefused(f"page 0 refused: {CODE_NAMES.get(code, code)}", code)
    return hb


def host_writes(previous: bytes | None, current: bytes) -> list[tuple[int, bytes]]:
    """Sectors of the host area that changed, as (mailbox offset, 512 bytes).

    Unguarded planning helper: it only diffs two images and performs no
    check at all. It is not a write path and is not part of the recommended
    API (docs/protocol.md section 16); write host sectors only through
    HostWriter.flush(). Data sectors that differ from ``previous`` come first
    in ascending order; the header sector (page 7) always comes last.
    ``previous=None`` lists every page.
    """
    if len(current) != HOST_AREA_SIZE or (previous is not None and len(previous) != HOST_AREA_SIZE):
        raise ValueError("host area must be HOST_AREA_SIZE bytes")
    out = []
    last = HOST_AREA_SIZE - PAGE_SIZE
    for off in range(0, last, PAGE_SIZE):
        block = current[off:off + PAGE_SIZE]
        if previous is None or previous[off:off + PAGE_SIZE] != block:
            out.append((HOST_AREA_OFF + off, block))
    out.append((HOST_AREA_OFF + last, current[last:]))
    return out


# ---- Write guard ------------------------------------------------------------

class LivenessGuard:
    """Decides whether the host may write now (docs/protocol.md section 9.2).

    Feed it every page 0 read with observe(). A heartbeat change counts only
    when it is seen between two reads at most ``live_ms`` apart, and it is
    dated conservatively at the earlier read. Writing is allowed while the
    last such change is at most ``live_ms`` old. A page 0 that no longer
    shows this session (magic, version, nonce) refuses for good.
    """

    def __init__(self, nonce: int, live_ms: int = WRITE_LIVE_MS, clock=time.monotonic):
        self.nonce = nonce
        self.live_s = live_ms / 1000.0
        self.clock = clock
        self.last_hb: int | None = None
        self.last_t: float | None = None
        self.change_t: float | None = None
        self.refused: int | None = None

    def observe(self, page0: bytes) -> int:
        code, hb = write_ok(page0, self.nonce)
        now = self.clock()
        if code != OK:
            self.refused = code
            return code
        if (self.last_hb is not None and hb != self.last_hb
                and now - self.last_t <= self.live_s):
            self.change_t = self.last_t
        self.last_hb, self.last_t = hb, now
        return code

    def live(self) -> bool:
        return (self.refused is None and self.change_t is not None
                and self.clock() - self.change_t <= self.live_s)

    def check(self) -> None:
        if self.refused is not None:
            raise WriteRefused(f"page 0 refused: {CODE_NAMES.get(self.refused, self.refused)}",
                               self.refused)
        if not self.live():
            raise WriteRefused("device heartbeat not seen moving within "
                               f"{int(self.live_s * 1000)} ms")


class HostWriter:
    """The only way the host should write its sectors.

    flush() writes every host sector that changed since it last wrote it,
    data sectors in ascending order and the header sector (page 7) last.
    Each write is immediately preceded by its own page 0 read, which must
    pass the magic/version/nonce check, the epoch check (once the device has
    acknowledged this host, a valid device header showing another epoch
    means this host was replaced) and the heartbeat liveness check. If
    liveness is not established yet, flush() keeps reading page 0 every
    ``step_ms`` for up to ``wait_ms``. On refusal it raises WriteRefused and
    remembers what it did write, so the next flush() completes the cycle.

    Once the session has failed (``session.fatal`` set by host_poll, recv
    or the epoch check), every flush() raises a permanent WriteRefused
    before reading or writing anything. Re-attaching means a new
    Session.host() and a new HostWriter.
    """

    def __init__(self, session: "Session", read_page0, write_sector, *,
                 guard: LivenessGuard | None = None, wait_ms: int = 2 * WRITE_LIVE_MS,
                 step_ms: int = 5, clock=time.monotonic, sleep=time.sleep):
        self.session = session
        self.read_page0 = read_page0
        self.write_sector = write_sector
        self.guard = guard or LivenessGuard(session.info().nonce, clock=clock)
        self.wait_s = wait_ms / 1000.0
        self.step_s = step_ms / 1000.0
        self.clock = clock
        self.sleep = sleep
        self.known: list[bytes | None] = [None] * (MAILBOX_PAGES - 1)

    def _refuse_if_failed(self) -> None:
        code = self.session.fatal
        if code is not None:
            raise WriteRefused(f"session failed: {CODE_NAMES.get(code, code)}", code)

    def _observe(self) -> None:
        page0 = self.read_page0()
        self.guard.observe(page0)
        self.session._check_replaced(page0)

    def _guarded_read(self) -> None:
        self._refuse_if_failed()
        self._observe()
        deadline = self.clock() + self.wait_s
        while (self.session.fatal is None and self.guard.refused is None
               and not self.guard.live() and self.clock() < deadline):
            self.sleep(self.step_s)
            self._observe()
        self._refuse_if_failed()
        self.guard.check()

    def pending(self) -> list[tuple[int, bytes]]:
        area = self.session.host_area
        out = []
        last = MAILBOX_PAGES - 2
        for i in range(last):
            block = area[i * PAGE_SIZE:(i + 1) * PAGE_SIZE]
            if self.known[i] != block:
                out.append((i, block))
        out.append((last, area[last * PAGE_SIZE:]))
        return out

    def flush(self) -> int:
        """Write pending sectors; returns how many. Raises WriteRefused."""
        n = 0
        for i, block in self.pending():
            self._guarded_read()
            self.write_sector(HOST_AREA_OFF + i * PAGE_SIZE, block)
            self.known[i] = block
            n += 1
        return n


# ---- Session ----------------------------------------------------------------

class Session:
    """An ncp_session plus the mailbox image it works on.

    Use :meth:`device` (tests and fake devices) or :meth:`host` (the daemon).
    """

    def __init__(self, buffer=None):
        lib = load()
        if buffer is None:
            self._mb = (ctypes.c_uint8 * MAILBOX_SIZE)()
        else:
            self._mb = (ctypes.c_uint8 * MAILBOX_SIZE).from_buffer(buffer)
        self._mbp = ctypes.cast(self._mb, ctypes.POINTER(ctypes.c_uint8))
        self._s = ctypes.create_string_buffer(lib.ncp_session_size())
        self._rx = (ctypes.c_uint8 * FRAME_MAX)()
        self._lib = lib
        self._host = False
        self._acked = False
        self._torn_since: float | None = None
        #: Host role: the code that ended this session (a FATAL_HOST_POLL
        #: code from host_poll, E_CORRUPT from recv, or E_DETACHED from the
        #: write guard's epoch check), or None while it is usable. Latched:
        #: host_poll and recv return it, and HostWriter.flush() refuses.
        self.fatal: int | None = None
        #: Clock for the host's torn-frame time budget (TORN_MIN_MS).
        self.clock = time.monotonic

    @classmethod
    def device(cls, nonce: int, caps: int = 0, buffer=None) -> "Session":
        """Initialise page 0 of the mailbox as the device does."""
        s = cls(buffer)
        r = s._lib.ncp_dev_init(s._s, s._mbp, nonce, caps)
        if r != OK:
            raise NcprotoError(r, "dev_init")
        return s

    @classmethod
    def host(cls, page0: bytes, nonce: int, epoch: int | None = None, caps: int = 0, *,
             clock=None) -> "Session":
        """Attach to a device page just read from the iPod, then write the
        whole host area with HostWriter.flush(). ``epoch`` None (the
        default) picks a fresh one with new_epoch(); pass one only in tests.
        ``clock`` (default time.monotonic) times the torn-frame budget."""
        s = cls()
        s.load_page0(page0)
        if epoch is None:
            dev_epoch = int.from_bytes(bytes(page0[HDR_EPOCH:HDR_EPOCH + 4]), "little")
            epoch = new_epoch(exclude=dev_epoch)
        r = s._lib.ncp_host_attach(s._s, s._mbp, nonce, epoch, caps)
        if r != OK:
            raise NcprotoError(r, "host_attach")
        s._host = True
        if clock is not None:
            s.clock = clock
        return s

    # -- image access
    @property
    def mailbox(self) -> bytes:
        return bytes(self._mb)

    @property
    def page0(self) -> bytes:
        return bytes(self._mb[DEV_AREA_OFF:DEV_AREA_OFF + DEV_AREA_SIZE])

    @property
    def host_area(self) -> bytes:
        return bytes(self._mb[HOST_AREA_OFF:HOST_AREA_OFF + HOST_AREA_SIZE])

    @property
    def seed(self) -> int:
        i = self.info()
        return frame_seed(i.nonce, i.epoch)

    def load_page0(self, data: bytes) -> None:
        """Host: replace page 0 of the image with a fresh device read."""
        if len(data) != PAGE_SIZE:
            raise ValueError("page 0 must be 512 bytes")
        ctypes.memmove(ctypes.addressof(self._mb) + DEV_AREA_OFF, bytes(data), PAGE_SIZE)

    def load_host_area(self, data: bytes) -> None:
        """Device simulation: what the host's sector writes do to device memory."""
        if len(data) != HOST_AREA_SIZE:
            raise ValueError("host area must be HOST_AREA_SIZE bytes")
        ctypes.memmove(ctypes.addressof(self._mb) + HOST_AREA_OFF, bytes(data), HOST_AREA_SIZE)

    def write_sector(self, offset: int, block: bytes) -> None:
        """Device simulation: one host sector write landing in device memory."""
        if offset < HOST_AREA_OFF or offset % PAGE_SIZE or len(block) != PAGE_SIZE:
            raise ValueError("host writes are whole sectors in the host area")
        ctypes.memmove(ctypes.addressof(self._mb) + offset, bytes(block), PAGE_SIZE)

    # -- role-specific
    def dev_poll(self) -> int:
        return self._lib.ncp_dev_poll(self._s)

    def teardown(self) -> None:
        self._lib.ncp_dev_teardown(self._s)

    def host_poll(self, page0: bytes | None = None) -> int:
        """Host: validate a fresh page 0 read. Stop writing on anything in
        FATAL_HOST_POLL; write nothing this cycle on E_TORN. A fatal code is
        latched in ``fatal`` and returned by every later call."""
        if page0 is not None:
            self.load_page0(page0)
        if self.fatal is not None:
            return self.fatal
        r = self._lib.ncp_host_poll(self._s)
        if r in FATAL_HOST_POLL:
            self.fatal = r
        elif r in (OK, NEW_PEER):
            self._acked = True
        return r

    def _check_replaced(self, page0: bytes) -> None:
        """Write guard, epoch part: after the device acknowledged our epoch,
        a valid device header with another epoch means we were replaced."""
        if not self._host or not self._acked or self.fatal is not None:
            return
        i = self.info()
        if mailbox_check(page0, i.nonce) != OK:
            return                              # torn or gone: the guard decides
        if int.from_bytes(bytes(page0[HDR_EPOCH:HDR_EPOCH + 4]), "little") != i.epoch:
            self.fatal = E_DETACHED

    # -- both roles
    def send(self, frame: Frame) -> int:
        """Queue a frame; returns its seq. Raises NcprotoError (E_FULL when
        the ring has no room: nothing was written, retry after a poll)."""
        cf, keep = _to_c(frame)
        r = self._lib.ncp_send(self._s, ctypes.byref(cf))
        if r != OK:
            raise NcprotoError(r, f"send {frame.type_name}")
        frame.seq = cf.seq
        frame.arg = cf.arg
        return cf.seq

    def recv(self) -> tuple[int, Frame | None]:
        """Take the next frame. Returns (code, frame): OK with a frame;
        E_EMPTY / E_TORN / E_PENDING / E_DETACHED / E_CORRUPT with None; a
        REJECTED code with the rejected frame (answer with ERROR).

        Host role: E_CORRUPT (FATAL_RECV) comes only once the frame position
        has failed for more than TORN_RETRIES polls *and* for TORN_MIN_MS
        since it first failed, so a host polling in a tight loop cannot use
        up the budget inside a slow device echo; before that it is E_TORN.
        E_CORRUPT is then latched in ``fatal`` like a fatal host_poll code."""
        if self.fatal is not None:
            return self.fatal, None
        cf = _CFrame()
        r = self._lib.ncp_recv(self._s, self._rx, FRAME_MAX, ctypes.byref(cf))
        if self._host:
            if r in (E_TORN, E_CORRUPT):
                now = self.clock()
                if self._torn_since is None:
                    self._torn_since = now
                if r == E_CORRUPT:
                    if (now - self._torn_since) * 1000.0 < TORN_MIN_MS:
                        r = E_TORN
                    else:
                        self.fatal = E_CORRUPT
            else:
                self._torn_since = None
        if r == OK or r in REJECTED:
            return r, _from_c(cf)
        return r, None

    def recv_all(self) -> tuple[list[Frame], int]:
        """Frames until the first code that is not OK; returns (frames, that code)."""
        frames = []
        while True:
            r, f = self.recv()
            if r != OK:
                return frames, r
            frames.append(f)

    def commit(self) -> None:
        r = self._lib.ncp_commit(self._s)
        if r != OK:
            raise NcprotoError(r, "commit")

    def info(self) -> Info:
        out = Info()
        self._lib.ncp_session_info(self._s, ctypes.byref(out))
        return out
