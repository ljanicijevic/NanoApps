"""The Anthropic API through the ``anthropic`` Python SDK (optional import).

The API key is read from ``ANTHROPIC_API_KEY`` in the environment only. It
is never logged, echoed, written to disk or sent to the device, and it is
scrubbed from every error message.

Model and request shape follow the ``claude-api`` skill (models table cached
2026-11-03): the default model is ``claude-opus-5-5``, with
``output_config.effort`` ``low`` (short chat replies; thinking cannot be
turned off on this model, so effort is the latency control) and the
server-side refusal fallback (``fallbacks: "default"`` with the
``server-side-fallback-2026-07-01`` beta), streamed with
``client.beta.messages.stream(...)`` and read through ``text_stream``.

The API is stateless, so the backend keeps the conversation: after each
completed reply it appends the final message's content blocks (not just the
text) as the assistant turn and sends the whole history next time.
``reset()`` empties it. A cancelled or failed turn is dropped from the
history so user and assistant turns keep alternating.

After a mid-stream server-side fallback the final content contains a
``fallback`` block. Following the skill (model-migration, "Echoing fallback
turns back"), blocks before the last ``fallback`` block are echoed only if
they are ``text`` blocks, ``fallback`` blocks, or server-tool blocks whose
``server_tool_use`` and result are both present; ``thinking``,
``redacted_thinking``, ``tool_use``, an unpaired ``server_tool_use`` and any
unrecognised block type before the boundary are dropped. The ``fallback``
blocks stay where they were, and everything after the last one is kept.

Minimum SDK: ``anthropic`` 0.120.0, whose changelog (2026-07-24) adds the
"server-side fallbacks default option"; older versions, or a package without
``__version__``, raise ``BackendError``.
"""

import os
import threading

from .base import SYSTEM_PROMPT, Backend, BackendError

__all__ = ["AnthropicApiBackend", "DEFAULT_MODEL"]

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "low"
DEFAULT_MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MIN_SDK_VERSION = (0, 120, 0)


def _parse_version(text):
    parts = []
    for piece in str(text).split(".")[:3]:
        digits = ""
        for ch in piece:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            return None
        parts.append(int(digits))
    return tuple(parts) if len(parts) == 3 else None


def _btype(block):
    return block.get("type") if isinstance(block, dict) else getattr(block, "type", None)


def _battr(block, name):
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def _is_server_result(t):
    return isinstance(t, str) and t.endswith("_tool_result") and t != "tool_result"


def history_content(content):
    """The content blocks to echo back as the assistant turn (see the module
    docstring for the fallback rule)."""
    content = list(content or [])
    last = None
    for i, block in enumerate(content):
        if _btype(block) == "fallback":
            last = i
    if last is None:
        return content
    before = content[:last]
    uses = {_battr(b, "id") for b in before if _btype(b) == "server_tool_use"}
    results = {_battr(b, "tool_use_id") for b in before if _is_server_result(_btype(b))}
    paired = (uses & results) - {None}
    kept = []
    for b in before:
        t = _btype(b)
        if t in ("text", "fallback"):
            kept.append(b)
        elif t == "server_tool_use" and _battr(b, "id") in paired:
            kept.append(b)
        elif _is_server_result(t) and _battr(b, "tool_use_id") in paired:
            kept.append(b)
    return kept + content[last:]


class AnthropicApiBackend(Backend):
    name = "api"

    def __init__(self, model=DEFAULT_MODEL, effort=DEFAULT_EFFORT,
                 max_tokens=DEFAULT_MAX_TOKENS, system_prompt=SYSTEM_PROMPT,
                 fallbacks=True, client=None, sdk=None, **kw):
        super().__init__(**kw)
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.system_prompt = system_prompt
        self.fallbacks = fallbacks
        self._client = client
        self._sdk = sdk
        self._key = None
        self._stream_obj = None
        self._stream_lock = threading.Lock()
        self.messages = []

    def __repr__(self):
        return "AnthropicApiBackend(model=%r)" % self.model

    def _reset(self):
        # a new list: a reply still finishing writes to the old one
        self.messages = []

    # -- setup ------------------------------------------------------------

    def _load_sdk(self):
        if self._sdk is None:
            try:
                import anthropic
            except ImportError:
                raise BackendError(
                    "The 'anthropic' Python package is not installed, so the "
                    "api backend cannot run. Use the claude backend, or "
                    "install the package in a virtual environment.") from None
            self._sdk = anthropic
        version = _parse_version(getattr(self._sdk, "__version__", ""))
        if version is None or version < MIN_SDK_VERSION:
            raise BackendError(
                "The installed 'anthropic' package (version %s) is too old for "
                "the api backend; it needs %s or later." % (
                    getattr(self._sdk, "__version__", "unknown"),
                    ".".join(map(str, MIN_SDK_VERSION))))
        return self._sdk

    def _get_client(self):
        sdk = self._load_sdk()
        if self._client is None:
            key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if not key:
                raise BackendError(
                    "ANTHROPIC_API_KEY is not set in the daemon's environment.")
            self._key = key
            self._client = sdk.Anthropic(api_key=key)
        return sdk, self._client

    def _scrub(self, text):
        text = " ".join(str(text).split())
        key = self._key or os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if key:
            text = text.replace(key, "[redacted]")
        return text[:200]

    def _error(self, sdk, exc):
        def is_(name):
            cls = getattr(sdk, name, None)
            return isinstance(cls, type) and isinstance(exc, cls)
        if is_("AuthenticationError"):
            return BackendError("The Anthropic API rejected the API key.")
        if is_("PermissionDeniedError"):
            return BackendError("The API key may not use this model.")
        if is_("NotFoundError"):
            return BackendError("Unknown model %s." % self.model)
        if is_("RateLimitError"):
            return BackendError("Rate limited by the Anthropic API; try again later.")
        if is_("APIStatusError"):
            status = getattr(exc, "status_code", "?")
            msg = getattr(exc, "message", "") or ""
            return BackendError("Anthropic API error %s: %s" % (status, self._scrub(msg)))
        if is_("APIConnectionError"):
            return BackendError("Could not reach the Anthropic API (network error).")
        return BackendError("Anthropic API call failed: %s" % self._scrub(
            "%s: %s" % (type(exc).__name__, exc)))

    def build_request(self, messages=None):
        req = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": self.system_prompt,
            "messages": list(self.messages if messages is None else messages),
        }
        if self.effort:
            req["output_config"] = {"effort": self.effort}
        if self.fallbacks:
            req["betas"] = [FALLBACK_BETA]
            req["fallbacks"] = "default"
        return req

    # -- streaming --------------------------------------------------------

    def _stream(self, prompt):
        sdk, client = self._get_client()
        msgs = self.messages  # reset() swaps in a new list; this turn keeps its own
        msgs.append({"role": "user", "content": prompt})
        completed = False
        try:
            try:
                manager = client.beta.messages.stream(**self.build_request(msgs))
                with manager as stream:
                    with self._stream_lock:
                        self._stream_obj = stream
                    if self.cancelled:
                        stream.close()
                        return
                    for text in stream.text_stream:
                        if self.cancelled:
                            return
                        if text:
                            yield text
                    if self.cancelled:
                        return
                    final = stream.get_final_message()
            except BackendError:
                raise
            except Exception as exc:
                if self.cancelled:
                    return
                raise self._error(sdk, exc) from None
            finally:
                with self._stream_lock:
                    self._stream_obj = None
            if getattr(final, "stop_reason", None) == "refusal":
                raise BackendError("Claude declined to answer that.")
            msgs.append({"role": "assistant",
                         "content": history_content(getattr(final, "content", []))})
            completed = True
        finally:
            if not completed and msgs and msgs[-1].get("role") == "user":
                msgs.pop()

    def _cancel(self):
        with self._stream_lock:
            stream = self._stream_obj
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
