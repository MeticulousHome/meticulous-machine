#!/usr/bin/env python3
"""Plan, collect and record the releases of a channel.

A channel gets two kinds of release. A platform release is the full image, and
is only ever made when somebody asks for one. Everything else is an app
release: a bundle of the app packages that changed since that image.

    plan-release.py plan --channel C --listing FILE --releases DIR --reused DIR --output plan.json
                         [--outputs FILE]
    plan-release.py collect --plan plan.json --built DIR --reused DIR --release V --run-id N --output DIR
    plan-release.py record-platform --channel C --listing FILE --lock app-lock.json --debs DIR
                                    --release V --run-id N --output release.json
    plan-release.py publish --record release.json --releases DIR

Every release that is published leaves a record, images/releases/<channel>/
<release>.json on the main branch, next to the changelogs: its lockfile, the
commits it was built from, the platform it is for, the packages its bundle
carries and the workflow run that keeps them.

`plan` compares what the branches hold now with those records and decides, app
by app, where its package comes from:

  - An app that changed since the platform release is in the bundle, and stays
    in it until the next platform release, also when it is changed back: the
    list is "ever touched".
  - Builds are not reproducible, so a commit that was released before is not
    built again. Its package is downloaded from the run that keeps it and
    checked against the checksum in the record.
  - GitHub drops the artifacts of a run after 90 days. An app whose package is
    gone is built again, and only that app. The machines then install the
    same version once more, from another file.

It ends in one of three ways: a release with the components to build, nothing
to release, or an error when only a full image can help. It never turns into a
full image by itself.

`collect` checks and gathers the packages of the bundle, writes the lockfile of
the release and its record. A release whose backend needs another revision of
the shot database is only made when every machine on its full image can get
there (see `database_problem`). `record-platform` writes the record of a full
image. `publish` puts a record in place once hawkBit has the release.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCHEMA = 1

# package: (CI artifact and build option, repository name in config.sh)
APPS = {
    "meticulous-backend": ("backend", "BACKEND"),
    "meticulous-dial": ("dial", "DIAL"),
    "meticulous-watcher": ("watcher", "WATCHER"),
    "meticulous-web-ui": ("web", "WEB_APP"),
    "meticulous-plotter-ui": ("plotter", "PLOTTER_UI"),
    "meticulous-crash-reporter": ("crash-reporter", "CRASH_REPORTER"),
    "meticulous-firmware": ("firmware", "FIRMWARE"),
}
APP_REPOS = {repo for _, repo in APPS.values()}
BACKEND = "meticulous-backend"
# Every revision of the shot database a backend knows, oldest first. Only a
# backend that can convert its database up and down states it.
DB_REVISIONS = "Meticulous-Db-Revisions"
DB_REVISION = re.compile(r"[0-9a-f]{12}")

# The artifact an app release keeps all the packages of its bundle in. Those of
# a platform release are in the artifacts of its components.
RELEASE_DEBS = "app-debs"

COMMIT = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[A-Za-z0-9._+-]+")


def load_app_lock():
    spec = importlib.util.spec_from_file_location("generate_app_lock", Path(__file__).with_name("generate-app-lock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


app_lock = load_app_lock()


class Stop(Exception):
    """The release cannot be made, and why."""


# Records


def read_json(file: Path) -> dict:
    try:
        content = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Stop(f"{file}: {error}") from error
    if not isinstance(content, dict):
        raise Stop(f"{file}: not a JSON object")
    return content


def write_json(content: dict, file: Path):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")


def read_records(folder: Path) -> list[dict]:
    """The releases published on a channel, newest first."""
    records = []
    for file in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        record = read_json(file)
        missing = [key for key in ("release", "kind", "platform", "published", "run_id", "commits", "payload", "lock") if key not in record]
        if record.get("schema") != SCHEMA or missing:
            raise Stop(f"{file}: not a release record of schema {SCHEMA}" + (f", it lacks {', '.join(missing)}" if missing else ""))
        records.append(record)
    return sorted(records, key=lambda record: record["published"], reverse=True)


def read_listing(file: Path, unresolved_ok: bool = False) -> dict[str, str | None]:
    """{config.sh repository name: commit}, with this repository as "machine",
    from what scripts/image-fingerprint.sh lists. An app whose commit could not
    be resolved stops, or with `unresolved_ok` is listed as None: unknown."""
    commits = {}
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise Stop(f"{file}: {error}") from error
    for line in lines:
        if match := re.fullmatch(r"machine=(\S+)", line):
            commits["machine"] = match[1]
        elif match := re.fullmatch(r"repo=(\S+) .*\brev=(\S+)", line):
            commits[match[1]] = match[2]
    for package, (_, repo) in APPS.items():
        if not COMMIT.fullmatch(commits.get(repo, "")):
            problem = f"{file}: the commit of {package} ({repo}) could not be resolved"
            if not unresolved_ok:
                raise Stop(problem)
            print(f"{problem}, so the next app release builds it again", file=sys.stderr)
            commits[repo] = None
    return commits


def db_revisions(deb: Path) -> list[str]:
    """The database revisions the backend in a package file knows; none when it
    does not say, or says something that is not a list of revisions."""
    try:
        if shutil.which("dpkg-deb"):
            control = subprocess.run(["dpkg-deb", "-f", str(deb)], capture_output=True, text=True, check=True).stdout
        else:
            control = app_lock.control_text_without_dpkg(deb)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise Stop(f"{deb}: {error}") from error
    for line in control.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip().lower() == DB_REVISIONS.lower() and not line[0].isspace():
            chain = value.split()
            if all(DB_REVISION.fullmatch(revision) for revision in chain) and len(set(chain)) == len(chain):
                return chain
    return []


def installer_api() -> dict:
    """What the installer of this checkout, the one a full image built from it
    carries, says it can do."""
    installer = Path(__file__).with_name("scripts") / "meticulous-app-update"
    done = subprocess.run([sys.executable, "-I", str(installer), "api"], capture_output=True, text=True)
    try:
        answer = json.loads(done.stdout) if done.returncode == 0 else {}
    except ValueError:
        answer = {}
    return answer if isinstance(answer, dict) else {}


def made_from(entry: dict, commit: str) -> bool:
    """Whether a package was built from this commit. Every app's version ends
    in the commit it was made from: 1.0.0+g1a2b3c4d, 1.105.1+1853.g7235067a."""
    match = re.search(r"g([0-9a-f]{7,40})(?![0-9a-f])", entry.get("version") or "")
    return bool(match) and commit.startswith(match[1])


# plan


def platform_problem(platform: dict) -> str | None:
    """Why no app release can be made for this full image."""
    lock = platform["lock"]
    if lock.get("schema") != app_lock.SCHEMA:
        return f"its lockfile has schema {lock.get('schema')}, not {app_lock.SCHEMA}"
    apps = lock.get("apps") or {}
    plain = [package for package in APPS if not (apps.get(package) or {}).get("packaged")]
    if plain:
        return f"it has no package of {', '.join(plain)}"
    if not app_lock.is_db_revision(apps[BACKEND].get("db_revision")):
        return "its backend does not state its database revision"
    return None


def plan_release(channel: str, records: list[dict], heads: dict[str, str], fetch) -> dict:
    """What the next app release of a channel consists of.

    `fetch(run_id, artifact, package, pin)` answers whether the package with
    that pin could be downloaded from a run."""
    platform = next((record for record in records if record["kind"] == "platform"), None)
    if platform is None:
        raise Stop(f"no full image of '{channel}' is recorded yet, so there is nothing an app release could build on")
    problem = platform_problem(platform)
    if problem:
        raise Stop(f"the current full image, {platform['release']}, takes no app releases: {problem}")

    # Machines on this platform may run any of these, and all of them count for
    # the list of touched apps. Only one published after the platform release
    # itself is what the channel gives out now: publishing an image again, or
    # going back to an older one, withdraws the app releases from before.
    releases = [r for r in records if r["kind"] == "app" and r["platform"] == platform["release"]]
    live = next((r for r in releases if r["published"] >= platform["published"]), platform)

    touched = {package for release in releases for package in release["payload"]}
    touched |= {package for package, (_, repo) in APPS.items() if heads[repo] != platform["commits"].get(repo)}

    changed = [package for package, (_, repo) in APPS.items() if heads[repo] != live["commits"].get(repo)]
    plan = {
        "schema": SCHEMA,
        "channel": channel,
        "platform": platform["release"],
        "previous": live["release"],
        "action": "release" if changed else "nothing",
        "changed": changed,
        "payload": [package for package in APPS if package in touched],
        "commits": {repo: heads[repo] for _, repo in APPS.values()},
        # Not part of any app release: they reach the machines with the next full image.
        "waiting": sorted(
            name for name, commit in heads.items()
            if name not in APP_REPOS and commit != platform["commits"].get(name)
        ),
        "build": [],
        "apps": {},
        "base_lock": platform["lock"],
        # A machine on the platform may run any of these. Their databases are
        # where a release that changes the revision has to start from.
        "databases": [
            {
                "release": record["release"],
                "revision": record["lock"]["apps"][BACKEND].get("db_revision"),
                "revisions": record.get("db_revisions") or [],
            }
            for record in [platform, *releases]
        ],
        "db_migration": (platform.get("installer") or {}).get("db_migration") is True,
    }
    if not changed:
        return plan

    for package in plan["payload"]:
        component, repo = APPS[package]
        known = next((r for r in [*releases, platform] if r["commits"].get(repo) == heads[repo]), None)
        pin = known["lock"]["apps"][package] if known else None
        source = None
        if pin:
            for record in [*releases, platform]:
                if record["lock"]["apps"][package].get("sha256") != pin["sha256"]:
                    continue
                if record is not platform and package not in record["payload"]:
                    continue
                artifact = component if record is platform else RELEASE_DEBS
                if fetch(record["run_id"], artifact, package, pin):
                    source = record["release"]
                    break
        if source:
            plan["apps"][package] = {"from": "reuse", "release": source, "pin": pin}
        else:
            plan["apps"][package] = {"from": "build", "again": known["release"] if known else None}
            plan["build"].append(component)
    return plan


def downloader(reused: Path, repository: str, run=subprocess.run):
    """The `fetch` of plan_release: takes a package from a workflow run's
    artifact, and keeps it when it is the very file its pin names."""
    downloads = reused / ".downloads"
    tried: dict[tuple, Path | None] = {}

    def fetch(run_id, artifact: str, package: str, pin: dict) -> bool:
        key = (run_id, artifact)
        if key not in tried:
            folder = downloads / f"{int(run_id)}-{artifact}"
            done = run(
                ["gh", "run", "download", str(int(run_id)), "-R", repository, "-n", artifact, "-D", str(folder)],
                capture_output=True, text=True,
            )
            if done.returncode != 0:
                print(f"{artifact} of run {run_id} cannot be downloaded: {done.stderr.strip()}", file=sys.stderr)
            tried[key] = folder if done.returncode == 0 else None
        if tried[key] is None:
            return False
        for deb in sorted(tried[key].rglob("*.deb")):
            if deb.stat().st_size == pin["size"] and app_lock.sha256_of(deb) == pin["sha256"]:
                shutil.copyfile(deb, reused / app_lock.canonical_name(pin))
                return True
        print(f"{artifact} of run {run_id} does not hold the recorded {package}", file=sys.stderr)
        return False

    return fetch


def describe(plan: dict) -> str:
    lines = [f"### App release of '{plan['channel']}' for full image {plan['platform']}", ""]
    if plan["action"] == "nothing":
        lines += [f"No app changed since {plan['previous']}. Nothing to release."]
    else:
        lines += ["| App in the bundle | Package |", "|---|---|"]
        for package, app in plan["apps"].items():
            if app["from"] == "reuse":
                text = f"{app['pin']['version']}, the file of {app['release']}"
            elif app["again"]:
                text = f"built again: the file of {app['again']} is no longer available"
            else:
                text = "built in this run"
            lines.append(f"| {package}{' (changed)' if package in plan['changed'] else ''} | {text} |")
    if plan["waiting"]:
        lines += ["", f"Also changed, but only a full image brings it to the machines: {', '.join(plan['waiting'])}."]
    return "\n".join(lines) + "\n"


def command_plan(args):
    if args.reused.exists() and any(args.reused.iterdir()):
        raise Stop(f"{args.reused} is not empty")
    args.reused.mkdir(parents=True, exist_ok=True)
    repository = os.environ.get("GITHUB_REPOSITORY", "MeticulousHome/meticulous-machine")
    plan = plan_release(
        args.channel, read_records(args.releases / args.channel), read_listing(args.listing),
        downloader(args.reused, repository),
    )
    shutil.rmtree(args.reused / ".downloads", ignore_errors=True)
    write_json(plan, args.output)
    if args.outputs:
        with args.outputs.open("a", encoding="utf-8") as outputs:
            outputs.write(f"action={plan['action']}\nbuild={' '.join(plan['build'])}\nplatform={plan['platform']}\n")
    print(describe(plan), end="")


# collect


def built_package(folder: Path, package: str, commit: str) -> Path:
    found = []
    for deb in sorted(folder.rglob("*.deb")) if folder.is_dir() else []:
        try:
            entry = app_lock.deb_entry(deb)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            raise Stop(f"{deb}: {error}") from error
        if entry["package"] == package:
            found.append((deb, entry))
    if len(found) != 1:
        raise Stop(f"{folder} holds {len(found) or 'no'} {package} packages, expected one")
    deb, entry = found[0]
    if not made_from(entry, commit):
        raise Stop(
            f"{package} {entry['version']} was not built from the planned commit {commit[:12]}: "
            "its branch moved while this run was building. Start the run again"
        )
    return deb


def collect(plan: dict, built: Path, reused: Path, release: str, run_id: int, output: Path) -> dict:
    """Puts the packages, the lockfile and the record of a release in `output`."""
    if plan.get("action") != "release" or not plan["payload"]:
        raise Stop("this plan has nothing to release")
    debs_folder = output / RELEASE_DEBS
    if debs_folder.exists():
        shutil.rmtree(debs_folder)
    debs_folder.mkdir(parents=True)

    debs = []
    for package in plan["payload"]:
        component, repo = APPS[package]
        app = plan["apps"][package]
        if app["from"] == "build":
            deb = built_package(built / component, package, plan["commits"][repo])
        else:
            deb = reused / app_lock.canonical_name(app["pin"])
            if not deb.is_file() or app_lock.sha256_of(deb) != app["pin"]["sha256"]:
                raise Stop(f"{deb} is not the {package} of {app['release']}")
        kept = debs_folder / app_lock.canonical_name(app_lock.deb_entry(deb))
        shutil.copyfile(deb, kept)
        debs.append(kept)

    base_lock, lock_file = output / "base-lock.json", output / "app-lock.json"
    write_json(plan["base_lock"], base_lock)
    app_lock.app_release(argparse.Namespace(
        base_lock=base_lock, release=release, output=lock_file, deb=debs, db_revision=None,
    ))
    lock = read_json(lock_file)

    backend = next((deb for deb in debs if app_lock.deb_entry(deb)["package"] == BACKEND), None)
    # Without a package of its own the release keeps the backend of the full image.
    revisions = db_revisions(backend) if backend else plan["databases"][0]["revisions"]
    problem = database_problem(plan, lock["apps"][BACKEND].get("db_revision"), revisions)
    if problem:
        raise Stop(problem)

    record = {
        "schema": SCHEMA,
        "release": release,
        "kind": "app",
        "channel": plan["channel"],
        "platform": plan["platform"],
        "run_id": run_id,
        "commits": plan["commits"],
        "payload": plan["payload"],
        "lock": lock,
        "db_revisions": revisions,
    }
    write_json(record, output / "release.json")
    return record


def database_problem(plan: dict, wanted: str, incoming: list[str]) -> str | None:
    """Why a machine on the platform could not take a release whose backend
    needs revision `wanted` of the shot database and knows `incoming`. The
    installer refuses such a release on the machine; this finds it before it
    is published.

    From each release a machine may run, the database goes up when the new
    backend knows both revisions in that order, and down when the backend it
    replaces does. Only an installer that can undo such a move does either."""
    for place in plan["databases"]:
        current = place["revision"]
        if current == wanted:
            continue
        where = f"the machines on {place['release']} have revision {current} of the shot database and this backend needs {wanted}"
        if not plan["db_migration"]:
            return f"{where}, but the full image {plan['platform']} cannot convert it: its installer is from before that"
        up = current in incoming and wanted in incoming and incoming.index(current) < incoming.index(wanted)
        known = place["revisions"]
        down = wanted in known and current in known and known.index(wanted) < known.index(current)
        if not (up or down):
            return (
                f"{where}, and neither backend knows how to convert it"
                + ("" if incoming else f": this one does not state {DB_REVISIONS}")
            )
    return None


def command_collect(args):
    collect(read_json(args.plan), args.built, args.reused, args.release, args.run_id, args.output)


# record-platform, publish


def platform_record(
    channel: str, commits: dict[str, str], lock: dict, release: str, run_id: int,
    db_revisions: list[str] = (), db_migration: bool = False,
) -> dict:
    version = (lock.get("image") or {}).get("version")
    if version != release:
        raise Stop(f"the lockfile is of image {version}, not of {release}")
    commits = dict(commits)
    for package, (_, repo) in APPS.items():
        # A branch can move between listing its commit and building it. An app
        # without a known commit counts as changed, which is always safe.
        if commits[repo] is None:
            continue
        if not made_from((lock.get("apps") or {}).get(package) or {}, commits[repo]):
            print(f"{package}: its package does not say that it was built from {commits[repo][:12]}", file=sys.stderr)
            commits[repo] = None
    return {
        "schema": SCHEMA,
        "release": release,
        "kind": "platform",
        "channel": channel,
        "platform": release,
        "run_id": run_id,
        "commits": commits,
        "payload": [],
        "lock": lock,
        "db_revisions": list(db_revisions),
        "installer": {"db_migration": db_migration},
    }


def command_record_platform(args):
    lock = read_json(args.lock)
    pin = (lock.get("apps") or {}).get(BACKEND) or {}
    backend = next((deb for deb in sorted(args.debs.rglob("*.deb")) if app_lock.sha256_of(deb) == pin.get("sha256")), None)
    if backend is None:
        raise Stop(f"{args.debs} does not hold the backend package the lockfile pins")
    record = platform_record(
        # The image is built already. A commit the listing lacks only makes the
        # next app release build that app again.
        args.channel, read_listing(args.listing, unresolved_ok=True), lock, args.release, args.run_id,
        db_revisions=db_revisions(backend), db_migration=installer_api().get("db_migration") is True,
    )
    write_json(record, args.output)


def publish(record: dict, releases: Path, now: datetime.datetime) -> Path:
    for key in ("channel", "release"):
        if not NAME.fullmatch(str(record.get(key))) or record[key] in (".", ".."):
            raise Stop(f"the record has no usable {key}: {record.get(key)!r}")
    file = releases / record["channel"] / f"{record['release']}.json"
    # With microseconds: the order of two releases is all this is used for.
    record = {**record, "published": now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    write_json(record, file)
    return file


def command_publish(args):
    print(publish(read_json(args.record), args.releases, datetime.datetime.now(datetime.timezone.utc)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("plan")
    command.add_argument("--channel", required=True)
    command.add_argument("--listing", type=Path, required=True, help="what scripts/image-fingerprint.sh listed")
    command.add_argument("--releases", type=Path, required=True, help="images/releases of the main branch")
    command.add_argument("--reused", type=Path, required=True, help="empty folder for the packages that are reused")
    command.add_argument("--output", type=Path, required=True)
    command.add_argument("--outputs", type=Path, help="also append action, build and platform to this file, as $GITHUB_OUTPUT wants them")
    command.set_defaults(run=command_plan)

    command = commands.add_parser("collect")
    command.add_argument("--plan", type=Path, required=True)
    command.add_argument("--built", type=Path, required=True, help="folder with one folder per component artifact")
    command.add_argument("--reused", type=Path, required=True)
    command.add_argument("--release", required=True)
    command.add_argument("--run-id", type=int, required=True)
    command.add_argument("--output", type=Path, required=True)
    command.set_defaults(run=command_collect)

    command = commands.add_parser("record-platform")
    command.add_argument("--channel", required=True)
    command.add_argument("--listing", type=Path, required=True)
    command.add_argument("--lock", type=Path, required=True)
    command.add_argument("--debs", type=Path, required=True, help="folder with the backend package the image installed")
    command.add_argument("--release", required=True)
    command.add_argument("--run-id", type=int, required=True)
    command.add_argument("--output", type=Path, required=True)
    command.set_defaults(run=command_record_platform)

    command = commands.add_parser("publish")
    command.add_argument("--record", type=Path, required=True)
    command.add_argument("--releases", type=Path, required=True)
    command.set_defaults(run=command_publish)

    args = parser.parse_args()
    try:
        args.run(args)
    except Stop as stop:
        print(f"ERROR: {stop}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error title=Release::{stop}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
