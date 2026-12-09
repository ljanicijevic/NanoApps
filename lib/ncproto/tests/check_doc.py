#!/usr/bin/env python3
"""Check that docs/protocol.md documents every NCP_* constant in ncproto.h
with the same value, and nothing that is not in the header.

- Every `#define NCP_...` in the header must be a plain integer literal
  (optionally parenthesised, optionally with a u/U suffix, optionally
  followed by a /* */ or // comment). Anything else (an expression, an
  alias, a stray token) fails the check, so no constant can hide from it.
- `#define` is the only way the header may declare a constant: outside
  comments and preprocessor lines, any `enum`, any `const` declaration of
  an `NCP_` name and any `NCP_name =` fails the check (issue #18).
- The compiler has the last word: `cc -std=c99 -E -dM ncproto.h` must
  define exactly the same NCP_ macros with the same values as the text
  shows, so a constant hidden by a digraph (`%:define`), a trigraph, an
  `#undef` and redefinition or a comment inside a directive fails the
  check. `%:`, `??=` and `#undef` are also rejected outright. The compiler
  is `$CC`, or `cc`.
- The constants table in section 18 must list exactly those names, with
  the same values.
- Every place in the prose that states a value as "`NCP_NAME` = value"
  must agree with the header too.

Usage: check_doc.py ncproto.h protocol.md
"""

import os
import re
import subprocess
import sys

DEFINE = re.compile(r"^\s*#\s*define\s+(NCP_\w+)\b(.*)$")
LITERAL = re.compile(r"^\(?\s*(-?(?:0[xX][0-9A-Fa-f]+|\d+))[uU]?\s*\)?$")
ROW = re.compile(r"^\|\s*`(NCP_\w+)`\s*\|\s*([^|]+?)\s*\|")
PROSE = re.compile(r"`(NCP_\w+)`\s*=\s*`?(-?(?:0[xX][0-9A-Fa-f]+|\d+))`?")


def strip_comment(text):
    text = re.sub(r"/\*.*?\*/", "", text)
    return text.split("//", 1)[0].strip()


def parse_int(text):
    m = LITERAL.match(text.strip())
    if not m:
        raise ValueError(text)
    return int(m.group(1), 0)


def header_constants(path, errors):
    out = {}
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            m = DEFINE.match(line)
            if not m:
                continue
            name, rest = m.group(1), strip_comment(m.group(2))
            try:
                value = parse_int(rest)
            except ValueError:
                errors.append(f"{path}:{lineno}: {name} is not a plain integer literal: {rest!r}")
                continue
            if name in out:
                errors.append(f"{path}:{lineno}: {name} defined twice")
            out[name] = value
    return out


def strip_comments_keep_lines(text):
    """Remove /* */ and // comments, keeping newlines so line numbers hold."""
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


NON_DEFINE = [
    (re.compile(r"\benum\b"), "an enum (constants must be #define)"),
    (re.compile(r"\bconst\b[^;{}()]*?\b(NCP_\w+)"), "a const declaration of {} (constants must be #define)"),
    (re.compile(r"\b(NCP_\w+)\s*=(?!=)"), "an assignment to {} outside #define"),
]


def header_non_defines(path, errors):
    """Fail on constants the #define parser would not see."""
    with open(path, encoding="utf-8") as f:
        text = strip_comments_keep_lines(f.read())
    # Blank out preprocessor lines (with their continuations); they are the
    # #define parser's business.
    lines = text.split("\n")
    in_pp = False
    for i, line in enumerate(lines):
        if in_pp or line.lstrip().startswith("#"):
            in_pp = line.rstrip().endswith("\\")
            lines[i] = ""
    text = "\n".join(lines)
    for pattern, what in NON_DEFINE:
        for m in pattern.finditer(text):
            lineno = text.count("\n", 0, m.start()) + 1
            name = m.group(1) if m.groups() else ""
            errors.append(f"{path}:{lineno}: {what.format(name)}")


def preprocessor_forms(path, errors):
    """Reject directive spellings the text parser would not read."""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    for lineno, line in enumerate(strip_comments_keep_lines(raw).split("\n"), 1):
        if "%:" in line or "??=" in line:
            errors.append(f"{path}:{lineno}: digraph or trigraph directive: {line.strip()!r}")
        if re.match(r"\s*#\s*undef\b", line):
            errors.append(f"{path}:{lineno}: #undef is not allowed: {line.strip()!r}")
    for lineno, line in enumerate(raw.split("\n"), 1):
        if re.match(r"\s*#\s*/\*", line):
            errors.append(f"{path}:{lineno}: comment inside a directive: {line.strip()!r}")


def compiler_constants(path, errors):
    """NCP_ macros as the compiler sees them after the whole header."""
    cc = os.environ.get("CC") or "cc"
    try:
        out = subprocess.run([cc, "-std=c99", "-E", "-dM", "-x", "c", path],
                             check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        errors.append(f"cannot run {cc} -E -dM on {path}: {e}")
        return None
    macros = {}
    for line in out.splitlines():
        m = re.match(r"#define (NCP_\w+)(\(.*?\))?\s*(.*)$", line)
        if m:
            macros[m.group(1)] = (m.group(2), m.group(3).strip())
    return macros


def compare_with_compiler(path, text_consts, errors):
    macros = compiler_constants(path, errors)
    if macros is None:
        return
    for name in sorted(set(macros) - set(text_consts)):
        errors.append(f"{name}: the compiler defines it, but not as a plain #define line "
                      f"this check can read")
    for name in sorted(set(text_consts) - set(macros)):
        errors.append(f"{name}: written in the header but not defined for the compiler")
    for name in sorted(set(macros) & set(text_consts)):
        params, body = macros[name]
        try:
            value = None if params else parse_int(body)
        except ValueError:
            value = None
        if value != text_consts[name]:
            errors.append(f"{name}: the compiler sees {body!r}, the header text says "
                          f"{text_consts[name]}")


def doc_constants(path, errors):
    out = {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    start = text.find("## 18. Constants")
    if start < 0:
        errors.append(f"{path}: no '## 18. Constants' section")
        return out, text
    for line in text[start:].splitlines():
        m = ROW.match(line)
        if m:
            name, value = m.groups()
            if name in out:
                errors.append(f"{path}: {name} listed twice")
            try:
                out[name] = parse_int(value)
            except ValueError:
                errors.append(f"{path}: {name} has a non-numeric value {value!r}")
    return out, text[:start]


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    errors = []
    hdr = header_constants(argv[1], errors)
    header_non_defines(argv[1], errors)
    preprocessor_forms(argv[1], errors)
    compare_with_compiler(argv[1], hdr, errors)
    doc, prose = doc_constants(argv[2], errors)
    for name in sorted(set(hdr) - set(doc)):
        errors.append(f"{name} = {hdr[name]} is in ncproto.h but not in the doc table")
    for name in sorted(set(doc) - set(hdr)):
        errors.append(f"{name} is in the doc table but not in ncproto.h")
    for name in sorted(set(hdr) & set(doc)):
        if hdr[name] != doc[name]:
            errors.append(f"{name}: ncproto.h says {hdr[name]}, doc table says {doc[name]}")
    prose_checked = 0
    for m in PROSE.finditer(prose):
        name, value = m.group(1), int(m.group(2), 0)
        prose_checked += 1
        if name not in hdr:
            errors.append(f"prose mentions {name} = {value}, which is not in ncproto.h")
        elif hdr[name] != value:
            errors.append(f"prose says {name} = {value}, ncproto.h says {hdr[name]}")
    if not hdr:
        errors.append("no constants found in ncproto.h")
    if errors:
        for e in errors:
            print(f"check_doc: {e}", file=sys.stderr)
        return 1
    print(f"check_doc: {len(hdr)} constants match between ncproto.h and protocol.md "
          f"(table, and {prose_checked} values stated in the prose)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
