#!/bin/bash
# The machine side of bench/check-app-bundle.sh, which copies it to the machine
# and calls it once per step. Do not run it by hand.
#
# One command per call. An assertion prints one line per thing it looked at:
# "PASS <what>" or "FAIL <what>", now and then "INFO <what>" or "NOTRUN <why>".
# Any other line is detail. The exit status is 0 when nothing failed, 1 when an
# assertion failed or a wait ran out, and something else when the command
# itself could not do its work.
#
# Most commands only read. The ones that change the machine say so in their
# name: rauc-install, trigger, api-apply, acknowledge-all, restore-base,
# set-fault, clear-faults, mask-dial, unmask-dial, mask-idle, unmask-idle,
# flashing, between, thirteen, leave. None of them restarts the machine, and
# none touches a slot or the boot environment.
#
# usage: app-bundle-worker.sh <command> [<argument>...]

# The commands are the cmd_ functions and are called by name, which shellcheck
# cannot follow.
# shellcheck disable=SC2329

set -o pipefail

# For the tests, which run the worker against a folder and a stand-in backend
# instead of a machine.
readonly ROOT="${BENCH_APP_ROOT:-}"
readonly API="${BENCH_APP_API:-http://127.0.0.1:8080}"
readonly POLL="${BENCH_APP_POLL:-3}"
# Seconds to watch for a notification that must not come. The backend needs
# a moment to post one.
readonly QUIET="${BENCH_APP_QUIET:-20}"
# Seconds a check waits for what it expects before it fails. Each one ends as
# soon as that happens.
readonly STEP_WAIT="${BENCH_APP_STEP_WAIT:-600}"

WORK="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly WORK
readonly TMP="$WORK/tmp"
readonly TREE="$ROOT/meticulous-user/.app-update"
readonly RUN="$ROOT/run/meticulous-app-update"
readonly COMMITTED_LOCK="$ROOT/opt/app-lock.json"
readonly BASE_LOCK="$ROOT/opt/meticulous-base-debs/app-lock.json"
# Where the hawkBit client downloads a bundle to. The installer takes a bundle
# for hawkBit's when this file exists.
readonly HAWKBIT_BUNDLE="$ROOT/meticulous-user/bundleVerify.raucb"
readonly UPDATER="rauc-hawkbit-updater.service"
readonly HISTORY="$ROOT/meticulous-user/history"
readonly APPS="meticulous-backend meticulous-dial meticulous-watcher meticulous-web-ui meticulous-plotter-ui meticulous-crash-reporter meticulous-firmware"
readonly APP_UNITS="meticulous-backend.service meticulous-dial.service meticulous-watcher.service"
readonly TERMINAL_STATES="applied rolled_back failed refused superseded"
# What the backend starts by itself for a staged release once the machine has
# rested for two minutes.
readonly IDLE_TRIGGER="meticulous-app-update@idle.service"

function pass() { echo "PASS $*"; }
function fail() { echo "FAIL $*"; }
function info() { echo "INFO $*"; }
function notrun() { echo "NOTRUN $*"; }

function usage() {
    echo "usage: $0 <command> [<argument>...]; the commands are the cmd_ functions of this file" >&2
    exit 64
}

# The machine has python3 with the standard library and no jq, so everything
# that reads JSON or talks to the backend goes through this helper.
read -r -d '' JS <<'PY'
import fnmatch, hashlib, json, sys, urllib.error, urllib.request


def load(path):
    try:
        with open(path) as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def dig(value, path):
    """The value at a dotted path; None when any part of it is missing."""
    for key in [part for part in path.split(".") if part]:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and key.lstrip("-").isdigit() and -len(value) <= int(key) < len(value):
            value = value[int(key)]
        else:
            return None
    return value


def text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def transactions(journal):
    """Newest first: the active one, the staged one, then the history backwards."""
    found = [journal.get("active"), journal.get("staged"), *reversed(journal.get("history") or [])]
    return [entry for entry in found if isinstance(entry, dict)]


def select(journal, selector):
    if not isinstance(journal, dict):
        return None
    if selector in ("active", "staged"):
        entry = journal.get(selector)
        return entry if isinstance(entry, dict) else None
    if selector == "last":
        history = [entry for entry in journal.get("history") or [] if isinstance(entry, dict)]
        return history[-1] if history else None
    every = transactions(journal)
    if selector == "current":
        return every[0] if every else None
    return next((entry for entry in every if entry.get("id") == selector), None)


def journal_lines():
    for line in sys.stdin:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        # systemd's own lines about a unit: "Started ...", "Finished ...".
        if isinstance(entry, dict) and str(entry.get("_PID")) == "1" and isinstance(entry.get("MESSAGE"), str):
            yield entry


def main(command, *arguments):
    if command == "get":
        print(text(dig(load(arguments[0]), arguments[1])))
    elif command == "tx":
        entry = select(load(arguments[0]), arguments[1])
        if entry is None:
            return 1
        print(json.dumps(entry))
    elif command == "summary":
        journal = load(arguments[0])
        journal = journal if isinstance(journal, dict) else {}
        last = select(journal, "last") or {}
        print("active={} staged={} last={}:{}".format(
            text(dig(journal, "active.id")), text(dig(journal, "staged.id")), text(last.get("id")), text(last.get("state"))))
    elif command == "match":
        # match <label> <file> <path>=<glob>|<path>!=<glob>...
        label, value = arguments[0], load(arguments[1])
        if value is None:
            print(f"FAIL {label}: {arguments[1]} is missing or not JSON")
            return 0
        for pair in arguments[2:]:
            path, _, expected = pair.partition("=")
            negated = path.endswith("!")
            path = path.rstrip("!")
            actual = text(dig(value, path))
            if fnmatch.fnmatchcase(actual, expected) != negated:
                print(f'PASS {label}: {path} is "{actual}"')
            else:
                print(f'FAIL {label}: {path} is "{actual}", expected {"anything but " if negated else ""}"{expected}"')
    elif command == "same":
        first, second = load(arguments[0]), load(arguments[1])
        return 0 if first is not None and first == second else 1
    elif command == "same-release":
        # The same release name and the same seven packages, whatever else the
        # two lockfiles say.
        def pins(lock):
            apps = dig(lock, "apps")
            apps = apps if isinstance(apps, dict) else {}
            return dig(lock, "release.version"), {name: (dig(app, "version"), dig(app, "sha256")) for name, app in apps.items()}
        first, second = pins(load(arguments[0])), pins(load(arguments[1]))
        return 0 if first[0] and first[1] and first == second else 1
    elif command == "sha256":
        try:
            with open(arguments[0], "rb") as file:
                print(hashlib.sha256(file.read()).hexdigest())
        except OSError:
            return 1
    elif command == "body":
        # body <key>=<string>|<key>:=<json>...
        body = {}
        for pair in arguments:
            key, _, value = pair.partition("=")
            if key.endswith(":"):
                body[key[:-1]] = json.loads(value)
            else:
                body[key] = value
        print(json.dumps(body))
    elif command == "http":
        # http <method> <url> [<body>]: prints "HTTP <code>" and then the answer.
        data = arguments[2].encode() if len(arguments) > 2 else (b"" if arguments[0] == "POST" else None)
        headers = {"Content-Type": "application/json"} if len(arguments) > 2 else {}
        request = urllib.request.Request(arguments[1], data=data, method=arguments[0], headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                code, body = answer.status, answer.read()
        except urllib.error.HTTPError as error:
            code, body = error.code, error.read()
        except OSError as error:
            code, body = 0, str(error).encode()
        print(f"HTTP {code}")
        print(body.decode(errors="replace"))
    elif command == "notes":
        # One line per notification: id, first response, message.
        listed = load(arguments[0])
        for note in listed if isinstance(listed, list) else []:
            if not isinstance(note, dict):
                continue
            responses = note.get("responses") or []
            first = responses[0] if isinstance(responses, list) and responses else ""
            message = " ".join(str(note.get("message") or "").split())
            print("\x1f".join((str(note.get("id") or ""), str(first), message)))
    elif command == "plan":
        # plan <transaction file> <package|all>=<source>...
        entry = load(arguments[0]) or {}
        installs = {step.get("package"): step.get("source") for step in entry.get("plan") or []
                    if isinstance(step, dict) and step.get("action") == "install"}
        listed = ", ".join(f"{package} from {source}" for package, source in installs.items()) or "nothing"
        for pair in arguments[1:]:
            package, _, source = pair.partition("=")
            if package == "all":
                ok = bool(installs) and all(found == source for found in installs.values())
                print(f"{'PASS' if ok else 'FAIL'} the plan installs every package from {source} (it installs {listed})")
            else:
                ok = installs.get(package) == source
                print(f"{'PASS' if ok else 'FAIL'} the plan installs {package} from {source} (it installs {listed})")
    elif command == "journal-count":
        print(sum(1 for entry in journal_lines() if entry["MESSAGE"].startswith(arguments[0])))
    elif command == "boot-order":
        # boot-order <unit that must be done> <unit that must start after it>
        done = started = None
        for entry in journal_lines():
            try:
                at = int(entry.get("__MONOTONIC_TIMESTAMP")) / 1e6
            except (TypeError, ValueError):
                continue
            if entry.get("UNIT") == arguments[0] and entry["MESSAGE"].startswith("Finished "):
                done = at
            elif entry.get("UNIT") == arguments[1] and started is None and entry["MESSAGE"].startswith(("Starting ", "Started ")):
                started = at
        if done is None:
            print(f"FAIL {arguments[0]} did not finish in this boot")
        elif started is None:
            print(f"FAIL {arguments[1]} has no start in this boot's journal")
        elif done <= started:
            print(f"PASS {arguments[0]} finished {done:.1f} s into the boot, before {arguments[1]} started at {started:.1f} s")
        else:
            print(f"FAIL {arguments[1]} started {started:.1f} s into the boot, before {arguments[0]} finished at {done:.1f} s")
    else:
        return 64
    return 0


sys.exit(main(*sys.argv[1:]))
PY

function js() {
    python3 -I -c "$JS" "$@"
}

function tool() {
    # shellcheck disable=SC2086  # the stand-in of the tests is a command line
    ${BENCH_APP_TOOL:-/usr/bin/python3 -I /usr/local/bin/meticulous-app-update} "$@"
}

# The booted slot, as the installer reads it.
function slot() {
    sed -n 's/.*rauc\.slot=\([A-Za-z0-9]*\).*/\1/p' "$ROOT/proc/cmdline" 2>/dev/null
}

function slot_tree() {
    echo "$TREE/$(slot)"
}

# select_tx <active|staged|last|current|id>: puts that transaction of the
# journal into $TMP/tx.json. Fails when there is none.
function select_tx() {
    js tx "$(slot_tree)/journal.json" "$1" >"$TMP/tx.json"
}

function tx_get() {
    js get "$TMP/tx.json" "$1"
}

# place_of <transaction>: "state" or "state:step"; nothing when there is none.
function place_of() {
    local step
    select_tx "$1" || return 0
    step="$(tx_get step)"
    echo "$(tx_get state)${step:+:$step}"
}

function is_terminal() {
    case " $TERMINAL_STATES " in *" ${1%%:*} "*) return 0 ;; esac
    return 1
}

# api <method> <path> [<body>]: sets api_code and api_body.
function api() {
    local answer
    answer="$(js http "$1" "$API$2" ${3:+"$3"})"
    api_code="$(printf '%s\n' "$answer" | sed -n '1s/^HTTP //p')"
    api_body="$(printf '%s\n' "$answer" | sed 1d)"
}

# The unacknowledged notifications, one per line: id, first response and
# message, separated by the unit separator.
function notifications() {
    api GET "/api/v1/notifications?acknowledged=false"
    [ "$api_code" = "200" ] || return 1
    printf '%s' "$api_body" >"$TMP/notifications.json"
    js notes "$TMP/notifications.json"
}

function rauc_idle() {
    busctl --system get-property de.pengutronix.rauc / de.pengutronix.rauc.Installer Operation 2>/dev/null | grep -q idle
}

# meticulous-restart.timer starts the apply step at 03:00, and with it the
# nightly restart of backend and Dial. Either would be taken for a result.
function near_restart() {
    case "$(date +%H%M)" in
    024* | 025* | 030*) return 0 ;;
    esac
    return 1
}

function start_updater() {
    # It may only start five times in 20000 s, and the USB script restarts it too.
    systemctl reset-failed "$UPDATER" 2>/dev/null
    systemctl start "$UPDATER" ||
        echo "WARNING: $UPDATER IS STILL STOPPED. Run: systemctl reset-failed $UPDATER; systemctl start $UPDATER"
}

# unit_messages <unit> <since> <prefix>: how many of systemd's lines about the
# unit start with the prefix.
function unit_messages() {
    journalctl -u "$1" --since "@$2" -o json --no-pager 2>/dev/null | js journal-count "$3"
}

# Whether meticulous-rauc.service did its work in this boot. Its state says
# nothing: the first restart of backend or watcher stops it for good.
function marked_good() {
    case "$(systemctl show -p Result --value meticulous-rauc.service)/$(systemctl show -p ExecMainStatus --value meticulous-rauc.service)/$(systemctl show -p ExecMainExitTimestampMonotonic --value meticulous-rauc.service)" in
    success/0/0 | success/0/) return 1 ;;
    success/0/*) return 0 ;;
    esac
    return 1
}

# Whether the backend's own trigger is masked for this boot. A runtime mask is
# a link to /dev/null under /run, which a restart of the machine clears.
function idle_masked() {
    [ "$(readlink "$ROOT/run/systemd/system/$IDLE_TRIGGER" 2>/dev/null)" = "/dev/null" ]
}

# --- Reading ------------------------------------------------------------------

function cmd_now() {
    date +%s
}

# stage-since: the machine's time for a delivery that follows. No handler
# outcome is as young as it: the installer writes whole seconds, and an outcome
# left in this very second by the delivery before would be taken for the next
# one's by wait-stage and expect-stage.
function cmd_stage_since() {
    local now
    now="$(date +%s)"
    if [ "$(js get "$RUN/last-stage.json" at)" = "$now" ]; then
        sleep 1
        now="$(date +%s)"
    fi
    echo "$now"
}

# Prints what stands in the way of a run; nothing when the machine is ready.
function cmd_preflight() {
    if ! tool api >/dev/null 2>&1; then
        echo "this image has no working meticulous-app-update"
        return 0
    fi
    [ -n "$(slot)" ] || echo "the kernel command line names no rauc.slot"
    tool status --json >"$TMP/status.json" 2>/dev/null
    [ "$(js get "$TMP/status.json" capable)" = "true" ] ||
        echo "the machine cannot take app bundles (status says capable=$(js get "$TMP/status.json" capable))"
    systemctl is-active -q meticulous-dial.service || echo "the Dial is not running"
    api GET /api/v1/settings
    [ "$api_code" = "200" ] || echo "the backend does not answer"
    if select_tx active; then
        echo "transaction $(tx_get id) is still being applied ($(place_of active)); let it end first"
    fi
    ! near_restart || echo "too close to 03:00, when the timer starts the apply step and the nightly restart"
}

function cmd_near_restart() {
    if near_restart; then echo yes; else echo no; fi
}

function cmd_booted_slot() {
    slot
}

# Whether the image's installer can convert the history database: yes or no.
function cmd_db_migration() {
    tool api >"$TMP/api.json" 2>/dev/null
    if [ "$(js get "$TMP/api.json" db_migration)" = "true" ]; then echo yes; else echo no; fi
}

# What the machine runs: "base", the version of an app release, or "unsettled"
# while a transaction is staged or active or dpkg does not match the lockfile.
function cmd_release_state() {
    tool status --json >"$TMP/status.json" 2>/dev/null || return 3
    if select_tx active || select_tx staged || [ "$(js get "$TMP/status.json" release_match)" != "true" ]; then
        echo unsettled
    elif js same-release "$COMMITTED_LOCK" "$BASE_LOCK"; then
        echo base
    else
        js get "$TMP/status.json" release
    fi
}

# tx-id <transaction>: its id. Fails when there is no such transaction.
function cmd_tx_id() {
    select_tx "$1" || return 1
    tx_get id
}

# tx-field <transaction> <path>
function cmd_tx_field() {
    select_tx "$1" || return 1
    tx_get "$2"
}

# stage-field <key>: from the outcome the last handler run left.
function cmd_stage_field() {
    js get "$RUN/last-stage.json" "$1"
}

# One line that changes whenever a transaction is created, moved or ended.
function cmd_journal_summary() {
    js summary "$(slot_tree)/journal.json"
}

function cmd_pending_count() {
    notifications >"$TMP/notes.txt" || return 3
    grep -c . "$TMP/notes.txt"
    return 0
}

function cmd_boot_smoke_sum() {
    js sha256 "$ROOT/run/meticulous-boot-smoke-attributes.json" || echo absent
}

# history_query <database> <SQL>: the first column of the first row. Fails when
# there is none. With the backend down nobody keeps the write-ahead log open,
# and only a writer may open a database that has one.
function history_query() {
    python3 -I - "$1" "$2" <<'PY'
import sqlite3, sys
for mode in ("ro", "rw"):
    try:
        connection = sqlite3.connect(f"file:{sys.argv[1]}?mode={mode}", uri=True, timeout=10)
        row = connection.execute(sys.argv[2]).fetchone()
        break
    except sqlite3.Error:
        row = None
if not row:
    sys.exit(1)
print(row[0])
PY
}

# The revision of the history database. Fails when there is none, and then
# the database gate has nothing to refuse.
function cmd_history_revision() {
    history_query "$HISTORY/history.sqlite" "SELECT version_num FROM alembic_version"
}

function cmd_history_shots() {
    history_query "$HISTORY/history.sqlite" "SELECT count(*) FROM history"
}

# Succeeds, and prints the version the ESP32 reports, when it answers.
function cmd_esp_responding() {
    api GET /api/v1/smoke-validation
    printf '%s' "$api_body" >"$TMP/smoke-validation.json"
    [ "$api_code" = "200" ] && [ "$(js get "$TMP/smoke-validation.json" esp32_responding)" = "true" ] || return 1
    js get "$TMP/smoke-validation.json" firmware_version
}

# apps-settled <seconds>: backend and Dial have both run for at least that
# long. The nightly duty skips its restart when they have not.
function cmd_apps_settled() {
    local unit entered uptime
    uptime="$(cut -d. -f1 "$ROOT/proc/uptime")"
    for unit in meticulous-backend.service meticulous-dial.service; do
        entered="$(systemctl show -p ActiveEnterTimestampMonotonic --value "$unit")"
        [ "${entered:-0}" -gt 0 ] && [ $((uptime - entered / 1000000)) -ge "$1" ] || return 1
    done
}

# --- Waiting ------------------------------------------------------------------

# wait-stage <since> <seconds>: until a handler that ended at or after <since>
# has left its outcome, and RAUC and the USB script are done with it.
function cmd_wait_stage() {
    local since="$1" limit="$2" deadline at
    deadline=$((SECONDS + limit))
    while :; do
        at="$(js get "$RUN/last-stage.json" at)"
        case "$at" in "" | *[!0-9]*) at=-1 ;; esac
        [ "$at" -lt "$since" ] || break
        [ "$SECONDS" -lt "$deadline" ] || { echo "no handler ran within $limit s"; return 1; }
        sleep "$POLL"
    done
    # An apply started while RAUC is busy or the USB script still holds its
    # flag would be deferred.
    deadline=$((SECONDS + STEP_WAIT))
    while [ -e "$ROOT/tmp/updating" ] || ! rauc_idle; do
        [ "$SECONDS" -lt "$deadline" ] || break
        sleep 1
    done
    echo "    handler outcome: exit_code=$(cmd_stage_field exit_code) reason=$(cmd_stage_field reason) origin=$(cmd_stage_field origin) release=$(cmd_stage_field release)"
}

# wait-state <transaction> <seconds> <place>...: until the transaction is at
# one of the places. A place is a state or state:step and may be a glob.
function cmd_wait_state() {
    local selector="$1" limit="$2" deadline place seen="-" wanted
    shift 2
    deadline=$((SECONDS + limit))
    while :; do
        place="$(place_of "$selector")"
        if [ "$place" != "$seen" ]; then
            echo "    $(date +%H:%M:%S) ${place:-no such transaction}"
            seen="$place"
        fi
        for wanted in "$@"; do
            # shellcheck disable=SC2254  # the places are meant as patterns
            case "$place" in $wanted) return 0 ;; esac
            # shellcheck disable=SC2254
            case "${place%%:*}" in $wanted) return 0 ;; esac
        done
        # It will not move again.
        if [ -n "$place" ] && is_terminal "$place"; then
            echo "the transaction is over ('$place') and was not seen at: $*"
            return 1
        fi
        [ "$SECONDS" -lt "$deadline" ] || { echo "still at '${place:-nothing}' after $limit s"; return 1; }
        sleep "$POLL"
    done
}

# wait-terminal <transaction id> <seconds> [<unit>...]: until the transaction
# is over. With the units of the run that should end it: gives up when none of
# them runs any more and the transaction is where it was, which is a deferral.
# After a boot that is two units: the boot unit and the apply step it starts.
function cmd_wait_terminal() {
    local id="$1" limit="$2" deadline place seen="-" idle=0 unit running
    shift 2
    deadline=$((SECONDS + limit))
    while :; do
        place="$(place_of "$id")"
        if [ "$place" != "$seen" ]; then
            echo "    $(date +%H:%M:%S) ${place:-no such transaction}"
            seen="$place"
        fi
        if [ -n "$place" ] && is_terminal "$place"; then
            return 0
        fi
        if [ $# -gt 0 ]; then
            running=""
            for unit in "$@"; do
                case "$(systemctl show -p ActiveState --value "$unit")" in
                inactive | failed) ;;
                *) running=1 ;;
                esac
            done
            if [ -n "$running" ]; then idle=0; else idle=$((idle + 1)); fi
            # Several polls in a row: a unit may not have started yet, and
            # between the boot unit and the apply step there is a moment
            # without either.
            if [ "$idle" -ge 5 ]; then
                echo "$* ended and left the transaction at '${place:-nothing}' (blocked: $(js get "$RUN/status.json" blocked.reason))"
                return 2
            fi
        fi
        [ "$SECONDS" -lt "$deadline" ] || { echo "still at '${place:-nothing}' after $limit s"; return 1; }
        sleep "$POLL"
    done
}

# wait-no-active <seconds>: until no transaction is being applied. A scenario
# that ended early can leave one behind; the installer ends it by itself.
function cmd_wait_no_active() {
    local limit="$1" deadline place seen="-"
    deadline=$((SECONDS + limit))
    while :; do
        place="$(place_of active)"
        if [ -z "$place" ] || is_terminal "$place"; then
            return 0
        fi
        if [ "$place" != "$seen" ]; then
            echo "    $(date +%H:%M:%S) waiting for the transaction left at $place"
            seen="$place"
        fi
        [ "$SECONDS" -lt "$deadline" ] || { echo "a transaction is still at '$place' after $limit s"; return 1; }
        sleep "$POLL"
    done
}

# wait-hang <state:step> <seconds>: until the active transaction is at that
# step and the fault file is used up, which is when the installer sleeps there.
function cmd_wait_hang() {
    local wanted="$1" limit="$2" deadline place seen="-"
    deadline=$((SECONDS + limit))
    while :; do
        place="$(place_of active)"
        if [ "$place" != "$seen" ]; then
            echo "    $(date +%H:%M:%S) ${place:-no active transaction}"
            seen="$place"
        fi
        if [ "$place" = "$wanted" ] && [ ! -e "$RUN/fault" ] && [ ! -e "$(slot_tree)/fault" ]; then
            return 0
        fi
        [ "$SECONDS" -lt "$deadline" ] || { echo "the installer did not stop at $wanted within $limit s (it is at '${place:-nothing}')"; return 1; }
        sleep "$POLL"
    done
}

# wait-unit <unit> <seconds>: until a oneshot unit that was just started is done.
function cmd_wait_unit() {
    local deadline=$((SECONDS + $2))
    # A start that was queued a moment ago may not show yet.
    sleep "$POLL"
    while :; do
        case "$(systemctl show -p ActiveState --value "$1")" in
        inactive | failed) return 0 ;;
        esac
        [ "$SECONDS" -lt "$deadline" ] || { echo "$1 is still running after $2 s"; return 1; }
        sleep "$POLL"
    done
}

# wait-marked-good <seconds>
function cmd_wait_marked_good() {
    local deadline=$((SECONDS + $1))
    until marked_good; do
        [ "$SECONDS" -lt "$deadline" ] || { echo "meticulous-rauc.service has not marked this boot good within $1 s"; return 1; }
        sleep "$POLL"
    done
}

# wait-staged <release> <seconds>: until that release is the staged one.
function cmd_wait_staged() {
    local deadline=$((SECONDS + $2))
    until select_tx staged && [ "$(tx_get to.release)" = "$1" ]; do
        [ "$SECONDS" -lt "$deadline" ] || { echo "release $1 was not staged within $2 s"; return 1; }
        sleep "$POLL"
    done
}

# --- Assertions ---------------------------------------------------------------

# expect-stage <since> <exit code> <reason> [<origin> [<release>]]: what the
# handler left in last-stage.json, which is all RAUC lets it say.
function cmd_expect_stage() {
    local since="$1" at
    at="$(cmd_stage_field at)"
    case "$at" in "" | *[!0-9]*) at=-1 ;; esac
    if [ "$at" -lt "$since" ]; then
        fail "no handler outcome since the delivery ($RUN/last-stage.json)"
        return 0
    fi
    js match "handler outcome" "$RUN/last-stage.json" "exit_code=$2" "reason=$3" ${4:+"origin=$4"} ${5:+"release=$5"}
    info "handler message: $(cmd_stage_field message)"
}

# expect-tx <transaction> <path>=<glob>|<path>!=<glob>...
function cmd_expect_tx() {
    local selector="$1"
    shift
    if ! select_tx "$selector"; then
        fail "the journal has no transaction '$selector'"
        return 0
    fi
    js match "transaction $(tx_get id)" "$TMP/tx.json" "$@"
}

# expect-journal <path>=<glob>...: on the journal itself. "staged=" is "none staged".
function cmd_expect_journal() {
    js match "journal" "$(slot_tree)/journal.json" "$@"
}

# expect-status <path>=<glob>...: on what "meticulous-app-update status" computes now.
function cmd_expect_status() {
    if ! tool status --json >"$TMP/status.json" 2>/dev/null; then
        fail "meticulous-app-update status --json failed"
        return 0
    fi
    js match "status" "$TMP/status.json" "$@"
}

# expect-attr <key>=<glob>...: on the attributes the machine would publish.
function cmd_expect_attr() {
    if ! tool attributes >"$TMP/attributes.json" 2>/dev/null; then
        fail "meticulous-app-update attributes failed"
        return 0
    fi
    js match "attribute" "$TMP/attributes.json" "$@"
}

# The seven packages are fully installed at the versions /opt/app-lock.json
# pins, and the installer, which also reads the firmware file, agrees.
function cmd_expect_installed() {
    local app pin found wrong=""
    for app in $APPS; do
        pin="$(js get "$COMMITTED_LOCK" "apps.$app.version")"
        # shellcheck disable=SC2016  # a dpkg format, not a shell expansion
        found="$(dpkg-query -W -f='${db:Status-Abbrev}${Version}' "$app" 2>/dev/null)"
        [ -n "$pin" ] && [ "$found" = "ii $pin" ] || wrong="$wrong $app (dpkg: '$found', pinned: '$pin')"
    done
    if [ -z "$wrong" ]; then
        pass "dpkg holds all seven packages at the pins of release $(js get "$COMMITTED_LOCK" release.version)"
    else
        fail "dpkg is not at the pins of /opt/app-lock.json:$wrong"
    fi
    cmd_expect_status release_match=true "release=$(js get "$COMMITTED_LOCK" release.version)"
}

# expect-apps-running [<seconds>]: what every exit of the installer has to
# leave: the three app units unmasked and started.
function cmd_expect_apps_running() {
    local unit down deadline=$((SECONDS + ${1:-$STEP_WAIT}))
    while :; do
        down=""
        for unit in $APP_UNITS; do
            systemctl is-active -q "$unit" || down="$down $unit"
        done
        [ -n "$down" ] && [ "$SECONDS" -lt "$deadline" ] || break
        sleep "$POLL"
    done
    for unit in $APP_UNITS; do
        if [ "$(readlink "$ROOT/run/systemd/system/$unit" 2>/dev/null)" = "/dev/null" ]; then
            fail "$unit is still masked for this boot"
        elif systemctl is-active -q "$unit"; then
            pass "$unit is running"
        else
            fail "$unit is not running"
        fi
    done
}

# expect-cache empty | <package>: the booted slot's cache holds nothing, or the
# package /opt/app-lock.json pins for <package>.
function cmd_expect_cache() {
    local cache file found
    cache="$(slot_tree)/cache"
    if [ "$1" = "empty" ]; then
        found="$(find "$cache" -type f 2>/dev/null | tr '\n' ' ')"
        if [ -z "$found" ]; then pass "the cache is empty"; else fail "the cache is not empty: $found"; fi
        return 0
    fi
    file="$cache/$1_$(js get "$COMMITTED_LOCK" "apps.$1.version")_$(js get "$COMMITTED_LOCK" "apps.$1.architecture").deb"
    found="$(js sha256 "$file")"
    if [ -n "$found" ] && [ "$found" = "$(js get "$COMMITTED_LOCK" "apps.$1.sha256")" ]; then
        pass "the cache holds $(basename "$file")"
    else
        fail "the cache does not hold the pinned $1 package ($file)"
    fi
}

# expect-committed-lock <transaction id>: against the copy record-lock took
# while the release was staged; the staged copy is gone after the commit.
function cmd_expect_committed_lock() {
    if js same "$WORK/lock-$1.json" "$COMMITTED_LOCK"; then
        pass "/opt/app-lock.json is the lockfile the bundle brought"
    else
        fail "/opt/app-lock.json is not the lockfile the bundle brought (kept as $WORK/lock-$1.json)"
    fi
}

# expect-plan <transaction> <package|all>=<source>...: where the packages the
# plan installs came from.
function cmd_expect_plan() {
    local selector="$1"
    shift
    if ! select_tx "$selector"; then
        fail "the journal has no transaction '$selector'"
        return 0
    fi
    js plan "$TMP/tx.json" "$@"
}

# sound_history <database> <what it is> <revision> <shots> [with-note]: the
# database is whole, at the revision and has at least so many shots. The note
# is in the table only the revision of the dbnext bundle has.
function sound_history() {
    local found
    found="$(history_query "$1" "PRAGMA integrity_check")"
    if [ "$found" = "ok" ]; then pass "$2 is whole"; else fail "$2 is damaged or cannot be read: $found"; fi
    found="$(history_query "$1" "SELECT version_num FROM alembic_version")"
    if [ "$found" = "$3" ]; then pass "$2 is at revision $3"; else fail "$2 is at revision '$found', expected '$3'"; fi
    found="$(history_query "$1" "SELECT count(*) FROM history")"
    if [ "${found:-0}" -ge "$4" ]; then pass "$2 has its $4 shots"; else fail "$2 has '$found' shots, there were $4"; fi
    [ "${5:-}" = "with-note" ] || return 0
    if [ "$(history_query "$1" "SELECT count(*) FROM bench_note")" = "1" ]; then
        pass "$2 has what only the newer revision has a place for"
    else
        fail "$2 lost what only the newer revision has a place for"
    fi
}

# expect-history <revision> <shots> [with-note]: the history database, and that
# the running backend uses it: it answers 500 on one that does not fit.
function cmd_expect_history() {
    local deadline=$((SECONDS + STEP_WAIT)) total
    sound_history "$HISTORY/history.sqlite" "the history database" "$@"
    while :; do
        api GET /api/v1/history/stats
        [ "$api_code" != "200" ] && [ "$SECONDS" -lt "$deadline" ] || break
        sleep "$POLL"
    done
    printf '%s' "$api_body" >"$TMP/history-stats.json"
    total="$(js get "$TMP/history-stats.json" totalSavedShots)"
    if [ "$api_code" = "200" ] && [ "${total:-0}" -ge "$2" ]; then
        pass "the backend lists the shots"
    else
        fail "the backend does not list the $2 shots: HTTP $api_code, totalSavedShots '$total'"
    fi
}

# expect-kept-copy none|<revision> <shots>: the copy of the history database
# that a downgrade leaves, packed, and no other copy next to the database. The
# packing follows the end of the transaction.
function cmd_expect_kept_copy() {
    local deadline=$((SECONDS + STEP_WAIT)) packed="$HISTORY/history.before-downgrade.sqlite.xz" left
    while :; do
        left="$(find "$HISTORY" -maxdepth 1 \( -name "history.update-*" -o -name "history.before-downgrade.*" \) ! -name "$(basename "$packed")" | tr '\n' ' ')"
        if [ -z "$left" ] && { [ "$1" = "none" ] || [ -e "$packed" ]; }; then break; fi
        [ "$SECONDS" -lt "$deadline" ] || break
        sleep "$POLL"
    done
    if [ -z "$left" ]; then pass "no copy of the history database is left lying around"; else fail "left next to the history database: $left"; fi
    if [ "$1" = "none" ]; then
        if [ ! -e "$packed" ]; then pass "no copy of an older history database is kept"; else fail "a copy is kept that nothing needs: $packed"; fi
        return 0
    fi
    if ! python3 -I -c 'import lzma, shutil, sys; shutil.copyfileobj(lzma.open(sys.argv[1]), open(sys.argv[2], "wb"))' "$packed" "$TMP/kept.sqlite" 2>/dev/null; then
        fail "there is no packed copy of the history database of before ($packed), or it does not unpack"
        return 0
    fi
    info "the copy of before takes $(wc -c <"$packed" | tr -d ' ') bytes, $(wc -c <"$TMP/kept.sqlite" | tr -d ' ') unpacked"
    sound_history "$TMP/kept.sqlite" "the kept copy" "$1" "$2" with-note
    rm -f "$TMP/kept.sqlite"
}

# expect-superseded <transaction id> <reason>
function cmd_expect_superseded() {
    if ! select_tx "$1"; then
        fail "the journal has no transaction '$1'"
    elif [ "$(tx_get state)" = "superseded" ] && grep -q "\"$2\"" "$TMP/tx.json"; then
        pass "transaction $1 was superseded ($2)"
    else
        fail "transaction $1 is '$(tx_get state)', not superseded ($2); its error: $(tx_get error)"
    fi
}

# expect-overlap <first transaction> <second transaction>: the second was
# staged before the first was over. Not a failure when it was not: then the
# second bundle simply came too late to show anything.
function cmd_expect_overlap() {
    local finished staged
    select_tx "$1" && finished="$(tx_get times.finished)"
    select_tx "$2" && staged="$(tx_get times.staged)"
    if [ -z "${finished:-}" ] || [ -z "${staged:-}" ]; then
        fail "the journal does not have both transactions with their times"
    elif [ "$staged" -le "$finished" ]; then
        pass "transaction $2 was staged while $1 was being applied"
    else
        notrun "the second bundle arrived after the first apply was over; repeat the scenario"
    fi
}

# expect-usb-waited <since> <transaction>: the USB script started before that
# transaction's handler was done, so it met a busy RAUC and had to wait.
function cmd_expect_usb_waited() {
    local first staged
    first="$(journalctl -u usb-rauc-install.service --since "@$1" -o short-unix --no-pager 2>/dev/null | sed -n '1s/[^0-9].*//p')"
    select_tx "$2" && staged="$(tx_get times.staged)"
    if [ -z "$first" ] || [ -z "${staged:-}" ]; then
        fail "no run of the USB script since the delivery, or no such transaction"
    elif [ "$first" -le "$staged" ]; then
        pass "the stick was plugged while the first handler was still running"
    else
        notrun "the stick came after the first handler was done; repeat the scenario"
    fi
}

# expect-no-update-notification [<seconds>]: an app update is staged and
# installed without a word to the user. For that long (BENCH_APP_QUIET, 20 s,
# by default) the backend lists no notification with an app-update- id, and
# none with a text that was not pending when the scenario began (see
# "between"). One without text is the progress of a USB install, which the
# backend empties when RAUC is done.
function cmd_expect_no_update_notification() {
    local deadline id message about added
    deadline=$((SECONDS + ${1:-$QUIET}))
    while :; do
        if ! notifications >"$TMP/notes.txt"; then
            # No answer is not "none pending".
            fail "the backend does not list its notifications (HTTP $api_code)"
            return 0
        fi
        about="" added=""
        while IFS=$'\037' read -r id _ message; do
            case "$id" in
            "") ;;
            app-update-*) about="$about $id" ;;
            *)
                [ -z "$message" ] || grep -qxF -e "$id" "$TMP/notes-at-start" 2>/dev/null ||
                    added="$added $id ($message)"
                ;;
            esac
        done <"$TMP/notes.txt"
        [ -z "$about$added" ] && [ "$SECONDS" -lt "$deadline" ] || break
        sleep "$POLL"
    done
    [ -z "$about" ] || fail "the backend lists a notification about an app update:$about"
    [ -z "$added" ] || fail "a notification came since the scenario began:$added"
    [ -n "$about$added" ] || pass "no notification about the update, and none came since the scenario began"
}

# expect-no-notification <id glob>
function cmd_expect_no_notification() {
    local id found=""
    if ! notifications >"$TMP/notes.txt"; then
        fail "the backend does not list its notifications (HTTP $api_code)"
        return 0
    fi
    while IFS=$'\037' read -r id _; do
        # shellcheck disable=SC2254  # the id is meant as a pattern
        case "$id" in $1) found="$found $id" ;; esac
    done <"$TMP/notes.txt"
    if [ -z "$found" ]; then pass "no notification $1 is pending"; else fail "pending:$found"; fi
}

# The refusal reaches the user: a pending notification carries the sentence
# the handler left, which the USB script sends on.
function cmd_expect_refusal_shown() {
    local message deadline=$((SECONDS + STEP_WAIT))
    message="$(cmd_stage_field message)"
    until [ -n "$message" ] && notifications | grep -qF "$message"; do
        if [ -z "$message" ] || [ "$SECONDS" -ge "$deadline" ]; then
            fail "no pending notification carries the handler's message: '$message'"
            return 0
        fi
        sleep "$POLL"
    done
    pass "a notification tells the user why: $message"
}

# An app bundle is not an OS update: nothing may announce a finished update or
# ask for a restart.
function cmd_expect_no_os_update_text() {
    api GET /api/v1/machine/OS_update_status
    if [ "$api_code" = "200" ] && ! printf '%s' "$api_body" | grep -qi complete; then
        pass "the OS update status does not say complete: $api_body"
    else
        fail "the OS update status is: HTTP $api_code $api_body"
    fi
    if notifications | grep -qi -e "reboot your machine" -e "OS updated"; then
        fail "a notification announces an OS update or asks for a restart"
    else
        pass "no notification announces an OS update or asks for a restart"
    fi
}

# A refused app bundle changed nothing, so the OS update status must not end
# at FAILED either. Run it once the refusal is shown: the backend sets the
# final status when it handles UpdateFailed, which is also what posts that text.
function cmd_expect_os_update_idle() {
    api GET /api/v1/machine/OS_update_status
    printf '%s' "$api_body" >"$TMP/os-update-status.json"
    if [ "$api_code" = "200" ] && [ "$(js get "$TMP/os-update-status.json" status)" = "IDLE" ]; then
        pass "the OS update status is IDLE: $api_body"
    else
        fail "the OS update status is: HTTP $api_code $api_body"
    fi
}

# expect-usb-done <since> <staged|refused>: what the USB script has to leave
# for an app bundle, where a full image leaves the flag and a stopped client.
function cmd_expect_usb_done() {
    local since="$1" log deadline=$((SECONDS + STEP_WAIT))
    until systemctl is-active -q "$UPDATER" || [ "$SECONDS" -ge "$deadline" ]; do
        sleep 1
    done
    if [ ! -e "$ROOT/tmp/updating" ]; then pass "/tmp/updating is gone"; else fail "/tmp/updating is still there"; fi
    if systemctl is-active -q "$UPDATER"; then pass "$UPDATER is running again"; else fail "$UPDATER is not running"; fi
    if [ ! -e "$RUN/usb-origin" ]; then pass "the USB origin marker is removed"; else fail "$RUN/usb-origin is still there"; fi
    log="$(journalctl -u usb-rauc-install.service --since "@$since" -o cat --no-pager 2>/dev/null)"
    if [ "$2" = "staged" ]; then
        if printf '%s' "$log" | grep -q "no reboot needed"; then
            pass "the USB script says the app bundle is staged and needs no restart"
        else
            fail "the USB script does not say 'app bundle staged, no reboot needed'"
        fi
        if printf '%s' "$log" | grep -q "restarting machine"; then
            fail "the USB script announces a restart of the machine"
        else
            pass "the USB script announces no restart of the machine"
        fi
    elif printf '%s' "$log" | grep -q "Error while installing"; then
        pass "the USB script reports the failed install"
    else
        fail "the USB script does not report a failed install"
    fi
}

# expect-starts <since> <count> <unit>...
function cmd_expect_starts() {
    local since="$1" count="$2" unit found
    shift 2
    for unit in "$@"; do
        found="$(unit_messages "$unit" "$since" "Started ")"
        if [ "$found" = "$count" ]; then
            pass "$unit was started $found time(s) since the trigger"
        else
            fail "$unit was started $found time(s) since the trigger, expected $count"
        fi
    done
}

# The boot unit was done before the backend started.
function cmd_expect_boot_order() {
    journalctl -b -o json --no-pager -u meticulous-app-update-boot.service -u meticulous-backend.service 2>/dev/null |
        js boot-order meticulous-app-update-boot.service meticulous-backend.service
}

function cmd_expect_marked_good() {
    cmd_wait_marked_good "${1:-$STEP_WAIT}" >/dev/null
    if marked_good; then
        pass "meticulous-rauc.service ran in this boot: the boot is marked good"
    else
        fail "meticulous-rauc.service did not mark this boot good"
    fi
}

# expect-published <since>: the installer asked for the attributes to be
# published and the publish went through.
function cmd_expect_published() {
    local unit="meticulous-hawkbit-attributes.service" deadline=$((SECONDS + STEP_WAIT))
    until [ "$(unit_messages "$unit" "$1" "Finished ")" -gt 0 ]; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            fail "$unit did not finish a run since the state change (is the machine online?)"
            return 0
        fi
        sleep "$POLL"
    done
    pass "the attributes were published after the state change"
}

# expect-boot-smoke <sum of before>: an apply never rewrites the boot's result.
function cmd_expect_boot_smoke() {
    if [ "$(cmd_boot_smoke_sum)" = "$1" ]; then
        pass "the boot smoke result (boot_smoke_*) is untouched"
    else
        fail "the boot smoke result (boot_smoke_*) was rewritten"
    fi
}

# expect-no-crash-report <since>
function cmd_expect_no_crash_report() {
    local lines
    lines="$(journalctl -u "crash-reporter@*" --since "@$1" -o cat --no-pager 2>/dev/null | grep -c .)"
    if [ "$lines" = "0" ]; then
        pass "no crash report was started"
    else
        fail "crash-reporter@ ran since the trigger ($lines journal lines)"
    fi
    info "look at Sentry as well: there must be no event of this machine since $(date -d "@$1" 2>/dev/null || echo "epoch $1")"
}

# The attributes carry this slot's dpkg versions.
function cmd_expect_versions_reported() {
    local app key wrong=""
    if ! tool attributes >"$TMP/attributes.json" 2>/dev/null; then
        fail "meticulous-app-update attributes failed"
        return 0
    fi
    for app in $APPS; do
        key="app_$(echo "${app#meticulous-}" | tr '-' '_')_version"
        # shellcheck disable=SC2016  # a dpkg format, not a shell expansion
        [ "$(js get "$TMP/attributes.json" "$key")" = "$(dpkg-query -W -f='${Version}' "$app" 2>/dev/null)" ] || wrong="$wrong $key"
    done
    if [ -z "$wrong" ]; then
        pass "the attributes report the dpkg versions of this slot"
    else
        fail "these attributes are not the dpkg version of this slot:$wrong"
    fi
}

# firmware-report <transaction>: the numbers the firmware scenario is run for.
function cmd_firmware_report() {
    local installed finished flash
    select_tx "$1" || return 0
    info "firmware: pinned '$(tx_get firmware.pinned)', the ESP32 reported '$(tx_get firmware.reported)', result $(tx_get firmware.result)"
    installed="$(tx_get times.installed)"
    finished="$(tx_get times.finished)"
    case "$installed" in "" | *[!0-9]*) return 0 ;; esac
    case "$finished" in "" | *[!0-9]*) return 0 ;; esac
    # The flash lies in between, with the checks and the hold after it: an
    # upper bound, not the duration.
    info "from the end of dpkg to the end of the transaction: $((finished - installed)) s"
    flash="$(journalctl -u meticulous-backend.service --since "@$installed" --until "@$finished" -o short-unix --no-pager 2>/dev/null |
        grep "outdated, upgrading" | sed -n '1s/[^0-9].*//p')"
    if [ -n "$flash" ]; then
        info "the backend started the flash $((flash - installed)) s after the end of dpkg; the transaction ended $((finished - flash)) s later"
    else
        info "the backend logged no flash between the end of dpkg and the end of the transaction"
    fi
}

# After a night with a release staged: the 03:00 run applied it, started the
# apps once and told nobody.
function cmd_morning() {
    local three started
    three="$(python3 -I -c 'import datetime; print(int(datetime.datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp()))')"
    if ! select_tx last; then
        fail "the journal has no finished transaction"
        return 0
    fi
    js match "last night's transaction" "$TMP/tx.json" state=applied trigger=timer
    started="$(tx_get times.started)"
    if [ -n "$started" ] && [ "$started" -ge "$three" ] && [ "$started" -lt $((three + 600)) ]; then
        pass "it was started by the 03:00 timer ($((started - three)) s after 03:00)"
    else
        fail "it was not started at 03:00 today (times.started=$started, 03:00 is $three)"
    fi
    cmd_expect_starts "$three" 1 meticulous-backend.service meticulous-dial.service
    cmd_expect_no_notification "app-update-*"
    cmd_expect_installed
}

# --- Changing the machine -----------------------------------------------------

# rauc-install <bundle> [<ssh|hawkbit> [<hold seconds>]]: what the hawkBit
# client and the USB script do with a bundle. "hawkbit" makes the handler take
# it for a hawkBit delivery. The hold keeps the handler waiting for the
# journal, and RAUC busy with it, long enough for a person to plug a stick.
function cmd_rauc_install() {
    local bundle="$1" how="${2:-ssh}" hold="${3:-0}" result updater_stopped=""
    # The clean-up below has to happen even if the connection drops.
    trap '' HUP PIPE
    [ -f "$bundle" ] || { echo "no such bundle: $bundle"; return 3; }
    case "$hold" in "" | *[!0-9]*) usage ;; esac
    # The handler gives up on the journal after 30 s.
    [ "$hold" -le 27 ] || { echo "a hold of $hold s would make the handler time out"; return 3; }

    if [ "$how" = "hawkbit" ]; then
        # The real client would write and delete this very file.
        [ ! -e "$HAWKBIT_BUNDLE" ] || { echo "$HAWKBIT_BUNDLE exists: the hawkBit client is busy with a deployment"; return 3; }
        if systemctl is-active -q "$UPDATER"; then
            systemctl stop "$UPDATER" && updater_stopped=1
        fi
        cp "$bundle" "$HAWKBIT_BUNDLE" || { [ -z "$updater_stopped" ] || start_updater; return 3; }
        bundle="$HAWKBIT_BUNDLE"
    fi
    if [ "$hold" -gt 0 ]; then
        mkdir -p "$RUN"
        flock "$RUN/journal.lock" sleep "$hold" >/dev/null 2>&1 &
        sleep 1
    fi

    rauc install "$bundle" 2>&1
    result=$?

    if [ "$how" = "hawkbit" ]; then
        rm -f "$HAWKBIT_BUNDLE"
        [ -z "$updater_stopped" ] || start_updater
    fi
    echo "rauc install: exit $result"
}

# trigger <manual|timer>: starts the apply step as the bench and the 03:00
# timer do. The idle one is the backend's to start, the boot one the boot's.
function cmd_trigger() {
    case "$1" in
    manual | timer) ;;
    *) usage ;;
    esac
    systemctl reset-failed "meticulous-app-update@*.service" 2>/dev/null
    systemctl start --no-block "meticulous-app-update@$1.service"
}

# POST /api/v1/update/app/apply: the backend starts its own trigger for the
# staged release now, without waiting for the machine to rest.
function cmd_api_apply() {
    api POST /api/v1/update/app/apply
    printf '%s' "$api_body" >"$TMP/apply.json"
    if [ "$api_code" = "202" ] && [ "$(js get "$TMP/apply.json" status)" = "started" ]; then
        pass "POST /api/v1/update/app/apply answers 202 for transaction $(js get "$TMP/apply.json" transaction)"
    else
        fail "POST /api/v1/update/app/apply answers HTTP $api_code: $api_body"
    fi
}

# Answers every pending notification with its first response, which is what
# the Dial sends when the user just presses.
function cmd_acknowledge_all() {
    local id first
    notifications >"$TMP/notes.txt" || { echo "    the backend does not list its notifications"; return 0; }
    while IFS=$'\037' read -r id first _; do
        [ -n "$id" ] || continue
        if [ -n "$first" ]; then
            api POST /api/v1/notifications/acknowledge "$(js body "id=$id" "response=$first")"
        else
            api POST /api/v1/notifications/acknowledge "$(js body "id=$id")"
        fi
        echo "    acknowledged $id (${first:-no response}): HTTP $api_code"
    done <"$TMP/notes.txt"
}

# Stages the return to the base release, in the place of a release that waits.
# A trigger applies it. On the base release there is nothing to stage: a
# release that waits is taken back and the exit status is 0 all the same. It
# is not a handler run, so it leaves no last-stage.json; a refusal is the
# installer's own exit status and its "REFUSED <reason>" line.
function cmd_restore_base() {
    local result
    tool restore --base
    result=$?
    echo "restore --base: exit $result"
    return "$result"
}

# set-fault <run|slot> <exit|hang>@<state>:<step>: the installer's bench hook.
# "run" is gone after a boot, "slot" stays until the installer meets the step.
function cmd_set_fault() {
    local file
    case "$1" in
    run) file="$RUN/fault" ;;
    slot) file="$(slot_tree)/fault" ;;
    *) usage ;;
    esac
    echo "$2" | grep -qE '^(exit|hang)@[a-z_]+:[a-z_]+$' || { echo "not a fault: $2"; return 3; }
    # Never create the slot's tree here: the installer would take a tree
    # without its marker for another rootfs and reset it.
    [ "$1" = "slot" ] || mkdir -p "$RUN"
    [ -n "$(slot)" ] && [ -d "$(dirname "$file")" ] || { echo "no folder for $file"; return 3; }
    (umask 077 && echo "$2" >"$file") || return 3
    echo "    fault set: $2 ($file)"
}

function cmd_clear_faults() {
    rm -f "$RUN/fault"
    [ -z "$(slot)" ] || rm -f "$(slot_tree)/fault"
}

# Makes the next start of the Dial fail while the running Dial stays up, so an
# apply that restarts the Dial fails its checks and rolls back.
function cmd_mask_dial() {
    systemctl is-active -q meticulous-dial.service || { echo "the Dial is not running"; return 1; }
    touch "$WORK/dial-masked"
    systemctl mask meticulous-dial.service || return 1
    systemctl is-active -q meticulous-dial.service || { echo "masking stopped the Dial"; return 1; }
}

function cmd_unmask_dial() {
    local deadline=$((SECONDS + STEP_WAIT))
    [ -e "$WORK/dial-masked" ] || return 0
    systemctl unmask meticulous-dial.service || return 1
    # The failed apply deleted the Dial's ready markers; only a new start
    # writes them again.
    systemctl restart meticulous-dial.service
    rm -f "$WORK/dial-masked"
    until systemctl is-active -q meticulous-dial.service; do
        [ "$SECONDS" -lt "$deadline" ] || { echo "the Dial does not come back"; return 1; }
        sleep "$POLL"
    done
}

# mask-idle: keeps the backend from installing a staged release by itself. It
# starts meticulous-app-update@idle.service once the machine has rested for
# two minutes, which on a bench is nearly always, and would race every
# scenario that stages a release and then starts the apply step itself. The
# backend's starts fail while the mask is there, with a warning in its log;
# after three it leaves that release alone until it restarts. "--runtime"
# puts the mask under /run, so a restart of the machine clears it. Masking
# twice is masking once.
function cmd_mask_idle() {
    ! idle_masked || return 0
    systemctl mask --runtime "$IDLE_TRIGGER" || return 1
    idle_masked || { echo "systemctl did not mask $IDLE_TRIGGER"; return 1; }
}

# unmask-idle: the backend installs a staged release by itself again.
function cmd_unmask_idle() {
    idle_masked || return 0
    systemctl unmask --runtime "$IDLE_TRIGGER" || return 1
    ! idle_masked || { echo "systemctl did not unmask $IDLE_TRIGGER"; return 1; }
}

function flashing_disallowed() {
    local value
    api GET /api/v1/settings/disallow_firmware_flashing
    [ "$api_code" = "200" ] || return 1
    printf '%s' "$api_body" >"$TMP/setting.json"
    value="$(js get "$TMP/setting.json" "")"
    case "$value" in
    true | false) echo "$value" ;;
    *) js get "$TMP/setting.json" disallow_firmware_flashing ;;
    esac
}

# flashing get | set <true|false> | restore: the backend's
# disallow_firmware_flashing. "restore" puts back what the first "set" found.
function cmd_flashing() {
    local wanted was
    case "$1" in
    get)
        flashing_disallowed
        return
        ;;
    set) wanted="$2" ;;
    restore)
        [ -s "$WORK/flashing-was" ] || { rm -f "$WORK/flashing-was"; return 0; }
        wanted="$(cat "$WORK/flashing-was")"
        ;;
    *) usage ;;
    esac
    case "$wanted" in
    true | false) ;;
    *) echo "disallow_firmware_flashing can be true or false, not '$wanted'"; return 3 ;;
    esac
    if [ "$1" = "set" ] && [ ! -s "$WORK/flashing-was" ]; then
        # Without the note of what it was, nothing would ever put it back.
        was="$(flashing_disallowed)"
        case "$was" in
        true | false) echo "$was" >"$WORK/flashing-was" ;;
        *) echo "the backend does not say what disallow_firmware_flashing is, so it is left alone"; return 3 ;;
        esac
    fi
    api POST /api/v1/settings "$(js body "disallow_firmware_flashing:=$wanted")"
    if [ "$(flashing_disallowed)" != "$wanted" ]; then
        echo "the backend did not take disallow_firmware_flashing=$wanted (HTTP $api_code)"
        return 1
    fi
    [ "$1" != "restore" ] || rm -f "$WORK/flashing-was"
    echo "    disallow_firmware_flashing is $wanted"
}

# The firmware files on the machine are the image's own: nothing is being
# applied, dpkg and the firmware file match the lockfile, and the lockfile pins
# the firmware the image pins.
function firmware_is_base() {
    local pinned
    ! select_tx active || return 1
    tool status --json >"$TMP/status.json" 2>/dev/null || return 1
    [ "$(js get "$TMP/status.json" release_match)" = "true" ] || return 1
    pinned="$(js get "$BASE_LOCK" apps.meticulous-firmware.sha256)"
    [ -n "$pinned" ] && [ "$(js get "$COMMITTED_LOCK" apps.meticulous-firmware.sha256)" = "$pinned" ]
}

# backend-of <base|role>: the meticulous-backend version that the image's own
# lockfile, or the lockfile in the role's bundle, pins. rauc mounts the bundle
# in the work folder to read it, and the mount is gone again before this ends.
function cmd_backend_of() {
    local prefix="$WORK/mount" version status=0
    if [ "$1" = base ]; then
        version="$(js get "$BASE_LOCK" apps.meticulous-backend.version)"
    else
        mkdir -p "$prefix" || return 1
        rauc mount --mount="$prefix" "$WORK/bundles/$1.raucb" >"$TMP/mount.log" 2>&1 || { cat "$TMP/mount.log" >&2; return 1; }
        version="$(js get "$prefix/bundle/app-lock.json" apps.meticulous-backend.version)"
        umount "$prefix/bundle" || status=1
    fi
    [ -n "$version" ] || return 1
    echo "$version"
    return "$status"
}

# record-lock <transaction id>: keeps the staged lockfile for expect-committed-lock.
function cmd_record_lock() {
    cp "$(slot_tree)/tx/$1/app-lock.json" "$WORK/lock-$1.json"
}

# between <acknowledge|keep>: what every scenario starts from. What is still
# pending then is noted: expect-no-update-notification judges what comes after.
function cmd_between() {
    [ "$1" != "acknowledge" ] || cmd_acknowledge_all
    systemctl reset-failed "meticulous-app-update@*.service" 2>/dev/null
    cmd_clear_faults
    if notifications >"$TMP/notes.txt"; then
        cut -d $'\037' -f 1 "$TMP/notes.txt" >"$TMP/notes-at-start"
    else
        rm -f "$TMP/notes-at-start"
    fi
    return 0
}

# thirteen save <transaction id> | load | clear: the slot rewrite scenario is
# run in two halves with an image install by hand in between.
function cmd_thirteen() {
    case "$1" in
    save) echo "$(slot) $2" >"$WORK/scenario13" ;;
    load) cat "$WORK/scenario13" 2>/dev/null ;;
    clear) rm -f "$WORK/scenario13" ;;
    *) usage ;;
    esac
}

# leave [hold]: undoes what the commands above may have left behind. Called
# when the Mac side ends, however it ends. "hold" keeps the backend's trigger
# masked, for a release that was left staged on purpose and waits for another
# trigger: 03:00, or the image install of scenario 13.
function cmd_leave() {
    case "${1:-}" in
    "" | hold) ;;
    *) usage ;;
    esac
    cmd_clear_faults
    cmd_unmask_dial ||
        echo "WARNING: THE DIAL IS STILL MASKED. Run: systemctl unmask meticulous-dial.service; systemctl restart meticulous-dial.service"
    if [ "${1:-}" != "hold" ]; then
        cmd_unmask_idle ||
            echo "WARNING: $IDLE_TRIGGER IS STILL MASKED: the backend installs no staged release by itself until the machine restarts. Run: systemctl unmask --runtime $IDLE_TRIGGER"
    fi
    if [ -s "$WORK/flashing-was" ] && ! firmware_is_base; then
        # With other firmware files in place the next backend start would
        # flash them. The note of what it was stays for the next run.
        echo "WARNING: disallow_firmware_flashing STAYS $(flashing_disallowed), it was '$(cat "$WORK/flashing-was")': the firmware files are not the image's. Run: meticulous-app-update restore --base; systemctl start meticulous-app-update@manual.service; then set it back, or run the check again"
    else
        cmd_flashing restore ||
            echo "WARNING: disallow_firmware_flashing was not put back to '$(cat "$WORK/flashing-was" 2>/dev/null)'"
    fi
    rm -rf "$WORK/bundles"
    return 0
}

# --- One command --------------------------------------------------------------

[ $# -ge 1 ] || usage
command="cmd_$(echo "$1" | tr '-' '_')"
shift
declare -F "$command" >/dev/null || usage
mkdir -p "$TMP" || exit 70

# The command's lines also go to a file, so that a failed assertion can be
# turned into the exit status after they were shown as they came.
output="$TMP/output.$$"
"$command" "$@" | tee "$output"
status="${PIPESTATUS[0]}"
if grep -q '^FAIL ' "$output"; then
    status=1
fi
rm -f "$output"
exit "$status"
