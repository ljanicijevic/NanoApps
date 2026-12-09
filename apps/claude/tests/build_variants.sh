#!/bin/sh
# Check that build/claude.hbapp is always the variant asked for, whatever
# happened to earlier builds: back-to-back switches in the same second, a
# packer failure or a Ctrl-C after the link, a stamp left by an older
# Makefile, a stamp without its image or the reverse, and an image or link
# dated in the future. Every successful build is size-checked against the
# 400,000-byte budget, and invalid option combinations must fail to build.
#
# Variants (make variables, see apps/claude/Makefile):
#   usb            default: USB mailbox transport, cache maintenance on
#   usb-nocache    NC_CACHE_SYNC=0
#   echo           NC_TRANSPORT=echo
#   echo-selftest  NC_TRANSPORT=echo NC_SELFTEST=1
# An image is identified by strings only one variant contains: the HELLO
# name ("usb cache-sync" / "usb no-cache-sync"), "Echo mode" and "Self-test".
#
#   apps/claude/tests/build_variants.sh
#
# Needs the ARM toolchain, like ./start build. Ends with a default build, so
# build/claude.hbapp is the default image afterwards.
set -u

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
APP="$ROOT/apps/claude"
B="$APP/build"
IMG="$B/claude.hbapp"
ELF="$B/claude.reloc.elf"
STAMP="$B/nc_variant_v3.stamp"
LIMIT=400000
fail=0
n=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# Stands in for the packer (python3 tools/mkrelocapp.py): sends SIGINT to the
# make that runs it, as Ctrl-C would, after the link has finished.
cat > "$TMP/interrupt_packer" <<'EOF'
#!/bin/sh
pid=$PPID
for _ in 1 2 3; do
    case "$(ps -o comm= -p "$pid" 2>/dev/null)" in
        *make*) kill -INT "$pid"; break ;;
    esac
    pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
    [ -n "$pid" ] || break
done
sleep 1
exit 130
EOF
chmod +x "$TMP/interrupt_packer"

# variant_of <file>: which variant a linked or packed image is.
variant_of() {
    strings "$1" > "$TMP/strings" 2>/dev/null || { echo none; return; }
    st=$(grep -c "Self-test" "$TMP/strings")
    ec=$(grep -c "Echo mode" "$TMP/strings")
    uc=$(grep -c "usb cache-sync" "$TMP/strings")
    un=$(grep -c "usb no-cache-sync" "$TMP/strings")
    case "$st$ec$uc$un" in
        0010) echo usb ;;
        0001) echo usb-nocache ;;
        0100) echo echo ;;
        1100) echo echo-selftest ;;
        *)    echo "mixed($st$ec$uc$un)" ;;
    esac
}

# opts <variant>: the make variables for it, as `env` arguments.
opts() {
    case "$1" in
        usb)           echo "" ;;
        usb-nocache)   echo "NC_CACHE_SYNC=0" ;;
        echo)          echo "NC_TRANSPORT=echo" ;;
        echo-selftest) echo "NC_TRANSPORT=echo NC_SELFTEST=1" ;;
    esac
}

row() {   # row <step> <expected> <result> <size> <found> <ok>
    n=$((n + 1))
    printf '%2d | %-40s | %-13s | %-7s | %7s | %-13s | %s\n' "$n" "$1" "$2" "$3" "$4" "$5" "$6"
    [ "$6" = PASS ] || fail=1
}

CLEAN_ENV="-u NC_TRANSPORT -u NC_SELFTEST -u NC_CACHE_SYNC"

# build <variant> [note]: ./start build claude, then check variant and size.
build() {
    # shellcheck disable=SC2046,SC2086
    env $CLEAN_ENV $(opts "$1") "$ROOT/start" build claude < /dev/null > "$TMP/log" 2>&1; rc=$?
    size=$(wc -c < "$IMG" 2>/dev/null | tr -d ' ')
    got=$(variant_of "$IMG")
    ok=PASS
    if [ "$rc" -ne 0 ] || [ -z "$size" ]; then ok="FAIL (build failed)"; cat "$TMP/log" >&2
    elif [ "$got" != "$1" ]; then ok="FAIL (wrong variant)"
    elif [ "$size" -gt "$LIMIT" ]; then ok="FAIL (over budget)"
    elif [ ! -f "$STAMP" ]; then ok="FAIL (no stamp)"
    fi
    row "build ${2:-}" "$1" "ok" "${size:-none}" "$got" "$ok"
}

# inject <variant> <packer> <what>: a make of that variant whose packer step
# fails or is interrupted. It must fail, must have linked the variant (so the
# window between link and pack was really hit), and must leave no stamp.
inject() {
    # shellcheck disable=SC2046,SC2086
    env $CLEAN_ENV $(opts "$1") make -C "$APP" PYTHON="$2" > "$TMP/log" 2>&1; rc=$?
    got=$(variant_of "$ELF")
    ok=PASS
    if [ "$rc" -eq 0 ]; then ok="FAIL (make succeeded)"
    elif [ "$got" != "$1" ]; then ok="FAIL (link not reached)"
    elif [ -f "$STAMP" ]; then ok="FAIL (stamp left)"
    fi
    row "$3" "$1" "rc=$rc" "-" "elf:$got" "$ok"
}

# reject <make-vars> <what>: an invalid option set must fail at parse time
# and leave the previous image and stamp exactly as they were.
reject() {
    before=$(cksum < "$IMG" 2>/dev/null)
    sbefore=$(cat "$STAMP" 2>/dev/null)
    # shellcheck disable=SC2086
    env $CLEAN_ENV $1 "$ROOT/start" build claude < /dev/null > "$TMP/log" 2>&1; rc=$?
    ok=PASS
    if [ "$rc" -eq 0 ]; then ok="FAIL (build succeeded)"
    elif ! grep -q "must be\|self-test" "$TMP/log" "$B/build.log" 2>/dev/null; then ok="FAIL (no option error)"
    elif [ "$(cksum < "$IMG" 2>/dev/null)" != "$before" ]; then ok="FAIL (image changed)"
    elif [ "$(cat "$STAMP" 2>/dev/null)" != "$sbefore" ]; then ok="FAIL (stamp changed)"
    fi
    row "$2" "rejected" "rc=$rc" "-" "-" "$ok"
}

printf '%2s | %-40s | %-13s | %-7s | %7s | %-13s | %s\n' "#" "step" "variant" "result" "bytes" "found" "check"

# 1. Back-to-back switches (links land in the same second).
build usb; build echo-selftest; build usb; build echo; build usb-nocache; build usb
build echo; build echo-selftest; build usb-nocache; build usb

# 2. Packer fails after the link, then another variant is built. (Each
#    inject asks for a variant other than the last build, so it must link.)
inject echo-selftest false "packer fails (PYTHON=false)"
build usb "after failed self-test pack"
build echo-selftest
inject usb false "packer fails (PYTHON=false)"
build echo-selftest "after failed usb pack"
inject usb-nocache false "packer fails (PYTHON=false)"
build usb "after failed no-cache pack"

# 3. Make interrupted (SIGINT) while packing, then another variant.
build usb
inject echo-selftest "$TMP/interrupt_packer" "SIGINT to make during pack"
build usb "after interrupted self-test build"
build echo-selftest
inject usb "$TMP/interrupt_packer" "SIGINT to make during pack"
build echo-selftest "after interrupted usb build"

# 4. build/ left by an older Makefile: old-format stamps that lie.
build echo
rm -f "$STAMP"
echo "v2 NC_TRANSPORT=usb NC_SELFTEST=0" > "$B/nc_variant_v2.stamp"
echo "NC_TRANSPORT=usb NC_SELFTEST=0" > "$B/nc_config.stamp"
build usb "with stale v2 and v1 stamps"

# 5. Stamp without its image, image without its stamp.
build echo-selftest
rm -f "$IMG" "$ELF"
build echo-selftest "stamp kept, image and elf deleted"
rm -f "$IMG"
build usb "stamp kept, image deleted"
rm -f "$STAMP"
build echo-selftest "image kept, stamp deleted"

# 6. An image (and a link) dated in the future: an option change must still
#    relink and repack (both are forced, not left to timestamps).
build usb
touch -t 203001010000 "$IMG"
build echo "image dated 2030, then switch"
touch -t 203001010000 "$IMG" "$ELF"
build usb-nocache "image and elf dated 2030, then switch"
touch -t 203001010000 "$IMG" "$ELF"
build usb "again, back to the default"

# 7. Invalid options fail and change nothing.
reject "NC_SELFTEST=1" "usb + NC_SELFTEST=1 rejected"
reject "NC_TRANSPORT=echo NC_SELFTEST=2" "NC_SELFTEST=2 rejected"
reject "NC_SELFTEST=yes" "NC_SELFTEST=yes rejected"
reject "NC_TRANSPORT=bluetooth" "NC_TRANSPORT=bluetooth rejected"
reject "NC_CACHE_SYNC=2" "NC_CACHE_SYNC=2 rejected"

# The default image last.
build usb "final default"

if [ "$fail" -ne 0 ]; then
    echo "apps/claude build variants: FAILED" >&2
    exit 1
fi
echo "apps/claude build variants: all passed"
