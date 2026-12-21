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
P1, P2 = "2026M1631-nightly", "2026M1650-nightly"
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

    def releases(self, name):
        return sorted(entry["version"] for entry in self.fleet.sets.values() if entry["name"] == name)

    def update(self, name):
        """The machine installs what it is given until nothing more comes."""
        installed = []
        for _ in range(5):
            self.fleet.reconcile()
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

    def test_the_two_filters(self):
        self.platform(P1)
        self.app(A1, P1)
        for name, installed in (("on", P1), ("old", "2026M1500-nightly"), ("silent", None)):
            self.machine(name, **({"installed_version": installed} if installed else {}))
        self.machine("elsewhere", channel="beta", installed_version=P1)
        app, platform = self.filter("app release for its system"), self.filter("needs the latest version assigned")
        self.assertEqual(self.fleet.matching(app["query"]), ["on"])
        self.assertEqual(self.fleet.matching(platform["query"]), ["old", "silent"])
        self.assertEqual(self.fleet.sets[app["autoAssignDistributionSet"]]["version"], A1)
        self.assertEqual(self.fleet.sets[platform["autoAssignDistributionSet"]]["version"], P1)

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
        self.assertNotIn("POST /rest/v1/distributionsets", self.fleet.writes)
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


class StandInTests(unittest.TestCase):
    """The rules of hawkBit 1.0.3 the two filters depend on."""

    def matches(self, query, **values):
        return parse_query(query)(lambda field: values.get(field.replace(".", "_")))

    def test_missing_values(self):
        self.assertTrue(self.matches('assignedDS.name != "a"'))
        self.assertFalse(self.matches('attribute.installed_version != "a"'))
        self.assertTrue(self.matches("attribute.installed_version =is= null"))

    def test_groups(self):
        query = 'attribute.a == "1" and (attribute.b != "2" or attribute.b =is= null)'
        self.assertTrue(self.matches(query, attribute_a="1"))
        self.assertTrue(self.matches(query, attribute_a="1", attribute_b="3"))
        self.assertFalse(self.matches(query, attribute_a="1", attribute_b="2"))
        self.assertFalse(self.matches(query, attribute_b="3"))


if __name__ == "__main__":
    unittest.main()
