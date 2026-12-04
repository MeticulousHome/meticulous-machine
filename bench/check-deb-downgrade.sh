#!/bin/bash
# Bench check 3: every app package installs cleanly over a newer version of
# itself, and its service comes back.
#
# For each app with a package in both folders: install NEW with dpkg -i, check
# it runs; install OLD over it with dpkg -i (the downgrade), check dpkg and the
# service again; then put back the build the machine had. The work is done by
# remote/deb-downgrade-worker.sh on the machine; this script copies it and the
# packages there, shows its plan, follows its log and cleans up.
#
# This RESTARTS the backend and the watcher three times each and the Dial about
# as often, and stops rauc-hawkbit-updater for the run. The machine must be idle.
#
# Exit status: 0 PASS, 1 FAIL, 2 INCOMPLETE (nothing failed, but an app was
# left out or was not a dpkg downgrade).
#
# usage: check-deb-downgrade.sh <ip> --old <dir> --new <dir> [options]
#   --old <dir>         packages of the older build (searched recursively)
#   --new <dir>         packages of the newer build
#   --original <dir>    packages of the image the machine runs (fetch-debs.sh
#                       with that image's run), to restore from when neither
#                       OLD nor NEW is that build
#   --apps a,b,c        only these packages. Default: all that have both
#   --include-firmware  also meticulous-firmware: files and dpkg only, the
#                       backend is not restarted and nothing is flashed
#   --no-restore        accept that apps which cannot be put back stay on OLD
#   --yes               do not ask before starting
#   --out <dir>         where the log goes. Default: bench-results/debs-<time>

set -o pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench/lib.sh
source "$HERE/lib.sh"

readonly WORK="/meticulous-user/bench-debs"
readonly FIRMWARE="meticulous-firmware"

old="" new="" original="" only="" include_firmware="" restore="restore" yes="" out="" ip=""
while [ $# -gt 0 ]; do
    case "$1" in
    --old) shift; old="$1" ;;
    --new) shift; new="$1" ;;
    --original) shift; original="$1" ;;
    --apps) shift; only="$1" ;;
    --include-firmware) include_firmware=1 ;;
    --no-restore) restore="no-restore" ;;
    --yes) yes=1 ;;
    --out) shift; out="$1" ;;
    -*) die "unknown option: $1" ;;
    *) [ -z "$ip" ] || die "more than one machine given"; ip="$1" ;;
    esac
    shift
done

[ -n "$ip" ] && [ -d "$old" ] && [ -d "$new" ] ||
    die "usage: $0 <ip> --old <dir> --new <dir> [--original <dir>] [--apps a,b,c] [--include-firmware] [--no-restore] [--yes]"
[ -z "$original" ] || [ -d "$original" ] || die "no such folder: $original"
bench_target "$ip"
out="${out:-bench-results/debs-$(date +%Y%m%d-%H%M%S)}"

# --- Which apps, from which files ---------------------------------------------

wanted="$BENCH_APPS"
if [ -n "$only" ]; then
    wanted="$(echo "$only" | tr ',' ' ')"
    for app in $wanted; do
        case " $BENCH_APPS " in
        *" $app "*) ;;
        *) die "not an app package: $app" ;;
        esac
    done
fi

apps=""
left_out=""
for app in $wanted; do
    reason=""
    if [ "$app" = "$FIRMWARE" ] && [ -z "$include_firmware" ]; then
        reason="not tested, only with --include-firmware"
    else
        # A folder with two builds of one package stops here, not as "no package".
        old_deb="$(bench_find_deb "$old" "$app")" || exit 1
        new_deb="$(bench_find_deb "$new" "$app")" || exit 1
        if [ -n "$original" ]; then bench_find_deb "$original" "$app" >/dev/null || exit 1; fi
        [ -n "$old_deb" ] && [ -n "$new_deb" ] || reason="not tested, no package in both --old and --new"
    fi
    if [ -n "$reason" ]; then
        echo "$app: $reason"
        left_out="$left_out$app: $reason
"
        continue
    fi
    apps="$apps $app"
done
apps="${apps# }"
[ -n "$apps" ] || die "nothing to test"

# --- Copy to the machine --------------------------------------------------------

bench_identify
# The worker checks again before every app; this is the early, readable stop.
bench_preflight

mssh "[ ! -e '$WORK' ]" ||
    die "$WORK exists on the machine: an earlier run is still going, died or failed.
Look at $WORK/worker.log there. If it failed, repair the machine with the
commands at the end of that log first; then remove the folder."

# shellcheck disable=SC2329  # called by the EXIT trap
function cleanup() {
    local state
    state="$(mssh "
        if [ ! -e '$WORK/pid' ]; then echo unstarted
        elif [ -e '$WORK/status' ]; then cat '$WORK/status'
        elif kill -0 \"\$(cat '$WORK/pid')\" 2>/dev/null; then echo running
        else echo dead
        fi")"
    case "$state" in
    unstarted | 0 | 2)
        # Nothing was changed, or everything was put back.
        mssh "rm -rf '$WORK'" || echo "WARNING: could not remove $WORK on the machine"
        ;;
    running)
        echo "The worker is still running on the machine. Not cleaning up; see $WORK/worker.log"
        ;;
    *)
        # The folder holds the packages and the image's files needed to repair.
        echo "NOT cleaning up (worker state: ${state:-machine not reachable})."
        echo "$WORK stays on the machine: it holds the original packages and the backup of"
        echo "the image's own files. Repair with the commands at the end of $WORK/worker.log,"
        echo "then remove the folder."
        ;;
    esac
}
trap cleanup EXIT

echo "Copying packages to $MACHINE:$WORK"
mssh "mkdir -p '$WORK/old' '$WORK/new' '$WORK/original'" || die "cannot create $WORK"
mscp "$HERE/remote/deb-downgrade-worker.sh" "$WORK/worker.sh" || die "copy failed"
for app in $apps; do
    # Found once already above, so these cannot fail on a duplicate.
    mscp "$(bench_find_deb "$old" "$app")" "$WORK/old/$app.deb" || die "copy failed"
    mscp "$(bench_find_deb "$new" "$app")" "$WORK/new/$app.deb" || die "copy failed"
    if [ -n "$original" ] && [ -n "$(bench_find_deb "$original" "$app")" ]; then
        mscp "$(bench_find_deb "$original" "$app")" "$WORK/original/$app.deb" || die "copy failed"
    fi
done
# The worker's verdict counts these as not tested.
printf '%s' "$left_out" | mssh "cat >'$WORK/left-out'" || die "copy failed"

# --- Plan, then run -------------------------------------------------------------

echo
echo "Plan:"
if ! mssh "bash '$WORK/worker.sh' plan '$WORK' '$restore' $apps"; then
    echo
    echo "############################################################################"
    echo "# The plan REFUSES at least one app, see the lines marked REFUSED."
    echo "#  - NO RESTORE POSSIBLE: pass the packages of the image this machine runs"
    echo "#    with --original <dir>, or accept with --no-restore that the app stays"
    echo "#    on the OLD package."
    echo "#  - NEW is older than OLD: swap --old and --new."
    echo "#  - conflicts with an installed package: leave the app out with --apps."
    echo "# Nothing was changed."
    echo "############################################################################"
    exit 1
fi

if [ -z "$yes" ]; then
    echo
    echo "This restarts the backend, the watcher and the Dial on $MACHINE, several times,"
    echo "and stops rauc-hawkbit-updater until the run is over."
    echo "The machine must be idle: no shot, no heating, nobody using it."
    echo "An older backend may migrate the history database down; back up"
    echo "/meticulous-user/history first if this machine's data matters."
    printf "Type yes to start: "
    read -r answer
    [ "$answer" = "yes" ] || die "not started"
fi

mkdir -p "$out" || die "cannot create $out"
# Detached, so that it reaches its restore step even if this connection drops.
mssh "nohup setsid bash '$WORK/worker.sh' run '$WORK' '$restore' $apps >/dev/null 2>&1 </dev/null & echo \$! >'$WORK/pid'" ||
    die "could not start the worker"

echo
# The follow ends when the worker does. If the connection drops first, the
# worker goes on; attach again until it has written its status.
until mssh "[ -e '$WORK/status' ]"; do
    mssh "tail -n +1 -f --pid=\$(cat '$WORK/pid') '$WORK/worker.log'" | tee "$out/worker.log"
    mssh "true" || die "lost the machine. The worker goes on there; its log is $WORK/worker.log.
Once $WORK/status exists, read the verdict at the end of the log. Remove $WORK
by hand only if it says PASS or INCOMPLETE."
    # A worker that was killed (reboot, power loss, full disk) writes no status.
    mssh "[ -e '$WORK/status' ] || kill -0 \"\$(cat '$WORK/pid')\" 2>/dev/null" ||
        die "the worker died without a verdict. A package may be between two versions:
read $WORK/worker.log on the machine and repair it by hand."
    sleep 2
done

status="$(mssh "cat '$WORK/status'")"
echo
echo "Log: $out/worker.log"
case "$status" in
0 | 2) exit "$status" ;;
*) exit 1 ;;
esac
