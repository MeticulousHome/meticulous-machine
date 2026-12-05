#!/bin/bash
# Full custom handler of the handler test bundles (see make-test-handler-bundle.sh).
#
# RAUC runs this instead of writing a slot. It exists to show what a handler
# bundle does to a machine when the handler itself does nothing, so it must stay
# inert: it reads its arguments and environment and writes ONE marker file. It
# must never install, remove, restart, reboot, call rauc (the service is busy
# for as long as we run) or write anywhere else.
#
# usage (from the manifest): handler.sh <ok|fail> <bundle version>

variant="${1:-}"
bundle_version="${2:-}"

# Only settable by hand, for running the handler off a machine. rauc.service
# does not carry it, so on a machine the marker is always at the default.
marker_dir="${HANDLER_TEST_MARKER_DIR:-/meticulous-user/handler-test}"
marker="$marker_dir/last-run.txt"

# Exit code of the "fail" variant: unusual on purpose, so that RAUC's
# "Child process exited with code 42" can only be ours.
readonly FAIL_EXIT_CODE=42

# Lines starting with "<< " are RAUC's handler protocol; everything else lands in
# the rauc.service journal as "# <line>".
echo "<< handler started"
echo "handler-test: variant=$variant version=$bundle_version args=$*"

# RAUC_* only: the rest of the service environment is none of our business.
rauc_env="$(env | grep '^RAUC_' | LC_ALL=C sort)"
echo "handler-test: environment follows"
echo "$rauc_env"

case "$variant" in
ok | fail) ;;
*)
    echo "<< error handler-test: unknown variant '$variant'"
    exit 2
    ;;
esac

echo "<< handler writing-marker"
# Written next to the marker and renamed, so a reader never sees half a file.
if ! mkdir -p "$marker_dir" || ! {
    echo "variant=$variant"
    echo "version=$bundle_version"
    echo "timestamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "boot_id=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"
    echo "pid=$$"
    echo "args=$*"
    echo "$rauc_env"
} >"$marker.tmp" || ! mv "$marker.tmp" "$marker"; then
    echo "<< error handler-test: could not write $marker"
    exit 3
fi
echo "handler-test: marker written to $marker"

if [ "$variant" = "fail" ]; then
    echo "<< error handler-test: failing on purpose"
    echo "<< handler failed"
    exit "$FAIL_EXIT_CODE"
fi

echo "<< handler done"
exit 0
