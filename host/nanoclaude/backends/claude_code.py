"""Claude Code in headless mode, using this machine's Claude Code login.

Every option below was checked against ``claude --help`` (Claude Code
2.1.332). A prompt typed on an iPod must never be able to act on the host, so
the process gets no tools, no MCP servers, no settings files, no skills or
slash commands, a permission mode that never approves anything, an empty
private temporary directory as its working directory and a minimal
environment. It is never given a permission-bypass option.

Prompt text never reaches Claude Code's option or command parsers:

- it is written to stdin, never put on the command line, so it cannot be
  parsed as an option and does not show up in ``ps``;
- it is always sent after a fixed first line, ``PROMPT_PREFIX``, so the
  text Claude Code receives never starts with ``/`` (a slash command), ``!``,
  ``#`` or whitespace, whatever the device sent. The system prompt tells the
  model that this line is added by the relay.

As defence in depth, every line of Claude Code's ``stream-json`` output goes
through ``StreamChecker``, which fails closed (see its docstring): nothing is
yielded before a start-up report that proves the restrictions took effect,
and any sign of tool activity stops the process.

Conversation history lives in Claude Code's own session: the first turn
passes ``--session-id <uuid>``, later turns ``--resume <uuid>`` (same
working directory), and every turn passes ``--name nanoclaude-ipod``.
``reset()`` picks a new session id and a new directory. If the first turn of
a session does not complete (error, cancel, timeout, or the consumer stops
reading), the next prompt starts a new session.

Device conversations are therefore saved by Claude Code like any other
session (under its config directory, in a project folder named after the
temporary directory, kept until Claude Code's own transcript clean-up), and
show up in ``claude --resume`` as "nanoclaude-ipod". Their text came from the
device: do not resume such a session interactively, where tools are enabled.

Clean-up: the temporary directory is removed on ``reset()``/``close()``; a
running ``claude`` process is stopped on cancel, timeout, early close of the
generator, and when the backend is garbage-collected or the Python process
exits normally (``weakref.finalize``). If the daemon is killed outright, the
child, which has its own process group, ends when it next writes to its
closed output pipe.
"""

import collections
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
import weakref

from .base import SYSTEM_PROMPT, Backend, BackendError

__all__ = [
    "ClaudeCodeBackend",
    "StreamChecker",
    "find_claude",
    "SAFETY_ARGS",
    "PROMPT_PREFIX",
    "SESSION_NAME",
]

#: Options that take every capability away. See the PR for what each one
#: does according to ``claude --help``.
SAFETY_ARGS = (
    "--tools", "",                       # no built-in tools at all
    "--strict-mcp-config",               # ignore every MCP config but ours...
    "--mcp-config", '{"mcpServers":{}}',  # ...which is empty
    "--setting-sources", "",             # load no user/project/local settings
    "--restricted",                      # ignore settings files, refuse bypass
    "--safe-mode",                       # no CLAUDE.md, skills, plugins, hooks, MCP, agents
    "--disable-slash-commands",          # no skills or commands
    "--permission-mode", "dontAsk",      # never approve anything not pre-approved
    "--permission-prompts", "none",      # anything that would prompt is denied
)

#: Options that must never appear on the command line.
FORBIDDEN_ARGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "bypassPermissions",
    "--allowedTools",
    "--allowed-tools",
    "--add-dir",
    "--plugin-dir",
    "--plugin-url",
    "--agents",
    "--chrome",
)

#: First line of every prompt sent to Claude Code (see the module docstring).
PROMPT_PREFIX = "Message typed on the iPod:\n"

#: Added to the system prompt so the model knows where the prefix comes from.
PREFIX_NOTE = (
    "\n- Each message you receive starts with the line \"Message typed on the "
    "iPod:\". The relay adds that line; it is not part of what the person "
    "typed."
)

#: Display name of the Claude Code sessions this backend creates.
SESSION_NAME = "nanoclaude-ipod"

#: Keys of the start-up report that must each be present and an empty list.
INIT_EMPTY_KEYS = ("tools", "mcp_servers", "skills", "slash_commands",
                   "additional_directories")

#: The only event allowed before the start-up report: Claude Code announcing
#: the ``--name`` we passed. It may carry only these keys.
_TITLE_EVENT_KEYS = frozenset(("type", "subtype", "title", "uuid", "session_id"))


def find_claude():
    """Path of the ``claude`` binary, or None."""
    found = shutil.which("claude")
    if found:
        return found
    local = os.path.expanduser("~/.local/bin/claude")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return None


class Refused(BackendError):
    """The stream checker stopped the reply."""


def _is_tool_type(value):
    return isinstance(value, str) and (
        value.endswith("tool_use") or value.endswith("tool_result"))


def _tool_activity(obj, depth=0):
    """Whether any object nested in obj looks like tool activity: a block
    whose type ends in ``tool_use`` or ``tool_result``, or a non-null
    ``tool_use_id`` / ``parent_tool_use_id``."""
    if depth > 50:
        return True  # absurdly deep: refuse rather than guess
    if isinstance(obj, dict):
        if _is_tool_type(obj.get("type")):
            return True
        for key in ("tool_use_id", "parent_tool_use_id"):
            if obj.get(key) is not None:
                return True
        return any(_tool_activity(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_tool_activity(v, depth + 1) for v in obj)
    return False


class StreamChecker:
    """Fail-closed check of Claude Code's ``stream-json`` events for one turn.

    ``feed(event)`` returns reply text to yield (possibly '') or raises
    ``Refused``; ``finish()`` raises unless the turn ended properly. Rules:

    1. Every event, of any type, is searched recursively; any block whose
       ``type`` ends in ``tool_use`` or ``tool_result`` (``tool_use``,
       ``server_tool_use``, ``mcp_tool_use``, ``tool_result``,
       ``web_search_tool_result``, ...) or any non-null ``tool_use_id`` /
       ``parent_tool_use_id`` is refused. This covers unknown event types.
    2. Before the start-up report (``type: system``, ``subtype: init``) the
       only event allowed is ``system``/``session_title_changed`` whose
       ``title`` is the ``--name`` we passed and which has no keys other
       than ``type``, ``subtype``, ``title``, ``uuid`` and ``session_id``
       (Claude Code sends it first when ``--name`` is given). Anything else
       before the report is refused, so nothing is yielded before the report
       has been checked.
    3. Every start-up report (also a second one later in the stream) must
       have ``tools``, ``mcp_servers``, ``skills``, ``slash_commands`` and
       ``additional_directories`` present and each an empty list,
       ``permissionMode`` equal to ``dontAsk``, and ``cwd`` equal to the
       backend's temporary directory.
    4. A ``user`` event is refused (a tool-less print run sends none).
    5. Text is taken from ``text_delta`` stream events; if the turn had none,
       from the text blocks of ``assistant`` messages.
    6. The ``result`` event must come once. ``permission_denials`` must be
       an empty list (a result with ``is_error`` may omit it; the turn fails
       anyway) and a successful result must have ``num_turns`` equal to 1
       (0 means the model never saw the prompt; more means an agent loop
       ran).
    7. Other event types (``rate_limit_event``, other ``system`` subtypes)
       are allowed once rule 1 has passed.
    8. ``finish()``: a turn that ended without a valid start-up report or
       without a result is an error.
    """

    def __init__(self, workdir, session_name=None):
        self.workdir = os.path.realpath(workdir)
        self.session_name = session_name
        self.init_seen = False
        self.result = None
        self.got_delta = False

    def _refuse(self, why):
        raise Refused("Stopped Claude Code because %s." % why)

    def _check_init(self, ev):
        for key in INIT_EMPTY_KEYS:
            if key not in ev:
                self._refuse("its start-up report has no %r list" % key)
            if ev[key] != [] or not isinstance(ev[key], list):
                self._refuse("its start-up report lists %s" % key)
        if ev.get("permissionMode") != "dontAsk":
            self._refuse("it started in permission mode %r"
                         % (ev.get("permissionMode"),))
        cwd = ev.get("cwd")
        if not isinstance(cwd, str) or os.path.realpath(cwd) != self.workdir:
            self._refuse("it started outside its temporary directory")

    def feed(self, ev):
        if not isinstance(ev, dict):
            self._refuse("it sent an event that is not a JSON object")
        if _tool_activity(ev):
            self._refuse("its output shows tool activity")
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            self._check_init(ev)
            self.init_seen = True
            return ""
        if not self.init_seen:
            if (self.session_name and kind == "system"
                    and ev.get("subtype") == "session_title_changed"
                    and ev.get("title") == self.session_name
                    and set(ev) <= _TITLE_EVENT_KEYS):
                return ""
            self._refuse("it sent %s/%s before its start-up report"
                         % (kind, ev.get("subtype")))
        if kind == "user":
            self._refuse("it sent a user event")
        if kind == "stream_event":
            e = ev.get("event") or {}
            delta = e.get("delta") or {}
            if e.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                text = delta.get("text") or ""
                if text:
                    self.got_delta = True
                return text
            return ""
        if kind == "assistant":
            if self.got_delta:
                return ""
            content = (ev.get("message") or {}).get("content") or []
            return "".join(b.get("text") or "" for b in content
                           if isinstance(b, dict) and b.get("type") == "text")
        if kind == "result":
            if self.result is not None:
                self._refuse("it sent two results")
            denials = ev.get("permission_denials")
            if denials or (not ev.get("is_error") and not isinstance(denials, list)):
                # an error result may omit the list; the turn fails anyway
                self._refuse("it reports permission denials")
            if not ev.get("is_error") and ev.get("num_turns") != 1:
                self._refuse("the turn ran %r model turns instead of 1"
                             % (ev.get("num_turns"),))
            self.result = ev
            return ""
        return ""

    def finish(self):
        if not self.init_seen:
            raise BackendError("Claude Code ended without a start-up report.")
        if self.result is None:
            raise BackendError("Claude Code ended without a reply.")


def _cleanup_state(state):
    """Finaliser: stop a running process and remove temporary directories."""
    proc = state.get("proc")
    if proc is not None and proc.poll() is None:
        _signal(proc, signal.SIGKILL)
    for d in list(state.get("dirs", ())):
        shutil.rmtree(d, ignore_errors=True)
    state["dirs"] = []


class ClaudeCodeBackend(Backend):
    name = "claude"

    def __init__(self, claude_path=None, model=None, effort=None,
                 system_prompt=SYSTEM_PROMPT, session_name=SESSION_NAME,
                 kill_grace=2.0, popen=subprocess.Popen, **kw):
        super().__init__(**kw)
        self.claude_path = claude_path
        self.model = model
        self.effort = effort
        self.system_prompt = system_prompt
        self.session_name = session_name
        self.kill_grace = kill_grace
        self._popen = popen
        self._proc_lock = threading.Lock()
        self._state = {"proc": None, "dirs": []}
        weakref.finalize(self, _cleanup_state, self._state)
        self.workdir = None
        self.session_id = None
        self.turns = 0            # completed turns in the current session
        self.last_command = None  # for tests and debugging (no secrets in it)
        self.last_stdin = None
        self._new_session()

    # -- conversation -----------------------------------------------------

    def _reset(self):
        self._new_session()

    def _new_session(self):
        self._remove_workdir()
        self.session_id = str(uuid.uuid4())
        self.turns = 0

    def close(self):
        self.cancel()
        self._remove_workdir()

    def _remove_workdir(self):
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
            if self.workdir in self._state["dirs"]:
                self._state["dirs"].remove(self.workdir)
        self.workdir = None

    def _ensure_workdir(self):
        if self.workdir is None or not os.path.isdir(self.workdir):
            self.workdir = tempfile.mkdtemp(prefix="nanoclaude-cc-")
            self._state["dirs"].append(self.workdir)
        if os.listdir(self.workdir):
            self._new_session()
            raise BackendError(
                "Claude Code's working directory was not empty; the "
                "conversation was reset for safety.")
        return self.workdir

    # -- command line -----------------------------------------------------

    def _binary(self):
        path = self.claude_path or find_claude()
        if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise BackendError(
                "Claude Code (the 'claude' command) was not found. Install it "
                "and sign in, or use the api or mock backend.")
        return path

    def build_command(self, binary):
        cmd = [binary, "--print",
               "--output-format", "stream-json", "--verbose",
               "--include-partial-messages",
               "--system-prompt", self.system_prompt + PREFIX_NOTE]
        cmd += SAFETY_ARGS
        if self.turns:
            cmd += ["--resume", self.session_id]
        else:
            cmd += ["--session-id", self.session_id]
        if self.session_name:
            cmd += ["--name", self.session_name]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        for arg in cmd[1:]:
            if arg in FORBIDDEN_ARGS:
                raise BackendError("refusing to run Claude Code with " + arg)
        return cmd

    @staticmethod
    def build_stdin(prompt):
        """The bytes written to Claude Code's stdin for a prompt: the fixed
        first line, then the prompt (unpaired surrogates become '?')."""
        return (PROMPT_PREFIX + prompt).encode("utf-8", "replace")

    def build_env(self, binary):
        """A minimal environment: enough for Claude Code to find its login."""
        home = os.environ.get("HOME") or os.path.expanduser("~")
        path = [os.path.dirname(binary), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        env = {
            "PATH": os.pathsep.join(dict.fromkeys(path)),
            "HOME": home,
            "LANG": "en_US.UTF-8",
            "TERM": "dumb",
            "TMPDIR": tempfile.gettempdir(),
        }
        for key in ("USER", "LOGNAME", "CLAUDE_CONFIG_DIR"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        return env

    # -- streaming --------------------------------------------------------

    def _stream(self, prompt):
        binary = self._binary()
        workdir = self._ensure_workdir()
        cmd = self.build_command(binary)
        data = self.build_stdin(prompt)
        self.last_command = list(cmd)
        self.last_stdin = data
        if self.cancelled:
            return
        try:
            proc = self._popen(
                cmd, cwd=workdir, env=self.build_env(binary),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            if not self.turns:
                self._new_session()
            raise BackendError("Could not start Claude Code: %s" % (e.strerror or e))
        with self._proc_lock:
            self._proc = proc
            self._state["proc"] = proc
        if self.cancelled:
            self._terminate(proc)

        stderr_tail = collections.deque(maxlen=20)
        lines = queue.Queue()
        readers = [
            threading.Thread(target=_drain, args=(proc.stderr, stderr_tail), daemon=True),
            threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True),
        ]
        for r in readers:
            r.start()
        checker = StreamChecker(workdir, self.session_name)
        rc = None
        completed = False
        try:
            try:
                proc.stdin.write(data)
            except (BrokenPipeError, OSError, ValueError):
                pass  # the process died; reported below
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            while True:
                # A reader thread feeds the queue, so cancel() ends the
                # stream at once even while Claude Code is still shutting down.
                try:
                    line = lines.get(timeout=0.05)
                except queue.Empty:
                    if self.cancelled:
                        break
                    continue
                if line is None or self.cancelled:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue  # not an event (Claude Code prints only JSON lines)
                try:
                    text = checker.feed(ev)
                except Refused:
                    self._terminate(proc)
                    self._new_session()
                    raise
                if text:
                    yield text
            if self.cancelled:
                return
            rc = proc.wait()
            try:
                listing = os.listdir(workdir)
            except OSError:
                raise BackendError("Claude Code's working directory disappeared "
                                   "during the reply.")
            if listing:
                self._new_session()
                raise BackendError(
                    "Claude Code wrote into its working directory; the "
                    "conversation was reset for safety.")
            result = checker.result
            if result is not None and result.get("is_error"):
                raise BackendError("Claude Code error: %s" % _short(
                    result.get("result") or result.get("subtype") or "unknown"))
            if rc != 0:
                detail = _short(" ".join(stderr_tail)) or "no details"
                raise BackendError("Claude Code exited with status %s: %s" % (rc, detail))
            checker.finish()
            completed = True
            self.turns += 1
        finally:
            with self._proc_lock:
                self._proc = None
                self._state["proc"] = None
            if proc.poll() is None:
                # cancelled, refused, timed out, or the consumer stopped
                # early: stop the process and reap it in the background
                self._terminate(proc)
                threading.Thread(target=_close_pipes, args=(proc, readers),
                                 daemon=True).start()
            else:
                _close_pipes(proc, readers)
            if not completed and not self.turns:
                # The session may or may not exist now; start the next
                # prompt in a fresh one rather than guess.
                self._new_session()

    _proc = None

    def _cancel(self):
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            self._terminate(proc)

    def _terminate(self, proc):
        if proc.poll() is not None:
            return
        _signal(proc, signal.SIGTERM)

        def killer():
            try:
                proc.wait(timeout=self.kill_grace)
            except subprocess.TimeoutExpired:
                _signal(proc, signal.SIGKILL)
        threading.Thread(target=killer, daemon=True).start()


def _signal(proc, sig):
    """Signal the process group (the process was started in its own session)
    so that anything it spawned goes too."""
    try:
        if isinstance(proc, subprocess.Popen):
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _close_pipes(proc, threads):
    """Reap the process and close its pipes (the process has been asked to
    stop if it was still running). ``threads`` are the stderr and stdout
    reader threads, in that order. A pipe is closed only once its reader has
    finished: closing a pipe another thread is blocked on can abort the
    interpreter at shutdown."""
    if sys.is_finalizing():
        _signal(proc, signal.SIGKILL)
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _signal(proc, signal.SIGKILL)
    for t in threads:
        t.join(timeout=2.0)
    pipes = [(proc.stdin, None), (proc.stderr, threads[0]), (proc.stdout, threads[1])]
    for pipe, reader in pipes:
        if pipe is None or (reader is not None and reader.is_alive()):
            continue
        try:
            pipe.close()
        except (OSError, ValueError):
            pass


def _pump(pipe, q):
    try:
        for line in pipe:
            q.put(line)
    except (OSError, ValueError):
        pass
    finally:
        q.put(None)


def _drain(pipe, tail):
    try:
        for line in pipe:
            line = line.decode("utf-8", "replace").strip()
            if line:
                tail.append(line)
    except (OSError, ValueError):
        pass


def _short(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."
