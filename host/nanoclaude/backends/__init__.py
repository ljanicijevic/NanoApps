"""Pluggable Claude backends for the NanoClaude daemon.

    from nanoclaude.backends import get_backend
    backend = get_backend("claude")          # or "api", "mock"
    for chunk in backend.stream("Hello"):
        ...

Names: ``mock``; ``claude`` (aliases ``claude-code``, ``claude_code``):
Claude Code in headless mode with this machine's login; ``api`` (alias
``anthropic``): the Anthropic API with ``ANTHROPIC_API_KEY``.
"""

from .base import SYSTEM_PROMPT, Backend, BackendError

__all__ = ["Backend", "BackendError", "SYSTEM_PROMPT", "get_backend", "BACKENDS"]

BACKENDS = ("mock", "claude", "api")

_ALIASES = {
    "mock": "mock",
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "api": "api",
    "anthropic": "api",
}


def get_backend(name="claude", **options):
    """Create a backend by name. Options go to the backend's constructor."""
    key = _ALIASES.get(str(name).strip().lower())
    if key == "mock":
        from .mock import MockBackend
        return MockBackend(**options)
    if key == "claude":
        from .claude_code import ClaudeCodeBackend
        return ClaudeCodeBackend(**options)
    if key == "api":
        from .anthropic_api import AnthropicApiBackend
        return AnthropicApiBackend(**options)
    raise BackendError("unknown backend %r (choose from: %s)" % (name, ", ".join(BACKENDS)))
