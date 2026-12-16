#!/usr/bin/env bash
# Builds the bundle of one app release:
#
#   rauc_meticulous_app_<release>.raucb
#
# A signed verity bundle like the EMMC one (make-ota.sh), but its manifest
# names a full custom handler and no slot image: RAUC verifies and mounts the
# bundle and runs the installer it carries, which stages the release. No slot
# is written. The bundle holds
#
#   installer             scripts/meticulous-app-update of this checkout
#   app-lock.json         the lock of the release: every app with its pin
#   <package>_<version>_<architecture>.deb    the packages given with --deb
#
# all at the top: RAUC refuses a bundle whose content has a folder.
#
# The lock is the platform image's lock with the pins of the given packages
# replaced (generate-app-lock.py app-release). An app without a --deb keeps the
# platform's pin; the machine has that package already. A release only installs
# on the platform whose lock it was made from.
#
# usage: make-app-bundle.sh --release <version> --base-lock <app-lock.json of the platform image>
#                           [--deb <file>]... [--db-revision <rev>]
#                           --cert <cert> --key <key> [--out <dir>]
#        make-app-bundle.sh --release <version> --base-lock <file> [--deb <file>]...
#                           [--db-revision <rev>] --content-only <dir>
#
# --content-only writes the bundle folder (manifest, installer, lock and
# packages) and stops before "rauc bundle". It needs neither rauc nor the
# signing key; the tests use it.

set -eo pipefail

# The same value as RAUC_CONFIG_DIR and RAUC_CERT in config.sh, which is not
# sourced here because it insists on bash 5 and this also runs in the tests.
readonly KEYRING="rauc-config/beta.rsa4096.cert.pem"
readonly INSTALLER="scripts/meticulous-app-update"
# RAUC executes the handler from the mounted bundle, so this line decides what
# runs it on the machine.
readonly INSTALLER_SHEBANG="#!/usr/bin/python3 -I"

function die() {
    echo "ERROR: $*" >&2
    exit 1
}

# The script changes into its own folder below, so the caller's relative paths
# are fixed first.
function absolute() {
    case $1 in
    /*) echo "$1" ;;
    *) echo "$PWD/$1" ;;
    esac
}

release=""
base_lock=""
db_revision=""
cert=""
key=""
out=$(absolute ".")
content_only=""
debs=()

while [[ $# -gt 0 ]]; do
    option="$1"
    case $option in
    --release | --base-lock | --deb | --db-revision | --cert | --key | --out | --content-only)
        [[ $# -ge 2 ]] || die "$option needs a value"
        shift
        ;;
    *)
        die "Invalid argument: $option"
        ;;
    esac
    # An empty path would be read as the caller's folder, which --content-only
    # replaces. Only the revision may be empty: it then counts as not given.
    [[ -n $1 || $option == --db-revision ]] || die "$option needs a value"
    case $option in
    --release) release="$1" ;;
    --base-lock) base_lock=$(absolute "$1") ;;
    --deb) debs+=("$(absolute "$1")") ;;
    --db-revision) db_revision="$1" ;;
    --cert) cert=$(absolute "$1") ;;
    --key) key=$(absolute "$1") ;;
    --out) out=$(absolute "$1") ;;
    --content-only) content_only=$(absolute "$1") ;;
    esac
    shift
done

cd "$(dirname "${BASH_SOURCE[0]}")"

[[ -n $release ]] || die "--release must be passed"
# The release ends up in a file name and in the manifest.
[[ $release =~ ^[A-Za-z0-9._+-]+$ ]] || die "The release may only contain letters, digits and . _ + - : $release"

readonly BUNDLE_NAME="rauc_meticulous_app_${release}.raucb"
# A full image bundle is recognised by this part of its name, and this is not
# one.
case $BUNDLE_NAME in
*_emmc_*) die "$BUNDLE_NAME would be taken for a full image (_emmc_ in its name), choose another release" ;;
esac

[[ -n $base_lock ]] || die "--base-lock must be passed"
[[ -f $base_lock ]] || die "Lock file does not exist: $base_lock"
for deb in "${debs[@]}"; do
    [[ -f $deb ]] || die "Package file does not exist: $deb"
done

[[ -f $INSTALLER ]] || die "$INSTALLER is not in this checkout"
[[ $(head -n 1 "$INSTALLER") == "$INSTALLER_SHEBANG" ]] || die "$INSTALLER does not start with $INSTALLER_SHEBANG"

if [[ -z $content_only ]]; then
    [[ -n $cert && -n $key ]] || die "Both --cert and --key must be passed"
    [[ -f $cert ]] || die "Certificate file does not exist: $cert"
    [[ -f $key ]] || die "Key file does not exist: $key"
elif [[ -e $content_only ]]; then
    # The folder is replaced. Only an empty one or an earlier output is, so a
    # mistyped path cannot cost anything else.
    [[ -d $content_only ]] || die "Not a folder: $content_only"
    [[ -f $content_only/manifest.raucm || -z $(ls -A "$content_only") ]] ||
        die "Not empty and not an earlier bundle folder: $content_only"
fi

build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT

# Answers from the lock of the release:
#   lock_query platform <lock> <release>   the platform version, after checking
#                                          that this is the lock of that release
#   lock_query canonical <lock> <deb>      the name the lock's pin gives the file
function lock_query() {
    python3 - "$@" <<'PYTHON'
import hashlib
import json
import sys

question, lock_path, argument = sys.argv[1:4]
with open(lock_path, encoding="utf-8") as file:
    lock = json.load(file)

if question == "platform":
    release = lock.get("release") or {}
    if lock.get("schema") != 2 or release.get("kind") != "app" or release.get("version") != argument:
        sys.exit(f"ERROR: the lock written for {argument} is not the schema 2 lock of that app release")
    print((lock.get("image") or {}).get("version") or "")
else:
    digest = hashlib.sha256()
    with open(argument, "rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    pins = [entry for entry in lock["apps"].values() if entry and entry.get("sha256") == digest.hexdigest()]
    if len(pins) != 1:
        sys.exit(f"ERROR: the lock does not pin {argument}")
    name = "{package}_{version}_{architecture}.deb".format(**pins[0])
    if "/" in name:
        sys.exit(f"ERROR: {argument}: {name} cannot be a file name")
    print(name)
PYTHON
}

lock="$build_dir/app-lock.json"
lock_arguments=(app-release "--base-lock=$base_lock" "--release=$release" "--output=$lock")
for deb in "${debs[@]}"; do
    lock_arguments+=("--deb=$deb")
done
if [[ -n $db_revision ]]; then
    lock_arguments+=("--db-revision=$db_revision")
fi
python3 generate-app-lock.py "${lock_arguments[@]}"

platform=$(lock_query platform "$lock" "$release")
# A machine only takes the bundle when this equals its image version, and it
# is written into the manifest.
[[ $platform =~ ^[A-Za-z0-9._+-]+$ ]] || die "The base lock names no usable platform version: '$platform'"

# No [image.*] and no [hooks] section on purpose: with a [handler] RAUC runs
# neither its own slot update nor any hook.
function write_manifest() {
    echo "\
[update]
compatible=rauc-meticulous-update
version=${release}
description=Meticulous app release ${release} for platform ${platform}

[bundle]
format=verity

[handler]
filename=installer
args=stage"
}

function write_content() {
    local folder="$1"
    local deb name

    rm -rf "$folder"
    mkdir -p "$folder"
    # The squashfs keeps the mode, and RAUC executes the handler from the mount.
    install -m 0755 "$INSTALLER" "$folder/installer"
    install -m 0644 "$lock" "$folder/app-lock.json"
    for deb in "${debs[@]}"; do
        # The installer looks a package up by the name its pin gives it, not by
        # the name the build gave the file (the Dial's is meticulous-dial.deb).
        name=$(lock_query canonical "$lock" "$deb")
        [[ ! -e $folder/$name ]] || die "$name was given twice"
        install -m 0644 "$deb" "$folder/$name"
    done
    write_manifest >"$folder/manifest.raucm"
}

if [[ -n $content_only ]]; then
    # Written aside first: a release that is refused while its content is put
    # together neither leaves half a folder nor costs the earlier output.
    write_content "$build_dir/content"
    rm -rf "$content_only"
    mkdir -p "$content_only"
    cp -Rp "$build_dir/content/." "$content_only/"
    exit 0
fi

bundle="$out/$BUNDLE_NAME"
mkdir -p "$out"

write_content "$build_dir/content"
echo "Manifest of the bundle:"
cat "$build_dir/content/manifest.raucm"
echo
echo "Content of the bundle:"
(cd "$build_dir/content" && find . -type f | LC_ALL=C sort)
echo

# rauc refuses to overwrite a bundle.
rm -f "$bundle"
# --keyring makes rauc check the new signature against the certificate the
# machines trust.
rauc --cert "$cert" --key "$key" --keyring "$KEYRING" bundle "$build_dir/content" "$bundle"
echo "Built $bundle"
