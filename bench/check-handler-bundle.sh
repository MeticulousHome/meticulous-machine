#!/bin/bash
# Bench check 1: a handler bundle leaves the slots and the boot counters alone.
#
# Installs the "ok" handler test bundle (make-test-handler-bundle.sh) on a
# bench machine with "rauc install" over ssh and compares the machine's state
# before and after; then, if given, the "fail" bundle, which must fail cleanly
# and change just as little. Prints PASS or FAIL per item, with the diff.
#
# What it changes on the machine: it copies the bundles to /meticulous-user/,
# the handler writes its marker, and rauc-hawkbit-updater is stopped for the
# duration of the check. All three are undone on exit. It never reboots.
#
# usage: check-handler-bundle.sh [--keep-updater] [--out <dir>] <ip> <ok.raucb> [<fail.raucb>]
#   --keep-updater  do not stop rauc-hawkbit-updater. Only for a machine that
#                   cannot receive a deployment during the check.
#   --out <dir>     where the snapshots go. Default: bench-results/handler-<time>

set -o pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench/lib.sh
source "$HERE/lib.sh"

readonly REMOTE_DIR="/meticulous-user"
readonly FAIL_EXIT_TEXT="code 42" # FAIL_EXIT_CODE of handler.sh, as RAUC words it

keep_updater=""
out=""
while [ $# -gt 0 ]; do
    case "$1" in
    --keep-updater) keep_updater=1 ;;
    --out)
        shift
        out="$1"
        ;;
    -*) die "unknown option: $1" ;;
    *) break ;;
    esac
    shift
done

[ $# -ge 2 ] && [ $# -le 3 ] || die "usage: $0 [--keep-updater] [--out <dir>] <ip> <ok.raucb> [<fail.raucb>]"
bench_target "$1"
ok_bundle="$2"
fail_bundle="${3:-}"
out="${out:-bench-results/handler-$(date +%Y%m%d-%H%M%S)}"

# Only the test bundles: "rauc install" of an EMMC or bootloader bundle picked
# by mistake would rewrite a slot or the bootloader.
function require_test_bundle() {
    local variant="$1" bundle="$2"
    [ -f "$bundle" ] || die "no such bundle: $bundle"
    case "$(basename "$bundle")" in
    rauc_meticulous_handlertest_"$variant"_*.raucb) ;;
    *) die "$bundle is not a rauc_meticulous_handlertest_${variant}_*.raucb" ;;
    esac
}

require_test_bundle ok "$ok_bundle"
[ -z "$fail_bundle" ] || require_test_bundle fail "$fail_bundle"

mkdir -p "$out" || die "cannot create $out"
verdicts="$out/verdict.txt"
: >"$verdicts"
failed=0

# verdict <PASS|FAIL|INFO> <text>
function verdict() {
    [ "$1" != "FAIL" ] || failed=1
    printf '%-5s %s\n' "$1" "$2" | tee -a "$verdicts"
}

# expect <text> <command>...: PASS if the command succeeds.
function expect() {
    local text="$1"
    shift
    if "$@" >/dev/null 2>&1; then verdict PASS "$text"; else verdict FAIL "$text"; fi
}

updater_stopped=""
copied=""

# shellcheck disable=SC2329  # called by the EXIT trap
function cleanup() {
    echo
    echo "Cleaning up on $MACHINE"
    # shellcheck disable=SC2086  # $copied is a list of paths without spaces
    mssh "rm -f $copied '$BENCH_MARKER' '$BENCH_MARKER.tmp'; rmdir '$BENCH_MARKER_DIR' 2>/dev/null; true" ||
        echo "WARNING: could not clean up. Remove by hand: $copied $BENCH_MARKER_DIR"
    if [ -n "$updater_stopped" ]; then
        mssh "systemctl start rauc-hawkbit-updater.service" ||
            echo "WARNING: rauc-hawkbit-updater is still stopped. Run: systemctl start rauc-hawkbit-updater"
    fi
}

# --- Before anything is changed -------------------------------------------

bench_identify

mssh "rauc --version" | grep -q "1\.12" ||
    verdict INFO "the machine does not run RAUC 1.12: $(mssh 'rauc --version' 2>&1)"

bench_preflight

trap cleanup EXIT

# A deployment arriving from hawkBit in the middle of the check would write the
# other slot and BOOT_ORDER, and RAUC would be busy. The USB updater stops the
# client for the same reason (media_rauc_install.sh).
if [ -z "$keep_updater" ] && mssh "systemctl is-active -q rauc-hawkbit-updater.service"; then
    echo "Stopping rauc-hawkbit-updater for the check"
    mssh "systemctl stop rauc-hawkbit-updater.service" || die "could not stop rauc-hawkbit-updater"
    updater_stopped=1
fi

# marker_matches <marker file> <variant> <version>
# shellcheck disable=SC2329  # called through expect
function marker_matches() {
    grep -qx "variant=$2" "$1" && grep -qx "version=$3" "$1"
}

# --- One bundle ------------------------------------------------------------

# run_variant <ok|fail> <bundle>
function run_variant() {
    local variant="$1" bundle="$2"
    local remote
    remote="$REMOTE_DIR/$(basename "$bundle")"
    local dir="$out/$variant"
    local info version started result

    echo
    echo "=== $variant bundle: $(basename "$bundle") ==="
    mkdir -p "$dir"

    copied="$copied '$remote'"
    mscp "$bundle" "$remote" || die "could not copy $bundle"

    # The machine has rauc, the Mac has not: this is also where the signature
    # is checked against the machine's keyring.
    info="$(mssh "rauc info --output-format=json '$remote'")" || die "rauc info rejects the bundle on the machine"
    echo "$info" >"$dir/rauc-info.json"
    version="$(echo "$info" | python3 -c '
import json, sys
info = json.load(sys.stdin)
if info["compatible"] != "rauc-meticulous-update" or info["images"] or info["hooks"]:
    sys.exit("not a handler-only bundle")
print(info["version"])
')" || die "$bundle carries a slot image or a hook; refusing to install it"

    mssh "rm -f '$BENCH_MARKER'"
    # Also the stop for a snapshot that is not real data: two probes that fail
    # the same way would otherwise compare as "unchanged".
    "$HERE/snapshot-state.sh" "$MACHINE" "$dir/before" >/dev/null ||
        die "the snapshot before the install failed or is incomplete; nothing was installed"
    started="$(mssh "date +%s")"

    mssh "rauc install '$remote'" >"$dir/rauc-install.txt" 2>&1
    result=$?
    sed 's/^/    rauc: /' "$dir/rauc-install.txt"

    "$HERE/snapshot-state.sh" "$MACHINE" "$dir/after" "@$started" >/dev/null || {
        verdict FAIL "[$variant] the snapshot after the install is incomplete; nothing can be said about this bundle"
        return
    }

    if [ "$variant" = "ok" ]; then
        expect "[$variant] rauc install reports success (exit $result)" [ "$result" -eq 0 ]
        expect "[$variant] RAUC LastError is empty" grep -q 'LastError: s ""' "$dir/after/rauc-dbus.txt"
    else
        expect "[$variant] rauc install reports a failure (exit $result)" [ "$result" -ne 0 ]
        expect "[$variant] RAUC LastError names the handler's exit code" \
            grep -q "LastError: .*$FAIL_EXIT_TEXT" "$dir/after/rauc-dbus.txt"
    fi

    expect "[$variant] handler ran: marker of this variant and version written" \
        marker_matches "$dir/after/marker.txt" "$variant" "$version"
    expect "[$variant] handler output reached the rauc journal" \
        grep -q "handler-test: variant=$variant" "$dir/after/journal.txt"
    expect "[$variant] RAUC is idle again" grep -q 'Operation: s "idle"' "$dir/after/rauc-dbus.txt"

    local item text
    while IFS=: read -r item text; do
        if diff -u "$dir/before/$item" "$dir/after/$item" >"$dir/$item.diff"; then
            verdict PASS "[$variant] $text"
            rm -f "$dir/$item.diff"
        else
            verdict FAIL "[$variant] $text"
            sed 's/^/    /' "$dir/$item.diff"
        fi
    done <<ITEMS
$BENCH_COMPARED_ITEMS
ITEMS
}

run_variant ok "$ok_bundle"
[ -z "$fail_bundle" ] || run_variant fail "$fail_bundle"

echo
echo "=== Verdict ==="
cat "$verdicts"
echo
echo "Snapshots, diffs and rauc output: $out"
if [ "$failed" -eq 0 ]; then
    echo "CHECK 1: PASS"
else
    echo "CHECK 1: FAIL"
fi
exit "$failed"
