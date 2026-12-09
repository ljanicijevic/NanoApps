"""Scripted backend for tests and for running the daemon without Claude.

    b = MockBackend(script=["Hi there.", BackendError("offline"), ["two ", "chunks"]])

Each ``stream()`` call takes the next script item:

- a ``str``: the reply, streamed in pieces of ``chunk_size`` characters;
- a list or tuple of ``str``: the reply's chunks, streamed as given;
- an exception instance: raised (a ``BackendError`` reaches the daemon as is);
- a callable ``f(prompt, history)``: returns any of the above; ``history`` is
  the list of ``(prompt, reply)`` pairs of the current conversation.

When the script runs out (or none is given) the mock answers with a
deterministic reply that quotes the prompt and the previous prompt, so a test
can see that history is kept and that ``reset()`` clears it.
"""

import time

from .base import Backend, BackendError

__all__ = ["MockBackend"]


class MockBackend(Backend):
    name = "mock"

    def __init__(self, script=None, chunk_size=8, delay=0.0, sanitize=True, **kw):
        super().__init__(sanitize=sanitize, **kw)
        self.script = list(script or [])
        self.chunk_size = max(1, int(chunk_size))
        self.delay = float(delay)
        self.prompts = []          # every prompt received, across resets
        self.history = []          # (prompt, reply) of the current conversation
        self.conversations = 0     # number of reset() calls
        self.cancelled_prompts = []

    def default_reply(self, prompt, history):
        n = len(history) + 1
        if history:
            return "Mock reply %d to: %s (before that you said: %s)" % (
                n, prompt, history[-1][0])
        return "Mock reply %d to: %s" % (n, prompt)

    def _next_item(self, prompt):
        item = self.script.pop(0) if self.script else self.default_reply
        if callable(item) and not isinstance(item, BaseException):
            item = item(prompt, list(self.history))
        return item

    def _stream(self, prompt):
        self.prompts.append(prompt)
        item = self._next_item(prompt)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            chunks = [item[i:i + self.chunk_size]
                      for i in range(0, len(item), self.chunk_size)]
        else:
            chunks = list(item)
        sent = []
        for chunk in chunks:
            if self.cancelled:
                break
            if self.delay:
                # wait in small steps so cancel() is honoured promptly
                end = time.monotonic() + self.delay
                while not self.cancelled and time.monotonic() < end:
                    time.sleep(min(0.01, self.delay))
                if self.cancelled:
                    break
            sent.append(chunk)
            yield chunk
        if self.cancelled:
            self.cancelled_prompts.append(prompt)
        # A cancelled reply stays in the history as far as it got, which is
        # what a real conversation would remember.
        self.history.append((prompt, "".join(sent)))

    def _reset(self):
        self.history = []
        self.conversations += 1
