#!/bin/bash
# Temperature test image: the beta image with a different firmware.
#
# Everything comes from beta.versions.sh; the lines below it are the only
# differences. To swap a component, set its <NAME>_BRANCH and <NAME>_REV here
# (REV="HEAD" follows the branch, a commit sha pins it). The names are the
# ones in beta.versions.sh: FIRMWARE, DIAL, BACKEND, WEB_APP, WATCHER, ...
# Then push and run the "Build image" workflow on the temperature branch.

source "$(dirname "${BASH_SOURCE[0]}")/beta.versions.sh"

# Firmware: EspressoFirmware PR #560 (Brew Temp v2.3 + Weight Neon S1)
export FIRMWARE_BRANCH="feat/neon-temp-v2p3-h55-plus-weight"
export FIRMWARE_REV="HEAD"

# Dial: same as beta. Uncomment to build another branch.
# export DIAL_BRANCH="beta"
# export DIAL_REV="HEAD"
