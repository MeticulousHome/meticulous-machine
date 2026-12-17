#!/usr/bin/env bash
# Turn a built rootfs into the pause image: the machine shows the pause screen
# instead of the Dial, never starts the backend (so it cannot heat or brew),
# keeps the network, watcher and hawkBit updater so the pause can be lifted
# remotely, and ignores USB updates. Called by make-rootfs.sh when the image
# build channel is "pause". See pause/README.md.
set -eo pipefail

ROOTFS="$1"
PAUSE_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -z "${ROOTFS}" ] || [ ! -d "${ROOTFS}/etc/systemd/system" ]; then
    echo "Usage: $0 <rootfs dir>"
    exit 1
fi

if [ ! -f "${PAUSE_DIR}/overlay/usr/share/meticulous-pause/pause-screen.png" ]; then
    echo "Pause screen missing, render it with pause/render_screen.py"
    exit 1
fi

echo "Installing pause files"
cp -Rv "${PAUSE_DIR}"/overlay/* "${ROOTFS}/"

echo "Masking backend, Dial, nightly restart and USB updater"
for unit in meticulous-backend.service meticulous-dial.service \
    meticulous-restart.service meticulous-restart.timer usb-rauc-install.service; do
    rm -fv "${ROOTFS}/etc/systemd/system/multi-user.target.wants/${unit}"
    ln -sfv /dev/null "${ROOTFS}/etc/systemd/system/${unit}"
done

echo "Removing the USB update trigger"
rm -fv "${ROOTFS}/etc/udev/rules.d/media_updater.rules"

echo "Showing the pause screen as the Weston background"
WESTON_INI="${ROOTFS}/etc/xdg/weston/weston.ini"
if ! grep -q '^background-image=' "${WESTON_INI}"; then
    echo "No background-image line in ${WESTON_INI}"
    exit 1
fi
sed -i "${WESTON_INI}" \
    -e 's|^background-image=.*|background-image=/usr/share/meticulous-pause/pause-screen.png|'
grep -E '^background-(image|type)=' "${WESTON_INI}"

echo "Pause overlay applied"
