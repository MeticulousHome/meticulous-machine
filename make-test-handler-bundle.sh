#!/usr/bin/env bash
# Builds the two handler test bundles of the app bundle bench checks:
#
#   rauc_meticulous_handlertest_ok_<version>.raucb    handler exits 0
#   rauc_meticulous_handlertest_fail_<version>.raucb  handler exits 42
#
# Both are signed verity bundles like the EMMC one (make-ota.sh), but their
# manifest names a full custom handler and no slot image: RAUC verifies and
# mounts the bundle, runs bench/handler-test/handler.sh from it and writes no
# slot. The handler only writes a marker file, so installing one of these on a
# machine changes nothing else. See bench/README.md.
#
# usage: make-test-handler-bundle.sh --cert <cert> --key <key> [--version <v>] [--out <dir>]
#        make-test-handler-bundle.sh --content-only <dir> [--version <v>]
#
# --content-only writes the two bundle folders (manifest and handler) and stops
# before "rauc bundle". It needs neither rauc nor the signing key; the tests
# use it.

set -eo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

# The same values as RAUC_CONFIG_DIR and RAUC_CERT in config.sh, which is not
# sourced here because it insists on bash 5 and this also runs in the tests.
readonly KEYRING="rauc-config/beta.rsa4096.cert.pem"
readonly HANDLER="bench/handler-test/handler.sh"
readonly VARIANTS="ok fail"

cert=""
key=""
version=""
out="."
content_only=""

while [[ $# -gt 0 ]]; do
    case $1 in
    --cert)
        shift
        cert="$1"
        ;;
    --key)
        shift
        key="$1"
        ;;
    --version)
        shift
        version="$1"
        ;;
    --out)
        shift
        out="$1"
        ;;
    --content-only)
        shift
        content_only="$1"
        ;;
    *)
        echo "Invalid argument: $1"
        exit 1
        ;;
    esac
    shift
done

if [[ -z $version ]]; then
    version=$(date -u +'%Y-%m-%dT%H_%M_%S')
fi

# The version ends up in a file name and, unquoted, in the handler's argument
# list, which RAUC splits like a shell would.
if [[ ! $version =~ ^[A-Za-z0-9._+-]+$ ]]; then
    echo "Version may only contain letters, digits and . _ + - : $version"
    exit 1
fi

# The manifest of one variant. No [image.*] and no [hooks] section on purpose:
# with a [handler] RAUC runs neither its own slot update nor any hook.
function write_manifest() {
    local variant="$1"

    echo "\
[update]
compatible=rauc-meticulous-update
version=${version}
description=handler test (${variant})

[bundle]
format=verity

[handler]
filename=handler.sh
args=${variant} ${version}"
}

function write_content() {
    local variant="$1"
    local folder="$2"

    rm -rf "$folder"
    mkdir -p "$folder"
    # The squashfs keeps the mode, and RAUC executes the handler from the mount.
    install -m 0755 "$HANDLER" "$folder/handler.sh"
    write_manifest "$variant" >"$folder/manifest.raucm"
    # rauc refuses a verity bundle whose squashfs is not larger than one 4096
    # byte block, and a handler alone compresses below that. Random bytes do
    # not compress.
    head -c 16384 /dev/urandom >"$folder/padding.bin"
}

if [[ -n $content_only ]]; then
    for variant in $VARIANTS; do
        write_content "$variant" "$content_only/$variant"
    done
    exit 0
fi

if [[ -z $cert || -z $key ]]; then
    echo "Both --cert and --key must be passed"
    exit 1
fi

if [[ ! -f $cert ]]; then
    echo "Certificate file does not exist: $cert"
    exit 1
fi

if [[ ! -f $key ]]; then
    echo "Key file does not exist: $key"
    exit 1
fi

build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT
mkdir -p "$out"

for variant in $VARIANTS; do
    bundle="$out/rauc_meticulous_handlertest_${variant}_${version}.raucb"

    write_content "$variant" "$build_dir/$variant"
    echo "Manifest of the $variant bundle:"
    cat "$build_dir/$variant/manifest.raucm"
    echo

    # rauc refuses to overwrite a bundle.
    rm -f "$bundle"
    # --keyring makes rauc check the new signature against the certificate the
    # machines trust.
    rauc --cert "$cert" --key "$key" --keyring "$KEYRING" bundle "$build_dir/$variant" "$bundle"
    echo "Built $bundle"
done
