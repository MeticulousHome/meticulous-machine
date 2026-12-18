#!/bin/bash
# Bench check 4: an app bundle, delivered by USB stick, is staged, applied,
# refused or rolled back as designed, and never touches a slot.
#
# Plays the scenarios of the app update design on a bench machine, one after
# the other, and prints PASS or FAIL per item. The assertions run on the
# machine, in remote/app-bundle-worker.sh; this script delivers the bundles,
# triggers the apply step the way the backend (once the machine rests), the
# 03:00 timer and a boot do, takes a snapshot of the machine before and after
# every scenario and compares slot status and boot environment as check 1 does.
#
# This INSTALLS APP RELEASES on the machine and restarts its backend, Dial and
# watcher many times. With --allow-reboot it also restarts the machine and
# cuts its power (reboot -ff) in the scenarios that are about that. It never
# writes the boot environment and never marks a slot. Bench machines only.
#
# Exit status: 0 PASS, 1 FAIL, 2 INCOMPLETE (nothing failed, but a scenario or
# an item was not run or not observed).
#
# usage: check-app-bundle.sh [options] <ip> <scenario>[,<scenario>...]
#   <scenario>       1 to 19 as in the README, "evening", "morning", or "all"
#                    (1 to 19 without 13, which needs an image install by hand)
#   --bundles <dir>  the bundles of build-app-bundle.yml, one per role, named
#                    rauc_meticulous_app_bench-<role>[-<anything>].raucb.
#                    Roles: r1 r2 r3 base platform dbgate dbnext firmware
#   --stick          deliver every bundle by USB stick. Default: only where
#                    the scenario is about the stick; "rauc install" elsewhere
#   --allow-reboot   run the scenarios that restart the machine (3, 11, 14, 15, 19)
#   --no-restore     leave the machine on the release of the last scenario
#   --yes            do not ask before starting
#   --out <dir>      where snapshots and verdicts go.
#                    Default: bench-results/app-bundle-<time>

# The scenarios are functions called by name, which shellcheck cannot follow.
# shellcheck disable=SC2329

set -o pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench/lib.sh
source "$HERE/lib.sh"

readonly WORK="$BENCH_APP_WORK"
readonly ROLES="r1 r2 r3 base platform dbgate dbnext firmware"
readonly ALL_SCENARIOS="1 2 3 4 5 6 7 8 9 10 11 12 14 15 16 17 18 19"
readonly REBOOT_SCENARIOS="3 11 14 15 19"
# Seconds. An apply with a firmware wait and a rollback behind it stays below
# the first; the second covers a boot unit that runs into its own limit.
readonly APPLY_WAIT=2400
readonly BOOT_WAIT=1200
# Seconds. The backend starts the apply step by itself once the machine has
# rested for 120 s. A start that failed or deferred is tried again a minute
# later, then two, four and so on.
readonly REST_WAIT=600
# How long a person has to plug the stick. The tests have nobody.
readonly STICK_WAIT="${BENCH_APP_STICK_WAIT:-900}"
# Seconds any other step may take before it fails. Generous: they all end as
# soon as what they wait for happens, and a stick the computer is slow to
# eject has to make it too.
readonly STEP_WAIT=600
# After a boot the transaction is ended by two units, one after the other: the
# boot unit, before the apps start, and the apply step it hands over to.
readonly BOOT_UNITS="meticulous-app-update-boot.service meticulous-app-update@boot.service"

readonly USAGE="usage: $0 [--bundles <dir>] [--stick] [--allow-reboot] [--no-restore] [--yes] [--out <dir>] <ip> <scenario>[,<scenario>...]|all"

bundles="" delivery="ssh" allow_reboot="" restore="restore" yes="" out="" ip="" wanted=""
while [ $# -gt 0 ]; do
    case "$1" in
    --bundles) shift; bundles="$1" ;;
    --stick) delivery="stick" ;;
    --allow-reboot) allow_reboot=1 ;;
    --no-restore) restore="no-restore" ;;
    --yes) yes=1 ;;
    --out) shift; out="$1" ;;
    -*) die "unknown option: $1" ;;
    *)
        if [ -z "$ip" ]; then
            ip="$1"
        elif [ -z "$wanted" ]; then
            wanted="$1"
        else
            die "$USAGE"
        fi
        ;;
    esac
    shift
done
[ -n "$ip" ] && [ -n "$wanted" ] || die "$USAGE"
bench_target "$ip"
out="${out:-bench-results/app-bundle-$(date +%Y%m%d-%H%M%S)}"

# --- Which scenarios, with which bundles --------------------------------------

# roles_of <scenario>: the bundles it needs. Fails for a name that is none.
function roles_of() {
    case "$1" in
    1 | 3 | 4 | 14 | 15 | evening) echo "r1" ;;
    2 | 7 | 11 | 12 | 13 | 16 | 18) echo "r1 r2" ;;
    5) echo "platform" ;;
    6) echo "r1 dbgate" ;;
    8) echo "r1 base" ;;
    9) echo "r1 r3" ;;
    10) echo "firmware" ;;
    17) echo "r1 r2 platform" ;;
    19) echo "dbnext" ;;
    morning) ;;
    *) return 1 ;;
    esac
}

function restarts_machine() {
    case " $REBOOT_SCENARIOS " in *" $1 "*) return 0 ;; esac
    return 1
}

# bundle_of <role>: the role's bundle in --bundles. Only a file with the name
# of a bench app bundle counts, so that an image bundle lying next to it can
# never be picked. Called in $(...), so the caller has to test the status.
function bundle_of() {
    local found
    found="$(find "$bundles" -maxdepth 1 -type f \
        \( -name "rauc_meticulous_app_bench-$1.raucb" -o -name "rauc_meticulous_app_bench-$1[-._+]*.raucb" \) | LC_ALL=C sort)"
    case "$(printf '%s\n' "$found" | grep -c .)" in
    1) printf '%s' "$found" ;;
    0)
        echo "ERROR: no bundle for role $1: $bundles/rauc_meticulous_app_bench-$1[-<anything>].raucb" >&2
        return 1
        ;;
    *)
        echo "ERROR: more than one bundle for role $1:
$found" >&2
        return 1
        ;;
    esac
}

if [ "$wanted" = "all" ]; then
    scenarios="$ALL_SCENARIOS"
    explicit=""
else
    scenarios="$(echo "$wanted" | tr ',' ' ')"
    explicit=1
fi

needed_roles=""
for name in $scenarios; do
    roles="$(roles_of "$name")" || die "not a scenario: $name (1 to 19, evening, morning, all)"
    # Asked for by name, a scenario that restarts the machine needs the flag;
    # as part of "all" it is left out and reported as not run.
    if restarts_machine "$name" && [ -z "$allow_reboot" ]; then
        [ -z "$explicit" ] || die "scenario $name restarts the machine: pass --allow-reboot"
        continue
    fi
    for role in $roles; do
        case " $needed_roles " in *" $role "*) ;; *) needed_roles="$needed_roles $role" ;; esac
    done
done
needed_roles="${needed_roles# }"

if [ -n "$needed_roles" ]; then
    [ -d "$bundles" ] || die "these scenarios need the bundles of the roles $needed_roles: pass --bundles <dir> (all roles: $ROLES)"
    for role in $needed_roles; do
        bundle_of "$role" >/dev/null || exit 1
    done
fi

# --- Verdicts -------------------------------------------------------------------

mkdir -p "$out/bundles" || die "cannot create $out"
verdicts="$out/verdict.txt"
: >"$verdicts"
failed=0
incomplete=0
scenario="start"
dir="$out"

# verdict <PASS|FAIL|INFO|NOTRUN> <text>
function verdict() {
    case "$1" in
    FAIL) failed=1 ;;
    NOTRUN) incomplete=1 ;;
    esac
    printf '%-6s [%s] %s\n' "$1" "$scenario" "$2" | tee -a "$verdicts"
}

# expect <text> <command>...: PASS if the command succeeds.
function expect() {
    local text="$1"
    shift
    if "$@" >/dev/null 2>&1; then verdict PASS "$text"; else verdict FAIL "$text"; fi
}

# --- Talking to the worker ------------------------------------------------------

# quoted <argument>...: the arguments as text a remote shell reads back as the
# same words. Places like "verifying:*" must not be expanded over there.
function quoted() {
    local argument text=""
    for argument in "$@"; do
        case "$argument" in *"'"*) die "an argument for the machine holds a quote: $argument" ;; esac
        text="$text '$argument'"
    done
    printf '%s' "$text"
}

# worker <command> <argument>...: one command of the worker; its output and
# status are ours. It gets no input: ssh would otherwise swallow what the
# person at the machine types for the next question.
function worker() {
    mssh "bash '$WORK/worker.sh'$(quoted "$@")" </dev/null
}

# check <command> <argument>...: an assertion of the worker. Its PASS, FAIL,
# INFO and NOTRUN lines become verdicts of the scenario; the rest is detail.
function check() {
    local output status line
    output="$(worker "$@")"
    status=$?
    while IFS= read -r line; do
        case "${line%% *}" in
        PASS | FAIL | INFO | NOTRUN) verdict "${line%% *}" "${line#* }" ;;
        "") ;;
        *) echo "    $line" ;;
        esac
    done <<LINES
$output
LINES
    # 1 is a failed assertion, which is a verdict already.
    [ "$status" -le 1 ] || verdict FAIL "'$1' could not do its work on the machine (exit $status)"
    return "$status"
}

function machine_time() {
    worker now
}

# release_of <role>: the release the role's bundle carries, as the machine's
# rauc read it.
function release_of() {
    cat "$out/bundles/$1.release"
}

# source_of <file>: its absolute path, which tells the builds apart where the
# file names do not.
function source_of() {
    printf '%s/%s' "$(cd "$(dirname "$1")" && pwd)" "$(basename "$1")"
}

# platform_of <role>: the platform the role's bundle is built for, as the
# description make-app-bundle.sh writes names it. Empty if it names none.
function platform_of() {
    python3 -c '
import json, sys
description = json.load(open(sys.argv[1])).get("description") or ""
print(description.rpartition(" for platform ")[2] if " for platform " in description else "")
' "$out/bundles/$1.rauc-info.json" 2>/dev/null
}

# --- What only a person can do or see -----------------------------------------

# observed <statement>: PASS or FAIL by what the person at the machine says.
# Without a terminal nobody is asked and the item counts as not run.
function observed() {
    local answer
    if [ ! -t 0 ]; then
        verdict NOTRUN "not observed, nobody to ask: $1"
        return
    fi
    printf '>>> LOOK AT THE DIAL. Is this true: %s? [y/n, anything else: did not look] ' "$1"
    read -r answer
    case "$answer" in
    y | Y | yes) verdict PASS "seen: $1" ;;
    n | N | no) verdict FAIL "not seen: $1" ;;
    *) verdict NOTRUN "not observed: $1" ;;
    esac
}

# ready <prompt>: until the person at the machine presses Enter, so that a step
# with a short window starts when they are ready. Fails after STICK_WAIT
# seconds without an answer. Without a terminal it goes on at once.
function ready() {
    [ -t 0 ] || return 0
    # An Enter typed earlier would start the window at once. /bin/bash on a
    # Mac reads -t in whole seconds only.
    while read -r -t 1 _; do :; done
    printf '>>> %s ' "$1"
    read -r -t "$STICK_WAIT" _ || { echo; return 1; }
}

# noted <question>: an answer that is recorded, not judged.
function noted() {
    local answer
    if [ ! -t 0 ]; then
        verdict INFO "not noted, nobody to ask: $1"
        return
    fi
    printf '>>> %s? ' "$1"
    read -r answer
    verdict INFO "$1: ${answer:-no answer}"
}

# --- Delivering and applying ----------------------------------------------------

stage_since=""
staged_tx=""
stage_reason=""

# deliver <role> <ssh|stick|hawkbit> [<seconds for the stick>]: hands the
# role's bundle to RAUC on the machine and waits for the handler's outcome,
# whatever it is. Sets stage_since, the machine's time before the delivery.
function deliver() {
    local role="$1" how="$2" limit="${3:-$STICK_WAIT}" file release built_for stick_for machine_runs
    file="$(bundle_of "$role")" || return 1
    stage_since="$(worker stage-since)" || { verdict FAIL "the machine does not answer"; return 1; }
    case "$how" in
    stick)
        echo
        echo ">>> USB STICK: $(basename "$file") has to be the only .raucb file on the stick,"
        echo ">>> copied from $(source_of "$file"). The bundles of other builds have the same name."
        echo ">>> Plug it into the machine now. Waiting up to $limit s for the machine to see it."
        if ! worker wait-stage "$stage_since" "$limit"; then
            verdict NOTRUN "no USB stick with a bundle was seen within $limit s"
            return 1
        fi
        echo ">>> Unplug the stick."
        ;;
    ssh | hawkbit)
        # The worker refuses before RAUC runs, for one, when a hawkBit
        # download is in the way: no handler outcome will come.
        if ! worker rauc-install "$WORK/bundles/$role.raucb" "$how" | sed 's/^/    /'; then
            verdict FAIL "the $role bundle never reached RAUC"
            return 1
        fi
        if ! worker wait-stage "$stage_since" "$STEP_WAIT"; then
            verdict FAIL "rauc install of the $role bundle left no handler outcome"
            return 1
        fi
        ;;
    *) die "not a way to deliver: $how" ;;
    esac
    release="$(worker stage-field release)"
    if [ -n "$release" ] && [ "$release" != "$(release_of "$role")" ]; then
        verdict FAIL "the handler saw release $release, this step delivers $(release_of "$role"): wrong bundle on the stick?"
        return 1
    fi
    # A bundle of another build has the same name and release. When this
    # run's bundle is built for this machine and the one on the stick is not,
    # the refusal is about the stick, not the machine. The platform bundle is
    # built for another machine on purpose: its scenarios judge the refusal.
    if [ "$how" = "stick" ] && [ "$(worker stage-field reason)" = "platform_mismatch" ]; then
        built_for="$(platform_of "$role")"
        # scripts/meticulous-app-update: "This update is for system <bundle>, this machine runs <machine>."
        stick_for="$(worker stage-field message | sed -n 's/^This update is for system \(.*\), this machine runs \(.*\)\.$/\1/p')"
        machine_runs="$(worker stage-field message | sed -n 's/^This update is for system \(.*\), this machine runs \(.*\)\.$/\2/p')"
        if [ -n "$built_for" ] && [ "$built_for" = "$machine_runs" ] && [ -n "$stick_for" ] && [ "$stick_for" != "$built_for" ]; then
            verdict NOTRUN "the $role bundle on the stick is built for $stick_for, this run's for $built_for: copy $(source_of "$file") to the stick and run the scenario again"
            return 1
        fi
    fi
}

# stage <role> <ssh|stick|hawkbit>: delivers a bundle that has to be accepted.
# Sets staged_tx, and stage_reason to the handler's own word for the outcome.
function stage() {
    deliver "$@" || return 1
    stage_reason="$(worker stage-field reason)"
    case "$stage_reason" in
    ok | already_staged | already_installed) ;;
    *)
        verdict FAIL "the $1 bundle was refused ($stage_reason): $(worker stage-field message)"
        return 1
        ;;
    esac
    staged_tx="$(worker tx-id staged)" || staged_tx=""
}

# run_staged <manual|timer> <transaction id>: starts the apply step and waits
# until the transaction is over, however it ends.
function run_staged() {
    worker trigger "$1" || { verdict FAIL "could not start meticulous-app-update@$1.service"; return 1; }
    worker wait-terminal "$2" "$APPLY_WAIT" "meticulous-app-update@$1.service" ||
        { verdict FAIL "transaction $2 did not come to an end"; return 1; }
}

# wait_after_boot <transaction id> <what happened>: until the boot that just
# started has ended the transaction.
function wait_after_boot() {
    # shellcheck disable=SC2086  # two unit names
    worker wait-terminal "$1" "$APPLY_WAIT" $BOOT_UNITS ||
        { verdict FAIL "transaction $1 did not come to an end after $2"; return 1; }
}

# mask_idle_trigger: the backend installs a staged release by itself once the
# machine has rested for two minutes, through meticulous-app-update@idle.service.
# On a bench the machine nearly always rests, so that would race every
# scenario that stages a release and then starts the apply step itself. The
# mask lasts until the machine restarts: it is set again after every restart,
# at the start of every scenario, and undone at the end. Scenario 2 lifts it.
function mask_idle_trigger() {
    worker mask-idle && return 0
    verdict FAIL "could not mask meticulous-app-update@idle.service: the backend may install a staged release by itself"
    return 1
}

# pending_notifications: the backend lists at least one notification nobody
# answered. A backend that does not answer lists none.
function pending_notifications() {
    local count
    count="$(worker pending-count)" || return 1
    case "$count" in "" | *[!0-9]* | 0) return 1 ;; esac
    return 0
}

# to_base: puts the base release back unless the machine is on it with nothing
# staged. What "restore --base" leaves staged is the base release or nothing:
# on another release it stages the base one, in the place of a release that
# waits there; on the base release it stages nothing and takes back a release
# that waits (superseded, "recalled"), so there is nothing to trigger.
function to_base() {
    local id
    [ "$(worker release-state)" != "base" ] || return 0
    echo "    setup: back to the base release (restore --base, then the manual trigger)"
    worker restore-base | sed 's/^/    /' || { verdict FAIL "setup: restore --base refused"; return 1; }
    if id="$(worker tx-id staged)"; then
        run_staged manual "$id" || return 1
    else
        echo "    setup: nothing is staged, so the base release was installed already and nothing is triggered"
    fi
    [ "$(worker release-state)" = "base" ] ||
        { verdict FAIL "setup: the machine is not on its base release after restore --base"; return 1; }
}

# ensure_release <role>: installs the role's release unless the machine is on
# it with nothing staged.
function ensure_release() {
    [ "$(worker release-state)" != "$(release_of "$1")" ] || return 0
    echo "    setup: installing the $1 release"
    stage "$1" ssh || return 1
    # "already_staged" is the release an earlier scenario left waiting for its
    # trigger; it is applied here like one that was just delivered.
    if [ "$stage_reason" != "already_installed" ]; then
        run_staged manual "$staged_tx" || return 1
    fi
    [ "$(worker release-state)" = "$(release_of "$1")" ] ||
        { verdict FAIL "setup: the machine is not on the $1 release"; return 1; }
}

# --- Restarting the machine -------------------------------------------------------

# wait_boot <boot id before>: until the machine answers from another boot.
function wait_boot() {
    local before="$1" deadline now
    deadline=$((SECONDS + BOOT_WAIT))
    echo "    waiting up to $BOOT_WAIT s for the machine to come back"
    while [ "$SECONDS" -lt "$deadline" ]; do
        # The shared connection belongs to the boot that went away.
        ssh "${BENCH_SSH_OPTIONS[@]}" -O exit "root@$MACHINE" >/dev/null 2>&1
        sleep 5
        now="$(mssh "cat /proc/sys/kernel/random/boot_id" 2>/dev/null)" || continue
        if [ -n "$now" ] && [ "$now" != "$before" ]; then
            return 0
        fi
    done
    verdict FAIL "the machine did not come back within $BOOT_WAIT s"
    return 1
}

# reboot_machine <clean|power>: the one place that restarts the machine.
# "power" is reboot -ff: no unit is stopped and nothing is unmounted, as when
# the plug is pulled. reboot still syncs the file systems first, which is what
# lets a fault file written a moment earlier survive it.
function reboot_machine() {
    local before slot_before slot_after
    [ -n "$allow_reboot" ] || die "not restarting the machine without --allow-reboot"
    # U-Boot lowers the boot counter on every start and only this unit puts it
    # back. A cut before that, three times in a row, sends the machine to its
    # other slot.
    if ! worker wait-marked-good "$STEP_WAIT"; then
        verdict FAIL "this boot is not marked good yet; not restarting the machine on top of that"
        return 1
    fi
    before="$(mssh "cat /proc/sys/kernel/random/boot_id")" || { verdict FAIL "the machine does not answer"; return 1; }
    slot_before="$(worker booted-slot)"
    case "$1" in
    clean)
        echo "    restarting the machine"
        mssh "systemctl --no-block reboot"
        ;;
    power)
        echo "    cutting the power"
        mssh "nohup sh -c 'sleep 1; reboot -ff' >/dev/null 2>&1 </dev/null &"
        ;;
    *) die "not a way to restart: $1" ;;
    esac
    wait_boot "$before" || { stopped=1; return 1; }
    # The other slot has its own packages, its own journal and none of what
    # this run set up. Nothing more is done to the machine.
    slot_after="$(worker booted-slot)"
    if [ "$slot_after" != "$slot_before" ]; then
        verdict FAIL "THE MACHINE CAME BACK IN SLOT '$slot_after', it was in '$slot_before'. The run stops here"
        stopped=1
        return 1
    fi
    # The restart cleared the mask.
    mask_idle_trigger
}

# --- The frame of a scenario --------------------------------------------------------

# begin <scenario> <title>
function begin() {
    scenario="$1"
    dir="$out/$1"
    mkdir -p "$dir"
    echo
    echo "=== Scenario $1: $2 ==="
    # Left over from a scenario that ended early: a fault file, the backend's
    # trigger unmasked, and an apply that is still on its way to an end.
    worker between keep
    mask_idle_trigger
    worker wait-no-active "$APPLY_WAIT" ||
        verdict FAIL "a transaction of an earlier scenario is still being applied"
}

# open_scenario [keep]: the state every scenario starts from, and its "before"
# snapshot. "keep" leaves the pending notifications alone.
function open_scenario() {
    local notifications="acknowledge"
    [ "${1:-}" != "keep" ] || notifications="keep"
    if [ "$(worker near-restart)" != "no" ]; then
        verdict NOTRUN "too close to 03:00, when the timer starts the apply step and the nightly restart"
        return 1
    fi
    worker between "$notifications"
    # Also the stop for a snapshot that is not real data.
    "$HERE/snapshot-state.sh" "$MACHINE" "$dir/before" >/dev/null ||
        { verdict FAIL "the snapshot before the scenario failed or is incomplete"; return 1; }
    scenario_since="$(machine_time)"
}

# close_scenario [<more items>]: the "after" snapshot, and what must be the
# same in both.
function close_scenario() {
    local item text items="$BENCH_APP_COMPARED_ITEMS"
    [ -z "${1:-}" ] || items="$items
$1"
    # After a restart the boot counter is one short until this unit ran.
    worker wait-marked-good "$STEP_WAIT" >/dev/null
    "$HERE/snapshot-state.sh" "$MACHINE" "$dir/after" "@$scenario_since" >/dev/null ||
        { verdict FAIL "the snapshot after the scenario is incomplete; slot status and boot environment were not compared"; return 1; }
    while IFS=: read -r item text; do
        if diff -u "$dir/before/$item" "$dir/after/$item" >"$dir/$item.diff"; then
            verdict PASS "$text"
            rm -f "$dir/$item.diff"
        else
            verdict FAIL "$text"
            sed 's/^/    /' "$dir/$item.diff"
        fi
    done <<ITEMS
$items
ITEMS
}

# applied_checks <transaction id> <trigger> <since> <boot smoke sum> <package in the cache>
function applied_checks() {
    check expect-tx "$1" state=applied "trigger=$2" smoke.status=pass
    check expect-installed
    check expect-committed-lock "$1"
    check expect-cache "$5"
    check expect-no-update-notification
    check expect-published "$3"
    check expect-boot-smoke "$4"
    check expect-apps-running
}

# --- The scenarios ----------------------------------------------------------------

function scenario_1() {
    begin 1 "stage by USB stick"
    to_base || return
    open_scenario || return
    deliver r1 stick || return
    check expect-stage "$stage_since" 0 ok usb "$(release_of r1)"
    check expect-tx staged state=staged origin=usb "to.release=$(release_of r1)"
    check expect-usb-done "$stage_since" staged
    check expect-no-os-update-text
    check expect-no-update-notification
    observed "once the stick's progress was gone, the Dial showed no question and no notice about $(release_of r1)"
    check expect-attr app_update_state=staged "app_update_target=$(release_of r1)" app_update_origin=usb
    check expect-published "$stage_since"
    close_scenario
}

# The two installs of scenario 2. Fails when the scenario cannot go on; a
# failed item is a verdict already.
#
# The backend counts the rest from when the machine went idle, not from the
# stage: on a machine that has rested it starts the apply step as soon as it
# sees the release, and that takes the release out of "staged" before the
# bench has read its id and its lockfile. So each release is staged with the
# trigger masked. The backend's starts fail meanwhile, at most twice (on the
# installer's "staged" and on RAUC's end of the run), and it gives up on a
# release only after three: its next try, one or two minutes later, finds
# the trigger unmasked.
function installs_by_itself() {
    local id sum
    stage r1 "$delivery" || return 1
    id="$staged_tx"
    [ -n "$id" ] || { verdict FAIL "the $(release_of r1) bundle left nothing staged"; return 1; }
    worker record-lock "$id"
    sum="$(worker boot-smoke-sum)"
    worker unmask-idle || { verdict FAIL "setup: could not unmask meticulous-app-update@idle.service"; return 1; }
    echo "    waiting up to $REST_WAIT s for the backend's next try, once the machine has rested for 120 s"
    # Any place after "staged": an apply can be over by the first look.
    worker wait-state "$id" "$REST_WAIT" applying verifying rolling_back applied rolled_back failed refused ||
        { verdict FAIL "the backend did not start meticulous-app-update@idle.service for $id within $REST_WAIT s"; return 1; }
    worker wait-terminal "$id" "$APPLY_WAIT" meticulous-app-update@idle.service ||
        { verdict FAIL "transaction $id did not come to an end after the backend started it"; return 1; }
    # From the start of the apply: the publish of the stage came before it.
    applied_checks "$id" idle "$(worker tx-field "$id" times.started)" "$sum" meticulous-backend

    # Masked until the call as well, so that it is the call that starts it:
    # the backend's own start would leave the call nothing staged (409).
    mask_idle_trigger || return 1
    stage r2 "$delivery" || return 1
    id="$staged_tx"
    [ -n "$id" ] || { verdict FAIL "the $(release_of r2) bundle left nothing staged"; return 1; }
    worker record-lock "$id"
    worker unmask-idle || { verdict FAIL "setup: could not unmask meticulous-app-update@idle.service"; return 1; }
    check api-apply || return 1
    worker wait-terminal "$id" "$APPLY_WAIT" meticulous-app-update@idle.service ||
        { verdict FAIL "transaction $id did not come to an end after POST /api/v1/update/app/apply"; return 1; }
    applied_checks "$id" idle "$(worker tx-field "$id" times.started)" "$sum" meticulous-dial
    return 0
}

function scenario_2() {
    begin 2 "installs by itself once the machine rests, then through the REST call"
    to_base || return
    open_scenario || return
    # The one scenario that leaves the apply step to the backend. Whatever
    # happened, the trigger is masked again for the next one.
    if ! installs_by_itself; then
        mask_idle_trigger
        return
    fi
    mask_idle_trigger || return
    close_scenario
}

function scenario_3() {
    local id
    begin 3 "reboot with a bundle staged"
    to_base || return
    open_scenario || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    worker record-lock "$id"
    reboot_machine clean || return
    wait_after_boot "$id" "the boot" || return
    check expect-tx "$id" state=applied trigger=boot smoke.status=pass
    check expect-boot-order
    check expect-marked-good
    check expect-installed
    check expect-committed-lock "$id"
    check expect-apps-running "$STEP_WAIT"
    check expect-no-notification "app-update-*"
    noted "Did the splash screen show 'Installing update' during the boot"
    close_scenario
}

function scenario_4() {
    local id since waited=0
    begin 4 "the 03:00 trigger"
    to_base || return
    open_scenario || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    since="$(machine_time)"
    run_staged timer "$id" || return
    # The nightly duty follows the apply in the same run.
    worker wait-unit meticulous-app-update@timer.service 900
    check expect-tx "$id" state=applied trigger=timer
    check expect-starts "$since" 1 meticulous-backend.service meticulous-dial.service
    check expect-no-notification "app-update-*"
    check expect-installed
    check expect-apps-running

    echo "    nothing staged now. The nightly restart is skipped unless backend and Dial have run for 600 s: waiting for that"
    until worker apps-settled 600; do
        [ "$waited" -lt 720 ] || { verdict FAIL "backend and Dial do not stay up for 600 s"; return; }
        sleep 30
        waited=$((waited + 30))
    done
    since="$(machine_time)"
    worker trigger timer || { verdict FAIL "could not start meticulous-app-update@timer.service"; return; }
    worker wait-unit meticulous-app-update@timer.service 900 ||
        { verdict FAIL "meticulous-app-update@timer.service did not end"; return; }
    check expect-starts "$since" 1 meticulous-backend.service meticulous-dial.service
    check expect-no-notification "app-update-*"
    check expect-journal staged= active=
    check expect-apps-running "$STEP_WAIT"
    verdict INFO "the real night is not part of this scenario: run 'evening' today and 'morning' tomorrow"
    close_scenario
}

function scenario_5() {
    local before
    begin 5 "wrong platform"
    open_scenario || return
    before="$(worker journal-summary)"
    deliver platform stick || return
    check expect-stage "$stage_since" 21 platform_mismatch usb
    check expect-usb-done "$stage_since" refused
    check expect-refusal-shown
    check expect-no-os-update-text
    check expect-os-update-idle
    expect "no transaction was created or moved" [ "$(worker journal-summary)" = "$before" ]
    verdict INFO "the failure notification stays on the Dial; scenario 17 uses it"
    close_scenario "$BENCH_APP_REFUSED_ITEMS"
}

function scenario_6() {
    local before revision gate base r1
    begin 6 "database gate"
    if ! worker history-revision >/dev/null; then
        verdict NOTRUN "the machine has no history database, so the gate has nothing to refuse; pull a shot first"
        return
    fi
    # The gate is asked only when the release changes the backend: a release
    # with the installed backend converts nothing and is staged. So the setup
    # is the base release, or r1 where the image has dbgate's backend.
    if ! gate="$(worker backend-of dbgate)" || ! base="$(worker backend-of base)" || ! r1="$(worker backend-of r1)"; then
        verdict FAIL "setup: the backend that the image, the dbgate bundle or the r1 bundle pins cannot be read"
        return
    fi
    if [ "$base" != "$gate" ]; then
        to_base || return
    elif [ "$r1" != "$gate" ]; then
        echo "    setup: the image has the backend of the dbgate bundle ($gate), so the scenario starts from r1"
        ensure_release r1 || return
    else
        verdict NOTRUN "the dbgate bundle has the backend of both the image and r1 ($gate), so nothing is converted and the gate is never asked: build it from another backend"
        return
    fi
    open_scenario || return
    before="$(worker journal-summary)"
    revision="$(worker history-revision)"
    deliver dbgate "$delivery" || return
    check expect-stage "$stage_since" 26 db_revision
    expect "no transaction was created or moved" [ "$(worker journal-summary)" = "$before" ]
    # Neither backend knows the revision, so there is nothing to convert with.
    expect "the history database is at the revision it was at" [ "$(worker history-revision)" = "$revision" ]
    close_scenario "$BENCH_APP_REFUSED_ITEMS"
}

function scenario_7() {
    local id since
    begin 7 "rollback after a failed check"
    ensure_release r1 || return
    open_scenario || return
    stage r2 "$delivery" || return
    id="$staged_tx"
    worker mask-dial || { verdict FAIL "setup: could not mask the Dial while it runs"; worker unmask-dial; return; }
    since="$(machine_time)"
    if run_staged manual "$id"; then
        check expect-tx "$id" state=rolled_back
        check expect-attr app_update_state=rolled_back "app_update_error=smoke:*" "app_smoke_status!=none" "app_smoke_failed_checks!=none"
        check expect-no-crash-report "$since"
    fi
    worker unmask-dial || verdict FAIL "the Dial is still masked or does not start"
    # Versions back: dpkg at the pins of the lockfile, which is still r1's.
    check expect-installed
    check expect-status "release=$(release_of r1)"
    check expect-apps-running "$STEP_WAIT"
    close_scenario
}

function scenario_8() {
    local id
    begin 8 "back to base"
    ensure_release r1 || return
    open_scenario || return
    stage base "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied
    check expect-plan "$id" all=base
    check expect-cache empty
    check expect-installed

    ensure_release r1 || return
    worker restore-base | sed 's/^/    /' || { verdict FAIL "restore --base refused"; return; }
    id="$(worker tx-id staged)" || { verdict FAIL "restore --base staged nothing"; return; }
    check expect-tx "$id" state=staged origin=manual
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied
    check expect-plan "$id" all=base
    check expect-cache empty
    check expect-installed
    expect "the machine is on its base release again" [ "$(worker release-state)" = "base" ]
    close_scenario
}

function scenario_9() {
    local id
    begin 9 "skip releases both ways"
    ensure_release r1 || return
    open_scenario || return
    stage r3 "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied
    check expect-installed
    check expect-status "release=$(release_of r3)"

    stage r1 "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied
    # r1 pins the Dial and the watcher of the image, which only the image has.
    check expect-plan "$id" meticulous-dial=base meticulous-watcher=base
    check expect-installed
    check expect-status "release=$(release_of r1)"
    close_scenario
}

# The second half of scenario 10: with flashing switched off the new files
# are installed and nothing waits for the ESP32.
function firmware_without_flashing() {
    local id
    worker flashing set true || { verdict FAIL "setup: could not set disallow_firmware_flashing"; return 1; }
    stage firmware "$delivery" || return 1
    id="$staged_tx"
    run_staged manual "$id" || return 1
    check expect-tx "$id" state=applied firmware.changed=true firmware.result=not_applied
    check expect-attr app_update_firmware=not_applied
    check firmware-report "$id"
}

function scenario_10() {
    local id
    begin 10 "firmware change"
    if ! worker esp-responding >/dev/null; then
        verdict NOTRUN "the ESP32 does not answer, so there is nothing to wait for"
        return
    fi
    to_base || return
    # A run that ended on other firmware files left flashing switched off and
    # a note of what it was. On the image's files it goes back.
    worker flashing restore ||
        { verdict FAIL "setup: disallow_firmware_flashing, left switched by an earlier run, was not put back"; return; }
    open_scenario || return
    stage firmware "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied firmware.changed=true firmware.result=applied
    check expect-attr app_update_firmware=applied
    check firmware-report "$id"

    to_base || return
    firmware_without_flashing
    # The image's firmware files go back before flashing is allowed again:
    # with other files in place the next backend start would flash them.
    if to_base; then
        worker flashing restore || verdict FAIL "disallow_firmware_flashing was not put back"
    else
        verdict FAIL "THE FIRMWARE FILES ARE NOT THE IMAGE'S and flashing stays switched off. Run 'meticulous-app-update restore --base' and the manual trigger before allowing it again"
    fi
    close_scenario
}

# power_cut_at <state:step> <end state>: applies r1 from base, cuts the power
# while the installer sits at the step, and expects the end state after the boot.
function power_cut_at() {
    local place="$1" id
    echo "  -- power loss at $place"
    to_base || return 1
    stage r1 "$delivery" || return 1
    id="$staged_tx"
    worker set-fault run "hang@$place" || { verdict FAIL "setup: could not set the fault"; return 1; }
    worker trigger manual
    worker wait-hang "$place" "$APPLY_WAIT" || { verdict FAIL "the installer never stopped at $place"; return 1; }
    reboot_machine power || return 1
    wait_after_boot "$id" "the power loss at $place" || return 1
    check expect-tx "$id" "state=$2"
    check expect-installed
    check expect-apps-running "$STEP_WAIT"
    check expect-marked-good
}

function scenario_11() {
    local id
    begin 11 "crash and power loss"
    to_base || return
    open_scenario || return
    # dpkg is finished by the boot unit and the release is verified and kept.
    power_cut_at applying:install applied || return
    power_cut_at verifying:smoke applied || return

    echo "  -- power loss at rolling_back:install"
    ensure_release r1 || return
    stage r2 "$delivery" || return
    id="$staged_tx"
    # A Dial that cannot start is what sends the apply into its rollback.
    worker mask-dial || { verdict FAIL "setup: could not mask the Dial while it runs"; worker unmask-dial; return; }
    worker set-fault run hang@rolling_back:install
    worker trigger manual
    if ! worker wait-hang rolling_back:install "$APPLY_WAIT"; then
        verdict FAIL "the installer never stopped at rolling_back:install"
        worker unmask-dial
        return
    fi
    if reboot_machine power && wait_after_boot "$id" "the power loss at rolling_back:install"; then
        check expect-tx "$id" state=rolled_back
    fi
    [ -z "$stopped" ] || return
    worker unmask-dial || verdict FAIL "the Dial is still masked or does not start"
    check expect-installed
    check expect-apps-running "$STEP_WAIT"

    echo "  -- the installer dies at applying:install"
    to_base || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    worker set-fault run exit@applying:install
    run_staged manual "$id" || return
    check expect-tx "$id" state=rolled_back
    check expect-installed
    check expect-apps-running "$STEP_WAIT"
    close_scenario
}

function scenario_12() {
    local first second since
    begin 12 "concurrency"
    to_base || return
    open_scenario || return

    echo "  -- a second bundle is staged during an apply"
    stage r1 "$delivery" || return
    first="$staged_tx"
    worker trigger manual
    worker wait-state "$first" "$STEP_WAIT" "applying" "verifying" || { verdict FAIL "the apply did not start"; return; }
    deliver r2 ssh || return
    check expect-stage "$stage_since" 0 ok
    worker wait-terminal "$first" "$APPLY_WAIT" || { verdict FAIL "transaction $first did not come to an end"; return; }
    check expect-tx "$first" state=applied
    second="$(worker tx-id staged)" || { verdict FAIL "the second bundle is not staged"; return; }
    check expect-tx "$second" state=staged "to.release=$(release_of r2)"
    check expect-overlap "$first" "$second"
    run_staged manual "$second" || return
    check expect-tx "$second" state=applied
    # No mixed set: dpkg is at the pins of one lockfile, the second one.
    check expect-installed
    check expect-status "release=$(release_of r2)"

    echo "  -- a stick is plugged during an apply"
    to_base || return
    # The stick has to arrive while the apply runs: it is ready before that starts.
    echo ">>> USB STICK: get the stick ready with $(source_of "$(bundle_of r2)") as its only .raucb file. You are told when to plug it."
    ready "Press Enter once the stick is ready and out of the computer" ||
        { verdict NOTRUN "nobody got the stick ready within $STICK_WAIT s"; return; }
    stage r1 ssh || return
    first="$staged_tx"
    worker trigger manual
    worker wait-state "$first" "$STEP_WAIT" "applying" "verifying" || { verdict FAIL "the apply did not start"; return; }
    deliver r2 stick "$STEP_WAIT" || return
    check expect-stage "$stage_since" 0 ok usb
    worker wait-terminal "$first" "$APPLY_WAIT" || { verdict FAIL "transaction $first did not come to an end"; return; }
    check expect-tx "$first" state=applied origin=manual
    second="$(worker tx-id staged)" || { verdict FAIL "the bundle of the stick is not staged"; return; }
    check expect-tx "$second" state=staged origin=usb "to.release=$(release_of r2)"
    check expect-overlap "$first" "$second"
    run_staged manual "$second" || return
    check expect-tx "$second" state=applied
    check expect-installed

    echo "  -- a stick is plugged while the handler of a hawkBit delivery runs"
    to_base || return
    # The window is the hold below, which the handler's 30 s on the journal
    # lock caps. It cannot be longer, so it starts once the person is ready.
    ready "USB STICK: the same stick again. Press Enter with it in your hand, then plug it in within 15 s" ||
        { verdict NOTRUN "nobody was ready with the stick within $STICK_WAIT s"; return; }
    since="$(machine_time)"
    echo ">>> PLUG IT IN NOW, within 15 s."
    # The hold keeps the first handler, and with it RAUC, busy for that long.
    worker rauc-install "$WORK/bundles/r1.raucb" hawkbit 25 | sed 's/^/    /'
    if ! worker wait-staged "$(release_of r2)" "$STEP_WAIT"; then
        verdict NOTRUN "the stick was not seen; repeat the scenario"
        return
    fi
    echo ">>> Unplug the stick."
    check expect-tx last state=superseded origin=hawkbit "to.release=$(release_of r1)"
    check expect-tx staged state=staged origin=usb "to.release=$(release_of r2)"
    if first="$(worker tx-id last)"; then
        check expect-usb-waited "$since" "$first"
    fi
    close_scenario
}

function scenario_13() {
    local saved slot id
    begin 13 "full image over a slot"
    saved="$(worker thirteen load)"
    if [ -z "$saved" ]; then
        # An installed release, so that the cache holds a package, and a
        # staged one on top: the rewritten slot must have neither.
        ensure_release r1 || return
        check expect-cache meticulous-backend
        stage r2 "$delivery" || return
        worker thirteen save "$staged_tx"
        verdict INFO "part 1 of 2 done: $(release_of r1) is installed and transaction $staged_tx is staged in this slot"
        echo ">>> By hand now, as the README says: boot the other slot, install this same"
        echo ">>> image from there by USB so that it lands in this slot, let the machine boot"
        echo ">>> it, and run scenario 13 again."
        keep_state=1
        return
    fi
    slot="${saved%% *}"
    id="${saved#* }"
    if [ "$(worker booted-slot)" != "$slot" ]; then
        verdict NOTRUN "part 2 of 2: the machine is not booted from slot $slot, where transaction $id was staged"
        keep_state=1
        return
    fi
    check expect-superseded "$id" slot_rewritten
    check expect-cache empty
    check expect-journal staged= active=
    # The image's own lockfile and packages again, and that is what it reports.
    check expect-installed
    check expect-versions-reported
    expect "the rewritten slot is on its base release" [ "$(worker release-state)" = "base" ]
    worker thirteen clear
}

function scenario_14() {
    local id cut
    begin 14 "verify limit"
    to_base || return
    open_scenario || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    # The fault holds the installer in its verification, so that every cut
    # lands there and nowhere else.
    worker set-fault slot hang@verifying:smoke || { verdict FAIL "setup: could not set the fault"; return; }
    worker trigger manual
    worker wait-hang verifying:smoke "$APPLY_WAIT" || { verdict FAIL "the installer never reached verifying:smoke"; return; }
    for cut in 1 2; do
        worker set-fault slot hang@verifying:smoke
        reboot_machine power || return
        worker wait-hang verifying:smoke "$APPLY_WAIT" ||
            { verdict FAIL "boot $cut after a power loss did not verify again"; return; }
        check expect-tx "$id" state=verifying "attempts.verify=$cut"
    done
    reboot_machine power || return
    wait_after_boot "$id" "the third power loss" || return
    check expect-tx "$id" state=rolled_back
    check expect-installed
    check expect-apps-running "$STEP_WAIT"
    check expect-marked-good
    verdict INFO "what the boot unit did in the third boot is in $dir/after/app-update-units-journal.txt"
    close_scenario
}

function scenario_15() {
    local id
    begin 15 "stuck installer copy"
    to_base || return
    open_scenario || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    worker set-fault slot hang@applying:install || { verdict FAIL "setup: could not set the fault"; return; }
    reboot_machine clean || return
    wait_after_boot "$id" "the boot" || return
    check expect-tx "$id" state=rolled_back trigger=boot error.reason=installer_error
    check expect-installed
    check expect-apps-running "$STEP_WAIT"
    check expect-marked-good
    close_scenario
}

function scenario_16() {
    local id
    begin 16 "recall"
    ensure_release r1 || return
    open_scenario || return
    stage r2 "$delivery" || return
    id="$staged_tx"
    # The bundle of the release that is installed takes the staged one back.
    deliver r1 "$delivery" || return
    check expect-stage "$stage_since" 0 already_installed
    check expect-superseded "$id" recalled
    check expect-journal staged= active=
    worker trigger manual
    worker wait-unit meticulous-app-update@manual.service "$STEP_WAIT"
    # Nothing was applied: the recalled transaction is still the newest.
    check expect-tx last "id=$id"
    check expect-status "release=$(release_of r1)" release_match=true
    close_scenario
}

function scenario_17() {
    local id
    begin 17 "a notification is pending when the Dial restarts"
    # On r1 the r2 release changes the Dial only, so the backend, which holds
    # the notifications in memory, keeps running.
    ensure_release r1 || return
    open_scenario keep || return
    if ! pending_notifications; then
        echo "    nothing is pending: making the notification of scenario 5"
        deliver platform stick || return
    fi
    if ! pending_notifications; then
        verdict NOTRUN "no notification is pending"
        return
    fi
    stage r2 "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied
    check expect-installed
    verdict INFO "checks waived for the pending notification: $(worker tx-field "$id" smoke.waived)"
    expect "the notification is still pending after the apply" pending_notifications
    observed "the Dial played its ready animation first and showed the notification after it"
    close_scenario
}

function scenario_18() {
    local id round
    begin 18 "known bad release"
    ensure_release r1 || return
    open_scenario || return
    for round in 1 2; do
        echo "  -- hawkBit delivery $round, which is made to roll back"
        stage r2 hawkbit || return
        id="$staged_tx"
        check expect-stage "$stage_since" 0 ok hawkbit
        worker set-fault run exit@applying:install
        run_staged manual "$id" || return
        check expect-tx "$id" state=rolled_back origin=hawkbit
    done
    echo "  -- the third hawkBit delivery"
    deliver r2 hawkbit || return
    check expect-stage "$stage_since" 30 known_bad hawkbit
    check expect-journal staged= active=
    echo "  -- the same release by USB"
    deliver r2 stick || return
    check expect-stage "$stage_since" 0 ok usb
    check expect-tx staged state=staged origin=usb "to.release=$(release_of r2)"
    close_scenario
}

# base_staged: stages the image's release over the one with the newer database.
# Sets staged_tx.
function base_staged() {
    worker restore-base | sed 's/^/    /' || { verdict FAIL "restore --base refused"; return 1; }
    staged_tx="$(worker tx-id staged)" || { verdict FAIL "restore --base staged nothing"; return 1; }
}

function scenario_19() {
    local id old new shots
    begin 19 "a newer history database and back"
    if ! worker history-revision >/dev/null; then
        verdict NOTRUN "the machine has no history database, so there is nothing to convert; pull a shot first"
        return
    fi
    if [ "$(worker db-migration)" != "yes" ]; then
        verdict NOTRUN "this image's installer cannot convert the history database: it needs an image built with the backend downgrade path"
        return
    fi
    to_base || return
    old="$(worker history-revision)"
    open_scenario || return
    shots="$(worker history-shots)" || { verdict FAIL "setup: the shots of the history database cannot be counted"; return; }

    echo "  -- up, taken back: the installer dies during the checks"
    stage dbnext "$delivery" || return
    id="$staged_tx"
    worker set-fault run exit@verifying:smoke
    run_staged manual "$id" || return
    check expect-tx "$id" state=rolled_back "db.current=$old" db.migration=up
    new="$(worker tx-field "$id" db.target)"
    check expect-history "$old" "$shots"
    check expect-installed

    echo "  -- up"
    stage dbnext "$delivery" || return
    id="$staged_tx"
    run_staged manual "$id" || return
    check expect-tx "$id" state=applied db.migration=up
    check expect-history "$new" "$shots" with-note
    check expect-kept-copy none
    check expect-installed

    echo "  -- down, taken back: the installer dies once the database is converted"
    base_staged || return
    id="$staged_tx"
    worker set-fault run exit@applying:install
    run_staged manual "$id" || return
    check expect-tx "$id" state=rolled_back "db.current=$new" "db.target=$old" db.migration=down
    # The note is what the older revision has no place for: only the copy had it.
    check expect-history "$new" "$shots" with-note
    check expect-installed

    echo "  -- down, with a power loss once the database is converted"
    base_staged || return
    id="$staged_tx"
    worker set-fault run hang@applying:install || { verdict FAIL "setup: could not set the fault"; return; }
    worker trigger manual
    worker wait-hang applying:install "$APPLY_WAIT" || { verdict FAIL "the installer never stopped at applying:install"; return; }
    expect "the outgoing backend took the history database down before dpkg replaced it" [ "$(worker history-revision)" = "$old" ]
    reboot_machine power || return
    wait_after_boot "$id" "the power loss at applying:install" || return
    check expect-tx "$id" state=applied db.migration=down
    check expect-history "$old" "$shots"
    check expect-kept-copy "$new" "$shots"
    check expect-installed
    check expect-apps-running "$STEP_WAIT"
    check expect-marked-good
    expect "the machine is on its base release again" [ "$(worker release-state)" = "base" ]
    verdict INFO "the packed copy of the database stays in /meticulous-user/history until the next app release is installed"
    close_scenario
}

function scenario_evening() {
    local id
    begin evening "leave a release staged for the night"
    to_base || return
    open_scenario || return
    stage r1 "$delivery" || return
    id="$staged_tx"
    check expect-no-update-notification
    check expect-tx "$id" state=staged
    # Without the mask the backend would install it once the machine rests.
    verdict INFO "meticulous-app-update@idle.service stays masked until 'morning' or a restart of the machine, so $(release_of r1) waits for 03:00"
    verdict INFO "leave the machine switched on and alone until 03:10, then run: $0 $MACHINE morning"
    keep_state=1
}

function scenario_morning() {
    begin morning "the night's 03:00 run"
    check morning
    check expect-apps-running
    # What "evening" left masked.
    worker unmask-idle || verdict FAIL "meticulous-app-update@idle.service is still masked"
}

# --- Run ----------------------------------------------------------------------------

# shellcheck disable=SC2329  # called by the EXIT trap
function cleanup() {
    local left leave="leave"
    echo
    if [ -n "$stopped" ]; then
        # What this run set up is in the slot the machine was in: a fault
        # file, a masked Dial, a setting. Undoing it from here would undo
        # nothing and lose the notes of what there is to undo.
        echo "NOT cleaning up on $MACHINE: it did not come back, or came back in its other slot."
        echo "Once it runs the slot it was in, run there:"
        echo "  bash $WORK/worker.sh leave"
        return
    fi
    # A release left staged on purpose waits for another trigger than the
    # backend's: 03:00 after "evening", the image install of scenario 13.
    [ -z "$keep_state" ] || leave="leave hold"
    echo "Cleaning up on $MACHINE"
    if ! mssh "[ ! -e '$WORK/worker.sh' ] || bash '$WORK/worker.sh' $leave"; then
        echo "WARNING: could not clean up on the machine. Once it answers, run there:"
        echo "  bash $WORK/worker.sh $leave"
        return
    fi
    if [ -n "$keep_state" ]; then
        echo "meticulous-app-update@idle.service stays masked until the machine restarts, so the backend installs no staged release by itself."
        echo "To let it: systemctl unmask --runtime meticulous-app-update@idle.service"
    fi
    left="$(worker release-state 2>/dev/null)"
    echo "The machine is left on: ${left:-an unknown release}"
    [ "${left:-base}" = "base" ] ||
        echo "To put the image's own release back: meticulous-app-update restore --base; systemctl start meticulous-app-update@manual.service"
    # The first half of scenario 13 waits there for its second half, and a
    # setting that could not be put back for the run that can.
    mssh "[ -e '$WORK/scenario13' ] || [ -e '$WORK/flashing-was' ] || rm -rf '$WORK'" ||
        echo "WARNING: could not remove $WORK on the machine"
}

bench_identify
bench_preflight

if [ -z "$yes" ]; then
    echo
    echo "Scenarios: $scenarios"
    echo "This installs app releases on $MACHINE and restarts its backend, Dial and watcher"
    echo "many times. A scenario that fails half way can leave another release installed."
    if [ -n "$allow_reboot" ]; then
        echo "With --allow-reboot it also RESTARTS THE MACHINE and CUTS ITS POWER."
    fi
    echo "Bench machines only: nobody may be using it."
    printf "Type yes to start: "
    read -r answer
    [ "$answer" = "yes" ] || die "not started"
fi

mssh "mkdir -p '$WORK/bundles'" || die "cannot create $WORK on the machine"
trap cleanup EXIT
mscp "$HERE/remote/app-bundle-worker.sh" "$WORK/worker.sh" || die "could not copy the worker"

problems="$(worker preflight)" || die "the preflight could not run on the machine"
[ -z "$problems" ] || die "the machine is not ready:
$problems"
# From here on a staged release waits for the trigger of its scenario.
worker mask-idle || die "could not mask meticulous-app-update@idle.service on the machine"

# Every bundle goes to the machine once, also the ones for the stick: its rauc
# checks the signature against the machine's keyring and says what is inside.
for role in $needed_roles; do
    file="$(bundle_of "$role")" || exit 1
    echo "Copying the $role bundle: $(basename "$file")"
    mscp "$file" "$WORK/bundles/$role.raucb" || die "could not copy $file"
    info="$(mssh "rauc info --output-format=json '$WORK/bundles/$role.raucb'")" ||
        die "rauc info rejects $file on the machine"
    echo "$info" >"$out/bundles/$role.rauc-info.json"
    # Only a bundle without a slot image and without hooks is ever installed.
    echo "$info" | python3 -c '
import json, sys
info = json.load(sys.stdin)
if info["compatible"] != "rauc-meticulous-update" or info["images"] or info["hooks"]:
    sys.exit("not a handler-only bundle")
print(info["version"])
' >"$out/bundles/$role.release" || die "$file carries a slot image or a hook; refusing to use it"
done

keep_state=""
scenario_since=""
# Set when the machine did not come back as it was. Nothing more is tried then.
stopped=""
for name in $scenarios; do
    if [ -n "$stopped" ]; then
        scenario="$name"
        verdict NOTRUN "the run was stopped before this scenario"
        continue
    fi
    if restarts_machine "$name" && [ -z "$allow_reboot" ]; then
        scenario="$name"
        verdict NOTRUN "this scenario restarts the machine; run it with --allow-reboot"
        continue
    fi
    "scenario_$name"
done

scenario="end"
if [ "$restore" = "restore" ] && [ -z "$keep_state" ] && [ -z "$stopped" ]; then
    echo
    echo "=== Back to the base release ==="
    worker between acknowledge
    mask_idle_trigger
    # A scenario that stopped early can have left its apply on the way. Base
    # staged behind it would stay staged: that run takes one transaction.
    if worker wait-no-active "$APPLY_WAIT"; then
        to_base
    else
        verdict FAIL "a transaction is still being applied; the machine was not returned to its base release"
    fi
fi

echo
echo "=== Verdict ==="
cat "$verdicts"
echo
echo "Snapshots and diffs: $out"
if [ "$failed" -ne 0 ]; then
    echo "CHECK 4: FAIL"
    exit 1
elif [ "$incomplete" -ne 0 ]; then
    echo "CHECK 4: INCOMPLETE (nothing failed, but not everything was run or observed; see the NOTRUN lines)"
    exit 2
fi
echo "CHECK 4: PASS"
exit 0
