"""Tests for tools/hil.py. No device: `./start`, the daemon and the
ejected-path ring reader are replaced by stub scripts that simulate the
iPod's states in a JSON file and log every call.

    python3 -m unittest tools/test_hil.py
"""
import contextlib
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
HIL = TOOLS / "hil.py"
sys.path.insert(0, str(TOOLS))
import hil  # noqa: E402
import devlock  # noqa: E402

# Shared by the stubs: call log, simulated device, lock check.
STUB_COMMON = r'''
import fcntl, json, os, sys, time
D = os.environ["STUB_DIR"]
DEV = os.path.join(D, "dev.json")

def lock_held_by_caller():
    """True if the device lock is held, and not by a fresh open of ours."""
    fd = os.open(os.environ["NANOAPPS_DEVICE_LOCK"], os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)

def with_dev(fn):
    fd = os.open(DEV + ".lk", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        try:
            dev = json.load(open(DEV))
        except FileNotFoundError:
            dev = {"count": 100, "entries": [["BOOTLIVE", 1, 0]], "app_open": False,
                   "hung": False, "shots": 0, "violations": []}
        r = fn(dev)
        json.dump(dev, open(DEV, "w"))
        return r
    finally:
        os.close(fd)

def log(kind, argv, t0, rc, **extra):
    rec = {"kind": kind, "argv": argv, "pid": os.getpid(), "t0": t0, "t1": time.time(),
           "rc": rc, "session": os.environ.get("NANOCLAUDE_HIL_SESSION"),
           "lock_held": lock_held_by_caller(),
           "NC_SELFTEST": os.environ.get("NC_SELFTEST"),
           "NC_TRANSPORT": os.environ.get("NC_TRANSPORT"),
           "PYTHONPATH": os.environ.get("PYTHONPATH")}
    rec.update(extra)
    fd = os.open(os.path.join(D, "calls.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (json.dumps(rec) + "\n").encode())
    os.close(fd)

def add(dev, *tags):
    for t in tags:
        dev["entries"].append([t, 0, 0])
        dev["count"] += 1
    dev["entries"] = dev["entries"][-256:]

def ring_text(dev, how):
    out = [f"HBTR idx={dev['count'] % 256} count={dev['count']}  ({how})"]
    for t, a, b in dev["entries"]:
        out.append(f"{t:<8} 0x{a:08x} 0x{b:08x}")
    return "\n".join(out)

def started(argv):
    """Record a call's start (so tests can watch for it) and its pid."""
    fd = os.open(os.path.join(D, "started.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (json.dumps({"argv": argv, "pid": os.getpid()}) + "\n").encode())
    os.close(fd)
'''

STUB_START = STUB_COMMON + r'''
argv = sys.argv[1:]
t0 = time.time()
started(argv)
time.sleep(float(os.environ.get("STUB_SLEEP", "0")))

def say(text):
    """print that survives a reader that went away (hil.py SIGKILLed)."""
    try:
        print(text, flush=True)
    except BrokenPipeError:
        pass
cmd = argv[0]
mode = os.environ.get("STUB_" + cmd.upper(), "ok")
rc = 0

def connected(dev):
    if dev["app_open"]:
        dev["violations"].append(f"./start {cmd} while the app was open")
        dev["app_open"] = False

if cmd == "firmware":
    with_dev(lambda d: d["violations"].append("./start firmware"))
    rc = 99
elif cmd == "build":
    app = argv[1]
    b = os.path.join(os.environ["NANOCLAUDE_HIL_APPS"], app, "build")
    os.makedirs(b, exist_ok=True)
    selftest = os.environ.get("NC_SELFTEST") == "1"
    if mode == "ignore-selftest":
        selftest = False
    elif mode == "always-selftest":
        selftest = True
    with open(os.path.join(b, app + ".hbapp"), "wb") as f:
        f.write(b"HBAPP\0" + (b"Self-test: hello\0" if selftest else b"echo\0"))
elif cmd == "deps":
    if argv[1:] != ["--check"]:
        with_dev(lambda d: d["violations"].append("./start deps without --check"))
    print("[device] SCSI transport deps on the iPod's machine")
    if mode == "missing":
        print("install dependencies: 2 item(s) still missing: cargo (Rust), tools/macos/ipod_sg_raw")
    elif mode == "sgraw-only":
        print("install dependencies: 1 item(s) still missing: tools/macos/ipod_sg_raw")
    else:
        print("install dependencies: all present - ready to `start install`")
elif cmd == "trace" and mode == "high-ring":
    with_dev(connected)
    print("The current resident has not published a trace ring")
    rc = 1
elif cmd == "trace" and mode == "fail-2nd" and os.path.exists(os.path.join(D, "traced")):
    print("ipod_sg_raw: no response")
    rc = 1
elif cmd == "trace":
    open(os.path.join(D, "traced"), "w").close()
    def f(dev):
        connected(dev)
        return ring_text(dev, "start trace")
    print(with_dev(f))
elif cmd == "install":
    n = int(open(os.path.join(D, "installs")).read()) + 1 if os.path.exists(os.path.join(D, "installs")) else 1
    open(os.path.join(D, "installs"), "w").write(str(n))
    def launch(dev):
        connected(dev)
        if "--launch" in argv:
            say(f"Auto-launch armed (one-shot): hb.{argv[1]}")
            if os.environ.get("STUB_NOLAUNCH") != "1":
                add(dev, "AUTOLN", "LAUNCH")
            dev["app_open"] = True
            if os.environ.get("NC_SELFTEST") == "1":
                dev["shots"] += 1
                add(dev, "NCWIDGET")
                dev["entries"].append(["NCSHOT", int(os.environ.get("STUB_NCSHOT", "1")), 0])
                dev["count"] += 1
    if mode == "hang":
        with_dev(lambda d: d.update(hung=True))
        time.sleep(60)
    elif mode == "slow-launch":
        time.sleep(float(os.environ.get("STUB_SLOW", "1.5")))
        with_dev(launch)
        say("Installed files and merged app catalog.")
    elif mode == "fail-after-arm":
        with_dev(launch)
        print("OSError: [Errno 16] Resource busy: eject")
        rc = 1
    elif mode == "rewrite-image":
        with_dev(launch)
        img = os.path.join(os.environ["NANOCLAUDE_HIL_APPS"], argv[1], "build", argv[1] + ".hbapp")
        open(img, "ab").write(b"relinked")
        print("Installed files and merged app catalog.")
    elif mode == "fail" or (mode == "eio-once" and n == 1) or mode == "eio-always":
        if mode != "fail":
            print("OSError: [Errno 5] Input/output error: '/Volumes/iPod/Apps/x'")
        else:
            print("something else broke")
        rc = 1
    else:
        with_dev(launch)
        print("Installed files and merged app catalog.")
elif cmd == "remount" and mode == "hang":
    with_dev(lambda d: d.update(hung=True))
    time.sleep(60)
elif cmd == "remount" and with_dev(lambda d: d["hung"]):
    print("diskutil: timed out waiting for the iPod")
    rc = 1
elif cmd == "remount":
    def f(dev):
        if dev["app_open"]:
            add(dev, "XEXIT", "XEXIT")
        dev["app_open"] = False
    with_dev(f)
    print("/Volumes/iPod")
elif cmd == "pull":
    out = argv[argv.index("--out") + 1]
    def f(dev):
        connected(dev)
        n, dev["shots"] = dev["shots"], 0
        return n
    n = with_dev(f)
    if n:
        os.makedirs(os.path.join(out, "originals"), exist_ok=True)
        os.makedirs(os.path.join(out, "screenshots"), exist_ok=True)
        for i in range(n):
            open(os.path.join(out, "originals", f"screenshot{i}.bmp"), "wb").write(b"BM")
            open(os.path.join(out, "screenshots", f"screenshot{i}.png"), "wb").write(b"\x89PNG")
    print(f"==> done: {n} screenshot(s)")
elif cmd == "fsck":
    with_dev(connected)
elif cmd == "reboot" and mode == "fail":
    print("restart: the iPod did not come back")
    rc = 1
elif cmd == "reboot":
    def f(dev):
        dev["app_open"] = False
        dev["hung"] = mode == "dead"
        dev["count"] = 3
        dev["entries"] = [["BOOTLIVE", 1, 0], ["REBOOT", 0, 0], ["HOME", 0, 0]]
    with_dev(f)
elif cmd == "peek":
    def f(dev):
        if dev["hung"]:                # a hung iPod changes no state
            return True
        connected(dev)
        return False
    if with_dev(f):
        print("ipod_sg_raw: no response")
        rc = 1
    else:
        row = ["00"] * 16
        print("086c9b84  " + " ".join(row))
        print("086c9b94  " + " ".join(row))
        print("086c9ba4  " + " ".join(["00"] * 12 + ["52", "54", "50", "32"]))
else:
    rc = 98
log("start", argv, t0, rc)
sys.exit(rc)
'''

STUB_RING = STUB_COMMON + r'''
argv = sys.argv[1:]
t0 = time.time()
started(["_ring"] + argv)
if "--build" in argv:
    rc = 5 if os.environ.get("STUB_RING_BUILD") == "fail" else 0
    print("xcrun: error: invalid active developer path" if rc else "helper ready")
    log("ring", argv, t0, rc, inherited_lock_fd=True)
    sys.exit(rc)
dev = with_dev(lambda d: dict(d))
fd = int(argv[argv.index("--lock-fd") + 1])
inherited = os.fstat(fd).st_ino == os.stat(os.environ["NANOAPPS_DEVICE_LOCK"]).st_ino
rc = 0
ring_mode = os.environ.get("STUB_RING", "ok")
if ring_mode == "tool":
    print("hil _ring: the helper did not start: nclink_sg did not open the iPod")
    rc = 5
elif ring_mode == "silent":
    print("hil _ring: read failed: ERR scsi")
    rc = 1
elif dev["hung"] or os.environ.get("STUB_PROBE") == "dead":
    print("nclink_sg did not open the iPod")
    rc = 1
elif "--probe" in argv:
    print("boot report OK (ejected read)")
else:
    print(ring_text(dev, "ejected read"))
log("ring", argv, t0, rc, inherited_lock_fd=inherited)
sys.exit(rc)
'''

STUB_DAEMON = STUB_COMMON + r'''
argv = sys.argv[1:]
t0 = time.time()
started(["daemon"] + argv)
mode = os.environ.get("STUB_DAEMON", "ok")
dev = with_dev(lambda d: dict(d))
rc = 0
if mode == "hang":
    time.sleep(60)
if not dev["app_open"]:
    print("no mailbox: the app is not open")
    rc = 1
elif mode == "fail":
    rc = 1
else:
    logf = argv[argv.index("--log") + 1]
    with open(logf, "a") as f:
        f.write(json.dumps({"dir": "tx", "frame": "DEBUG_INJECT"}) + "\n")
        f.write(json.dumps({"dir": "rx", "frame": "END"}) + "\n")
    if "--screenshot" in argv and mode != "noshot":
        with_dev(lambda d: d.update(shots=d["shots"] + 1))
log("daemon", argv, t0, rc)
sys.exit(rc)
'''


def lock_free(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                        text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def wait_for(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


STUB_PYTHON = r'''
import os, sys
sys.exit(1 if os.environ.get("STUB_PYMOD") == "missing" else 0)
'''


class HilTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.t = t
        self.stub = t / "stub"
        self.stub.mkdir()
        for name, src in (("start", STUB_START), ("ring.py", STUB_RING),
                          ("daemon.py", STUB_DAEMON), ("python.py", STUB_PYTHON)):
            p = self.stub / name
            p.write_text(f"#!{sys.executable}\n" + src)
            p.chmod(0o755)
        self.apps = t / "apps"
        for app in ("claude", "notes"):
            (self.apps / app).mkdir(parents=True)
            (self.apps / app / "Info.plist").write_text("<plist/>")
        self.home = t / "home"
        self.home.mkdir()
        self.lock = str(t / "device.lock")
        self.blog = t / "blog-media"
        self.env = dict(os.environ)
        for k in list(self.env):
            if k.startswith(("STUB_", "NANOCLAUDE_", "NC_")):
                del self.env[k]
        self.env.update({
            "STUB_DIR": str(self.stub),
            "NANOCLAUDE_HIL_START": str(self.stub / "start"),
            "NANOCLAUDE_HIL_RING": f"{sys.executable} {self.stub / 'ring.py'}",
            "NANOCLAUDE_HIL_DAEMON": f"{sys.executable} {self.stub / 'daemon.py'}",
            "NANOCLAUDE_HIL_PYTHON": f"{sys.executable} {self.stub / 'python.py'}",
            "NANOCLAUDE_HIL_APPS": str(self.apps),
            "NANOCLAUDE_BLOG_MEDIA": str(self.blog),
            "NANOAPPS_DEVICE_LOCK": self.lock,
            "HOME": str(self.home),
            "NANOCLAUDE_HIL_TIMEOUTS": "launch=3,probe_gap=0",
        })

    def tearDown(self):
        # Properties that hold in every test.
        for c in self.calls():
            self.assertNotIn("firmware", c["argv"], "a path ran ./start firmware")
            self.assertTrue(c["lock_held"], f"device call without the lock: {c['argv']}")
            if c["kind"] == "start" and c["argv"][0] == "pull":
                self.assertIn("--out", c["argv"])
        self.assertFalse((self.home / "Desktop").exists(), "something wrote to ~/Desktop")
        self.assertEqual(self.dev().get("violations", []), [])
        self.tmp.cleanup()

    # ---- helpers ----
    def hil(self, *args, env=None, timeout=90):
        e = dict(self.env, **(env or {}))
        return subprocess.run([sys.executable, str(HIL), *args], env=e, capture_output=True,
                              text=True, timeout=timeout)

    def popen(self, *args, env=None):
        return subprocess.Popen([sys.executable, str(HIL), *args],
                                env=dict(self.env, **(env or {})),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def summary(self, r):
        try:
            return json.loads(r.stdout)
        except ValueError:
            self.fail(f"no JSON summary on stdout:\n{r.stdout}\n{r.stderr}")

    def calls(self, kind=None):
        p = self.stub / "calls.jsonl"
        if not p.exists():
            return []
        out = [json.loads(line) for line in p.read_text().splitlines()]
        return [c for c in out if kind is None or c["kind"] == kind]

    def seq(self, everything=False):
        """Every call as it started (killed ones too), ring polls collapsed.
        The helper pre-build and the deps check are left out unless asked."""
        p = self.stub / "started.jsonl"
        out = []
        for line in (p.read_text().splitlines() if p.exists() else []):
            argv = json.loads(line)["argv"]
            if argv[0] == "_ring":
                s = "helper" if "--build" in argv else "probe" if "--probe" in argv else "ring"
            elif argv[0] == "daemon":
                s = "daemon"
            else:
                s = " ".join(argv if argv[0] == "install" else argv[:2])
            if not everything and s in ("helper", "deps --check"):
                continue
            if not (out and out[-1] == s == "ring"):
                out.append(s)
        return out

    def dev(self):
        p = self.stub / "dev.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def state(self):
        return json.loads(Path(self.lock + ".hil-state").read_text())

    def started_count(self, word):
        p = self.stub / "started.jsonl"
        return sum(1 for line in (p.read_text().splitlines() if p.exists() else [])
                   if json.loads(line)["argv"][0] == word)


SELFTEST_SEQ = ["build claude", "trace 256", "install claude --launch", "ring", "remount",
                "pull media", "trace 256", "remount"]


class ExchangeTests(HilTestBase):
    def test_selftest_exchange_sequence_and_summary(self):
        out = self.t / "run1"
        r = self.hil("exchange", "--selftest", "--out", str(out), "--selftest-wait", "0",
                     "--settle", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        self.assertTrue(s["ok"])
        self.assertEqual(self.seq(everything=True)[:2], ["helper", "deps --check"])
        self.assertEqual(self.seq(), SELFTEST_SEQ)
        b = self.calls("start")[1]
        self.assertEqual(b["argv"][0], "build")
        self.assertEqual((b["NC_SELFTEST"], b["NC_TRANSPORT"]), ("1", "echo"))
        inst = [c for c in self.calls("start") if c["argv"][0] == "install"][0]
        self.assertEqual((inst["NC_SELFTEST"], inst["NC_TRANSPORT"]), ("1", "echo"))
        self.assertEqual(self.calls("daemon"), [])
        for k in ("screenshot", "trace_before", "trace_after"):
            self.assertTrue(Path(s[k]).is_file(), k)
        self.assertTrue(s["screenshot"].startswith(str(out / "media")))
        self.assertIsNone(s.get("daemon_log"))
        self.assertEqual(s["trace_before_via"], "./start trace 256")
        self.assertEqual(s["launch"]["autolaunch_before_launch"], True)
        self.assertEqual(s["xexit_after_close"], 2)
        self.assertEqual(s["ncshot"]["ok"], True)
        self.assertEqual(s["ncshot_in_ring"], [1])
        self.assertEqual(s["end_state"], "Connected mode, volume mounted")
        self.assertTrue((out / "ring-after-launch.txt").is_file())
        self.assertTrue((out / "commands.log").is_file())
        self.assertTrue(lock_free(self.lock))
        self.assertFalse(self.state()["app_open"])
        # The ejected-path reads ran on hil's own locked descriptor.
        self.assertTrue(all(c["inherited_lock_fd"] for c in self.calls("ring")))

    def test_daemon_exchange_uses_the_contract(self):
        out = self.t / "run2"
        r = self.hil("exchange", "--prompt=-hello there", "--backend", "mock", "--timeout",
                     "30", "--out", str(out), "--settle", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        d = self.calls("daemon")
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["argv"], ["run", "--backend", "mock", "--inject=-hello there",
                                        "--screenshot", "--exit-after-end", "--timeout", "30.0",
                                        "--log", str(out / "daemon.log")])
        self.assertEqual(d[0]["PYTHONPATH"].split(os.pathsep)[0], str(ROOT / "host"))
        self.assertEqual(self.seq(), ["build claude", "trace 256", "install claude --launch",
                                      "ring", "daemon", "ring", "remount", "pull media",
                                      "trace 256", "remount"])
        b = self.calls("start")[1]
        self.assertEqual((b["NC_SELFTEST"], b["NC_TRANSPORT"]), ("0", "usb"))
        self.assertTrue(Path(s["daemon_log"]).is_file())
        self.assertTrue(Path(s["screenshot"]).is_file())

    def test_nothing_enters_connected_mode_while_the_app_is_open(self):
        r = self.hil("exchange", "--prompt", "x", "--out", str(self.t / "o"), "--settle", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        seq = self.seq()
        opened, closed = seq.index("install claude --launch"), seq.index("remount")
        self.assertEqual([s for s in seq[opened + 1:closed] if s not in ("ring", "daemon")], [])

    def test_selftest_fails_when_the_app_reports_a_failed_screenshot(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"), "--settle", "0",
                     env={"STUB_NCSHOT": "0"})
        self.assertEqual(r.returncode, 1)
        s = self.summary(r)
        self.assertIn("NCSHOT 0", s["error"])
        self.assertEqual(self.seq()[-4:], ["remount", "pull media", "trace 256", "remount"])

    def test_selftest_refuses_an_image_that_is_not_a_selftest_build(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_BUILD": "ignore-selftest"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a self-test build", r.stderr)
        self.assertEqual(self.seq(), ["build claude"])       # nothing touched the device
        self.assertTrue(lock_free(self.lock))

    def test_normal_install_refuses_a_selftest_image(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"),
                     env={"STUB_BUILD": "always-selftest"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("is a self-test build", r.stderr)
        self.assertEqual(self.seq(), ["build claude"])

    def test_no_screenshot_is_a_failure_with_traces_saved(self):
        r = self.hil("exchange", "--prompt", "x", "--out", str(self.t / "o"), "--settle", "0",
                     env={"STUB_DAEMON": "noshot"})
        self.assertEqual(r.returncode, 1)
        s = self.summary(r)
        self.assertIn("no screenshot", s["error"])
        self.assertTrue(Path(s["trace_after"]).is_file())
        self.assertEqual(self.seq().count("trace 256"), 2)     # after-trace taken once
        self.assertTrue(lock_free(self.lock))

    def test_trace_ring_above_0a000000_falls_back_to_the_reader(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"), "--settle", "0",
                     env={"STUB_TRACE": "high-ring"})
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        for k in ("trace_before_via", "trace_after_via"):
            self.assertIn("fallback", s[k])
        self.assertTrue(Path(s["trace_before"]).name.startswith("trace-before-fallback"))


class PreflightTests(HilTestBase):
    def test_missing_build_dependency_refuses_before_any_build(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_DEPS": "missing"})
        self.assertEqual(r.returncode, 5)
        self.assertIn("cargo (Rust)", r.stderr)
        self.assertNotIn("ipod_sg_raw,", r.stderr)
        self.assertEqual(self.seq(everything=True), ["helper", "deps --check"])

    def test_missing_python_module_refuses(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"), env={"STUB_PYMOD": "missing"})
        self.assertEqual(r.returncode, 5)
        self.assertIn("pyelftools", r.stderr)
        self.assertEqual(self.seq(), [])

    def test_ipod_sg_raw_alone_is_not_a_missing_dependency(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"), env={"STUB_DEPS": "sgraw-only"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_helper_build_failure_is_a_tool_error_before_the_device(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_RING_BUILD": "fail"})
        self.assertEqual(r.returncode, 5)
        self.assertEqual(self.seq(everything=True), ["helper"])
        self.assertEqual(self.summary(r)["end_state"], "unchanged (no device command ran)")

    def test_deps_is_only_ever_run_with_check(self):
        cfg = hil.Config(self.env)
        with self.assertRaises(hil.Refused):
            hil.start_argv(cfg, ["deps"])
        self.assertEqual(hil.start_argv(cfg, ["deps", "--check"])[1:], ["deps", "--check"])


class LockTests(HilTestBase):
    def test_two_processes_never_overlap(self):
        env = dict(self.env, STUB_SLEEP="0.2")
        ps = [subprocess.Popen([sys.executable, str(HIL), "exchange", "--selftest", "--out",
                                str(self.t / f"p{i}"), "--selftest-wait", "0", "--settle", "0"],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
              for i in range(2)]
        for p in ps:
            p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0)
        spans = {}
        for c in self.calls():
            lo, hi = spans.get(c["session"], (c["t0"], c["t1"]))
            spans[c["session"]] = (min(lo, c["t0"]), max(hi, c["t1"]))
        self.assertEqual(len(spans), 2)
        (a0, a1), (b0, b1) = sorted(spans.values())
        self.assertLessEqual(a1, b0, "two device jobs overlapped")
        self.assertTrue(lock_free(self.lock))

    def test_second_job_fails_cleanly_with_lock_wait(self):
        f = devlock.acquire(self.lock)
        try:
            out = self.t / "o"
            r = self.hil("trace", "--out", str(out), "--lock-wait", "0.3")
        finally:
            f.close()
        self.assertEqual(r.returncode, 75)
        self.assertIn("held by another device job", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual([p.name for p in out.iterdir()], ["commands.log"])   # claimed only

    def test_queued_job_honours_a_halt_written_while_it_waited(self):
        f = devlock.acquire(self.lock)
        try:
            p = self.popen("trace", "--out", str(self.t / "o"))
            time.sleep(1.0)
            Path(self.lock + ".hil-halt").write_text("written by another job\n")
        finally:
            f.close()
        _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 4, err)
        self.assertIn("halted", err)
        self.assertEqual(self.calls(), [])
        self.assertTrue(lock_free(self.lock))

    def test_running_under_devlock_is_refused_not_deadlocked(self):
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, str(TOOLS / "devlock.py"), "--", sys.executable,
                            str(HIL), "trace", "--out", str(self.t / "o")], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("devlock.py", r.stderr)
        self.assertLess(time.monotonic() - t0, 15)
        self.assertEqual(self.calls(), [])

    def test_signal_while_waiting_for_the_lock_ends_the_wait(self):
        f = devlock.acquire(self.lock)
        try:
            p = self.popen("trace", "--out", str(self.t / "o"))
            time.sleep(1.0)
            t0 = time.monotonic()
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=10)
            waited = time.monotonic() - t0
        finally:
            f.close()
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)
        self.assertLess(waited, 3)
        self.assertEqual(self.calls(), [])

    def test_two_jobs_with_one_out_folder_never_share_it(self):
        f = devlock.acquire(self.lock)
        try:
            out = self.t / "same"
            p1 = self.popen("pull", "--out", str(out))
            self.assertTrue(wait_for(lambda: (out / "commands.log").exists()))
            r2 = self.hil("pull", "--out", str(out))
            self.assertEqual(r2.returncode, 2)
            self.assertRegex(r2.stderr, "claimed by another job|already exists")
        finally:
            f.close()
        p1.communicate(timeout=60)
        self.assertEqual(p1.returncode, 0)
        names = sorted(p.name for p in out.iterdir())
        self.assertNotIn("summary-2.json", names)
        self.assertEqual(sum(1 for c in self.calls("start") if c["argv"][0] == "pull"), 1)

    def test_same_blog_slug_in_the_same_second_gets_two_folders(self):
        ps = [self.popen("trace", "--blog", "8-same") for _ in range(2)]
        outs = []
        for p in ps:
            so, se = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, se)
            outs.append(json.loads(so)["out"])
        self.assertNotEqual(outs[0], outs[1])
        for o in outs:
            self.assertEqual(len(list(Path(o).glob("summary*.json"))), 1)

    def test_failure_releases_lock_and_saves_after_trace(self):
        out = self.t / "o"
        r = self.hil("exchange", "--selftest", "--out", str(out), env={"STUB_INSTALL": "fail"})
        self.assertEqual(r.returncode, 1)
        s = self.summary(r)
        self.assertFalse(s["ok"])
        self.assertIn("install", s["error"])
        self.assertTrue(Path(s["trace_after"]).is_file())
        self.assertEqual(self.seq(), ["build claude", "trace 256", "install claude --launch",
                                      "probe", "trace 256", "remount"])
        self.assertTrue(lock_free(self.lock))
        self.assertFalse(self.state()["app_open"])            # never armed: recorded closed

    def test_exception_in_job_releases_lock_and_saves_after_trace(self):
        # A plain Python error (not a step failure) inside the job body.
        out = self.t / "o"
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(hil.Session, "wait_launch", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()) as so, \
                contextlib.redirect_stderr(io.StringIO()):
            rc = hil.main(["exchange", "--selftest", "--out", str(out)])
        self.assertEqual(rc, 1)
        s = json.loads(so.getvalue())
        self.assertIn("RuntimeError: boom", s["error"])
        self.assertTrue(Path(s["trace_after"]).is_file())
        # The job had opened the app, so cleanup closed it (and pulled) first.
        self.assertEqual(self.seq()[-4:], ["remount", "pull media", "trace 256", "remount"])
        self.assertTrue(lock_free(self.lock))
        self.assertFalse(self.state()["app_open"])

    def test_ctrl_c_stops_the_step_and_releases_the_lock(self):
        out = self.t / "o"
        p = self.popen("exchange", "--selftest", "--out", str(out),
                       env={"STUB_INSTALL": "slow-launch", "STUB_SLOW": "30"})
        started = self.stub / "started.jsonl"
        self.assertTrue(wait_for(lambda: started.exists() and '"install"' in started.read_text()))
        pid = [json.loads(x)["pid"] for x in started.read_text().splitlines()
               if json.loads(x)["argv"][0] == "install"][0]
        time.sleep(0.3)
        p.send_signal(signal.SIGINT)
        so, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 128 + signal.SIGINT)
        self.assertFalse(alive(pid), "the install step was left running")
        s = json.loads(so)
        self.assertTrue(Path(s["trace_after"]).is_file())
        self.assertTrue(lock_free(self.lock))
        # "App open" was recorded before the install, so cleanup closed it.
        self.assertEqual(self.seq()[-3:], ["remount", "trace 256", "remount"])
        self.assertFalse(self.state()["app_open"])

    def test_ctrl_c_with_the_app_open_closes_it_without_pulling(self):
        out = self.t / "o"
        p = self.popen("exchange", "--prompt", "x", "--out", str(out), env={"STUB_DAEMON": "hang"})
        started = self.stub / "started.jsonl"
        self.assertTrue(wait_for(lambda: started.exists() and '"daemon"' in started.read_text()))
        time.sleep(0.3)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)
        self.assertEqual(self.seq()[-3:], ["remount", "trace 256", "remount"])
        self.assertNotIn("pull media", self.seq())
        self.assertFalse(self.state()["app_open"])
        self.assertTrue(lock_free(self.lock))


class LaunchWindowTests(HilTestBase):
    """Every way out of `./start install --launch` ends with the app closed
    and recorded closed, or recorded open."""

    def test_sigkill_during_install_leaves_the_app_recorded_open(self):
        p = self.popen("install", "claude", "--launch", "--out", str(self.t / "o"),
                       env={"STUB_INSTALL": "slow-launch", "STUB_SLOW": "1.5"})
        started = self.stub / "started.jsonl"
        self.assertTrue(wait_for(lambda: started.exists() and '"install"' in started.read_text()))
        self.assertTrue(self.state()["app_open"])              # written before the install
        self.assertEqual(self.state()["pending"], "install --launch")
        p.kill()
        p.communicate(timeout=10)
        # The install child finishes on its own and launches the app.
        self.assertTrue(wait_for(lambda: self.dev().get("app_open"), timeout=15))
        self.assertTrue(wait_for(lambda: lock_free(self.lock), timeout=15))
        n = len(self.calls())
        r = self.hil("pull", "--out", str(self.t / "p"))          # would close the app
        self.assertEqual(r.returncode, 2)
        r = self.hil("trace", "--out", str(self.t / "t"))         # ejected read, app untouched
        self.assertEqual(r.returncode, 0, r.stderr)
        # helper pre-build (refused pull), helper pre-build + ejected read (trace)
        self.assertEqual([c["kind"] for c in self.calls()[n:]], ["ring", "ring", "ring"])
        self.assertTrue(self.dev()["app_open"])
        r = self.hil("close", "--out", str(self.t / "c"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.state()["app_open"])

    def test_install_failing_after_arming_closes_the_app(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "fail-after-arm"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.seq()[-4:], ["probe", "remount", "trace 256", "remount"])
        self.assertFalse(self.state()["app_open"])
        self.assertFalse(self.dev()["app_open"])

    def test_install_failing_before_arming_records_closed(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "fail"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.state()["closed_by"], "install failed before arming the launch")
        self.assertNotIn("remount", self.seq()[:-1])           # only the end-state remount

    def test_install_timeout_on_a_healthy_device_closes_the_app(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "slow-launch", "STUB_SLOW": "30",
                          "NANOCLAUDE_HIL_TIMEOUTS": "install=0.5,probe_gap=0"})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("reboot", self.seq())
        self.assertEqual(self.seq()[-3:], ["remount", "trace 256", "remount"])
        self.assertFalse(self.state()["app_open"])

    def test_image_changed_during_install_closes_the_app(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"), "--settle", "0",
                     env={"STUB_INSTALL": "rewrite-image"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("changed during install", self.summary(r)["error"])
        self.assertEqual(self.seq()[-4:], ["remount", "pull media", "trace 256", "remount"])
        self.assertFalse(self.state()["app_open"])
        self.assertFalse(self.dev()["app_open"])

    def test_launch_never_seen_closes_the_app(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"),
                     env={"STUB_NOLAUNCH": "1", "NANOCLAUDE_HIL_TIMEOUTS": "launch=0.5,probe_gap=0"})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("reboot", self.seq())
        self.assertFalse(self.state()["app_open"])
        self.assertFalse(self.dev()["app_open"])

    def test_successful_install_launch_stays_recorded_open(self):
        r = self.hil("install", "claude", "--launch", "--out", str(self.t / "o"))
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.state()
        self.assertTrue(st["app_open"])
        self.assertNotIn("pending", st)
        self.assertIn("ejected, app claude open", self.summary(r)["end_state"])
        self.assertNotIn("remount", self.seq())


class FailureHandlingTests(HilTestBase):
    def test_hang_runs_one_reboot_then_stops(self):
        out = self.t / "o"
        r = self.hil("exchange", "--selftest", "--out", str(out),
                     env={"STUB_INSTALL": "hang",
                          "NANOCLAUDE_HIL_TIMEOUTS": "install=1,probe_gap=0"})
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("Ran ./start reboot once", r.stderr)
        seq = self.seq()
        self.assertEqual(seq.count("reboot"), 1)
        self.assertEqual(seq.count("install claude --launch"), 1)
        # Ejected probes x3, close the (recorded) app, peek x3: both paths silent.
        self.assertEqual(seq[3:], ["probe"] * 3 + ["remount"] + ["peek 0x86c9b84"] * 3 +
                         ["reboot", "probe", "trace 256"])
        s = self.summary(r)
        self.assertTrue(s["rebooted"])
        self.assertTrue(s["responsive_after_reboot"])
        self.assertFalse(os.path.exists(self.lock + ".hil-halt"))
        self.assertTrue(os.path.exists(self.lock + ".hil-rebooted"))
        self.assertTrue(lock_free(self.lock))

    def test_second_hang_does_not_reboot_again(self):
        env = {"STUB_INSTALL": "hang", "NANOCLAUDE_HIL_TIMEOUTS": "install=1,probe_gap=0"}
        r = self.hil("install", "notes", "--out", str(self.t / "a"), env=env)
        self.assertEqual(r.returncode, 3)
        r = self.hil("install", "notes", "--out", str(self.t / "b"), env=env)
        self.assertEqual(r.returncode, 3)
        self.assertIn("Not rebooting", r.stderr)
        self.assertEqual(self.started_count("reboot"), 1)
        self.assertTrue(os.path.exists(self.lock + ".hil-halt"))

    def test_unrecovered_hang_halts_device_work(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "hang", "STUB_REBOOT": "dead",
                          "NANOCLAUDE_HIL_TIMEOUTS": "install=1,probe_gap=0"})
        self.assertEqual(r.returncode, 3)
        self.assertIn("needs-human", r.stderr)
        self.assertEqual(self.seq().count("reboot"), 1)
        self.assertEqual(self.seq()[-1], "peek 0x86c9b84")   # no after-trace on a dead device
        self.assertTrue(os.path.exists(self.lock + ".hil-halt"))
        n = len(self.calls())
        r = self.hil("trace", "--out", str(self.t / "later"))
        self.assertEqual(r.returncode, 4)
        self.assertIn("halted", r.stderr)
        self.assertEqual(len(self.calls()), n)
        self.assertTrue(lock_free(self.lock))

    def test_failed_reboot_does_not_record_the_app_closed(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "hang", "STUB_REBOOT": "fail",
                          "NANOCLAUDE_HIL_TIMEOUTS": "install=1,probe_gap=0"})
        self.assertEqual(r.returncode, 3)
        self.assertTrue(self.state()["app_open"])             # unknown counts as open

    def test_healthy_device_with_a_tool_failing_helper_is_not_rebooted(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_RING": "tool",
                          "NANOCLAUDE_HIL_TIMEOUTS": "launch=0.5,probe_gap=0"})
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertNotIn("reboot", self.seq())
        self.assertFalse(os.path.exists(self.lock + ".hil-rebooted"))
        self.assertFalse(self.state()["app_open"])
        self.assertEqual(self.seq()[-4:], ["remount", "pull media", "trace 256", "remount"])

    def test_healthy_device_with_a_silent_helper_is_not_rebooted(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_RING": "silent",
                          "NANOCLAUDE_HIL_TIMEOUTS": "launch=0.5,probe_gap=0"})
        self.assertEqual(r.returncode, 1, r.stderr)
        seq = self.seq()
        self.assertNotIn("reboot", seq)
        # Probes retried, then the app closed and ./start peek asked independently.
        self.assertEqual(seq.count("probe"), 3)
        self.assertEqual(seq[seq.index("probe") + 3:seq.index("probe") + 5],
                         ["remount", "peek 0x86c9b84"])
        self.assertFalse(self.state()["app_open"])

    def test_tool_failure_and_silent_peek_is_inconclusive_without_reboot(self):
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "o"),
                     env={"STUB_RING": "tool", "STUB_INSTALL": "hang",
                          "NANOCLAUDE_HIL_TIMEOUTS": "install=1,probe_gap=0"})
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertNotIn("reboot", self.seq())
        self.assertTrue(os.path.exists(self.lock + ".hil-halt"))

    def test_install_io_error_runs_fsck_and_retries_once(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "eio-once"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.seq(), ["build notes", "trace 256", "install notes", "fsck",
                                      "install notes", "trace 256", "remount"])

    def test_install_io_error_twice_fails_after_one_retry(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"),
                     env={"STUB_INSTALL": "eio-always"})
        self.assertEqual(r.returncode, 1)
        seq = self.seq()
        self.assertEqual(seq.count("install notes"), 2)
        self.assertEqual(seq.count("fsck"), 1)
        self.assertNotIn("reboot", seq)                       # it answered the probe
        self.assertEqual(seq[-2:], ["trace 256", "remount"])

    def test_other_install_errors_do_not_run_fsck(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"), env={"STUB_INSTALL": "fail"})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("fsck", self.seq())

    def test_hang_during_cleanup_reboots_once_and_exits_3(self):
        r = self.hil("exchange", "--prompt", "x", "--out", str(self.t / "o"), "--settle", "0",
                     env={"STUB_DAEMON": "fail", "STUB_REMOUNT": "hang",
                          "NANOCLAUDE_HIL_TIMEOUTS": "remount=1,probe_gap=0"})
        self.assertEqual(r.returncode, 3, r.stderr)
        seq = self.seq()
        self.assertEqual(seq.count("reboot"), 1)
        self.assertEqual(seq[-2:], ["probe", "trace 256"])
        s = self.summary(r)
        self.assertIn("job: daemon", s["cleanup_problems"][0])
        self.assertFalse(self.state()["app_open"])
        self.assertTrue(lock_free(self.lock))

    def test_failed_after_trace_fails_an_otherwise_good_job(self):
        r = self.hil("install", "notes", "--out", str(self.t / "o"),
                     env={"STUB_TRACE": "fail-2nd"})
        self.assertEqual(r.returncode, 1)
        s = self.summary(r)
        self.assertFalse(s["ok"])
        self.assertTrue(any("after-trace" in p for p in s["cleanup_problems"]))
        self.assertTrue(lock_free(self.lock))


class StateTests(HilTestBase):
    def launch(self):
        r = self.hil("install", "claude", "--launch", "--transport", "usb", "--out",
                     str(self.t / "inst"))
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        self.assertEqual(s["trace_after_via"], "ejected read (hil.py _ring, nclink_sg)")
        self.assertTrue(self.state()["app_open"])
        return s

    def test_trace_while_app_open_reads_ejected_and_keeps_the_app(self):
        self.launch()
        n = len(self.calls())
        r = self.hil("trace", "--out", str(self.t / "t"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["kind"] for c in self.calls()[n:]], ["ring", "ring"])  # build, read
        self.assertTrue(self.dev()["app_open"])
        self.assertTrue(self.state()["app_open"])

    def test_pull_refuses_while_app_open_unless_close_app(self):
        self.launch()
        n = len(self.calls())
        r = self.hil("pull", "--out", str(self.t / "p1"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("--close-app", r.stderr)
        self.assertEqual([c["kind"] for c in self.calls()[n:]], ["ring"])        # helper only
        r = self.hil("pull", "--close-app", "--out", str(self.t / "p2"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.seq()[-5:], ["ring", "remount", "pull media", "trace 256",
                                           "remount"])
        self.assertFalse(self.state()["app_open"])

    def test_unparseable_state_file_counts_as_app_open(self):
        Path(self.lock + ".hil-state").write_text("{not json")
        r = self.hil("pull", "--out", str(self.t / "p"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("--close-app", r.stderr)
        self.assertEqual(self.seq(), [])

    def test_hardlinked_state_file_counts_as_app_open(self):
        other = self.t / "other-state"
        other.write_text(json.dumps({"app_open": False}))
        os.link(other, self.lock + ".hil-state")
        self.assertTrue(hil.read_state(hil.Config(self.env))["app_open"])

    def test_connected_mode_guard_in_session_start(self):
        s = hil.Session(hil.Config(self.env), "t", self.t / "g")
        s.state = {"app_open": True, "app": "claude"}
        for cmd in ("trace", "peek", "pull", "install", "fsck", "eject"):
            with self.subTest(cmd=cmd):
                with self.assertRaises(hil.Refused):
                    s.start("x", [cmd, "media", "--out", str(self.t / "m")] if cmd == "pull"
                            else [cmd], "")
        self.assertEqual(self.calls(), [])

    def test_inject_and_screenshot_run_with_ejected_traces(self):
        self.launch()
        n = len(self.calls())
        r = self.hil("inject", "hello", "--out", str(self.t / "i"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["kind"] for c in self.calls()[n:]], ["ring", "ring", "daemon", "ring"])
        self.assertNotIn("--screenshot", self.calls("daemon")[-1]["argv"])
        r = self.hil("screenshot", "--out", str(self.t / "s"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--screenshot", self.calls("daemon")[-1]["argv"])
        self.assertTrue(self.dev()["app_open"])
        r = self.hil("close", "--out", str(self.t / "c"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.seq()[-4:], ["ring", "remount", "trace 256", "remount"])

    def test_inject_refused_when_no_app_open(self):
        r = self.hil("inject", "hello", "--out", str(self.t / "i"))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.seq(), [])

    def test_claude_build_options_are_always_explicit(self):
        r = self.hil("install", "claude", "--out", str(self.t / "o"))
        self.assertEqual(r.returncode, 0, r.stderr)
        for c in [c for c in self.calls("start") if c["argv"][0] in ("build", "install")]:
            self.assertEqual((c["NC_SELFTEST"], c["NC_TRANSPORT"]), ("0", "echo"))
        r = self.hil("install", "claude", "--selftest", "--transport", "usb",
                     "--out", str(self.t / "o2"))
        self.assertEqual(r.returncode, 2)

    def test_exchange_refuses_when_another_app_is_open(self):
        self.launch()
        n = len(self.calls())
        r = self.hil("exchange", "--selftest", "--out", str(self.t / "e"))
        self.assertEqual(r.returncode, 2)
        self.assertEqual([c["argv"][0] for c in self.calls()[n:] if c["kind"] == "start"],
                         ["deps", "build"])
        self.assertTrue(self.dev()["app_open"])          # left alone

    def test_status_needs_no_device(self):
        r = self.hil("status")
        self.assertEqual(r.returncode, 0)
        s = json.loads(r.stdout)
        self.assertEqual(s["lock"], self.lock)
        self.assertIn("reboot_marker", s)
        self.assertEqual(self.calls(), [])


class FlagFileTests(HilTestBase):
    def test_symlinked_halt_file_halts_and_is_never_written_through(self):
        victim = self.t / "victim"
        victim.write_text("keep\n")
        os.symlink(victim, self.lock + ".hil-halt")
        r = self.hil("trace", "--out", str(self.t / "o"))
        self.assertEqual(r.returncode, 4)
        hil.write_flag(self.lock + ".hil-halt", "more")
        self.assertEqual(victim.read_text(), "keep\n")

    def test_index_failure_never_loses_the_summary(self):
        self.blog.mkdir()
        os.symlink(self.t / "elsewhere.md", self.blog / "INDEX.md")
        r = self.hil("trace", "--blog", "8-idx")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        self.assertIn("record_problem", s)
        self.assertFalse((self.t / "elsewhere.md").exists())


class PathRuleTests(HilTestBase):
    def test_firmware_app_and_path_arguments_are_refused(self):
        os.symlink(ROOT / "firmware", self.apps / "evil")
        for args in (["install", "firmware"], ["install", "../firmware"],
                     ["install", "firmware/x"], ["install", "evil"],
                     ["trace", "--out", str(ROOT / "firmware" / "hil-test-not-created")],
                     ["pull", "--out", "firmware/hil-test-not-created"]):
            with self.subTest(args=args):
                r = self.hil(*args, *([] if "--out" in args else ["--out", str(self.t / "o")]))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("firmware", r.stderr)
        self.assertFalse((ROOT / "firmware" / "hil-test-not-created").exists())
        self.assertEqual(self.calls(), [])

    def test_start_argv_never_builds_firmware(self):
        cfg = hil.Config(self.env)
        self.assertNotIn("firmware", hil.START_COMMANDS)
        for args in (["firmware", "build"], ["build", "firmware"],
                     ["install", str(ROOT / "firmware" / "x")], ["trace", "../firmware"]):
            with self.subTest(args=args):
                with self.assertRaises(hil.Refused):
                    hil.start_argv(cfg, args)
        self.assertEqual(hil.start_argv(cfg, ["trace", "256"])[1:], ["trace", "256"])

    def test_pull_always_passes_out_and_never_desktop(self):
        cfg = hil.Config(self.env)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            with self.assertRaises(hil.Refused):
                hil.start_argv(cfg, ["pull", "media"])
            with self.assertRaises(hil.Refused):
                hil.start_argv(cfg, ["pull", "media", "--out"])
            with self.assertRaises(hil.Refused):
                hil.start_argv(cfg, ["pull", "media", "--out", str(self.home / "Desktop" / "x")])
        r = self.hil("pull", "--out", str(self.home / "Desktop" / "x"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("Desktop", r.stderr)
        r = self.hil("pull", "--out", str(self.t / "p"))
        self.assertEqual(r.returncode, 0, r.stderr)
        pull = [c for c in self.calls("start") if c["argv"][0] == "pull"]
        self.assertEqual(pull[0]["argv"], ["pull", "media", "--out", str(self.t / "p" / "media")])

    def test_out_dir_is_never_reused(self):
        out = self.t / "used"
        out.mkdir()
        (out / "keep.txt").write_text("keep")
        r = self.hil("trace", "--out", str(out))
        self.assertEqual(r.returncode, 2)
        self.assertEqual((out / "keep.txt").read_text(), "keep")
        self.assertEqual(self.calls(), [])

    def test_existing_empty_out_dir_is_accepted(self):
        out = self.t / "empty"
        out.mkdir()
        r = self.hil("trace", "--out", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_blog_folder_and_index_are_append_only(self):
        self.blog.mkdir()
        (self.blog / "INDEX.md").write_text("# Capture index\n\n| a | b | c | d |\n| old row |\n")
        r = self.hil("exchange", "--selftest", "--blog", "8-hil-test", "--selftest-wait", "0",
                     "--settle", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.summary(r)
        out = Path(s["out"])
        self.assertEqual(out.parent, self.blog / "device")
        self.assertRegex(out.name, r"^\d{8}T\d{6}Z-8-hil-test$")
        index = (self.blog / "INDEX.md").read_text()
        self.assertTrue(index.startswith("# Capture index\n\n| a | b | c | d |\n| old row |\n"))
        rows = index.splitlines()[4:]
        self.assertTrue(all(row.startswith("| ") and "| #8 |" in row for row in rows))
        for name in ("trace-before.txt", "trace-after.txt", "summary.json", "commands.log",
                     "media/screenshots/screenshot0.png"):
            self.assertIn(f"blog-media/device/{out.name}/{name} |", index)
        r = self.hil("trace", "--blog", "BAD slug")
        self.assertEqual(r.returncode, 2)


class RingReaderTests(unittest.TestCase):
    """The real ejected-path reader (`hil.py _ring`) against the in-memory
    fake iPod of tools/test_nclink_bench.py. Reads only."""

    def run_ring(self, *args):
        import test_nclink_bench as tnb
        tr = tnb.make_device(extra=[("AUTOLN", 0x1B, 7), ("LAUNCH", 7, 1)])
        tr.write = mock.Mock(side_effect=AssertionError("the ring reader wrote"))
        tr.close = lambda: None
        with tempfile.TemporaryDirectory() as td:
            lock = os.path.join(td, "l")
            with mock.patch.dict(os.environ, {"NANOAPPS_DEVICE_LOCK": lock}):
                f = devlock.acquire(lock)
                try:
                    with mock.patch("nclink_bench.HelperTransport", return_value=tr), \
                            contextlib.redirect_stdout(io.StringIO()) as so:
                        rc = hil.main(["_ring", "--lock-fd", str(f.fileno()), *args])
                finally:
                    f.close()
        return rc, so.getvalue()

    def test_ring_output_parses_like_start_trace(self):
        rc, text = self.run_ring()
        self.assertEqual(rc, 0)
        count, entries = hil.parse_trace(text)
        self.assertEqual(count, 4)
        self.assertEqual([t for t, _, _ in entries], ["BOOTLIVE", "NCLK", "AUTOLN", "LAUNCH"])

    def test_probe(self):
        rc, text = self.run_ring("--probe")
        self.assertEqual(rc, 0)
        self.assertIn("boot report OK", text)

    def test_helper_that_does_not_start_is_a_tool_error(self):
        import nclink_bench as nb
        with tempfile.TemporaryDirectory() as td:
            lock = os.path.join(td, "l")
            with mock.patch.dict(os.environ, {"NANOAPPS_DEVICE_LOCK": lock}):
                f = devlock.acquire(lock)
                try:
                    with mock.patch("nclink_bench.HelperTransport",
                                    side_effect=nb.LinkError("nclink_sg did not open the iPod")), \
                            contextlib.redirect_stderr(io.StringIO()):
                        rc = hil.main(["_ring", "--lock-fd", str(f.fileno()), "--probe"])
                finally:
                    f.close()
        self.assertEqual(rc, hil.EXIT_TOOL)

    def test_helper_build_failure_is_a_tool_error(self):
        with mock.patch("nclink_bench.HelperTransport.build",
                        side_effect=subprocess.CalledProcessError(1, "xcrun")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(hil.main(["_ring", "--build"]), hil.EXIT_TOOL)

    def test_read_failure_is_a_silent_device_not_a_tool_error(self):
        import nclink_bench as nb
        tr = mock.Mock()
        tr.read.side_effect = nb.LinkError("read 0x86c9a00: ERR scsi")
        with tempfile.TemporaryDirectory() as td:
            lock = os.path.join(td, "l")
            with mock.patch.dict(os.environ, {"NANOAPPS_DEVICE_LOCK": lock}):
                f = devlock.acquire(lock)
                try:
                    with mock.patch("nclink_bench.HelperTransport", return_value=tr), \
                            contextlib.redirect_stderr(io.StringIO()):
                        rc = hil.main(["_ring", "--lock-fd", str(f.fileno()), "--probe"])
                finally:
                    f.close()
        self.assertEqual(rc, 1)

    def test_refuses_a_descriptor_that_is_not_the_lock(self):
        with tempfile.TemporaryDirectory() as td:
            other = open(os.path.join(td, "other"), "w")
            with mock.patch.dict(os.environ, {"NANOAPPS_DEVICE_LOCK": os.path.join(td, "l")}):
                devlock.acquire(os.path.join(td, "l")).close()
                with contextlib.redirect_stderr(io.StringIO()):
                    rc = hil.main(["_ring", "--lock-fd", str(other.fileno())])
            other.close()
        self.assertEqual(rc, 2)


class ParsingTests(unittest.TestCase):
    def test_parse_trace_and_new_entries(self):
        text = ("    -> building tools/macos/ipod_sg_raw\n"
                "HBTR idx=5 count=261  (last 3 of 256, oldest first)\n"
                "APPCAT   0x00000031 0x0000a7b8\nAUTOLN   0x0000001b 0x18976b03\n"
                "LAUNCH   0x18976b03 0x00000001\n")
        count, entries = hil.parse_trace(text)
        self.assertEqual(count, 261)
        self.assertEqual(entries[-1], ("LAUNCH", 0x18976B03, 1))
        self.assertEqual([t for t, _, _ in hil.entries_since(count, entries, 259)],
                         ["AUTOLN", "LAUNCH"])
        self.assertEqual(len(hil.entries_since(3, entries, 259)), 3)    # ring restarted
        self.assertEqual(hil.parse_trace("garbage"), (None, []))

    def test_boot_magic_in_peek(self):
        good = ("086c9b84  " + " ".join(["00"] * 16) + "  ................\n"
                "086c9b94  " + " ".join(["00"] * 16) + "\n"
                "086c9ba4  " + " ".join(["00"] * 12 + ["52", "54", "50", "32"]) + "  ....RTP2\n")
        self.assertTrue(hil.boot_magic_in_peek(good))
        self.assertFalse(hil.boot_magic_in_peek(good.replace("52 54 50 32", "00 00 00 00")))


if __name__ == "__main__":
    unittest.main()
