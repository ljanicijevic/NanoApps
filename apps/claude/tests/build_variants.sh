#!/bin/sh
# Check that build/claude.hbapp is always the variant asked for (NC_SELFTEST=1
# or default), whatever happened to earlier builds: back-to-back switches in
# the same second, a packer failure or a Ctrl-C after the link, a stamp left
# by an older Makefile, and a stamp without its image or the reverse. Every
# successful build is also size-checked against the 400,000-byte budget.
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
STAMP="$B/nc_variant_v2.stamp"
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

selftest_count() { strings "$1" 2>/dev/null | grep -c "Self-test" || true; }

row() {   # row <step> <expected> <result> <size> <count> <ok>
    n=$((n + 1))
    printf '%2d | %-46s | %-9s | %-7s | %7s | %5s | %s\n' "$n" "$1" "$2" "$3" "$4" "$5" "$6"
    [ "$6" = PASS ] || fail=1
}

# build <0|1> [note]: ./start build claude, then check variant and size.
build() {
    want=$1
    if [ "$want" = 1 ]; then
        NC_SELFTEST=1 "$ROOT/start" build claude < /dev/null > "$TMP/log" 2>&1; rc=$?
        label="self-test"
    else
        env -u NC_SELFTEST "$ROOT/start" build claude < /dev/null > "$TMP/log" 2>&1; rc=$?
        label="default"
    fi
    size=$(wc -c < "$IMG" 2>/dev/null | tr -d ' ')
    count=$(selftest_count "$IMG")
    ok=PASS
    if [ "$rc" -ne 0 ] || [ -z "$size" ]; then ok="FAIL (build failed)"; cat "$TMP/log" >&2
    elif [ "$want" = 1 ] && [ "$count" -eq 0 ]; then ok="FAIL (no self-test)"
    elif [ "$want" = 0 ] && [ "$count" -ne 0 ]; then ok="FAIL (stale self-test)"
    elif [ "$size" -gt "$LIMIT" ]; then ok="FAIL (over budget)"
    elif [ ! -f "$STAMP" ]; then ok="FAIL (no stamp)"
    fi
    row "build ${2:-}" "$label" "ok" "${size:-none}" "$count" "$ok"
}

# inject <0|1> <packer> <what>: a make of that variant whose packer step fails
# or is interrupted. It must fail, must have linked the variant (so the
# window between link and pack was really hit), and must leave no stamp.
inject() {
    want=$1
    label=default; [ "$want" = 1 ] && label=self-test
    env -u NC_SELFTEST make -C "$APP" NC_SELFTEST="$want" PYTHON="$2" > "$TMP/log" 2>&1; rc=$?
    count=$(selftest_count "$ELF")
    ok=PASS
    if [ "$rc" -eq 0 ]; then ok="FAIL (make succeeded)"
    elif [ "$want" = 1 ] && [ "$count" -eq 0 ]; then ok="FAIL (link not reached)"
    elif [ "$want" = 0 ] && [ "$count" -ne 0 ]; then ok="FAIL (link not reached)"
    elif [ -f "$STAMP" ]; then ok="FAIL (stamp left)"
    fi
    row "$3" "$label" "rc=$rc" "-" "elf:$count" "$ok"
}

printf '%2s | %-46s | %-9s | %-7s | %7s | %5s | %s\n' "#" "step" "variant" "result" "bytes" "S-t" "check"

# 1. Back-to-back switches (links land in the same second).
build 1; build 0; build 1; build 0

# 2. Packer fails after the link, then the other variant is built.
inject 1 false "packer fails (PYTHON=false)"
build 0 "after failed self-test pack"
build 1
inject 0 false "packer fails (PYTHON=false)"
build 1 "after failed default pack"

# 3. Make interrupted (SIGINT) while packing, then the other variant.
build 0
inject 1 "$TMP/interrupt_packer" "SIGINT to make during pack"
build 0 "after interrupted self-test build"
build 1
inject 0 "$TMP/interrupt_packer" "SIGINT to make during pack"
build 1 "after interrupted default build"

# 4. build/ left by an older Makefile: an old-format stamp that lies.
rm -f "$STAMP"
echo "NC_TRANSPORT=echo NC_SELFTEST=0" > "$B/nc_config.stamp"
build 0 "with stale old-format stamp"

# 5. Stamp without its image, image without its stamp.
build 1
rm -f "$IMG" "$ELF"
build 1 "stamp kept, image and elf deleted"
rm -f "$IMG"
build 0 "stamp kept, image deleted"
rm -f "$STAMP"
build 1 "image kept, stamp deleted"
build 0

if [ "$fail" -ne 0 ]; then
    echo "apps/claude build variants: FAILED" >&2
    exit 1
fi
echo "apps/claude build variants: all passed"
