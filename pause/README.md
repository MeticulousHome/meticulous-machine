# Pause image

A stable image that puts one machine on hold, for example while a refund or a
return is being resolved. It is built from this branch, which sits on
`stable`, with the stable component pins, and is delivered only to that
machine through a direct hawkBit assignment.

## What the machine does

- Shows `pause-screen.png` full screen: an apology, a request to contact
  `support@meticuloushome.com`, and a reference. The Qt Dial runs as usual but
  with `--qml-dir /usr/share/meticulous-pause/qml`, a `main.qml` that only
  shows the picture turned by `Native.rotation`, like the Dial's own canvas.
- Never starts the backend. With no host commands the ESP32 only runs its boot
  purge (the piston going down once) and then idles with the heater and motor
  off, so the machine cannot heat or brew, and the knob does nothing.
- Keeps NetworkManager (Wi-Fi lives in `/meticulous-user/NetworkManager`), the
  watcher, `rauc-hawkbit-updater` and the hourly attribute publishing, so the
  pause can be lifted remotely.
- Reports the hawkBit channel `hold`, so no channel rollout matches it.
- Does not run the boot smoke report, which would publish every boot as failed
  and report a Dial boot failure to Sentry.
- Ignores USB updates (udev trigger removed, `usb-rauc-install` masked).
- Has no local web UI or `/health` route: nginx does not start, because the
  backend's start step creates its log folder.
- Marks its slot good without the backend (`meticulous-rauc.service` is
  replaced). With the stock unit U-Boot would fall back to the other slot after
  three boots.
- Leaves `/meticulous-user` untouched: profiles, history and settings come back
  when the pause is lifted.

## Build

1. Render the screen with the reference support will ask for (the serial is
   fine) and commit it:

   ```bash
   python3 pause/render_screen.py --ref 001622 \
       --font ../meticulous-dial/src/assets/fonts/abc-diatype-regular.otf
   ```

2. Keep the `pause` branch on top of `stable`, so the build scripts match the
   stable components. Run the `Build image` workflow on the `pause` branch (the
   branch name is the image name) and leave `upload_emmc_to_hawkbit`
   unchecked. `make-rootfs.sh` applies `pause/apply-pause.sh` when the build
   channel is `pause`. On this branch the build pushes no tags to the component
   repos and asks meticulous-integration for no image journeys. The bundle is
   the `emmc-bundle.raucb` artifact (`rauc_meticulous_emmc_pause_*.raucb`).

## Deliver to one machine

1. Upload the bundle to hawkBit as its own distribution set. Do not add it to
   any rollout.
2. Tag the target and make sure the rollout filters exclude it.
3. Assign the distribution set directly to the target (for SN 001622:
   `meticulousLusciousMapleLatte-001622`). The install reboots the machine at
   03:00 (`rauc-config/rootfs_hooks.sh`) or on the next power cycle.
4. Assign it a second time once the machine reports the pause image, so both
   slots hold it. Otherwise the rear button that switches boot partition
   (SW-122) boots the previous image. hawkBit may skip a set already
   installed: upload the same bundle again under a second version if so.

## Lift the pause

Assign the current stable distribution set to the target twice, the same way,
and remove the tag.

## Check on a lab machine first

The pause QML can be checked without a machine: chroot into the build's
`meticulous-rootfs.tar.gz` with `qemu-aarch64-static` and run
`/usr/bin/meticulous-dial-qt --qml-dir /usr/share/meticulous-pause/qml` with
`QT_QPA_PLATFORM=xcb` on an Xvfb display. Build `2026M1629-pause` rendered the
screen this way. What still needs a machine:

- The pause screen shows, upright and inside the round display.
- The machine stays on Wi-Fi and polls hawkBit with channel `hold`.
- `rauc status` shows the booted slot marked good after a reboot.
- The machine does not heat, and the knob does nothing.
- A USB stick with a bundle is ignored.
- Assigning stable brings the machine back with its profiles.
