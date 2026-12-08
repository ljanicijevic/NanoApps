#!/usr/bin/env python3
"""Check that docs/protocol.md documents every NCP_* constant in ncproto.h
with the same value, and nothing that is not in the header.

- Every `#define NCP_...` in the header must be a plain integer literal
  (optionally parenthesised, optionally with a u/U suffix, optionally
  followed by a /* */ or // comment). Anything else (an expression, an
  alias, a stray token) fails the check, so no constant can hide from it.
- The constants table in section 18 must list exactly those names, with
  the same values.
- Every place in the prose that states a value as "`NCP_NAME` = value"
  must agree with the header too.

Usage: check_doc.py ncproto.h protocol.md
"""

import re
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
