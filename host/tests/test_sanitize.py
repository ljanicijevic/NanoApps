"""Tests for host/nanoclaude/sanitize.py, the streaming text sanitiser.

Run from the repo root:
    python3 -m unittest discover -s host/tests -t host
"""

import random
import time
import unittest

from nanoclaude.sanitize import (
    DEFAULT_ALLOWED,
    LINK_TEXT_MAX,
    LOOKAHEAD,
    StreamSanitizer,
    map_char,
    sanitize,
    sanitize_stream,
)

BULLET = "• "
ASCII_ONLY = frozenset(chr(c) for c in range(0x20, 0x7F))

SAMPLES = [
    "# Title\n\nSome **bold** and *italic* and __strong__ and _em_ text.",
    "Here’s a list:\n- one\n* two\n+ three\n  - nested\n• dot\n1. first\n2) second",
    "Use `code_with*stars*` and ``double `tick` span`` inline.",
    "Before\n```python\ndef f(x):\n\treturn x ** 2  # **not bold**\n```\nAfter",
    "~~~\nraw [x](y) *z*\n~~~\nand ~~struck~~ but ~5 and a~b",
    "See [the docs](https://example.com/a_(b)?q=1) and ![alt text](img.png).",
    "Not links: [1], arr[0], [a] (b), [open\nnext line] and a lone [ bracket.",
    "> quoted **text**\n> > nested\n>=5 is not a quote",
    "Rule below\n\n---\n\n* * *\n___\nSetext\n======\nend",
    "Escapes: \\*not em\\* \\_x\\_ \\# \\[y\\](z) back\\slash",
    "Café naïve Ærø Łódź straße — “quotes” … ½ 20°C",
    "Emoji \U0001F600 ❤️ family \U0001F468‍\U0001F469‍\U0001F467 CJK 中文 é ñ",
    "math 2 * 3 = 6, a*b, snake_case_name, 5 * x * y, *unclosed emphasis and `unclosed code",
    "Tabs\tand nbsp thin\r\nCRLF line\r\n\r\n\r\n\r\nafter blank lines\n\n\n",
    "###### six\n####### seven\n#hashtag\n#\nC# and F#",
    "Mixed **bold [link](u) inside** and [**bold link**](v) and [`code`](w)",
    "**" + "x" * 30 + "** " + "*" * 70 + " end",
    "[" + "long " * 30 + "](never)",
    "Nested [a [b [c](u1)](u2)](u3) and [x [y] z](w) then ] (v)",
]


def split_feed(text, cuts, as_bytes=False):
    s = StreamSanitizer()
    data = text.encode("utf-8") if as_bytes else text
    out = []
    prev = 0
    for c in list(cuts) + [len(data)]:
        out.append(s.feed(data[prev:c]))
        prev = c
    out.append(s.flush())
    return "".join(out)


class TestMarkdown(unittest.TestCase):
    def check(self, src, want):
        self.assertEqual(sanitize(src), want)

    def test_headings(self):
        self.check("# Title\n## Sub title\n###### Six", "Title\nSub title\nSix")
        self.check("####### seven", "####### seven")
        self.check("#hashtag and C#", "#hashtag and C#")

    def test_emphasis(self):
        self.check("**bold** *it* ***both*** __b__ _i_ ~~s~~", "bold it both b i s")
        self.check("2 * 3 and a*b and snake_case", "2 * 3 and a*b and snake_case")
        self.check("**Note:** done", "Note: done")
        self.check("single ~ tilde and ~5", "single ~ tilde and ~5")

    def test_inline_code(self):
        self.check("run `ls -la` now", "run ls -la now")
        self.check("`a*b*c` and `__x__`", "a*b*c and __x__")
        self.check("``has ` tick``", "has ` tick")

    def test_code_fences(self):
        self.check("Intro\n```python\nx = 1\n  y = [a](b)\n```\nOutro",
                   "Intro\n\nx = 1\n  y = [a](b)\n\nOutro")
        self.check("~~~\ncode\n~~~", "code")
        self.check("```\nunterminated *fence*", "unterminated *fence*")
        self.check("```\n\tindented\n```", "  indented")

    def test_links_and_images(self):
        self.check("see [docs](https://x.y/a_(b)) now", "see docs now")
        self.check("![a cat](cat.png)!", "a cat!")
        self.check("[**bold**](u)", "bold")
        self.check("arr[0] and [1] and [a] (b)", "arr[0] and [1] and [a] (b)")
        self.check("wow! [x](y)", "wow! x")

    def test_lists(self):
        b = BULLET
        self.check("- a\n* b\n+ c\n• d", "%sa\n%sb\n%sc\n%sd" % (b, b, b, b))
        self.check("  - nested", b + "nested")
        self.check("1. one\n2) two", "1. one\n2) two")
        self.check("-5 degrees", "-5 degrees")
        self.check("- [ ] task", b + "[ ] task")

    def test_list_bullet_without_font_support(self):
        s = StreamSanitizer(allowed=ASCII_ONLY)
        self.assertEqual(s.feed("- a\n• b") + s.flush(), "- a\n- b")

    def test_quotes_rules_escapes(self):
        self.check("> quoted\n> > twice", "quoted\ntwice")
        self.check(">=5", ">=5")
        self.check("a\n\n---\n\nb", "a\n\nb")
        self.check("Title\n=====\nbody", "Title\n\nbody")
        self.check("\\*x\\* \\[y\\] a\\b", "*x* [y] a\\b")

    def test_whitespace(self):
        self.check("\n\n\nhi\n\n\n\nthere\n\n", "hi\n\nthere")
        self.check("a\r\nb\r\n", "a\nb")
        self.check("    indented text", "indented text")


class TestCharacters(unittest.TestCase):
    def test_default_allowed_set(self):
        for c in range(0x20, 0x7F):
            self.assertIn(chr(c), DEFAULT_ALLOWED)
        self.assertIn("°", DEFAULT_ALLOWED)
        self.assertIn("•", DEFAULT_ALLOWED)
        self.assertEqual(len(DEFAULT_ALLOWED), 95 + 2)

    def test_mappings(self):
        cases = {
            "‘x’": "'x'", "“x”": '"x"', "a–b": "a-b",
            "a—b": "a--b", "wait…": "wait...", "a b": "a b",
            "café": "cafe", "Ångström": "Angstrom", "naïve": "naive",
            "straße": "strasse", "Æø": "AEo", "Łódź": "Lodz",
            "é": "e", "½": "1/2", "ﬁne": "fine", "x²": "x2",
            "ＡＢ": "AB", "zero​width": "zerowidth", "20°C": "20°C",
            "\U0001F600": "?", "❤️": "?", "中文": "??",
            "a→b": "a->b", "\x07bell": "bell",
        }
        for src, want in cases.items():
            self.assertEqual(sanitize(src), want, repr(src))

    def test_output_only_uses_allowed_characters(self):
        text = "".join(chr(c) for c in range(0x0, 0x3000) if not 0xD800 <= c <= 0xDFFF)
        out = sanitize(text)
        self.assertTrue(set(out) <= DEFAULT_ALLOWED | {"\n"}, set(out) - DEFAULT_ALLOWED)

    def test_allowed_set_is_a_parameter(self):
        wide = DEFAULT_ALLOWED | {"é"}
        self.assertEqual(sanitize("café è", allowed=wide), "café e")
        self.assertEqual(sanitize("20°", allowed=ASCII_ONLY), "20deg")
        self.assertEqual(sanitize("\U0001F600", replacement="*"), "*")
        self.assertEqual(map_char("’"), "'")

    def test_invalid_utf8_bytes(self):
        s = StreamSanitizer()
        self.assertEqual(s.feed(b"ok \xff\xfe end") + s.flush(), "ok ?? end")
        s = StreamSanitizer()
        self.assertEqual(s.feed(b"cut \xe2\x80") + s.flush(), "cut ?")


class TestChunkBoundaries(unittest.TestCase):
    def test_every_single_split_str_and_bytes(self):
        for text in SAMPLES:
            want = sanitize(text)
            for p in range(len(text) + 1):
                self.assertEqual(split_feed(text, [p]), want, (text, p))
            data = text.encode("utf-8")
            for p in range(len(data) + 1):
                self.assertEqual(split_feed(text, [p], as_bytes=True), want, (text, p))

    def test_every_pair_of_splits(self):
        for text in SAMPLES[:6]:
            want = sanitize(text)
            for p in range(len(text) + 1):
                for q in range(p, len(text) + 1):
                    self.assertEqual(split_feed(text, [p, q]), want, (text, p, q))

    def test_one_character_and_one_byte_at_a_time(self):
        for text in SAMPLES:
            want = sanitize(text)
            self.assertEqual(split_feed(text, range(1, len(text))), want)
            n = len(text.encode("utf-8"))
            self.assertEqual(split_feed(text, range(1, n), as_bytes=True), want)

    def test_random_multi_splits(self):
        rng = random.Random(5)
        text = "\n".join(SAMPLES)
        want = sanitize(text)
        data = text.encode("utf-8")
        for _ in range(300):
            k = rng.randint(1, 40)
            cuts = sorted(rng.sample(range(len(data) + 1), k))
            self.assertEqual(split_feed(text, cuts, as_bytes=True), want)

    def test_sanitize_stream_helper(self):
        text = SAMPLES[0]
        chunks = [text[i:i + 3] for i in range(0, len(text), 3)]
        out = list(sanitize_stream(chunks))
        self.assertTrue(all(out))
        self.assertEqual("".join(out), sanitize(text))


class TestHoldBack(unittest.TestCase):
    def test_does_not_wait_for_closing_markers(self):
        for src, want in [
            ("**never closed and then a long tail of words", "never closed and then a long tail of words"),
            ("`code that never closes and more words", "code that never closes and more words"),
            ("```\ncode in a fence that never closes", "code in a fence that never closes"),
            ("plain text streams through at once", "plain text streams through at once"),
        ]:
            s = StreamSanitizer()
            got = s.feed(src + " ")
            self.assertEqual(got.rstrip(), want, src)

    def test_bracket_is_released_after_bound(self):
        s = StreamSanitizer()
        got = s.feed("[" + "x" * (LINK_TEXT_MAX + 5))
        self.assertTrue(got.startswith("[xxx"), got)
        s = StreamSanitizer()
        self.assertEqual(s.feed("a [b\nc "), "a [b\nc ")

    def test_held_back_input_is_bounded(self):
        bound = max(LINK_TEXT_MAX + 2, LOOKAHEAD + 1)
        text = "\n".join(SAMPLES) * 2
        s = StreamSanitizer()
        for ch in text:
            s.feed(ch)
            self.assertLessEqual(len(s._buf), bound)

    def test_flush_releases_everything(self):
        for src, want in [("a [b", "a [b"), ("x\\", "x\\"), ("y **", "y **"), ("y **z", "y z"),
                          ("end!", "end!"), ("- ", BULLET), ("#", "")]:
            s = StreamSanitizer()
            self.assertEqual(s.feed(src) + s.flush(), want, src)

    def test_trailing_newlines_held_then_dropped(self):
        s = StreamSanitizer()
        self.assertEqual(s.feed("line\n"), "line")
        self.assertEqual(s.feed("next"), "\nnext")
        self.assertEqual(s.feed("\n\n\n"), "")
        self.assertEqual(s.flush(), "")

    def test_nested_links_do_not_leak_urls(self):
        self.assertEqual(sanitize("[a [b [c](u1)](u2)](u3)"), "[a [b c]]")
        self.assertEqual(sanitize("x [p [q](r) and] (y)"), "x [p q and] (y)")

    def test_cost_is_linear_however_input_arrives(self):
        # One huge chunk full of links used to be quadratic (85 s for 1 MB).
        # Compare a single feed with the same text fed in small chunks; both
        # are linear now, so the ratio stays small on any machine.
        for unit in ("[a](b) ", "![a](b) ", "**x** ", "[" * 3 + "x "):
            text = unit * (200000 // len(unit))

            def whole():
                s = StreamSanitizer()
                s.feed(text)
                s.flush()

            def streamed():
                s = StreamSanitizer()
                for i in range(0, len(text), 64):
                    s.feed(text[i:i + 64])
                s.flush()
            # Best of 3 each; quadratic behaviour was ~70x slower here, so a
            # loose bound still catches it on a loaded machine.
            t_whole = min(self._time(whole) for _ in range(3))
            t_stream = min(self._time(streamed) for _ in range(3))
            self.assertLess(t_whole, 5 * t_stream + 1.0, (unit, t_whole, t_stream))

    @staticmethod
    def _time(fn):
        t0 = time.perf_counter()
        fn()
        return time.perf_counter() - t0

    def test_feed_after_flush_and_reset(self):
        s = StreamSanitizer()
        s.feed("a")
        s.flush()
        with self.assertRaises(ValueError):
            s.feed("b")
        s.reset()
        self.assertEqual(s.feed("**c**") + s.flush(), "c")


if __name__ == "__main__":
    unittest.main()
