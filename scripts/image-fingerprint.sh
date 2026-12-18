#!/usr/bin/env bash
#
# Print a fingerprint of everything that goes into an image build. Two builds
# with the same fingerprint would produce the same image, so the scheduled
# nightly build uses it to stop early when nothing has changed since the last
# published image.
#
#   scripts/image-fingerprint.sh <image> [<listing>]
#
# With <listing>, what the fingerprint is made of is also written to that file:
# plan-release.py reads the commits from it.
#
# The fingerprint covers:
#
#   - this repository's checked-out commit: make-rootfs.sh, system-services/,
#     rauc-config/, misc/, scripts/ and the workflows themselves all live here
#     and none of them is covered by a component cache;
#   - every repository declared in config.sh (overlaid by
#     images/<image>.versions.sh) that goes into the image: its URL, branch and
#     the commit update-sources.sh would check out. Nothing is listed here; the
#     set comes from config.sh so that it stays the only place to maintain.
#     Only the repositories that `update-sources.sh --all --firmware --plotter`
#     does not fetch (NOT_IN_IMAGE below) are left out.
#
# Commits are resolved on the remote with `git ls-remote`, so no sources need
# to be checked out. Fetching linux-fika alone takes minutes even shallow.
#
# If a commit cannot be resolved, the fingerprint is made unique so that the
# caller never skips a build on incomplete information.
#
set -euo pipefail

# Declared in config.sh but not fetched by `update-sources.sh --all`, so not
# part of the image.
NOT_IN_IMAGE=" DASH MOBILE "

image="${1:-}"
listing="${2:-/dev/null}"
if [[ -z "${image}" ]]; then
    echo "Usage: $0 <image> [<listing>]" >&2
    exit 1
fi
# The script changes into the repository below.
[[ "${listing}" == /* ]] || listing="${PWD}/${listing}"

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/image-config.sh
source scripts/image-config.sh
load_image_config "${image}"

{
    echo "image=${image}"
    echo "machine=$(git rev-parse HEAD)"

    for name in $(image_repo_names); do
        if [[ "${NOT_IN_IMAGE}" == *" ${name} "* ]]; then
            echo "repo=${name} is declared in config.sh but not part of this image." >&2
            continue
        fi
        if ! rev="$(repo_remote_rev "${name}")"; then
            echo "::warning::Could not resolve ${name} ($(repo_var "${name}" GIT) $(repo_var "${name}" REV) on $(repo_var "${name}" BRANCH)); the image fingerprint will not match any previous build." >&2
            rev="unresolved-${GITHUB_RUN_ID:-$$}-$(date +%s)"
        fi
        echo "repo=${name} url=$(repo_var "${name}" GIT) branch=$(repo_var "${name}" BRANCH) rev=${rev}"
    done
} | tee /dev/stderr "${listing}" | sha256sum | awk '{print $1}'
