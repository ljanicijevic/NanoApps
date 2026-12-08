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
"""

import os
import threading

from .base import SYSTEM_PROMPT, Backend, BackendError

__all__ = ["AnthropicApiBackend", "DEFAULT_MODEL"]

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "low"
DEFAULT_MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"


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

    def reset(self):
        self.messages = []

    def close(self):
        self.cancel()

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

    def build_request(self):
        req = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": self.system_prompt,
            "messages": list(self.messages),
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
        self.messages.append({"role": "user", "content": prompt})
        completed = False
        try:
            try:
                manager = client.beta.messages.stream(**self.build_request())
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
            self.messages.append({"role": "assistant", "content": final.content})
            completed = True
        finally:
            if not completed and self.messages and self.messages[-1].get("role") == "user":
                self.messages.pop()

    def _cancel(self):
        with self._stream_lock:
            stream = self._stream_obj
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
