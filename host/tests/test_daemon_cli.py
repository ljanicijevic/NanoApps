"""The command line (`python3 -m nanoclaude run ...`) against the fake device.
Runs the real entry point in a subprocess; no device, network or `claude`."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nanoclaude.__main__ import build_parser

from tests.test_daemon_support import REPO, build_ncproto

HAVE_BACKENDS = importlib.util.find_spec("nanoclaude.backends") is not None


def setUpModule():
    build_ncproto()


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nc-cli-test-"))
        self.fake = self.tmp / "nc-fake.bin"
        self.log = self.tmp / "nc.log"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args, timeout=60):
        env = dict(os.environ, PYTHONPATH=str(REPO / "host"))
        return subprocess.run([sys.executable, "-m", "nanoclaude", "run", *args],
                              cwd=self.tmp, env=env, capture_output=True, text=True,
                              timeout=timeout)

    def records(self):
        lines = self.log.read_text().splitlines()
        return [json.loads(line) for line in lines]      # every line is valid JSON

    def test_parser_contract(self):
        a = build_parser().parse_args(["run"])
        self.assertEqual((a.backend, a.fake, a.inject, a.screenshot, a.exit_after_end,
                          a.timeout, a.log), ("claude", None, None, False, False, None, None))
        a = build_parser().parse_args(["run", "--backend", "api", "--fake", "F", "--inject", "T",
                                       "--screenshot", "--exit-after-end", "--timeout", "2.5",
                                       "--log", "L"])
        self.assertEqual((a.backend, a.fake, a.inject, a.screenshot, a.exit_after_end,
                          a.timeout, a.log), ("api", "F", "T", True, True, 2.5, "L"))
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["run", "--backend", "gpt"])

    def test_test_plan_command(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "mock", "--inject", "hello",
                         "--exit-after-end", "--log", str(self.log), "--timeout", "30")
        self.assertEqual(p.returncode, 0, p.stderr)
        if not HAVE_BACKENDS:
            self.assertIn("built-in stub", p.stderr)
        recs = self.records()
        frames = [(r["dir"], r["type"]) for r in recs if "dir" in r]
        self.assertEqual(frames[:3], [("rx", "HELLO"), ("tx", "HELLO"), ("tx", "DEBUG_INJECT")])
        prompt = [r for r in recs if r.get("type") == "PROMPT"]
        self.assertEqual([(r["dir"], r["text"], r["ref"]) for r in prompt], [("rx", "hello", 1)])
        deltas = [r for r in recs if r.get("type") == "TEXT_DELTA"]
        self.assertTrue(deltas)
        self.assertTrue(all(r["dir"] == "tx" and r["ref"] == 1 for r in deltas))
        if not HAVE_BACKENDS:
            self.assertIn("hello", "".join(r["text"] for r in deltas))
        ends = [r for r in recs if r.get("type") == "END"]
        self.assertEqual([(r["dir"], r["ref"], r["arg"]) for r in ends], [("tx", 1, 0)])
        self.assertEqual(recs[-1], {**recs[-1], "event": "exit", "code": 0})
        self.assertIn("attach", [r.get("event") for r in recs])

    def test_screenshot_and_log_appends(self):
        args = ["--fake", str(self.fake), "--backend", "mock", "--inject", "snap",
                "--screenshot", "--exit-after-end", "--log", str(self.log), "--timeout", "30"]
        self.assertEqual(self.run_cli(*args).returncode, 0)
        p = self.run_cli(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        recs = self.records()
        self.assertEqual([r["event"] for r in recs if r.get("event") in ("start", "exit")],
                         ["start", "exit", "start", "exit"])
        shots = [r for r in recs if r.get("type") == "DEBUG_SCREENSHOT"]
        self.assertEqual([(r["dir"], r["flags"]) for r in shots], [("tx", 0), ("rx", 2)] * 2)
        types = [r.get("type") for r in recs[:len(recs) // 2]]
        self.assertLess(types.index("END"), types.index("DEBUG_SCREENSHOT"))

    def test_timeout_without_end(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "mock", "--exit-after-end",
                         "--timeout", "1", "--log", str(self.log))
        self.assertEqual(p.returncode, 124)
        self.assertIn("timeout", [r.get("event") for r in self.records()])

    def test_timeout_alone_ends_cleanly(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "mock", "--timeout", "1")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_bad_timeout(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "mock", "--timeout", "0")
        self.assertEqual(p.returncode, 2)

    @unittest.skipIf(HAVE_BACKENDS, "nanoclaude.backends (#5) is installed")
    def test_real_backends_need_issue_5(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "claude", "--timeout", "1")
        self.assertEqual(p.returncode, 2, "a missing backend is a setup error")
        self.assertIn("--backend mock", p.stderr)

    def test_backend_that_cannot_be_created_is_a_setup_error(self):
        from nanoclaude import __main__ as cli

        def broken(name):
            raise cli.SetupError("backend 'api' is not available: no key")
        with mock.patch.object(cli, "make_backend", broken):
            self.assertEqual(cli.main(["run", "--fake", str(self.fake), "--backend", "api"]), 2)

    def test_unexpected_exception_logs_exit_and_closes(self):
        from nanoclaude import __main__ as cli
        logs = []
        real = cli.FrameLog

        def capture(path):
            log = real(path)
            logs.append(log)
            return log

        def boom(self, timeout=None):
            raise RuntimeError("unexpected")
        with mock.patch.object(cli, "FrameLog", capture), \
                mock.patch.object(cli.Daemon, "run", boom):
            with self.assertRaises(RuntimeError):
                cli.main(["run", "--fake", str(self.fake), "--backend", "mock",
                          "--log", str(self.log)])
        self.assertTrue(logs[0].f.closed)
        recs = self.records()
        self.assertEqual([r.get("event") for r in recs][-2:], ["exception", "exit"])
        self.assertIsNone(recs[-1]["code"])

    def test_frames_carry_the_session_epoch(self):
        p = self.run_cli("--fake", str(self.fake), "--backend", "mock", "--inject", "hi",
                         "--exit-after-end", "--log", str(self.log), "--timeout", "30")
        self.assertEqual(p.returncode, 0, p.stderr)
        recs = self.records()
        epoch = [r for r in recs if r.get("event") == "attach"][-1]["epoch"]
        frames = [r for r in recs if "dir" in r]
        self.assertTrue(frames)
        self.assertEqual({r["epoch"] for r in frames}, {epoch})


if __name__ == "__main__":
    unittest.main()
