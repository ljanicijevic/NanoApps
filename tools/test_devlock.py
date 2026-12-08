"""Tests for tools/devlock.py: the lock must be held while the child lives.

Uses a scratch lock file and `sleep` children. No device.

    python3 -m unittest tools/test_devlock.py
"""
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

DEVLOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "devlock.py")


def lock_free(path):
    with open(path, "a+") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return True


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); treat it as gone.
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def read_text(path):
    with open(path) as f:
        return f.read().strip()


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class DevlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lock = os.path.join(self.tmp.name, "device.lock")
        self.pidfile = os.path.join(self.tmp.name, "child.pid")
        self.env = dict(os.environ, NANOAPPS_DEVICE_LOCK=self.lock)
        self.child = None

    def tearDown(self):
        if self.child and alive(self.child):
            os.kill(self.child, signal.SIGKILL)
        self.tmp.cleanup()

    def start(self, shell, *opts):
        """Run devlock around `sh -c shell`; return (devlock proc, child pid)."""
        script = f"echo $$ > {self.pidfile}; {shell}"
        p = subprocess.Popen([sys.executable, DEVLOCK, *opts, "--", "sh", "-c", script],
                             env=self.env, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_for(lambda: os.path.exists(self.pidfile)
                                 and read_text(self.pidfile)))
        self.child = int(read_text(self.pidfile))
        self.assertFalse(lock_free(self.lock), "lock not held while the command runs")
        return p, self.child

    def test_lock_held_and_released_on_normal_exit(self):
        p, child = self.start("exec sleep 0.5")
        self.assertEqual(p.wait(timeout=10), 0)
        self.assertTrue(lock_free(self.lock))

    def test_sigkill_of_devlock_keeps_lock_while_child_lives(self):
        p, child = self.start("exec sleep 30")
        p.kill()
        p.wait(timeout=5)
        self.assertTrue(alive(child))
        self.assertFalse(lock_free(self.lock), "lock freed while the child still runs")
        os.kill(child, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not alive(child)))
        self.assertTrue(wait_for(lambda: lock_free(self.lock)))

    def _signal_stops_child_first(self, sig):
        # The child ignores SIGTERM, so devlock must escalate to SIGKILL after
        # --grace; the lock must stay held for that whole time.
        p, child = self.start("trap '' TERM; while :; do sleep 0.1; done", "--grace", "1")
        t0 = time.monotonic()
        p.send_signal(sig)
        time.sleep(0.5)
        self.assertTrue(alive(child))
        self.assertFalse(lock_free(self.lock), "lock freed while the child still runs")
        rc = p.wait(timeout=10)
        self.assertEqual(rc, 128 + sig)
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)
        self.assertFalse(alive(child), "devlock returned with the child still running")
        self.assertTrue(lock_free(self.lock))

    def test_sigterm(self):
        self._signal_stops_child_first(signal.SIGTERM)

    def test_sighup(self):
        self._signal_stops_child_first(signal.SIGHUP)

    def test_sigint(self):
        self._signal_stops_child_first(signal.SIGINT)

    def test_timeout_stops_child(self):
        p, child = self.start("exec sleep 30", "--timeout", "0.5", "--grace", "1")
        self.assertEqual(p.wait(timeout=10), 124)
        self.assertFalse(alive(child))
        self.assertTrue(lock_free(self.lock))

    def test_background_leftovers_are_swept(self):
        bg = os.path.join(self.tmp.name, "bg.pid")
        p, child = self.start(f"sleep 30 & echo $! > {bg}; sleep 0.3; exit 0", "--grace", "1")
        self.assertEqual(p.wait(timeout=10), 0)
        pid = int(read_text(bg))
        self.assertTrue(wait_for(lambda: not alive(pid)), "background process survived")
        self.assertTrue(lock_free(self.lock))

    def test_setsid_descendant_keeps_lock_until_it_exits(self):
        # Documented edge, safe direction: it escapes the group sweep.
        esc = os.path.join(self.tmp.name, "esc.pid")
        code = (f"import os,time; os.setsid(); open({esc!r},'w').write(str(os.getpid())); "
                "time.sleep(30)")
        p, child = self.start(f"{sys.executable} -c \"{code}\" & sleep 0.5; exit 0")
        self.assertEqual(p.wait(timeout=10), 0)
        pid = int(read_text(esc))
        try:
            self.assertTrue(alive(pid))
            self.assertFalse(lock_free(self.lock), "lock freed while a holder lives")
        finally:
            os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: lock_free(self.lock)))

    def test_lock_file_names_the_child(self):
        p, child = self.start("exec sleep 30")
        text = read_text(self.lock)
        self.assertIn(f"child {child} pgid {child}", text)
        p.terminate()
        p.wait(timeout=10)

    def test_symlinked_lock_file_is_refused(self):
        target = os.path.join(self.tmp.name, "victim")
        with open(target, "w") as f:
            f.write("keep me\n")
        os.symlink(target, self.lock)
        q = subprocess.run([sys.executable, DEVLOCK, "--", "true"], env=self.env,
                           stderr=subprocess.DEVNULL)
        self.assertEqual(q.returncode, 75)
        self.assertEqual(read_text(target), "keep me")

    def test_second_holder_waits(self):
        p, child = self.start("exec sleep 30")
        q = subprocess.run([sys.executable, DEVLOCK, "--wait", "0.5", "--", "true"],
                           env=self.env, stderr=subprocess.DEVNULL)
        self.assertEqual(q.returncode, 75)
        p.terminate()
        p.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
