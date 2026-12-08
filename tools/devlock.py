#!/usr/bin/env python3
"""Run one command while holding the iPod device lock.

    python3 tools/devlock.py [--timeout SECONDS] [--wait SECONDS] [--grace SECONDS] -- CMD [ARGS...]

Takes an exclusive fcntl.flock on /tmp/nanoapps-device.lock (override with
NANOAPPS_DEVICE_LOCK), runs CMD, and exits with CMD's status. Only one device
command may run at a time.

The lock lives exactly as long as CMD can touch the iPod:
- The locked descriptor is passed to CMD (pass_fds). A flock belongs to the
  open file, so the kernel keeps the lock until every holder has exited, even
  if this wrapper is killed with SIGKILL.
- On SIGTERM, SIGHUP or SIGINT (Ctrl-C), and on --timeout, the wrapper sends
  SIGTERM to CMD's process group, waits --grace seconds (default 5), then sends
  SIGKILL, and returns only once CMD has exited.

--wait bounds how long to wait for the lock (default: wait forever); exit 75
if it is not obtained. A --timeout expiry exits 124, as timeout(1) does, so a
device hang is noticed. A signal exits 128 + the signal number.
"""
import argparse
import fcntl
import os
import signal
import subprocess
import sys
import time

DEFAULT_LOCK = "/tmp/nanoapps-device.lock"


def lock_path():
    return os.environ.get("NANOAPPS_DEVICE_LOCK", DEFAULT_LOCK)


def acquire(path, wait=None):
    """Open and flock `path`. Returns the open file (keep it alive) or None on
    a --wait timeout."""
    f = open(path, "a+")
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
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()} {time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
    f.flush()
    return f


class _Signalled(Exception):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_signalled(signum, frame):
    raise _Signalled(signum)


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
        proc = subprocess.Popen(cmd, start_new_session=True,
                                pass_fds=(lock_file.fileno(),))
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
    f = acquire(lock_path(), args.wait)
    if f is None:
        print(f"devlock: {lock_path()} is held by another process", file=sys.stderr)
        return 75
    try:
        return run(cmd, f, args.timeout, args.grace)
    finally:
        f.close()


if __name__ == "__main__":
    sys.exit(main())
