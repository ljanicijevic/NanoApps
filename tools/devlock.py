#!/usr/bin/env python3
"""Run one command while holding the iPod device lock.

    python3 tools/devlock.py [--timeout SECONDS] [--wait SECONDS] -- CMD [ARGS...]

Takes an exclusive fcntl.flock on /tmp/nanoapps-device.lock (override with
NANOAPPS_DEVICE_LOCK), runs CMD, and exits with CMD's status. The lock is tied
to the open file, so the kernel releases it on any exit of this process,
including a crash or a kill. Only one device command may run at a time.

--wait bounds how long to wait for the lock (default: wait forever).
--timeout kills CMD (SIGTERM, then SIGKILL after 5 s) if it runs longer, and
exits 124, as timeout(1) does, so a device hang is noticed instead of blocking.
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


def run(cmd, timeout=None):
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"devlock: command exceeded {timeout} s; terminating", file=sys.stderr)
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        return 124
    except KeyboardInterrupt:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait()
        return 130


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--wait", type=float, default=None)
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
        return run(cmd, args.timeout)
    finally:
        f.close()


if __name__ == "__main__":
    sys.exit(main())
