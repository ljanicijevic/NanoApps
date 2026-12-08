#!/usr/bin/env python3
"""Check that docs/protocol.md documents every numeric NCP_* constant in
ncproto.h with the same value, and nothing that is not in the header.

Usage: check_doc.py ncproto.h protocol.md
"""

import re
import sys

DEFINE = re.compile(r"^\s*#\s*define\s+(NCP_\w+)\s+(.+?)\s*(?:/\*.*)?$")
ROW = re.compile(r"^\|\s*`(NCP_\w+)`\s*\|\s*([^|]+?)\s*\|")


def parse_int(text):
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    text = re.sub(r"(?<=[0-9a-fA-F])[uUlL]+$", "", text)
    return int(text, 0)


def header_constants(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = DEFINE.match(line)
            if not m:
                continue
            try:
                out[m.group(1)] = parse_int(m.group(2))
            except ValueError:
                pass  # not a numeric constant (none today)
    return out


def doc_constants(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    start = text.find("## 18. Constants")
    if start < 0:
        raise SystemExit(f"{path}: no '## 18. Constants' section")
    for line in text[start:].splitlines():
        m = ROW.match(line)
        if m:
            name, value = m.groups()
            if name in out:
                raise SystemExit(f"{path}: {name} listed twice")
            out[name] = parse_int(value)
    return out


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    hdr = header_constants(argv[1])
    doc = doc_constants(argv[2])
    errors = []
    for name in sorted(set(hdr) - set(doc)):
        errors.append(f"{name} = {hdr[name]} is in ncproto.h but not in the doc table")
    for name in sorted(set(doc) - set(hdr)):
        errors.append(f"{name} is in the doc table but not in ncproto.h")
    for name in sorted(set(hdr) & set(doc)):
        if hdr[name] != doc[name]:
            errors.append(f"{name}: ncproto.h says {hdr[name]}, doc says {doc[name]}")
    if not hdr:
        errors.append("no constants found in ncproto.h")
    if errors:
        for e in errors:
            print(f"check_doc: {e}", file=sys.stderr)
        return 1
    print(f"check_doc: {len(hdr)} constants match between ncproto.h and protocol.md")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
