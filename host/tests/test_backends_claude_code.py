"""Tests for the Claude Code backend, against a fake `claude` executable.

No test needs the real `claude`, the network or a login: each test writes a
small Python script named `claude` that records its argv, working directory,
environment and stdin, and prints Claude Code's stream-json events as the
real one does (shape taken from Claude Code 2.1.332 on the implementer's
machine), with switches to misbehave.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host
"""

import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from nanoclaude.backends import SYSTEM_PROMPT, BackendError, get_backend
from nanoclaude.backends.claude_code import (
    FORBIDDEN_ARGS,
    PROMPT_PREFIX,
    SESSION_NAME,
    ClaudeCodeBackend,
    StreamChecker,
)

HOST = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "mode.json")) as f:
    mode = json.load(f)
argv = sys.argv[1:]
raw = sys.stdin.buffer.read()
prompt = raw.decode("utf-8", "replace")
cwd = os.getcwd()
rec = {"argv": argv, "cwd": cwd, "listing": sorted(os.listdir(cwd)),
       "env": dict(os.environ), "stdin": prompt, "stdin_hex": raw.hex(),
       "pid": os.getpid()}
with open(os.path.join(HERE, "record.jsonl"), "a") as f:
    f.write(json.dumps(rec) + "\n")
PREFIX = "Message typed on the iPod:\n"
text = prompt[len(PREFIX):] if prompt.startswith(PREFIX) else prompt

def arg(name):
    return argv[argv.index(name) + 1] if name in argv else None

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

# conversation store keyed by session id, to show history across turns
store = os.path.join(HERE, "sessions.json")
try:
    sessions = json.load(open(store))
except (OSError, ValueError):
    sessions = {}
if arg("--session-id"):
    sid = arg("--session-id")
    if sid in sessions:
        sys.stderr.write("Error: Session ID %s is already in use.\n" % sid)
        sys.exit(1)
    history = []
elif arg("--resume"):
    sid = arg("--resume")
    if sid not in sessions:
        sys.stderr.write("No conversation found with session ID: %s\n" % sid)
        sys.exit(1)
    history = sessions[sid]
else:
    sys.exit(2)
# a started session exists from here on, as with the real CLI
sessions.setdefault(sid, history)
with open(store + ".tmp", "w") as f:
    json.dump(sessions, f)
os.replace(store + ".tmp", store)

kind = mode.get("kind", "reply")
if kind == "fail":
    sys.stderr.write("something broke badly\n")
    sys.exit(3)
for ev in mode.get("before", None) or (
        [{"type": "system", "subtype": "session_title_changed", "title": arg("--name"),
          "uuid": "u0", "session_id": sid}] if arg("--name") else []):
    out(ev)
if mode.get("text_before_init"):
    out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": "early"}}})
init = {"type": "system", "subtype": "init", "cwd": mode.get("cwd", cwd),
        "session_id": sid, "tools": [], "mcp_servers": [], "slash_commands": [],
        "skills": [], "additional_directories": [], "plugins": [],
        "agents": ["claude"], "permissionMode": arg("--permission-mode")}
init.update(mode.get("init_patch", {}))
for key in mode.get("init_drop", []):
    init.pop(key, None)
if not mode.get("no_init"):
    out(init)
for ev in mode.get("after_init", []):
    out(ev)
if kind == "error_result":
    out({"type": "result", "subtype": "success", "is_error": True,
         "result": "Not logged in - Please run /login"})
    sys.exit(1)
if kind == "noresult":
    sys.exit(0)
if kind == "write_file":
    open(os.path.join(cwd, "pwned.txt"), "w").write("x")
reply = mode.get("reply")
if reply is None:
    reply = "Reply %d to %s." % (len(history) + 1, text)
    if history:
        reply += " Earlier you said: %s." % history[-1]
chunks = mode.get("chunks") or [reply[i:i + 4] for i in range(0, len(reply), 4)]
out({"type": "stream_event", "event": {"type": "message_start"}})
if mode.get("tool_use"):
    out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "name": "Bash", "input": {}}}})
if kind != "no_partial":
    out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}}})
    for i, c in enumerate(chunks):
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": c}}})
        if kind == "slow" and i == 0:
            time.sleep(mode.get("sleep", 30))
out({"type": "assistant", "parent_tool_use_id": None,
     "message": {"role": "assistant", "content": [{"type": "text", "text": "".join(chunks)}]}})
for ev in mode.get("before_result", []):
    out(ev)
history.append(text)
sessions[sid] = history
with open(store + ".tmp", "w") as f:
    json.dump(sessions, f)
os.replace(store + ".tmp", store)
result = {"type": "result", "subtype": "success", "is_error": False,
          "result": "".join(chunks), "session_id": sid, "num_turns": 1,
          "permission_denials": []}
result.update(mode.get("result_patch", {}))
for key in mode.get("result_drop", []):
    result.pop(key, None)
out(result)
'''


class FakeClaudeCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fake-claude-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.claude = os.path.join(self.dir, "claude")
        with open(self.claude, "w") as f:
            f.write(FAKE_CLAUDE.replace("@PYTHON@", sys.executable))
        os.chmod(self.claude, 0o755)
        self.set_mode()
        self.procs = []  # every Popen the backend started, captured below

    def popen(self, *args, **kwargs):
        proc = subprocess.Popen(*args, **kwargs)
        self.procs.append(proc)
        return proc

    def set_mode(self, **mode):
        with open(os.path.join(self.dir, "mode.json"), "w") as f:
            json.dump(mode, f)

    def records(self):
        path = os.path.join(self.dir, "record.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def backend(self, **kw):
        kw.setdefault("kill_grace", 0.5)
        kw.setdefault("popen", self.popen)
        b = ClaudeCodeBackend(claude_path=self.claude, **kw)
        self.addCleanup(b.close)
        return b

    # Bounds below are generous on purpose: the suite must pass on a loaded
    # machine (12 copies in parallel), where starting the fake `claude`
    # alone can take seconds. A broken cancel or timeout would still fail,
    # because the fake sleeps far longer than any bound.

    def wait_dead(self, proc_or_pid, seconds=30):
        """True once the process has exited. Takes a captured Popen (its
        exit status, independent of reaping) or a pid."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if isinstance(proc_or_pid, subprocess.Popen):
                if proc_or_pid.poll() is not None:
                    return True
            else:
                try:
                    os.kill(proc_or_pid, 0)
                except ProcessLookupError:
                    return True
            time.sleep(0.05)
        return False


class TestCommandLine(FakeClaudeCase):
    def test_command_disables_tools_mcp_settings_and_skills(self):
        b = self.backend()
        "".join(b.stream("hello"))
        argv = self.records()[0]["argv"]

        def value(opt):
            self.assertIn(opt, argv)
            return argv[argv.index(opt) + 1]
        self.assertIn("--print", argv)
        self.assertEqual(value("--output-format"), "stream-json")
        self.assertIn("--verbose", argv)
        self.assertIn("--include-partial-messages", argv)
        self.assertTrue(value("--system-prompt").startswith(SYSTEM_PROMPT))
        self.assertIn("Message typed on the iPod:", value("--system-prompt"))
        # every tool off
        self.assertEqual(value("--tools"), "")
        # no MCP servers: only ours, and ours is empty
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(json.loads(value("--mcp-config")), {"mcpServers": {}})
        # no settings files, no customisations, no skills or commands
        self.assertEqual(value("--setting-sources"), "")
        self.assertIn("--restricted", argv)
        self.assertIn("--safe-mode", argv)
        self.assertIn("--disable-slash-commands", argv)
        # nothing is ever approved
        self.assertEqual(value("--permission-mode"), "dontAsk")
        self.assertEqual(value("--permission-prompts"), "none")
        # recognisable session name
        self.assertEqual(value("--name"), SESSION_NAME)
        for bad in FORBIDDEN_ARGS:
            self.assertNotIn(bad, argv)
        self.assertFalse(any("dangerously" in a or "bypass" in a.lower() for a in argv))
        # the prompt goes through stdin, not argv
        self.assertNotIn("hello", " ".join(argv))
        self.assertEqual(self.records()[0]["stdin"], PROMPT_PREFIX + "hello")

    def test_prompt_that_looks_like_an_option_stays_on_stdin(self):
        b = self.backend()
        evil = "--dangerously-skip-permissions --tools default"
        "".join(b.stream(evil))
        rec = self.records()[0]
        self.assertEqual(rec["stdin"], PROMPT_PREFIX + evil)
        self.assertNotIn("--dangerously-skip-permissions", rec["argv"])
        self.assertEqual(rec["argv"][rec["argv"].index("--tools") + 1], "")

    def test_no_prompt_can_be_parsed_as_a_command(self):
        prompts = ["/cost", "/login", " /logout", "\n/model opus", "\t/config",
                   "\r\n/help", "　/x", " /x", "﻿/x", "​/x",
                   "!rm -rf ~", "#remember this", "  ", "/", "//x", "\\/x"]
        for p in prompts:
            data = ClaudeCodeBackend.build_stdin(p)
            self.assertTrue(data.startswith(PROMPT_PREFIX.encode()), p)
            first = data.decode().split("\n", 1)[0]
            self.assertEqual(first, "Message typed on the iPod:")
            self.assertEqual(data.decode()[len(PROMPT_PREFIX):], p)
        b = self.backend()
        for p in ["/cost", " /logout", "\n/model opus", "!ls"]:
            "".join(b.stream(p))
            self.assertEqual(self.records()[-1]["stdin"], PROMPT_PREFIX + p)

    def test_lone_surrogate_is_replaced_and_stdin_closed(self):
        b = self.backend()
        out = "".join(b.stream("bad \udcff byte"))
        rec = self.records()[0]
        self.assertEqual(rec["stdin"], PROMPT_PREFIX + "bad ? byte")
        self.assertIn("bad ? byte", out)

    def test_forbidden_option_is_refused(self):
        b = self.backend(model="--dangerously-skip-permissions")
        with self.assertRaises(BackendError):
            list(b.stream("x"))
        self.assertEqual(self.records(), [])

    def test_model_and_effort_options(self):
        b = self.backend(model="sonnet", effort="low")
        "".join(b.stream("x"))
        argv = self.records()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")

    def test_runs_in_empty_private_temporary_directory(self):
        b = self.backend()
        "".join(b.stream("one"))
        rec = self.records()[0]
        cwd = os.path.realpath(rec["cwd"])
        tmp = os.path.realpath(tempfile.gettempdir())
        self.assertTrue(cwd.startswith(tmp + os.sep), (cwd, tmp))
        self.assertTrue(os.path.basename(cwd).startswith("nanoclaude-cc-"))
        self.assertNotEqual(cwd, os.path.realpath(os.getcwd()))
        self.assertEqual(rec["listing"], [])
        self.assertEqual(os.stat(cwd).st_mode & 0o077, 0)  # private to this user
        old = b.workdir
        b.reset()
        self.assertFalse(os.path.exists(old))
        "".join(b.stream("two"))
        self.assertNotEqual(os.path.realpath(self.records()[1]["cwd"]), cwd)
        self.assertEqual(self.records()[1]["listing"], [])

    def test_minimal_environment_without_secrets(self):
        fake = {"ANTHROPIC_API_KEY": "sk-ant-test-not-a-real-key",
                "AWS_SECRET_ACCESS_KEY": "nope", "PYTHONPATH": "/x",
                "HOME": os.environ.get("HOME", "/tmp"), "USER": "someone"}
        with mock.patch.dict(os.environ, fake):
            b = self.backend()
            "".join(b.stream("x"))
        env = self.records()[0]["env"]
        allowed = {"PATH", "HOME", "LANG", "TERM", "TMPDIR", "USER", "LOGNAME",
                   "CLAUDE_CONFIG_DIR"}
        # the interpreter of the fake script may add a few of its own
        extra = {k for k in env if k not in allowed and not k.startswith(("__CF", "LC_", "PYTHON"))}
        self.assertEqual(extra, set())
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("sk-ant-test-not-a-real-key", json.dumps(env))


class TestStreamChecker(FakeClaudeCase):
    """The fail-closed rules, end to end through the fake `claude`."""

    def refused(self, contains="Stopped Claude Code", **mode):
        self.set_mode(**mode)
        b = self.backend(sanitize=False)
        got = []
        with self.assertRaises(BackendError) as cm:
            for chunk in b.stream("x"):
                got.append(chunk)
        self.assertIn(contains, str(cm.exception))
        return got, b

    def test_well_formed_stream_passes(self):
        b = self.backend()
        self.assertEqual("".join(b.stream("x")), "Reply 1 to x.")

    def test_no_init_event(self):
        got, _ = self.refused(no_init=True)
        self.assertEqual(got, [])  # nothing yielded without a checked init

    def test_no_init_and_no_output_at_all(self):
        got, _ = self.refused(contains="without a start-up report", no_init=True,
                              kind="noresult")
        self.assertEqual(got, [])

    def test_init_missing_each_key(self):
        for key in ("tools", "mcp_servers", "skills", "slash_commands",
                    "additional_directories", "permissionMode", "cwd"):
            got, _ = self.refused(init_drop=[key])
            self.assertEqual(got, [], key)

    def test_init_with_non_empty_or_wrong_lists(self):
        for patch in ({"tools": ["Bash"]}, {"mcp_servers": [{"name": "x"}]},
                      {"skills": ["s"]}, {"slash_commands": ["/x"]},
                      {"additional_directories": ["/etc"]}, {"tools": None},
                      {"tools": {}}, {"tools": ""}, {"permissionMode": "default"},
                      {"permissionMode": "bypassPermissions"}):
            got, _ = self.refused(init_patch=patch)
            self.assertEqual(got, [], patch)

    def test_init_in_another_directory(self):
        got, _ = self.refused(cwd="/")
        self.assertEqual(got, [])

    def test_text_before_init(self):
        got, _ = self.refused(text_before_init=True)
        self.assertEqual(got, [])

    def test_other_event_before_init(self):
        for ev in ({"type": "system", "subtype": "hook_started"},
                   {"type": "rate_limit_event"},
                   {"type": "system", "subtype": "session_title_changed",
                    "title": "something else", "uuid": "u", "session_id": "s"},
                   {"type": "system", "subtype": "session_title_changed",
                    "title": SESSION_NAME, "extra": "field"}):
            got, _ = self.refused(before=[ev])
            self.assertEqual(got, [], ev)

    def test_title_event_needs_our_name(self):
        # without --name, even a matching-looking title event is refused
        self.set_mode(before=[{"type": "system", "subtype": "session_title_changed",
                               "title": SESSION_NAME}])
        b = self.backend(session_name=None)
        with self.assertRaises(BackendError):
            list(b.stream("x"))

    def test_second_init_is_checked_too(self):
        bad = {"type": "system", "subtype": "init", "tools": ["Bash"], "mcp_servers": [],
               "skills": [], "slash_commands": [], "additional_directories": [],
               "permissionMode": "dontAsk"}
        self.refused(after_init=[bad])

    def test_tool_use_block(self):
        self.refused(contains="tool activity", tool_use=True)

    def test_user_event_with_tool_result(self):
        ev = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "root"}]}}
        self.refused(contains="tool activity", after_init=[ev])

    def test_plain_user_event(self):
        ev = {"type": "user", "message": {"role": "user", "content": "hi"}}
        self.refused(contains="user event", after_init=[ev])

    def test_unknown_event_carrying_tool_activity(self):
        for ev in ({"type": "progress", "data": {"type": "mcp_tool_use", "name": "x"}},
                   {"type": "progress", "tool_use_id": "t1"},
                   {"type": "assistant", "parent_tool_use_id": "t1",
                    "message": {"content": [{"type": "text", "text": "sub"}]}},
                   {"type": "stream_event", "event": {"type": "content_block_start",
                    "content_block": {"type": "web_search_tool_result"}}}):
            self.refused(contains="tool activity", after_init=[ev])

    def test_unknown_harmless_event_is_allowed(self):
        self.set_mode(after_init=[{"type": "rate_limit_event", "info": {"status": "ok"}},
                                  {"type": "system", "subtype": "status", "status": "x"}])
        b = self.backend()
        self.assertEqual("".join(b.stream("x")), "Reply 1 to x.")

    def test_permission_denials(self):
        self.refused(contains="permission denials",
                     result_patch={"permission_denials": [{"tool_name": "Bash"}]})
        self.refused(contains="permission denials", result_drop=["permission_denials"])

    def test_num_turns_must_be_one(self):
        self.refused(contains="model turns", result_patch={"num_turns": 0})
        self.refused(contains="model turns", result_patch={"num_turns": 3})

    def test_two_results(self):
        r = {"type": "result", "subtype": "success", "is_error": False,
             "num_turns": 1, "permission_denials": []}
        self.refused(contains="two results", before_result=[r])

    def test_refusal_resets_the_session(self):
        _, b = self.refused(tool_use=True)
        self.set_mode()
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")

    def test_checker_unit(self):
        c = StreamChecker("/tmp")
        with self.assertRaises(BackendError):
            c.feed(["not", "a", "dict"])
        c = StreamChecker("/tmp")
        with self.assertRaises(BackendError):
            c.finish()


class TestStreaming(FakeClaudeCase):
    def test_streams_text_incrementally_and_sanitised(self):
        self.set_mode(chunks=["**Hi** ", "“there” ", "— friend"])
        b = self.backend(sanitize=False)
        self.assertEqual(list(b.stream("x")), ["**Hi** ", "“there” ", "— friend"])
        b2 = self.backend()
        self.assertEqual("".join(b2.stream("x")), 'Hi "there" -- friend')

    def test_first_chunk_arrives_before_process_ends_and_cancel_is_prompt(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        b = self.backend(sanitize=False)
        gen = b.stream("x")
        t0 = time.monotonic()
        first = next(gen)
        self.assertEqual(first, "firs")
        self.assertLess(time.monotonic() - t0, 25)  # the fake then sleeps 30 s
        threading.Timer(0.2, b.cancel).start()
        t1 = time.monotonic()
        rest = list(gen)
        self.assertLess(time.monotonic() - t1, 20)
        self.assertEqual(rest, [])
        self.assertTrue(self.wait_dead(self.procs[0]))

    def test_cancel_before_first_read_is_not_lost(self):
        b = self.backend()
        gen = b.stream("x")
        b.cancel()
        self.assertEqual(list(gen), [])
        self.assertEqual(self.records(), [])  # never started
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")

    def test_timeout(self):
        # Independent of how fast the fake starts: the timeout may fire
        # before or after it has written anything. The process is taken
        # from the captured Popen, not from the fake's record file.
        self.set_mode(kind="slow", reply="first chunk then a long pause", sleep=120)
        b = self.backend(timeout=2)
        t0 = time.monotonic()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertLess(time.monotonic() - t0, 60)  # the fake would take 120 s
        self.assertIn("within 2 s", str(cm.exception))
        self.assertEqual(len(self.procs), 1)
        self.assertTrue(self.wait_dead(self.procs[0]))
        self.set_mode()
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")

    def test_cancel_then_new_stream_before_old_is_drained(self):
        # A cancel aimed at the first reply must not silence the second.
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        b = self.backend(sanitize=False)
        g1 = b.stream("first")
        self.assertEqual(next(g1), "firs")
        b.cancel()
        self.set_mode()
        g2 = b.stream("second")
        self.assertEqual(list(g1), [])
        self.assertEqual("".join(g2), "Reply 1 to second.")
        self.assertEqual(self.records()[-1]["stdin"], PROMPT_PREFIX + "second")

    def test_new_stream_while_old_reply_holds_the_backend(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        b = self.backend(sanitize=False)
        g1 = b.stream("first")
        next(g1)
        b.cancel()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("second"))  # g1 not yet drained or closed
        self.assertIn("already in progress", str(cm.exception))
        g1.close()
        self.set_mode()
        self.assertEqual("".join(b.stream("third")), "Reply 1 to third.")

    def test_reply_from_assistant_message_when_no_partials(self):
        self.set_mode(kind="no_partial", reply="whole reply")
        b = self.backend()
        self.assertEqual("".join(b.stream("x")), "whole reply")


class TestHistory(FakeClaudeCase):
    def test_second_prompt_resumes_the_same_session(self):
        b = self.backend()
        one = "".join(b.stream("my name is Ada"))
        two = "".join(b.stream("what is my name?"))
        recs = self.records()
        a1, a2 = recs[0]["argv"], recs[1]["argv"]
        self.assertIn("--session-id", a1)
        self.assertNotIn("--resume", a1)
        sid = a1[a1.index("--session-id") + 1]
        self.assertEqual(a2[a2.index("--resume") + 1], sid)
        self.assertNotIn("--session-id", a2)
        self.assertEqual(recs[0]["cwd"], recs[1]["cwd"])
        self.assertEqual(one, "Reply 1 to my name is Ada.")
        self.assertIn("Earlier you said: my name is Ada.", two)

    def test_reset_starts_a_fresh_conversation(self):
        b = self.backend()
        "".join(b.stream("first"))
        "".join(b.stream("second"))
        b.reset()
        three = "".join(b.stream("third"))
        a1 = self.records()[0]["argv"]
        a3 = self.records()[2]["argv"]
        self.assertIn("--session-id", a3)
        self.assertNotEqual(a3[a3.index("--session-id") + 1], a1[a1.index("--session-id") + 1])
        self.assertEqual(three, "Reply 1 to third.")

    def test_failed_first_turn_starts_next_turn_fresh(self):
        self.set_mode(kind="fail")
        b = self.backend()
        with self.assertRaises(BackendError):
            list(b.stream("x"))
        self.set_mode()
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")

    def test_first_turn_abandoned_by_consumer(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause", sleep=1)
        b = self.backend(sanitize=False)
        gen = b.stream("x")
        next(gen)
        gen.close()  # the consumer stops reading; no cancel()
        self.set_mode()
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")

    def test_reset_during_reply(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        b = self.backend(sanitize=False)
        gen = b.stream("x")
        self.assertEqual(next(gen), "firs")
        b.reset()
        t0 = time.monotonic()
        self.assertEqual(list(gen), [])  # ends promptly, no raw exception
        self.assertLess(time.monotonic() - t0, 20)  # the fake sleeps 30 s
        self.assertTrue(self.wait_dead(self.procs[0]))
        self.set_mode()
        self.assertEqual("".join(b.stream("y")), "Reply 1 to y.")


class TestErrorsAndSafety(FakeClaudeCase):
    def test_missing_binary(self):
        b = ClaudeCodeBackend(claude_path=os.path.join(self.dir, "nope"))
        self.addCleanup(b.close)
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("'claude'", str(cm.exception))
        self.assertIn("not found", str(cm.exception))

    def test_missing_binary_on_path(self):
        with mock.patch("nanoclaude.backends.claude_code.find_claude", return_value=None):
            b = get_backend("claude")
            self.addCleanup(b.close)
            with self.assertRaises(BackendError):
                list(b.stream("x"))

    def test_non_zero_exit(self):
        self.set_mode(kind="fail")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("status 3", str(cm.exception))
        self.assertIn("something broke badly", str(cm.exception))

    def test_error_result_is_readable(self):
        self.set_mode(kind="error_result")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("Not logged in", str(cm.exception))

    def test_no_result(self):
        self.set_mode(kind="noresult")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("without a reply", str(cm.exception))

    def test_refuses_when_working_directory_is_written(self):
        self.set_mode(kind="write_file")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("working directory", str(cm.exception))
        self.assertFalse(os.path.exists(self.records()[0]["cwd"]))  # removed by reset

    def test_garbage_collected_backend_leaves_nothing(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        b = ClaudeCodeBackend(claude_path=self.claude, sanitize=False, popen=self.popen)
        gen = b.stream("x")
        next(gen)
        workdir = b.workdir
        del gen, b
        gc.collect()
        self.assertTrue(self.wait_dead(self.procs[0]))
        self.assertFalse(os.path.exists(workdir))

    def test_interpreter_exit_leaves_nothing(self):
        self.set_mode(kind="slow", reply="first chunk then a long pause")
        script = (
            "import sys\n"
            "from nanoclaude.backends.claude_code import ClaudeCodeBackend\n"
            "b = ClaudeCodeBackend(claude_path=sys.argv[1])\n"
            "g = b.stream('x')\n"
            "next(g)\n"
            "print(b.workdir, flush=True)\n"
            "sys.exit(0)  # no close(), generator still open\n")
        env = dict(os.environ, PYTHONPATH=HOST)
        p = subprocess.run([sys.executable, "-c", script, self.claude], env=env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        workdir = p.stdout.strip()
        self.assertTrue(workdir)
        self.assertTrue(self.wait_dead(self.records()[0]["pid"]))
        self.assertFalse(os.path.exists(workdir))


if __name__ == "__main__":
    unittest.main()
