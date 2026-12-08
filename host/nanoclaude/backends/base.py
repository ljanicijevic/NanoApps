"""Backend interface shared by the mock, Claude Code and API-key backends.

The daemon calls only ``stream()``, ``cancel()`` and ``reset()``::

    for chunk in backend.stream(prompt):   # str chunks, screen-ready
        send(chunk)

``stream()`` raises ``BackendError`` with a human-readable message. After
``cancel()`` (from any thread) the generator ends promptly without raising.
"""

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


class Backend:
    """Base class. Subclasses implement ``_stream(prompt)`` (raw text chunks),
    ``_cancel()`` and ``reset()``.

    Options shared by every backend:

    - ``sanitize`` (default True): pass the reply through
      ``nanoclaude.sanitize.StreamSanitizer`` so the chunks are plain text the
      device font can draw.
    - ``allowed``: the sanitiser's allowed character set.
    """

    name = "base"

    def __init__(self, sanitize=True, allowed=DEFAULT_ALLOWED):
        self.sanitize = sanitize
        self.allowed = allowed
        self._cancelled = threading.Event()
        self._lock = threading.Lock()

    # -- public interface -------------------------------------------------

    def stream(self, prompt):
        """Yield reply text chunks (str) for this prompt. The backend keeps
        the conversation history. Raises BackendError."""
        if not isinstance(prompt, str):
            raise BackendError("prompt must be text")
        if not self._lock.acquire(blocking=False):
            raise BackendError("a reply is already in progress")
        try:
            self._cancelled.clear()
            raw = self._stream(prompt)
            try:
                if not self.sanitize:
                    for chunk in raw:
                        if chunk:
                            yield chunk
                    return
                s = StreamSanitizer(self.allowed)
                for chunk in raw:
                    out = s.feed(chunk)
                    if out:
                        yield out
                if not self._cancelled.is_set():
                    out = s.flush()
                    if out:
                        yield out
            finally:
                raw.close()
        finally:
            self._lock.release()

    def cancel(self):
        """Stop the reply in progress; stream() then ends promptly."""
        self._cancelled.set()
        self._cancel()

    def reset(self):
        """Forget the conversation (a new device session started)."""
        raise NotImplementedError

    def close(self):
        """Release resources (temporary directories, clients)."""

    @property
    def cancelled(self):
        return self._cancelled.is_set()

    # -- for subclasses ---------------------------------------------------

    def _stream(self, prompt):
        raise NotImplementedError

    def _cancel(self):
        pass
