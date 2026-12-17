#!/usr/bin/env bash
#
# Package the build output of an app that has no packaging of its own as a .deb.
#
#   package-app-deb.sh version --component <c> [--src <checkout>] [--input <build output>]
#   package-app-deb.sh build   --component <c> [--src <checkout>] --input <build output>
#                              --out <dir> [--version <version>]
#
#   component       package                    installs
#   web             meticulous-web-ui          /opt/meticulous-web-app/      (--input: the built site)
#   plotter         meticulous-plotter-ui      /opt/meticulous-plotter-ui/   (--input: the built site)
#   crash-reporter  meticulous-crash-reporter  /opt/meticulous-crash-reporter, one file
#                                                                            (--input: the arm64 binary)
#   firmware        meticulous-firmware        /opt/meticulous-firmware/esp32-s3/
#                                              (--input: the folder that holds esp32-s3/)
#
# These are the paths, owner (root:root) and modes make-rootfs.sh has always
# given the same files, so the package changes nothing for nginx, the crash
# reporter's unit or the backend. The packages have no maintainer scripts:
# installing one is unpacking it, over an older or a newer version alike.
#
# Versions
#   web, plotter, crash-reporter: <base>+g<sha8>[.dirty]. <base> is the version
#     in the checkout's package.json or Cargo.toml, <sha8> the first 8
#     characters of its commit, ".dirty" is added when tracked files differ from
#     that commit. Only `git rev-parse` is used: the checkouts are shallow and
#     their only tags are the image tags. A base below 1.0.0 is the placeholder
#     of a checkout from before the apps were versioned and gives no version.
#     `version` is meant to run before the build, which may rewrite tracked
#     files (package-lock.json, Cargo.lock); `build` takes the result back with
#     --version.
#   firmware: the version stamped into firmware.bin, verbatim. It is what the
#     ESP32 reports and what the backend compares to decide on flashing, and
#     <x.y.z>-<commits>-g<sha> is a Debian version as it stands (upstream
#     <x.y.z>-<commits>, revision g<sha>). Anything else (-dirty, the 0.0.0 of
#     a failed git describe, a bare hash) gives no version.
#
# `build` prints the path of the .deb as the last line of its stdout.
#
# The package records what an image shipped. The backend replaces the files
# under /opt/meticulous-firmware when a firmware is uploaded to it, and dpkg
# keeps naming the version the image came with.
#
# Exit status: 0 done; 3 this checkout or build cannot be given a version, so
# there is no package to build (the caller keeps installing the plain files);
# 4 this host can run dpkg-deb neither natively nor in a container; anything
# else is an error, a firmware.bin that is not an ESP32 image included.
#
# dpkg-deb runs here when it is installed, otherwise in a container
# (APP_DEB_DOCKER_IMAGE, debian:bookworm by default), as on macOS.
#
set -euo pipefail
# A failure inside $(...) must stop the script too.
shopt -s inherit_errexit

readonly NO_VERSION=3
readonly NO_PACKAGER=4
readonly MAINTAINER="Meticulous Home <info@meticuloushome.com>"
readonly DOCKER_IMAGE="${APP_DEB_DOCKER_IMAGE:-debian:bookworm}"

readonly SEMVER_APP_VERSION='^[0-9]+\.[0-9]+\.[0-9]+\+g[0-9a-f]{8}(\.dirty)?$'
# The same shape e2e/image/check_image.py asks of firmware.bin.
readonly FIRMWARE_VERSION='^[0-9]+\.[0-9]+\.[0-9]+-[0-9]+-g[0-9a-f]{7,}$'
readonly FIRMWARE_FILES=(boot_app0.bin bootloader.bin partitions.bin firmware.bin)

function log() {
    echo "package-app-deb: $*" >&2
}

function die() {
    log "error: $*"
    exit 1
}

function no_version() {
    log "no version: $*"
    exit ${NO_VERSION}
}

function usage() {
    sed -n '5,7p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    exit 1
}

function configure_component() {
    case "$1" in
    web)
        package="meticulous-web-ui"
        architecture="all"
        install_path="opt/meticulous-web-app"
        manifest="package.json"
        summary="Meticulous Espresso Machine Web App"
        description=" Web app of the Meticulous espresso machine, served by the machine's nginx
 from /opt/meticulous-web-app."
        ;;
    plotter)
        package="meticulous-plotter-ui"
        architecture="all"
        install_path="opt/meticulous-plotter-ui"
        manifest="package.json"
        summary="Meticulous Espresso Machine Plotter UI"
        description=" Profile and shot plotter of the Meticulous espresso machine, served by the
 machine's nginx from /opt/meticulous-plotter-ui."
        ;;
    crash-reporter)
        package="meticulous-crash-reporter"
        architecture="arm64"
        install_path="opt/meticulous-crash-reporter"
        manifest="Cargo.toml"
        summary="Meticulous Espresso Machine Crash Reporter"
        description=" Reports a failed systemd unit of the Meticulous espresso machine to Sentry.
 Run by crash-reporter@.service, which the machine image provides."
        ;;
    firmware)
        package="meticulous-firmware"
        architecture="all"
        install_path="opt/meticulous-firmware"
        manifest=""
        summary="Meticulous Espresso Machine ESP32 Firmware"
        description=" Firmware images for the ESP32-S3 of the Meticulous espresso machine. The
 backend flashes them from /opt/meticulous-firmware when the ESP32 reports
 another version."
        ;;
    *)
        die "unknown component '$1' (web, plotter, crash-reporter, firmware)"
        ;;
    esac
}

# The version field of the app's own manifest.
function base_version() {
    local file="${src}/${manifest}"
    [ -f "${file}" ] || no_version "${file} does not exist"
    case "${manifest}" in
    package.json)
        python3 -c '
import json, sys
version = json.load(open(sys.argv[1], encoding="utf-8")).get("version", "")
print(version if isinstance(version, str) else "")' "${file}"
        ;;
    Cargo.toml)
        awk '
            /^[[:space:]]*\[/ { in_package = ($0 ~ /^[[:space:]]*\[package\][[:space:]]*(#.*)?$/) }
            in_package && /^[[:space:]]*version[[:space:]]*=/ {
                # A basic or a literal TOML string.
                if (match($0, /"[^"]*"|\047[^\047]*\047/)) { print substr($0, RSTART + 1, RLENGTH - 2) }
                exit
            }' "${file}"
        ;;
    esac
}

function semver_app_version() {
    [ -n "${src}" ] || die "--src is required for ${component}"
    [ -d "${src}" ] || die "checkout ${src} does not exist"

    local base major
    base=$(base_version)
    if ! [[ "${base}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
        no_version "${src}/${manifest} has version '${base}', not <major>.<minor>.<patch>"
    fi
    major="${BASH_REMATCH[1]}"
    if [ "${major}" -lt 1 ]; then
        no_version "${src}/${manifest} has version '${base}', a placeholder from before the app was versioned"
    fi

    # components/ is ignored by this repository: without a repository of its
    # own, git would answer for meticulous-machine instead of the app.
    local toplevel
    toplevel=$(git -C "${src}" rev-parse --show-toplevel 2>/dev/null) || toplevel=""
    if [ -z "${toplevel}" ] || [ "$(cd "${toplevel}" && pwd -P)" != "$(cd "${src}" && pwd -P)" ]; then
        no_version "${src} is not a git checkout of its own"
    fi

    local sha8
    sha8=$(git -C "${src}" rev-parse HEAD | cut -c1-8)
    [[ "${sha8}" =~ ^[0-9a-f]{8}$ ]] || die "cannot read the commit of ${src}"

    # Tracked files only: update-sources.sh leaves an untracked
    # repository-info.txt in every checkout.
    local dirty="" status=0
    git -C "${src}" diff --quiet HEAD || status=$?
    case ${status} in
    0) ;;
    1) dirty=".dirty" ;;
    *) die "git diff failed in ${src}" ;;
    esac

    echo "${base}+g${sha8}${dirty}"
}

# The version in the app descriptor of firmware.bin, found the way the backend
# finds it (esp_tool.rs): the first 256 bytes of the last DROM segment.
# Exit status 3 for a sound image without one; a file that is not an image at
# all is an error, never a reason to ship it unpackaged.
function firmware_bin_version() {
    python3 - "$1" <<'EOF'
import struct
import sys

APP_DESC_MAGIC = 0xABCD5432


def no_descriptor(why):
    print(why, file=sys.stderr)
    sys.exit(3)


data = open(sys.argv[1], "rb").read()
if len(data) < 24 or data[0] != 0xE9:
    sys.exit("not an ESP32 application image")
offset, descriptor = 24, None
for _ in range(data[1]):
    if offset + 8 > len(data):
        sys.exit("truncated segment table")
    address, size = struct.unpack_from("<II", data, offset)
    offset += 8
    if 0x3C000000 <= address < 0x3D000000:
        descriptor = data[offset:offset + min(size, 256)]
    offset += size
    if offset > len(data):
        sys.exit("truncated segment")
if descriptor is None or len(descriptor) < 256:
    no_descriptor("no app descriptor")
if struct.unpack_from("<I", descriptor)[0] != APP_DESC_MAGIC:
    no_descriptor("no app descriptor magic")
try:
    print(descriptor[16:48].split(b"\0", 1)[0].decode("ascii"))
except UnicodeDecodeError:
    no_descriptor("app descriptor version is not ASCII")
EOF
}

function firmware_version() {
    [ -n "${input}" ] || die "--input is required for firmware"
    local image="${input}/esp32-s3/firmware.bin"
    [ -f "${image}" ] || die "${image} does not exist"

    local version status=0
    version=$(firmware_bin_version "${image}") || status=$?
    case ${status} in
    0) ;;
    3) no_version "${image} has no app descriptor" ;;
    *) die "${image} is not a readable ESP32 application image" ;;
    esac
    if ! [[ "${version}" =~ ${FIRMWARE_VERSION} ]]; then
        no_version "${image} is stamped '${version}', not <x.y.z>-<commits>-g<sha>"
    fi

    if [ -n "${src}" ] && [ -d "${src}/.git" ]; then
        local head
        head=$(git -C "${src}" rev-parse HEAD 2>/dev/null) || head=""
        if [ -n "${head}" ] && [[ "${head}" != "${version##*-g}"* ]]; then
            log "warning: firmware.bin is stamped ${version}, but ${src} is at ${head}"
        fi
    fi

    echo "${version}"
}

function resolve_version() {
    if [ "${component}" == "firmware" ]; then
        firmware_version
    else
        semver_app_version
    fi
}

function check_version() {
    local pattern="${SEMVER_APP_VERSION}"
    if [ "${component}" == "firmware" ]; then
        pattern="${FIRMWARE_VERSION}"
    fi
    [[ "$1" =~ ${pattern} ]] || die "'$1' is not a version of ${package}"
}

function stage_site() {
    [ -d "${input}" ] || die "build output ${input} does not exist"
    [ -f "${input}/index.html" ] || die "${input} has no index.html"
    mkdir -p "${stage}/${install_path}"
    cp -R "${input}/." "${stage}/${install_path}/"
}

function stage_crash_reporter() {
    [ -f "${input}" ] || die "binary ${input} does not exist"
    # ELF, 64-bit, AArch64: the package says arm64 whatever it is given.
    local header
    header=$(od -An -tx1 -N20 "${input}" | tr -d ' \n')
    if [ "${header:0:10}" != "7f454c4602" ] || [ "${header:36:4}" != "b700" ]; then
        die "${input} is not an arm64 ELF binary"
    fi
    mkdir -p "${stage}/opt"
    cp "${input}" "${stage}/${install_path}"
}

function stage_firmware() {
    local file
    mkdir -p "${stage}/${install_path}/esp32-s3"
    for file in "${FIRMWARE_FILES[@]}"; do
        [ -f "${input}/esp32-s3/${file}" ] || die "${input}/esp32-s3/${file} does not exist"
        cp "${input}/esp32-s3/${file}" "${stage}/${install_path}/esp32-s3/"
    done
}

function write_control() {
    mkdir -p "${stage}/DEBIAN"
    # dpkg-deb refuses a control folder made under a strict umask.
    chmod 0755 "${stage}/DEBIAN"
    {
        echo "Package: ${package}"
        echo "Version: ${version}"
        echo "Architecture: ${architecture}"
        echo "Maintainer: ${MAINTAINER}"
        echo "Description: ${summary}"
        echo "${description}"
        if [ "${component}" == "crash-reporter" ]; then
            # What the binary links to: libc.so.6, up to GLIBC_2.34, and libgcc_s.so.1.
            echo "Depends: libc6 (>= 2.34), libgcc-s1"
        fi
        echo "Section: misc"
        echo "Priority: optional"
    } >"${stage}/DEBIAN/control"
    chmod 0644 "${stage}/DEBIAN/control"
}

# Run dpkg-deb on the staged tree, here or in a container. xz, not the
# builder's default: Ubuntu's is zstd.
function run_dpkg_deb() {
    local deb_name=$1
    # $1 staged tree, $2 .deb to write, $3 version
    # shellcheck disable=SC2016
    local script='set -e
dpkg --validate-version "$3"
dpkg-deb -Zxz --root-owner-group --build "$1" "$2" >&2
test "$(dpkg-deb -f "$2" Version)" = "$3"'

    if command -v dpkg-deb >/dev/null 2>&1; then
        sh -c "${script}" sh "${stage}" "${out}/${deb_name}" "${version}"
    elif docker info >/dev/null 2>&1; then
        log "dpkg-deb is not installed, running it in ${DOCKER_IMAGE}"
        docker run --rm --user "$(id -u):$(id -g)" \
            -v "${stage}:/stage:ro" -v "${out}:/out" \
            "${DOCKER_IMAGE}" sh -c "${script}" sh /stage "/out/${deb_name}" "${version}"
    else
        log "error: dpkg-deb is not installed and there is no running docker to run it in"
        exit ${NO_PACKAGER}
    fi
}

function build() {
    [ -n "${input}" ] || die "--input is required"
    [ -n "${out}" ] || die "--out is required"
    [ -e "${input}" ] || die "build output ${input} does not exist"

    if [ -z "${version}" ]; then
        version=$(resolve_version)
    fi
    check_version "${version}"

    mkdir -p "${out}"
    out=$(cd "${out}" && pwd)
    # make-rootfs.sh installs the newest package it finds here.
    rm -f "${out}/${package}"_*.deb

    # Staged next to the output: a container can mount what it can write to.
    stage=$(mktemp -d "${out}/.stage.XXXXXX")
    trap 'rm -rf "${stage}"' EXIT
    chmod 0755 "${stage}"

    case "${component}" in
    web | plotter) stage_site ;;
    crash-reporter) stage_crash_reporter ;;
    firmware) stage_firmware ;;
    esac
    # The modes a root `cp -r` of a downloaded build artifact gives.
    find "${stage}" -type d -exec chmod 0755 {} +
    find "${stage}" -type f -exec chmod 0644 {} +
    if [ "${component}" == "crash-reporter" ]; then
        # ...followed by make-rootfs.sh's chmod u+x.
        chmod 0744 "${stage}/${install_path}"
    fi
    write_control

    local deb_name="${package}_${version}_${architecture}.deb"
    run_dpkg_deb "${deb_name}"
    [ -s "${out}/${deb_name}" ] || die "${out}/${deb_name} was not written"

    log "built ${deb_name}"
    echo "${out}/${deb_name}"
}

command="${1:-}"
[ -n "${command}" ] || usage
shift

component="" src="" input="" out="" version="" stage=""
while [ $# -gt 0 ]; do
    case "$1" in
    --component | --src | --input | --out | --version)
        [ $# -ge 2 ] || die "$1 needs a value"
        option="${1#--}"
        printf -v "${option}" '%s' "$2"
        shift 2
        ;;
    *)
        log "unknown option '$1'"
        usage
        ;;
    esac
done

[ -n "${component}" ] || usage
configure_component "${component}"

case "${command}" in
version) resolve_version ;;
build) build ;;
*) usage ;;
esac
