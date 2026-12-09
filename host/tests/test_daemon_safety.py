"""The daemon's write safety against the fake device (docs/protocol.md 9.2,
HANDOFF-nanoclaude.md "No stray RAM writes"). Every test also passes the
RigTestCase checks: the fake's guard never fires, no write lands outside a
live session, every write comes from HostWriter.flush() and is immediately
preceded by a read of that mailbox's page 0."""

import secrets
import unittest

from nanoclaude import ncproto as n
import subprocess
import sys
import threading
import time

from nanoclaude import daemon as daemon_mod
from nanoclaude.daemon import (EXIT_LOST, IDLE_POLL_S, RECONNECT_TRIES, STALE_POLL_S,
                               STREAM_POLL_S, BackendRunner, Daemon, host_clock, next_token)

from tests.test_daemon_support import (REPO, RigTestCase, ScriptedBackend, build_ncproto,
                                       in_flush)


def setUpModule():
    build_ncproto()


def streaming_rig(tc, **kw):
    """A rig with an exchange in progress that keeps producing text."""
    rig = tc.rig(backend=lambda clock: ScriptedBackend(["z" * 100000], chunk=60, clock=clock,
                                                       pace=0.010, **kw),
                 daemon_kw={"max_reply_bytes": 200000})
    rig.handshake()
    rig.app.prompt("stream")
    rig.run_until(lambda: len(rig.app.transcripts.get(1, "")) > 500, what="streaming")
    return rig


class WritePathTest(RigTestCase):
    def test_single_write_path_in_source(self):
        """daemon.py calls Transport.write_page in one place: the
        write_sector callback handed to HostWriter."""
        src = (REPO / "host" / "nanoclaude" / "daemon.py").read_text()
        self.assertEqual(src.count(".write_page("), 1)
        self.assertEqual(src.count("write_sector=lambda off, block: transport.write_page("), 1)
        self.assertNotIn("host_writes(", src)
        self.assertNotIn(".write_sector(", src)


class NonceChangeTest(RigTestCase):
    def test_nonce_change_mid_stream_stops_all_writes(self):
        """The nonce changes in page 0 (another app instance took the block,
        not published) at many points of the write cycle, including between
        the guard reads of one flush. Zero writes may follow."""
        for offset in range(0, 24, 3):
            with self.subTest(read_offset=offset):
                rig = streaming_rig(self)
                state = {"mark": None, "logmark": None}
                start_reads = rig.dev.reads

                def hook(dev, kind, state=state, at=start_reads + offset):
                    # Just before a read returns, so a guard read sees it.
                    if state["mark"] is None and kind == "read" and dev.reads >= at:
                        # Re-initialise the same block with a new nonce, heartbeat running.
                        dev.app.launch(address=dev.app.address, publish=False)
                        state["mark"] = len(dev.writes)
                        state["logmark"] = len(rig.log.records)
                rig.dev.hooks.append(hook)
                rig.run_for(10)
                self.assertIsNotNone(state["mark"])
                self.assertGreater(state["mark"], 0, "writes were flowing before the change")
                self.assertEqual(rig.writes_since(state["mark"]), [],
                                 "a write followed the nonce change")
                self.assertEqual(rig.daemon.state, "discover")
                self.assertGreaterEqual(rig.backend.cancels, 1)
                self.assertTrue(rig.backend.finished.wait(5))
                self.assertTrue(rig.log.events("detach"))
                # Frames put in the ring after the change never reached the
                # device, so the log must not show them as sent.
                after = rig.log.records[state["logmark"]:]
                self.assertEqual([r for r in after if r[0] == "frame" and r[1] == "tx"], [])


class AppExitTest(RigTestCase):
    def test_magic_cleared_mid_stream(self):
        rig = streaming_rig(self)
        rig.app.exit(teardown=True)          # app exit: frame loop stops, magic cleared
        mark = len(rig.dev.writes)
        rig.run_for(10)
        self.assertEqual(rig.writes_since(mark), [])
        self.assertGreaterEqual(rig.backend.cancels, 1)
        self.assertEqual(rig.daemon.state, "discover")
        self.assertIn("E_MAGIC", rig.log.events("detach")[0]["reason"])
        # It comes back: a new launch is discovered and served.
        rig.backend.replies = ["back again"]
        rig.app.launch()
        rig.handshake()
        self.assertEqual(rig.exchange("hi"), (1, n.END_OK))
        self.assertEqual(rig.app.transcripts[1], "back again")

    def test_frozen_heartbeat_stops_writes_within_window(self):
        """App exit as measured (docs/link.md): the frame loop stops at once,
        magic and nonce stay valid until prepare_unload runs much later."""
        rig = streaming_rig(self)
        rig.app.exit(teardown=False)
        stopped = rig.clock.t
        rig.run_for(10)
        late = [t for t, _ in rig.dev.writes if t > stopped + n.WRITE_LIVE_MS / 1000 + 0.01]
        self.assertEqual(late, [], "a write landed after the write window")
        self.assertTrue(rig.log.events("write_waiting"))
        self.assertTrue(rig.log.events("device_offline"))

    def test_poll_rate_while_device_silent(self):
        """Liveness-only refusal keeps polling below 200 ms but not tightly:
        one page 0 read per 100 ms cycle, plus one trace-ring discovery per
        second. Counted exactly, on a virtual clock, with no backend thread."""
        rig = self.rig()
        rig.handshake()
        rig.exchange("one")
        rig.app.exit(teardown=False)
        rig.run_until(lambda: rig.daemon.offline_reported, what="offline")
        rig.run_for(1.0)
        discoveries = []
        real_find = rig.dev.find_mailbox

        def counting_find():
            discoveries.append(rig.clock.t)
            return real_find()
        rig.dev.find_mailbox = counting_find
        reads, writes, intervals = rig.dev.reads, len(rig.dev.writes), []
        end = rig.clock.t + 10
        while rig.clock.t < end - 1e-9:
            intervals.append(rig.step())
        self.assertEqual(set(intervals), {STALE_POLL_S})
        self.assertEqual(len(intervals), 100)
        self.assertEqual(len(discoveries), 10)
        boot_and_ring = 2 + 9                 # boot report sectors + trace ring sectors
        self.assertEqual(rig.dev.reads - reads, len(intervals) + boot_and_ring * len(discoveries))
        self.assertEqual(len(rig.dev.writes), writes)

    def test_relaunch_at_new_address_without_teardown(self):
        rig = streaming_rig(self)
        old = (rig.app.address, rig.app.nonce)
        rig.app.exit(teardown=False)
        rig.run_for(2)
        # The old block keeps a valid magic; the new instance publishes NCMB.
        addr, nonce = rig.app.launch()
        self.assertNotEqual(addr, old[0])
        rig.run_until(lambda: rig.daemon.addr == addr and rig.daemon.state == "active",
                      what="re-attach at the new address")
        self.assertEqual(rig.backend.resets, 2)
        rig.backend.replies = ["fresh"]
        self.assertEqual(rig.exchange("again"), (1, n.END_OK))
        self.assertTrue(all(a >= addr for _, a in rig.dev.writes[-5:]))


class NewSessionTest(RigTestCase):
    def test_new_nonce_new_address_resets_backend(self):
        rig = self.rig()
        rig.handshake()
        rig.exchange("one")
        self.assertEqual(rig.backend.resets, 1)
        first = (rig.daemon.addr, rig.daemon.nonce, rig.daemon.epoch)
        rig.app.exit(teardown=True)
        addr, nonce = rig.app.launch()
        rig.handshake()
        self.assertEqual((rig.daemon.addr, rig.daemon.nonce), (addr, nonce))
        self.assertNotEqual(rig.daemon.addr, first[0])
        self.assertNotEqual(rig.daemon.epoch, first[2])
        self.assertEqual(rig.backend.resets, 2)
        self.assertEqual(rig.backend.history, [])
        self.assertEqual(rig.exchange("two"), (1, n.END_OK))
        self.assertEqual(rig.backend.history, ["two"])

    def test_same_block_new_nonce_published(self):
        rig = self.rig()
        rig.handshake()
        addr = rig.app.address
        rig.app.exit(teardown=True)
        rig.app.launch(address=addr)
        rig.handshake()
        self.assertEqual(rig.daemon.nonce, rig.app.nonce)
        self.assertEqual(rig.backend.resets, 2)

    def test_epoch_is_fresh_and_random_per_attach(self):
        self.assertIs(Daemon.__init__.__kwdefaults__["randbits"], secrets.randbits)
        rig = self.rig()
        rig.handshake()
        for _ in range(3):
            rig.app.exit(teardown=True)
            rig.app.launch(address=rig.app.address)
            rig.handshake()
        self.assertEqual(rig.daemon.stats["attaches"], 4)
        used = [int(e["epoch"], 16) for e in rig.log.events("attach")]
        self.assertEqual(len(set(used)), 4)
        self.assertNotIn(0, used)

    def test_corrupt_reattaches_with_new_epoch_same_conversation(self):
        rig = self.rig(backend=ScriptedBackend(["a", "b"]))
        rig.handshake()
        rig.exchange("one")
        epoch = rig.daemon.epoch
        rig.daemon._detach("simulated NCP_E_CORRUPT")    # what _cycle does on E_CORRUPT
        rig.handshake()
        self.assertNotEqual(rig.daemon.epoch, epoch)
        self.assertEqual(rig.backend.resets, 1, "same device session: history kept")
        self.assertEqual(rig.app.sessions, 2)
        self.assertEqual(rig.exchange("two"), (1, n.END_OK))


class AttachTest(RigTestCase):
    def test_frozen_app_is_never_written_and_attach_is_rate_limited(self):
        rig = self.rig()
        rig.app.running = False               # published, valid magic, no frames
        rig.app.last_frame_t = rig.clock.t - 10
        rig.run_for(20)
        self.assertEqual(rig.dev.writes, [])
        attaches = rig.daemon.stats["attaches"]
        self.assertGreaterEqual(attaches, 2)
        self.assertLessEqual(attaches, 20 / (n.ATTACH_TIMEOUT_MS / 1000) + 1)
        rig.app.running = True
        rig.handshake()

    def test_no_mailbox_then_launch(self):
        rig = self.rig(launch=False)
        rig.run_for(5)
        self.assertEqual(rig.dev.writes, [])
        self.assertTrue(rig.log.events("no_mailbox"))
        rig.app.launch()
        rig.handshake()

    def test_discovery_uses_newest_publication(self):
        rig = self.rig(launch=False)
        rig.app.launch()
        rig.app.exit(teardown=True)
        addr, _ = rig.app.launch()
        rig.handshake()
        self.assertEqual(rig.daemon.addr, addr)

    def test_other_host_takes_over(self):
        rig = self.rig()
        rig.handshake()
        # Another daemon attaches with its own epoch (simulated: the device
        # adopts a host header the fake writes directly).
        s = n.Session.host(rig.dev.mem.read(rig.app.address, 512), rig.app.nonce, 0x0DD0E90C)
        rig.dev.mem.write(rig.app.address + n.HOST_AREA_OFF, s.host_area)
        rig.app.frame()
        mark = len(rig.dev.writes)
        rig.run_for(5)
        self.assertEqual(rig.daemon.state, "discover")
        self.assertIn("E_DETACHED", rig.log.events("detach")[0]["reason"])
        self.assertEqual(rig.writes_since(mark), [], "the old host stops writing")
        self.assertIn((rig.app.address, rig.app.nonce), rig.daemon.refused)


class PollingTest(RigTestCase):
    def test_idle_poll_rate(self):
        rig = self.rig()
        rig.handshake()
        rig.run_for(2)
        reads, writes = rig.dev.reads, len(rig.dev.writes)
        intervals = []
        end = rig.clock.t + 60
        while rig.clock.t < end:
            intervals.append(rig.step())
        self.assertTrue(all(i in (IDLE_POLL_S, STREAM_POLL_S) for i in intervals))
        self.assertGreater(intervals.count(IDLE_POLL_S), 0.8 * len(intervals))
        per_s = (rig.dev.reads - reads) / 60
        self.assertLess(per_s, 12, "idle polling is not tight")
        # Idle: the host commits its header about once a second, no more.
        self.assertLess((len(rig.dev.writes) - writes) / 60, 2.5)
        self.assertGreater(len(rig.dev.writes) - writes, 0)

    def test_streaming_poll_interval(self):
        rig = streaming_rig(self)
        self.assertEqual(rig.step(), STREAM_POLL_S)


class TransportLossTest(RigTestCase):
    def test_lost_link_exits_without_reopen(self):
        rig = self.rig()
        rig.handshake()
        rig.dev.fail_reads_after = rig.dev.reads
        self.assertEqual(rig.daemon.run(timeout=10), EXIT_LOST)
        self.assertTrue(rig.log.events("transport_lost"))

    def test_reopen_rediscovers_before_writing(self):
        rig = self.rig()
        rig.handshake()
        old_dev = rig.dev
        opened = []

        def reopen():
            # A new link to the same fake RAM: a fresh transport object.
            from tests.test_daemon_support import CheckedFakeDevice
            dev = CheckedFakeDevice.__new__(CheckedFakeDevice)
            dev.__dict__.update(old_dev.__dict__)
            dev.ops = []
            dev.fail_reads_after = None
            dev.bound = None
            opened.append(dev)
            return dev
        rig.daemon.reopen = reopen
        old_dev.fail_reads_after = old_dev.reads
        old_dev.close = lambda: None
        rig.run_until(lambda: opened and rig.daemon.state == "active", what="reattach")
        new = opened[0]
        first_write = next(i for i, op in enumerate(new.ops) if op[0] == "w")
        from nanoclaude.transport import BOOT_REPORT
        boot_sector = BOOT_REPORT - BOOT_REPORT % 512
        self.assertIn(("r", boot_sector), [op[:2] for op in new.ops[:first_write]],
                      "discovery (trace ring) ran before the first write")
        self.assertIsNotNone(new.bound)
        rig.dev = new                          # tearDown checks the new link's write log


if __name__ == "__main__":
    unittest.main()


class SlowCancelBackend:
    """Notices cancel() late, as a subprocess-backed backend does: after the
    first chunk it blocks until released, then yields (or raises) once more.
    Later streams reply normally."""

    def __init__(self, late="OLD-LATE "):
        self.late = late
        self.release = threading.Event()
        self.calls = 0
        self.cancels = 0
        self.resets = 0
        self.prompts = []

    def stream(self, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        if self.calls == 1:
            yield "old-1 "
            self.release.wait(10)
            if isinstance(self.late, Exception):
                raise self.late
            yield self.late
            return
        yield "fresh reply"

    def cancel(self):
        self.cancels += 1

    def reset(self):
        self.resets += 1


class CrossSessionTest(RigTestCase):
    """Review round 1, finding 1: exchange ids restart at 1 in every
    session, so nothing a previous session's backend thread produces may be
    taken for the new session's exchange 1."""

    def check_no_leak(self, late, new_session):
        be = SlowCancelBackend(late)
        rig = self.rig(backend=be)
        self.addCleanup(be.release.set)
        rig.handshake()
        rig.app.prompt("first")
        rig.run_until(lambda: "old-1" in rig.app.transcripts.get(1, ""), what="first chunk")
        new_session(rig)
        rig.handshake()
        rig.app.prompt("second")
        rig.run_until(lambda: rig.daemon.exchange == 1, what="new exchange 1")
        rig.run_for(0.2)
        be.release.set()                      # the old stream wakes up and yields once more
        rig.run_until_real(lambda: [e for e in rig.app.ends if e[1] >= 0],
                           what="END of the new exchange")
        # (A re-attach ends the open exchange locally on the device: status -1.)
        self.assertEqual([e for e in rig.app.ends if e[1] >= 0], [(1, n.END_OK)])
        self.assertEqual(rig.app.transcripts[1], "fresh reply")
        self.assertEqual(be.prompts, ["first", "second"])
        self.assertGreaterEqual(be.cancels, 1)

    def relaunch(self, rig):
        rig.app.exit(teardown=True)
        rig.run_for(1)
        rig.app.launch()

    def reattach(self, rig):
        rig.daemon._detach("simulated NCP_E_CORRUPT")   # same device session, new epoch

    def test_late_text_after_relaunch(self):
        self.check_no_leak("OLD-LATE ", self.relaunch)

    def test_late_error_after_relaunch(self):
        self.check_no_leak(RuntimeError("old failure"), self.relaunch)

    def test_late_text_after_reattach(self):
        self.check_no_leak("OLD-LATE ", self.reattach)

    def test_runner_generations_never_repeat_and_cancel_drains(self):
        a = BackendRunner(ScriptedBackend(["x"]))
        b = BackendRunner(ScriptedBackend(["y"]))
        gens = [a.start("p"), b.start("q"), a.start("r")]
        self.assertEqual(len(set(gens)), 3)
        self.assertEqual(gens, sorted(gens))
        deadline = time.monotonic() + 5
        while a.q.empty() and time.monotonic() < deadline:
            time.sleep(0.001)
        a.cancel()
        self.assertEqual(a.drain(), [])
        a._put(gens[2], "text", "late")       # a cancelled generation puts nothing
        self.assertEqual(a.drain(), [])
        tokens = [next_token() for _ in range(5)]
        self.assertEqual(len(set(tokens)), 5)
        self.assertNotIn(0, tokens)


class HungBackend:
    """Ignores cancel(): stream() blocks until the test releases it."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = 0
        self.cancels = 0
        self.resets = 0

    def stream(self, prompt):
        self.calls += 1
        if self.calls == 1:
            yield "a"
            self.release.wait(30)
            return
        yield f"reply {self.calls}"

    def cancel(self):
        self.cancels += 1

    def reset(self):
        self.resets += 1


class HungBackendTest(RigTestCase):
    def test_watchdog_fails_later_exchanges_with_error(self):
        be = HungBackend()
        rig = self.rig(backend=be, daemon_kw={"backend_hang_s": 0.3})
        self.addCleanup(be.release.set)
        rig.handshake()
        rig.app.prompt("one")
        rig.run_until_real(lambda: rig.app.transcripts.get(1), what="first chunk")
        rig.app.cancel()
        rig.run_until(lambda: [f for f in rig.app.received if f.type == n.T_END],
                      what="END 1")
        self.assertEqual([(f.ref, f.arg) for f in rig.app.received if f.type == n.T_END],
                         [(1, n.END_CANCELLED)])
        for xid in (2, 3):
            rig.app.prompt("next")
            rig.run_until_real(lambda: len(rig.app.ends) == xid - 1, what=f"END {xid}")
            self.assertEqual(rig.app.ends[-1], (xid, n.END_ERROR))
            err = [e for e in rig.app.errors if e[0] == xid]
            self.assertEqual(err[0][1], n.ERR_BACKEND)
            self.assertIn("has not stopped", err[0][2])
        self.assertEqual(be.calls, 1, "no second stream() while the first is stuck")
        self.assertEqual(rig.daemon.stats["backend_hung"], 2)
        self.assertEqual(len(rig.log.events("backend_hung")), 2)
        be.release.set()                      # the stuck stream finally ends
        rig.run_until_real(lambda: rig.daemon.runner.streaming is None, what="stream ended")
        rig.app.prompt("after")
        rig.run_until_real(lambda: len(rig.app.ends) == 3, what="END 4")
        self.assertEqual(rig.app.ends[-1], (4, n.END_OK))
        self.assertEqual(rig.app.transcripts[4], "reply 2")


class ReassemblyTest(RigTestCase):
    def test_cancel_drops_partial_prompt(self):
        rig = self.rig()
        rig.handshake()
        rig.app.out.append(n.Frame(n.T_PROMPT, b"part one ", flags=n.F_MORE, ref=1))
        rig.run_until(lambda: 1 in rig.daemon.prompt_parts, what="fragment")
        rig.app.out.append(n.Frame(n.T_CANCEL, ref=1))
        rig.run_until(lambda: not rig.daemon.prompt_parts, what="buffer dropped")
        rig.run_for(1)
        self.assertEqual(rig.backend.prompts, [])
        self.assertEqual([f for f in rig.app.received if f.type == n.T_END], [])


class RetryAcrossSessionsTest(RigTestCase):
    def test_inject_resent_when_session_ends_before_delivery(self):
        rig = self.rig(backend=ScriptedBackend(["ok"]),
                       daemon_kw={"inject": "hello", "exit_after_end": True})
        fired = []

        def hook(dev, kind):
            d = rig.daemon
            if not fired and kind == "read" and d.inject_queued and not d.inject_done:
                fired.append(dev.reads)
                dev.app.exit(teardown=True)   # the guard read sees the magic gone
        rig.dev.hooks.append(hook)
        rig.run_until(lambda: fired and rig.daemon.state == "discover", what="session lost")
        self.assertFalse(rig.daemon.inject_done)
        rig.app.launch()
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, 0)
        self.assertEqual(rig.backend.prompts, ["hello"])
        injects = [f for f in rig.app.received if f.type == n.T_DEBUG_INJECT]
        self.assertEqual(len(injects), 1)

    def test_screenshot_requested_again_in_next_session(self):
        rig = self.rig(backend=ScriptedBackend(["ok"]),
                       daemon_kw={"inject": "snap", "screenshot": True, "exit_after_end": True})
        fired = []

        def hook(dev, kind):
            d = rig.daemon
            if (not fired and kind == "read" and d.screenshot_wait is not None
                    and any(f.type == n.T_DEBUG_SCREENSHOT for f in d.unflushed)):
                fired.append(d.screenshot_wait)
                dev.app.exit(teardown=True)
        rig.dev.hooks.append(hook)
        rig.run_until(lambda: fired and rig.daemon.state == "discover", what="session lost")
        self.assertTrue(rig.daemon.screenshot_pending)
        rig.app.launch()
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, 0)
        token = rig.daemon.screenshot_results[0][0]
        self.assertNotEqual(token, fired[0], "a fresh token in the new session")
        self.assertEqual(rig.app.screenshots, [token])


class ReconnectTest(RigTestCase):
    def test_failed_reopen_is_bounded(self):
        for exc in (OSError("spawn failed"), subprocess.CalledProcessError(1, ["xcrun"]),
                    daemon_mod.TransportError("no iPod")):
            with self.subTest(exc=type(exc).__name__):
                rig = self.rig()
                rig.handshake()
                attempts = []

                def reopen(exc=exc, attempts=attempts, rig=rig):
                    attempts.append(rig.clock.t)
                    raise exc
                rig.daemon.reopen = reopen
                rig.dev.fail_reads_after = rig.dev.reads
                start = rig.clock.t
                self.assertEqual(rig.daemon.run(timeout=600), EXIT_LOST)
                self.assertEqual(len(attempts), RECONNECT_TRIES)
                gaps = [round(b - a) for a, b in zip(attempts, attempts[1:])]
                self.assertEqual(gaps, [1, 2, 4, 8, 10, 10, 10][:len(gaps)])
                self.assertLess(rig.clock.t - start, 120)
                self.assertEqual(len(rig.log.events("reopen_failed")), RECONNECT_TRIES)
                rig.dev.fail_reads_after = None


class ClockTest(RigTestCase):
    def test_default_clock_counts_through_sleep(self):
        clock = host_clock()
        if sys.platform == "darwin":
            self.assertIs(clock.func, time.clock_gettime)
            self.assertEqual(clock.args, (time.CLOCK_MONOTONIC,))
        elif hasattr(time, "CLOCK_BOOTTIME"):
            self.assertEqual(clock.args, (time.CLOCK_BOOTTIME,))
        d = Daemon(None, ScriptedBackend())
        self.assertIsInstance(d.clock(), float)
        rig = self.rig()
        rig.handshake()
        self.assertIs(rig.daemon.writer.clock, rig.daemon.clock)
        self.assertIs(rig.daemon.writer.guard.clock, rig.daemon.clock)


def adopt_foreign_host(dev, epoch=0x0DD0E90C):
    """Another daemon attaches: the device adopts a host header with a new
    epoch (written straight into the fake RAM, as that daemon's write)."""
    s = n.Session.host(dev.mem.read(dev.app.address, 512), dev.app.nonce, epoch)
    dev.mem.write(dev.app.address + n.HOST_AREA_OFF, s.host_area)
    dev.app.frame()


class ReplacedTest(RigTestCase):
    """A daemon replaced by another host never attaches to that address and
    nonce again, whichever call tells it (review of PR #21)."""

    def assert_never_reattaches(self, rig, key):
        attaches = rig.daemon.stats["attaches"]
        rig.run_for(10)
        self.assertEqual(rig.daemon.stats["attaches"], attaches, "re-attached to a taken mailbox")
        self.assertIn(key, rig.daemon.refused)
        self.assertNotEqual(rig.daemon.state, "active")
        self.assertTrue(rig.log.events("detach")[-1]["replaced"])

    def test_adopted_while_inside_flush(self):
        rig = self.rig(backend=ScriptedBackend(["x" * 3000], chunk=100))
        rig.handshake()
        key = (rig.app.address, rig.app.nonce)
        fired = []

        def hook(dev, kind):
            if not fired and kind == "read" and in_flush() and rig.backend.prompts:
                fired.append(dev.reads)
                adopt_foreign_host(dev)
        rig.dev.hooks.append(hook)
        rig.app.prompt("go")
        rig.run_until(lambda: fired, what="adoption during flush")
        rig.run_until(lambda: rig.daemon.state == "discover", what="detach")
        sessions = rig.app.sessions
        self.assert_never_reattaches(rig, key)
        self.assertEqual(rig.app.sessions, sessions, "the device was not taken back")

    def test_write_refused_detached_from_flush(self):
        """The binding of #18 reports the replacement from flush() itself:
        WriteRefused with code E_DETACHED, or with a ``replaced`` marker."""
        for marker in ("code", "attribute"):
            with self.subTest(marker=marker):
                rig = self.rig()
                rig.handshake()
                key = (rig.app.address, rig.app.nonce)
                if marker == "code":
                    err = n.WriteRefused("device acknowledged another host", n.E_DETACHED)
                else:
                    # A subclass, because #18's binding makes ``replaced`` a
                    # read-only property; this works with either binding.
                    class Replaced(n.WriteRefused):
                        replaced = True
                    err = Replaced("replaced", n.E_NONCE)

                def flush(err=err):
                    raise err
                rig.daemon.writer.flush = flush
                rig.daemon.dirty = True
                rig.daemon._flush()
                self.assertEqual(rig.daemon.state, "discover")
                self.assert_never_reattaches(rig, key)

    def test_magic_nonce_corrupt_still_reattach(self):
        rig = self.rig()
        rig.handshake()
        for code in (n.E_MAGIC, n.E_NONCE, n.E_VERSION, n.E_CORRUPT):
            self.assertFalse(daemon_mod.replaced(code))
        self.assertTrue(daemon_mod.replaced(n.E_DETACHED))
        rig.daemon.writer.flush = lambda: (_ for _ in ()).throw(
            n.WriteRefused("page 0 refused: E_NONCE", n.E_NONCE))
        rig.daemon.dirty = True
        rig.daemon._flush()
        rig.handshake()
        self.assertEqual(rig.daemon.stats["attaches"], 2)
        self.assertEqual(rig.daemon.refused, set())


class TwoDaemonsTest(RigTestCase):
    def test_no_back_and_forth(self):
        from nanoclaude.transport import Transport

        class View(Transport):
            """A second daemon's link to the same fake iPod."""

            def __init__(self, dev):
                self.dev = dev
                self.bound = None

            def read_sector(self, address):
                self.dev.bound = self.bound
                return self.dev.read_sector(address)

            def bind_mailbox(self, address, nonce):
                self.bound = (address, nonce)
                self.dev.bound = self.bound

            def write_page(self, address, data):
                self.dev.bound = self.bound
                self.dev.write_page(address, data)

        rig = self.rig(backend=ScriptedBackend(["from A"]))
        a = rig.daemon
        a.transport = View(rig.dev)
        rig.handshake()
        b = Daemon(View(rig.dev), ScriptedBackend(["from B"]), clock=rig.clock,
                   sleep=rig.clock.sleep)
        end = rig.clock.t + 20
        while rig.clock.t < end:
            a.step()
            b.step()
            rig.clock.sleep(0.02)
        self.assertEqual(a.stats["attaches"], 1)
        self.assertEqual(b.stats["attaches"], 1)
        self.assertEqual(b.state, "active")
        self.assertNotEqual(a.state, "active")
        self.assertEqual(rig.app.sessions, 2, "the device changed hosts exactly once")
        self.assertIn((rig.app.address, rig.app.nonce), a.refused)
        rig.app.prompt("who?")
        end = rig.clock.t + 10
        while not rig.app.ends and rig.clock.t < end:
            a.step()
            b.step()
            rig.clock.sleep(0.02)
        self.assertEqual(rig.app.transcripts[1], "from B")
        b.runner.cancel()
