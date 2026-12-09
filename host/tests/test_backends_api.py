"""Tests for the API-key backend with the `anthropic` SDK stubbed.

No test needs the `anthropic` package, the network or a real key.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host
"""

import copy
import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from nanoclaude.backends import SYSTEM_PROMPT, BackendError, get_backend
from nanoclaude.backends.anthropic_api import (
    DEFAULT_MODEL,
    FALLBACK_BETA,
    AnthropicApiBackend,
    history_content,
)

FAKE_KEY = "sk-ant-test-0000-not-a-real-key"


def make_sdk(replies=None, error=None, block=None, stop_reason="end_turn",
             version="2.18.0", final_content=None):
    """A stand-in for the `anthropic` module.

    replies: list of chunk lists, one per request.
    error:   exception instance raised when the stream is iterated.
    block:   if true, the first stream stalls after its first chunk until closed.
    version: the module's __version__ (None: attribute absent).
    final_content: content blocks of the final message (default: thinking + text).
    """
    sdk = types.SimpleNamespace()
    if version is not None:
        sdk.__version__ = version

    class APIError(Exception):
        def __init__(self, message="", status_code=None):
            super().__init__(message)
            self.message = message
            self.status_code = status_code

    class APIStatusError(APIError):
        pass

    class AuthenticationError(APIStatusError):
        pass

    class PermissionDeniedError(APIStatusError):
        pass

    class NotFoundError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    class APIConnectionError(APIError):
        pass

    for cls in (APIError, APIStatusError, AuthenticationError, PermissionDeniedError,
                NotFoundError, RateLimitError, APIConnectionError):
        setattr(sdk, cls.__name__, cls)

    sdk.requests = []
    sdk.clients = []
    sdk.streams = []
    replies = list(replies or [])

    class FakeStream:
        def __init__(self, chunks):
            self.chunks = chunks
            self.closed = threading.Event()
            sdk.streams.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

        def close(self):
            self.closed.set()

        @property
        def text_stream(self):
            return self._texts()

        def _texts(self):
            for i, c in enumerate(self.chunks):
                if self.closed.is_set():
                    raise APIConnectionError("stream closed")
                if error is not None:
                    raise error
                yield c
                if block and i == 0 and self is sdk.streams[0]:
                    # like a slow network read: returns once the stream is closed
                    self.closed.wait(60)

        def get_final_message(self):
            text = "".join(self.chunks)
            content = final_content if final_content is not None else [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": text}]
            return types.SimpleNamespace(stop_reason=stop_reason, content=content)

    class Messages:
        def stream(self, **kw):
            sdk.requests.append(copy.deepcopy(kw))
            chunks = replies.pop(0) if replies else ["default ", "reply"]
            return FakeStream(chunks)

    class Anthropic:
        def __init__(self, api_key=None):
            self.api_key = api_key
            self.beta = types.SimpleNamespace(messages=Messages())
            sdk.clients.append(self)

    sdk.Anthropic = Anthropic
    return sdk


class ApiCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": FAKE_KEY})
        patcher.start()
        self.addCleanup(patcher.stop)


class TestSetup(ApiCase):
    def test_missing_key(self):
        sdk = make_sdk()
        with mock.patch.dict(os.environ, {}, clear=True):
            b = AnthropicApiBackend(sdk=sdk)
            with self.assertRaises(BackendError) as cm:
                list(b.stream("hi"))
        self.assertIn("ANTHROPIC_API_KEY is not set", str(cm.exception))
        self.assertEqual(sdk.clients, [])

    def test_missing_package(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            b = get_backend("api")
            with self.assertRaises(BackendError) as cm:
                list(b.stream("hi"))
        self.assertIn("'anthropic' Python package is not installed", str(cm.exception))

    def test_sdk_version_check(self):
        for version in ("0.119.9", "0.7.3", None, "unknown"):
            b = AnthropicApiBackend(sdk=make_sdk(version=version))
            with self.assertRaises(BackendError) as cm:
                list(b.stream("hi"))
            self.assertIn("too old", str(cm.exception))
            self.assertIn("0.120.0", str(cm.exception))
        for version in ("0.120.0", "1.0.0", "2.18.0", "2.18.0rc1"):
            b = AnthropicApiBackend(sdk=make_sdk(version=version))
            self.assertEqual("".join(b.stream("hi")), "default reply")

    def test_key_comes_from_environment_and_is_not_shown(self):
        sdk = make_sdk()
        b = AnthropicApiBackend(sdk=sdk)
        list(b.stream("hi"))
        self.assertEqual(sdk.clients[0].api_key, FAKE_KEY)
        self.assertNotIn(FAKE_KEY, repr(b))
        self.assertNotIn(FAKE_KEY, str(sdk.requests))

    def test_request_shape(self):
        sdk = make_sdk()
        b = AnthropicApiBackend(sdk=sdk)
        list(b.stream("hi"))
        req = sdk.requests[0]
        self.assertEqual(req["model"], DEFAULT_MODEL)
        self.assertEqual(DEFAULT_MODEL, "claude-opus-5-5")
        self.assertEqual(req["system"], SYSTEM_PROMPT)
        self.assertEqual(req["output_config"], {"effort": "low"})
        self.assertEqual(req["betas"], [FALLBACK_BETA])
        self.assertEqual(req["fallbacks"], "default")
        self.assertGreaterEqual(req["max_tokens"], 4096)
        self.assertNotIn("thinking", req)
        b2 = AnthropicApiBackend(sdk=sdk, model="claude-sonnet-5-5", effort=None,
                                 fallbacks=False)
        list(b2.stream("hi"))
        req = sdk.requests[1]
        self.assertEqual(req["model"], "claude-sonnet-5-5")
        self.assertNotIn("output_config", req)
        self.assertNotIn("fallbacks", req)
        self.assertNotIn("betas", req)


class TestConversation(ApiCase):
    def test_streams_chunks_and_sanitises(self):
        sdk = make_sdk(replies=[["**Hello** ", "“world”"]])
        b = AnthropicApiBackend(sdk=sdk)
        self.assertEqual("".join(b.stream("hi")), 'Hello "world"')
        sdk = make_sdk(replies=[["**Hello** ", "world"]])
        b = AnthropicApiBackend(sdk=sdk, sanitize=False)
        self.assertEqual(list(b.stream("hi")), ["**Hello** ", "world"])

    def test_second_prompt_carries_the_first(self):
        sdk = make_sdk(replies=[["Nice to meet you, Ada."], ["Ada."]])
        b = AnthropicApiBackend(sdk=sdk)
        list(b.stream("my name is Ada"))
        list(b.stream("what is my name?"))
        first, second = sdk.requests
        self.assertEqual(first["messages"], [{"role": "user", "content": "my name is Ada"}])
        msgs = second["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[0]["content"], "my name is Ada")
        # the assistant turn is the final message's content blocks, unchanged
        self.assertEqual(msgs[1]["content"][1], {"type": "text", "text": "Nice to meet you, Ada."})
        self.assertEqual(msgs[1]["content"][0]["type"], "thinking")
        self.assertEqual(msgs[2]["content"], "what is my name?")

    def test_history_after_mid_stream_fallback(self):
        content = [
            {"type": "thinking", "thinking": "", "signature": "a"},
            {"type": "redacted_thinking", "data": "x"},
            {"type": "text", "text": "Part one. "},
            {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
            {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}},
            {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []},
            {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {}},
            {"type": "mystery_internal", "x": 1},
            {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
            {"type": "thinking", "thinking": "", "signature": "b"},
            {"type": "text", "text": "Part two."},
        ]
        sdk = make_sdk(replies=[["Part one. ", "Part two."]], final_content=content)
        b = AnthropicApiBackend(sdk=sdk)
        list(b.stream("q"))
        kept = b.messages[1]["content"]
        self.assertEqual([blk["type"] for blk in kept],
                         ["text", "server_tool_use", "web_search_tool_result",
                          "fallback", "thinking", "text"])
        self.assertEqual(kept[1]["id"], "s1")
        # two fallback blocks: the boundary is the last one; earlier ones stay
        two = [{"type": "thinking"}, {"type": "fallback", "n": 1}, {"type": "thinking"},
               {"type": "text", "text": "t"}, {"type": "fallback", "n": 2},
               {"type": "text", "text": "u"}]
        self.assertEqual(history_content(two), [two[1], two[3], two[4], two[5]])
        # no fallback: unchanged
        plain = [{"type": "thinking"}, {"type": "text", "text": "x"}]
        self.assertEqual(history_content(plain), plain)
        # SDK objects instead of dicts
        objs = [types.SimpleNamespace(type="thinking"), types.SimpleNamespace(type="fallback"),
                types.SimpleNamespace(type="text", text="y")]
        self.assertEqual(history_content(objs), objs[1:])

    def test_reset_during_reply(self):
        sdk = make_sdk(replies=[["first ", "second"]], block=True)
        b = AnthropicApiBackend(sdk=sdk, sanitize=False)
        gen = b.stream("old conversation")
        self.assertEqual(next(gen), "first ")
        b.reset()
        self.assertEqual(list(gen), [])
        self.assertEqual(b.messages, [])
        list(b.stream("new"))
        self.assertEqual(sdk.requests[1]["messages"], [{"role": "user", "content": "new"}])

    def test_reset_starts_fresh(self):
        sdk = make_sdk()
        b = AnthropicApiBackend(sdk=sdk)
        list(b.stream("one"))
        list(b.stream("two"))
        b.reset()
        list(b.stream("three"))
        self.assertEqual(sdk.requests[2]["messages"], [{"role": "user", "content": "three"}])

    def test_cancel_closes_the_stream_and_returns_promptly(self):
        sdk = make_sdk(replies=[["first ", "second ", "third"]], block=True)
        b = AnthropicApiBackend(sdk=sdk, sanitize=False)
        got = []
        t0 = time.monotonic()
        threading.Timer(0.2, b.cancel).start()
        for chunk in b.stream("long one"):
            got.append(chunk)
        self.assertLess(time.monotonic() - t0, 30)  # the stub stalls 60 s
        self.assertEqual(got, ["first "])
        self.assertTrue(sdk.streams[0].closed.is_set())
        # the cancelled turn is not kept; the next request alternates properly
        list(b.stream("next"))
        self.assertEqual(sdk.requests[1]["messages"], [{"role": "user", "content": "next"}])


class TestErrors(ApiCase):
    def test_error_messages_are_readable_and_never_contain_the_key(self):
        cases = [
            (lambda s: s.AuthenticationError("invalid x-api-key " + FAKE_KEY, 401),
             "rejected the API key"),
            (lambda s: s.RateLimitError("slow down", 429), "Rate limited"),
            (lambda s: s.NotFoundError("model: nope", 404), "Unknown model"),
            (lambda s: s.APIStatusError("overloaded, key " + FAKE_KEY, 529), "error 529"),
            (lambda s: s.APIConnectionError("boom"), "network error"),
            (lambda s: RuntimeError("weird failure with " + FAKE_KEY), "RuntimeError"),
        ]
        for make, expect in cases:
            sdk = make_sdk()
            err = make(sdk)
            sdk_err = make_sdk(error=err)
            # error classes must come from the same module object the backend uses
            for name in ("AuthenticationError", "RateLimitError", "NotFoundError",
                         "APIStatusError", "APIConnectionError", "PermissionDeniedError"):
                setattr(sdk_err, name, getattr(sdk, name))
            b = AnthropicApiBackend(sdk=sdk_err)
            with self.assertRaises(BackendError) as cm:
                list(b.stream("hi"))
            msg = str(cm.exception)
            self.assertIn(expect, msg)
            self.assertNotIn(FAKE_KEY, msg)
            self.assertEqual(b.messages, [])

    def test_refusal(self):
        sdk = make_sdk(replies=[["partial"]], stop_reason="refusal")
        b = AnthropicApiBackend(sdk=sdk)
        with self.assertRaises(BackendError) as cm:
            list(b.stream("hi"))
        self.assertIn("declined", str(cm.exception))
        self.assertEqual(b.messages, [])


if __name__ == "__main__":
    unittest.main()
