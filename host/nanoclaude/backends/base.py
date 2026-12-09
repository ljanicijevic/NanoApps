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
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._timed_out = False

    # -- public interface -------------------------------------------------

    def stream(self, prompt):
        """Yield reply text chunks (str) for this prompt. The backend keeps
        the conversation history. Raises BackendError while iterated."""
        if not self._lock.locked():
            # Clear here, not on the first next(), so that a cancel() sent
            # before the consumer starts reading is not lost.
            self._cancelled.clear()
        return self._run(prompt)

    def cancel(self):
        """Stop the reply in progress; stream() then ends promptly."""
        self._cancelled.set()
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
        return self._cancelled.is_set()

    # -- for subclasses ---------------------------------------------------

    def _stream(self, prompt):
        raise NotImplementedError

    def _cancel(self):
        pass

    def _reset(self):
        raise NotImplementedError

    # -- internals --------------------------------------------------------

    def _on_timeout(self):
        self._timed_out = True
        self.cancel()

    def _run(self, prompt):
        if not isinstance(prompt, str):
            raise BackendError("The prompt must be text.")
        if not prompt.strip():
            raise BackendError("The prompt is empty.")
        if not self._lock.acquire(blocking=False):
            raise BackendError("A reply is already in progress.")
        timer = None
        try:
            if self._cancelled.is_set():
                return
            self._timed_out = False
            if self.timeout:
                timer = threading.Timer(self.timeout, self._on_timeout)
                timer.daemon = True
                timer.start()
            raw = self._stream(prompt)
            try:
                s = StreamSanitizer(self.allowed) if self.sanitize else None
                for chunk in raw:
                    out = s.feed(chunk) if s else chunk
                    if out:
                        yield out
                if s and not self._cancelled.is_set():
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
            if self._timed_out:
                raise BackendError("No complete reply within %g s; stopped." % self.timeout)
        finally:
            if timer is not None:
                timer.cancel()
            self._lock.release()
