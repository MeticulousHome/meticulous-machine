#!/bin/bash
# Temperature test image: the beta image with the neon v4 firmware, backend
# and Dial branches.
#
# Everything comes from beta.versions.sh; the lines below it are the only
# differences. To swap a component, set its <NAME>_BRANCH and <NAME>_REV here
# (REV="HEAD" follows the branch, a commit sha pins it). The names are the
# ones in beta.versions.sh: FIRMWARE, DIAL, BACKEND, WEB_APP, WATCHER, ...
# Then push and run the "Build image" workflow on the temperature branch.
#
# Earlier builds (2026M1619/1623-temperature) used firmware PR #560,
# feat/neon-temp-v2p3-h55-plus-weight.

source "$(dirname "${BASH_SOURCE[0]}")/beta.versions.sh"

# Firmware: EspressoFirmware PR #561
export FIRMWARE_BRANCH="feat/neon-v4-classic-precise-aggression-eta"
export FIRMWARE_REV="HEAD"

# Backend: meticulous-backend PR #502
export BACKEND_BRANCH="feat/neon-v4-temp-settings-and-eta"
export BACKEND_REV="HEAD"

# Dial: meticulous-dial PR #692. The branch lives on the fork
# cpendas-git/meticulous-dial, and DIAL_GIT is read-only in config.sh, so the
# build fetches the PR's head commit from MeticulousHome/meticulous-dial by sha
# (GitHub keeps it there as refs/pull/692/head). DIAL_BRANCH only names the
# local checkout. To pick up new commits on the PR, update DIAL_REV to the new
# head: git ls-remote https://github.com/MeticulousHome/meticulous-dial refs/pull/692/head
export DIAL_BRANCH="feat/neon-v4-temp-settings-and-eta"
export DIAL_REV="e94a203dc7847e38f1b6982efca8e917a14b9113"
