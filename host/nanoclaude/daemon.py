"""The NanoClaude host daemon: discovery, attach, the poll loop and exchanges.

All framing, ring and sequence work goes through the ncproto binding
(docs/protocol.md). The daemon adds what the library cannot hold: a clock,
the transport, the backend and the exchange state.

Write path (the safety rule, HANDOFF-nanoclaude.md "No stray RAM writes"):
the daemon writes host sectors only through ``ncproto.HostWriter.flush()``.
Its ``write_sector`` callback, created in ``_attach``, is the only place
``Transport.write_page`` is called. Each sector write is immediately preceded
by its own page 0 read, which must show this session's magic, version and
nonce, with the device heartbeat seen moving within NCP_WRITE_LIVE_MS.
A permanent refusal (page 0 no longer shows the session) drops the session
and its writer for good: the next write needs a new discovery and attach.

Polling: every 20 ms while an exchange, an attach or outbound data is in
progress, every 250 ms when idle (docs/link.md). Never faster.
"""

from __future__ import annotations

import functools
import inspect
import itertools
import json
import queue
import secrets
import subprocess
import sys
import threading
import time

from . import ncproto as n
from .transport import DiscoveryError, TransportError

STREAM_POLL_S = 0.020
IDLE_POLL_S = 0.250
STALE_POLL_S = 0.100           # writes waiting on a silent heartbeat, after PEER_TIMEOUT
STALE_CHECK_S = 1.0            # heartbeat silent this long: look for a newer publication
HOST_NAME = b"nanoclaude/0.1"
MAX_REPLY_BYTES = 64 * 1024    # host length limit; END_TRUNCATED beyond it
BACKEND_HANG_S = 10.0          # a cancelled stream must end within this (real time)
RECONNECT_TRIES = 8            # reopen attempts after the link is lost, then EXIT_LOST
RECONNECT_MAX_S = 10.0         # backoff 1, 2, 4, 8, 10, ... s

EXIT_OK = 0
EXIT_FAILED = 1                # END with a status other than OK, or an ERROR
EXIT_SETUP = 2
EXIT_LOST = 3                  # the transport failed and cannot be reopened
EXIT_TIMEOUT = 124

# Process-wide counters: values never repeat in this process, unlike the
# device's exchange ids and sequence numbers, which restart every session.
_GENERATIONS = itertools.count(1)
_TOKENS = itertools.count(1)


def next_token() -> int:
    """A PING / DEBUG_SCREENSHOT token, unique in this process (and non-zero)."""
    return next(_TOKENS) & 0xFFFFFFFF or next(_TOKENS)


def host_clock():
    """The daemon's monotonic clock, chosen to keep counting while the
    computer sleeps, so a sleep between a guard read and its write counts
    against the write window. On macOS ``time.monotonic`` is
    mach_absolute_time (CLOCK_UPTIME_RAW), which stops during sleep;
    CLOCK_MONOTONIC continues (clock_gettime(3)) and is also what
    tools/macos/ncmb_sg.c uses. On Linux CLOCK_MONOTONIC stops during
    suspend and CLOCK_BOOTTIME does not."""
    if sys.platform == "darwin" and hasattr(time, "CLOCK_MONOTONIC"):
        return functools.partial(time.clock_gettime, time.CLOCK_MONOTONIC)
    if hasattr(time, "CLOCK_BOOTTIME"):
        return functools.partial(time.clock_gettime, time.CLOCK_BOOTTIME)
    return time.monotonic


def readable(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__


def utf8_prefix(data: bytes, limit: int = n.MAX_PAYLOAD) -> bytes:
    return data[:n.utf8_cut(data, limit)]


def replaced(code: int | None = None, obj=None) -> bool:
    """True when another host owns this mailbox now (the device acknowledged
    a different epoch): E_DETACHED from host_poll, recv or the write guard,
    or #18's explicit ``replaced`` marker on a WriteRefused or a Session.
    The daemon then never attaches to that (address, nonce) again; E_MAGIC,
    E_NONCE, E_VERSION and E_CORRUPT still allow a fresh attach."""
    return code == n.E_DETACHED or bool(getattr(obj, "replaced", False))


def permanent_refusal(e: n.WriteRefused) -> bool:
    """WriteRefused.permanent with the binding on main (no attribute: a set
    code means permanent) and with #18's binding (the attribute)."""
    return bool(getattr(e, "permanent", e.code is not None))


class FrameLog:
    """Append-only JSON-lines transcript of frames and daemon events.

    Received frames are logged as they are taken from the ring. Sent frames
    are logged when the flush that carries them to device memory succeeds,
    so a frame the write guard refused never appears as sent. Each frame
    record carries the host epoch of its session, because sequence numbers
    and exchange ids restart with every session."""

    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8")

    def _write(self, rec: dict) -> None:
        rec = {"ts": round(time.time(), 6), **rec}
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.f.flush()

    def frame(self, direction: str, f: n.Frame, code: int = n.OK,
              epoch: int | None = None) -> None:
        rec = {"dir": direction, "type": f.type_name, "seq": f.seq, "ref": f.ref,
               "arg": f.arg, "flags": f.flags, "len": len(f.payload),
               "text": bytes(f.payload).decode("utf-8", "replace")}
        if epoch is not None:
            rec["epoch"] = f"{epoch:#010x}"
        if code != n.OK:
            rec["rejected"] = n.CODE_NAMES.get(code, code)
        self._write(rec)

    def event(self, event: str, **kw) -> None:
        self._write({"event": event, **kw})

    def close(self) -> None:
        if not self.f.closed:
            self.f.close()


class BackendRunner:
    """Runs backend.stream() on a worker thread so the link is never blocked
    by the backend and the backend never by the link (protocol section 14).

    Every start() gets a generation number that never repeats in this
    process. Queue items carry it, the worker stops passing output on once
    its generation is no longer current, and the daemon accepts items only
    for the generation of its open exchange. Exchange ids cannot serve: the
    device restarts them at 1 in every session.

    Only one stream() runs at a time. A new start() waits for the previous
    stream to end; if a stream has not ended ``hang_s`` after it was
    cancelled (or after it started, if it was never cancelled), the new
    generation fails at once with a "hung" item instead of waiting
    silently. The stuck thread is left to finish on its own (Python threads
    cannot be killed; it is a daemon thread and its output is discarded),
    and later exchanges fail the same way until it does."""

    def __init__(self, backend, hang_s: float = BACKEND_HANG_S):
        self.backend = backend
        self.hang_s = hang_s
        self.q: queue.Queue = queue.Queue()
        self.cv = threading.Condition()
        self.gen: int | None = None          # current generation
        self.streaming: int | None = None    # generation inside stream() now
        self.stream_t = 0.0                  # when that stream started, or was cancelled

    def start(self, prompt: str) -> int:
        gen = next(_GENERATIONS)
        with self.cv:
            self.gen = gen
        threading.Thread(target=self._run, args=(gen, prompt), name=f"backend-{gen}",
                         daemon=True).start()
        return gen

    def _put(self, gen: int, kind: str, value) -> None:
        if self.gen == gen:
            self.q.put((gen, kind, value))

    def _run(self, gen: int, prompt: str) -> None:
        with self.cv:
            while self.streaming is not None:
                remaining = self.stream_t + self.hang_s - time.monotonic()
                if remaining <= 0:
                    self._put(gen, "hung", "the previous reply has not stopped "
                              f"{self.hang_s:g} s after it was cancelled")
                    self._put(gen, "done", None)
                    return
                self.cv.wait(remaining)
            if self.gen != gen:
                return                               # cancelled before it began
            self.streaming = gen
            self.stream_t = time.monotonic()
        try:
            for chunk in self.backend.stream(prompt):
                if self.gen != gen:
                    break
                if chunk:
                    self._put(gen, "text", str(chunk))
        except Exception as e:      # BackendError or anything else: report, keep serving
            self._put(gen, "error", readable(e))
        finally:
            with self.cv:
                self.streaming = None
                self.cv.notify_all()
            self._put(gen, "done", None)

    def cancel(self) -> None:
        """Stop the current generation. Its queued and later output is
        discarded; backend.cancel() is called if its stream is running."""
        with self.cv:
            gen, self.gen = self.gen, None
            running = gen is not None and self.streaming == gen
            if running:
                self.stream_t = time.monotonic()     # the hang clock starts at cancel
        if running:
            try:
                self.backend.cancel()
            except Exception:
                pass
        self.drain()

    def reset(self) -> None:
        self.cancel()
        self.backend.reset()

    def drain(self) -> list:
        items = []
        while True:
            try:
                items.append(self.q.get_nowait())
            except queue.Empty:
                return items


_HOST_TAKES_CLOCK = "clock" in inspect.signature(n.Session.host).parameters


class Daemon:
    def __init__(self, transport, backend, *, clock=None, sleep=time.sleep,
                 log: FrameLog | None = None, inject: str | None = None,
                 screenshot: bool = False, exit_after_end: bool = False,
                 reopen=None, randbits=secrets.randbits, say=None,
                 max_reply_bytes: int = MAX_REPLY_BYTES,
                 backend_hang_s: float = BACKEND_HANG_S):
        self.transport = transport
        self.runner = BackendRunner(backend, hang_s=backend_hang_s)
        self.clock = clock or host_clock()
        self.sleep = sleep
        self.log = log
        self.inject = inject
        self.screenshot = screenshot
        self.exit_after_end = exit_after_end
        self.reopen = reopen
        self.randbits = randbits
        self.say = say or (lambda msg: None)
        self.max_reply_bytes = max_reply_bytes

        self.state = "discover"         # discover | attaching | active | lost
        self.addr: int | None = None
        self.nonce: int | None = None
        self.epoch: int | None = None
        self.session: n.Session | None = None
        self.writer: n.HostWriter | None = None
        self.attach_t = 0.0
        self.not_before = 0.0
        self.reconnect_failures = 0
        self.device_session: tuple[int, int] | None = None   # (address, nonce) last attached
        self.refused: set[tuple[int, int]] = set()
        self.last_discovery_note = None
        self.exit_code: int | None = None
        # Kept across sessions: what this run still owes the user.
        self.inject_done = False                 # the DEBUG_INJECT reached device memory
        self.screenshot_pending = False          # a screenshot is wanted and not yet answered
        self.ends: list[tuple[int, int, int]] = []   # (epoch, xid, status) delivered
        self.screenshot_results: list[tuple[int, int, str]] = []
        self.stats = {"attaches": 0, "detaches": 0, "ring_full": 0, "write_refusals": 0,
                      "resets": 0, "rejected": 0, "backend_hung": 0}
        self._clear_session_state()

    # ---- helpers --------------------------------------------------------
    def _event(self, event: str, **kw) -> None:
        if self.log:
            self.log.event(event, **kw)

    def _clear_session_state(self) -> None:
        """Everything keyed by device-supplied numbers (exchange ids,
        sequence numbers, PROMPT fragments) or by this attach lives here and
        is dropped with the session, because those numbers restart."""
        self.outq: list[n.Frame] = []
        self.unflushed: list[n.Frame] = []
        self.dirty = False
        self.last_commit_t = self.clock()
        self.peer_hello = False
        self.peer_caps = 0
        self.mute = False
        self.prompt_parts: dict[int, bytearray] = {}
        self.exchange: int | None = None
        self.exchange_gen: int | None = None
        self.pending_text = bytearray()
        self.backend_done = False
        self.backend_error: str | None = None
        self.end_status = n.END_OK
        self.reply_bytes = 0
        self.ping_sent: dict[int, float] = {}
        self.next_ping = self.clock() + n.PING_INTERVAL_MS / 1000
        self.screenshot_wait: int | None = None
        self.inject_queued = False
        self.next_stale_check = 0.0
        self.offline_reported = False
        self.write_stalled = False
        self.seen_hb: int | None = None
        self.hb_moved_t = self.clock()

    def _drop_session(self) -> None:
        self.runner.cancel()               # stop and discard any reply in progress
        self.session = None
        self.writer = None
        self._clear_session_state()

    def _new_epoch(self, page0: bytes) -> int:
        dev_epoch = int.from_bytes(page0[n.HDR_EPOCH:n.HDR_EPOCH + 4], "little")
        while True:
            e = self.randbits(32)
            if e and e != dev_epoch and e != self.epoch:
                return e

    def busy(self) -> bool:
        return (self.state == "attaching" or self.exchange is not None or bool(self.outq)
                or self.dirty or self.screenshot_wait is not None)

    # ---- main loop ------------------------------------------------------
    def run(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else self.clock() + timeout
        try:
            while self.exit_code is None:
                interval = self.step()
                if self.exit_code is not None:
                    break
                if deadline is not None and self.clock() >= deadline:
                    self._event("timeout", seconds=timeout)
                    self.say(f"timeout after {timeout} s")
                    return EXIT_TIMEOUT if self.exit_after_end else EXIT_OK
                if deadline is not None:
                    interval = max(0.0, min(interval, deadline - self.clock()))
                self.sleep(interval)
            return self.exit_code
        finally:
            self.runner.cancel()

    def step(self) -> float:
        """One poll cycle. Returns how long to wait before the next one."""
        if self.state == "lost":
            return self._reconnect()
        try:
            if self.state == "discover":
                return self._discover()
            return self._cycle()
        except TransportError as e:
            self._lost(e)
            return IDLE_POLL_S

    # ---- discovery and attach -------------------------------------------
    def _note(self, what: str, **kw) -> None:
        key = (what, tuple(sorted(kw.items())))
        if key != self.last_discovery_note:
            self.last_discovery_note = key
            self._event(what, **kw)

    def _discover(self) -> float:
        now = self.clock()
        if now < self.not_before:
            return min(IDLE_POLL_S, self.not_before - now)
        try:
            found = self.transport.find_mailbox()
        except DiscoveryError as e:
            self._note("discovery_failed", reason=str(e))
            return IDLE_POLL_S
        if not found:
            self._note("no_mailbox")
            return IDLE_POLL_S
        if found in self.refused:
            self._note("mailbox_taken_by_other_host", address=found[0], nonce=found[1])
            return IDLE_POLL_S
        addr, nonce = found
        page0 = self.transport.read(addr, n.PAGE_SIZE)
        code = n.mailbox_check(page0, nonce)
        if code != n.OK:
            self._note("mailbox_not_live", address=addr, nonce=nonce,
                       code=n.CODE_NAMES.get(code, code))
            return IDLE_POLL_S
        return self._attach(addr, nonce, page0)

    def _attach(self, addr: int, nonce: int, page0: bytes) -> float:
        transport = self.transport
        self.epoch = epoch = self._new_epoch(page0)
        try:
            transport.bind_mailbox(addr, nonce)
            if _HOST_TAKES_CLOCK:
                session = n.Session.host(page0, nonce, epoch, clock=self.clock)
            else:
                session = n.Session.host(page0, nonce, epoch)
        except (n.NcprotoError, n.WriteRefused) as e:
            self._note("attach_failed", reason=str(e))
            return IDLE_POLL_S
        writer = n.HostWriter(
            session,
            read_page0=lambda: transport.read(addr, n.PAGE_SIZE),
            # The only write path in the daemon: called by HostWriter.flush()
            # right after its own guarded page 0 read.
            write_sector=lambda off, block: transport.write_page(addr + off, block),
            clock=self.clock, sleep=self.sleep)
        writer.guard.observe(page0)
        self._drop_session()
        self.addr, self.nonce, self.session, self.writer = addr, nonce, session, writer
        self.state = "attaching"
        self.attach_t = self.clock()
        self.last_discovery_note = None
        self.stats["attaches"] += 1
        self._event("attach", address=f"{addr:#010x}", nonce=f"{nonce:#010x}",
                    epoch=f"{epoch:#010x}")
        self.say(f"attached to mailbox {addr:#010x} (nonce {nonce:#010x})")
        if (addr, nonce) != self.device_session:
            # A new device session: forget the conversation.
            self.device_session = (addr, nonce)
            self.runner.reset()
            self.stats["resets"] += 1
            self._event("backend_reset")
        self.dirty = True
        self._flush()
        return STREAM_POLL_S

    def _detach(self, reason: str, *, backoff: float = 0.0, refuse: bool = False) -> None:
        if refuse and self.addr is not None:
            self.refused.add((self.addr, self.nonce))
        self._drop_session()
        self.state = "discover"
        self.not_before = self.clock() + backoff
        self.stats["detaches"] += 1
        self._event("detach", reason=reason, replaced=refuse)
        self.say(f"detached: {reason}")

    def _lost(self, exc: Exception) -> None:
        self._drop_session()
        self.state = "lost"
        self._event("transport_lost", reason=readable(exc))
        self.say(f"link lost: {readable(exc)}")
        try:
            self.transport.close()
        except Exception:
            pass
        if self.reopen is None:
            self.exit_code = EXIT_LOST

    def _reconnect(self) -> float:
        """Open a new transport (never the old one), with bounded retries.
        The new link starts in discovery: nothing is written before the
        trace ring and page 0 have been read through it."""
        if self.reopen is None:
            self.exit_code = EXIT_LOST
            return 0.0
        now = self.clock()
        if now < self.not_before:
            return min(1.0, self.not_before - now)
        try:
            self.transport = self.reopen()
        except (TransportError, OSError, subprocess.CalledProcessError) as e:
            self.reconnect_failures += 1
            self._event("reopen_failed", attempt=self.reconnect_failures, reason=readable(e))
            if self.reconnect_failures >= RECONNECT_TRIES:
                self.say(f"cannot reopen the link after {self.reconnect_failures} attempts")
                self.exit_code = EXIT_LOST
                return 0.0
            backoff = min(RECONNECT_MAX_S, 2.0 ** (self.reconnect_failures - 1))
            self.not_before = now + backoff
            return min(1.0, backoff)
        self.reconnect_failures = 0
        self.not_before = 0.0
        self.state = "discover"
        self._event("transport_reopened")
        return 0.0

    # ---- writes ---------------------------------------------------------
    def _flush(self) -> bool:
        try:
            self.writer.flush()
        except n.WriteRefused as e:
            self.stats["write_refusals"] += 1
            if permanent_refusal(e):
                self._detach(f"write refused: {e.reason}",
                             refuse=replaced(e.code, e) or replaced(obj=self.session))
                return False
            self.dirty = True
            if not self.write_stalled:
                self.write_stalled = True
                self._event("write_waiting", reason=e.reason)
            return False
        self.dirty = False
        if self.write_stalled:
            self.write_stalled = False
            self._event("write_resumed")
        delivered, self.unflushed = self.unflushed, []
        for f in delivered:
            self._delivered(f)
        return True

    # ---- the poll cycle -------------------------------------------------
    def _cycle(self) -> float:
        now = self.clock()
        page0 = self.transport.read(self.addr, n.PAGE_SIZE)
        self.writer.guard.observe(page0)
        hb = int.from_bytes(page0[n.HDR_HEARTBEAT:n.HDR_HEARTBEAT + 4], "little")
        if hb != self.seen_hb:
            self.seen_hb, self.hb_moved_t = hb, now
        code = self.session.host_poll(page0)
        if code in n.FATAL_HOST_POLL:
            self._detach(f"host_poll {n.CODE_NAMES[code]}",
                         refuse=replaced(code, self.session))
            return STREAM_POLL_S
        if code == n.E_TORN:
            return STREAM_POLL_S
        if code == n.E_PENDING:
            if now - self.attach_t > n.ATTACH_TIMEOUT_MS / 1000:
                self._detach("epoch not acknowledged", backoff=n.ATTACH_TIMEOUT_MS / 1000)
                return IDLE_POLL_S
            if self.dirty:
                self._try_flush()
            elif now - self.last_commit_t >= n.HOST_COMMIT_MS / 1000:
                self._commit_and_flush()
            return STREAM_POLL_S
        if code == n.NEW_PEER:
            self.state = "active"
            self.outq.insert(0, n.Frame(n.T_HELLO, HOST_NAME))
            self._event("session", epoch=f"{self.epoch:#010x}")
        try:
            consumed = self._receive()
            if self.session is None:
                return STREAM_POLL_S
            self._produce()
            self._maybe_ping(now)
            sent = self._pump_out()
        except n.NcprotoError as e:
            self._detach(f"protocol: {e}")
            return STREAM_POLL_S
        if sent or consumed or now - self.last_commit_t >= n.HOST_COMMIT_MS / 1000:
            self._commit_and_flush()
        elif self.dirty:
            self._try_flush()
        if self.session is None:
            return STREAM_POLL_S
        self._check_stale(now)
        if self.session is None:
            return STREAM_POLL_S
        if self.write_stalled:
            # Liveness needs page 0 reads less than NCP_WRITE_LIVE_MS apart.
            return STALE_POLL_S if self.offline_reported else STREAM_POLL_S
        return STREAM_POLL_S if self.busy() else IDLE_POLL_S

    def _commit_and_flush(self) -> None:
        self.session.commit()
        self.last_commit_t = self.clock()
        self.dirty = True
        self._try_flush()

    def _try_flush(self) -> None:
        """Flush, except while a previous flush is waiting for the heartbeat
        and the poll reads have not seen it move again: then HostWriter's
        own 400 ms wait would only repeat every cycle."""
        if self.write_stalled and not self.writer.guard.live():
            return
        self._flush()

    def _check_stale(self, now: float) -> None:
        """A heartbeat that stopped means the app exited or hung. Writes are
        already refused by the guard; here we notice a newer publication
        (the app relaunched elsewhere) and report the peer offline."""
        quiet = now - self.hb_moved_t
        if quiet >= n.PEER_TIMEOUT_MS / 1000 and not self.offline_reported:
            self.offline_reported = True
            self._event("device_offline", quiet_s=round(quiet, 3))
            self.say("iPod not responding")
        elif quiet < n.PEER_TIMEOUT_MS / 1000 and self.offline_reported:
            self.offline_reported = False
            self._event("device_online")
        if quiet >= STALE_CHECK_S and now >= self.next_stale_check:
            self.next_stale_check = now + STALE_CHECK_S
            try:
                found = self.transport.find_mailbox()
            except DiscoveryError:
                return
            if found and found != (self.addr, self.nonce):
                self._detach("newer mailbox published")

    # ---- receiving ------------------------------------------------------
    def _receive(self) -> int:
        consumed = 0
        while self.session is not None:
            r, f = self.session.recv()
            if r == n.OK:
                consumed += 1
                if self.log:
                    self.log.frame("rx", f, epoch=self.epoch)
                self._on_frame(f)
                continue
            if r in n.REJECTED:
                consumed += 1
                self.stats["rejected"] += 1
                if self.log:
                    self.log.frame("rx", f, r, epoch=self.epoch)
                self._reject(r, f)
                continue
            if r in (n.E_CORRUPT, n.E_DETACHED):
                self._detach(f"recv {n.CODE_NAMES[r]}", refuse=replaced(r, self.session))
            break
        return consumed

    def _reject(self, code: int, f: n.Frame) -> None:
        err = {n.E_VERSION: n.ERR_VERSION, n.E_UNSUPPORTED: n.ERR_UNSUPPORTED}.get(code, n.ERR_PROTOCOL)
        reason = f"rejected {f.type_name}: {n.CODE_NAMES.get(code, code)}"
        self.outq.append(n.Frame(n.T_ERROR, reason.encode(), ref=f.seq, arg=err))
        if code == n.E_VERSION:
            self.mute = True             # send nothing else until a new session

    def _on_frame(self, f: n.Frame) -> None:
        t = f.type
        if t == n.T_HELLO:
            self.peer_hello = True
            self.peer_caps = f.arg & 0xFFFF
            self._event("peer_hello", caps=self.peer_caps, name=f.text)
            self._maybe_inject()
            if self.screenshot_pending:
                self._request_screenshot()     # owed from an earlier session
        elif t == n.T_PROMPT:
            self._on_prompt(f)
        elif t == n.T_CANCEL:
            self.prompt_parts.pop(f.ref, None)  # a prompt still being reassembled
            if f.ref == self.exchange:
                self.runner.cancel()
                self.pending_text.clear()
                self._end(n.END_CANCELLED)
        elif t == n.T_PING:
            if f.flags & n.F_REPLY:
                sent = self.ping_sent.pop(f.ref, None)
                if sent is not None:
                    self._event("ping_rtt", token=f.ref, ms=round((self.clock() - sent) * 1000, 3))
            else:
                self.outq.append(n.Frame(n.T_PING, f.payload, flags=n.F_REPLY, ref=f.ref))
        elif t == n.T_DEBUG_SCREENSHOT:
            if f.flags & n.F_REPLY and f.ref == self.screenshot_wait:
                self.screenshot_wait = None
                self.screenshot_pending = False
                self.screenshot_results.append((f.ref, f.arg, f.text))
                self._event("screenshot", token=f.ref, status=f.arg, path=f.text)
                self.say(f"screenshot: {f.text or 'taken'}" if f.arg == 0 else "screenshot failed")
                if self.exit_after_end and self.exit_code is None:
                    first = self.ends[0][2] if self.ends else None
                    self.exit_code = EXIT_OK if first == n.END_OK and f.arg == 0 else EXIT_FAILED
        elif t == n.T_ERROR:
            self._event("device_error", ref=f.ref, code=f.arg, reason=f.text)

    def _maybe_inject(self) -> None:
        """Queue the DEBUG_INJECT once per run. If the session ends before
        the frame reached device memory, it is queued again in the next one."""
        if self.inject is None or self.inject_done or self.inject_queued:
            return
        if not self.peer_caps & n.CAP_DEBUG_INJECT:
            self.inject_done = True
            self._event("inject_unsupported")
            self.say("the device does not accept DEBUG_INJECT")
            if self.exit_after_end:
                self.exit_code = EXIT_FAILED
            return
        self.inject_queued = True
        parts = n.chunk_utf8(self.inject.encode("utf-8")) or [b""]
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            self.outq.append(n.Frame(n.T_DEBUG_INJECT, part, flags=0 if last else n.F_MORE,
                                     arg=n.INJECT_SEND if last else 0))

    def _request_screenshot(self) -> None:
        if self.screenshot_wait is not None or not self.peer_hello:
            return
        if not self.peer_caps & n.CAP_DEBUG_SCREENSHOT:
            self.screenshot_pending = False
            self._event("screenshot_unsupported")
            if self.exit_after_end and self.exit_code is None:
                self.exit_code = EXIT_FAILED
            return
        self.screenshot_wait = next_token()
        self.outq.append(n.Frame(n.T_DEBUG_SCREENSHOT, ref=self.screenshot_wait))

    def _on_prompt(self, f: n.Frame) -> None:
        xid = f.ref
        if xid == self.exchange:
            return                       # protocol violation; ignore stray fragment
        buf = self.prompt_parts.setdefault(xid, bytearray())
        if len(buf) <= n.PROMPT_MAX:
            buf += f.payload
        if f.flags & n.F_MORE:
            return
        data = bytes(self.prompt_parts.pop(xid))
        if self.exchange is not None:
            self._reject_prompt(xid, n.ERR_BUSY, "busy: another reply is in progress")
        elif len(data) > n.PROMPT_MAX:
            self._reject_prompt(xid, n.ERR_TOO_LONG, f"prompt longer than {n.PROMPT_MAX} bytes")
        elif not data.strip():
            self._reject_prompt(xid, n.ERR_INTERNAL, "empty prompt")
        else:
            self.exchange = xid
            self.pending_text = bytearray()
            self.backend_done = False
            self.backend_error = None
            self.end_status = n.END_OK
            self.reply_bytes = 0
            self.exchange_gen = self.runner.start(data.decode("utf-8"))
            self._event("exchange", xid=xid, gen=self.exchange_gen)

    def _reject_prompt(self, xid: int, err: int, reason: str) -> None:
        self.outq.append(n.Frame(n.T_ERROR, reason.encode(), ref=xid, arg=err))
        self.outq.append(n.Frame(n.T_END, ref=xid, arg=n.END_REJECTED))

    # ---- sending --------------------------------------------------------
    def _produce(self) -> None:
        """Move backend output for the open exchange into the text buffer.
        Only items of the exchange's own generation count."""
        for gen, kind, value in self.runner.drain():
            if self.exchange is None or gen != self.exchange_gen or self.backend_done:
                continue
            if kind == "text":
                data = value.encode("utf-8")
                room = self.max_reply_bytes - self.reply_bytes
                if len(data) > room:
                    data = data[:n.utf8_cut(data, room)]
                    self.end_status = n.END_TRUNCATED
                    self.backend_done = True
                    self.runner.cancel()
                self.pending_text += data
                self.reply_bytes += len(data)
            elif kind == "error":
                self.backend_error = value
            elif kind == "hung":
                self.backend_error = value
                self.stats["backend_hung"] += 1
                self._event("backend_hung", xid=self.exchange, reason=value)
                self.say(f"backend hung: {value}")
            elif kind == "done":
                self.backend_done = True

    def _end(self, status: int) -> None:
        self.outq.append(n.Frame(n.T_END, ref=self.exchange, arg=status))
        self._event("end_queued", xid=self.exchange, status=status)
        self.exchange = None
        self.exchange_gen = None
        self.pending_text.clear()

    def _send(self, f: n.Frame) -> bool:
        """ncp_send one frame. False when the ring is full."""
        try:
            self.session.send(f)
        except n.NcprotoError as e:
            if e.code == n.E_FULL:
                self.stats["ring_full"] += 1
                return False
            if e.code == n.E_UNSUPPORTED:
                self._event("frame_unsupported", type=f.type_name)
                return True              # drop it: the device did not advertise it
            raise
        self.unflushed.append(f)
        return True

    def _pump_out(self) -> int:
        if self.mute:
            return 0
        sent = 0
        while True:
            while self.outq:
                if not self._send(self.outq[0]):
                    return sent
                self.outq.pop(0)
                sent += 1
            while self.exchange is not None and self.pending_text:
                chunk = utf8_prefix(bytes(self.pending_text))
                if not self._send(n.Frame(n.T_TEXT_DELTA, chunk, ref=self.exchange)):
                    return sent
                del self.pending_text[:len(chunk)]
                sent += 1
            if self.exchange is not None and self.backend_done and not self.pending_text:
                if self.backend_error is not None:
                    reason = utf8_prefix(f"backend error: {self.backend_error}".encode("utf-8"))
                    self.outq.append(n.Frame(n.T_ERROR, reason, ref=self.exchange,
                                             arg=n.ERR_BACKEND))
                    self.say(f"backend error: {self.backend_error}")
                    self._end(n.END_ERROR)
                else:
                    self._end(self.end_status)
                continue
            return sent

    def _maybe_ping(self, now: float) -> None:
        if self.peer_hello and not self.busy() and now >= self.next_ping:
            self.next_ping = now + n.PING_INTERVAL_MS / 1000
            token = next_token()
            self.ping_sent[token] = now
            self.outq.append(n.Frame(n.T_PING, ref=token))

    def _delivered(self, f: n.Frame) -> None:
        """A frame is now in device memory (its flush succeeded)."""
        if self.log:
            self.log.frame("tx", f, epoch=self.epoch)
        if f.type == n.T_DEBUG_INJECT and not f.flags & n.F_MORE:
            self.inject_done = True
        elif f.type == n.T_END:
            self.ends.append((self.epoch, f.ref, f.arg))
            self._event("end", xid=f.ref, status=f.arg)
            self.say(f"END xid {f.ref} status {f.arg}")
            if self.screenshot:
                self.screenshot_pending = True
                self._request_screenshot()
            elif self.exit_after_end and self.exit_code is None and len(self.ends) == 1:
                self.exit_code = EXIT_OK if f.arg == n.END_OK else EXIT_FAILED


def stderr_say(msg: str) -> None:
    print(f"nanoclaude: {msg}", file=sys.stderr, flush=True)
