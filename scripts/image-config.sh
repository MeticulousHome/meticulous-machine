#!/usr/bin/env bash
#
# Shared helpers for scripts that need to know which repositories feed an
# image. There is deliberately no list of repositories here: config.sh (and
# the images/<image>.versions.sh overlay) is the single place that declares a
# component repository as a <NAME>_SRC_DIR / <NAME>_GIT / <NAME>_BRANCH /
# <NAME>_REV set, and update-sources.sh checks out exactly those. These helpers
# read that same declaration back, so adding or re-pointing a repository in
# config.sh is all it takes for caching and fingerprinting to follow.
#
# Source this file from the repository root.

# Load config.sh plus the image overlay, the same way update-sources.sh does.
# Output from the config files goes to stderr so callers can print results on
# stdout.
load_image_config() {
    local image="${1:-}"

    # shellcheck disable=SC1091
    source config.sh >&2

    if [[ -n "${image}" && "${image}" != "nightly" ]]; then
        local versions_file="images/${image}.versions.sh"
        if [[ ! -f "${versions_file}" ]]; then
            echo "Versions file ${versions_file} does not exist." >&2
            return 1
        fi
        # shellcheck disable=SC1090
        source "${versions_file}" >&2
    fi
}

# Print the NAME of every repository declared in the loaded config, i.e. every
# NAME that has both NAME_GIT and NAME_SRC_DIR set.
image_repo_names() {
    local var name
    for var in $(compgen -A variable | grep -E '^[A-Z0-9_]+_GIT$' | sort); do
        name="${var%_GIT}"
        if [[ -n "$(repo_var "${name}" SRC_DIR)" ]]; then
            echo "${name}"
        fi
    done
}

# repo_var NAME FIELD -> value of NAME_FIELD, empty when unset.
repo_var() {
    local var="${1}_${2}"
    echo "${!var:-}"
}

# repo_head NAME -> commit currently checked out in NAME_SRC_DIR.
repo_head() {
    git -C "$(repo_var "$1" SRC_DIR)" rev-parse HEAD
}

# repo_remote_rev NAME -> commit update-sources.sh would check out for NAME,
# resolved on the remote without fetching anything. Mirrors get_git_src(): a
# full commit id in NAME_REV is used as is, otherwise NAME_REV (or NAME_BRANCH
# when NAME_REV is empty or HEAD) is looked up as a branch, then as a tag.
# Fails when the ref cannot be resolved.
repo_remote_rev() {
    local url ref refs rev wanted
    url="$(repo_var "$1" GIT)"
    ref="$(repo_var "$1" REV)"
    if [[ "${ref}" =~ ^[0-9a-f]{40}$ ]]; then
        echo "${ref}"
        return 0
    fi
    if [[ -z "${ref}" || "${ref}" == "HEAD" ]]; then
        ref="$(repo_var "$1" BRANCH)"
    fi

    # actions/checkout leaves the run's own token in this repository's config,
    # and git sends it in place of the one the URL carries. That token sees no
    # other private repository, so it is cleared. A failure is tried again, as
    # it is often the network.
    local attempt
    for attempt in 1 2 3; do
        if refs="$(git -c "http.https://github.com/.extraheader=" ls-remote "${url}" \
            "refs/heads/${ref}" "refs/tags/${ref}" "refs/tags/${ref}^{}")"; then
            break
        fi
        [[ "${attempt}" -lt 3 ]] || return 1
        sleep 5
    done
    # Prefer the branch, then the commit an annotated tag points to, then the tag.
    for wanted in "refs/heads/${ref}" "refs/tags/${ref}^{}" "refs/tags/${ref}"; do
        rev="$(awk -v r="${wanted}" '$2 == r { print $1 }' <<<"${refs}")"
        if [[ -n "${rev}" ]]; then
            echo "${rev}"
            return 0
        fi
    done
    return 1
}
