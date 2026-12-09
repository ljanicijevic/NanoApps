"""Tests for the backend factory, the Backend base class and the mock backend.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host
"""

import os
import threading
import time
import unittest
from unittest import mock

from nanoclaude.backends import SYSTEM_PROMPT, Backend, BackendError, get_backend
from nanoclaude.backends.mock import MockBackend


class TestFactory(unittest.TestCase):
    def test_names(self):
        self.assertIsInstance(get_backend("mock"), MockBackend)
        self.assertIsInstance(get_backend("MOCK", chunk_size=3), MockBackend)
        from nanoclaude.backends.claude_code import ClaudeCodeBackend
        from nanoclaude.backends.anthropic_api import AnthropicApiBackend
        for name in ("claude", "claude-code", "claude_code"):
            b = get_backend(name, claude_path="/nonexistent/claude")
            self.assertIsInstance(b, ClaudeCodeBackend)
            b.close()
        for name in ("api", "anthropic"):
            self.assertIsInstance(get_backend(name), AnthropicApiBackend)

    def test_unknown_name(self):
        with self.assertRaises(BackendError) as cm:
            get_backend("gpt")
        self.assertIn("unknown backend", str(cm.exception))

    def test_all_backends_implement_interface(self):
        for name in ("mock", "claude", "api"):
            b = get_backend(name)
            self.assertIsInstance(b, Backend)
            for meth in ("stream", "cancel", "reset"):
                self.assertTrue(callable(getattr(b, meth)))
            b.close()


class TestSystemPrompt(unittest.TestCase):
    def test_asks_for_short_plain_text_for_the_screen(self):
        p = SYSTEM_PROMPT.lower()
        self.assertIn("240 x 432", p)
        self.assertIn("plain text", p)
        self.assertIn("no markdown", p.replace("do not use markdown", "no markdown"))
        self.assertIn("ascii", p)
        self.assertIn("short", p)
        self.assertIn("few short paragraphs", p)
        self.assertTrue(all(ord(c) < 128 for c in SYSTEM_PROMPT))


class TestMock(unittest.TestCase):
    def test_scripted_multi_turn_conversation_in_chunks(self):
        b = MockBackend(script=["Hello there, friend.", ["Second ", "reply."]],
                        chunk_size=5, sanitize=False)
        first = list(b.stream("hi"))
        self.assertEqual(first, ["Hello", " ther", "e, fr", "iend."])
        second = list(b.stream("and again"))
        self.assertEqual(second, ["Second ", "reply."])
        self.assertEqual(b.prompts, ["hi", "and again"])
        self.assertEqual(b.history, [("hi", "Hello there, friend."),
                                     ("and again", "Second reply.")])

    def test_history_in_context_and_reset(self):
        b = MockBackend(chunk_size=4)
        one = "".join(b.stream("my name is Ada"))
        two = "".join(b.stream("what is my name?"))
        self.assertEqual(one, "Mock reply 1 to: my name is Ada")
        self.assertIn("what is my name?", two)
        self.assertIn("before that you said: my name is Ada", two)
        b.reset()
        three = "".join(b.stream("what is my name?"))
        self.assertEqual(three, "Mock reply 1 to: what is my name?")
        self.assertEqual(b.conversations, 1)
        self.assertEqual(b.prompts, ["my name is Ada", "what is my name?", "what is my name?"])

    def test_callable_script_sees_history(self):
        seen = []

        def reply(prompt, history):
            seen.append(list(history))
            return "ok " + prompt
        b = MockBackend(script=[reply, reply], sanitize=False)
        list(b.stream("a"))
        list(b.stream("b"))
        self.assertEqual(seen, [[], [("a", "ok a")]])

    def test_scripted_error(self):
        b = MockBackend(script=[BackendError("Claude is unreachable"), "fine"])
        with self.assertRaises(BackendError) as cm:
            list(b.stream("x"))
        self.assertEqual(str(cm.exception), "Claude is unreachable")
        self.assertEqual("".join(b.stream("y")), "fine")
        self.assertEqual(b.prompts, ["x", "y"])

    def test_cancel_mid_stream_same_thread(self):
        b = MockBackend(script=["abcdefghijklmnopqrstuvwxyz"], chunk_size=2, sanitize=False)
        got = []
        for chunk in b.stream("go"):
            got.append(chunk)
            if len(got) == 3:
                b.cancel()
        self.assertEqual(got, ["ab", "cd", "ef"])
        self.assertEqual(b.cancelled_prompts, ["go"])

    def test_cancel_from_another_thread_ends_promptly(self):
        b = MockBackend(script=["x" * 1000], chunk_size=1, delay=0.05)
        got = []
        t0 = time.monotonic()
        threading.Timer(0.2, b.cancel).start()
        for chunk in b.stream("slow"):
            got.append(chunk)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertLess(len("".join(got)), 1000)
        # the next prompt is not affected by the earlier cancel
        b.script = ["next"]
        b.delay = 0
        self.assertEqual("".join(b.stream("again")), "next")

    def test_sanitises_by_default(self):
        b = MockBackend(script=["**Bold** “quote”\n- item"], chunk_size=3)
        self.assertEqual("".join(b.stream("x")), 'Bold "quote"\n• item')

    def test_one_reply_at_a_time(self):
        b = MockBackend(script=["aaaa", "bbbb"], chunk_size=1, sanitize=False)
        g1 = b.stream("one")
        next(g1)
        with self.assertRaises(BackendError):
            list(b.stream("two"))
        g1.close()

    def test_non_text_prompt(self):
        with self.assertRaises(BackendError):
            list(MockBackend().stream(b"bytes"))

    def test_empty_prompt(self):
        b = MockBackend()
        for p in ("", "   ", "\n\t"):
            with self.assertRaises(BackendError) as cm:
                list(b.stream(p))
            self.assertIn("empty", str(cm.exception))
        self.assertEqual(b.prompts, [])


class TestBaseContract(unittest.TestCase):
    def test_cancel_before_first_read_is_not_lost(self):
        b = MockBackend(script=["never sent"])
        gen = b.stream("x")
        b.cancel()
        self.assertEqual(list(gen), [])
        self.assertEqual(b.prompts, [])
        # the next reply is unaffected
        self.assertEqual("".join(b.stream("y")), "never sent")

    def test_other_exceptions_become_backend_errors(self):
        b = MockBackend(script=[RuntimeError("boom"), KeyError("k")])
        for want in ("RuntimeError: boom", "KeyError"):
            with self.assertRaises(BackendError) as cm:
                list(b.stream("x"))
            self.assertIn(want, str(cm.exception))
            self.assertIn("mock backend failed", str(cm.exception))

    def test_exception_message_never_contains_the_api_key(self):
        key = "sk-ant-test-0000-not-a-real-key"
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": key}):
            b = MockBackend(script=[RuntimeError("leaked " + key)])
            with self.assertRaises(BackendError) as cm:
                list(b.stream("x"))
        self.assertNotIn(key, str(cm.exception))

    def test_timeout(self):
        b = MockBackend(script=["x" * 100], chunk_size=1, delay=0.05, timeout=0.3)
        t0 = time.monotonic()
        with self.assertRaises(BackendError) as cm:
            list(b.stream("slow"))
        self.assertLess(time.monotonic() - t0, 2)
        self.assertIn("within 0.3 s", str(cm.exception))
        b.script = ["quick"]
        b.delay = 0
        self.assertEqual("".join(b.stream("again")), "quick")

    def test_reset_during_reply_cancels_it(self):
        b = MockBackend(script=["abcdefgh"], chunk_size=1, sanitize=False)
        gen = b.stream("x")
        self.assertEqual(next(gen), "a")
        b.reset()
        self.assertEqual(list(gen), [])
        self.assertEqual(b.conversations, 1)


if __name__ == "__main__":
    unittest.main()
