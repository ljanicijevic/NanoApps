#!/usr/bin/env python3
"""Hardware-in-the-loop jobs for NanoClaude: one locked, traced command each.

    python3 tools/hil.py exchange --selftest --out DIR
    python3 tools/hil.py exchange --prompt "hello" --backend mock --out DIR
    python3 tools/hil.py install claude --launch [--selftest] --out DIR
    python3 tools/hil.py inject "hello" --backend mock [--screenshot] --out DIR
    python3 tools/hil.py screenshot [--prompt TEXT] --out DIR
    python3 tools/hil.py pull [--close-app] --out DIR
    python3 tools/hil.py trace --out DIR
    python3 tools/hil.py close --out DIR
    python3 tools/hil.py status

Every device subcommand takes the device lock (tools/devlock.py, the same
/tmp/nanoapps-device.lock), saves a trace before and after the job into DIR,
and releases the lock on every exit path, including exceptions and Ctrl-C.
Run it directly, never under tools/devlock.py (that is detected and refused).
The output folder is claimed atomically before the lock is taken: `--out DIR`
must be new or empty, `--blog SLUG` makes a new folder
blog-media/device/<UTC timestamp>-<SLUG>[-N]/ and adds one line per file to
blog-media/INDEX.md. Nothing is ever overwritten.

The ordering rule (docs/hil.md, docs/link.md): while an app is open on the
iPod, nothing may put the iPod into Connected mode, because that closes the
app. hil.py records "app open" in a state file next to the lock before it
starts `./start install --launch`, and while that is set it reads the trace
ring through the ejected-state read path (tools/macos/nclink_sg, read-only)
instead of `./start trace`, and refuses Connected-mode commands. The only way
it closes the app is `./start remount`, the one tap-free exit measured in
docs/link.md. A job that opened the app and then fails closes it again.

Failure handling (HANDOFF-nanoclaude.md, Verification; table in docs/hil.md):
- A failed or timed-out device step is followed by a diagnosis: repeated
  boot-report reads through the ejected path, then (after closing an open app
  with `./start remount`) repeated `./start peek` reads. Only when both paths
  find the iPod silent is it a hang: one `./start reboot`, then stop (exit 3).
  A broken helper is a tool error (exit 5) and never reboots the iPod.
- One reboot per human check: every reboot leaves a marker, and while it
  exists a later hang halts device work instead of rebooting again.
- An install that fails with an I/O error runs `./start fsck` and retries once.

hil.py never runs `./start firmware` (only the subcommands in START_COMMANDS
can be built) and refuses any app or path argument under firmware/. `pull`
always passes `--out`, and never into ~/Desktop. Before a build it runs the
read-only `./start deps --check` and refuses if a build dependency is missing,
so no step ever starts installing software.

Exit status: 0 ok, 1 job failed, 2 refused, 3 hang, 4 device work halted,
5 tool failure (helper or missing dependency), 6 inconclusive (the two probe
paths disagree; no reboot), 75 lock not obtained (--lock-wait), 128 + N on
signal N. stdout carries only the JSON summary; the output of every step goes
to stderr and to a file in DIR.

Test hooks (tools/test_hil.py), all optional: NANOCLAUDE_HIL_START (the
`start` script), NANOCLAUDE_HIL_DAEMON (daemon command prefix),
NANOCLAUDE_HIL_RING (ejected-path ring reader), NANOCLAUDE_HIL_PYTHON (the
interpreter `./start` runs under), NANOCLAUDE_HIL_APPS (apps directory),
NANOCLAUDE_HIL_TIMEOUTS ("install=5,launch=2,probe_gap=0"),
NANOCLAUDE_BLOG_MEDIA (blog-media folder), NANOAPPS_DEVICE_LOCK (lock path).
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import shlex
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import devlock  # noqa: E402

FIRMWARE = ROOT / "firmware"
# The only ./start subcommands hil.py can run. `firmware` is not one of them,
# and `deps` only with --check (read-only).
START_COMMANDS = ("build", "deps", "install", "trace", "remount", "eject", "pull", "reboot",
                  "fsck", "peek")
# These load the iPod's media (Connected mode), which closes an open app.
CONNECTED_MODE = ("install", "trace", "pull", "fsck", "peek", "eject", "remount", "reboot")

TIMEOUTS = {            # seconds (probe_tries is a count)
    "build": 900, "deps": 120, "install": 900, "fsck": 600, "trace": 180, "remount": 180,
    "pull": 600, "reboot": 400, "peek": 120, "ring": 60, "probe": 30, "helper": 120,
    "launch": 60, "daemon_extra": 60, "probe_tries": 3, "probe_gap": 10,
}
BOOT_REPORT = 0x086C9B84
BOOT_MAGIC = b"RTP2"    # 0x32505452 at offset 0x2c, little-endian
IO_ERROR = re.compile(r"Input/output error|I/O error|\bEIO\b|Errno 5\]|"
                      r"Read-only file system|Errno 30\]")
ARMED = "Auto-launch armed"           # printed by ./start install right after writing .autolaunch
RING_REFUSED = "has not published a trace ring"   # ./start trace on a ring >= 0x0A000000
DEPS_MISSING = re.compile(r"still missing: (.*)")
DEPS_IGNORED = {"tools/macos/ipod_sg_raw"}   # built by xcrun on first use; installs nothing
APP_RE = re.compile(r"^[a-z0-9_]+$")
SLUG_RE = re.compile(r"^(pr)?(\d+)-[a-z0-9][a-z0-9-]*$")
TRACE_HDR = re.compile(r"HBTR idx=(\d+) count=(\d+)")
TRACE_LINE = re.compile(r"^(\S+)\s+0x([0-9a-fA-F]{8})\s+0x([0-9a-fA-F]{8})\s*$")
SELFTEST_MARK = b"Self-test"     # string only the NC_SELFTEST=1 build of apps/claude carries

EXIT_FAIL, EXIT_USAGE, EXIT_HANG, EXIT_HALTED, EXIT_TOOL, EXIT_INCONCLUSIVE, EXIT_LOCK = \
    1, 2, 3, 4, 5, 6, 75


# ------------------------------------------------------------------ errors ---
class HilError(Exception):
    exit = EXIT_FAIL


class Refused(HilError):
    exit = EXIT_USAGE


class Halted(HilError):
    exit = EXIT_HALTED


class LockBusy(HilError):
    exit = EXIT_LOCK


class Hang(HilError):
    exit = EXIT_HANG


class ToolError(HilError):
    """A host tool failed (helper build or start, missing dependency); says
    nothing about the iPod, so it never leads to a reboot."""
    exit = EXIT_TOOL


class Inconclusive(HilError):
    exit = EXIT_INCONCLUSIVE


class Interrupted(HilError):
    def __init__(self, signum):
        super().__init__(f"interrupted by signal {signum}")
        self.signum = signum
        self.exit = 128 + signum


class StepFailed(HilError):
    def __init__(self, step, msg, rc=None, output="", maybe_hang=True):
        super().__init__(f"{step}: {msg}")
        self.step, self.rc, self.output, self.maybe_hang = step, rc, output, maybe_hang


class StepTimeout(StepFailed):
    pass


# ------------------------------------------------------------------ config ---
class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.start = env.get("NANOCLAUDE_HIL_START") or str(ROOT / "start")
        self.daemon = (shlex.split(env["NANOCLAUDE_HIL_DAEMON"]) if env.get("NANOCLAUDE_HIL_DAEMON")
                       else [sys.executable, "-m", "nanoclaude"])
        self.ring = (shlex.split(env["NANOCLAUDE_HIL_RING"]) if env.get("NANOCLAUDE_HIL_RING")
                     else [sys.executable, str(ROOT / "tools/hil.py"), "_ring"])
        # `start` runs under `/usr/bin/env python3`; its build needs pyelftools there.
        self.python = (shlex.split(env["NANOCLAUDE_HIL_PYTHON"]) if env.get("NANOCLAUDE_HIL_PYTHON")
                       else ["/usr/bin/env", "python3"])
        self.apps = Path(env.get("NANOCLAUDE_HIL_APPS") or ROOT / "apps")
        self.lock = env.get("NANOAPPS_DEVICE_LOCK", devlock.DEFAULT_LOCK)
        self.state = self.lock + ".hil-state"
        self.halt = self.lock + ".hil-halt"
        self.rebooted = self.lock + ".hil-rebooted"
        self.timeouts = dict(TIMEOUTS)
        for item in filter(None, (env.get("NANOCLAUDE_HIL_TIMEOUTS") or "").split(",")):
            k, _, v = item.partition("=")
            self.timeouts[k.strip()] = float(v)
        self._blog = env.get("NANOCLAUDE_BLOG_MEDIA")

    def blog_root(self):
        """blog-media/ beside the main checkout (worktrees share it)."""
        if self._blog:
            return Path(self._blog)
        try:
            common = subprocess.check_output(
                ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute",
                 "--git-common-dir"], text=True, stderr=subprocess.DEVNULL).strip()
            return Path(common).parent / "blog-media"
        except (OSError, subprocess.CalledProcessError):
            return ROOT / "blog-media"


# -------------------------------------------------------------- path rules ---
def under(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def desktop():
    return Path(os.path.expanduser("~")) / "Desktop"


def refuse_firmware(arg, what):
    """Refuse an argument that names or resolves under firmware/."""
    text = str(arg)
    if text == "firmware" or "firmware" in Path(text).parts or \
            under(os.path.join(str(ROOT), text), FIRMWARE):
        raise Refused(f"{what} {text!r} points under firmware/; hil.py never touches firmware/")


def check_out_rules(path):
    refuse_firmware(path, "output folder")
    if under(path, desktop()):
        raise Refused(f"output folder {path} is under ~/Desktop; pass a folder elsewhere")


def claim_out(path, named):
    """Claim the output folder atomically, before the lock is taken: create it
    (or, for a folder named with --out, accept it only if it exists and is
    empty), then create DIR/commands.log with O_EXCL. A second job given the
    same folder fails the O_EXCL and is refused."""
    path = Path(path)
    check_out_rules(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(path)
    except FileExistsError:
        if not named or path.is_symlink() or not path.is_dir() or any(path.iterdir()):
            raise Refused(f"output folder {path} already exists and is not empty; "
                          "hil.py never overwrites, so pick a new folder")
    try:
        fd = os.open(path / "commands.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o644)
    except FileExistsError:
        raise Refused(f"output folder {path} was just claimed by another job; pick a new folder")
    with os.fdopen(fd, "w") as f:
        f.write(f"{utc_iso()}  claimed by hil.py pid {os.getpid()}\n")
    return path


def check_app(cfg, app):
    refuse_firmware(app, "app")
    if not APP_RE.match(app):
        raise Refused(f"app {app!r} is not an app name (apps/<name>)")
    d = cfg.apps / app
    if under(d, FIRMWARE):
        raise Refused(f"app {app!r} resolves under firmware/; hil.py never touches firmware/")
    if not (d / "Info.plist").is_file():
        raise Refused(f"apps/{app} is not a Home Screen app (no Info.plist)")
    return d


def start_argv(cfg, args):
    """The one place a ./start command line is made."""
    args = [str(a) for a in args]
    if not args or args[0] not in START_COMMANDS:
        raise Refused(f"hil.py does not run ./start {' '.join(args[:1])}")
    for a in args:
        refuse_firmware(a, "./start argument")
    if args[0] == "deps" and args[1:] != ["--check"]:
        raise Refused("hil.py runs ./start deps only as `deps --check` (read-only)")
    if args[0] == "pull":
        if "--out" not in args or args.index("--out") + 1 >= len(args):
            raise Refused("./start pull without --out would write to ~/Desktop")
        out = args[args.index("--out") + 1]
        if under(out, desktop()):
            raise Refused(f"./start pull --out {out} is under ~/Desktop")
    return [cfg.start, *args]


def inherited_lock_fd(lock):
    """A descriptor of this process that is open on the device lock file, if
    any: the sign of running under tools/devlock.py, which would deadlock."""
    try:
        lk = os.stat(lock, follow_symlinks=False)
    except OSError:
        return None
    for d in ("/dev/fd", "/proc/self/fd"):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            try:
                st = os.fstat(int(name))
            except (OSError, ValueError):
                continue
            if (st.st_dev, st.st_ino) == (lk.st_dev, lk.st_ino):
                return int(name)
        return None
    return None


# ------------------------------------------------------------ trace parsing ---
def parse_trace(text):
    """Return (count, entries) from `./start trace` or `hil.py _ring` output.
    count is None if the header is missing."""
    m = TRACE_HDR.search(text)
    entries = []
    for line in text.splitlines():
        t = TRACE_LINE.match(line)
        if t:
            entries.append((t.group(1), int(t.group(2), 16), int(t.group(3), 16)))
    return (int(m.group(2)) if m else None), entries


def entries_since(count, entries, before):
    """Entries logged after the ring held `before` entries (all of them if the
    ring restarted, e.g. after a reboot)."""
    if count is None or before is None or count < before:
        return list(entries)
    first = count - len(entries)
    return [e for i, e in enumerate(entries) if first + i >= before]


def boot_magic_in_peek(text):
    """True if `./start peek 0x086c9b84 ...` output shows the boot report magic."""
    data = bytearray()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{8}", parts[0]):
            for h in parts[1:17]:
                if re.fullmatch(r"[0-9a-f]{2}", h):
                    data.append(int(h, 16))
                else:
                    break
    return bytes(data[0x2C:0x30]) == BOOT_MAGIC


def utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def utc_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------- state and flag files ----
class UnsafeFile(OSError):
    pass


def _check_own(fd, path):
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
        raise UnsafeFile(f"{path} is not a regular single-link file owned by this user")


def read_state(cfg):
    try:
        fd = os.open(cfg.state, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {"app_open": False}
    except OSError:
        return {"app_open": True, "app": "?", "note": f"{cfg.state} unreadable"}
    with os.fdopen(fd) as f:
        try:
            _check_own(f.fileno(), cfg.state)
            d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("app_open"), bool):
                return d
        except (ValueError, OSError):
            pass
    # Unknown: assume an app may be open (the direction that avoids closing it).
    return {"app_open": True, "app": "?", "note": f"{cfg.state} unparseable or not ours"}


def write_state(cfg, state):
    tmp = f"{cfg.state}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
        f.write("\n")
    os.replace(tmp, cfg.state)    # replaces the directory entry, never follows a link


def write_flag(path, text):
    """Append to a flag file (halt, reboot marker) without following links.
    Any existing entry at `path` already counts as the flag being set, so a
    file we may not write still leaves the flag set."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    except OSError:
        if os.path.lexists(path):
            return
        raise
    try:
        _check_own(fd, path)
        os.write(fd, (text.rstrip("\n") + "\n").encode())
    except UnsafeFile:
        pass                           # it exists, so the flag is set; leave it alone
    finally:
        os.close(fd)


# ---------------------------------------------------------------- session ----
class Session:
    """One device job: lock, traces, steps, cleanup, summary."""

    def __init__(self, cfg, command, out, blog_ref=None, lock_wait=None, grace=5.0):
        self.cfg, self.command, self.out = cfg, command, Path(out)
        self.blog_ref, self.lock_wait, self.grace = blog_ref, lock_wait, grace
        self.lockf = None
        self.pending = []
        self.cleaning = False
        self.state = {"app_open": False}
        self.files = [(self.out / "commands.log", "Every device command with UTC times")]
        self.steps = []
        self.summary = {"command": command, "out": str(self.out)}
        self.before = None              # (count, entries) of the before-trace
        self.after = None
        self.after_tried = False
        self.touched = False            # a device command has run
        self.no_after = False
        self.pull_on_error = False      # exchange: pull what the failed run captured
        self.opened_app = False         # this job recorded an app as open
        self.pulled = False
        self.rebooted = False
        self.device_dead = False        # hang or inconclusive: no more device commands
        self.diagnosing = False
        self.responsive_after_reboot = None
        self._old = {}

    # ---- lifecycle ----
    def open(self):
        held = inherited_lock_fd(self.cfg.lock)
        if held is not None:
            raise Refused(f"this process already holds the device lock (descriptor {held}, "
                          f"{self.cfg.lock}): hil.py is running under tools/devlock.py or "
                          "another lock holder and would wait for itself forever. Run hil.py "
                          "directly; it takes the lock itself.")
        self.check_halt()
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            self._old[s] = signal.signal(s, lambda signum, frame: self.pending.append(signum))
        try:
            self.lockf = devlock.acquire(self.cfg.lock, self.lock_wait,
                                         cancel=lambda: bool(self.pending))
        except OSError as e:
            raise LockBusy(f"cannot open {self.cfg.lock}: {e}")
        if self.lockf is None:
            self.check_signal()
            raise LockBusy(f"{self.cfg.lock} is held by another device job "
                           f"(waited {self.lock_wait} s)")
        # Re-check everything that may have changed while this job was queued.
        self.check_halt()
        extra = sorted(p.name for p in self.out.iterdir() if p.name != "commands.log") \
            if self.out.is_dir() else ["(folder gone)"]
        if extra:
            raise Refused(f"output folder {self.out} changed while this job waited for the lock "
                          f"({', '.join(extra)}); nothing was run")
        devlock.note(self.lockf, f"hil {os.getpid()} {self.command} "
                                 f"{time.strftime('%Y-%m-%dT%H:%M:%S')} out {self.out}")
        self.check_signal()
        self.state = read_state(self.cfg)
        self.summary["app_open_at_start"] = self.state.get("app_open")

    def check_halt(self):
        if os.path.lexists(self.cfg.halt):
            raise Halted(f"device work is halted: {self.cfg.halt} exists (written after a hang "
                         "that a reboot did not clear, a second hang, or an inconclusive "
                         "probe). A human must check the iPod, then remove that file.")

    def close(self):
        try:
            if self.lockf is not None:
                self.lockf.close()      # releases the flock
                self.lockf = None
        finally:
            for s, h in self._old.items():
                signal.signal(s, h)
            self._old = {}

    def check_signal(self):
        if self.pending and not self.cleaning:
            raise Interrupted(self.pending[0])

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.check_signal()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.1, left))

    # ---- files ----
    def new_file(self, name, desc):
        stem, dot, ext = name.partition(".")
        path, n = self.out / name, 2
        while os.path.lexists(path):
            path = self.out / f"{stem}-{n}{dot}{ext}"
            n += 1
        self.files.append((path, desc))
        return path

    def log_command(self, argv, rc, secs, note=""):
        with open(self.out / "commands.log", "a") as f:
            f.write(f"{utc_iso()}  rc={rc}  {secs:.1f}s  {shlex.join(argv)}"
                    f"{'  ' + note if note else ''}\n")

    # ---- state ----
    @property
    def app_open(self):
        return bool(self.state.get("app_open"))

    def set_app_open(self, app, pending=None):
        self.opened_app = True
        self.state = {"app_open": True, "app": app, "since": utc_stamp(), "by": self.command}
        if pending:
            self.state["pending"] = pending
        write_state(self.cfg, self.state)

    def set_app_closed(self, how):
        self.state = {"app_open": False, "closed_by": how, "since": utc_stamp()}
        write_state(self.cfg, self.state)

    def set_app_unknown(self, why):
        self.state = {"app_open": True, "app": "?", "note": why, "since": utc_stamp()}
        write_state(self.cfg, self.state)

    # ---- running ----
    def run(self, label, argv, timeout_key, desc, env=None, check=True, maybe_hang=True,
            save=True, timeout=None, device=True):
        """Run one command holding the lock. Output goes to stderr and, if
        `save`, to DIR/<label>.txt. Returns (rc, text)."""
        self.check_signal()
        full_env = dict(os.environ)
        full_env["NANOCLAUDE_HIL_SESSION"] = str(os.getpid())
        full_env.update(env or {})
        timeout = timeout if timeout is not None else self.cfg.timeouts[timeout_key]
        path = self.new_file(f"{label}.txt", desc) if save else None
        sink = open(path, "xb") if path else None
        chunks = []
        t0 = time.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, cwd=str(ROOT), env=full_env,
                                start_new_session=True, pass_fds=(self.lockf.fileno(),))
        self.touched = self.touched or device

        def pump():
            err = getattr(sys.stderr, "buffer", None)
            for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                chunks.append(chunk)
                if sink:
                    sink.write(chunk)
                    sink.flush()
                try:
                    if err is not None:
                        err.write(chunk)
                        err.flush()
                    else:
                        sys.stderr.write(chunk.decode("utf-8", "replace"))
                except (OSError, ValueError):
                    pass
        th = threading.Thread(target=pump, daemon=True)
        th.start()
        rc, timed_out, interrupted = None, False, None
        try:
            while True:
                if self.pending and not self.cleaning:
                    interrupted = self.pending[0]
                    devlock.stop(proc, self.grace)
                    break
                if time.monotonic() - t0 > timeout:
                    timed_out = True
                    devlock.stop(proc, self.grace)
                    break
                try:
                    rc = proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            devlock.sweep(proc.pid, self.grace)
            th.join(5)
            proc.stdout.close()
            if sink:
                sink.close()
        secs = time.monotonic() - t0
        rc = proc.returncode if rc is None else rc
        text = b"".join(chunks).decode("utf-8", "replace")
        note = "TIMEOUT" if timed_out else (f"SIGNAL {interrupted}" if interrupted else "")
        self.log_command(argv, rc, secs, note)
        self.steps.append({"step": label, "rc": rc, "seconds": round(secs, 1),
                           "file": str(path) if path else None, "note": note or None})
        if interrupted:
            raise Interrupted(interrupted)
        if timed_out:
            raise StepTimeout(label, f"no result after {timeout:.0f} s", rc, text, maybe_hang)
        if check and rc != 0:
            tail = "\n".join(text.rstrip().splitlines()[-5:])
            raise StepFailed(label, f"exit {rc}: {tail}", rc, text, maybe_hang)
        return rc, text

    def start(self, label, args, desc, allow_app_open=False, **kw):
        argv = start_argv(self.cfg, args)
        if self.app_open and args[0] in CONNECTED_MODE and not allow_app_open:
            # Programming guard: callers check the state first and say why.
            raise Refused(f"./start {args[0]} would put the iPod into Connected mode and close "
                          f"the open app ({self.state.get('app')}); close it first (close, "
                          "or --close-app)")
        kw.setdefault("device", args[0] not in ("build", "deps"))
        return self.run(label, argv, kw.pop("timeout_key", args[0]), desc, **kw)

    def ring(self, label, desc, save=True, check=True, probe=False):
        """Read the trace ring (or, with probe, the boot report) through the
        ejected-state path, read-only. Returns (count, entries, rc). Exit 5
        from the reader is a tool failure, not a silent device."""
        argv = [*self.cfg.ring, "--lock-fd", str(self.lockf.fileno())]
        argv += ["--probe"] if probe else ["--n", "256"]
        rc, text = self.run(label, argv, "probe" if probe else "ring", desc, save=save,
                            check=False)
        if check and rc == EXIT_TOOL:
            raise ToolError(f"{label}: the ejected-path reader failed as a tool (helper build, "
                            f"or the helper did not start): {text.strip().splitlines()[-1:]}")
        if check and rc != 0:
            raise StepFailed(label, f"ejected-path read failed (exit {rc})", rc, text)
        count, entries = parse_trace(text) if rc == 0 else (None, [])
        return count, entries, rc

    def prebuild_helper(self):
        """Build (or check) tools/macos/nclink_sg before anything touches the
        device, so a build failure surfaces as a tool error up front."""
        rc, text = self.run("helper-build", [*self.cfg.ring, "--build"], "helper",
                            "Build of the ejected-path reader (tools/macos/nclink_sg)",
                            check=False, device=False)
        if rc != 0:
            raise ToolError(f"the ejected-path reader could not be built (exit {rc}): "
                            f"{text.strip().splitlines()[-1:]}")

    def check_deps(self):
        """`./start deps --check` (read-only), so `./start build`/`install` never
        start installing software (they install without asking when there
        is no terminal)."""
        _, text = self.start("deps-check", ["deps", "--check"], "`./start deps --check` output",
                             maybe_hang=False)
        m = DEPS_MISSING.search(text)
        missing = [x.strip() for x in m.group(1).split(",")] if m else []
        missing = [x for x in missing if x and x not in DEPS_IGNORED]
        rc, _ = self.run("deps-python", [*self.cfg.python, "-c", "import elftools, PIL"],
                         "deps", "Python modules ./start build needs", check=False, device=False)
        if rc != 0:
            missing.append("python3 pyelftools/Pillow")
        if missing:
            raise ToolError(f"build dependencies missing: {', '.join(missing)}. ./start would "
                            "install them unasked mid-job; run `./start deps` yourself, then "
                            "rerun.")

    # ---- traces ----
    def trace(self, which, n=256):
        """`which` is "before" or "after" (or "" for the trace subcommand).
        ./start trace when no app is open; the ejected-state read when one is,
        or when ./start trace refuses the ring's address."""
        label = f"trace-{which}" if which else "trace"
        what = f"{which} the job" if which else ""
        if self.app_open:
            count, entries, _ = self.ring(label, f"Trace ring {what}, read while ejected "
                                                 f"(app {self.state.get('app')} open)")
            via = "ejected read (hil.py _ring, nclink_sg)"
        else:
            rc, text = self.start(label, ["trace", str(n)], f"`./start trace {n}` {what}",
                                  check=False)
            if rc != 0 and RING_REFUSED in text:
                count, entries, _ = self.ring(f"{label}-fallback",
                                              f"Trace ring {what}, read through hil.py _ring "
                                              "because ./start trace refused the ring address")
                via = "hil.py _ring (fallback: ./start trace refused the ring address)"
            elif rc != 0:
                tail = "\n".join(text.rstrip().splitlines()[-5:])
                raise StepFailed(label, f"exit {rc}: {tail}", rc, text)
            else:
                count, entries = parse_trace(text)
                via = f"./start trace {n}"
        saved = [p for p, _ in self.files if p.name.startswith(label)]
        key = f"trace_{which}" if which else "trace"
        self.summary[key] = str(saved[-1]) if saved else None
        self.summary[f"{key}_via"] = via
        if count is None:
            raise StepFailed(label, "no trace ring header in the output")
        return count, entries

    def before_trace(self):
        if self.before is None:
            self.before = self.trace("before")
        return self.before

    def after_trace(self):
        if self.no_after or not self.touched or self.after_tried:
            return
        self.after_tried = True
        self.after = self.trace("after")

    # ---- probing, diagnosis, hangs ----
    def probe_ejected(self):
        """Boot-report reads through the ejected path, retried. Returns "ok",
        "tool" (every attempt was a tool failure) or "silent"."""
        results = []
        for i in range(int(self.cfg.timeouts["probe_tries"])):
            if i:
                self.sleep(self.cfg.timeouts["probe_gap"])
            try:
                _, _, rc = self.ring("probe", "", save=False, check=False, probe=True)
            except StepTimeout:
                rc = "timeout"
            if rc == 0:
                return "ok"
            results.append(rc)
        return "tool" if all(r == EXIT_TOOL for r in results) else "silent"

    def probe_peek(self):
        """Boot-report reads through ./start peek (independent of the
        helper), retried. Enters Connected mode, so only after any open app
        has been closed or is presumed dead."""
        for i in range(int(self.cfg.timeouts["probe_tries"])):
            if i:
                self.sleep(self.cfg.timeouts["probe_gap"])
            try:
                rc, text = self.start("probe-peek", ["peek", hex(BOOT_REPORT), "0x40"], "",
                                      allow_app_open=True, check=False, save=False)
                if rc == 0 and boot_magic_in_peek(text):
                    return True
            except StepTimeout:
                pass
        return False

    def diagnose(self, err):
        """After a failed device step: is the iPod hung? Returns the error to
        report (err itself when the iPod answered, Inconclusive, or Hang).
        The decision table is in docs/hil.md."""
        if self.diagnosing or self.device_dead:
            return err
        self.diagnosing = True
        self.cleaning = True
        try:
            ej = self.probe_ejected()
            self.summary.setdefault("diagnosis", []).append({"after": str(err), "ejected": ej})
            if ej == "ok":
                return err
            if self.app_open:
                try:
                    self.close_app()
                except HilError as e:
                    self.summary["diagnosis"][-1]["remount"] = str(e)
            pk = self.probe_peek()
            self.summary["diagnosis"][-1]["peek"] = "ok" if pk else "silent"
            if pk:
                return err
            if ej == "tool":
                self.device_dead = True
                self.no_after = True
                msg = (f"{err}. The ejected-path reader failed as a tool and ./start peek got no "
                       "answer either, so it is not clear whether the iPod or the host is at "
                       "fault. Not rebooting. Device work is halted until a human checks.")
                write_flag(self.cfg.halt, f"{utc_iso()} hil {self.command}: inconclusive: {msg}")
                return Inconclusive(msg)
            return self.hang(err)
        finally:
            self.diagnosing = False

    def hang(self, err):
        """The handoff's hang procedure: one ./start reboot, then stop. At most
        one reboot until a human removes the reboot marker."""
        self.device_dead = True
        if os.path.lexists(self.cfg.rebooted):
            self.no_after = True
            msg = (f"device hang during {err.step} ({err}). Not rebooting: {self.cfg.rebooted} "
                   "shows a reboot already happened since a human last checked. Device work is "
                   f"halted: label the issue needs-human; remove {self.cfg.halt} and "
                   f"{self.cfg.rebooted} once the iPod has been checked.")
            write_flag(self.cfg.halt, f"{utc_iso()} hil {self.command}: {msg}")
            return Hang(msg)
        write_flag(self.cfg.rebooted, f"{utc_iso()} hil {self.command}: reboot after a hang "
                                      f"during {err.step}")
        self.rebooted = True
        rc = None
        try:
            rc, _ = self.start("reboot", ["reboot"], "`./start reboot` after a hang",
                               allow_app_open=True, check=False, maybe_hang=False)
        except StepTimeout:
            rc = "timeout"
        if rc == 0:
            self.set_app_closed("./start reboot")
        else:
            self.set_app_unknown(f"./start reboot did not complete ({rc})")
        self.responsive_after_reboot = self.probe_ejected() == "ok" or self.probe_peek()
        msg = (f"device hang during {err.step} ({err}). Ran ./start reboot once (result {rc}). "
               f"Device responsive afterwards: {'yes' if self.responsive_after_reboot else 'no'}. "
               f"Stopping this job. No further reboot until {self.cfg.rebooted} is removed.")
        if not self.responsive_after_reboot:
            write_flag(self.cfg.halt, f"{utc_iso()} hil {self.command}: {msg}")
            msg += (" The iPod is still unresponsive: label the issue needs-human and stop all "
                    f"device work. hil.py refuses device jobs until {self.cfg.halt} is removed.")
            self.no_after = True
        return Hang(msg)

    # ---- shared steps ----
    def require_closed(self, close_app):
        """Before a Connected-mode job: if an app is open, close it with
        ./start remount when --close-app was given, else refuse."""
        if not self.app_open:
            return
        if not close_app:
            raise Refused(f"the app {self.state.get('app')} is (or may be) open on the iPod "
                          f"(state file {self.cfg.state}); this job needs Connected mode, which "
                          "would close it. Run `hil.py close`, or pass --close-app.")
        self.before_trace()
        self.close_app()

    def close_app(self):
        self.start("remount", ["remount"], "`./start remount`: closes the open app (tap-free) "
                   "and mounts the volume", allow_app_open=True)
        self.set_app_closed("./start remount")

    def build(self, app, env, selftest=None):
        """./start build APP. For apps/claude, check the packed image is (or
        is not) the self-test build before anything is installed."""
        self.start("build", ["build", app], f"`./start build {app}` output", env=env,
                   maybe_hang=False)
        if selftest is None:
            return
        img = self.cfg.apps / app / "build" / f"{app}.hbapp"
        try:
            data = img.read_bytes()
        except OSError as e:
            raise StepFailed("image-check", f"cannot read {img}: {e}", maybe_hang=False)
        marks = data.count(SELFTEST_MARK)
        self.summary["image"] = {"path": str(img), "selftest_marks": marks, "size": len(data)}
        if selftest and marks == 0:
            raise StepFailed("image-check", f"{img} is not a self-test build (no "
                             f"{SELFTEST_MARK.decode()!r} string); refusing to install it",
                             maybe_hang=False)
        if not selftest and marks:
            raise StepFailed("image-check", f"{img} is a self-test build; refusing to install "
                             "it as a normal build", maybe_hang=False)
        self._image_bytes = data

    def install(self, app, launch, env):
        """./start install APP [--launch], with fsck and one retry on an I/O
        error. With --launch, "app open" is recorded before the install starts
        and cleared only on proof the launch was never armed."""
        args = ["install", app] + (["--launch"] if launch else [])
        if launch:
            self.set_app_open(app, pending="install --launch")
        outputs = []
        rc, text = self.start("install", args, f"`./start {' '.join(args)}` output", env=env,
                              allow_app_open=launch, check=False)
        outputs.append(text)
        if rc != 0 and IO_ERROR.search(text):
            self.start("fsck", ["fsck"], "`./start fsck` after an install I/O error",
                       allow_app_open=launch, check=False)
            rc, text = self.start("install-retry", args, "install retried once after fsck",
                                  env=env, allow_app_open=launch, check=False)
            outputs.append(text)
        if rc != 0:
            if launch and not any(ARMED in t for t in outputs):
                self.set_app_closed("install failed before arming the launch")
                self.opened_app = False
            tail = "\n".join(text.rstrip().splitlines()[-5:])
            raise StepFailed("install", f"exit {rc}: {tail}", rc, text)
        if launch:
            self.set_app_open(app)
        img = self.cfg.apps / app / "build" / f"{app}.hbapp"
        if getattr(self, "_image_bytes", None) is not None and img.read_bytes() != self._image_bytes:
            raise StepFailed("image-check", f"{img} changed during install; the installed "
                             "image is not the one that was checked", maybe_hang=False)

    def _poll(self, what, limit, found):
        """Poll the ring through the ejected path until found(new entries)
        returns a value. Reader blips (during the Home refresh) are retried."""
        before = self.before[0]
        t0 = time.monotonic()
        rcs = []
        while True:
            count, entries, rc = self.ring("ring-poll", "", save=False, check=False)
            rcs.append(rc)
            if rc == 0:
                hit = found(entries_since(count, entries, before), count, entries,
                            round(time.monotonic() - t0, 1), len(rcs))
                if hit is not None:
                    return hit
            if time.monotonic() - t0 > limit:
                if all(r == EXIT_TOOL for r in rcs):
                    raise ToolError(f"{what}: the ejected-path reader failed as a tool on every "
                                    f"poll for {limit:.0f} s; the iPod was not judged")
                raise StepFailed(what, f"not seen in the trace ring within {limit:.0f} s")
            self.sleep(2.0)

    def wait_launch(self, app):
        """Wait for a LAUNCH newer than the before-trace."""
        def found(new, count, entries, secs, polls):
            tags = [t for t, _, _ in new]
            if "LAUNCH" not in tags:
                return None
            path = self.new_file("ring-after-launch.txt",
                                 f"Trace ring after `install {app} --launch`, read while "
                                 "ejected: AUTOLN then LAUNCH, no tap")
            with open(path, "x") as f:
                f.write(f"HBTR count={count} (ejected read, {secs} s after install returned)\n")
                for t, v1, v2 in entries:
                    f.write(f"{t:<8} 0x{v1:08x} 0x{v2:08x}\n")
            i = tags.index("LAUNCH")
            return {"seen_after_s": secs, "polls": polls,
                    "autolaunch_before_launch": "AUTOLN" in tags[:i],
                    "tap_before_launch": "HBTAP" in tags[:i]}
        return self._poll("launch", self.cfg.timeouts["launch"], found)

    def wait_shot(self, limit):
        """Wait for a new NCSHOT (apps/claude: v1 = 1 when hb_screenshot_take()
        succeeded)."""
        def found(new, count, entries, secs, polls):
            shots = [v1 for t, v1, _ in new if t == "NCSHOT"]
            if not shots:
                return None
            if shots[-1] != 1:
                raise StepFailed("selftest", "the app logged NCSHOT 0: its screenshot failed",
                                 maybe_hang=False)
            return {"seen_after_s": secs, "ok": True}
        return self._poll("selftest NCSHOT", limit, found)

    def daemon(self, backend, prompt, screenshot, timeout):
        log = self.out / "daemon.log"
        argv = [*self.cfg.daemon, "run", "--backend", backend]
        if prompt is not None:
            argv.append(f"--inject={prompt}")      # text starting with "-" stays a value
        if screenshot:
            argv.append("--screenshot")
        argv += ["--exit-after-end", "--timeout", str(timeout), "--log", str(log)]
        pp = os.environ.get("PYTHONPATH")
        env = {"PYTHONPATH": str(ROOT / "host") + (os.pathsep + pp if pp else "")}
        try:
            self.run("daemon", argv, "daemon", "Daemon stdout and stderr", env=env,
                     timeout=timeout + self.cfg.timeouts["daemon_extra"])
        finally:
            if log.exists():
                self.files.append((log, "Daemon JSON-lines transcript of frames"))
                self.summary["daemon_log"] = str(log)

    def pull(self):
        media = self.out / "media"
        self.start("pull", ["pull", "media", "--out", str(media)],
                   "`./start pull media --out` output (moves captures off the iPod)")
        self.pulled = True
        shots = sorted(str(p) for p in (media / "screenshots").glob("*.png")) \
            if (media / "screenshots").is_dir() else []
        self.summary["screenshots"] = shots
        self.summary["screenshot"] = shots[-1] if shots else None
        self.summary["media"] = str(media) if media.exists() else None
        return shots

    def end_mounted(self):
        """Leave the iPod as device jobs expect to find it: Connected mode with
        the volume mounted (the after-trace's SCSI reads unmount it)."""
        self.start("end-remount", ["remount"], "`./start remount`: leave the volume mounted")

    # ---- end of job ----
    def finish(self, err):
        """Cleanup after the job body, success or not. Never raises. Returns
        (problems, verdict): a Hang or Inconclusive found during cleanup
        replaces the job's error."""
        self.cleaning = True
        problems, verdict = [], None

        def step(name, fn):
            nonlocal verdict
            try:
                fn()
            except Exception as e:      # noqa: B902 - cleanup must not raise
                problems.append(f"{name}: {e}")
                try:
                    if isinstance(e, StepFailed) and e.maybe_hang and verdict is None:
                        v = self.diagnose(e)
                        if isinstance(v, (Hang, Inconclusive)):
                            verdict = v
                except Exception as e2:  # noqa: B902
                    problems.append(f"{name} diagnosis: {e2}")

        dead = lambda: self.device_dead     # noqa: E731
        if err is not None and not dead() and self.opened_app and self.app_open:
            step("cleanup: close the app", self.close_app)
            if (self.pull_on_error and not self.app_open and not dead()
                    and not isinstance(err, Interrupted) and not self.pulled):
                step("cleanup: pull", self.pull)
        if not self.no_after:
            step("after-trace", self.after_trace)
        if self.touched and not dead() and not self.rebooted and not self.app_open:
            step("end state", self.end_mounted)
        if dead() or self.rebooted:
            self.summary["end_state"] = "unknown (after a hang or an inconclusive probe)"
        elif self.app_open:
            self.summary["end_state"] = f"ejected, app {self.state.get('app')} open (recorded)"
        elif self.touched:
            self.summary["end_state"] = "Connected mode, volume mounted"
        else:
            self.summary["end_state"] = "unchanged (no device command ran)"
        return problems, verdict

    def write_summary(self, ok, exit_code, error, problems):
        """Save summary.json and the INDEX.md lines (under the lock), then
        print the summary. The print happens whatever the writes do."""
        self.summary.update({"ok": ok, "exit": exit_code, "error": error,
                             "cleanup_problems": problems, "steps": self.steps,
                             "app_open_at_end": self.app_open, "rebooted": self.rebooted,
                             "lock": self.cfg.lock})
        if self.responsive_after_reboot is not None:
            self.summary["responsive_after_reboot"] = self.responsive_after_reboot
        try:
            path = self.new_file("summary.json", f"hil.py {self.command} JSON summary")
            with open(path, "x") as f:
                f.write(json.dumps(self.summary, indent=1) + "\n")
            self.index()
        except Exception as e:          # noqa: B902 - never lose the printed summary
            self.summary["record_problem"] = f"{type(e).__name__}: {e}"
        finally:
            print(json.dumps(self.summary, indent=1), flush=True)

    def index(self):
        """Add one INDEX.md line per file when DIR is inside blog-media/, in
        one append (never a rewrite)."""
        blog = self.cfg.blog_root()
        if not under(self.out, blog):
            return
        when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
        ref = self.blog_ref or "-"
        listed = {os.path.realpath(p) for p, _ in self.files}
        files = list(self.files)
        media = self.out / "media"
        if media.is_dir():
            for p in sorted(media.rglob("*")):
                if p.is_file() and os.path.realpath(p) not in listed:
                    kind = ("Screenshot pulled from the iPod" if p.suffix == ".png" else
                            "Original capture from the iPod" if p.suffix in (".bmp", ".rec") else
                            "Media pulled from the iPod")
                    files.append((p, f"{kind} (`hil.py {self.command}`)"))
        rows = []
        for p, desc in files:
            if p.exists():
                rel = "blog-media/" + os.path.relpath(os.path.realpath(p), os.path.realpath(blog))
                rows.append(f"| {when} | {ref} | {desc or p.name} | {rel} |\n")
        index = blog / "INDEX.md"
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
        try:
            fd = os.open(index, flags | os.O_CREAT | os.O_EXCL, 0o644)
            rows.insert(0, "# Capture index\n\n| When (UTC) | Issue/PR | What it shows | Path |\n"
                           "| --- | --- | --- | --- |\n")
        except FileExistsError:
            fd = os.open(index, flags)
        try:
            os.write(fd, "".join(rows).encode())
        finally:
            os.close(fd)


# --------------------------------------------------------------- job runner ---
def device_job(cfg, a, command, body, needs_build=False):
    """Run body(session) as one device job. Returns the exit status."""
    out, ref = resolve_out(cfg, a)
    s = Session(cfg, command, out, blog_ref=ref, lock_wait=a.lock_wait)
    try:
        s.open()
    except HilError as e:
        s.close()
        print(f"hil: {e}", file=sys.stderr)
        return e.exit
    err, problems = None, []
    try:
        try:
            s.prebuild_helper()
            if needs_build:
                s.check_deps()
            body(s)
        except StepFailed as e:
            err = e
            if e.maybe_hang and s.touched:
                try:
                    err = s.diagnose(e)
                except BaseException as e2:   # noqa: B902
                    problems.append(f"diagnosis: {type(e2).__name__}: {e2}")
        except BaseException as e:      # noqa: B902 - cleanup must run for everything
            err = e
        more, verdict = s.finish(err)
        problems += more
        if verdict is not None:
            if err is not None:
                problems.insert(0, f"job: {err}")
            err = verdict
        if err is None and problems:
            code, msg = EXIT_FAIL, "the job ran but its cleanup failed (see cleanup_problems)"
        elif err is None:
            code, msg = 0, None
        elif isinstance(err, HilError):
            code, msg = err.exit, str(err)
        else:
            code, msg = EXIT_FAIL, f"{type(err).__name__}: {err}"
        s.write_summary(code == 0, code, msg, problems)     # still under the lock
    finally:
        s.close()
    if msg:
        print(f"hil: {msg}", file=sys.stderr)
    for p in problems:
        print(f"hil: {p}", file=sys.stderr)
    if err is not None and not isinstance(err, HilError):
        import traceback
        traceback.print_exception(type(err), err, err.__traceback__, file=sys.stderr)
    return code


def resolve_out(cfg, a):
    """Resolve and atomically claim the job's output folder."""
    if getattr(a, "blog", None):
        m = SLUG_RE.match(a.blog)
        if not m:
            raise Refused(f"--blog {a.blog!r}: use <issue>-<slug> or pr<N>-<slug>, "
                          "lower case, e.g. 8-hil-selftest")
        ref = a.ref or (f"PR #{m.group(2)}" if m.group(1) else f"#{m.group(2)}")
        base = cfg.blog_root() / "device" / f"{utc_stamp()}-{a.blog}"
        check_out_rules(base)
        base.parent.mkdir(parents=True, exist_ok=True)
        for n in range(1, 1000):        # unique even for two jobs in the same second
            out = base if n == 1 else Path(f"{base}-{n}")
            try:
                os.mkdir(out)
                break
            except FileExistsError:
                continue
        else:
            raise Refused(f"no free folder name for {base}")
        return claim_out(out, named=True), ref
    out = Path(a.out).expanduser().absolute()
    return claim_out(out, named=True), a.ref


def claude_env(selftest, transport):
    """apps/claude build options, always both explicit: the Makefile's
    default transport changes when #7 lands."""
    return {"NC_SELFTEST": "1" if selftest else "0", "NC_TRANSPORT": transport}


# ------------------------------------------------------------- subcommands ---
def cmd_install(cfg, a):
    check_app(cfg, a.app)
    if a.app != "claude" and (a.selftest or a.transport):
        raise Refused("--selftest and --transport apply to apps/claude only")
    if a.selftest and a.transport == "usb":
        raise Refused("the self-test build uses the echo transport (NC_TRANSPORT=echo)")
    env = claude_env(a.selftest, a.transport or "echo") if a.app == "claude" else {}

    def body(s):
        s.build(a.app, env, selftest=a.selftest if a.app == "claude" else None)
        s.require_closed(a.close_app)
        s.before_trace()
        s.install(a.app, a.launch, env)
        if a.launch:
            s.summary["launch"] = s.wait_launch(a.app)
    return device_job(cfg, a, "install", body, needs_build=True)


def _app_open_job(cfg, a, command, prompt, screenshot):
    def body(s):
        if not s.app_open:
            raise Refused("no app is open on the iPod according to hil.py's state file "
                          f"({cfg.state}); run `hil.py install claude --launch` first")
        s.before_trace()
        s.daemon(a.backend, prompt, screenshot, a.timeout)
        s.summary["note"] = ("screenshot taken on the device; `hil.py pull --close-app` "
                             "closes the app and pulls it") if screenshot else None
    return device_job(cfg, a, command, body)


def cmd_inject(cfg, a):
    return _app_open_job(cfg, a, "inject", a.text, a.screenshot)


def cmd_screenshot(cfg, a):
    # The daemon contract sends the screenshot frame only after END, so a
    # screenshot is one short exchange (mock backend by default) and then the frame.
    return _app_open_job(cfg, a, "screenshot", a.prompt, True)


def cmd_pull(cfg, a):
    def body(s):
        s.require_closed(a.close_app)
        s.before_trace()
        s.pull()
    return device_job(cfg, a, "pull", body)


def cmd_trace(cfg, a):
    def body(s):
        s.no_after = True
        s.trace("", n=a.n)
    return device_job(cfg, a, "trace", body)


def cmd_close(cfg, a):
    def body(s):
        s.summary["state_said_app_open"] = s.app_open
        s.before_trace()
        s.close_app()
    return device_job(cfg, a, "close", body)


def cmd_exchange(cfg, a):
    if a.selftest and a.prompt is not None:
        raise Refused("--selftest runs the app's own echo exchange; it takes no --prompt")
    if not a.selftest and not a.prompt:
        raise Refused("exchange needs --prompt TEXT (or --selftest)")
    env = claude_env(a.selftest, "echo" if a.selftest else "usb")
    check_app(cfg, "claude")

    def body(s):
        s.pull_on_error = True
        s.summary.update({"mode": "selftest" if a.selftest else "daemon",
                          "backend": None if a.selftest else a.backend,
                          "prompt": a.prompt})
        s.build("claude", env, selftest=a.selftest)        # 0. no device yet
        s.require_closed(a.close_app)
        s.before_trace()                                    # 1. Connected mode
        s.install("claude", True, env)                      # 2. records "open", ejects
        s.summary["launch"] = s.wait_launch("claude")       # 3. ejected reads only
        if a.selftest:                                      # 4. app runs its echo exchange
            s.summary["ncshot"] = s.wait_shot(a.selftest_wait)
        else:
            s.daemon(a.backend, a.prompt, True, a.timeout)  # 4. daemon in the ejected state
        s.sleep(a.settle)                                   # 5. let the capture reach disk
        count, entries, _ = s.ring("ring-after-exchange",
                                   "Trace ring after the exchange, read while ejected (app "
                                   "open)", check=False)
        s.summary["ncshot_in_ring"] = [v1 for t, v1, _ in
                                       entries_since(count, entries, s.before[0])
                                       if t == "NCSHOT"]
        s.close_app()                                       # 6. remount: closes the app
        shots = s.pull()                                    # 7. Connected mode again
        s.after_trace()                                     # 8. (then remount: mounted)
        new = entries_since(s.after[0], s.after[1], s.before[0])
        s.summary["xexit_after_close"] = sum(1 for t, _, _ in new if t == "XEXIT")
        if not shots:
            raise StepFailed("pull", "no screenshot was pulled from the iPod",
                             maybe_hang=False)
    return device_job(cfg, a, "exchange", body, needs_build=True)


def cmd_status(cfg, a):
    out = {"lock": cfg.lock, "locked": None, "holder": None, "state": read_state(cfg),
           "halted": os.path.lexists(cfg.halt),
           "reboot_marker": os.path.lexists(cfg.rebooted)}
    try:
        fd = os.open(cfg.lock, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                out["locked"] = False
            except BlockingIOError:
                out["locked"] = True
            out["holder"] = f.read().strip() or None
    except FileNotFoundError:
        out["locked"] = False
    print(json.dumps(out, indent=1))
    return 0


def cmd_ring(cfg, a):
    """Internal: print the trace ring (or probe the boot report) through the
    ejected-state read path. Reads only. Runs under the caller's lock.
    Exit 0 ok, 1 the iPod did not answer properly, 5 tool failure (the
    helper could not be built or did not start)."""
    import nclink_bench as nb
    if a.build:
        try:
            nb.HelperTransport.build()
        except (OSError, subprocess.CalledProcessError) as e:
            print(f"hil _ring: cannot build {nb.HelperTransport.BIN}: {e}", file=sys.stderr)
            return EXIT_TOOL
        print(f"helper ready: {nb.HelperTransport.BIN}")
        return 0
    lockf = None
    if a.lock_fd is not None:
        st, lk = os.fstat(a.lock_fd), os.stat(cfg.lock, follow_symlinks=False)
        if (st.st_dev, st.st_ino) != (lk.st_dev, lk.st_ino):
            print("hil _ring: --lock-fd is not the device lock", file=sys.stderr)
            return EXIT_USAGE
        try:   # succeeds only on the caller's own (already locked) open file
            fcntl.flock(a.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("hil _ring: the device lock is held by someone else", file=sys.stderr)
            return EXIT_LOCK
    else:
        lockf = devlock.acquire(cfg.lock)
    try:
        try:
            tr = nb.HelperTransport("auto")
        except (OSError, subprocess.CalledProcessError, nb.LinkError) as e:
            print(f"hil _ring: the helper did not start: {e}", file=sys.stderr)
            return EXIT_TOOL
        try:
            return _read_ring(nb, tr, a)
        except (nb.LinkError, OSError) as e:
            print(f"hil _ring: read failed: {e}", file=sys.stderr)
            return 1
        finally:
            tr.close()
    finally:
        if lockf:
            lockf.close()


def _read_ring(nb, tr, a):
    base = BOOT_REPORT & ~(nb.SECTOR - 1)
    off = BOOT_REPORT - base
    report = tr.read(base)[0] + tr.read(base + nb.SECTOR)[0]
    if report[off + 0x2C:off + 0x30] != BOOT_MAGIC:
        print("no boot report", file=sys.stderr)
        return 1
    if a.probe:
        print("boot report OK (ejected read)")
        return 0
    ring = struct.unpack_from("<I", report, off + nb.TRACE_PTR_OFF)[0]
    if not 0x08D00000 <= ring < nb.RAM_HI - nb.TRACE_BYTES:
        print(f"implausible trace ring pointer {ring:#x}", file=sys.stderr)
        return 1
    data = nb.read_span(tr, ring, nb.TRACE_BYTES)
    magic, idx, count, _ = struct.unpack_from("<IIII", data, 0)
    if magic != nb.TRACE_MAGIC or idx >= 256:
        print("trace ring header invalid", file=sys.stderr)
        return 1
    n = min(count, 256)
    tail = min(a.n, n)
    print(f"HBTR idx={idx} count={count}  (last {tail} of {n}, oldest first; "
          f"ring {ring:#010x} read ejected through nclink_sg)")
    for k in range(n - tail, n):
        o = 16 + 16 * ((idx - n + k) % 256)
        tag = data[o:o + 8].rstrip(b" \0").decode("ascii", "replace")
        v1, v2 = struct.unpack_from("<II", data, o + 8)
        print(f"{tag:<8} 0x{v1:08x} 0x{v2:08x}")
    return 0


# --------------------------------------------------------------------- main ---
def build_parser():
    ap = argparse.ArgumentParser(prog="hil.py", description=__doc__.splitlines()[0])
    dev = argparse.ArgumentParser(add_help=False)
    where = dev.add_mutually_exclusive_group(required=True)
    where.add_argument("--out", help="new or empty folder for traces, logs and media")
    where.add_argument("--blog", metavar="SLUG",
                       help="save into a new blog-media/device/<UTC>-SLUG/ and index it "
                            "(SLUG like 8-hil-selftest or pr19-soak)")
    dev.add_argument("--ref", help="Issue/PR column for blog-media/INDEX.md")
    dev.add_argument("--lock-wait", type=float, default=None, metavar="S",
                     help="give up (exit 75) if the lock is not free within S s "
                          "(default: wait)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("install", parents=[dev], help="build and install one app")
    p.add_argument("app")
    p.add_argument("--launch", action="store_true", help="one-shot auto-launch, no tap")
    p.add_argument("--selftest", action="store_true", help="claude: NC_SELFTEST=1 build")
    p.add_argument("--transport", choices=("echo", "usb"), help="claude: NC_TRANSPORT")
    p.add_argument("--close-app", action="store_true",
                   help="if an app is open, close it with ./start remount first")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("inject", parents=[dev], help="daemon: inject one prompt (app open)")
    p.add_argument("text")
    p.add_argument("--backend", choices=("mock", "claude", "api"), default="mock")
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--screenshot", action="store_true", help="request a screenshot after END")
    p.set_defaults(fn=cmd_inject)

    p = sub.add_parser("screenshot", parents=[dev],
                       help="daemon: one short exchange, then the screenshot frame (app open)")
    p.add_argument("--prompt", default="Screenshot check.")
    p.add_argument("--backend", choices=("mock", "claude", "api"), default="mock")
    p.add_argument("--timeout", type=float, default=120.0)
    p.set_defaults(fn=cmd_screenshot)

    p = sub.add_parser("pull", parents=[dev], help="./start pull media --out DIR/media")
    p.add_argument("--close-app", action="store_true")
    p.set_defaults(fn=cmd_pull)

    p = sub.add_parser("trace", parents=[dev], help="save the trace ring")
    p.add_argument("--n", type=int, default=256)
    p.set_defaults(fn=cmd_trace)

    p = sub.add_parser("close", parents=[dev], help="close the open app (./start remount)")
    p.set_defaults(fn=cmd_close)

    p = sub.add_parser("exchange", parents=[dev], help="one full scripted exchange")
    p.add_argument("--prompt")
    p.add_argument("--backend", choices=("mock", "claude", "api"), default="mock")
    p.add_argument("--selftest", action="store_true",
                   help="NC_SELFTEST=1 echo build, no daemon")
    p.add_argument("--timeout", type=float, default=120.0, help="daemon --timeout")
    p.add_argument("--selftest-wait", type=float, default=45.0, metavar="S",
                   help="longest wait after LAUNCH for the self-test's NCSHOT (default 45)")
    p.add_argument("--settle", type=float, default=5.0, metavar="S",
                   help="seconds before closing the app, for the capture to reach disk")
    p.add_argument("--close-app", action="store_true")
    p.set_defaults(fn=cmd_exchange)

    p = sub.add_parser("status", help="lock, app state, halt flag, reboot marker (no device)")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("_ring", help="internal: ejected-path ring reader, run by hil.py itself")
    p.add_argument("--lock-fd", type=int)
    p.add_argument("--n", type=int, default=256)
    p.add_argument("--probe", action="store_true")
    p.add_argument("--build", action="store_true", help="only build the helper")
    p.set_defaults(fn=cmd_ring)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    cfg = Config()
    try:
        return a.fn(cfg, a)
    except HilError as e:
        print(f"hil: {e}", file=sys.stderr)
        return e.exit


if __name__ == "__main__":
    sys.exit(main())
