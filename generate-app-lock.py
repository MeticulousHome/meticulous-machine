#!/usr/bin/env python3
"""Write, and check, the lockfile of the apps an image was built with.

The lockfile says, for each app, which Debian package went into the image:
its version, architecture, and the sha256, size and name of the very .deb file
that was installed. It is keyed by package name. An app that was installed as
plain files, as images pinned to commits from before the apps were packaged
are, is there with "packaged": false; one that is not in the image at all also
has "installed": false. The backend's entry also says which revision of the
history database that backend needs ("db_revision"), read from its package.

A lockfile names a release as well: an image is the "platform" release of its
own version, and an app release is that platform with some of its packages
replaced.

    generate-app-lock.py write --output app-lock.json [--image-version V] [--channel C]
                               [--deb FILE]... [--unpackaged PACKAGE]...
    generate-app-lock.py check --lock app-lock.json --rootfs DIR
    generate-app-lock.py base-debs --lock app-lock.json --dest DIR
                               [--deb FILE]... [--unpackaged PACKAGE]...
    generate-app-lock.py app-release --base-lock app-lock.json --release VERSION
                               --output FILE [--deb FILE]... [--db-revision REV]

make-rootfs.sh calls `write` with the files it installed, which is why the
lockfile is written there and not from the sources or by a later step: it is
the one place that knows them. `check` compares a lockfile to what dpkg says
is installed in a rootfs. It only warns: its exit status is 0 either way.

`base-debs` keeps, inside the image, the packages it was built with and a copy
of its lockfile that nothing changes afterwards: what an app update goes back
to, and installs the apps it does not bring from. An image that cannot have
them all (an app without a package, a backend that does not state its database
revision) keeps only the lockfile and is built all the same.

`app-release` writes the lockfile of an app release: the lockfile of the
platform image it is for, with the entries of the given packages replaced.
"""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

SCHEMA = 2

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

BACKEND = "meticulous-backend"

CONTROL_FIELDS = ("Package", "Version", "Architecture")
# Only the backend's package has it: the revision its history database must be at.
DB_REVISION_FIELD = "Meticulous-Db-Revision"
DB_REVISION = re.compile(r"[0-9a-f]{12}")
RELEASE_VERSION = re.compile(r"[A-Za-z0-9._+-]+")


def control_fields(control: str) -> dict[str, str]:
    """The fields the lockfile needs, from the text of a control file. A field
    the file does not have is not in the answer; one it has without a value is,
    as an empty string."""
    # dpkg does not mind the case of a field's name.
    wanted = {field.lower(): field for field in (*CONTROL_FIELDS, DB_REVISION_FIELD)}
    fields = {}
    for line in control.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.lower() in wanted and not line[0].isspace():
            fields[wanted[key.lower()]] = value.strip()
    return fields


def control_with_dpkg(deb: Path) -> dict[str, str]:
    # The whole control file, not one field at a time: asked for a field,
    # dpkg-deb prints nothing both for a package that does not have it and for
    # one that has it empty, and only the first is a backend from before it
    # stated its database revision.
    done = subprocess.run(["dpkg-deb", "-f", str(deb)], capture_output=True, text=True, check=True)
    return control_fields(done.stdout)


def control_without_dpkg(deb: Path) -> dict[str, str]:
    """The same fields read from the archive, for hosts without dpkg (macOS)."""
    return control_fields(control_text_without_dpkg(deb))


def control_text_without_dpkg(deb: Path) -> str:
    """The whole control file, read from the archive."""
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
    return control


def sha256_of(file: Path) -> str:
    digest = hashlib.sha256()
    with file.open("rb") as content:
        for chunk in iter(lambda: content.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def deb_entry(deb: Path) -> dict:
    read = control_with_dpkg if shutil.which("dpkg-deb") else control_without_dpkg
    fields = read(deb)
    missing = [field for field in CONTROL_FIELDS if not fields.get(field)]
    if missing:
        raise ValueError(f"no {', '.join(missing)} in its control file")
    entry = {
        "package": fields["Package"],
        "packaged": True,
        "installed": True,
        "version": fields["Version"],
        "architecture": fields["Architecture"],
        "sha256": sha256_of(deb),
        "size": deb.stat().st_size,
        "filename": deb.name,
    }
    if entry["package"] == BACKEND:
        # None only for a package without the field. One that has it empty
        # lost the revision in its build, and passing for a backend from
        # before the field would quietly make an image that takes no app
        # update. Any other value would be compared to the database's on the
        # machine and never match: better no package than that one.
        revision = fields.get(DB_REVISION_FIELD)
        if revision is not None and not DB_REVISION.fullmatch(revision):
            raise ValueError(f"its {DB_REVISION_FIELD} `{revision}` is not 12 hexadecimal digits")
        entry["db_revision"] = revision
    return entry


def plain_entry(package: str, installed: bool) -> dict:
    entry = {
        "package": package,
        "packaged": False,
        "installed": installed,
        "version": None,
        "architecture": None,
        "sha256": None,
        "size": None,
        "filename": None,
    }
    if package == BACKEND:
        entry["db_revision"] = None
    return entry


def canonical_name(entry: dict) -> str:
    """The one name a package file has wherever it is kept. Not the name it was
    built with: the Dial's is meticulous-dial.deb whatever its version."""
    return f"{entry['package']}_{entry['version']}_{entry['architecture']}.deb"


def read_debs(debs: list[Path]) -> tuple[dict[str, tuple[Path, dict]], list[str]]:
    """({package: (file, its lockfile entry)}, what is wrong with the files given)."""
    found, problems = {}, []
    for deb in debs:
        try:
            entry = deb_entry(deb)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            problems.append(f"{deb}: {error}")
            continue
        package = entry["package"]
        if package not in APPS:
            problems.append(f"{deb}: {package} is not one of the apps ({', '.join(APPS)})")
        elif package in found:
            problems.append(f"{deb}: {package} was given twice")
        else:
            found[package] = (deb, entry)
    return found, problems


def deb_entries(debs: list[Path]) -> dict[str, dict]:
    """{package: lockfile entry} of the files given, all of which must be apps."""
    found, problems = read_debs(debs)
    if problems:
        sys.exit(problems[0])
    return {package: entry for package, (_, entry) in found.items()}


def read_lock(file: Path) -> dict:
    try:
        lock = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        sys.exit(f"{file}: {error}")
    if not isinstance(lock, dict) or not isinstance(lock.get("apps"), dict):
        sys.exit(f"{file}: not an app lockfile")
    return lock


def write_lock(lock: dict, file: Path):
    file.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    for package, entry in lock["apps"].items():
        if entry["packaged"]:
            print(f"app-lock: {package} {entry['version']} ({entry['architecture']}) sha256 {entry['sha256']}")
        else:
            print(f"app-lock: {package} {'installed without a package' if entry['installed'] else 'not in the image'}")


def warn(message: str):
    print(f"WARNING: app-lock: {message}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS"):
        # On stdout, where the runner reads workflow commands.
        print(f"::warning title=App lockfile::{message}", flush=True)


def write(args) -> int:
    entries = deb_entries(args.deb)
    for package in args.unpackaged:
        if package not in APPS:
            sys.exit(f"--unpackaged: {package} is not one of the apps ({', '.join(APPS)})")
        if package in entries:
            sys.exit(f"--unpackaged: {package} was given twice")
        entries[package] = plain_entry(package, installed=True)

    lock = {
        "schema": SCHEMA,
        # An image is the release of its own version, until an app release is installed on it.
        "release": {"version": args.image_version or None, "kind": "platform"},
        "image": {"version": args.image_version or None, "channel": args.channel or None},
        "apps": {package: entries.get(package) or plain_entry(package, installed=False) for package in APPS},
    }
    write_lock(lock, args.output)
    return 0


def empty_folder(folder: Path):
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        sys.exit(f"{folder} is not a folder")
    folder.mkdir(parents=True, exist_ok=True)
    for entry in folder.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    folder.chmod(0o755)


def is_db_revision(value) -> bool:
    return isinstance(value, str) and DB_REVISION.fullmatch(value) is not None


def base_debs_problems(lock: dict, given: dict[str, tuple[Path, dict]]) -> list[str]:
    """Why the packages of this lockfile cannot all be kept; empty when they can."""
    problems = []
    if lock.get("schema") != SCHEMA:
        problems.append(f"its lockfile has schema {lock.get('schema')}, not {SCHEMA}")
    for package in APPS:
        entry = lock["apps"].get(package)
        if not isinstance(entry, dict) or not entry.get("packaged"):
            installed = isinstance(entry, dict) and entry.get("installed")
            problems.append(f"{package} {'was installed without a package' if installed else 'is not in the image'}")
        elif package not in given:
            problems.append(f"no .deb was given for {package}")
        else:
            deb, built = given[package]
            differing = [key for key in ("version", "architecture", "size", "sha256") if built[key] != entry.get(key)]
            if differing:
                problems.append(f"{deb} is not the {package} the lockfile lists (other {', '.join(differing)})")
            elif package == BACKEND and not is_db_revision(entry.get("db_revision")):
                problems.append(f"{package} {entry['version']} does not state its database revision")
    return problems


def base_debs(args) -> int:
    lock = read_lock(args.lock)
    lock_bytes = args.lock.read_bytes()
    # First, so that what an earlier build left in a reused rootfs is never
    # taken for the packages of this one.
    empty_folder(args.dest)
    kept_lock = args.dest / "app-lock.json"
    kept_lock.write_bytes(lock_bytes)
    kept_lock.chmod(0o644)

    given, problems = read_debs(args.deb)
    problems += base_debs_problems(lock, given)
    if not problems:
        for package in APPS:
            deb, entry = given[package]
            kept = args.dest / canonical_name(entry)
            shutil.copyfile(deb, kept)
            kept.chmod(0o644)
            if kept.stat().st_size != entry["size"] or sha256_of(kept) != entry["sha256"]:
                problems.append(f"the copy of {deb} is not the file the lockfile lists")
                break
    if problems:
        # All of them or none: a folder with some would look like one that lost the rest.
        for kept in args.dest.glob("*.deb"):
            kept.unlink()
        # Not an error: images pinned to apps from before they were packaged keep building.
        warn(f"this image cannot take app bundles: {'; '.join(problems)}")
        return 0
    print(f"app-lock: kept the {len(APPS)} packages of the image in {args.dest}")
    return 0


def app_release(args) -> int:
    if not RELEASE_VERSION.fullmatch(args.release):
        sys.exit(f"--release: `{args.release}` has characters other than letters, digits, `.`, `_`, `+` and `-`")
    if args.db_revision is not None and not DB_REVISION.fullmatch(args.db_revision):
        sys.exit(f"--db-revision: `{args.db_revision}` is not 12 hexadecimal digits")
    base = read_lock(args.base_lock)
    if base.get("schema") != SCHEMA:
        sys.exit(f"{args.base_lock}: schema {base.get('schema')}, an app release needs a platform with a schema {SCHEMA} lockfile")
    plain = [p for p in APPS if not isinstance(base["apps"].get(p), dict) or not base["apps"][p].get("packaged")]
    if plain:
        sys.exit(f"{args.base_lock}: an app release needs a platform with every app packaged, it has no package of {', '.join(plain)}")

    replaced = deb_entries(args.deb)
    if BACKEND in replaced and replaced[BACKEND]["db_revision"] is None and args.db_revision is None:
        sys.exit(
            f"{replaced[BACKEND]['filename']}: no {DB_REVISION_FIELD} in its control file; "
            "give the revision of the database it needs with --db-revision"
        )
    apps = {package: replaced.get(package) or dict(base["apps"][package]) for package in APPS}
    apps[BACKEND].setdefault("db_revision", None)
    if args.db_revision is not None:
        apps[BACKEND]["db_revision"] = args.db_revision

    lock = {
        "schema": SCHEMA,
        "release": {"version": args.release, "kind": "app"},
        "image": base.get("image"),
        "apps": apps,
    }
    # The schema only ever grows: what a newer platform lockfile adds is passed on.
    lock.update({key: value for key, value in base.items() if key not in lock})
    write_lock(lock, args.output)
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

    base_debs_parser = commands.add_parser("base-debs")
    base_debs_parser.add_argument("--lock", type=Path, required=True)
    base_debs_parser.add_argument("--dest", type=Path, required=True, help="emptied first")
    base_debs_parser.add_argument("--deb", type=Path, action="append", default=[], help="a .deb the lockfile lists")
    # Taken so that it can be called with the arguments `write` was; the lockfile already says it.
    base_debs_parser.add_argument("--unpackaged", action="append", default=[], metavar="PACKAGE")
    base_debs_parser.set_defaults(run=base_debs)

    app_release_parser = commands.add_parser("app-release")
    app_release_parser.add_argument("--base-lock", type=Path, required=True, help="the lockfile of the platform image")
    app_release_parser.add_argument("--release", required=True, metavar="VERSION")
    app_release_parser.add_argument("--output", type=Path, required=True)
    app_release_parser.add_argument("--deb", type=Path, action="append", default=[], help="a .deb the release brings")
    app_release_parser.add_argument(
        "--db-revision", metavar="REV",
        help="the database revision the release's backend needs, whatever its package says",
    )
    app_release_parser.set_defaults(run=app_release)

    args = parser.parse_args()
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
