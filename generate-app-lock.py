#!/usr/bin/env python3
"""Write, and check, the lockfile of the apps an image was built with.

The lockfile says, for each app, which Debian package went into the image:
its version, architecture, and the sha256, size and name of the very .deb file
that was installed. It is keyed by package name. An app that was installed as
plain files, as images pinned to commits from before the apps were packaged
are, is there with "packaged": false; one that is not in the image at all also
has "installed": false.

    generate-app-lock.py write --output app-lock.json [--image-version V] [--channel C]
                               [--deb FILE]... [--unpackaged PACKAGE]...
    generate-app-lock.py check --lock app-lock.json --rootfs DIR

make-rootfs.sh calls `write` with the files it installed, which is why the
lockfile is written there and not from the sources or by a later step: it is
the one place that knows them. `check` compares a lockfile to what dpkg says
is installed in a rootfs. It only warns: its exit status is 0 either way.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

SCHEMA = 1

# Debian package name of every app, in the order the lockfile lists them.
APPS = (
    "meticulous-backend",
    "meticulous-dial",
    "meticulous-watcher",
    "meticulous-web-ui",
    "meticulous-plotter-ui",
    "meticulous-crash-reporter",
    "meticulous-firmware",
)

CONTROL_FIELDS = ("Package", "Version", "Architecture")


def control_with_dpkg(deb: Path) -> dict[str, str]:
    fields = {}
    for field in CONTROL_FIELDS:
        done = subprocess.run(
            ["dpkg-deb", "-f", str(deb), field], capture_output=True, text=True, check=True
        )
        fields[field] = done.stdout.strip()
    return fields


def control_without_dpkg(deb: Path) -> dict[str, str]:
    """The same fields read from the archive, for hosts without dpkg (macOS)."""
    with deb.open("rb") as archive:
        if archive.read(8) != b"!<arch>\n":
            raise ValueError("not a Debian package")
        while header := archive.read(60):
            name = header[:16].decode().strip().rstrip("/")
            size = int(header[48:58].decode().strip())
            if name.startswith("control.tar"):
                member = archive.read(size)
                break
            archive.seek(size + size % 2, io.SEEK_CUR)
        else:
            raise ValueError("no control archive")
    if name.endswith(".zst"):
        raise ValueError("zstd control archive: dpkg-deb is needed to read it")
    try:
        with tarfile.open(fileobj=io.BytesIO(member)) as control_tar:
            names = {info.name.removeprefix("./"): info for info in control_tar.getmembers()}
            if "control" not in names:
                raise ValueError("no control file in its control archive")
            control = control_tar.extractfile(names["control"]).read().decode()
    except tarfile.TarError as error:
        raise ValueError(f"unreadable control archive: {error}") from error
    fields = {}
    for line in control.splitlines():
        key, separator, value = line.partition(":")
        if separator and key in CONTROL_FIELDS and not line[0].isspace():
            fields[key] = value.strip()
    return fields


def deb_entry(deb: Path) -> dict:
    read = control_with_dpkg if shutil.which("dpkg-deb") else control_without_dpkg
    fields = read(deb)
    missing = [field for field in CONTROL_FIELDS if not fields.get(field)]
    if missing:
        raise ValueError(f"no {', '.join(missing)} in its control file")
    digest = hashlib.sha256()
    with deb.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return {
        "package": fields["Package"],
        "packaged": True,
        "installed": True,
        "version": fields["Version"],
        "architecture": fields["Architecture"],
        "sha256": digest.hexdigest(),
        "size": deb.stat().st_size,
        "filename": deb.name,
    }


def plain_entry(package: str, installed: bool) -> dict:
    return {
        "package": package,
        "packaged": False,
        "installed": installed,
        "version": None,
        "architecture": None,
        "sha256": None,
        "size": None,
        "filename": None,
    }


def write(args) -> int:
    entries = {}

    def add(entry: dict, source: str):
        package = entry["package"]
        if package not in APPS:
            sys.exit(f"{source}: {package} is not one of the apps ({', '.join(APPS)})")
        if package in entries:
            sys.exit(f"{source}: {package} was given twice")
        entries[package] = entry

    for deb in args.deb:
        try:
            add(deb_entry(deb), str(deb))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            sys.exit(f"{deb}: {error}")
    for package in args.unpackaged:
        add(plain_entry(package, installed=True), "--unpackaged")

    lock = {
        "schema": SCHEMA,
        "image": {"version": args.image_version or None, "channel": args.channel or None},
        "apps": {package: entries.get(package) or plain_entry(package, installed=False) for package in APPS},
    }
    args.output.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")

    for package, entry in lock["apps"].items():
        if entry["packaged"]:
            print(f"app-lock: {package} {entry['version']} ({entry['architecture']}) sha256 {entry['sha256']}")
        else:
            print(f"app-lock: {package} {'installed without a package' if entry['installed'] else 'not in the image'}")
    return 0


def installed_packages(rootfs: Path) -> dict[str, tuple[str, str]]:
    """{package: (version, architecture)} of the apps dpkg has installed in the rootfs."""
    done = subprocess.run(
        [
            "dpkg-query", f"--admindir={rootfs / 'var/lib/dpkg'}", "--show",
            "--showformat=${Package}\\t${Version}\\t${Architecture}\\t${db:Status-Status}\\n", *APPS,
        ],
        capture_output=True, text=True,
    )  # exits 1 when one of them is not installed, and still lists the others
    installed = {}
    for line in done.stdout.splitlines():
        package, version, architecture, status = line.split("\t")
        if status == "installed":
            installed[package] = (version, architecture)
    return installed


def mismatches(lock: dict, installed: dict[str, tuple[str, str]]) -> list[str]:
    problems = []
    apps = lock.get("apps", {})
    for package in APPS:
        entry = apps.get(package)
        got = installed.get(package)
        if entry is None:
            problems.append(f"{package} is not in the lockfile")
        elif entry["packaged"] and got is None:
            problems.append(f"{package} {entry['version']} is in the lockfile, dpkg has no such package installed")
        elif entry["packaged"] and got != (entry["version"], entry["architecture"]):
            problems.append(
                f"{package} is {entry['version']} ({entry['architecture']}) in the lockfile, "
                f"dpkg has {got[0]} ({got[1]}) installed"
            )
        elif not entry["packaged"] and got is not None:
            problems.append(f"{package} is not packaged in the lockfile, dpkg has {got[0]} installed")
    return problems


def check(args) -> int:
    def warn(message: str):
        print(f"WARNING: app-lock: {message}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS"):
            # On stdout, where the runner reads workflow commands.
            print(f"::warning title=App lockfile::{message}", flush=True)

    if not shutil.which("dpkg-query"):
        warn("dpkg-query is not installed here, the lockfile was not compared to the rootfs")
        return 0
    try:
        lock = json.loads(args.lock.read_text(encoding="utf-8"))
        problems = mismatches(lock, installed_packages(args.rootfs))
    except (OSError, ValueError, KeyError, TypeError) as error:
        warn(f"{args.lock} could not be compared to {args.rootfs}: {error}")
        return 0
    for problem in problems:
        warn(problem)
    for package, entry in lock.get("apps", {}).items():
        if entry.get("installed") and not entry.get("packaged"):
            warn(f"{package} was installed without a package")
    if not problems:
        print(f"app-lock: {args.lock} matches the packages installed in {args.rootfs}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    write_parser = commands.add_parser("write")
    write_parser.add_argument("--output", type=Path, required=True)
    write_parser.add_argument("--image-version", default="")
    write_parser.add_argument("--channel", default="")
    write_parser.add_argument("--deb", type=Path, action="append", default=[], help="a .deb that was installed")
    write_parser.add_argument(
        "--unpackaged", action="append", default=[], metavar="PACKAGE",
        help="an app that was installed as plain files",
    )
    write_parser.set_defaults(run=write)

    check_parser = commands.add_parser("check")
    check_parser.add_argument("--lock", type=Path, required=True)
    check_parser.add_argument("--rootfs", type=Path, required=True)
    check_parser.set_defaults(run=check)

    args = parser.parse_args()
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
