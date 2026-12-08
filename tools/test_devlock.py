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
from unittest import mock

DEVLOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "devlock.py")
sys.path.insert(0, os.path.dirname(DEVLOCK))
import devlock  # noqa: E402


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

    def test_hardlinked_lock_file_is_refused(self):
        # A planted hardlink must not be truncated or written through.
        target = os.path.join(self.tmp.name, "victim")
        with open(target, "w") as f:
            f.write("keep me\n")
        os.link(target, self.lock)
        q = subprocess.run([sys.executable, DEVLOCK, "--", "true"], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(q.returncode, 75)
        self.assertIn("links", q.stderr)
        self.assertEqual(read_text(target), "keep me")

    def test_lock_file_of_another_user_is_refused(self):
        with open(self.lock, "w") as f:
            f.write("theirs\n")
        with mock.patch.object(devlock.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(OSError) as cm:
                devlock.acquire(self.lock, wait=0)
        self.assertIn("owned by uid", str(cm.exception))
        self.assertEqual(read_text(self.lock), "theirs")


class ZombieGroupTests(unittest.TestCase):
    """killpg on a group whose members are all zombies raises PermissionError
    on macOS. devlock must treat that as "nothing left", not crash."""

    def zombie(self):
        p = subprocess.Popen(["sh", "-c", "exit 0"], start_new_session=True)
        # Unreaped: the group now holds only a zombie.
        self.assertTrue(wait_for(lambda: subprocess.run(
            ["ps", "-o", "stat=", "-p", str(p.pid)], capture_output=True,
            text=True).stdout.strip().startswith("Z")))
        return p

    def test_sweep_and_stop_of_a_real_zombie_group(self):
        p = self.zombie()
        devlock.sweep(p.pid, 0.2)      # must not raise (EPERM on macOS)
        devlock.stop(p, 0.2)           # must not raise, and reaps the child
        self.assertIsNotNone(p.returncode)

    def test_sweep_returns_on_permission_error(self):
        with mock.patch.object(devlock.os, "killpg", side_effect=PermissionError(1, "EPERM")):
            t0 = time.monotonic()
            devlock.sweep(12345, 5.0)
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_stop_falls_back_to_the_child_on_permission_error(self):
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            with mock.patch.object(devlock.os, "killpg",
                                   side_effect=PermissionError(1, "EPERM")):
                devlock.stop(p, 1.0)
            self.assertIsNotNone(p.returncode)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    def test_run_exits_with_status_when_killpg_is_refused(self):
        # The whole run path, as main() uses it: no traceback, the child's status.
        with tempfile.TemporaryDirectory() as td:
            f = devlock.acquire(os.path.join(td, "l"))
            try:
                with mock.patch.object(devlock.os, "killpg",
                                       side_effect=PermissionError(1, "EPERM")):
                    rc = devlock.run(["sh", "-c", "exit 3"], f, grace=0.2)
            finally:
                f.close()
        self.assertEqual(rc, 3)


class SignalWindowTests(unittest.TestCase):
    def test_signal_right_after_popen_still_stops_the_child(self):
        # Deliver SIGTERM after the child exists but before run() has stored
        # it (inside Popen's return path). The child must still be stopped.
        real = subprocess.Popen
        started = []

        def popen(*a, **kw):
            p = real(*a, **kw)
            started.append(p.pid)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)           # let the handler run inside this window
            return p
        with tempfile.TemporaryDirectory() as td:
            f = devlock.acquire(os.path.join(td, "l"))
            try:
                with mock.patch.object(devlock.subprocess, "Popen", side_effect=popen):
                    rc = devlock.run(["sleep", "30"], f, grace=1.0)
            finally:
                f.close()
        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertEqual(len(started), 1)
        self.assertFalse(alive(started[0]), "child left running after the signal")

    def test_signal_before_popen_starts_nothing(self):
        def popen(*a, **kw):
            raise AssertionError("Popen must not run once a signal is pending")
        with tempfile.TemporaryDirectory() as td:
            f = devlock.acquire(os.path.join(td, "l"))
            real_signal = signal.signal

            def install(sig, handler):
                old = real_signal(sig, handler)
                if sig == signal.SIGTERM and callable(handler):
                    handler(sig, None)         # as if SIGTERM landed right here
                return old
            try:
                with mock.patch.object(devlock.signal, "signal", side_effect=install), \
                        mock.patch.object(devlock.subprocess, "Popen", side_effect=popen):
                    rc = devlock.run(["sleep", "30"], f)
            finally:
                f.close()
        self.assertEqual(rc, 128 + signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
