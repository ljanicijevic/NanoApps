"""Daemon against the fake device: handshake, exchanges, CANCEL, PING, ERROR,
backpressure, latency and the debug frames. No device, network or `claude`."""

import unittest

from nanoclaude import ncproto as n
from nanoclaude.daemon import EXIT_FAILED, EXIT_OK

from tests.test_daemon_support import RigTestCase, ScriptedBackend, build_ncproto


def setUpModule():
    build_ncproto()


def h2d(rig, xid=None, types=None):
    return [f for f in rig.app.received
            if (xid is None or f.ref == xid) and (types is None or f.type in types)]


class ExchangeTest(RigTestCase):
    def assert_ordered_reply(self, rig, xid, text, status=n.END_OK):
        frames = h2d(rig, xid, (n.T_TEXT_DELTA, n.T_END))
        self.assertGreater(len(frames), 0)
        self.assertEqual(frames[-1].type, n.T_END, "END is the last frame of the exchange")
        self.assertEqual(frames[-1].arg, status)
        self.assertEqual(sum(f.type == n.T_END for f in frames), 1, "exactly one END")
        self.assertTrue(all(f.type == n.T_TEXT_DELTA for f in frames[:-1]))
        seqs = [f.seq for f in frames]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual("".join(f.text for f in frames[:-1]), text)
        self.assertEqual(rig.app.transcripts[xid], text)

    def test_handshake_and_prompt(self):
        rig = self.rig(backend=ScriptedBackend(["Hello from the host!"], chunk=4))
        rig.handshake()
        self.assertEqual(rig.app.received[0].type, n.T_HELLO)
        self.assertEqual(rig.app.received[0].text, "nanoclaude/0.1")
        self.assertEqual(rig.daemon.peer_caps, n.CAP_DEBUG_INJECT | n.CAP_DEBUG_SCREENSHOT)
        self.assertEqual(rig.exchange("Hi"), (1, n.END_OK))
        self.assertEqual(rig.backend.prompts, ["Hi"])
        self.assert_ordered_reply(rig, 1, "Hello from the host!")
        self.assertEqual([(x, st) for _, x, st in rig.daemon.ends], [(1, n.END_OK)])
        self.assertEqual(rig.daemon.ends[0][0], rig.daemon.epoch)

    def test_multi_turn_keeps_the_backend(self):
        rig = self.rig(backend=ScriptedBackend(["one", "two"]))
        rig.handshake()
        rig.exchange("first")
        rig.exchange("second")
        self.assertEqual(rig.backend.history, ["first", "second"])
        self.assertEqual(rig.backend.resets, 1)              # only at the first attach
        self.assert_ordered_reply(rig, 1, "one")
        self.assert_ordered_reply(rig, 2, "two")

    def test_reply_longer_than_ring_streams_completely(self):
        text = "".join(f"line {i}: héllo wörld ✓ — 日本語 🎉\n" for i in range(700))
        self.assertGreater(len(text.encode()), 8 * n.H2D_RING_SIZE)
        rig = self.rig(backend=ScriptedBackend([text], chunk=997))
        rig.handshake()
        self.assertEqual(rig.exchange("long please", max_s=120), (1, n.END_OK))
        self.assert_ordered_reply(rig, 1, text)
        self.assertGreater(rig.daemon.stats["ring_full"], 0, "the ring filled (backpressure)")
        for f in h2d(rig, 1, (n.T_TEXT_DELTA,)):
            self.assertLessEqual(len(f.payload), n.MAX_PAYLOAD)

    def test_long_prompt_in_fragments(self):
        prompt = "ä" * 1500 + "end"                     # 3003 bytes, several D2H ring loads
        rig = self.rig()
        rig.handshake()
        rig.exchange(prompt)
        self.assertEqual(rig.backend.prompts, [prompt])

    def test_cancel_ends_with_cancelled(self):
        backend = ScriptedBackend(["a" * 200], chunk=10, block_after=3)
        rig = self.rig(backend=backend)
        rig.handshake()
        rig.app.prompt("stream slowly")
        rig.run_until(lambda: len(rig.app.transcripts.get(1, "")) >= 30, what="first deltas")
        self.assertEqual(rig.app.cancel(), 1)
        rig.run_until(lambda: any(f.type == n.T_END for f in h2d(rig, 1)), what="END")
        ends = h2d(rig, 1, (n.T_END,))
        self.assertEqual([f.arg for f in ends], [n.END_CANCELLED])
        self.assertGreaterEqual(backend.cancels, 1)
        self.assertTrue(backend.finished.wait(5), "stream() ended after cancel()")
        rig.run_for(1.0)
        self.assertEqual(len(h2d(rig, 1, (n.T_END,))), 1)
        self.assertEqual(h2d(rig, 1, (n.T_TEXT_DELTA,))[-1].seq < ends[0].seq, True)
        # The daemon keeps serving.
        backend.block_after = None
        self.assertEqual(rig.exchange("again"), (2, n.END_OK))

    def test_cancel_for_unknown_exchange_is_ignored(self):
        rig = self.rig()
        rig.handshake()
        rig.exchange("one")
        rig.app.out.append(n.Frame(n.T_CANCEL, ref=1))      # already ended
        rig.app.out.append(n.Frame(n.T_CANCEL, ref=77))     # never seen
        rig.run_for(1.0)
        self.assertEqual(len(h2d(rig, types=(n.T_END,))), 1)

    def test_backend_error_becomes_error_frame_and_daemon_keeps_serving(self):
        class BackendError(Exception):
            pass
        rig = self.rig(backend=ScriptedBackend([BackendError("Claude is not logged in"), "ok"]))
        rig.handshake()
        self.assertEqual(rig.exchange("q1"), (1, n.END_ERROR))
        errors = h2d(rig, 1, (n.T_ERROR,))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].arg, n.ERR_BACKEND)
        self.assertIn("Claude is not logged in", errors[0].text)
        frames = h2d(rig, 1)
        self.assertEqual([f.type for f in frames][-2:], [n.T_ERROR, n.T_END])
        self.assertEqual(rig.exchange("q2"), (2, n.END_OK))
        self.assert_ordered_reply(rig, 2, "ok")

    def test_error_reason_is_readable_and_bounded(self):
        rig = self.rig(backend=ScriptedBackend([RuntimeError("x" * 1000), RuntimeError("")]))
        rig.handshake()
        rig.exchange("a")
        rig.exchange("b")
        errors = h2d(rig, types=(n.T_ERROR,))
        self.assertEqual(len(errors[0].payload), n.MAX_PAYLOAD)
        self.assertEqual(errors[1].text, "backend error: RuntimeError")

    def test_busy_prompt_rejected(self):
        backend = ScriptedBackend(["slow" * 50], block_after=1)
        rig = self.rig(backend=backend)
        rig.handshake()
        rig.app.prompt("first")
        rig.run_until(lambda: rig.daemon.exchange == 1, what="exchange 1")
        # A broken device starts xid 2 while 1 is open.
        rig.app.out.append(n.Frame(n.T_PROMPT, b"second", ref=2))
        rig.run_until(lambda: h2d(rig, 2, (n.T_END,)), what="reject of xid 2")
        self.assertEqual([(f.type, f.arg) for f in h2d(rig, 2)],
                         [(n.T_ERROR, n.ERR_BUSY), (n.T_END, n.END_REJECTED)])
        self.assertEqual(rig.daemon.exchange, 1)
        rig.app.cancel()
        rig.run_until(lambda: h2d(rig, 1, (n.T_END,)), what="END 1")

    def test_too_long_and_empty_prompts_rejected(self):
        rig = self.rig()
        rig.handshake()
        rig.app.prompt("x" * (n.PROMPT_MAX + 1))
        rig.run_until(lambda: rig.app.ends, what="reject")
        self.assertEqual(rig.app.ends[-1], (1, n.END_REJECTED))
        self.assertEqual(h2d(rig, 1, (n.T_ERROR,))[0].arg, n.ERR_TOO_LONG)
        self.assertEqual(rig.exchange(""), (2, n.END_REJECTED))
        self.assertEqual(rig.backend.prompts, [])

    def test_truncation(self):
        rig = self.rig(backend=ScriptedBackend(["é" * 400], chunk=50),
                       daemon_kw={"max_reply_bytes": 301})
        rig.handshake()
        self.assertEqual(rig.exchange("q"), (1, n.END_TRUNCATED))
        self.assertEqual(rig.app.transcripts[1], "é" * 150)

    def test_ping_both_ways(self):
        rig = self.rig()
        rig.handshake()
        rig.app.ping(0xABCD)
        rig.run_until(lambda: any(f.type == n.T_PING and f.flags & n.F_REPLY and f.ref == 0xABCD
                                  for f in rig.app.received), what="PING reply")
        rig.run_for(n.PING_INTERVAL_MS / 1000 + 1)
        self.assertGreaterEqual(len(rig.app.pings), 1, "idle host PING answered by the device")
        self.assertEqual(rig.daemon.ping_sent, {}, "the device's reply was matched")

    def test_rejected_device_frame_gets_error(self):
        rig = self.rig()
        rig.handshake()
        # TEXT_DELTA may not travel device to host: the library rejects it.
        s = rig.app.session
        rig.app.out.append(n.Frame(n.T_PING, ref=5))
        rig.run_until(lambda: any(f.ref == 5 for f in rig.app.received), what="ping")
        next_seq = s.info().tx_seq              # the next sequence number the device uses
        # Forge a frame with the session's seed straight into the ring.
        frame = n.encode(n.Frame(n.T_TEXT_DELTA, b"bad", seq=next_seq, ref=1), s.seed)
        mb = bytearray(s.mailbox)
        head = int.from_bytes(mb[n.HDR_HEAD:n.HDR_HEAD + 4], "little")
        self.assertLess(head + len(frame), n.D2H_RING_SIZE)
        rig.app.running = False
        page0 = bytearray(s.page0)
        page0[n.D2H_RING_OFF + head:n.D2H_RING_OFF + head + len(frame)] = frame
        page0[n.HDR_HEAD:n.HDR_HEAD + 4] = (head + len(frame)).to_bytes(4, "little")
        hb = int.from_bytes(page0[n.HDR_HEARTBEAT:n.HDR_HEARTBEAT + 4], "little") + 1
        page0[n.HDR_HEARTBEAT:n.HDR_HEARTBEAT + 4] = hb.to_bytes(4, "little")
        page0[n.HDR_CRC:n.HDR_CRC + 4] = n.crc32(bytes(page0[:n.HDR_CRC])).to_bytes(4, "little")
        rig.dev.mem.write(rig.app.address, bytes(page0))
        rig.daemon.step()
        self.assertEqual(rig.daemon.stats["rejected"], 1)
        # Sent into the ring (logged as tx only once a flush delivers it).
        err = [f for f in rig.log.sent(n.T_ERROR) + rig.daemon.unflushed
               if f.type == n.T_ERROR][-1]
        self.assertEqual((err.arg, err.ref), (n.ERR_PROTOCOL, next_seq))
        self.assertIn("TEXT_DELTA", err.text)


class LatencyTest(RigTestCase):
    def test_exchange_with_80ms_per_call(self):
        """A slow link still completes an exchange: with 80 ms per transport
        call, two consecutive page 0 reads span at most 160 ms from the
        earlier read's issue to the later read's completion, inside the
        200 ms window. (With the liveness rule dated at the earlier read's
        issue, about 100 ms per call is the limit.)"""
        rig = self.rig(backend=ScriptedBackend(["slow link reply " * 300]), latency=0.080)
        rig.handshake()
        self.assertEqual(rig.exchange("hi", max_s=600), (1, n.END_OK))
        self.assertEqual(rig.app.transcripts[1], "slow link reply " * 300)

    def test_300ms_per_call_never_writes_unguarded_then_completes(self):
        """docs/protocol.md 9.2: a change only counts between two page 0 reads
        at most 200 ms apart, so with 300 ms per call no write can be proven
        safe. The daemon must write nothing, not crash, and complete the
        exchange correctly once calls are fast enough again."""
        rig = self.rig(backend=ScriptedBackend(["patience pays"]), latency=0.300)
        rig.run_for(30)
        self.assertEqual(rig.dev.writes, [], "no write without a proven-live heartbeat")
        self.assertGreater(rig.daemon.stats["write_refusals"], 0)
        self.assertNotIn(rig.daemon.state, ("lost",))
        rig.dev.latency = 0.0
        rig.handshake()
        self.assertEqual(rig.exchange("hi"), (1, n.END_OK))
        self.assertEqual(rig.app.transcripts[1], "patience pays")

    def test_300ms_mid_exchange(self):
        rig = self.rig(backend=ScriptedBackend(["x" * 5000], chunk=100, block_after=5))
        rig.handshake()
        rig.app.prompt("go")
        rig.run_until(lambda: rig.app.transcripts.get(1), what="first delta")
        rig.dev.latency = 0.300
        mark = len(rig.dev.writes)
        rig.backend.block_after = None
        rig.backend.cancelled.set()           # unblock the stream
        rig.run_for(20)
        self.assertEqual(rig.writes_since(mark), [])
        rig.dev.latency = 0.0
        rig.run_until(lambda: rig.app.ends, what="END")
        self.assertEqual(len(h2d(rig, 1, (n.T_END,))), 1)


class DebugFramesTest(RigTestCase):
    def test_inject_screenshot_exit_after_end(self):
        rig = self.rig(backend=ScriptedBackend(["shot"]),
                       daemon_kw={"inject": "hello", "screenshot": True, "exit_after_end": True})
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, EXIT_OK)
        self.assertEqual(rig.backend.prompts, ["hello"])
        injects = h2d(rig, types=(n.T_DEBUG_INJECT,))
        self.assertEqual(len(injects), 1)
        self.assertEqual(injects[0].arg, n.INJECT_SEND)
        types = [f.type for f in rig.app.received]
        self.assertLess(types.index(n.T_END), types.index(n.T_DEBUG_SCREENSHOT))
        self.assertEqual(rig.app.screenshots, [rig.daemon.screenshot_results[0][0]])

    def test_long_inject_uses_more(self):
        text = "ü" * 300
        rig = self.rig(daemon_kw={"inject": text, "exit_after_end": True})
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        injects = h2d(rig, types=(n.T_DEBUG_INJECT,))
        self.assertEqual([f.flags for f in injects], [n.F_MORE, n.F_MORE, 0])   # 256+256+88 bytes
        self.assertEqual([f.arg for f in injects], [0, 0, n.INJECT_SEND])
        self.assertEqual(rig.backend.prompts, [text])

    def test_exit_after_end_nonzero_on_error(self):
        rig = self.rig(backend=ScriptedBackend([RuntimeError("boom")]),
                       daemon_kw={"inject": "x", "exit_after_end": True})
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, EXIT_FAILED)

    def test_inject_without_capability_fails(self):
        rig = self.rig(caps=0, daemon_kw={"inject": "x", "exit_after_end": True})
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, EXIT_FAILED)
        self.assertEqual(h2d(rig, types=(n.T_DEBUG_INJECT,)), [])

    def test_screenshot_without_capability_fails(self):
        rig = self.rig(caps=n.CAP_DEBUG_INJECT,
                       daemon_kw={"inject": "x", "screenshot": True, "exit_after_end": True})
        rig.run_until(lambda: rig.daemon.exit_code is not None, what="exit")
        self.assertEqual(rig.daemon.exit_code, EXIT_FAILED)

    def test_run_timeout(self):
        rig = self.rig(launch=False, daemon_kw={"exit_after_end": True})
        self.assertEqual(rig.daemon.run(timeout=3), 124)
        self.assertEqual(rig.dev.writes, [])


if __name__ == "__main__":
    unittest.main()
