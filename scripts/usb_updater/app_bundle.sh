#!/bin/bash
# Helpers of media_rauc_install.sh for bundles that carry apps and no system
# image. This file is sourced, never run.

# The app update tool takes the same variable as its root folder, so one
# setting points both at a scratch tree.
APP_UPDATE_ROOT="${METICULOUS_APP_UPDATE_ROOT:-/}"
APP_UPDATE_RUN_DIR="${APP_UPDATE_ROOT%/}/run/meticulous-app-update"
# Tells the app update tool that the bundle RAUC is installing came from a stick.
# Written and removed by media_rauc_install.sh.
# shellcheck disable=SC2034
APP_UPDATE_USB_ORIGIN="$APP_UPDATE_RUN_DIR/usb-origin"
# Written by the app update tool every time it handles a bundle.
APP_UPDATE_LAST_STAGE="$APP_UPDATE_RUN_DIR/last-stage.json"

# usage: bundle_kind <file>
# Prints "app" for a bundle without images, "image" for one with images and
# "unknown" when that cannot be told, so the caller treats the file as it
# always did.
bundle_kind() {
    local info kind

    if ! info="$(rauc info --output-format=json "$1" 2>/dev/null)"; then
        echo "unknown"
        return 0
    fi

    kind="$(printf '%s' "$info" | /usr/bin/python3 -I -c '
import json
import sys

images = json.load(sys.stdin)["images"]
if not isinstance(images, list):
    raise ValueError("images is not a list")
print("image" if images else "app")
' 2>/dev/null)"

    case "$kind" in
        app | image) echo "$kind" ;;
        *) echo "unknown" ;;
    esac
}

# usage: wait_rauc_idle <seconds>
# Returns 0 as soon as RAUC runs no operation, 1 when it is still busy after
# <seconds>. RAUC is always asked at least once. The time is counted in sleeps
# and not read from the clock, which network time can move during the wait.
wait_rauc_idle() {
    local limit="$1"
    local waited=0
    local operation

    while true; do
        operation="$(busctl --system --timeout=5 get-property de.pengutronix.rauc / \
            de.pengutronix.rauc.Installer Operation 2>/dev/null)"
        case "$operation" in
            *'"idle"'*) return 0 ;;
        esac
        if [ "$waited" -ge "$limit" ]; then
            return 1
        fi
        sleep 2
        waited=$((waited + 2))
    done
}

# usage: app_stage_error <since-epoch> <rauc output>
# Prints why an app bundle was not staged. RAUC only passes on the exit code of
# the app update tool, so the sentence that tool left behind comes first, as
# long as it belongs to this install and not to an earlier one.
app_stage_error() {
    local since="$1"
    local output="$2"
    local text

    text="$(/usr/bin/python3 -I -c '
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    record = json.load(handle)
if float(record["at"]) >= float(sys.argv[2]) and record["exit_code"] != 0:
    print(str(record["message"]).strip())
' "$APP_UPDATE_LAST_STAGE" "$since" 2>/dev/null)"

    if [ -z "$text" ]; then
        text="$(printf '%s\n' "$output" | grep 'LastError:' | tail -n 1 | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    fi
    if [ -z "$text" ]; then
        # the last line that says something: the output may end in empty lines
        text="$(printf '%s\n' "$output" | grep -v '^[[:space:]]*$' | tail -n 1)"
    fi

    printf '%s\n' "$text"
}
