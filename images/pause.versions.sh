#!/bin/bash
# Pause image: the same components as stable. make-rootfs.sh turns the rootfs
# into the pause image when the build channel is "pause" (pause/README.md).
source "$(dirname "${BASH_SOURCE[0]}")/stable.versions.sh"
