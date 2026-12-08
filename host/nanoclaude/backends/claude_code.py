"""Claude Code in headless mode, using this machine's Claude Code login.

Every option below was checked against ``claude --help`` (Claude Code
2.1.332). A prompt typed on an iPod must never be able to act on the host, so
the process gets no tools, no MCP servers, no settings files, no skills or
slash commands, a permission mode that never approves anything, an empty
private temporary directory as its working directory and a minimal
environment. It is never given a permission-bypass option. As defence in
depth the backend also stops the reply if Claude Code reports any tool or
MCP server at start-up, if the model emits a tool call, or if anything
appears in the working directory.

Conversation history lives in Claude Code's own session: the first turn
passes ``--session-id <uuid>``, later turns ``--resume <uuid>`` (same
working directory). ``reset()`` picks a new session id and a new directory.

The prompt is written to the process's stdin, never put on the command line,
so it cannot be parsed as an option and does not show up in ``ps``.
"""

import collections
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import uuid
import weakref

from .base import SYSTEM_PROMPT, Backend, BackendError

__all__ = ["ClaudeCodeBackend", "find_claude", "SAFETY_ARGS"]

#: Options that take every capability away. See the module docstring and the
#: PR for what each one does according to ``claude --help``.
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

_TOOL_BLOCKS = ("tool_use", "server_tool_use", "mcp_tool_use")


def find_claude():
    """Path of the ``claude`` binary, or None."""
    found = shutil.which("claude")
    if found:
        return found
    local = os.path.expanduser("~/.local/bin/claude")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return None


class ClaudeCodeBackend(Backend):
    name = "claude"

    def __init__(self, claude_path=None, model=None, effort=None,
                 system_prompt=SYSTEM_PROMPT, kill_grace=2.0,
                 popen=subprocess.Popen, **kw):
        super().__init__(**kw)
        self.claude_path = claude_path
        self.model = model
        self.effort = effort
        self.system_prompt = system_prompt
        self.kill_grace = kill_grace
        self._popen = popen
        self._proc = None
        self._proc_lock = threading.Lock()
        self.workdir = None
        self.session_id = None
        self.turns = 0            # completed turns in the current session
        self.last_command = None  # for tests and debugging (no secrets in it)
        self.reset()

    # -- conversation -----------------------------------------------------

    def reset(self):
        self._remove_workdir()
        self.session_id = str(uuid.uuid4())
        self.turns = 0

    def close(self):
        self.cancel()
        self._remove_workdir()

    def _remove_workdir(self):
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
        self.workdir = None

    def _ensure_workdir(self):
        if self.workdir is None or not os.path.isdir(self.workdir):
            self.workdir = tempfile.mkdtemp(prefix="nanoclaude-cc-")
            # removed at reset()/close(), or when the backend is collected
            weakref.finalize(self, shutil.rmtree, self.workdir, True)
        if os.listdir(self.workdir):
            self.reset()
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
               "--system-prompt", self.system_prompt]
        cmd += SAFETY_ARGS
        if self.turns:
            cmd += ["--resume", self.session_id]
        else:
            cmd += ["--session-id", self.session_id]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        for arg in cmd[1:]:
            if arg in FORBIDDEN_ARGS:
                raise BackendError("refusing to run Claude Code with " + arg)
        return cmd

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
        self.last_command = list(cmd)
        try:
            proc = self._popen(
                cmd, cwd=workdir, env=self.build_env(binary),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            raise BackendError("could not start Claude Code: %s" % e.strerror)
        with self._proc_lock:
            self._proc = proc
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
        result = None
        rc = None
        try:
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass  # the process died; reported below
            got_delta = False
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
                    continue
                if not isinstance(ev, dict):
                    continue
                kind = ev.get("type")
                if kind == "system" and ev.get("subtype") == "init":
                    self._check_init(ev, proc)
                elif kind == "stream_event":
                    e = ev.get("event") or {}
                    block = e.get("content_block") or {}
                    if block.get("type") in _TOOL_BLOCKS:
                        self._refuse(proc, "the model tried to use a tool")
                    delta = e.get("delta") or {}
                    if e.get("type") == "content_block_delta" and \
                            delta.get("type") == "text_delta":
                        text = delta.get("text") or ""
                        if text:
                            got_delta = True
                            yield text
                elif kind == "assistant":
                    content = (ev.get("message") or {}).get("content") or []
                    for block in content:
                        if isinstance(block, dict) and block.get("type") in _TOOL_BLOCKS:
                            self._refuse(proc, "the model tried to use a tool")
                    if not got_delta:
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                if block.get("text"):
                                    yield block["text"]
                elif kind == "result":
                    result = ev
            if not self.cancelled:
                rc = proc.wait()
        finally:
            with self._proc_lock:
                self._proc = None
            if proc.poll() is None:
                # cancelled, refused, or the consumer stopped early: stop the
                # process and reap it in the background
                self._terminate(proc)
                threading.Thread(target=_close_pipes, args=(proc, readers),
                                 daemon=True).start()
            else:
                _close_pipes(proc, readers)

        if self.cancelled:
            # The turn may or may not have been saved. If no turn was ever
            # completed, start the next one in a fresh session.
            if not self.turns:
                self.reset()
            return
        if os.listdir(workdir):
            self.reset()
            raise BackendError(
                "Claude Code wrote into its working directory; the "
                "conversation was reset for safety.")
        if result is not None and result.get("is_error"):
            if not self.turns:
                self.reset()
            raise BackendError("Claude Code error: %s" % _short(
                result.get("result") or result.get("subtype") or "unknown"))
        if rc != 0:
            if not self.turns:
                self.reset()
            detail = _short(" ".join(stderr_tail)) or "no details"
            raise BackendError("Claude Code exited with status %s: %s" % (rc, detail))
        if result is None:
            if not self.turns:
                self.reset()
            raise BackendError("Claude Code ended without a reply.")
        self.turns += 1

    def _check_init(self, ev, proc):
        tools = ev.get("tools")
        mcp = ev.get("mcp_servers")
        if tools:
            self._refuse(proc, "it started with tools enabled (%s)" %
                         ", ".join(map(str, tools))[:120])
        if mcp:
            self._refuse(proc, "it started with MCP servers configured")
        if ev.get("skills") or ev.get("slash_commands"):
            self._refuse(proc, "it started with skills or slash commands")

    def _refuse(self, proc, why):
        self._terminate(proc)
        self.reset()
        raise BackendError("Stopped Claude Code because %s." % why)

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
    stop if it was still running)."""
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _signal(proc, signal.SIGKILL)
    for t in threads:
        t.join(timeout=2.0)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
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
