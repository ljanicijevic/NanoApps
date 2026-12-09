"""Device-free tests for tools/ncmb_preflight.py.

Runs the preflight against the -DNCMB_SG_TEST build of tools/macos/ncmb_sg.c
(simulated RAM, no IOKit) with the fake app of host/nanoclaude/fakedev.py
committing frames into that RAM. No iPod is opened.

    make -C lib/ncproto shared && PYTHONPATH=host python3 -m unittest tools/test_ncmb_preflight.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))
sys.path.insert(0, str(ROOT / "tools"))

import ncmb_preflight as pf  # noqa: E402
from nanoclaude.fakedev import SimApp, install_resident  # noqa: E402
from tests import test_transport_helper as th  # noqa: E402


class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        th.setUpModule()
        if th._bin is None:
            raise unittest.SkipTest("no C compiler")

    @classmethod
    def tearDownClass(cls):
        th.tearDownModule()

    def run_preflight(self, argv, *, frames=True, nonce=0x1234ABCD):
        apps = []

        def factory(_path):
            tr = th.SimUsb(binary=th._bin)
            tr.host_writes = []
            mem = th.HelperMemory(tr)
            install_resident(mem)
            app = SimApp(mem)
            app.launch(nonce=nonce)
            if frames:
                tr.app = app
            apps.append((tr, app))
            return tr

        old = pf.open_helper
        pf.open_helper = factory
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = pf.main(argv)
        finally:
            pf.open_helper = old
        return rc, out.getvalue(), apps

    def test_check_passes_and_never_writes(self):
        with tempfile.TemporaryDirectory() as d:
            snap = os.path.join(d, "snap.json")
            rc, out, apps = self.run_preflight(["check", "--out", snap])
            self.assertEqual(rc, 0, out)
            self.assertIn("refused as stale", out)
            self.assertIn("REFUSED", out.upper())
            self.assertIn("latched", out)
            self.assertNotIn("FAIL", out)
            # Every write attempt reached the helper and was refused there.
            tr, _ = apps[0]
            self.assertEqual(len(tr.host_writes), 3)
            data = json.loads(Path(snap).read_text())
            self.assertEqual(data["nonce"], 0x1234ABCD)
            self.assertIn("after_page7", data["neighbours"])

            rc, out, _ = self.run_preflight(["compare", snap])
            self.assertEqual(rc, 0, out)
            self.assertIn("compare: unchanged", out)

    def test_frozen_heartbeat_fails(self):
        rc, out, _ = self.run_preflight(["check"], frames=False)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  heartbeat moved", out)

    def test_changed_neighbour_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            snap = os.path.join(d, "snap.json")
            rc, out, _ = self.run_preflight(["check", "--out", snap])
            self.assertEqual(rc, 0, out)
            data = json.loads(Path(snap).read_text())
            data["neighbours"]["after_page7"] = "ff" * 512     # OS heap: info only
            Path(snap).write_text(json.dumps(data))
            rc, out, _ = self.run_preflight(["compare", snap])
            self.assertEqual(rc, 0, out)
            self.assertIn("after_page7 sector", out)
            self.assertIn("changed since the snapshot", out)
            data["neighbours"]["before_page0"] = "ff" * 512
            Path(snap).write_text(json.dumps(data))
            rc, out, _ = self.run_preflight(["compare", snap])
            self.assertEqual(rc, 1)
            self.assertIn("FAIL  before_page0", out)


if __name__ == "__main__":
    unittest.main()
