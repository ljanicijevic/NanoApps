"""Streaming text sanitiser: turns Claude's reply into plain text the iPod can show.

The app's font renders U+0020..U+007E, U+00B0 (degree sign) and U+2022
(bullet), plus newline. Everything else is mapped to ASCII or replaced.

Markdown is stripped as the text streams:

- headings (``# Title``)            -> ``Title``
- emphasis (``**b**``, ``_i_``, ``~~s~~``) -> markers dropped
- inline code (`` `x` ``)            -> ``x`` (no markdown inside)
- code fences (```` ```lang ````)   -> fence lines dropped, code kept verbatim
- links / images (``[t](url)``)     -> ``t``
- list markers (``-``, ``*``, ``+``, ``•``) -> one bullet (``• `` when the
  font has it, otherwise ``- ``)
- blockquote markers, horizontal rules and setext underlines -> dropped
- backslash escapes (``\\*``)        -> the literal character
- leading indentation outside code -> dropped; runs of blank lines -> one

Usage::

    s = StreamSanitizer()
    for chunk in reply_chunks:          # str or bytes (UTF-8)
        out = s.feed(chunk)
        if out:
            send(out)
    send(s.flush())

The output does not depend on how the input is split into chunks. The
sanitiser is a character transducer whose every decision looks at a bounded
window of input; when a decision needs characters that have not arrived yet
it waits for them, and ``flush()`` decides with what there is. What it may
hold back, and for how long:

- an incomplete UTF-8 sequence (bytes input): at most 3 bytes;
- a marker candidate: the marker run plus one character (``**``, ``###``,
  a backtick run, a ``\\`` escape, a list marker and its space);
- a line that so far consists only of ``-``, ``*``, ``_`` or ``=`` and
  spaces (a horizontal rule candidate): until a different character or the
  end of the line, capped at ``LOOKAHEAD`` characters;
- a ``[`` that may open a link: until ``](``, a newline, another ``[``, or
  ``LINK_TEXT_MAX`` characters, whichever comes first;
- a ``]`` after an unclosed literal ``[`` on the same line: one character,
  to see whether a ``(url)`` follows (it is dropped, so nested links do not
  leak URLs);
- newlines: until the next visible character (trailing newlines at the end
  of a reply are dropped).

It never waits for a closing marker: an unclosed ``**`` or `` ` `` costs
nothing, because emphasis markers are judged by their neighbours only and a
code span ends at the end of its line.

``feed()`` works through its input in slices of ``SLICE`` characters, so the
cost is linear in the input however it is split.
"""

import codecs
import unicodedata

__all__ = [
    "DEFAULT_ALLOWED",
    "LOOKAHEAD",
    "LINK_TEXT_MAX",
    "StreamSanitizer",
    "map_char",
    "sanitize",
    "sanitize_stream",
]

#: Characters the app's font can draw (newline is always allowed).
DEFAULT_ALLOWED = frozenset(chr(c) for c in range(0x20, 0x7F)) | {"°", "•"}

#: Longest marker run or rule line the sanitiser looks at before deciding.
LOOKAHEAD = 64
#: Longest link text (between ``[`` and ``]``) recognised as a link.
LINK_TEXT_MAX = 120
#: ``feed()`` processes its input in slices of at most this many characters,
#: so the cost stays linear however large one chunk is.
SLICE = 1024

_BULLET = "•"
# Private-use character marking "a link URL follows; drop it". Incoming
# copies are replaced before processing, so it can only come from us.
_URL_MARK = "\ue000"
_ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

# Explicit mappings for characters NFKD does not reduce to ASCII.
_TABLE = {
    # quotes and primes
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "′": "'", "‵": "'", "´": "'", "ʼ": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "″": '"', "‶": '"', "«": '"', "»": '"',
    "‹": "'", "›": "'",
    # dashes and minus
    "‐": "-", "‑": "-", "‒": "-", "–": "-",
    "—": "--", "―": "--", "−": "-", "⁃": "-",
    # punctuation and symbols
    "…": "...", "•": "-", "·": "-", "‧": "-",
    "⁄": "/", "∕": "/", "×": "x", "÷": "/",
    "→": "->", "←": "<-", "↔": "<->", "⇒": "=>",
    "≤": "<=", "≥": ">=", "≠": "!=", "≈": "~",
    "±": "+/-", "©": "(c)", "®": "(R)", "™": "(TM)",
    "°": "deg", "€": "EUR", "£": "GBP", "¥": "JPY",
    "¢": "c", "§": "S", "¶": "P", "¡": "!",
    "¿": "?", "✓": "v", "✔": "v", "✗": "x",
    "✘": "x", "●": "-", "◦": "-", "‣": "-",
    # letters without an ASCII decomposition
    "ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE",
    "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O",
    "đ": "d", "Đ": "D", "ð": "d", "Ð": "D",
    "ł": "l", "Ł": "L", "þ": "th", "Þ": "Th",
    "ı": "i", "ħ": "h", "Ħ": "H", "ŧ": "t",
    "Ŧ": "T", "ŋ": "n", "Ŋ": "N", "ĸ": "q",
}


def _map(c, allowed):
    """Map one character; None when it has no representation."""
    if c == "\n" or c in allowed:
        return c
    if c == "\t":
        return " "
    cat = unicodedata.category(c)
    if cat in ("Mn", "Me", "Cf", "Cc", "Cs"):
        # combining marks, zero-width/format characters, controls
        return ""
    if cat == "Zs":
        return " "
    if cat in ("Zl", "Zp"):
        return "\n"
    mapped = _TABLE.get(c)
    if mapped is None:
        d = unicodedata.normalize("NFKD", c)
        d = "".join(x for x in d if not unicodedata.combining(x))
        if not d or d == c:
            return None
        parts = [_map(x, allowed) for x in d]
        if None in parts:
            return None
        mapped = "".join(parts)
    if all(x == "\n" or x in allowed for x in mapped):
        return mapped
    return None


def map_char(c, allowed=DEFAULT_ALLOWED, replacement="?"):
    """Map one character to text the font can draw ('' drops it)."""
    m = _map(c, allowed)
    return replacement if m is None else m


class StreamSanitizer:
    """Incremental markdown stripper and character mapper.

    ``allowed`` is the set of characters the display can draw (newline is
    always allowed); ``replacement`` stands in for anything else.
    """

    def __init__(self, allowed=DEFAULT_ALLOWED, replacement="?"):
        self.allowed = frozenset(allowed)
        self.replacement = replacement
        self.bullet = (_BULLET + " ") if _BULLET in self.allowed else "- "
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._map_cache = {}
        self._reset_state()

    def _reset_state(self):
        self._buf = ""
        self._line_start = True
        self._fence = None          # (char, length) while inside a code fence
        self._skip_line = False     # dropping the rest of a fence line
        self._code_span = 0         # backtick count of the open code span
        self._url_depth = 0         # >0 while dropping a link URL
        self._open_brackets = 0     # literal "[" not yet closed on this line
        self._prev = "\n"           # previous source character
        self._pending_nl = 0        # newlines held until visible text follows
        self._started = False       # emitted anything visible yet
        self._done = False

    def reset(self):
        self._decoder.reset()
        self._reset_state()

    # ---------------------------------------------------------------- API

    def feed(self, chunk):
        """Add a chunk (str, or UTF-8 bytes) and return what is ready."""
        if self._done:
            raise ValueError("sanitiser already flushed; call reset()")
        if isinstance(chunk, (bytes, bytearray)):
            chunk = self._decoder.decode(bytes(chunk))
        if not chunk:
            return ""
        chunk = chunk.replace(_URL_MARK, "\ufffd")
        out = []
        for k in range(0, len(chunk), SLICE):
            self._buf += chunk[k:k + SLICE]
            out.append(self._run(final=False))
        return "".join(out)

    def flush(self):
        """End of reply: decide everything still held back and return it."""
        if self._done:
            return ""
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._buf += tail.replace(_URL_MARK, "\ufffd")
        out = self._run(final=True)
        self._done = True
        return out

    # ----------------------------------------------------------- mapping

    def _emit(self, text, out):
        for c in text:
            m = self._map_cache.get(c)
            if m is None:
                m = map_char(c, self.allowed, self.replacement)
                self._map_cache[c] = m
            for x in m:
                if x == "\n":
                    if self._started and self._pending_nl < 2:
                        self._pending_nl += 1
                else:
                    if self._pending_nl:
                        out.append("\n" * self._pending_nl)
                        self._pending_nl = 0
                    self._started = True
                    out.append(x)

    # -------------------------------------------------------- transducer

    def _run(self, final):
        buf = self._buf
        i = 0
        out = []
        while i < len(buf):
            r = self._step(buf, i, final, out)
            if r is None:
                break
            if isinstance(r, tuple):
                buf, i = r
            else:
                i = r
        self._buf = buf[i:]
        if final:
            self._buf = ""
        return "".join(out)

    @staticmethod
    def _run_end(buf, i, ch):
        j = i
        n = len(buf)
        while j < n and buf[j] == ch and j - i < LOOKAHEAD:
            j += 1
        return j

    def _step(self, buf, i, final, out):
        """Process from buf[i]. Return the next index, (new_buf, index) after
        a splice, or None when more input is needed. State changes only when
        progress is returned."""
        n = len(buf)
        c = buf[i]

        if c == "\r":
            return i + 1

        if c == _URL_MARK:
            self._url_depth = 1
            return i + 1

        if self._url_depth:
            if c == "(":
                self._url_depth += 1
                return i + 1
            if c == ")":
                self._url_depth -= 1
                return i + 1
            if c.isspace():
                self._url_depth = 0
                return i  # not part of the URL; process normally
            return i + 1

        if self._skip_line:
            if c == "\n":
                self._skip_line = False
                return i  # the line break itself is kept
            return i + 1

        if self._line_start:
            return self._line_start_step(buf, i, final, out)

        # ---- inside a line
        if c == "\n":
            self._line_start = True
            self._code_span = 0
            self._open_brackets = 0
            self._prev = "\n"
            self._emit("\n", out)
            return i + 1

        if self._fence is not None:
            self._emit("  " if c == "\t" else c, out)
            self._prev = c
            return i + 1

        if c == "`":
            j = self._run_end(buf, i, "`")
            if j == n and not final and j - i < LOOKAHEAD:
                return None
            run = j - i
            if self._code_span:
                if run == self._code_span:
                    self._code_span = 0
                else:
                    self._emit(buf[i:j], out)
            else:
                self._code_span = run
            self._prev = "`"
            return j

        if self._code_span:
            self._emit(c, out)
            self._prev = c
            return i + 1

        if c == "\\":
            if i + 1 >= n and not final:
                return None
            if i + 1 < n and buf[i + 1] in _ASCII_PUNCT:
                self._emit(buf[i + 1], out)
                self._prev = buf[i + 1]
                return i + 2
            self._emit("\\", out)
            self._prev = "\\"
            return i + 1

        if c in "*_~":
            j = self._run_end(buf, i, c)
            if j == n and not final:
                return None
            nxt = buf[j] if j < n else "\n"
            if self._is_delimiter(c, j - i, self._prev, nxt):
                pass  # drop the markers
            else:
                self._emit(buf[i:j], out)
            self._prev = c
            return j

        if c == "!" or c == "[":
            k = i + 1 if c == "!" else i
            if c == "!":
                if k >= n:
                    if not final:
                        return None
                elif buf[k] == "[":
                    r = self._link(buf, k, final)
                    if r is None:
                        return None
                    if r is not False:
                        text, end = r
                        return buf[:i] + text + _URL_MARK + buf[end:], i
                self._emit("!", out)
                self._prev = "!"
                return i + 1
            r = self._link(buf, i, final)
            if r is None:
                return None
            if r is not False:
                text, end = r
                return buf[:i] + text + _URL_MARK + buf[end:], i
            self._emit("[", out)
            self._open_brackets += 1
            self._prev = "["
            return i + 1

        if c == "]" and self._open_brackets:
            # "](" closing an outer bracket of a nested link: keep the "]",
            # drop the URL
            if i + 1 >= n and not final:
                return None
            self._open_brackets -= 1
            self._emit("]", out)
            self._prev = "]"
            if i + 1 < n and buf[i + 1] == "(":
                self._url_depth = 1
                return i + 2
            return i + 1

        self._emit(" " if c == "\t" else c, out)
        self._prev = c
        return i + 1

    def _line_start_step(self, buf, i, final, out):
        n = len(buf)
        c = buf[i]

        if self._fence is not None:
            fch, flen = self._fence
            j = i
            while j < n and buf[j] == " " and j - i < LOOKAHEAD:
                j += 1
            if j == n and not final:
                return None
            if j < n and buf[j] == fch:
                k = self._run_end(buf, j, fch)
                if k == n and not final and k - j < LOOKAHEAD:
                    return None
                if k - j >= flen:
                    self._fence = None
                    self._skip_line = True
                    self._line_start = False
                    return k
            self._line_start = False
            return i  # an ordinary code line, kept verbatim

        if c in " \t":
            return i + 1  # indentation outside code is dropped
        if c == "\n":
            self._prev = "\n"
            self._open_brackets = 0
            self._emit("\n", out)
            return i + 1

        if c in "`~":
            j = self._run_end(buf, i, c)
            if j == n and not final and j - i < LOOKAHEAD:
                return None
            if j - i >= 3:
                self._fence = (c, j - i)
                self._skip_line = True
                self._line_start = False
                return j

        elif c == "#":
            j = self._run_end(buf, i, "#")
            if j == n and not final:
                return None
            if j - i <= 6 and (j == n or buf[j] in " \t\n"):
                self._line_start = False
                self._prev = " "
                return j + 1 if j < n and buf[j] in " \t" else j

        elif c == ">":
            if i + 1 >= n and not final:
                return None
            if i + 1 >= n or buf[i + 1] in " >\n":
                # stay at line start: "> - item" and "> > x" are handled next
                return i + 2 if i + 1 < n and buf[i + 1] == " " else i + 1

        if c in "-*_=":
            j = i
            count = 0
            while j < n and buf[j] in (c, " ", "\t") and j - i < LOOKAHEAD:
                count += buf[j] == c
                j += 1
            if j == n and not final and j - i < LOOKAHEAD:
                return None
            if count >= 3 and (j == n or buf[j] == "\n" or j - i >= LOOKAHEAD):
                # horizontal rule or setext underline: drop the line's text
                # (its line break is kept)
                self._skip_line = True
                self._line_start = False
                return j

        if c in "-*+" or c == _BULLET:
            if i + 1 >= n and not final:
                return None
            if i + 1 < n and buf[i + 1] in " \t":
                self._emit(self.bullet, out)
                self._line_start = False
                self._prev = " "
                return i + 2

        self._line_start = False
        return i

    @staticmethod
    def _is_delimiter(ch, run, prev, nxt):
        """Whether a run of *, _ or ~ is emphasis markup (judged by its
        neighbours only, CommonMark-style flanking)."""
        prev_space = prev.isspace()
        next_space = nxt.isspace()
        prev_punct = prev in _ASCII_PUNCT or unicodedata.category(prev).startswith("P")
        next_punct = nxt in _ASCII_PUNCT or unicodedata.category(nxt).startswith("P")
        left = not next_space and (not next_punct or prev_space or prev_punct)
        right = not prev_space and (not prev_punct or next_space or next_punct)
        if ch == "~":
            return run >= 2 and (left or right)
        if prev.isalnum() and nxt.isalnum():
            return False  # intraword: 2*3, snake_case
        if ch == "_":
            return (left and (not right or prev_punct)) or (right and (not left or next_punct))
        return left or right

    @staticmethod
    def _link(buf, i, final):
        """buf[i] == '['. Return (text, end_of_'](') when it opens a link,
        False when it does not, None when more input is needed."""
        n = len(buf)
        j = i + 1
        while j < n and j - i <= LINK_TEXT_MAX:
            ch = buf[j]
            if ch == "]":
                break
            if ch in "[\n":
                return False
            j += 1
        else:
            if j - i > LINK_TEXT_MAX:
                return False
            return False if final else None
        if j + 1 >= n:
            return False if final else None
        if buf[j + 1] != "(":
            return False
        return buf[i + 1:j], j + 2


def sanitize(text, allowed=DEFAULT_ALLOWED, replacement="?"):
    """Sanitise a whole reply at once."""
    s = StreamSanitizer(allowed, replacement)
    return s.feed(text) + s.flush()


def sanitize_stream(chunks, allowed=DEFAULT_ALLOWED, replacement="?"):
    """Wrap an iterable of chunks; yield sanitised, non-empty chunks."""
    s = StreamSanitizer(allowed, replacement)
    for chunk in chunks:
        out = s.feed(chunk)
        if out:
            yield out
    out = s.flush()
    if out:
        yield out
