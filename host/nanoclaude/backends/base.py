"""Backend interface shared by the mock, Claude Code and API-key backends.

The daemon calls only ``stream()``, ``cancel()`` and ``reset()``::

    for chunk in backend.stream(prompt):   # str chunks, screen-ready
        send(chunk)

Contract:

- ``stream()`` returns a generator. Every failure surfaces while it is
  iterated, as ``BackendError`` with a human-readable message; no other
  exception type escapes.
- ``cancel()`` may be called from any thread, also between ``stream()`` and
  the first ``next()``; the generator then ends promptly without raising.
  Every ``stream()`` call has its own cancel token: ``cancel()`` acts on the
  reply in progress (or, if none is running, on the newest reply not yet
  started), never on a reply created after it. A new ``stream()`` made
  while an older reply still holds the backend raises ``BackendError`` when
  iterated; once the older generator is drained or closed it runs normally.
- ``reset()`` forgets the conversation. If a reply is in progress it is
  cancelled first.
- ``timeout`` (seconds, default None): a reply that has not finished in that
  time is cancelled and raises ``BackendError``.
- Only one reply at a time; a second ``stream()`` while one runs raises
  ``BackendError``. An empty or whitespace-only prompt raises
  ``BackendError``.
"""

import os
import threading

from ..sanitize import DEFAULT_ALLOWED, StreamSanitizer

__all__ = ["Backend", "BackendError", "SYSTEM_PROMPT"]

#: System prompt for the real backends. The device shows a 240 x 432 screen
#: with an ASCII-only font, a 4096-byte prompt and a 4096-byte transcript.
SYSTEM_PROMPT = (
    "You are Claude, chatting with someone through an iPod nano. Your reply is "
    "shown on a 240 x 432 pixel screen in a small font that can only draw "
    "plain ASCII text, and the whole conversation must fit in about 4000 "
    "characters.\n"
    "- Reply in plain text only. Do not use markdown: no headings, no bold or "
    "italics, no bullet symbols, no tables, no code blocks, no links.\n"
    "- Use only plain ASCII characters: straight quotes, a simple hyphen, no "
    "emoji, no special symbols.\n"
    "- Keep replies short: a few short paragraphs at most, usually one to "
    "three sentences. Use short lines and simple words.\n"
    "- If a list helps, write each item on its own line starting with \"- \".\n"
    "- You have no tools. You cannot read or change files, run commands or "
    "browse the web; if asked to, say briefly that you cannot."
)


class BackendError(Exception):
    """A failure the daemon can show on the device. ``str(e)`` is readable."""


def _scrub(text, limit=200):
    """One line, bounded, with the API key (if any) removed."""
    text = " ".join(str(text).split())
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        text = text.replace(key, "[redacted]")
    return text if len(text) <= limit else text[:limit - 3] + "..."


class Backend:
    """Base class. Subclasses implement ``_stream(prompt)`` (a generator of
    raw text chunks), ``_cancel()`` and ``_reset()``.

    Options shared by every backend:

    - ``sanitize`` (default True): pass the reply through
      ``nanoclaude.sanitize.StreamSanitizer`` so the chunks are plain text the
      device font can draw.
    - ``allowed``: the sanitiser's allowed character set.
    - ``timeout`` (default None): seconds a reply may take before it is
      cancelled and ``BackendError`` is raised.
    """

    name = "base"

    def __init__(self, sanitize=True, allowed=DEFAULT_ALLOWED, timeout=None):
        self.sanitize = sanitize
        self.allowed = allowed
        self.timeout = timeout
        self._lock = threading.Lock()       # one reply at a time
        self._tok_lock = threading.Lock()   # guards _active / _pending
        self._active = None    # _Reply of the reply that holds _lock
        self._pending = None   # _Reply of the newest stream() not yet started

    # -- public interface -------------------------------------------------

    def stream(self, prompt):
        """Yield reply text chunks (str) for this prompt. The backend keeps
        the conversation history. Raises BackendError while iterated.

        Each call gets its own cancel token, so a cancel() aimed at an
        earlier reply never silences this one."""
        reply = _Reply()
        with self._tok_lock:
            self._pending = reply
        return self._run(prompt, reply)

    def cancel(self):
        """Stop the reply in progress; stream() then ends promptly. With no
        reply in progress, cancel the newest stream() not yet started."""
        with self._tok_lock:
            running = self._active is not None
            target = self._active or self._pending
            if target is not None:
                target.cancelled.set()
            if running:
                # under _tok_lock, so the reply cannot change underneath us
                try:
                    self._cancel()
                except Exception:
                    pass

    def reset(self):
        """Forget the conversation (a new device session started). A reply
        in progress is cancelled first."""
        if self._lock.locked():
            self.cancel()
        self._reset()

    def close(self):
        """Stop any reply and release resources."""
        self.cancel()

    @property
    def cancelled(self):
        """Whether the reply in progress has been cancelled (for
        subclasses' _stream)."""
        active = self._active
        return active is not None and active.cancelled.is_set()

    # -- for subclasses ---------------------------------------------------

    def _stream(self, prompt):
        raise NotImplementedError

    def _cancel(self):
        pass

    def _reset(self):
        raise NotImplementedError

    # -- internals --------------------------------------------------------

    def _on_timeout(self, reply):
        reply.timed_out = True
        with self._tok_lock:
            reply.cancelled.set()
            if self._active is reply:
                try:
                    self._cancel()
                except Exception:
                    pass

    def _run(self, prompt, reply):
        if not isinstance(prompt, str):
            raise BackendError("The prompt must be text.")
        if not prompt.strip():
            raise BackendError("The prompt is empty.")
        if not self._lock.acquire(blocking=False):
            raise BackendError("A reply is already in progress.")
        with self._tok_lock:
            self._active = reply
            if self._pending is reply:
                self._pending = None
        timer = None
        try:
            if reply.cancelled.is_set():
                return
            if self.timeout:
                timer = threading.Timer(self.timeout, self._on_timeout, args=(reply,))
                timer.daemon = True
                timer.start()
            raw = self._stream(prompt)
            try:
                s = StreamSanitizer(self.allowed) if self.sanitize else None
                for chunk in raw:
                    out = s.feed(chunk) if s else chunk
                    if out:
                        yield out
                if s and not reply.cancelled.is_set():
                    out = s.flush()
                    if out:
                        yield out
            except BackendError:
                raise
            except Exception as exc:
                raise BackendError("The %s backend failed: %s" % (
                    self.name, _scrub("%s: %s" % (type(exc).__name__, exc)))) from None
            finally:
                raw.close()
            if reply.timed_out:
                raise BackendError("No complete reply within %g s; stopped." % self.timeout)
        finally:
            if timer is not None:
                timer.cancel()
            with self._tok_lock:
                self._active = None
            self._lock.release()


class _Reply:
    """Per-reply cancel token."""

    __slots__ = ("cancelled", "timed_out")

    def __init__(self):
        self.cancelled = threading.Event()
        self.timed_out = False
