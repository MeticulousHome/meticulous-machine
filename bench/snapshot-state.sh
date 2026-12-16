#!/bin/bash
# Reads the update related state of a bench machine into <outdir>, one file per
# item, so that two snapshots can be compared with diff.
#
# It only reads: nothing is written on the machine, not even a temporary file.
# Take the two snapshots of a comparison in the same boot, after
# meticulous-rauc.service ran: U-Boot lowers a BOOT_x_LEFT counter on every boot
# and that service puts it back.
#
# A snapshot only counts when it holds real data. A probe that fails the same
# way twice would compare as "unchanged", so the snapshot is validated after it
# is taken and the script fails if a compared item is missing, empty or an
# error. "--validate <outdir>" does only that, on a snapshot taken earlier.
#
# Besides the items that are compared it records, for reading afterwards, what
# an app update leaves behind: the installer's journal and status, the listing
# of its cache and staged releases, and the journal of its units.
#
# usage: snapshot-state.sh <ip> <outdir> [<journal since>]
#        snapshot-state.sh --validate <outdir>
#   <journal since>  anything journalctl --since takes, e.g. "@1764800000".
#                    Default: the whole boot.

set -eo pipefail

# shellcheck source=bench/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# validate_snapshot <outdir>: prints what is wrong; fails if anything is.
function validate_snapshot() {
    local dir="$1" item name problems=0

    function problem() {
        echo "  $*" >&2
        problems=1
    }

    while IFS=: read -r item _; do
        if [ ! -s "$dir/$item" ]; then
            problem "$item is missing or empty"
        elif grep -qE '^\[exit [0-9]+\]$' "$dir/$item"; then
            problem "$item: its command failed on the machine: $(head -n 3 "$dir/$item" | tr '\n' ' ')"
        fi
    done <<ITEMS
$BENCH_COMPARED_ITEMS
ITEMS

    for name in BOOT_ORDER BOOT_A_LEFT BOOT_B_LEFT; do
        grep -q "^$name=." "$dir/boot-counters.txt" 2>/dev/null || problem "boot-counters.txt has no $name"
    done
    python3 - "$dir/rauc-status.json" <<'PY' || problem "rauc-status.json is not a rauc status with two rootfs slots"
import json, sys
try:
    with open(sys.argv[1]) as file:
        status = json.load(file)
    slots = [slot for entry in status["slots"] for slot in entry.values()]
    ok = status.get("booted") and sum(1 for slot in slots if slot.get("class") == "rootfs") == 2
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    ok = False
sys.exit(0 if ok else 1)
PY
    for name in "Last write time" "Last mount time" "Mount count"; do
        [ "$(grep -c "^$name:" "$dir/slot-filesystems.txt" 2>/dev/null)" = "2" ] ||
            problem "slot-filesystems.txt does not have '$name' for both slots"
    done
    [ "$problems" -eq 0 ]
}

if [ "${1:-}" = "--validate" ]; then
    [ $# -eq 2 ] && [ -d "$2" ] || die "usage: $0 --validate <outdir>"
    validate_snapshot "$2" || die "the snapshot in $2 is not real data, see above"
    echo "Snapshot in $2 is complete"
    exit 0
fi

[ $# -ge 2 ] || die "usage: $0 <ip> <outdir> [<journal since>]"
bench_target "$1"
out="$2"
since="${3:-}"

mkdir -p "$out"

# The machine prints every item behind a marker line and awk cuts the stream
# into files here.
mssh "bash -s -- '$BENCH_MARKER' '$since' '$BENCH_APPS' '$BENCH_APP_TREE' '$BENCH_APP_RUN'" <<'REMOTE' |
# A failing first command of a pipe must not hide behind the last one.
set -o pipefail
marker="$1"
since="$2"
apps="$3"
app_tree="$4"
app_run="$5"

# item <file> <command>...: one file of the snapshot.
function item() {
    echo "@@@BENCH-ITEM $1"
    shift
    "$@" 2>&1 || echo "[exit $?]"
}

function boot_counters() {
    fw_printenv | grep -E '^(BOOT_ORDER|BOOT_[AB]_LEFT)=' | sort
}

function boot_env_files() {
    # A changed time with the same hash is a rewrite with the same values,
    # which is what "rauc status mark-good" does.
    sha256sum /boot/env/uboot.env /boot/env/uboot-redund.env
    stat -c '%n %s %Y' /boot/env/uboot.env /boot/env/uboot-redund.env
}

function slot_filesystems() {
    # Read from the superblock; the slots are not mounted for this.
    for device in /dev/mmcblk2p3 /dev/mmcblk2p4; do
        echo "$device"
        dumpe2fs -h "$device" 2>/dev/null | grep -E '^(Last write time|Last mount time|Mount count):' || return 1
    done
}

function image_identity() {
    for file in /opt/image-build-version /opt/image-build-channel /opt/ROOTFS_BUILD_DATE /etc/hawkbit/channel /meticulous-user/hawkbit-image-id; do
        echo "$file: $(cat "$file" 2>&1)"
    done
    # Images from before the app packaging have no lockfile.
    if [ -f /opt/app-lock.json ]; then sha256sum /opt/app-lock.json; else echo "absent  /opt/app-lock.json"; fi
}

function unit_states() {
    for unit in rauc rauc-hawkbit-updater meticulous-rauc meticulous-backend meticulous-watcher meticulous-dial nginx ssh; do
        echo "$unit $(systemctl show -p ActiveState,SubState --value "$unit.service" | tr '\n' ' ')"
    done
}

function unit_details() {
    for unit in rauc rauc-hawkbit-updater meticulous-rauc meticulous-backend meticulous-watcher meticulous-dial nginx; do
        echo "[$unit]"
        systemctl show -p ActiveState,SubState,MainPID,ExecMainStartTimestamp,NRestarts "$unit.service"
    done
}

function app_packages() {
    for app in $apps; do
        dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\n' "$app" 2>/dev/null ||
            echo "$app	not installed"
    done
}

function app_verify() {
    for app in $apps; do
        echo "[$app]"
        dpkg -V "$app" 2>&1
    done
    echo "[audit]"
    dpkg --audit
}

function app_files() {
    # Not every image has every file (the Dial's binary has had two names).
    local file
    for file in /usr/bin/meticulous-backend /usr/bin/met-config /usr/bin/meticulous-dial-qt \
        /usr/bin/meticulous-watcher /opt/meticulous-crash-reporter /opt/meticulous-firmware/esp32-s3/*; do
        if [ -f "$file" ]; then sha256sum "$file" || return 1; else echo "absent  $file"; fi
    done
}

function rauc_dbus() {
    for property in Operation LastError; do
        echo "$property: $(busctl get-property de.pengutronix.rauc / de.pengutronix.rauc.Installer "$property" 2>&1)"
    done
}

function rauc_version() {
    rauc --version
    systemctl cat rauc.service | grep -E '^(ExecStart|MountFlags)='
}

function update_flags() {
    # The USB updater's flag and mount point, and where the hawkBit client
    # downloads a bundle to.
    for path in /tmp/updating /mnt/possible_updater /meticulous-user/bundleVerify.raucb; do
        if [ -e "$path" ]; then echo "$path: present"; else echo "$path: absent"; fi
    done
}

function os_update_status() {
    # What the backend tells the Dial and the apps. It reads RAUC's signals as
    # an OS update, so a handler bundle shows up here ("Update Complete").
    python3 -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/v1/machine/OS_update_status", timeout=5).read().decode())'
}

function backend_journal() {
    journalctl -b -o short-iso --no-pager -n 400 ${since:+--since "$since"} -u meticulous-backend.service
}

function journal() {
    journalctl -b -o short-iso --no-pager ${since:+--since "$since"} \
        -u rauc.service -u rauc-hawkbit-updater.service -u meticulous-rauc.service -u usb-rauc-install.service
}

# --- App updates. Images from before the installer have none of this, which
# is recorded as "absent" and not as a failed command.

# The installer's subtree of the booted slot.
function app_slot_tree() {
    echo "$app_tree/$(sed -n 's/.*rauc\.slot=\([A-Za-z0-9]*\).*/\1/p' /proc/cmdline)"
}

function or_absent() {
    if [ -e "$1" ]; then cat "$1"; else echo "absent  $1"; fi
}

function app_update_files() {
    # Staged releases (tx/) and the packages kept for a rollback (cache/) of
    # the booted slot; then the whole tree, the other slot's part included.
    local slot_tree
    slot_tree="$(app_slot_tree)"
    for folder in "$slot_tree/cache" "$slot_tree/tx"; do
        echo "[$folder]"
        if [ -d "$folder" ]; then ls -laR "$folder"; else echo "absent"; fi
    done
    echo "[$app_tree]"
    if [ -d "$app_tree" ]; then
        find "$app_tree" -printf '%M %s %T@ %p\n' | LC_ALL=C sort -k 4
    else
        echo "absent"
    fi
    echo "[$app_run]"
    if [ -d "$app_run" ]; then ls -la "$app_run"; else echo "absent"; fi
}

function app_update_tool() {
    # status, attributes and api take no lock and write nothing.
    if [ -f /usr/local/bin/meticulous-app-update ]; then
        /usr/bin/python3 -I /usr/local/bin/meticulous-app-update "$@"
    else
        echo "absent  /usr/local/bin/meticulous-app-update"
    fi
}

function app_locks() {
    for file in /opt/app-lock.json /opt/meticulous-base-debs/app-lock.json; do
        if [ -f "$file" ]; then sha256sum "$file"; else echo "absent  $file"; fi
    done
    if [ -d /opt/meticulous-base-debs ]; then ls -la /opt/meticulous-base-debs; fi
}

function app_update_units_journal() {
    # The boot unit, the apply step of every trigger and the failsafe; then the
    # units an apply starts or is started by.
    journalctl -b -o short-iso --no-pager ${since:+--since "$since"} \
        -u 'meticulous-app-update*' -u usb-rauc-install.service \
        -u meticulous-restart.service -u meticulous-hawkbit-attributes.service \
        -u meticulous-smoke-report.service
}

function notifications() {
    python3 -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/v1/notifications?acknowledged=false", timeout=5).read().decode())'
}

# Compared by check-handler-bundle.sh.
item rauc-status.json rauc status --detailed --output-format=json
item boot-counters.txt boot_counters
item fw-printenv.txt bash -o pipefail -c 'fw_printenv | sort'
item boot-env-files.txt boot_env_files
item cmdline.txt cat /proc/cmdline
item boot-id.txt cat /proc/sys/kernel/random/boot_id
# Without the [system] boot-id line: RAUC writes the current boot's id there at
# every boot. Whether the machine rebooted is boot-id.txt.
item central-raucs.txt bash -c "grep -v '^boot-id=' /meticulous-user/rauc/central.raucs"
item slot-filesystems.txt slot_filesystems
item blkid.txt blkid /dev/mmcblk2p3 /dev/mmcblk2p4
item mounts.txt bash -c 'findmnt -rn -o SOURCE,TARGET,FSTYPE,OPTIONS | sort'
item image-identity.txt image_identity
item unit-states.txt unit_states
item failed-units.txt bash -c 'systemctl list-units --state=failed --no-legend --plain | grep . || echo none'
item scheduled-shutdown.txt bash -c 'cat /run/systemd/shutdown/scheduled 2>/dev/null || echo "none"'
item update-flags.txt update_flags
item app-packages.txt app_packages
item app-files.txt app_files

# For the record; these may differ between two snapshots.
item rauc-status.txt rauc status --detailed
item rauc-version.txt rauc_version
item rauc-dbus.txt rauc_dbus
item rauc-data-dir.txt ls -laR /meticulous-user/rauc
item unit-details.txt unit_details
item system-state.txt systemctl is-system-running
item timers.txt systemctl list-timers --all --no-pager
item disk.txt df -h / /meticulous-user /boot/env
item app-verify.txt app_verify
item identity.txt bash -c 'hostname; met-config get .system.serial'
item marker.txt bash -c "cat '$marker' 2>/dev/null || echo 'no marker'"
item journal.txt journal
item os-update-status.txt os_update_status
item backend-journal.txt backend_journal

# What check-app-bundle.sh is about. Also for the record.
item app-update-journal.json or_absent "$(app_slot_tree)/journal.json"
item app-update-journal-prev.json or_absent "$(app_slot_tree)/journal.json.prev"
item app-update-status.json or_absent "$app_run/status.json"
item app-update-last-stage.json or_absent "$app_run/last-stage.json"
item app-update-tool-status.json app_update_tool status --json
item app-update-attributes.json app_update_tool attributes
item app-update-files.txt app_update_files
item app-update-units-journal.txt app_update_units_journal
item app-locks.txt app_locks
item notifications.json notifications
REMOTE
    awk -v out="$out" '
        /^@@@BENCH-ITEM / {
            if (file) close(file)
            file = out "/" $2
            printf "" > file
            next
        }
        file { print > file }
    '

validate_snapshot "$out" || die "the snapshot of $MACHINE is not real data (see above and $out)"
echo "Snapshot of $MACHINE in $out"
