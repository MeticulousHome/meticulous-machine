#!/bin/bash

CONFIG_LOCK_FILE="/run/meticulous-hawkbit-config.lock"
ATTRIBUTE_CACHE="/run/meticulous-hawkbit-attributes.json"
CONFIG_FILE="/etc/hawkbit/config.conf"
CONFIG_TEMPLATE="/etc/hawkbit/config.conf.template"
CONFIG_TMP=""
ATTR_TMP=""

source /etc/hawkbit/device_identity.sh
source /etc/hawkbit/config_writer.sh

# meticulous-smoke-report regenerates the config when it finds it missing, so
# this script can run concurrently with rauc-hawkbit-updater's ExecStartPre.
# Serialise writers and fail closed if the lock cannot be acquired.
exec 9>"$CONFIG_LOCK_FILE"
if ! flock -w 120 9; then
  echo "ERROR: timed out waiting for ${CONFIG_LOCK_FILE}" >&2
  exit 1
fi

cleanup_config_tmp() {
  if [ -n "$CONFIG_TMP" ]; then
    rm -f "$CONFIG_TMP"
  fi
  if [ -n "$ATTR_TMP" ]; then
    rm -f "$ATTR_TMP"
  fi
}

trap cleanup_config_tmp EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

json_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\t/\\t/g' | tr -d '\n\r'
}

emit_attribute() {
  if [ "${ATTR_FIRST}" -eq 1 ]; then
    ATTR_FIRST=0
  else
    printf ',\n' >> "$ATTR_TMP"
  fi
  printf '  "%s": "%s"' "$(json_escape "$1")" "$(json_escape "$2")" >> "$ATTR_TMP"
}

# Cache the boot-invariant device attributes so meticulous-smoke-report can
# publish them without re-deriving anything. update_channel is deliberately
# absent: it is the one attribute that changes at runtime, so the publisher
# reads /etc/hawkbit/channel directly instead of trusting a boot-time copy.
write_attribute_cache() {
  ATTR_TMP="$(mktemp "${ATTRIBUTE_CACHE}.XXXXXX")" || return 1
  ATTR_FIRST=1

  printf '{\n' > "$ATTR_TMP"
  emit_attribute "product"              "Meticulous-Machine"
  emit_attribute "model"                "M-1"
  emit_attribute "boot_mode"            "${boot_mode}"
  emit_attribute "serial"               "${serial}"
  emit_attribute "boot_partition"       "${boot_partition}"
  emit_attribute "build_date"           "${build_date}"
  emit_attribute "build_channel"        "${build_channel}"
  emit_attribute "som"                  "${som}"
  emit_attribute "installed_version"    "${installed_version}"
  emit_attribute "backup_version"       "${backup_version}"
  emit_attribute "next_controller_id"   "${device_uuid}"
  emit_attribute "memory"               "${memory}"
  emit_attribute "uboot_active_version" "${uboot_active_ref}"
  emit_attribute "uboot_active_slot"    "${uboot_active}"
  emit_attribute "uboot_disk_version"   "${uboot_disk_rev}"
  emit_attribute "uboot_boot0_version"  "${uboot_boot0_rev}"
  emit_attribute "uboot_boot1_version"  "${uboot_boot1_rev}"
  printf '\n}\n' >> "$ATTR_TMP"

  # Published atomically: a killed generator must leave no half-written cache.
  chmod 0644 "$ATTR_TMP"
  mv -f "$ATTR_TMP" "$ATTRIBUTE_CACHE"
  ATTR_TMP=""
}

get_somrev() {
        # Get the raw output
        raw_output=$(i2cget -f -y 0x0 0x52 0x1e)

        if [ -z "$raw_output" ]; then
            echo "READ_FAILURE"
            return
        fi

        # Convert the output to decimal
        decimal_output=$(( $raw_output ))

        # Extract major and minor versions
        major=$(( ($decimal_output & 0xE0) >> 5 ))
        minor=$(( $decimal_output & 0x1F ))

        # Adjust the major version as per the specification
        major=$(( $major + 1 ))

        echo "$major.$minor"
}

get_uboot_rev() {
  device=$1

  # Sanity checks, we dont want the updater to fail to start
  if [ -z $device ]; then echo "DEV_EMPTY"; return 1; fi

  if [ ! -e $device ]; then echo "ENODEV"; return; fi

  rev=$(busybox strings $device | grep "U-Boot" -m1)
  if [ -z "$rev" ]; then
    echo "NULL"
  else
    echo "$rev"
  fi
}

get_mmc_boot_config() {
  if [ ! $(which mmc) ] ; then
    echo "mmc-tool-missing"
    return 1
  fi

  raw_part_config=$(mmc extcsd read /dev/mmcblk2 | grep --only "\[PARTITION_CONFIG: 0x..\]" | grep --only "0x..")
  # part_access=$((${raw_part_config} & 0x3))

  part_boot_active=$(((${raw_part_config} >> 3) & 0x7))
  if [ ${part_boot_active} -eq 0 ] ; then
    echo "p1"
  elif [ ${part_boot_active} -eq 1 ] ; then
    echo "boot0"
  elif [ ${part_boot_active} -eq 2 ] ; then
    echo "boot1"
  else
    echo "unknown-${part_boot_active}"
    return 1
  fi
}

sync_update_channel_to_image() {
  image_channel="$1"
  image_build_date="$2"
  # Paths are overridable so the reconciliation can be exercised by tests.
  image_state_file="${HAWKBIT_IMAGE_STATE_FILE:-/meticulous-user/hawkbit-image-id}" #kept just to track the image id
  hawkbit_channel_file="${HAWKBIT_CHANNEL_FILE:-/etc/hawkbit/channel}"
  # Left by the factory reset that ends the production line (meticulous-backend,
  # UpdateManager::leave_production_line).
  left_line_file="${HAWKBIT_LEFT_LINE_FILE:-/meticulous-user/.left-production-line}"

  if [ -z "$image_channel" ] || [ "$image_channel" = "UNKNOWN" ]; then
    echo "Image build channel is unknown, keeping existing update channel"
    return
  fi

  image_id="${image_channel}|${image_build_date}"
  previous_image_id="$(cat "$image_state_file" 2>/dev/null || true)"

  current_channel="$(cat "$hawkbit_channel_file" 2>/dev/null || echo NONE)"
  #log image not changed
  
  [ "$previous_image_id" = "$image_id" ] && return;

  # From that reset on a machine on a factory image follows stable. The reset
  # also wipes the state file, so without this the next boot would take the
  # image for a new one and undo the channel the backend just set.
  if [ "$image_channel" = "factory" ] && [ -e "$left_line_file" ]; then
    image_channel="stable"
  fi

  echo "image id has changed: ${previous_image_id} -> ${image_id}"

  if [ "$current_channel" != "$image_channel" ]; then
    echo "Detected that new image comes from different Hawkbit channel"
    echo "${current_channel} (current) -> ${image_channel} (image)"
    echo "updating Hawkbit channel"
    echo "$image_channel" > "$hawkbit_channel_file"
  fi

  # Record the image even when the channel already matched it. Leaving the
  # state file unwritten makes every later run re-detect this same image as
  # new, so the first channel the user picks is reverted the next time this
  # script runs -- which is immediately, because changing the channel
  # restarts rauc-hawkbit-updater.
  mkdir -p "$(dirname "$image_state_file")"
  echo "$image_id" > "$image_state_file"

}

if grep -q "root=/dev/mmcblk1" /proc/cmdline; then
  export boot_mode="sdcard";
  boot_partition="sdcard"  #get boot partition
else
  export boot_mode="emmc";
  boot_partition=$(rauc status --output-format=json-pretty | grep -oP '"booted" : "\K[^"]*' || echo UNKNOWN)  #get boot partition
fi;

echo "Boot mode is ${boot_mode}"
build_date=$(cat /opt/ROOTFS_BUILD_DATE || echo UNKNOWN)                                          #get booted image build date
build_channel=$(cat /opt/image-build-channel || echo UNKNOWN)

sync_update_channel_to_image "$build_channel" "$build_date"

export update_channel=$(cat /etc/hawkbit/channel)
echo "Update Channel is ${update_channel}"

get_inactive_device(){
  eval "$(rauc status --output-format=shell)"
  for i in $RAUC_SLOTS; do
    eval "state=\$RAUC_SLOT_STATE_$i class=\$RAUC_SLOT_CLASS_$i device=\$RAUC_SLOT_DEVICE_$i"
    [ "$state" = inactive ] && [ "$class" = rootfs ] && echo "$device"
  done
}

get_backup_sw_version(){
  inactive_device="$(get_inactive_device)"
  if [ -z "$inactive_device" ]; then echo "unknown"; return; fi
  dir=$(mktemp -d)
  if ! mount -o loop "$inactive_device" "$dir"; then
    rm -rf "$dir"
    echo "unknown"
    return
  fi
  if [ ! -f "$dir/opt/image-build-version" ]; then
    umount "$dir" && rm -rf "$dir"
    echo "unknown"
    return
  fi
  backup_version="$(cat "$dir/opt/image-build-version" || echo "unknown")"
  umount "$dir" && rm -rf "$dir"
  echo "$backup_version"
}

get_installed_sw_version(){
  if [ ! -f "/opt/image-build-version" ]; then
    echo "unknown"
    return
  fi
  installed_version="$(cat /opt/image-build-version)"
  echo "$installed_version"
}

CONFIG_TMP=$(create_hawkbit_config_work_file "$CONFIG_FILE" "$CONFIG_TEMPLATE") || exit 1

serial="UNSET"

if [ ! -z "$(which met-config)" ]; then
  serial=$(met-config get .system.serial)
fi

installed_version=$(get_installed_sw_version)
backup_version=$(get_backup_sw_version)
memory=$(cat /proc/meminfo | grep MemTotal | grep "[0-9]* [a-zA-Z]B" -o)
som=$(get_somrev)

uboot_disk_rev=$(get_uboot_rev /dev/mmcblk2p1)
uboot_boot0_rev=$(get_uboot_rev /dev/mmcblk2boot0)
uboot_boot1_rev=$(get_uboot_rev /dev/mmcblk2boot1)
uboot_active="/dev/mmcblk2$(get_mmc_boot_config)"
if [ $? -ne 0 ]; then
  uboot_active_ref="ERROR"
else
  uboot_active_ref=$(get_uboot_rev ${uboot_active})
fi
echo "U-Boot booted from ${uboot_active} with version ${uboot_active_ref}"

identifier=$(hostname)

# The backend will at some point add the serial, so we ensure forward compat here
if [[ "$identifier" != *"$serial"* ]]; then
  identifier="${identifier}-${serial}"
fi

device_uuid=$(resolve_hawkbit_device_uuid)
render_hawkbit_device_identity "$CONFIG_TMP" "$identifier" "$device_uuid"
sed -i "s/__BOOT_MODE__/${boot_mode}/" "$CONFIG_TMP"
sed -i "s/__SERIAL__/${serial}/" "$CONFIG_TMP"
sed -i "s/__BOOTED__/${boot_partition}/" "$CONFIG_TMP"
sed -i "s/__BUILD_DATE__/${build_date}/" "$CONFIG_TMP"
sed -i "s/__BUILD_CHANNEL__/${build_channel}/" "$CONFIG_TMP"
sed -i "s/__SOM__/${som}/" "$CONFIG_TMP"
sed -i "s/__MEMORY__/${memory}/" "$CONFIG_TMP"
sed -i "s/__INSTALLED_VERSION__/${installed_version}/" "$CONFIG_TMP"
sed -i "s/__BACKUP_VERSION__/${backup_version}/" "$CONFIG_TMP"
sed -i "s/__UBOOT_DISK_REV__/${uboot_disk_rev}/" "$CONFIG_TMP"
sed -i "s/__UBOOT_BOOT0_REV__/${uboot_boot0_rev}/" "$CONFIG_TMP"
sed -i "s/__UBOOT_BOOT1_REV__/${uboot_boot1_rev}/" "$CONFIG_TMP"
sed -i "s|__UBOOT_ACTIVE__|${uboot_active}|" "$CONFIG_TMP"
sed -i "s/__UBOOT_ACTIVE_REV__/${uboot_active_ref}/" "$CONFIG_TMP"

if ! publish_hawkbit_config "$CONFIG_TMP" "$CONFIG_FILE"; then
  exit 1
fi
CONFIG_TMP=""

write_attribute_cache
