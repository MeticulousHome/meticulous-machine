#!/usr/bin/env bash
# Turn a built rootfs into the pause image: the Dial shows only the pause
# screen, the backend never starts (so the machine cannot heat or brew), the
# network, watcher and hawkBit updater stay up so the pause can be lifted
# remotely, and USB updates are ignored. Called by make-rootfs.sh when the
# image build channel is "pause". See pause/README.md.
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

if [ ! -x "${ROOTFS}/usr/bin/meticulous-dial-qt-launch" ]; then
    echo "The pause screen needs the Qt Dial (meticulous-dial-qt-launch), not found in ${ROOTFS}"
    exit 1
fi

echo "Installing pause files"
cp -Rv "${PAUSE_DIR}"/overlay/* "${ROOTFS}/"

# The smoke report would publish every boot as failed and report a Dial boot
# failure to Sentry; meticulous-hawkbit-attributes keeps publishing attributes.
echo "Masking backend, nightly restart, smoke report and USB updater"
for unit in meticulous-backend.service meticulous-restart.service meticulous-restart.timer \
    meticulous-smoke-report.service usb-rauc-install.service; do
    rm -fv "${ROOTFS}/etc/systemd/system/multi-user.target.wants/${unit}"
    ln -sfv /dev/null "${ROOTFS}/etc/systemd/system/${unit}"
done

echo "Removing the USB update trigger"
rm -fv "${ROOTFS}/etc/udev/rules.d/media_updater.rules"

echo "Pause overlay applied"
