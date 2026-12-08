"""Tests for the Claude Code backend, against a fake `claude` executable.

No test needs the real `claude`, the network or a login: each test writes a
small Python script named `claude` that records its argv, working directory,
environment and stdin, and prints Claude Code's stream-json events.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from nanoclaude.backends import SYSTEM_PROMPT, BackendError, get_backend
from nanoclaude.backends.claude_code import FORBIDDEN_ARGS, ClaudeCodeBackend

FAKE_CLAUDE = r'''#!{python}
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "mode.json")) as f:
    mode = json.load(f)
argv = sys.argv[1:]
prompt = sys.stdin.read()
cwd = os.getcwd()
rec = {{"argv": argv, "cwd": cwd, "listing": sorted(os.listdir(cwd)),
       "env": dict(os.environ), "stdin": prompt, "pid": os.getpid()}}
with open(os.path.join(HERE, "record.jsonl"), "a") as f:
    f.write(json.dumps(rec) + "\n")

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
    sessions = {{}}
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

kind = mode.get("kind", "reply")
if kind == "fail":
    sys.stderr.write("something broke badly\n")
    sys.exit(3)
tools = mode.get("tools", [])
out({{"type": "system", "subtype": "init", "cwd": cwd, "session_id": sid,
     "tools": tools, "mcp_servers": mode.get("mcp", []), "slash_commands": [],
     "skills": [], "permissionMode": arg("--permission-mode")}})
if kind == "error_result":
    out({{"type": "result", "subtype": "success", "is_error": True,
         "result": "Not logged in - Please run /login"}})
    sys.exit(1)
if kind == "noresult":
    sys.exit(0)
if kind == "write_file":
    open(os.path.join(cwd, "pwned.txt"), "w").write("x")
reply = mode.get("reply")
if reply is None:
    reply = "Reply %d to %s." % (len(history) + 1, prompt)
    if history:
        reply += " Earlier you said: %s." % history[-1]
chunks = mode.get("chunks") or [reply[i:i + 4] for i in range(0, len(reply), 4)]
out({{"type": "stream_event", "event": {{"type": "message_start"}}}})
if kind == "tool_use":
    out({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 0,
         "content_block": {{"type": "tool_use", "name": "Bash", "input": {{}}}}}}}})
if kind != "no_partial":
    out({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 0,
         "content_block": {{"type": "text", "text": ""}}}}}})
    for i, c in enumerate(chunks):
        out({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0,
             "delta": {{"type": "text_delta", "text": c}}}}}})
        if kind == "slow" and i == 0:
            time.sleep(30)
out({{"type": "assistant", "message": {{"role": "assistant",
     "content": [{{"type": "text", "text": "".join(chunks)}}]}}}})
history.append(prompt)
sessions[sid] = history
with open(store + ".tmp", "w") as f:
    json.dump(sessions, f)
os.replace(store + ".tmp", store)
out({{"type": "result", "subtype": "success", "is_error": False,
     "result": "".join(chunks), "session_id": sid}})
'''


class FakeClaudeCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fake-claude-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.claude = os.path.join(self.dir, "claude")
        with open(self.claude, "w") as f:
            f.write(FAKE_CLAUDE.format(python=sys.executable))
        os.chmod(self.claude, 0o755)
        self.set_mode()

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
        b = ClaudeCodeBackend(claude_path=self.claude, kill_grace=0.5, **kw)
        self.addCleanup(b.close)
        return b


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
        self.assertEqual(value("--system-prompt"), SYSTEM_PROMPT)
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
        for bad in FORBIDDEN_ARGS:
            self.assertNotIn(bad, argv)
        self.assertFalse(any("dangerously" in a or "bypass" in a.lower() for a in argv))
        # the prompt goes through stdin, not argv
        self.assertNotIn("hello", argv)
        self.assertEqual(self.records()[0]["stdin"], "hello")

    def test_prompt_that_looks_like_an_option_stays_on_stdin(self):
        b = self.backend()
        evil = "--dangerously-skip-permissions --tools default"
        "".join(b.stream(evil))
        rec = self.records()[0]
        self.assertEqual(rec["stdin"], evil)
        self.assertNotIn("--dangerously-skip-permissions", rec["argv"])
        self.assertEqual(rec["argv"][rec["argv"].index("--tools") + 1], "")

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
        self.assertLess(time.monotonic() - t0, 10)
        threading.Timer(0.2, b.cancel).start()
        t1 = time.monotonic()
        rest = list(gen)
        self.assertLess(time.monotonic() - t1, 5)
        self.assertEqual(rest, [])
        pid = self.records()[0]["pid"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("fake claude still running after cancel")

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
        a3 = self.records()[2]["argv"]
        sid1 = self.records()[0]["argv"][self.records()[0]["argv"].index("--session-id") + 1]
        self.assertIn("--session-id", a3)
        self.assertNotEqual(a3[a3.index("--session-id") + 1], sid1)
        self.assertEqual(three, "Reply 1 to third.")

    def test_failed_first_turn_starts_next_turn_fresh(self):
        self.set_mode(kind="fail")
        b = self.backend()
        with self.assertRaises(BackendError):
            list(b.stream("x"))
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
        with self.assertRaises(BackendError):
            list(b.stream("x"))

    def test_refuses_when_started_with_tools_or_mcp(self):
        for mode in ({"tools": ["Bash", "Write"]}, {"mcp": [{"name": "x"}]}):
            self.set_mode(**mode)
            b = self.backend()
            with self.assertRaises(BackendError) as cm:
                list(b.stream("x"))
            self.assertIn("Stopped Claude Code", str(cm.exception))

    def test_refuses_tool_use(self):
        self.set_mode(kind="tool_use")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("tool", str(cm.exception))

    def test_refuses_when_working_directory_is_written(self):
        self.set_mode(kind="write_file")
        b = self.backend()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertIn("working directory", str(cm.exception))
        self.assertFalse(os.path.exists(self.records()[0]["cwd"]))  # removed by reset


if __name__ == "__main__":
    unittest.main()
