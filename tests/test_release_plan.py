"""plan-release.py: which apps a release carries, and which file of each.

A small stand-in for the channel keeps the records on "main" and the artifacts
of the workflow runs. Every release goes through the same steps as in CI: plan,
build what the plan asks for, collect, publish. Each build of a package gives
another file, as the real ones do.
"""

import contextlib
import datetime
import importlib.util
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("plan_release", REPO_ROOT / "plan-release.py")
PLAN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PLAN)

BACKEND, DIAL, WATCHER, WEB = "meticulous-backend", "meticulous-dial", "meticulous-watcher", "meticulous-web-ui"
PLATFORM_REPOS = ("machine", "LINUX", "DEBIAN", "RAUC")
DB_REVISION = "c4d2e9f1a7b3"


def commit(name: str, number: int) -> str:
    """A made-up commit: the number-th of an app."""
    return f"{number:02x}{name.encode().hex()}".ljust(40, "0")[:40]


def heads(**numbers) -> dict:
    """What the branches hold: commit 1 everywhere, unless said otherwise."""
    repos = [repo for _, repo in PLAN.APPS.values()]
    return {repo: commit(repo, numbers.get(repo, 1)) for repo in (*PLATFORM_REPOS, *repos)}


class Channel:
    """The records of one channel and the workflow runs behind them."""

    def __init__(self, folder: Path, name: str = "nightly"):
        self.folder = folder
        self.name = name
        self.releases = folder / "main" / "images" / "releases"
        self.runs = folder / "runs"
        self.number = 1600
        self.clock = datetime.datetime(2026, 12, 18, tzinfo=datetime.timezone.utc)
        self.builds = 0
        self.downloads = []
        self.db_revision = DB_REVISION
        self.db_revisions = []
        # Whether the installer of the full images it makes can convert the database.
        self.db_migration = True

    def version(self, repo: str, sha: str) -> str:
        return f"2.9.3-12-g{sha[:7]}" if repo == "FIRMWARE" else f"1.0.0+g{sha[:8]}"

    def build(self, package: str, repo: str, sha: str, folder: Path) -> Path:
        self.builds += 1
        control = f"Package: {package}\nVersion: {self.version(repo, sha)}\nArchitecture: arm64\n"
        control += "Maintainer: Test <test@example.com>\nDescription: test\n"
        if package == BACKEND:
            control += f"Meticulous-Db-Revision: {self.db_revision}\n"
            if self.db_revisions:
                control += f"Meticulous-Db-Revisions: {' '.join(self.db_revisions)}\n"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("./control")
            info.size = len(control)
            archive.addfile(info, io.BytesIO(control.encode()))
        members = {"debian-binary": b"2.0\n", "control.tar.gz": buffer.getvalue(), "data.tar.gz": f"build {self.builds}".encode()}
        folder.mkdir(parents=True, exist_ok=True)
        # Like CI: the Dial's file does not say its version.
        deb = folder / (f"{package}.deb" if package == DIAL else f"{package}_{self.version(repo, sha)}_arm64.deb")
        with deb.open("wb") as file:
            file.write(b"!<arch>\n")
            for name, content in members.items():
                file.write(f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(content):<10}`\n".encode())
                file.write(content + b"\n" * (len(content) % 2))
        return deb

    def next_release(self) -> tuple[str, int]:
        self.number += 1
        return f"2026M{self.number}-{self.name}", self.number * 1000

    def publish(self, record: dict) -> dict:
        self.clock += datetime.timedelta(hours=1)
        file = PLAN.publish(record, self.releases, self.clock)
        return json.loads(file.read_text())

    def platform(self, commits: dict) -> dict:
        """Build and publish a full image."""
        release, run_id = self.next_release()
        entries = {}
        for package, (component, repo) in PLAN.APPS.items():
            deb = self.build(package, repo, commits[repo], self.runs / str(run_id) / component)
            entries[package] = PLAN.app_lock.deb_entry(deb)
        lock = {
            "schema": 2,
            "release": {"version": release, "kind": "platform"},
            "image": {"version": release, "channel": self.name},
            "apps": entries,
        }
        backend = next((self.runs / str(run_id) / "backend").glob("*.deb"))
        return self.publish(PLAN.platform_record(
            self.name, commits, lock, release, run_id,
            db_revisions=PLAN.db_revisions(backend), db_migration=self.db_migration,
        ))

    def gh(self, command, **_options):
        """`gh run download <run> -R <repo> -n <artifact> -D <folder>`"""
        run_id, artifact, target = command[3], command[7], command[9]
        self.downloads.append((int(run_id), artifact))
        source = self.runs / run_id / artifact
        if not source.is_dir():
            return subprocess.CompletedProcess(command, 1, "", "no valid artifacts found to download")
        shutil.copytree(source, target)
        return subprocess.CompletedProcess(command, 0, "", "")

    def plan(self, commits: dict) -> dict:
        self.reused = Path(tempfile.mkdtemp(dir=self.folder))
        records = PLAN.read_records(self.releases / self.name)
        with contextlib.redirect_stderr(io.StringIO()):
            return PLAN.plan_release(
                self.name, records, commits, PLAN.downloader(self.reused, "owner/repo", run=self.gh)
            )

    def collect(self, plan: dict, builds=None) -> dict:
        release, run_id = self.next_release()
        built = Path(tempfile.mkdtemp(dir=self.folder))
        for package, (component, repo) in PLAN.APPS.items():
            if component in plan["build"]:
                self.build(package, repo, (builds or plan["commits"])[repo], built / component)
        output = Path(tempfile.mkdtemp(dir=self.folder))
        with contextlib.redirect_stdout(io.StringIO()):
            record = PLAN.collect(plan, built, self.reused, release, run_id, output)
        shutil.copytree(output / "app-debs", self.runs / str(run_id) / "app-debs")
        self.bundle = sorted(file.name.split("_")[0] for file in (output / "app-debs").iterdir())
        return record

    def release(self, commits: dict) -> dict:
        """Plan, build and publish an app release."""
        return self.publish(self.collect(self.plan(commits)))

    def expire(self, record: dict):
        shutil.rmtree(self.runs / str(record["run_id"]))


def checksum(record: dict, package: str) -> str:
    return record["lock"]["apps"][package]["sha256"]


class ReleaseTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.channel = Channel(Path(folder.name))


class TouchedAppsTests(ReleaseTestCase):
    def test_the_releases_of_the_design(self):
        channel = self.channel
        r0 = channel.platform(heads())
        r1 = channel.release(heads(BACKEND=2))
        self.assertEqual(r1["payload"], [BACKEND])
        r2 = channel.release(heads(BACKEND=3))
        self.assertEqual(r2["payload"], [BACKEND])
        r3 = channel.release(heads(BACKEND=3, DIAL=2))
        self.assertEqual(r3["payload"], [BACKEND, DIAL])
        # The backend did not change: the very file of R2, not another build.
        self.assertEqual(checksum(r3, BACKEND), checksum(r2, BACKEND))
        r4 = channel.release(heads(BACKEND=4, DIAL=2))
        self.assertEqual(r4["payload"], [BACKEND, DIAL])
        self.assertEqual(checksum(r4, DIAL), checksum(r3, DIAL))
        # R3's Dial was bad: the one of the image is pinned again, and stays in the bundle.
        r5 = channel.release(heads(BACKEND=4, DIAL=1))
        self.assertEqual(r5["payload"], [BACKEND, DIAL])
        self.assertEqual(channel.bundle, [BACKEND, DIAL])
        self.assertEqual(checksum(r5, DIAL), checksum(r0, DIAL))
        for record in (r1, r2, r3, r4, r5):
            self.assertEqual(record["kind"], "app")
            self.assertEqual(record["platform"], r0["release"])
            self.assertEqual(record["lock"]["image"]["version"], r0["release"])
            self.assertEqual(checksum(record, WATCHER), checksum(r0, WATCHER))

    def test_a_full_image_resets_the_list(self):
        self.channel.platform(heads())
        self.channel.release(heads(BACKEND=2, DIAL=2))
        r6 = self.channel.platform(heads(BACKEND=2, DIAL=2, LINUX=2))
        self.assertEqual(r6["payload"], [])
        after = self.channel.release(heads(BACKEND=2, DIAL=2, LINUX=2, WATCHER=2))
        self.assertEqual(after["payload"], [WATCHER])
        self.assertEqual(after["platform"], r6["release"])

    def test_every_app_that_differs_from_the_image_is_in_the_bundle(self):
        platform = self.channel.platform(heads())
        for number, change in enumerate(({"DIAL": 2}, {"WEB_APP": 2}, {"FIRMWARE": 2}, {"DIAL": 1, "WATCHER": 2}), 2):
            record = self.channel.release(heads(BACKEND=number, **change))
            differing = {p for p in PLAN.APPS if checksum(record, p) != checksum(platform, p)}
            self.assertLessEqual(differing, set(record["payload"]))
            self.assertEqual(self.channel.bundle, sorted(record["payload"]))

    def test_lists_are_kept_per_channel(self):
        self.channel.platform(heads())
        self.channel.release(heads(DIAL=2))
        beta = Channel(self.channel.folder, "beta")
        beta.number = 1700
        beta.platform(heads())
        self.assertEqual(beta.release(heads(WATCHER=2))["payload"], [WATCHER])


class DecisionTests(ReleaseTestCase):
    def test_nothing_changed(self):
        self.channel.platform(heads())
        self.assertEqual(self.channel.plan(heads())["action"], "nothing")
        self.channel.release(heads(DIAL=2))
        plan = self.channel.plan(heads(DIAL=2))
        self.assertEqual((plan["action"], plan["build"]), ("nothing", []))

    def test_a_platform_change_alone_releases_nothing(self):
        self.channel.platform(heads())
        plan = self.channel.plan(heads(LINUX=2, machine=2))
        self.assertEqual(plan["action"], "nothing")
        self.assertEqual(plan["waiting"], ["LINUX", "machine"])
        self.assertIn("only a full image brings it to the machines: LINUX, machine", PLAN.describe(plan))

    def test_a_platform_change_never_turns_an_app_release_into_a_full_image(self):
        self.channel.platform(heads())
        plan = self.channel.plan(heads(LINUX=2, BACKEND=2))
        self.assertEqual((plan["action"], plan["build"], plan["waiting"]), ("release", ["backend"], ["LINUX"]))
        record = self.channel.collect(plan)
        self.assertEqual(record["kind"], "app")
        self.assertNotIn("LINUX", record["commits"])

    def test_only_what_changed_is_built(self):
        self.channel.platform(heads())
        self.channel.release(heads(BACKEND=2))
        plan = self.channel.plan(heads(BACKEND=2, DIAL=2, WEB_APP=2))
        self.assertEqual(plan["build"], ["dial", "web"])
        self.assertEqual(plan["payload"], [BACKEND, DIAL, WEB])

    def test_a_channel_without_a_full_image_stops(self):
        with self.assertRaisesRegex(PLAN.Stop, "no full image of 'nightly' is recorded"):
            self.channel.plan(heads(DIAL=2))

    def test_an_image_that_takes_no_app_bundles_stops(self):
        record = self.channel.platform(heads())
        record["lock"]["apps"][DIAL] = PLAN.app_lock.plain_entry(DIAL, installed=True)
        self.channel.publish(record)
        with self.assertRaisesRegex(PLAN.Stop, "no package of meticulous-dial"):
            self.channel.plan(heads(DIAL=2))

    def test_a_branch_that_moved_during_the_build_stops(self):
        self.channel.platform(heads())
        plan = self.channel.plan(heads(DIAL=2))
        with self.assertRaisesRegex(PLAN.Stop, "its branch moved while this run was building"):
            self.channel.collect(plan, builds=heads(DIAL=3))

    def test_going_back_to_an_older_image(self):
        first = self.channel.platform(heads())
        old = self.channel.release(heads(DIAL=2))
        self.channel.platform(heads(DIAL=2, LINUX=2))
        self.channel.publish(first)
        # Its app releases were withdrawn, so what the branches hold is released again ...
        again = self.channel.release(heads(DIAL=2))
        self.assertEqual(again["platform"], first["release"])
        # ... from the file the machines on that image may already have.
        self.assertEqual(checksum(again, DIAL), checksum(old, DIAL))


class ReuseTests(ReleaseTestCase):
    def test_a_package_that_is_gone_is_built_again_and_only_that_one(self):
        self.channel.platform(heads())
        first = self.channel.release(heads(BACKEND=2))
        second = self.channel.release(heads(BACKEND=2, DIAL=2))
        self.channel.expire(first)
        self.channel.expire(second)
        plan = self.channel.plan(heads(BACKEND=2, DIAL=3))
        self.assertEqual(plan["action"], "release")
        self.assertEqual(plan["build"], ["backend", "dial"])
        self.assertEqual(plan["apps"][BACKEND], {"from": "build", "again": second["release"]})
        self.assertIn(f"built again: the file of {second['release']} is no longer available", PLAN.describe(plan))
        third = self.channel.publish(self.channel.collect(plan))
        self.assertEqual(third["lock"]["apps"][BACKEND]["version"], second["lock"]["apps"][BACKEND]["version"])
        self.assertNotEqual(checksum(third, BACKEND), checksum(second, BACKEND))
        # From here on it is the new file that is passed on.
        fourth = self.channel.release(heads(BACKEND=2, DIAL=4))
        self.assertEqual(checksum(fourth, BACKEND), checksum(third, BACKEND))

    def test_an_earlier_run_is_used_when_the_latest_is_gone(self):
        self.channel.platform(heads())
        first = self.channel.release(heads(BACKEND=2))
        second = self.channel.release(heads(BACKEND=2, DIAL=2))
        self.channel.expire(second)
        plan = self.channel.plan(heads(BACKEND=2, DIAL=3))
        self.assertEqual(plan["build"], ["dial"])
        self.assertEqual(plan["apps"][BACKEND]["release"], first["release"])

    def test_every_release_keeps_all_its_packages(self):
        self.channel.platform(heads())
        first = self.channel.release(heads(BACKEND=2))
        self.channel.release(heads(BACKEND=2, DIAL=2))
        self.channel.expire(first)
        self.assertEqual(self.channel.plan(heads(BACKEND=2, DIAL=3))["build"], ["dial"])

    def test_a_file_that_is_not_the_recorded_one_is_not_used(self):
        self.channel.platform(heads())
        first = self.channel.release(heads(BACKEND=2))
        deb = next((self.channel.runs / str(first["run_id"]) / "app-debs").iterdir())
        deb.write_bytes(deb.read_bytes() + b"\n")
        self.assertEqual(self.channel.plan(heads(BACKEND=2, DIAL=2))["build"], ["backend", "dial"])

    def test_an_artifact_is_downloaded_once(self):
        self.channel.platform(heads())
        self.channel.release(heads(BACKEND=2, DIAL=2))
        self.channel.downloads.clear()
        self.channel.plan(heads(BACKEND=2, DIAL=2, WATCHER=2))
        self.assertEqual(len(self.channel.downloads), 1)

    def test_nothing_is_downloaded_when_nothing_is_released(self):
        self.channel.platform(heads())
        self.channel.release(heads(BACKEND=2))
        self.channel.downloads.clear()
        self.channel.plan(heads(BACKEND=2))
        self.assertEqual(self.channel.downloads, [])


class DatabaseTests(ReleaseTestCase):
    """A release whose backend needs another revision of the shot database."""

    A, B, C = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"

    def backend(self, revision, *revisions):
        """What the backend built from now on needs and knows."""
        self.channel.db_revision, self.channel.db_revisions = revision, list(revisions)

    def setUp(self):
        super().setUp()
        self.backend(self.A, self.A)
        self.channel.platform(heads())

    def test_up_to_a_newer_database(self):
        self.backend(self.B, self.A, self.B)
        record = self.channel.release(heads(BACKEND=2))
        self.assertEqual(record["lock"]["apps"][BACKEND]["db_revision"], self.B)
        self.assertEqual(record["db_revisions"], [self.A, self.B])

    def test_back_down_through_the_backend_the_machines_run(self):
        self.backend(self.B, self.A, self.B)
        self.channel.release(heads(BACKEND=2))
        # Back to the image's own backend, which knows nothing of B: the
        # backend of the release before converts the database on its way out.
        record = self.channel.release(heads())
        self.assertEqual(record["lock"]["apps"][BACKEND]["db_revision"], self.A)

    def test_an_image_whose_installer_cannot_convert_stops(self):
        self.channel.db_migration = False
        self.channel.platform(heads())
        self.backend(self.B, self.A, self.B)
        with self.assertRaisesRegex(PLAN.Stop, "cannot convert it: its installer is from before that"):
            self.channel.release(heads(BACKEND=2))

    def test_a_backend_that_does_not_state_what_it_knows_stops(self):
        self.backend(self.B)
        with self.assertRaisesRegex(PLAN.Stop, "does not state Meticulous-Db-Revisions"):
            self.channel.release(heads(BACKEND=2))

    def test_every_release_a_machine_may_run_counts(self):
        self.backend(self.B, self.A, self.B)
        self.channel.release(heads(BACKEND=2))
        # Fine from B, but machines still on the image have A.
        self.backend(self.C, self.B, self.C)
        with self.assertRaisesRegex(PLAN.Stop, f"machines on 2026M1601-nightly have revision {self.A}"):
            self.channel.release(heads(BACKEND=3))

    def test_a_machine_on_an_app_release_counts_too(self):
        self.backend(self.B, self.A, self.B)
        r1 = self.channel.release(heads(BACKEND=2))
        # Fine from the image's A, but machines on r1 have B.
        self.backend(self.C, self.A, self.C)
        with self.assertRaisesRegex(PLAN.Stop, f"machines on {r1['release']} have revision {self.B}"):
            self.channel.release(heads(BACKEND=3))

    def test_knowing_both_revisions_is_not_enough_the_order_counts(self):
        plan = {"platform": "P", "db_migration": True, "databases": [{"release": "P", "revision": self.B, "revisions": []}]}
        self.assertIsNone(PLAN.database_problem(plan, self.C, [self.B, self.C]))
        self.assertRegex(PLAN.database_problem(plan, self.A, [self.A, self.B]), "neither backend knows")

    def test_the_same_revision_needs_nothing(self):
        self.channel.db_migration = False
        self.channel.platform(heads())
        self.backend(self.A)
        self.channel.release(heads(BACKEND=2))

    def test_a_full_image_records_what_its_installer_can_do(self):
        self.assertIsInstance(PLAN.installer_api(), dict)
        self.assertEqual(PLAN.read_records(self.channel.releases / "nightly")[0]["db_revisions"], [self.A])


class RecordTests(ReleaseTestCase):
    def test_the_commit_in_every_kind_of_version(self):
        sha = "7235067a2b80d279cc43a911cd2b85a0266e48de"
        for version in ("1.0.0+g7235067a", "1.105.1+1853.g7235067a", "2.9.3-12-g7235067"):
            self.assertTrue(PLAN.made_from({"version": version}, sha), version)
        for version in ("1.0.0+g7235067b", "1.0.0", "", None):
            self.assertFalse(PLAN.made_from({"version": version}, sha), version)

    def test_an_image_built_from_a_newer_commit_than_listed(self):
        record = self.channel.platform(heads())
        with contextlib.redirect_stderr(io.StringIO()):
            record = PLAN.platform_record("nightly", heads(DIAL=2), record["lock"], record["release"], record["run_id"])
        self.channel.publish(record)
        self.assertIsNone(record["commits"]["DIAL"])
        # Unknown counts as changed.
        self.assertEqual(self.channel.plan(heads(DIAL=2))["build"], ["dial"])

    def test_the_lockfile_must_be_of_that_image(self):
        record = self.channel.platform(heads())
        with self.assertRaisesRegex(PLAN.Stop, "not of 2026M9-nightly"):
            PLAN.platform_record("nightly", heads(), record["lock"], "2026M9-nightly", 1)

    def test_a_record_cannot_leave_its_folder(self):
        for wrong in ({"channel": "../x", "release": "a"}, {"channel": "nightly", "release": ".."}):
            with self.assertRaises(PLAN.Stop):
                PLAN.publish(wrong, self.channel.releases, self.channel.clock)

    def test_reads_what_the_fingerprint_script_lists(self):
        lines = ["image=nightly", f"machine={'a' * 40}"]
        lines += [f"repo={repo} url=git@github.com:x/y branch=nightly rev={sha}" for repo, sha in heads().items() if repo != "machine"]
        listing = self.channel.folder / "listing"
        listing.write_text("\n".join(lines) + "\n")
        commits = PLAN.read_listing(listing)
        self.assertEqual(commits["machine"], "a" * 40)
        self.assertEqual(commits["DIAL"], commit("DIAL", 1))
        listing.write_text("\n".join(lines).replace(commit("DIAL", 1), "unresolved-1-2"))
        with self.assertRaisesRegex(PLAN.Stop, "meticulous-dial"):
            PLAN.read_listing(listing)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(PLAN.read_listing(listing, unresolved_ok=True)["DIAL"])

    def test_a_full_image_whose_listing_lacks_a_commit_is_recorded(self):
        record = self.channel.platform(heads())
        commits = {**heads(), "DIAL": None}
        with contextlib.redirect_stderr(io.StringIO()):
            record = PLAN.platform_record("nightly", commits, record["lock"], record["release"], record["run_id"])
        self.channel.publish(record)
        self.assertIsNone(record["commits"]["DIAL"])
        # Unknown counts as changed.
        self.assertEqual(self.channel.plan(heads())["build"], ["dial"])

    def test_a_damaged_record_stops(self):
        self.channel.platform(heads())
        (self.channel.releases / "nightly" / "2026M9999-nightly.json").write_text('{"schema": 1}')
        with self.assertRaisesRegex(PLAN.Stop, "not a release record"):
            self.channel.plan(heads(DIAL=2))


if __name__ == "__main__":
    unittest.main()
