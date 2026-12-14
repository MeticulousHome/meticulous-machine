#!/bin/bash

MOUNT_POINT="/mnt/possible_updater"
UPDATING_FLAG_FILE="/tmp/updating"
USB_PATH=""
rauc_files=""
ERROR_INSTALLING=""
PARTITION_NAME=""
kind=""

# bundle_kind, wait_rauc_idle, app_stage_error and the APP_UPDATE_* paths
# shellcheck source-path=SCRIPTDIR source=app_bundle.sh
source "$(dirname "${BASH_SOURCE[0]}")/app_bundle.sh"

#wait for the name of the device that has the update bundle
USB_PATH=$(timeout 6 bash -c '
while read -r line ; do
    if [ -n "$(echo $line | grep -E sd. )" ]; then
        busctl --system emit /handlers/Updater com.Meticulous.Handler.Updater Alive
        echo "$line"
        break
    fi
done < <(dbus-monitor --system "interface=com.Meticulous.Handler.MassStorage, member=Updater")')

USB_PATH=$(echo $USB_PATH | awk '{print $2}' | tr -d '\n\r" ' )

if [ -z $USB_PATH ]; then
    echo "did not receive the name of the device, exiting"
    exit 4
fi

#protect for usb disconnection
if [ ! -b "/dev/$USB_PATH" ]; then
    echo "USB disconnected, aborting"
    exit 1
fi

#find the rauc file in any partition of the plugged in device
mkdir $MOUNT_POINT

declare -A devices
devices=$(ls /dev/ | grep -E "$USB_PATH([1-9]+)?")
for PARTITION_NAME in $devices; do

    FILE_DESCRIPTOR="/dev/$PARTITION_NAME"
    umount $FILE_DESCRIPTOR #if automount mounted it, later maybe make use of automount
    mount $FILE_DESCRIPTOR $MOUNT_POINT 1>&2
    error_mounting="$?"
    if [ $error_mounting == "0" ]; then
        echo "device mounted"
    else
        echo "device $FILE_DESCRIPTOR could not be mounted: $error_mounting"
        continue
    fi
    mapfile -d '' -t rauc_candidates < <(find "$MOUNT_POINT" -maxdepth 1 -type f -name "*.raucb" ! -name "._*" -print0 | sort -z)
    if [ "${#rauc_candidates[@]}" == "1" ]; then
        rauc_files="${rauc_candidates[0]}"
        kind="$(bundle_kind "$rauc_files")"

        echo "starting recovery update service, bundle kind: ${kind:-unknown}"
        touch $UPDATING_FLAG_FILE
        systemctl stop rauc-hawkbit-updater.service
        # an app bundle is staged without a reboot, so it is not announced as a recovery update
        if [ "$kind" != "app" ]; then
            busctl --system emit /handlers/MassStorage com.Meticulous.Handler.MassStorage RecoveryUpdate
        fi
        break
    elif [ "${#rauc_candidates[@]}" -gt "1" ]; then
        ERROR_INSTALLING="multiple RAUC bundles found on /dev/$PARTITION_NAME; keep exactly one .raucb file in the USB partition root"
        echo "$ERROR_INSTALLING"
        touch $UPDATING_FLAG_FILE
        systemctl stop rauc-hawkbit-updater.service
        busctl --system emit /handlers/MassStorage com.Meticulous.Handler.MassStorage RecoveryUpdate
        break
    else
        #notify backend of new media
        echo "Notifying backend of new media"
        busctl --system emit /handlers/massStorage com.Meticulous.Handler.MassStorage NewUSB s "/dev/$PARTITION_NAME"
    fi
    umount $MOUNT_POINT
done 

if [ -n "$rauc_files" ]; then
    systemctl stop rauc-hawkbit-updater
    # stopping the updater does not stop an install RAUC already runs for it.
    # Only "still busy" skips the install: a wait that could not run at all
    # must not keep a recovery image from being installed.
    wait_rauc_idle 60
    rauc_busy="$?"
    if [ "$rauc_busy" == "1" ]; then
        ERROR_INSTALLING="another update is being installed, try again in a minute"
        echo "$ERROR_INSTALLING"
    else
        install_started=$(date +%s)
        if [ "$kind" == "app" ]; then
            # the app update tool cannot see where its bundle came from, so it
            # is told for as long as this install runs, and never longer
            trap 'rm -f "$APP_UPDATE_USB_ORIGIN"' EXIT
            mkdir -p "$APP_UPDATE_RUN_DIR"
            echo "$install_started" > "$APP_UPDATE_USB_ORIGIN"
        fi
        rauc_output="$(rauc install "$rauc_files" 2>&1)"
        rauc_result="$?"
        if [ "$kind" == "app" ]; then
            rm -f "$APP_UPDATE_USB_ORIGIN"
        fi
        echo "$rauc_output"
        if [ "$rauc_result" == "0" ]; then
            echo "rauc install completed successfully"
            ERROR_INSTALLING=""
        else
            if [ "$kind" == "app" ]; then
                ERROR_INSTALLING="$(app_stage_error "$install_started" "$rauc_output")"
            else
                ERROR_INSTALLING="$(echo "$rauc_output" | tail -n 1)"
            fi
            if [ -z "$ERROR_INSTALLING" ]; then
                ERROR_INSTALLING="rauc install failed with exit code $rauc_result"
            fi
        fi
    fi
fi

if [ -n "$rauc_files" ] || [ -n "$ERROR_INSTALLING" ]; then
    if [ -z "$ERROR_INSTALLING" ]; then
        if [ "$kind" == "app" ]; then
            # nothing reboots after an app bundle, so the machine goes back to
            # normal here: no update flag, and the updater polls again
            echo "app bundle staged, no reboot needed"
            rm -f $UPDATING_FLAG_FILE
            systemctl reset-failed rauc-hawkbit-updater.service
            systemctl restart rauc-hawkbit-updater.service
        else
            echo "restarting machine in 5 seconds"
        fi
    fi

    sleep 2
    echo "unmounting usb"
    umount $MOUNT_POINT
    rm -r $MOUNT_POINT

    # restart the machine when the update finishes
    if [ -n "$ERROR_INSTALLING" ]; then
        echo "Error while installing, not rebooting"
        if [ "$kind" == "app" ]; then
            # a refused app bundle changed nothing, so the backend shows the
            # reason without a failed OS update
            busctl --system emit /handlers/Updater com.Meticulous.Handler.Updater UpdateFailed ss "$ERROR_INSTALLING" app
        else
            busctl --system emit /handlers/Updater com.Meticulous.Handler.Updater UpdateFailed s "$ERROR_INSTALLING"
        fi
        # sticks plugged a few times in a row must not leave the updater in its start limit
        systemctl reset-failed rauc-hawkbit-updater.service
        systemctl restart rauc-hawkbit-updater.service
        rm $UPDATING_FLAG_FILE
    fi
else
    if [ -d $MOUNT_POINT ]; then
        rm -r $MOUNT_POINT
    fi
fi
