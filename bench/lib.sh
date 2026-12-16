# shellcheck shell=bash
# Shared by the bench scripts, which run on a developer Mac (bash 3.2) and talk
# to one bench machine as root over ssh. Sourced, not executed.

# The seven app packages (generate-app-lock.py: APPS).
# shellcheck disable=SC2034  # used by the scripts that source this
readonly BENCH_APPS="meticulous-backend meticulous-dial meticulous-watcher meticulous-web-ui meticulous-plotter-ui meticulous-crash-reporter meticulous-firmware"

# Where bench/handler-test/handler.sh leaves its marker.
# shellcheck disable=SC2034
readonly BENCH_MARKER_DIR="/meticulous-user/handler-test"
# shellcheck disable=SC2034
readonly BENCH_MARKER="$BENCH_MARKER_DIR/last-run.txt"

# The items of a snapshot (snapshot-state.sh) that check-handler-bundle.sh
# requires to be the same before and after, and what each one proves.
# shellcheck disable=SC2034
readonly BENCH_COMPARED_ITEMS="\
rauc-status.json:slot status unchanged (rauc status)
central-raucs.txt:slot status file unchanged (central.raucs)
boot-counters.txt:BOOT_ORDER and BOOT_x_LEFT unchanged
fw-printenv.txt:whole U-Boot environment unchanged
boot-env-files.txt:U-Boot environment files not rewritten
cmdline.txt:booted slot unchanged
boot-id.txt:no reboot happened
slot-filesystems.txt:slot filesystems not written or mounted
blkid.txt:slot labels and UUIDs unchanged
mounts.txt:no mount left behind
image-identity.txt:image version and channel unchanged
unit-states.txt:no unit changed state
failed-units.txt:no new failed unit
scheduled-shutdown.txt:no reboot scheduled
update-flags.txt:no update flag left behind
app-packages.txt:app packages unchanged
app-files.txt:app files unchanged"

# --- Check 4: app bundles ----------------------------------------------------

# Where the installer keeps its journal, staged releases and cache, one subtree
# per slot. The name starts with a dot so that a factory reset leaves it alone.
# shellcheck disable=SC2034
readonly BENCH_APP_TREE="/meticulous-user/.app-update"
# Its status, locks and the outcome of the last handler run. Gone after a boot.
# shellcheck disable=SC2034
readonly BENCH_APP_RUN="/run/meticulous-app-update"
# Where check-app-bundle.sh keeps its worker and the bundles on the machine.
# shellcheck disable=SC2034
readonly BENCH_APP_WORK="/meticulous-user/bench-app-bundle"

# The items of a snapshot that check-app-bundle.sh requires to be the same
# before and after every scenario: an app release never touches a slot or the
# boot environment, whether it is applied, refused or rolled back.
# shellcheck disable=SC2034
readonly BENCH_APP_COMPARED_ITEMS="\
rauc-status.json:slot status unchanged (rauc status)
central-raucs.txt:slot status file unchanged (central.raucs)
boot-counters.txt:BOOT_ORDER and BOOT_x_LEFT unchanged
fw-printenv.txt:whole U-Boot environment unchanged
cmdline.txt:booted slot unchanged
blkid.txt:slot labels and UUIDs unchanged
scheduled-shutdown.txt:no shutdown scheduled"

# On top of those, for a scenario in which the handler has to refuse.
# shellcheck disable=SC2034
readonly BENCH_APP_REFUSED_ITEMS="\
image-identity.txt:image version and installed lockfile unchanged
app-packages.txt:app packages unchanged
app-files.txt:app files unchanged"

# One connection for the whole run, so a password is typed once at most. Not
# BatchMode: the root password shown on the Dial is a normal way in.
BENCH_SSH_OPTIONS=(
    -o ConnectTimeout=5
    -o ServerAliveInterval=15
    -o ControlMaster=auto
    -o ControlPersist=600
    -o "ControlPath=/tmp/bench-ssh-%C"
)

function die() {
    echo "ERROR: $*" >&2
    exit 1
}

# bench_target <ip or root@ip>: sets MACHINE for mssh and mscp.
function bench_target() {
    MACHINE="${1#root@}"
    case "$MACHINE" in
    "" | -* | *[!A-Za-z0-9.:_-]*) die "not a machine address: $1" ;;
    esac
}

function mssh() {
    # shellcheck disable=SC2029  # the command is meant to be expanded here
    ssh "${BENCH_SSH_OPTIONS[@]}" "root@$MACHINE" "$@"
}

# mscp <local file>... <remote path>
function mscp() {
    local arguments=("$@")
    local last=$((${#arguments[@]} - 1))
    local destination="${arguments[$last]}"
    unset "arguments[$last]"
    scp -q "${BENCH_SSH_OPTIONS[@]}" "${arguments[@]}" "root@$MACHINE:$destination"
}

# Proves we reached a Meticulous machine and says which one, before anything
# is changed on it.
function bench_identify() {
    local identity
    # shellcheck disable=SC2016  # expanded on the machine
    identity="$(mssh 'echo "$(hostname) image=$(cat /opt/image-build-version 2>/dev/null) channel=$(cat /etc/hawkbit/channel 2>/dev/null)"')" ||
        die "cannot ssh to root@$MACHINE"
    case "$identity" in
    meticulous*) echo "Machine: $identity" ;;
    *) die "root@$MACHINE does not look like a Meticulous machine: $identity" ;;
    esac
}

# bench_find_deb <dir> <package>: the path of the package's .deb below <dir>,
# nothing if there is none. Our debs are named <package>_<version>_<arch>.deb,
# except the Dial's, which is meticulous-dial.deb.
# Fails when there is more than one. It is called in $(...), where an exit would
# only end the subshell, so the caller has to test the status:
#   deb="$(bench_find_deb "$dir" "$app")" || exit 1
function bench_find_deb() {
    local found
    found="$(find "$1" -type f \( -name "$2_*.deb" -o -name "$2.deb" \) | LC_ALL=C sort)"
    if [ "$(printf '%s\n' "$found" | grep -c .)" -gt 1 ]; then
        echo "ERROR: more than one $2 package below $1:
$found" >&2
        return 1
    fi
    printf '%s' "$found"
}

# Stops unless the machine is in a state a check may start in: no update
# running and the boot counter of this boot already put back.
function bench_preflight() {
    local problems
    problems="$(mssh '
        [ ! -e /tmp/updating ] || echo "an update is running (/tmp/updating exists)"
        busctl get-property de.pengutronix.rauc / de.pengutronix.rauc.Installer Operation | grep -q idle ||
            echo "RAUC is not idle"
        # Until meticulous-rauc.service ran, the boot counter of this boot is
        # still one short. Its state says nothing afterwards: the first restart
        # of the backend or watcher stops it for good (Requires=), which is how
        # a machine looks after its first 03:00. So ask for its result instead.
        case "$(systemctl show -p Result --value meticulous-rauc.service)/$(systemctl show -p ExecMainStatus --value meticulous-rauc.service)/$(systemctl show -p ExecMainExitTimestampMonotonic --value meticulous-rauc.service)" in
        success/0/0) echo "meticulous-rauc.service has not run in this boot yet" ;;
        success/0/*) ;;
        *) echo "meticulous-rauc.service did not mark this boot good" ;;
        esac
        systemctl show -p ActiveState --value meticulous-rauc.service | grep -qE "^(active|inactive)$" ||
            echo "meticulous-rauc.service is still starting or failed"
    ')" || die "preflight could not run"
    [ -z "$problems" ] || die "the machine is not ready: $problems"
}
