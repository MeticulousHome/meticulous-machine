#!/bin/bash
# The machine side of bench/check-deb-downgrade.sh, which copies it to the
# machine together with the packages and runs it there. Do not run it by hand.
#
# It runs on the machine, not through one long ssh command per step, so that a
# dropped connection cannot leave a package half way between two versions: once
# started it goes on to the restore step on its own.
#
# usage: deb-downgrade-worker.sh <plan|run> <workdir> <restore|no-restore> <app>...
#
# <workdir> holds new/<app>.deb, old/<app>.deb and maybe original/<app>.deb,
# and maybe left-out, the apps the Mac side could not hand over ("<app>: why").
# "plan" only reads and says what "run" would do; it fails if it refuses an app.
#
# "run" ends by writing <workdir>/status: 0 all apps passed, 1 something
# failed, 2 nothing failed but not every app was tested as a downgrade.

mode="$1"
work="$2"
restore="$3"
shift 3
apps="$*"

readonly FIRMWARE="meticulous-firmware"
readonly FIRMWARE_DIR="/opt/meticulous-firmware/esp32-s3"
readonly UPDATER="rauc-hawkbit-updater.service"
# Seconds a service gets to answer after a restart.
readonly HEALTH_TIMEOUT=120
# What must be as found at the end, whatever the maintainer scripts did.
readonly WATCHED_UNITS="weston meticulous-dial meticulous-backend meticulous-watcher meticulous-rauc rauc-hawkbit-updater nginx ssh"

# Files of a package that the image build replaces after installing it
# (make-rootfs.sh copies config/ over the rootfs). The package does not match
# them on a healthy machine, and a reinstall must not be allowed to change them.
function image_owned_files() {
    case "$1" in
    meticulous-backend) echo "/usr/bin/met-config" ;;
    esac
}

function unit_of() {
    case "$1" in
    meticulous-backend | meticulous-watcher | meticulous-dial) echo "$1.service" ;;
    esac
}

function log() {
    echo "[$(date +%H:%M:%S)] $*"
}

function deb_field() {
    dpkg-deb -f "$1" "$2" 2>/dev/null
}

function installed_version() {
    # Empty unless the package is fully installed.
    dpkg-query -W -f='${db:Status-Abbrev}\t${Version}\n' "$1" 2>/dev/null | awk -F'\t' '$1 == "ii " { print $2 }'
}

# http_ok <url>: answers 200.
function http_ok() {
    python3 - "$1" <<'PY' 2>/dev/null
import sys, urllib.request
sys.exit(0 if urllib.request.urlopen(sys.argv[1], timeout=5).status == 200 else 1)
PY
}

# http_true <url> <key>: answers 200 with a JSON object whose <key> is true.
# A missing key is not true.
function http_true() {
    python3 - "$1" "$2" <<'PY' 2>/dev/null
import json, sys, urllib.request
answer = json.load(urllib.request.urlopen(sys.argv[1], timeout=5))
sys.exit(0 if isinstance(answer, dict) and answer.get(sys.argv[2]) is True else 1)
PY
}

# wait_for <seconds> <command>...
function wait_for() {
    local deadline=$((SECONDS + $1))
    shift
    until "$@"; do
        [ "$SECONDS" -lt "$deadline" ] || return 1
        sleep 3
    done
}

# deb_differences <app> <deb>: the files of the package that differ from what
# is installed, without those the image owns. Empty when the package is what
# the machine runs. Compiled Python is left out: the interpreter may rewrite it.
function deb_differences() {
    local app="$1" deb="$2" tree="$work/extract" file
    rm -rf "$tree"
    mkdir -p "$tree"
    dpkg-deb -x "$deb" "$tree" || { echo "(cannot unpack $deb)"; return; }
    (cd "$tree" && find . -type f ! -name '*.pyc' | sed 's/^\.//') | while read -r file; do
        if image_owned_files "$app" | grep -qxF "$file"; then
            continue
        fi
        cmp -s "$tree$file" "$file" || echo "$file"
    done
    rm -rf "$tree"
}

# restore_source <app> <version installed now>: the package to put back at the
# end, i.e. one with that version and those very files. dpkg's version alone
# does not tell two builds apart: backend and watcher are always 0.1.0.
function restore_source() {
    local app="$1" version="$2" candidate deb
    for candidate in original old new; do
        deb="$work/$candidate/$app.deb"
        [ -f "$deb" ] || continue
        [ "$(deb_field "$deb" Version)" = "$version" ] || continue
        [ -z "$(deb_differences "$app" "$deb")" ] || continue
        echo "$candidate"
        return
    done
}

function firmware_hash() {
    cat "$FIRMWARE_DIR"/* 2>/dev/null | sha256sum | cut -d' ' -f1
}

# An update from hawkBit or a USB stick ends in a reboot, which would catch a
# package between two versions.
function update_running() {
    [ -e /tmp/updating ] ||
        ! busctl get-property de.pengutronix.rauc / de.pengutronix.rauc.Installer Operation 2>/dev/null | grep -q idle
}

# conflicting_installed <app> <deb>: installed packages the deb declares
# Conflicts or Breaks with. dpkg -i would deconfigure or remove them, and
# putting the app's package back does not bring them back.
function conflicting_installed() {
    local app="$1" deb="$2" field name
    for field in Conflicts Breaks; do
        deb_field "$deb" "$field" | tr ',' '\n' | sed -e 's/^ *//' -e 's/[ (:].*//'
    done | while read -r name; do
        [ -n "$name" ] && [ "$name" != "$app" ] || continue
        [ -z "$(installed_version "$name")" ] || echo "$name"
    done
}

# --- Plan ------------------------------------------------------------------

# Sets plan_<field> for one app; returns 1 with plan_skip set if it is left
# out. plan_refused marks a reason that is a mistake in what was given, for
# which "plan" fails before anything is changed.
function plan_app() {
    local app="$1" conflicts
    plan_skip="" plan_refused="" plan_restore="" plan_kind="" plan_hash_order=""
    plan_new="$(deb_field "$work/new/$app.deb" Version)"
    plan_old="$(deb_field "$work/old/$app.deb" Version)"
    plan_installed="$(installed_version "$app")"

    if update_running; then
        plan_skip="an update is running on the machine (/tmp/updating exists or RAUC is not idle)"
        return 1
    fi
    # meticulous-restart.timer restarts the backend and the Dial at 03:00. That
    # would be mistaken for a result of the package under test, and for the
    # firmware it flashes whatever firmware.bin is installed at that moment.
    case "$(date +%H%M)" in
    024* | 025* | 030*)
        plan_skip="too close to the 03:00 restart of backend and Dial"
        return 1
        ;;
    esac

    if [ "$(deb_field "$work/new/$app.deb" Package)" != "$app" ] || [ "$(deb_field "$work/old/$app.deb" Package)" != "$app" ]; then
        plan_skip="a given file is not a $app package"
        return 1
    elif cmp -s "$work/new/$app.deb" "$work/old/$app.deb"; then
        plan_skip="OLD and NEW are the same file"
        return 1
    fi

    # What installing OLD over NEW is for dpkg. Only "downgrade" tests the
    # assumption of this check.
    if dpkg --compare-versions "$plan_new" eq "$plan_old"; then
        plan_kind="reinstall"
    elif dpkg --compare-versions "$plan_new" gt "$plan_old"; then
        plan_kind="downgrade"
    else
        plan_kind="upgrade"
    fi
    # <base>+g<sha8> (package-app-deb.sh): two builds of one base version are
    # ordered by their commit hash, not by when they were built. Swapping the
    # folders would not make such a pair a downgrade in any real sense.
    case "$plan_new$plan_old" in
    *+g*+g*) [ "$plan_kind" = "reinstall" ] || [ "${plan_new%%+g*}" != "${plan_old%%+g*}" ] || plan_hash_order=1 ;;
    esac
    if [ "$plan_kind" = "upgrade" ] && [ -z "$plan_hash_order" ]; then
        plan_skip="NEW ($plan_new) is older than OLD ($plan_old): this would test an upgrade. Swap --old and --new"
        plan_refused=1
        return 1
    fi

    conflicts="$( (conflicting_installed "$app" "$work/new/$app.deb"; conflicting_installed "$app" "$work/old/$app.deb") | sort -u | tr '\n' ' ')"
    if [ -n "$conflicts" ]; then
        plan_skip="a package given conflicts with the installed ${conflicts% }: dpkg -i would remove or break it"
        plan_refused=1
        return 1
    fi

    if [ -z "$plan_installed" ]; then
        # Its files are in the image without a package. Installing one takes
        # them over and there is nothing to go back to.
        if [ "$restore" != "no-restore" ]; then
            plan_skip="not installed as a package on this machine; only with --no-restore"
            return 1
        fi
    else
        plan_restore="$(restore_source "$app" "$plan_installed")"
        if [ -z "$plan_restore" ] && [ "$restore" != "no-restore" ]; then
            plan_skip="NO RESTORE POSSIBLE: none of the packages given is the installed $plan_installed build"
            plan_refused=1
            return 1
        fi
    fi

    if [ "$app" = "$FIRMWARE" ] && [ -z "$plan_restore" ]; then
        # A different firmware.bin left behind is flashed to the ESP32 by the
        # next backend start, whenever that is.
        plan_skip="firmware is only tested when the installed build can be put back"
        return 1
    fi
}

function print_plan() {
    local app ending blocking=""
    for app in $apps; do
        if plan_app "$app"; then
            ending="NOT RESTORED, OLD stays installed"
            [ -z "$plan_restore" ] || ending="restore from the $plan_restore package"
            echo "  $app: installed ${plan_installed:-(no package)} -> NEW $plan_new -> OLD $plan_old ($plan_kind) -> $ending"
            if [ "$plan_kind" = "reinstall" ]; then
                echo "      note: NEW and OLD are both $plan_new for dpkg. This is a reinstall of another build, not a dpkg downgrade"
            fi
            if [ -n "$plan_hash_order" ]; then
                echo "      note: both builds are ${plan_new%%+g*}+g<sha>: dpkg orders them by commit hash, not by build time"
            fi
            if [ "$plan_kind" = "upgrade" ]; then
                echo "      note: for dpkg OLD is the higher version, so no downgrade is tested for this app"
            fi
            [ -z "$(image_owned_files "$app")" ] ||
                echo "      note: the image's $(image_owned_files "$app") is kept and put back after the package steps"
        elif [ -n "$plan_refused" ]; then
            echo "  $app: REFUSED, $plan_skip"
            blocking=1
        else
            echo "  $app: SKIPPED, $plan_skip"
        fi
    done
    [ ! -s "$work/left-out" ] || sed 's/^/  /' "$work/left-out"
    [ -z "$blocking" ]
}

if [ "$mode" = "plan" ]; then
    print_plan
    exit $?
fi

# --- Run -------------------------------------------------------------------

exec >>"$work/worker.log" 2>&1
# Survive the ssh session that started us.
trap '' HUP PIPE

updater_stopped=""

function start_updater() {
    [ -n "$updater_stopped" ] || return 0
    log "starting $UPDATER again"
    systemctl start "$UPDATER" || return 1
    updater_stopped=""
}

# However the worker ends, the hawkBit client runs again and the Mac side gets
# an answer.
function finish() {
    start_updater || log "WARNING: $UPDATER IS STILL STOPPED. Run: systemctl reset-failed $UPDATER; systemctl start $UPDATER"
    if [ ! -e "$work/status" ]; then
        log "THE WORKER ENDED BEFORE ITS VERDICT. A package may be between two versions; see above."
        echo 1 >"$work/status"
    fi
}
trap finish EXIT
trap 'exit 143' TERM INT

# Units, every installed package and the unit files: what a maintainer script
# of NEW or OLD can change without the restored package putting it back.
function machine_state() {
    local unit
    for unit in $WATCHED_UNITS; do
        echo "unit $unit: enabled=$(systemctl is-enabled "$unit.service" 2>&1) active=$(systemctl is-active "$unit.service" 2>&1)"
    done
    dpkg-query -W -f='package ${Package} ${Version} ${db:Status-Abbrev}\n'
    find /etc/systemd/system -type l -printf 'link %p -> %l\n' | LC_ALL=C sort
    find /etc/systemd/system -type f -exec sha256sum {} + | LC_ALL=C sort -k 2
}

machine_state >"$work/state-before.txt"
audit_before="$(dpkg --audit 2>&1)"
firmware_before="$(firmware_hash)"
ssh_before="$(systemctl is-active ssh.service)"
dial_before="$(systemctl is-active meticulous-dial.service)"

# dpkg_step <app> <deb>: installs it and checks dpkg is content.
function dpkg_step() {
    local app="$1" deb="$2" version status audit verify
    version="$(deb_field "$deb" Version)"
    log "$app: dpkg -i $(basename "$(dirname "$deb")")/$app.deb ($version)"
    DEBIAN_FRONTEND=noninteractive dpkg -i "$deb" || { log "$app: dpkg -i failed"; return 1; }

    status="$(dpkg-query -W -f='${db:Status-Abbrev}' "$app")"
    [ "$status" = "ii " ] || { log "$app: dpkg status is '$status', not 'ii'"; return 1; }
    [ "$(installed_version "$app")" = "$version" ] || { log "$app: installed version is not $version"; return 1; }
    audit="$(dpkg --audit 2>&1)"
    [ "$audit" = "$audit_before" ] || { log "$app: dpkg --audit reports: $audit"; return 1; }
    verify="$(dpkg -V "$app" 2>&1)"
    [ -z "$verify" ] || { log "$app: dpkg -V reports: $verify"; return 1; }
}

# What a handler would have to do after installing the package so that the new
# files are the ones running. None of these packages restarts its service
# itself, except the Dial's.
function activate() {
    local app="$1" unit=""
    case "$app" in
    meticulous-backend | meticulous-watcher) unit="$(unit_of "$app")" ;;
    *) return 0 ;;
    esac

    if [ "$app" = "meticulous-backend" ] && [ "$(firmware_hash)" != "$firmware_before" ]; then
        log "$app: NOT restarting the backend: the firmware files changed and it would flash the ESP32"
        return 1
    fi
    # meticulous-rauc.service requires backend and watcher, so restarting them
    # stops it. Clearing its counter costs nothing and keeps a machine where it
    # does start again from tripping StartLimitBurst and the crash reporter.
    systemctl reset-failed meticulous-rauc.service 2>/dev/null
    # Seconds since the epoch, not a wall-clock time: the backend switches the
    # system time zone while it starts, and journalctl would read a local time
    # in the zone of the moment and reach hours back.
    activated_at="@$(date +%s)"
    log "$app: systemctl restart $unit"
    systemctl restart "$unit"
}

function dial_settled() {
    # Restart=always would hide a Dial that dies on start.
    local before after
    before="$(systemctl show -p NRestarts --value meticulous-dial.service)"
    sleep 15
    after="$(systemctl show -p NRestarts --value meticulous-dial.service)"
    systemctl is-active -q meticulous-dial.service && [ "$before" = "$after" ]
}

# health <app> [restoring]: the app works. On the restore a held flash is
# only reported: the original build is back, and the flash stays held as
# before the check.
function health() {
    local app="$1" restoring="${2:-}"
    case "$app" in
    meticulous-backend)
        wait_for "$HEALTH_TIMEOUT" http_ok http://127.0.0.1:8080/api/v1/settings || { log "$app: API does not answer on port 8080"; return 1; }
        # nginx keeps an upstream it could not reach marked down for some
        # seconds, so it can lag behind the port itself.
        wait_for 30 http_ok http://127.0.0.1/api/v1/settings || { log "$app: API does not answer through nginx"; return 1; }
        systemctl is-active -q meticulous-backend.service || { log "$app: unit is not active"; return 1; }
        # meticulous-rauc.service is stopped with the unit it requires and is
        # not started again (seen on the bench), so only a failure counts.
        ! systemctl is-failed -q meticulous-rauc.service || { log "$app: meticulous-rauc.service failed"; return 1; }
        # The backend switches ssh on or off when it starts.
        [ "$(systemctl is-active ssh.service)" = "$ssh_before" ] || { log "$app: ssh.service changed state"; return 1; }
        if journalctl -u meticulous-backend.service --since "$activated_at" --no-pager | grep -q "outdated, upgrading"; then
            log "$app: THE BACKEND STARTED A FIRMWARE FLASH"
            return 1
        fi
        # A newer backend holds the flash until the machine rests and logs
        # no "outdated, upgrading" until then; the flash runs all the same.
        # An older backend does not have the key.
        if http_true http://127.0.0.1:8080/api/v1/smoke-validation firmware_flash_held; then
            if [ -n "$restoring" ]; then
                log "$app: the backend holds a firmware flash until the machine rests: purge, let it run and do not power off"
            else
                log "$app: THE BACKEND HOLDS A FIRMWARE FLASH until the machine rests"
                return 1
            fi
        fi
        ;;
    meticulous-watcher)
        wait_for "$HEALTH_TIMEOUT" http_ok http://127.0.0.1:3000/status || { log "$app: /status does not answer on port 3000"; return 1; }
        systemctl is-active -q meticulous-watcher.service || { log "$app: unit is not active"; return 1; }
        # meticulous-rauc.service is stopped with the unit it requires and is
        # not started again (seen on the bench), so only a failure counts.
        ! systemctl is-failed -q meticulous-rauc.service || { log "$app: meticulous-rauc.service failed"; return 1; }
        ;;
    meticulous-dial)
        if [ "$dial_before" = "active" ]; then
            # Its postinst restarted it.
            wait_for "$HEALTH_TIMEOUT" systemctl is-active -q meticulous-dial.service || { log "$app: unit is not active"; return 1; }
            dial_settled || { log "$app: unit keeps restarting"; return 1; }
        else
            # A masked or stopped Dial is the bench's own doing; leave it so.
            log "$app: the Dial was $dial_before before the run, so its service is NOT checked"
            [ "$(systemctl is-active meticulous-dial.service)" = "$dial_before" ] || { log "$app: unit changed state"; return 1; }
        fi
        [ -x /usr/bin/meticulous-dial-qt ] || { log "$app: binary is missing"; return 1; }
        ;;
    meticulous-web-ui)
        http_ok http://127.0.0.1/ || { log "$app: nginx does not serve /"; return 1; }
        ;;
    meticulous-plotter-ui)
        http_ok http://127.0.0.1/debug/plotter-ui/ || { log "$app: nginx does not serve /debug/plotter-ui/"; return 1; }
        ;;
    meticulous-crash-reporter)
        # Never executed here: it reports to Sentry whenever it runs.
        [ "$(stat -c %a /opt/meticulous-crash-reporter 2>/dev/null)" = "744" ] || { log "$app: binary missing or not mode 744"; return 1; }
        ;;
    "$FIRMWARE")
        # Files only. The backend reads them when it starts, and it is not
        # restarted for this package.
        [ -s "$FIRMWARE_DIR/firmware.bin" ] || { log "$app: firmware.bin is missing"; return 1; }
        ;;
    esac
}

# step <app> <deb>: install, make it the running version, check.
function step() {
    if dpkg_step "$1" "$2" && activate "$1" && health "$1"; then
        log "$1: step passed"
    else
        log "$1: STEP FAILED"
        return 1
    fi
}

# The image's own files go back whatever dpkg did, also when no package is
# restored: the backup in the work folder is their only copy.
function put_back_image_files() {
    local app="$1" file failed=0
    for file in $(image_owned_files "$app"); do
        [ -e "$work/backup/$app$file" ] || continue
        log "$app: putting back the image's $file"
        cp -p "$work/backup/$app$file" "$file" || failed=1
    done
    return "$failed"
}

function restore_app() {
    local app="$1" source="$2" deb leftover installed=0
    deb="$work/$source/$app.deb"
    dpkg_step "$app" "$deb" || installed=1
    put_back_image_files "$app" || return 1
    [ "$installed" -eq 0 ] || return 1
    leftover="$(deb_differences "$app" "$deb")"
    [ -z "$leftover" ] || { log "$app: files still differ after the restore: $leftover"; return 1; }
    activate "$app" && health "$app" restoring
}

# repair_commands <app> <restore source>: what puts the app back by hand.
function repair_commands() {
    local app="$1" source="$2" file
    echo "  dpkg -i $work/$source/$app.deb"
    for file in $(image_owned_files "$app"); do
        echo "  cp -p $work/backup/$app$file $file"
    done
    [ -z "$(unit_of "$app")" ] || echo "  systemctl restart $(unit_of "$app")"
}

# Sets result_new, result_old, result_restore, result_kind and result_note.
function run_app() {
    local app="$1" file
    result_new="-" result_old="-" result_restore="-" result_kind="-"

    if ! plan_app "$app"; then
        result_note="not tested: $plan_skip"
        return
    fi
    result_kind="$plan_kind"
    result_note="was ${plan_installed:-(no package)}, NEW $plan_new, OLD $plan_old"
    [ -z "$plan_hash_order" ] || result_note="$result_note (ordered by commit hash)"

    for file in $(image_owned_files "$app"); do
        [ -e "$file" ] || continue
        mkdir -p "$work/backup/$app$(dirname "$file")"
        cp -p "$file" "$work/backup/$app$file"
    done

    if step "$app" "$work/new/$app.deb"; then result_new="PASS"; else result_new="FAIL"; fi
    # OLD over NEW with plain dpkg -i: the downgrade, when dpkg sees it as one.
    log "$app: OLD over NEW is a dpkg $plan_kind"
    if step "$app" "$work/old/$app.deb"; then result_old="PASS"; else result_old="FAIL"; fi

    # Whatever happened above, the machine gets its own build back.
    if [ -z "$plan_restore" ]; then
        result_restore="none"
        put_back_image_files "$app" || result_restore="FAIL"
    elif restore_app "$app" "$plan_restore"; then
        result_restore="PASS"
    else
        result_restore="FAIL"
        repair="$repair
$(repair_commands "$app" "$plan_restore")"
    fi
}

readonly ROW='%-27s %-5s %-5s %-8s %-10s %s'

log "worker started for: $apps"
if systemctl is-active -q "$UPDATER"; then
    # A deployment from hawkBit would reboot the machine in the middle of a
    # dpkg -i. Started again by finish().
    log "stopping $UPDATER for the run"
    systemctl stop "$UPDATER" && updater_stopped=1
fi

# shellcheck disable=SC2059  # ROW is the format
table="$(printf "$ROW" APP NEW OLD RESTORE OLD-WAS-A DETAIL)"
failed=0
repair=""
downgraded="" reinstalled="" untested=""
for app in $apps; do
    log "=== $app ==="
    run_app "$app"
    case "$result_new$result_old$result_restore" in *FAIL*) failed=1 ;; esac
    case "$result_kind" in
    downgrade) downgraded="$downgraded $app" ;;
    reinstall) reinstalled="$reinstalled $app" ;;
    *) untested="$untested $app" ;;
    esac
    # shellcheck disable=SC2059
    table="$table
$(printf "$ROW" "$app" "$result_new" "$result_old" "$result_restore" "$result_kind" "$result_note")"
done
if [ -s "$work/left-out" ]; then
    untested="$untested $(cut -d: -f1 "$work/left-out" | xargs)"
    table="$table
$(cat "$work/left-out")"
fi

start_updater || {
    failed=1
    table="$table
$UPDATER IS STILL STOPPED: this machine gets no updates. Run:
  systemctl reset-failed $UPDATER; systemctl start $UPDATER"
}

machine_state >"$work/state-after.txt"
if ! state_diff="$(diff "$work/state-before.txt" "$work/state-after.txt")"; then
    if [ "$restore" = "restore" ]; then
        failed=1
        table="$table
THE MACHINE IS NOT AS FOUND, although the packages were put back (< before, > after):
$state_diff"
    else
        table="$table
Changed on the machine, as --no-restore accepts (< before, > after):
$state_diff"
    fi
fi

if [ "$(firmware_hash)" != "$firmware_before" ]; then
    failed=1
    table="$table
THE FIRMWARE FILES ARE NOT THE ONES THIS MACHINE STARTED WITH. The next backend start
(03:00 at the latest) flashes them to the ESP32. Reinstall the right meticulous-firmware first."
fi

if [ -n "$repair" ]; then
    table="$table
NOT RESTORED. $work is kept on the machine; to repair by hand:$repair"
fi

echo
echo "=== Verdict ==="
echo "$table"
echo "dpkg downgrade (NEW higher than OLD):$([ -n "$downgraded" ] && echo "$downgraded" || echo " none")"
echo "same-version reinstall only:$([ -n "$reinstalled" ] && echo "$reinstalled" || echo " none")"
echo "not tested as a downgrade:$([ -n "$untested" ] && echo "$untested" || echo " none")"
if [ "$failed" -ne 0 ]; then
    status=1
    echo "CHECK 3: FAIL"
elif [ -n "$untested" ] || [ -z "$downgraded$reinstalled" ]; then
    status=2
    echo "CHECK 3: INCOMPLETE (nothing failed, but not every app was tested:$untested)"
elif [ -n "$reinstalled" ]; then
    status=0
    echo "CHECK 3: PASS, but only as a same-version reinstall for:$reinstalled. A dpkg downgrade was shown for:${downgraded:- none}"
else
    status=0
    echo "CHECK 3: PASS"
fi
# Last, and only when everything above ran: the Mac side waits for this file.
echo "$status" >"$work/status"
