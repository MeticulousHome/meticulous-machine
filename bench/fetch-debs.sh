#!/bin/bash
# Downloads the app packages of one image build run into <outdir>, one folder
# per component artifact, for check-deb-downgrade.sh. Read-only towards GitHub.
#
# Not every run has a package of every app: the web app, the plotter and the
# crash reporter only get one from package-app-deb.sh when their source carries
# a real version. What is missing is listed at the end.
#
# usage: fetch-debs.sh <run-id> <outdir>
#   BENCH_REPO  repository of the run. Default: MeticulousHome/meticulous-machine

set -o pipefail

# shellcheck source=bench/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# Artifact names are the build options of build-all-components.yml.
readonly ARTIFACTS="backend dial watcher web plotter crash-reporter firmware"
readonly REPO="${BENCH_REPO:-MeticulousHome/meticulous-machine}"

[ $# -eq 2 ] || die "usage: $0 <run-id> <outdir>"
run="$1"
out="$2"
case "$run" in
"" | *[!0-9]*) die "not a run id: $run" ;;
esac
command -v gh >/dev/null || die "gh is not installed"

mkdir -p "$out" || die "cannot create $out"
for artifact in $ARTIFACTS; do
    if [ -d "$out/$artifact" ]; then
        echo "$artifact: already in $out/$artifact, not downloaded again"
        continue
    fi
    echo "$artifact: downloading"
    gh run download "$run" -R "$REPO" -n "$artifact" -D "$out/$artifact" ||
        echo "$artifact: run $run has no such artifact (expired, or the build was skipped)"
done

echo
echo "Packages of run $run in $out:"
duplicates=""
for app in $BENCH_APPS; do
    if deb="$(bench_find_deb "$out" "$app")"; then
        echo "  $app: ${deb:-NO PACKAGE}"
    else
        echo "  $app: MORE THAN ONE PACKAGE, remove all but one before check-deb-downgrade.sh"
        duplicates=1
    fi
done
[ -z "$duplicates" ]
