#!/usr/bin/env python3
"""Run one command while holding the iPod device lock.

    python3 tools/devlock.py [--timeout SECONDS] [--wait SECONDS] [--grace SECONDS] -- CMD [ARGS...]

Takes an exclusive fcntl.flock on /tmp/nanoapps-device.lock (override with
NANOAPPS_DEVICE_LOCK), runs CMD, and exits with CMD's status. Only one device
command may run at a time.

How long the lock is held:
- The locked descriptor is passed to CMD (pass_fds). A flock belongs to the
  open file, so the kernel keeps the lock until every process holding that
  descriptor has exited, even if this wrapper is killed with SIGKILL.
- On SIGTERM, SIGHUP or SIGINT (Ctrl-C), and on --timeout, the wrapper sends
  SIGTERM to CMD's process group, waits --grace seconds (default 5), then sends
  SIGKILL, and returns only once CMD has exited.
- After CMD exits, by any path, whatever is left in its process group gets
  the same SIGTERM, grace, SIGKILL sweep, so background leftovers do not keep
  the lock after the wrapper returns.
- The lock file records the wrapper's pid, CMD's pid and its process group,
  so a stuck lock can be traced (also `lsof /tmp/nanoapps-device.lock`).

Known edges, all but the last in the safe direction (lock held too long):
- A descendant that leaves CMD's process group (setsid, or its own group)
  escapes the sweep and keeps the lock until it exits; a waiter without
  --wait blocks until then.
- Once the wrapper itself is SIGKILLed, --timeout is no longer enforced; CMD
  keeps the lock until it exits.
- A CMD that closes the inherited descriptor and outlives a SIGKILLed wrapper
  would run without the lock. ./start and tools/nclink_bench.py do not close it.

The lock file is opened with O_NOFOLLOW (a planted symlink is refused) and
must be a regular file. --wait bounds how long to wait for the lock (default:
wait forever); exit 75 if it is not obtained. A --timeout expiry exits 124, as
timeout(1) does. A signal exits 128 + the signal number.
"""
import argparse
import fcntl
import os
import signal
import stat
import subprocess
import sys
import time

DEFAULT_LOCK = "/tmp/nanoapps-device.lock"


def lock_path():
    return os.environ.get("NANOAPPS_DEVICE_LOCK", DEFAULT_LOCK)


def acquire(path, wait=None):
    """Open and flock `path`. Returns the open file (keep it alive) or None on
    a --wait timeout. Raises OSError for a symlink or a non-regular file."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    f = os.fdopen(fd, "r+")
    deadline = None if wait is None else time.monotonic() + wait
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                f.close()
                return None
            time.sleep(0.2)
    note(f, f"devlock {os.getpid()} {time.strftime('%Y-%m-%dT%H:%M:%S')}")
    return f


def note(f, text):
    """Replace the lock file's text. Only called while holding the lock, on
    the descriptor opened without following symlinks."""
    f.seek(0)
    f.truncate()
    f.write(text + "\n")
    f.flush()


class _Signalled(Exception):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_signalled(signum, frame):
    raise _Signalled(signum)


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def sweep(pgid, grace):
    """SIGTERM what is left of process group `pgid`, wait up to `grace` s,
    then SIGKILL. Members are not our children, so poll for them."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        if not _group_alive(pgid):
            return
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        end = time.monotonic() + wait
        while time.monotonic() < end and _group_alive(pgid):
            time.sleep(0.05)


def stop(proc, grace):
    """SIGTERM the child's process group, wait up to `grace` s, then SIGKILL.
    Returns only after the child has exited."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def run(cmd, lock_file, timeout=None, grace=5.0):
    handled = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    old = {s: signal.signal(s, _raise_signalled) for s in handled}
    proc = None
    try:
        try:
            proc = subprocess.Popen(cmd, start_new_session=True,
                                    pass_fds=(lock_file.fileno(),))
            note(lock_file, f"devlock {os.getpid()} child {proc.pid} pgid {proc.pid} "
                            f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {' '.join(cmd)[:200]}")
            try:
                return proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                print(f"devlock: command exceeded {timeout} s; stopping it", file=sys.stderr)
                stop(proc, grace)
                return 124
        except _Signalled as e:
            # Further signals must not interrupt the shutdown below.
            for s in handled:
                signal.signal(s, signal.SIG_IGN)
            if proc is not None:
                print(f"devlock: signal {e.signum}; stopping the command", file=sys.stderr)
                stop(proc, grace)
            return 128 + e.signum
        finally:
            if proc is not None:
                # The child (group leader, pgid == pid) has exited; clear the rest.
                for s in handled:
                    signal.signal(s, signal.SIG_IGN)
                sweep(proc.pid, grace)
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--wait", type=float, default=None)
    ap.add_argument("--grace", type=float, default=5.0)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        ap.error("no command given")
    try:
        f = acquire(lock_path(), args.wait)
    except OSError as e:
        print(f"devlock: cannot open {lock_path()}: {e}", file=sys.stderr)
        return 75
    if f is None:
        print(f"devlock: {lock_path()} is held by another process", file=sys.stderr)
        return 75
    try:
        return run(cmd, f, args.timeout, args.grace)
    finally:
        f.close()


if __name__ == "__main__":
    sys.exit(main())
