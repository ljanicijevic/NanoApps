"""The daemon's write safety against the fake device (docs/protocol.md 9.2,
HANDOFF-nanoclaude.md "No stray RAM writes"). Every test also passes the
RigTestCase checks: the fake's guard never fires, no write lands outside a
live session, every write comes from HostWriter.flush() and is immediately
preceded by a read of that mailbox's page 0."""

import secrets
import unittest

from nanoclaude import ncproto as n
from nanoclaude.daemon import EXIT_LOST, IDLE_POLL_S, STREAM_POLL_S, Daemon

from tests.test_daemon_support import REPO, RigTestCase, ScriptedBackend, build_ncproto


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
                state = {"mark": None}
                start_reads = rig.dev.reads

                def hook(dev, kind, state=state, at=start_reads + offset):
                    # Just before a read returns, so a guard read sees it.
                    if state["mark"] is None and kind == "read" and dev.reads >= at:
                        # Re-initialise the same block with a new nonce, heartbeat running.
                        dev.app.launch(address=dev.app.address, publish=False)
                        state["mark"] = len(dev.writes)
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
        # Liveness-only refusal keeps polling below 200 ms but not tightly:
        # 10 page 0 reads a second plus one trace-ring discovery (10 sectors).
        reads = rig.dev.reads
        rig.run_for(10)
        self.assertLessEqual(rig.dev.reads - reads, 10 * (10 + 11))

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
        self.assertIn(("r", boot_sector), new.ops[:first_write],
                      "discovery (trace ring) ran before the first write")
        self.assertIsNotNone(new.bound)
        rig.dev = new                          # tearDown checks the new link's write log


if __name__ == "__main__":
    unittest.main()
