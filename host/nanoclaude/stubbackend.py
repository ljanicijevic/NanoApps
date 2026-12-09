"""The daemon's built-in stand-in for ``--backend mock``.

Used only when ``host/nanoclaude/backends`` (#5) is not installed. It follows
the Backend interface the daemon codes against (stream, cancel, reset) and
never touches the network or ``claude``.
"""

from __future__ import annotations

import threading


class StubBackend:
    """Echoes the prompt back in a few chunks and counts the turns."""

    name = "built-in stub"

    def __init__(self):
        self.history: list[str] = []
        self.cancelled = threading.Event()

    def stream(self, prompt: str):
        self.cancelled.clear()
        self.history.append(prompt)
        reply = f"Stub reply {len(self.history)}: you said \"{prompt}\"."
        for word in reply.split(" "):
            if self.cancelled.is_set():
                return
            yield word + " "

    def cancel(self) -> None:
        self.cancelled.set()

    def reset(self) -> None:
        self.history.clear()
