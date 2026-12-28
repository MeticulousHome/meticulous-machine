"""misc/hawkbit-upload.py and app releases, against a hawkBit in memory.

Every test runs the script itself, with the arguments CI gives it.
"""

import contextlib
import io
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_hawkbit import Fleet, parse_query  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / "misc" / "hawkbit-upload.py"
OLD, P1, P2 = "2026M1500-nightly", "2026M1631-nightly", "2026M1650-nightly"
A1, A2, A3 = "2026M1640-nightly", "2026M1641-nightly", "2026M1655-nightly"


class AppReleaseTestCase(unittest.TestCase):
    def setUp(self):
        self.fleet = Fleet()
        self.addCleanup(self.fleet.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.platform_of = {}

    def machine(self, name, channel="nightly", **attributes):
        self.fleet.machine(name, update_channel=channel, boot_mode="emmc", **attributes)

    def upload(self, bundle, kind, module, version, channel, *options):
        file = self.folder / bundle
        file.write_bytes(b"bundle")
        arguments = [
            str(SCRIPT), "127.0.0.1", str(self.fleet.port), str(file), "user", "password",
            f"{channel} {kind}", f"{channel} {module}", version, channel, "emmc", *options,
        ]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", arguments), mock.patch("time.sleep"), contextlib.redirect_stdout(output):
            try:
                runpy.run_path(str(SCRIPT), run_name="__main__")
                status = 0
            except SystemExit as stop:
                status = stop.code or 0
        self.output = output.getvalue()
        return status

    def platform(self, version, *options, channel="nightly"):
        return self.upload(f"rauc_meticulous_emmc_{channel}_{version}.raucb", "EMMC", "Rootfs EMMC", version, channel, *options)

    def app(self, version, platform, *options, channel="nightly"):
        self.platform_of[version] = platform
        return self.upload(
            f"rauc_meticulous_app_{version}.raucb", "App", "App Bundle", version, channel, "--platform", platform, *options
        )

    def filter(self, words):
        return next(entry for entry in self.fleet.filters.values() if words in entry["name"])

    def hand_out(self):
        self.fleet.reconcile()

    def releases(self, name):
        return sorted(entry["version"] for entry in self.fleet.sets.values() if entry["name"] == name)

    def update(self, name):
        """The machine installs what it is given until nothing more comes."""
        installed = []
        for _ in range(5):
            self.hand_out()
            if not self.fleet.open_actions(name):
                return installed
            installed.append(self.fleet.install(name, self.platform_of))
        raise AssertionError(f"{name} never comes to rest: {installed}")


class PublishTests(AppReleaseTestCase):
    def test_one_set_with_one_module_and_one_artifact(self):
        self.assertEqual(self.platform(P1), 0)
        self.assertEqual(self.app(A1, P1), 0)
        release = next(entry for entry in self.fleet.sets.values() if entry["version"] == A1)
        self.assertEqual(release["name"], "nightly App")
        self.assertFalse(release["requiredMigrationStep"])
        self.assertEqual([module["name"] for module in release["modules"]], ["nightly App Bundle"])
        self.assertEqual(
            [artifact["filename"] for artifact in release["modules"][0]["artifacts"]],
            [f"rauc_meticulous_app_{A1}.raucb"],
        )

    def test_the_full_image_is_a_required_migration_step(self):
        self.platform(P1)
        self.assertTrue(next(entry for entry in self.fleet.sets.values() if entry["version"] == P1)["requiredMigrationStep"])

    def test_the_four_filters(self):
        self.platform(P1)
        self.app(A1, P1)
        for name, installed in (("on", P1), ("old", "2026M1500-nightly"), ("silent", None)):
            self.machine(name, **({"installed_version": installed} if installed else {}))
        self.machine("elsewhere", channel="beta", installed_version=P1)
        app, platform = self.filter("app release for its system"), self.filter("needs the latest version assigned")
        unreported = self.filter("does not report its version")
        self.assertEqual(self.fleet.matching(app["query"]), ["on"])
        self.assertEqual(self.fleet.matching(platform["query"]), ["old"])
        self.assertEqual(self.fleet.matching(unreported["query"]), ["silent"])
        self.assertEqual(unreported["autoAssignDistributionSet"], platform["autoAssignDistributionSet"])
        self.assertEqual(self.fleet.sets[app["autoAssignDistributionSet"]]["version"], A1)
        # The full image, as the catch-up set of the app release.
        image = next(entry for entry in self.fleet.sets.values() if entry["version"] == P1)
        given = self.fleet.sets[platform["autoAssignDistributionSet"]]
        self.assertEqual((given["name"], given["version"]), ("nightly EMMC Catch-up", A1))
        self.assertEqual(given["modules"], image["modules"])
        self.assertEqual(self.fleet.matching(self.filter("went back from the latest version")["query"]), [])

    def test_no_rollout_no_cancelling_no_purging(self):
        self.machine("waiting", installed_version="2026M1500-nightly")
        self.platform(P1)
        self.fleet.reconcile()
        waiting = [action["id"] for action in self.fleet.open_actions("waiting")]
        rollouts = dict(self.fleet.rollouts)
        self.fleet.writes.clear()
        versions = [f"2026M{number}-nightly" for number in range(1700, 1706)]
        for version in versions:
            self.assertEqual(self.app(version, P1), 0)
        self.assertEqual(self.fleet.rollouts, rollouts)
        self.assertEqual([action["id"] for action in self.fleet.open_actions("waiting")], waiting)
        self.assertEqual(self.releases("nightly App"), versions)
        self.assertFalse([write for write in self.fleet.writes if "actions" in write or "rollouts" in write])

    def test_retention_counts_full_images_only(self):
        for number in range(1601, 1606):
            self.platform(f"2026M{number}-nightly")
            self.app(f"2026M{number}5-nightly", f"2026M{number}-nightly")
        self.assertEqual(self.releases("nightly EMMC"), [f"2026M{number}-nightly" for number in (1603, 1604, 1605)])
        self.assertEqual(len(self.releases("nightly App")), 5)

    def test_finds_everything_when_there_is_more_than_one_page(self):
        self.fleet.longest_page = 5
        self.platform(P1)
        for number in range(12):
            self.app(f"2026M{2000 + number}-nightly", P1)
        self.platform(P2)
        # Published again: the image is past the first page and must be found, not uploaded.
        self.fleet.writes.clear()
        self.assertEqual(self.platform(P2), 0)
        self.assertIn("already exists", self.output)
        self.assertNotIn("POST /rest/v1/distributionsets", self.fleet.writes)

    def test_refuses_a_release_for_another_platform(self):
        self.platform(P1)
        self.platform(P2)
        self.fleet.writes.clear()
        for options in ((), ("--distribution-only",), ("--dry-run",)):
            self.assertEqual(self.app(A1, P1, *options), 1)
            self.assertIn(f"hands out {P2}", self.output)
        self.assertEqual(self.fleet.writes, [])

    def test_refuses_a_channel_without_a_full_image(self):
        self.assertEqual(self.app(A1, P1), 1)
        self.assertEqual(self.fleet.writes, [])

    def test_a_dry_run_changes_nothing(self):
        self.machine("mine", installed_version=P1)
        self.platform(P1)
        self.fleet.writes.clear()
        self.assertEqual(self.app(A1, P1, "--dry-run"), 0)
        self.assertEqual(self.platform(P2, "--dry-run"), 0)
        self.assertEqual(self.fleet.writes, [])

    def test_an_assignment_that_fails_is_an_error(self):
        self.platform(P1)
        handle = self.fleet.handle

        def refuse(method, path, parameters, body):
            if method == "POST" and path[-1] == "autoAssignDS":
                raise ValueError("no")
            return handle(method, path, parameters, body)

        with mock.patch.object(self.fleet, "handle", refuse):
            self.assertEqual(self.app(A1, P1), 1)


class HeldReleaseTests(AppReleaseTestCase):
    def test_a_held_release_reaches_nobody_until_it_is_released(self):
        self.machine("customer", installed_version=P1)
        self.platform(P1)
        self.assertEqual(self.app(A1, P1, "--distribution-only"), 0)
        self.assertEqual(self.releases("nightly App"), [A1])
        self.assertEqual(self.fleet.reconcile(), [])
        self.fleet.writes.clear()
        self.assertEqual(self.app(A1, P1), 0)
        self.assertNotIn("POST /rest/v1/softwaremodules", self.fleet.writes)
        self.assertEqual(self.releases("nightly App"), [A1])
        self.assertEqual(self.fleet.reconcile(), [("customer", A1)])

    def test_the_release_before_it_stays_out_meanwhile(self):
        self.machine("customer", installed_version=P1)
        self.platform(P1)
        self.app(A1, P1)
        self.app(A2, P1, "--distribution-only")
        self.assertEqual(self.fleet.reconcile(), [("customer", A1)])


class JourneyTests(AppReleaseTestCase):
    def test_a_machine_that_is_new_to_the_channel_takes_two_steps(self):
        self.platform(P1)
        self.app(A1, P1)
        self.app(A2, P1)
        self.machine("new", installed_version="2026M1500-stable")
        self.assertEqual(self.update("new"), [P1, A2])

    def test_so_does_one_that_does_not_report_its_version(self):
        self.platform(P1)
        self.machine("silent")
        self.assertEqual(self.update("silent"), [P1])  # the new image reports its version
        self.app(A1, P1)
        self.machine("silent too")
        self.assertEqual(self.update("silent"), [A1])
        self.assertEqual(self.update("silent too"), [P1, A1])

    def test_no_full_image_is_handed_out_while_the_rollout_is_replaced(self):
        """hawkBit gives a filter's set to a machine whose action the rollout's replacement
        cancelled, if it is another set than the cancelled one: a catch-up set is."""
        self.machine("customer", installed_version=P1)  # so that the rollout has groups
        self.platform(P1)
        self.app(A1, P1)
        handle = self.fleet.handle
        for image, kept in ((P1, {"app release for its system"}), (P2, set())):
            with self.subTest(image):
                seen = set()

                def watch(method, path, parameters, body):
                    if (method, path[-1]) == ("POST", "rollouts"):
                        seen.update(
                            entry["name"].rsplit(", ", 1)[1] for entry in self.fleet.filters.values()
                            if entry.get("autoAssignDistributionSet")
                        )
                    return handle(method, path, parameters, body)

                with mock.patch.object(self.fleet, "handle", watch):
                    self.assertEqual(self.platform(image), 0)
                self.assertEqual(seen, kept)

    def test_one_app_release_after_another(self):
        self.platform(P1)
        self.machine("mine", installed_version=P1)
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        self.app(A2, P1)
        self.assertEqual(self.update("mine"), [A2])
        self.assertEqual(self.update("mine"), [])

    def test_a_machine_with_an_app_release_waits_for_its_turn_in_the_rollout(self):
        self.platform(P1)
        self.machine("mine", installed_version=P1)
        self.app(A1, P1)
        self.update("mine")
        self.platform(P2)
        # Not from the filter, and not the old app release again either.
        self.assertEqual(self.update("mine"), [])
        image = next(entry["id"] for entry in self.fleet.sets.values() if entry["version"] == P2)
        self.fleet.assign("mine", image)  # what the rollout does when its group starts
        self.assertEqual(self.fleet.install("mine"), P2)
        self.app(A3, P2)
        self.assertEqual(self.update("mine"), [A3])

    def test_a_new_image_withdraws_the_app_release_of_the_old_one(self):
        self.platform(P1)
        self.app(A1, P1)
        self.machine("late", installed_version=P1)
        self.platform(P2)
        self.assertNotIn("autoAssignDistributionSet", self.filter("app release for its system"))
        self.assertNotIn(("late", A1), self.fleet.reconcile())

    def test_uploading_the_same_image_again_keeps_its_app_release(self):
        self.platform(P1)
        self.app(A1, P1)
        self.platform(P1)
        self.assertIn("autoAssignDistributionSet", self.filter("app release for its system"))

    def test_uploading_an_earlier_image_again_does_not_bring_back_its_app_release(self):
        self.platform(P1)
        self.app(A1, P1)
        self.platform(P2)
        self.assertEqual(self.platform(P1), 0)
        self.assertNotIn("Keeping", self.output)
        self.assertIn(f"hands out no app release for {P1}", self.output)
        self.assertNotIn("autoAssignDistributionSet", self.filter("app release for its system"))

    def test_a_platform_filter_from_before_app_releases_is_brought_up_to_date(self):
        self.platform(P1)
        platform = self.filter("needs the latest version assigned")
        platform["query"] = (
            'attribute.update_channel == "nightly" and attribute.boot_mode == "emmc"'
            f' and assignedDS.name != "nightly EMMC" and assignedDS.version != "{P1}" and installedDS.version != "{P1}"'
        )
        self.machine("mine", installed_version=P1)
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        self.assertEqual(self.fleet.matching(self.filter("needs the latest version assigned")["query"]), [])
        self.assertEqual(len([f for f in self.fleet.filters.values() if "needs the latest" in f["name"]]), 1)

    def test_channels_do_not_touch_each_other(self):
        self.platform(P1)
        self.app(A1, P1)
        self.platform("2026M1632-beta", channel="beta")
        self.machine("switched", channel="beta", installed_version=P1)
        self.assertEqual(self.update("switched"), ["2026M1632-beta"])
        self.assertIn("autoAssignDistributionSet", self.filter("app release for its system"))

    def test_machines_with_app_releases_are_not_listed_as_behind(self):
        self.platform(P1)
        self.app(A1, P1)
        self.machine("mine", installed_version=P1)
        self.update("mine")
        self.platform(P1)
        self.assertEqual(self.fleet.matching(self.filter("has not installed the latest version")["query"]), [])


class WentBackTests(AppReleaseTestCase):
    """A machine that took the full image and then runs the older one again."""

    def setUp(self):
        super().setUp()
        self.platform(P1)
        self.machine("mine", installed_version=OLD)
        self.assertEqual(self.update("mine"), [P1])

    def running(self):
        return self.fleet.targets["mine"]["attributes"]["installed_version"]

    def test_it_is_left_alone_until_the_next_release(self):
        self.fleet.go_back("mine")
        self.assertEqual(self.update("mine"), [])
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [P1, A1])

    def test_every_release_brings_it_back_once(self):
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        for release in (A2, A3):
            self.fleet.go_back("mine")
            self.assertEqual(self.update("mine"), [])
            self.assertEqual(self.running(), OLD)
            self.app(release, P1)
            self.assertEqual(self.update("mine"), [P1, release])

    def test_it_may_go_back_before_it_takes_the_app_release(self):
        self.fleet.go_back("mine")
        for release in (A1, A2):
            self.app(release, P1)
            self.hand_out()
            self.assertEqual(self.fleet.install("mine"), P1)
            self.fleet.go_back("mine")
            self.assertEqual(self.update("mine"), [])
            self.assertEqual(self.running(), OLD)

    def test_a_held_release_does_not_bring_it_back(self):
        self.fleet.go_back("mine")
        self.app(A1, P1, "--distribution-only")
        self.assertEqual(self.update("mine"), [])
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [P1, A1])

    def test_an_install_that_fails_is_tried_again(self):
        for release, before in ((A1, None), (A2, A1)):
            with self.subTest(last_installed=before or P1):
                self.fleet.go_back("mine")
                self.app(release, P1)
                self.hand_out()
                self.fleet.fail("mine")
                self.fleet.reconcile()
                self.assertEqual(self.fleet.install("mine"), P1)
                self.assertEqual(self.update("mine"), [release])

    def test_another_image_given_by_hand_stays(self):
        self.app(A1, P1)
        self.update("mine")
        self.platform(P2, "--distribution-only")
        self.fleet.assign("mine", next(entry["id"] for entry in self.fleet.sets.values() if entry["version"] == P2))
        self.fleet.install("mine")
        self.app(A2, P1)
        self.assertEqual(self.update("mine"), [])
        self.assertEqual(self.running(), P2)

    def test_the_next_image_comes_in_its_turn(self):
        self.app(A1, P1)
        self.fleet.go_back("mine")
        self.hand_out()  # the image is on its way again when the next one is uploaded
        self.platform(P2)
        self.assertNotIn("autoAssignDistributionSet", self.filter("went back from the latest version"))
        self.assertEqual(self.update("mine"), [])

    def test_after_the_next_image_nobody_is_taken_back(self):
        self.app(A1, P1)
        self.update("mine")
        left_over = dict(self.filter("went back from the latest version"))
        self.platform(P2)
        self.fleet.filters[left_over["id"]].update(left_over)  # as if it had not been withdrawn
        self.fleet.assign("mine", self.filter("needs the latest version assigned")["autoAssignDistributionSet"])
        self.assertEqual(self.update("mine"), [P2])
        self.app(A3, P2)
        self.assertEqual(self.update("mine"), [A3])

    def test_uploading_the_same_image_again_keeps_it(self):
        self.app(A1, P1)
        handed_out = [dict(self.filter(words)) for words in ("needs the latest", "went back from")]
        self.assertEqual(self.platform(P1), 0)
        self.assertEqual([self.filter(words) for words in ("needs the latest", "went back from")], handed_out)
        self.fleet.go_back("mine")
        self.assertEqual(self.update("mine"), [P1, A1])

    def test_going_back_while_the_app_release_is_open(self):
        """The installer refuses the app release, and hawkBit then forgets it was given:
        the image comes once more, but not over and over."""
        for release in (A1, A2):
            with self.subTest(release=release):
                self.app(release, P1)
                self.hand_out()
                self.fleet.go_back("mine")
                self.fleet.fail("mine")
                self.assertEqual(self.update("mine"), [P1, release])
        self.app(A3, P1)
        self.hand_out()
        self.fleet.go_back("mine")
        self.fleet.fail("mine")
        self.hand_out()
        self.assertEqual(self.fleet.install("mine"), P1)
        for _ in range(3):
            self.hand_out()
            self.fleet.go_back("mine")
            self.fleet.fail("mine")
            self.assertEqual(self.update("mine"), [])
            self.fleet.go_back("mine")

    def test_a_machine_with_the_image_in_its_other_slot_gets_it_once(self):
        """Back from another channel, say. Before it restarts it looks like a machine that
        went back."""
        self.app(A1, P1)
        self.machine("back", installed_version=OLD, backup_version=P1)
        self.hand_out()
        self.assertEqual(self.fleet.install("back", restart=False), P1)
        self.assertEqual(self.fleet.targets["back"]["attributes"]["installed_version"], OLD)
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("back"), [])
        self.fleet.restart("back")
        self.assertEqual(self.update("back"), [A1])

    def test_a_machine_that_waits_for_the_image_gets_it_once(self):
        """It is off, say. hawkBit itself gives a filter's set to a machine that has another
        one open, and does not cancel either: both are full images."""
        self.machine("back", installed_version=OLD, backup_version=P1)
        self.hand_out()  # the image itself
        self.app(A1, P1)
        self.machine("new", installed_version=OLD)
        self.hand_out()  # the catch-up set of A1
        self.app(A2, P1)
        self.hand_out()
        for name in ("back", "new"):
            with self.subTest(name):
                self.assertEqual(len(self.fleet.open_actions(name)), 1)

    def catch_up_set(self, release):
        return next(
            entry for entry in self.fleet.sets.values()
            if (entry["name"], entry["version"]) == ("nightly EMMC Catch-up", release)
        )

    def assert_image_without_catch_up(self, why):
        self.assertIn(f"Warning: there is no usable catch-up set for app release {A1}: nightly EMMC Catch-up:{A1} {why}", self.output)
        given = self.fleet.sets[self.filter("needs the latest version assigned")["autoAssignDistributionSet"]]
        self.assertEqual((given["name"], given["version"]), ("nightly EMMC", P1))
        self.assertIn("autoAssignDistributionSet", self.filter("app release for its system"))
        self.assertNotIn("autoAssignDistributionSet", self.filter("went back from the latest version"))

    def test_a_catch_up_set_that_was_deleted_is_not_made_again(self):
        self.app(A1, P1)
        self.fleet.go_back("mine")
        self.assertEqual(self.update("mine"), [P1, A1])  # it was handed out: hawkBit keeps its name
        self.fleet.go_back("mine")
        catch_up = self.catch_up_set(A1)
        self.fleet.handle("DELETE", ["rest", "v1", "distributionsets", str(catch_up["id"])], {}, b"")
        # hawkBit took it off the filters too, and the channel hands out no image.
        for upload in (lambda: self.platform(P1), lambda: self.app(A1, P1)):
            self.assertEqual(upload(), 0)
            self.assert_image_without_catch_up("was deleted after it was handed out")
            self.assertEqual(self.update("mine"), [])
        self.assertEqual(self.app(A2, P1), 0)
        self.assertEqual(self.update("mine"), [P1, A2])

    def test_a_catch_up_set_for_an_earlier_upload_of_the_image_is_named(self):
        module = self.fleet.create(
            "softwaremodules", self.fleet.modules, {"name": "nightly Rootfs EMMC", "version": "earlier", "type": "os"}
        )
        self.fleet.create(
            "distributionsets", self.fleet.sets,
            {"name": "nightly EMMC Catch-up", "version": A1, "modules": [{"id": module["id"]}], "type": "os"},
        )
        self.fleet.go_back("mine")
        self.assertEqual(self.app(A1, P1), 0)
        self.assert_image_without_catch_up("exists with the bundle of an earlier upload of the image")
        self.assertEqual(self.update("mine"), [])

    def test_an_invalidated_catch_up_set_is_not_handed_out(self):
        self.app(A1, P1)
        self.fleet.invalidate(self.catch_up_set(A1)["id"])
        self.fleet.go_back("mine")
        for upload in (lambda: self.platform(P1), lambda: self.app(A1, P1)):
            self.assertEqual(upload(), 0)
            self.assert_image_without_catch_up("is invalidated")
            self.assertEqual(self.update("mine"), [])

    def test_a_new_image_stops_when_the_went_back_filter_cannot_be_withdrawn(self):
        self.app(A1, P1)
        handle = self.fleet.handle

        def refuse(method, path, parameters, body):
            if method == "DELETE" and path[-1] == "autoAssignDS":
                raise ValueError("no")
            return handle(method, path, parameters, body)

        with mock.patch.object(self.fleet, "handle", refuse):
            self.assertEqual(self.platform(P2), 1)
        self.assertIn("The rollout and the open actions are left as they were", self.output)
        image = next(entry["id"] for entry in self.fleet.sets.values() if entry["version"] == P2)
        self.assertNotIn(image, [rollout["distributionSetId"] for rollout in self.fleet.rollouts.values()])
        self.assertEqual(
            self.filter("needs the latest version assigned")["autoAssignDistributionSet"], self.catch_up_set(A1)["id"]
        )

    def test_it_is_the_same_bundle(self):
        self.fleet.writes.clear()
        self.app(A1, P1)
        image, again = (
            next(entry for entry in self.fleet.sets.values() if entry["name"] == name)
            for name in ("nightly EMMC", "nightly EMMC Catch-up")
        )
        self.assertEqual(again["modules"], image["modules"])
        self.assertTrue(again["requiredMigrationStep"])
        self.assertEqual(self.fleet.writes.count("POST /rest/v1/softwaremodules"), 1)  # the app bundle
        self.app(A1, P1)
        self.assertEqual(self.releases("nightly EMMC Catch-up"), [A1])

    def test_retention_keeps_every_bundle_that_is_needed(self):
        for number in range(1701, 1707):
            image = f"2026M{number}-nightly"
            self.platform(image, *(["--distribution-only"] if number == 1705 else []))
            self.assertNotIn("Error", self.output)
            if number != 1705:
                self.app(f"2026M{number}1-nightly", image)
                self.app(f"2026M{number}2-nightly", image)
        self.assertEqual(self.releases("nightly EMMC"), [f"2026M{number}-nightly" for number in (1704, 1705, 1706)])
        self.assertEqual(
            self.releases("nightly EMMC Catch-up"), [f"2026M{number}-nightly" for number in (17041, 17042, 17061, 17062)]
        )
        for entry in self.fleet.sets.values():
            self.assertTrue(entry["modules"][0]["artifacts"], f"{entry['name']} {entry['version']} has no bundle")

    def test_a_machine_that_did_not_restart_yet_does_not_get_it_twice(self):
        self.machine("late", installed_version=OLD, backup_version="2026M1400-nightly")
        self.hand_out()
        self.assertEqual(self.fleet.install("late", restart=False), P1)
        self.app(A1, P1)
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("late"), [])

    def test_a_dry_run_names_it(self):
        self.fleet.go_back("mine")
        self.fleet.writes.clear()
        self.assertEqual(self.app(A1, P1, "--dry-run"), 0)
        self.assertIn(f"went back and would get {P1} again: 1", self.output)
        self.assertEqual(self.fleet.writes, [])


class WaitingGroupTests(AppReleaseTestCase):
    """Groups of the rollout that have not started yet: each of their machines holds a
    scheduled action for the image, which hawkBit starts with the group unless the machine
    was given that very set last."""

    def setUp(self):
        super().setUp()
        self.fleet.waiting_groups = True

    def given(self, words):
        entry = self.filter(words)
        if "autoAssignDistributionSet" not in entry:
            return None
        release = self.fleet.sets[entry["autoAssignDistributionSet"]]
        return release["name"], release["version"]

    def test_an_app_release_leaves_the_image_to_the_groups(self):
        self.machine("factory", installed_version=OLD)  # new to the channel, in a group
        self.platform(P1)
        self.app(A1, P1)
        self.assertIn(f"Groups of rollout 'rauc_meticulous_emmc_nightly_{P1}.raucb' of {P1} have not started", self.output)
        for words in ("needs the latest version assigned", "does not report its version"):
            self.assertEqual(self.given(words), ("nightly EMMC", P1))
        self.assertEqual(self.given("went back from the latest version"), ("nightly EMMC Catch-up", A1))
        self.assertEqual(self.fleet.auto_assign(), [])  # it waits for its group
        self.fleet.start_groups()
        self.assertEqual(self.fleet.install("factory"), P1)
        self.assertEqual([version for _, version in self.fleet.auto_assign()], [A1])
        self.assertEqual(self.fleet.install("factory", self.platform_of), A1)
        self.assertEqual(self.fleet.open_actions("factory"), [])

    def test_a_machine_that_went_back_meanwhile_gets_the_image_once(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.machine("mine", installed_version=OLD)  # came after the rollout
        self.assertEqual(self.update("mine"), [P1])
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        self.fleet.go_back("mine")
        self.app(A2, P1)
        self.assertEqual(self.given("needs the latest version assigned"), ("nightly EMMC", P1))
        self.assertEqual(self.update("mine"), [P1, A2])

    def test_the_app_release_after_the_groups_started_brings_the_catch_up_set(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.fleet.start_groups()
        self.app(A2, P1)
        for words in ("needs the latest", "does not report", "went back from"):
            self.assertEqual(self.given(words), ("nightly EMMC Catch-up", A2))

    def test_going_back_while_the_app_release_is_open_brings_the_image_once(self):
        """The installer refuses the app release, and the platform filter gives the image.
        Until the machine restarts it looks as if it went back with it."""
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.machine("mine", installed_version=OLD)
        self.assertEqual(self.update("mine"), [P1])
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        self.app(A2, P1)
        self.hand_out()
        self.fleet.go_back("mine")
        self.fleet.fail("mine")
        self.hand_out()
        self.assertEqual(self.fleet.install("mine", restart=False), P1)
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("mine"), [])
        self.fleet.restart("mine")
        self.assertEqual(self.update("mine"), [A2])

    def test_a_machine_with_the_image_in_its_other_slot_gets_it_once(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.machine("back", installed_version=OLD, backup_version=P1)
        self.hand_out()
        self.assertEqual(self.fleet.install("back", restart=False), P1)
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("back"), [])
        self.fleet.restart("back")
        self.assertEqual(self.update("back"), [A1])

    def test_a_machine_that_went_back_with_the_image_waits_for_the_groups(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.machine("mine", installed_version=OLD)
        self.assertEqual(self.update("mine"), [P1])
        self.fleet.go_back("mine")
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [])
        self.fleet.start_groups()
        self.app(A2, P1)
        self.assertEqual(self.update("mine"), [P1, A2])

    def given_the_image_without_restarting(self):
        """`back` has the image in its other slot already, and gets it from the platform
        filter while the groups wait."""
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.machine("back", installed_version=OLD, backup_version=P1)
        self.hand_out()
        self.assertEqual(self.fleet.install("back", restart=False), P1)

    def test_publishing_the_app_release_again_keeps_out_who_was_given_the_image(self):
        self.given_the_image_without_restarting()
        self.fleet.start_groups()
        self.assertEqual(self.app(A1, P1), 0)
        self.assertEqual(self.given("needs the latest version assigned"), ("nightly EMMC Catch-up", A1))
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("back"), [])
        self.fleet.restart("back")
        self.assertEqual(self.update("back"), [A1])

    def test_uploading_the_image_again_keeps_out_who_was_given_it(self):
        """hawkBit 1.0.3 refuses to make the rollout again, so no group waits any more."""
        self.given_the_image_without_restarting()
        self.assertEqual(self.platform(P1), 0)
        self.assertIn("No rollout was created", self.output)
        self.hand_out()
        self.assertEqual(self.fleet.open_actions("back"), [])

    def went_back_after_an_app_release(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.machine("mine", installed_version=OLD)
        self.assertEqual(self.update("mine"), [P1])
        self.app(A1, P1)
        self.assertEqual(self.update("mine"), [A1])
        self.fleet.go_back("mine")

    def test_a_machine_whose_app_release_failed_after_it_went_back_gets_the_image_once(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.machine("mine", installed_version=OLD)
        self.assertEqual(self.update("mine"), [P1])
        self.app(A1, P1)
        self.hand_out()
        self.fleet.go_back("mine")
        self.fleet.fail("mine")
        self.assertEqual(self.update("mine"), [P1, A1])
        self.fleet.go_back("mine")
        self.assertEqual(self.update("mine"), [])

    def test_a_machine_whose_image_failed_in_its_group_gets_it_again(self):
        """It took an app release of the image before. The failure clears what it was
        given, and the reconciler retries the image."""
        self.fleet.waiting_groups = False
        self.machine("fleet", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.assertEqual(self.update("fleet"), [P1, A1])
        self.fleet.waiting_groups = True
        self.platform(P2)
        self.app(A3, P2)
        self.assertIn(f"Groups of rollout 'rauc_meticulous_emmc_nightly_{P2}.raucb' of {P2} have not started", self.output)
        self.fleet.start_groups()  # its group; others may still wait
        self.fleet.fail("fleet")
        self.assertEqual(self.update("fleet"), [P2, A3])

    def test_a_catch_up_set_that_failed_after_an_earlier_app_release_brings_the_image(self):
        """The platform filters cannot tell that app release from one of an earlier image,
        so the machine gets the image itself, as one whose group failed."""
        self.went_back_after_an_app_release()
        self.app(A2, P1)
        self.hand_out()
        self.fleet.fail("mine")  # the catch-up set of A2
        self.hand_out()
        offered = self.fleet.sets[self.fleet.open_actions("mine")[0]["set"]]
        self.assertEqual((offered["name"], offered["version"]), ("nightly EMMC", P1))
        self.assertEqual(self.update("mine"), [P1, A2])

    def test_going_back_after_the_catch_up_set_waits_for_the_next_release(self):
        self.went_back_after_an_app_release()
        self.app(A2, P1)
        self.hand_out()
        self.assertEqual(self.fleet.install("mine"), P1)
        self.hand_out()
        self.fleet.fail("mine")  # its app release
        self.fleet.go_back("mine")
        self.assertEqual(self.update("mine"), [])
        self.app(A3, P1)
        self.assertEqual(self.update("mine"), [P1, A3])

    def test_the_reconciler_does_not_wait_for_the_group(self):
        """It skips only a machine with an action that started, so a machine of the group
        gets the image ahead of it. Once that one took an app release, its group gives it the
        image once more. That is for the reconciler to change."""
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.assertEqual(self.update("factory"), [P1, A1])
        self.fleet.start_groups()
        self.assertEqual(self.update("factory"), [P1, A1])

    def test_without_the_state_of_the_groups_the_image_goes_out(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.fleet.start_groups()
        handle = self.fleet.handle

        def refuse(method, path, parameters, body):
            if path[-1] == "deploygroups":
                raise ValueError("no")
            return handle(method, path, parameters, body)

        with mock.patch.object(self.fleet, "handle", refuse):
            self.assertEqual(self.app(A1, P1), 0)
        self.assertIn(f"Warning: cannot tell whether groups of the rollout of {P1} have started", self.output)
        self.assertEqual(self.given("needs the latest version assigned"), ("nightly EMMC", P1))
        self.assertEqual(self.given("went back from the latest version"), ("nightly EMMC Catch-up", A1))

    def test_a_dry_run_of_the_same_image_counts_no_new_rollout(self):
        """hawkBit 1.0.3 refuses a rollout under the name of one it had, so the image goes out
        as the catch-up set of its app release once the groups of its rollout started."""
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.fleet.start_groups()
        self.fleet.writes.clear()
        self.assertEqual(self.platform(P1, "--dry-run"), 0)
        self.assertEqual(self.fleet.writes, [])
        self.assertNotIn("have not started", self.output)
        self.assertIn(
            "'Downloads from nightly channel, boots from emmc, needs the latest version assigned' to "
            "distribution <dry-run-catch-up-set-id>",
            self.output,
        )

    def test_a_dry_run_says_when_hawkbit_lists_no_rollout_of_the_name(self):
        self.machine("factory", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.fleet.start_groups()
        self.platform(P1)
        self.assertIn("No rollout was created", self.output)
        self.fleet.writes.clear()
        self.assertEqual(self.platform(P1, "--dry-run"), 0)
        self.assertEqual(self.fleet.writes, [])
        self.assertIn("[DRY RUN] hawkBit lists no rollout of this name", self.output)
        self.assertIn(
            "'Downloads from nightly channel, boots from emmc, needs the latest version assigned' to "
            "distribution <dry-run-catch-up-set-id>",
            self.output,
        )

    def test_a_dry_run_of_the_same_image_counts_its_other_rollouts(self):
        self.machine("factory", installed_version=OLD)
        self.machine("tester", installed_version=OLD)
        self.platform(P1)
        self.app(A1, P1)
        self.fleet.start_groups()
        image = next(entry["id"] for entry in self.fleet.sets.values() if (entry["name"], entry["version"]) == ("nightly EMMC", P1))
        self.fleet.create(
            "rollouts", self.fleet.rollouts,
            {"name": "testers", "distributionSetId": image, "targetFilterQuery": 'controllerId == "tester"', "groups": [{}, {}]},
        )
        self.fleet.writes.clear()
        self.assertEqual(self.platform(P1, "--dry-run"), 0)
        self.assertEqual(self.fleet.writes, [])
        self.assertIn(f"Groups of rollout 'testers' of {P1} have not started", self.output)
        self.assertIn(
            "'Downloads from nightly channel, boots from emmc, needs the latest version assigned' to "
            "distribution <dry-run-distribution-set-id>",
            self.output,
        )


class WentBackWithAutoAssignTests(WentBackTests):
    """The same with hawkBit's own assignment, which comes before the reconciler's."""

    def hand_out(self):
        self.fleet.auto_assign()
        self.fleet.reconcile()


class StandInTests(unittest.TestCase):
    """The rules of hawkBit 1.0.3 the filters depend on."""

    def matches(self, query, **values):
        return parse_query(query)(lambda field: values.get(field.replace(".", "_")))

    def test_missing_values(self):
        self.assertTrue(self.matches('assignedDS.name != "a"'))
        self.assertFalse(self.matches('attribute.installed_version != "a"'))
        self.assertTrue(self.matches("attribute.installed_version =is= null"))

    def test_groups(self):
        query = 'attribute.a == "1" and (attribute.b != "2" or attribute.b =is= null)'
        # The != joins attribute b with an inner join: a machine without it does not match,
        # although the "or" names it.
        self.assertFalse(self.matches(query, attribute_a="1"))
        self.assertTrue(self.matches(query, attribute_a="1", attribute_b="3"))
        self.assertFalse(self.matches(query, attribute_a="1", attribute_b="2"))
        self.assertFalse(self.matches(query, attribute_b="3"))


if __name__ == "__main__":
    unittest.main()
