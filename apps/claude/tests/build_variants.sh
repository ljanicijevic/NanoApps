#!/bin/sh
# Build apps/claude as self-test, default, self-test, default, back to back
# (so consecutive links land in the same second), and check after each build
# that the image is the variant asked for and within the size budget.
#
#   apps/claude/tests/build_variants.sh        (from anywhere; needs the ARM
#                                               toolchain, like ./start build)
#
# Ends with a default build, so build/claude.hbapp is the default image.
set -eu

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
IMG="$ROOT/apps/claude/build/claude.hbapp"
LIMIT=400000
fail=0

check() {   # check <NC_SELFTEST value>: the self-test prompt must be in the
            # image exactly when NC_SELFTEST=1
    want_selftest=$1
    if [ "$want_selftest" = 1 ]; then
        NC_SELFTEST=1 "$ROOT/start" build claude < /dev/null
    else
        env -u NC_SELFTEST "$ROOT/start" build claude < /dev/null
    fi
    size=$(wc -c < "$IMG" | tr -d ' ')
    count=$(strings "$IMG" | grep -c "Self-test" || true)
    echo "NC_SELFTEST=$want_selftest: $size bytes, Self-test strings: $count"
    if [ "$want_selftest" = 1 ] && [ "$count" -eq 0 ]; then
        echo "FAIL: self-test build has no Self-test string (stale default image)" >&2
        fail=1
    elif [ "$want_selftest" != 1 ] && [ "$count" -ne 0 ]; then
        echo "FAIL: default build contains Self-test (stale self-test image)" >&2
        fail=1
    fi
    if [ "$size" -gt "$LIMIT" ]; then
        echo "FAIL: $size bytes is over the $LIMIT byte budget" >&2
        fail=1
    fi
}

check 1
check 0
check 1
check 0

if [ "$fail" -ne 0 ]; then
    echo "apps/claude build variants: FAILED" >&2
    exit 1
fi
echo "apps/claude build variants: all passed"
