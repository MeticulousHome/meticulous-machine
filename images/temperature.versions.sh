#!/bin/bash
# Temperature test image: the beta image with the neural-temperature branch of
# the firmware, backend and Dial.
#
# Everything comes from beta.versions.sh; the lines below it are the only
# differences. To swap a component, set its <NAME>_BRANCH and <NAME>_REV here
# (REV="HEAD" follows the branch, a commit sha pins it). The names are the
# ones in beta.versions.sh: FIRMWARE, DIAL, BACKEND, WEB_APP, WATCHER, ...
# Then push and run the "Build image" workflow on the temperature branch.
#
# neural-temperature starts from beta in each repo and is where the
# temperature work gets merged (so far the neon v4 PRs: firmware #561,
# backend #502, Dial #692). It does not follow beta on its own: merge beta
# into it to pick up newer beta commits.

source "$(dirname "${BASH_SOURCE[0]}")/beta.versions.sh"

export FIRMWARE_BRANCH="neural-temperature"
export FIRMWARE_REV="HEAD"

export BACKEND_BRANCH="neural-temperature"
export BACKEND_REV="HEAD"

export DIAL_BRANCH="neural-temperature"
export DIAL_REV="HEAD"
