"""What the smoke report does for app updates.

An app update asks it for a verdict on the set it just installed, and that run
must leave no trace: the result of the boot, which rollouts are gated on, stays
the boot's. Every publish also carries what the app update tool reports, and
neither a missing tool nor a value hawkBit refuses may cost the other
attributes their publish.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SMOKE_REPORT = REPO_ROOT / "scripts" / "meticulous-smoke-report"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "validate-e2e-contract.yml"

CHECK_NAMES = (
    "backend_service",
    "dial_service",
    "dial_ready",
    "dial_home_ready",
    "backend_initialized",
    "esp32_responding",
)
PASSING_CHECKS = dict.fromkeys(CHECK_NAMES, True)
# The Dial is up but never reached its home screen: the one failure the boot
# run reports to Sentry.
FAILING_CHECKS = dict(PASSING_CHECKS, dial_home_ready=False, esp32_responding=False)
BACKEND_STATUS = {
    "backend_initialized": True,
    "esp32_responding": False,
    "firmware_version": "0.2.24-491-g7220545c",
    "machine_status": "idle",
}
DEVICE_ATTRIBUTES = {"attribute_reporter": "push-v1", "installed_version": "2026M1601-nightly"}
SHOT_ATTRIBUTES = {"post_update_shot_completed": "false"}
APP_ATTRIBUTES = {
    "release_version": "2026M1602-nightly",
    "release_match": "true",
    "app_update_state": "applied",
    "app_smoke_status": "pass",
}
# The characters hawkBit accepts in an attribute value, as its controller
# checks them (the whole PUT is refused otherwise), and its length limit.
HAWKBIT_VALUE = re.compile(
    r"""[a-zA-Z0-9_\-!@#$%^&*()+=\[\]{}\|;:'",.<>/\\?\s]*""", re.ASCII
)
HAWKBIT_VALUE_LENGTH = 128


def load_smoke_report():
    loader = importlib.machinery.SourceFileLoader(
        "meticulous_smoke_report_app_update_test", str(SMOKE_REPORT)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SmokeReportTestCase(unittest.TestCase):
    """A smoke report whose every effect outside the process is a stand-in."""

    def setUp(self):
        self.reporter = load_smoke_report()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp = Path(temp_dir.name)

        self.cache = self.temp / "boot-smoke-attributes.json"
        self.reporter.BOOT_ATTRIBUTE_CACHE = self.cache
        self.sentry_marker = self.temp / "sentry-reported"
        self.reporter.SENTRY_DIAL_BOOT_FAILURE_MARKER = self.sentry_marker
        self.reporter.VERSION_FILE = self.temp / "image-build-version"
        self.reporter.VERSION_FILE.write_text("2026M1601-nightly\n")

        self.boot_checks = mock.Mock(
            return_value=(dict(FAILING_CHECKS), dict(BACKEND_STATUS))
        )
        self.reporter.boot_checks = self.boot_checks
        self.published = []
        self.publish = mock.Mock(side_effect=lambda attributes: self.published.append(dict(attributes)))
        self.reporter.publish_attributes = self.publish
        self.device_attributes = mock.Mock(return_value=dict(DEVICE_ATTRIBUTES))
        self.reporter.make_device_attributes = self.device_attributes
        self.shot_attributes = mock.Mock(return_value=dict(SHOT_ATTRIBUTES))
        self.reporter.make_shot_attributes = self.shot_attributes
        self.sentry = mock.Mock()
        self.reporter.post_sentry_event = self.sentry
        self.reporter.read_machine_info = mock.Mock(return_value={"serial": "000109"})
        self.reporter.load_hawkbit_config = mock.Mock(
            side_effect=AssertionError("the hawkBit config was read")
        )

        # Nothing here may sit out a wait or reach a network. The clock is the
        # script's own: the real one stays for the interpreter, which sleeps
        # while it waits for a child process.
        self.clock = types.SimpleNamespace(
            time=time.time,
            monotonic=time.monotonic,
            sleep=mock.Mock(side_effect=AssertionError("the run waited")),
        )
        self.reporter.time = self.clock
        for patch in (
            mock.patch.object(
                self.reporter.urllib.request,
                "urlopen",
                side_effect=AssertionError("a request was sent"),
            ),
            # A DSN is set, so a silent run is silent because of what it was
            # asked, not because reporting is off.
            mock.patch.dict(
                os.environ, {"METICULOUS_SMOKE_SENTRY_DSN": "http://public8@127.0.0.1:9/8"}
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def use_app_attributes(self, attributes):
        self.app_attributes = mock.Mock(return_value=dict(attributes))
        self.reporter.make_app_attributes = self.app_attributes

    def run_report(self, *arguments):
        """Exit code, stdout and stderr of one run."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["meticulous-smoke-report", *map(str, arguments)]):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = self.reporter.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def install_tool(self, stdout="", exit_code=0, sleep=0):
        """Stand in for the app update tool; returns where it logs its call."""
        tool = self.temp / "meticulous-app-update"
        call_log = self.temp / "tool-call.json"
        tool.write_text(
            "import json, sys, time\n"
            f"open({str(call_log)!r}, 'w').write(json.dumps("
            "{'arguments': sys.argv[1:], 'isolated': bool(sys.flags.isolated)}))\n"
            f"time.sleep({sleep!r})\n"
            f"sys.stdout.write({stdout!r})\n"
            f"sys.exit({exit_code!r})\n"
        )
        self.reporter.APP_UPDATE_TOOL = tool
        self.reporter.APP_UPDATE_PYTHON = sys.executable
        return call_log

    def app_attributes_from_tool(self):
        """What make_app_attributes returns, and what it wrote to stderr."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            attributes = self.reporter.make_app_attributes()
        return attributes, stderr.getvalue()


class ChecksOnlyRunTests(SmokeReportTestCase):
    def setUp(self):
        super().setUp()
        self.use_app_attributes(APP_ATTRIBUTES)

    def test_the_same_run_with_publishing_does_all_of_it(self):
        # The contrast the other tests of this class stand on.
        code, _, _ = self.run_report("--boot", "--timeout", 0)

        self.assertEqual(code, 0)
        self.assertTrue(self.cache.exists())
        self.assertEqual(len(self.published), 1)
        self.sentry.assert_called_once()
        self.assertTrue(self.sentry_marker.exists())

    def test_failed_checks_are_printed_and_the_run_still_exits_0(self):
        code, stdout, _ = self.run_report("--boot", "--no-publish", "--timeout", 0)

        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failed_checks"], ["dial_home_ready", "esp32_responding"])

    def test_the_result_of_the_boot_is_not_written(self):
        self.run_report("--boot", "--no-publish", "--timeout", 0)

        self.assertFalse(self.cache.exists())

    def test_the_result_of_the_boot_is_not_replaced(self):
        boot_result = json.dumps({"boot_smoke_status": "pass", "boot_smoke_failed_checks": ""})
        self.cache.write_text(boot_result)

        self.run_report("--boot", "--no-publish", "--timeout", 0)

        self.assertEqual(self.cache.read_text(), boot_result)

    def test_nothing_is_sent_to_hawkbit(self):
        self.run_report("--boot", "--no-publish", "--timeout", 0)

        self.publish.assert_not_called()
        self.device_attributes.assert_not_called()
        self.shot_attributes.assert_not_called()
        self.app_attributes.assert_not_called()
        self.reporter.load_hawkbit_config.assert_not_called()
        self.reporter.urllib.request.urlopen.assert_not_called()

    def test_a_failing_dial_is_not_reported_to_sentry(self):
        self.run_report("--boot", "--no-publish", "--timeout", 0)

        self.sentry.assert_not_called()
        self.reporter.read_machine_info.assert_not_called()
        self.assertFalse(self.sentry_marker.exists())

    def test_it_runs_the_checks_whatever_else_was_asked(self):
        for mode in ([], ["--boot"], ["--attributes"], ["--shot"]):
            with self.subTest(mode=mode):
                self.boot_checks.reset_mock()

                code, stdout, _ = self.run_report(*mode, "--no-publish", "--timeout", 0)

                self.assertEqual(code, 0)
                self.assertEqual(json.loads(stdout)["status"], "fail")
                self.boot_checks.assert_called_once()
                self.publish.assert_not_called()
                self.sentry.assert_not_called()
                self.assertFalse(self.cache.exists())


class ResultFileTests(SmokeReportTestCase):
    def setUp(self):
        super().setUp()
        self.use_app_attributes(APP_ATTRIBUTES)
        self.result_file = self.temp / "app-update" / "smoke.json"
        self.clock.time = lambda: 1765076400.75

    def run_checks(self, *arguments):
        return self.run_report(
            "--boot", "--no-publish", "--timeout", 0, "--result-file", self.result_file, *arguments
        )

    def test_a_failing_run(self):
        code, stdout, _ = self.run_checks()

        self.assertEqual(code, 0)
        result = json.loads(self.result_file.read_text())
        self.assertEqual(
            result,
            {
                "schema": 1,
                "at": 1765076400,
                "status": "fail",
                "checks": FAILING_CHECKS,
                "failed_checks": ["dial_home_ready", "esp32_responding"],
                "firmware_version": "0.2.24-491-g7220545c",
                "machine_status": "idle",
            },
        )
        self.assertEqual(sorted(result["checks"]), sorted(CHECK_NAMES))
        self.assertEqual(json.loads(stdout), result)

    def test_a_passing_run(self):
        self.boot_checks.return_value = (dict(PASSING_CHECKS), dict(BACKEND_STATUS))

        self.run_checks()

        result = json.loads(self.result_file.read_text())
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["failed_checks"], [])
        self.assertEqual(result["checks"], PASSING_CHECKS)

    def test_a_backend_that_does_not_answer(self):
        self.boot_checks.return_value = (
            dict.fromkeys(CHECK_NAMES, False),
            {"error": "connection refused"},
        )

        self.run_checks()

        result = json.loads(self.result_file.read_text())
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failed_checks"], list(CHECK_NAMES))
        self.assertEqual(result["firmware_version"], "")
        self.assertEqual(result["machine_status"], "")

    def test_the_file_replaces_the_one_before_and_leaves_nothing_else(self):
        self.result_file.parent.mkdir()
        self.result_file.write_text('{"status": "pass"}')

        self.run_checks()

        self.assertEqual(json.loads(self.result_file.read_text())["status"], "fail")
        self.assertEqual(os.listdir(self.result_file.parent), ["smoke.json"])

    def test_the_file_appears_complete_or_not_at_all(self):
        # It is written beside its place and moved in with one rename.
        self.result_file.parent.mkdir()
        self.result_file.write_text('{"status": "pass"}')
        seen = []
        replace = self.reporter.os.replace

        def spy(source, target):
            seen.append(
                (Path(source).parent, json.loads(Path(source).read_text())["status"],
                 Path(target), json.loads(Path(target).read_text())["status"])
            )
            replace(source, target)

        with mock.patch.object(self.reporter.os, "replace", side_effect=spy):
            self.run_checks()

        self.assertEqual(
            seen, [(self.result_file.parent, "fail", self.result_file, "pass")]
        )

    def test_a_file_that_cannot_be_written_fails_the_run(self):
        # Its caller counts a failed run as failed checks; an exit 0 without a
        # file would say nothing.
        blocker = self.temp / "not-a-directory"
        blocker.write_text("")
        self.result_file = blocker / "smoke.json"

        code, stdout, stderr = self.run_checks()

        self.assertEqual(code, 1)
        self.assertIn("Failed to write", stderr)
        self.assertEqual(json.loads(stdout)["status"], "fail")

    def test_a_failed_write_does_not_leave_the_verdict_of_an_earlier_run(self):
        self.result_file.parent.mkdir()
        self.result_file.write_text('{"status": "pass"}')

        with mock.patch.object(self.reporter.os, "replace", side_effect=OSError("disk full")):
            code, _, _ = self.run_checks()

        self.assertEqual(code, 1)
        self.assertEqual(os.listdir(self.result_file.parent), [])

    def test_a_path_that_names_no_file_is_a_failed_write(self):
        # An empty argument is the folder the run started in. It must not end
        # the run before its publish.
        started_in = self.temp / "started-in"
        started_in.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(started_in)

        for mode, expected_code in ((["--no-publish"], 1), ([], 0)):
            with self.subTest(mode=mode):
                self.published.clear()

                code, stdout, stderr = self.run_report(
                    "--boot", *mode, "--timeout", 0, "--result-file", ""
                )

                self.assertEqual(code, expected_code)
                self.assertIn("Failed to write", stderr)
                self.assertTrue(json.loads(stdout.splitlines()[-1]))
                self.assertEqual(len(self.published), 0 if mode else 1)
                self.assertEqual(os.listdir(started_in), [])

    def test_a_publishing_boot_run_writes_it_too(self):
        code, _, _ = self.run_report(
            "--boot", "--timeout", 0, "--result-file", self.result_file
        )

        self.assertEqual(code, 0)
        result = json.loads(self.result_file.read_text())
        self.assertEqual(result["failed_checks"], ["dial_home_ready", "esp32_responding"])
        self.assertEqual(
            self.published[0]["boot_smoke_failed_checks"], "dial_home_ready,esp32_responding"
        )
        self.assertTrue(self.cache.exists())

    def test_a_run_without_the_checks_has_no_result_to_write(self):
        for mode in ("--attributes", "--shot"):
            with self.subTest(mode=mode):
                with self.assertRaises(SystemExit) as refused:
                    self.run_report(mode, "--result-file", self.result_file)

                self.assertEqual(refused.exception.code, 2)
                self.assertFalse(self.result_file.exists())
                self.publish.assert_not_called()


class CheckEvaluationTests(SmokeReportTestCase):
    def setUp(self):
        super().setUp()
        self.use_app_attributes(APP_ATTRIBUTES)
        # A clock that only moves when the run sleeps.
        self.elapsed = 0
        self.sleeps = []

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.elapsed += seconds

        self.clock.monotonic = lambda: 1000 + self.elapsed
        self.clock.sleep = sleep

    def test_a_timeout_of_0_evaluates_the_checks_once(self):
        checks, backend_status = self.reporter.wait_for_boot_checks(0)

        self.boot_checks.assert_called_once()
        self.assertEqual(self.sleeps, [])
        self.assertEqual(checks, FAILING_CHECKS)
        self.assertEqual(backend_status, BACKEND_STATUS)

    def test_a_timeout_of_0_no_longer_reads_as_a_pass(self):
        for arguments in (["--boot", "--no-publish"], ["--boot"]):
            with self.subTest(arguments=arguments):
                self.published.clear()

                code, stdout, _ = self.run_report(*arguments, "--timeout", 0)

                self.assertEqual(code, 0)
                printed = json.loads(stdout.splitlines()[-1])
                self.assertEqual(printed.get("status", printed.get("boot_smoke_status")), "fail")

    def test_passing_checks_end_the_wait_at_once(self):
        self.boot_checks.return_value = (dict(PASSING_CHECKS), dict(BACKEND_STATUS))

        checks, _ = self.reporter.wait_for_boot_checks(180)

        self.boot_checks.assert_called_once()
        self.assertEqual(self.sleeps, [])
        self.assertEqual(checks, PASSING_CHECKS)

    def test_failing_checks_are_evaluated_again_until_the_time_is_up(self):
        checks, _ = self.reporter.wait_for_boot_checks(9)

        self.assertEqual(self.boot_checks.call_count, 4)
        self.assertEqual(self.sleeps, [3, 3, 3])
        self.assertEqual(checks, FAILING_CHECKS)

    def test_the_last_evaluation_is_at_the_deadline(self):
        self.reporter.wait_for_boot_checks(5)

        self.assertEqual(self.boot_checks.call_count, 3)
        self.assertEqual(self.sleeps, [3, 2])

    def test_the_wait_ends_at_the_first_evaluation_that_passes(self):
        self.boot_checks.side_effect = [
            (dict(FAILING_CHECKS), {}),
            (dict(FAILING_CHECKS), {}),
            (dict(PASSING_CHECKS), dict(BACKEND_STATUS)),
            AssertionError("evaluated after the pass"),
        ]

        checks, backend_status = self.reporter.wait_for_boot_checks(180)

        self.assertEqual(self.boot_checks.call_count, 3)
        self.assertEqual(checks, PASSING_CHECKS)
        self.assertEqual(backend_status, BACKEND_STATUS)


class AppAttributeTests(SmokeReportTestCase):
    def test_the_tool_is_asked_for_its_attributes_isolated(self):
        call_log = self.install_tool(json.dumps(APP_ATTRIBUTES))

        attributes, stderr = self.app_attributes_from_tool()

        self.assertEqual(attributes, APP_ATTRIBUTES)
        self.assertEqual(stderr, "")
        self.assertEqual(
            json.loads(call_log.read_text()), {"arguments": ["attributes"], "isolated": True}
        )

    def test_the_tool_of_the_image_runs_on_the_python_of_the_image(self):
        reporter = load_smoke_report()
        done = mock.Mock(returncode=0, stdout=json.dumps(APP_ATTRIBUTES), stderr="")

        with mock.patch.object(Path, "exists", return_value=True):
            with mock.patch.object(reporter.subprocess, "run", return_value=done) as run:
                attributes = reporter.make_app_attributes()

        self.assertEqual(attributes, APP_ATTRIBUTES)
        run.assert_called_once_with(
            ["/usr/bin/python3", "-I", "/usr/local/bin/meticulous-app-update", "attributes"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_a_version_with_a_tilde_is_published_with_an_underscore(self):
        self.install_tool(json.dumps({"app_dial_version": "1.106.0~beta.3+1845.g5c4f46dc"}))

        attributes, _ = self.app_attributes_from_tool()

        self.assertEqual(attributes, {"app_dial_version": "1.106.0_beta.3+1845.g5c4f46dc"})

    def test_every_value_is_one_hawkbit_accepts(self):
        values = {
            "plain": "2026M1602-nightly",
            "error": "smoke:dial_service,dial_ready",
            "time": "2026-12-07T03:00:12+00:00",
            "tilde": "1.0~rc1",
            "backtick": "a`b",
            "accent": "café",
            "wide_space": "a b c",
            "control": "a\x00b\x7fc",
            "emoji": "ok \U0001f600",
            "spaces": "two words\tand a tab",
            "allowed": "_-!@#$%^&*()+=[]{}|;:'\",.<>/\\?",
            "long": "x" * 400,
            "long_tilde": "~" * 400,
        }
        self.install_tool(json.dumps(values))

        attributes, _ = self.app_attributes_from_tool()

        self.assertEqual(sorted(attributes), sorted(values))
        for key, value in attributes.items():
            with self.subTest(key=key):
                self.assertTrue(HAWKBIT_VALUE.fullmatch(value), value)
                self.assertLessEqual(len(value), HAWKBIT_VALUE_LENGTH)
                self.assertTrue(value)
        self.assertEqual(attributes["backtick"], "a_b")
        self.assertEqual(attributes["accent"], "caf_")
        self.assertEqual(attributes["wide_space"], "a_b_c")
        self.assertEqual(attributes["control"], "a_b_c")
        # What hawkBit accepts goes through as it is.
        for key in ("plain", "error", "time", "spaces", "allowed"):
            self.assertEqual(attributes[key], values[key])
        self.assertEqual(attributes["long"], "x" * 128)
        self.assertEqual(attributes["long_tilde"], "_" * 128)

    def test_only_keys_hawkbit_and_the_fleet_tools_can_use_are_kept(self):
        reported = {
            "app_update_state": "staged",
            "a": "shortest",
            "k" * 128: "longest",
            "app_2_version": "digits",
            "": "empty",
            "k" * 129: "too long",
            "App_Update_State": "upper case",
            "app-update-state": "dash",
            "app update": "space",
            "app.update": "dot",
            "app_update\n": "line break",
            "app_üpdate": "not ascii",
        }
        self.install_tool(json.dumps(reported))

        attributes, stderr = self.app_attributes_from_tool()

        self.assertEqual(
            attributes,
            {
                "app_update_state": "staged",
                "a": "shortest",
                "k" * 128: "longest",
                "app_2_version": "digits",
            },
        )
        self.assertIn("Skipping app update attribute 'App_Update_State'", stderr)

    def test_a_pair_without_a_value_is_left_out(self):
        self.install_tool(
            json.dumps(
                {
                    "app_update_target": "",
                    "app_update_from": None,
                    "app_update_error": ["smoke"],
                    "app_update_origin": {"name": "usb"},
                    "app_update_at": 1.5,
                    "app_update_state": "none",
                }
            )
        )

        attributes, stderr = self.app_attributes_from_tool()

        self.assertEqual(attributes, {"app_update_state": "none"})
        for key in ("app_update_target", "app_update_from", "app_update_error"):
            self.assertIn(f"Skipping app update attribute '{key}'", stderr)

    def test_a_json_true_or_number_is_published_as_its_text(self):
        self.install_tool(
            json.dumps({"release_match": True, "app_update_capable": False, "count": 3})
        )

        attributes, _ = self.app_attributes_from_tool()

        self.assertEqual(
            attributes,
            {"release_match": "true", "app_update_capable": "false", "count": "3"},
        )

    def assert_nothing_reported(self, expected_stderr):
        attributes, stderr = self.app_attributes_from_tool()

        self.assertEqual(attributes, {})
        self.assertIn("Skipping app update attributes: ", stderr)
        self.assertIn(expected_stderr, stderr)
        self.assertEqual(stderr.count("\n"), 1)

    def test_a_machine_without_the_tool(self):
        self.reporter.APP_UPDATE_TOOL = self.temp / "meticulous-app-update"
        self.reporter.APP_UPDATE_PYTHON = sys.executable

        self.assert_nothing_reported("is not installed")

    def test_a_python_that_is_not_there(self):
        self.install_tool(json.dumps(APP_ATTRIBUTES))
        self.reporter.APP_UPDATE_PYTHON = str(self.temp / "no-python3")

        self.assert_nothing_reported("no-python3")

    def test_a_tool_that_fails(self):
        self.install_tool(json.dumps(APP_ATTRIBUTES), exit_code=1)

        self.assert_nothing_reported("meticulous-app-update exited 1\n")

    def test_a_tool_that_crashes(self):
        self.install_tool()
        self.reporter.APP_UPDATE_TOOL.write_text("raise RuntimeError('journal unreadable')\n")

        self.assert_nothing_reported(
            "meticulous-app-update exited 1: RuntimeError: journal unreadable\n"
        )

    def test_a_tool_that_prints_no_json(self):
        self.install_tool("app-update: nothing staged\n")

        self.assert_nothing_reported("Expecting value")

    def test_a_tool_that_prints_nothing(self):
        self.install_tool("")

        self.assert_nothing_reported("Expecting value")

    def test_a_tool_that_prints_something_else_than_an_object(self):
        self.install_tool(json.dumps(["release_version", "2026M1602-nightly"]))

        self.assert_nothing_reported("did not print a JSON object")

    def test_a_tool_that_hangs(self):
        self.install_tool(json.dumps(APP_ATTRIBUTES), sleep=30)
        self.reporter.APP_UPDATE_TIMEOUT = 0.5

        self.assert_nothing_reported("timed out")


class AppAttributePublishTests(SmokeReportTestCase):
    PUBLISHING_MODES = ([], ["--boot"], ["--attributes"], ["--shot"])

    def run_mode(self, mode):
        # Each run as on a fresh boot: no result of the boot to send again.
        self.cache.unlink(missing_ok=True)
        self.published.clear()
        return self.run_report(*mode, "--timeout", 0)

    def test_every_publish_carries_them(self):
        self.use_app_attributes(APP_ATTRIBUTES)

        for mode in self.PUBLISHING_MODES:
            with self.subTest(mode=mode):
                code, stdout, _ = self.run_mode(mode)

                self.assertEqual(code, 0)
                self.assertEqual(len(self.published), 1)
                published = self.published[0]
                for expected in (APP_ATTRIBUTES, DEVICE_ATTRIBUTES, SHOT_ATTRIBUTES):
                    self.assertEqual(published, {**published, **expected})
                # The last line: a boot run first says what it sent to Sentry.
                self.assertEqual(json.loads(stdout.splitlines()[-1]), published)

    def test_they_are_merged_after_the_device_attributes(self):
        order = mock.Mock()
        order.attach_mock(self.device_attributes, "device")
        self.use_app_attributes(dict(APP_ATTRIBUTES, installed_version="from the tool"))
        order.attach_mock(self.app_attributes, "app")

        self.run_mode(["--attributes"])

        self.assertEqual(order.mock_calls, [mock.call.device(), mock.call.app()])
        self.assertEqual(self.published[0]["installed_version"], "from the tool")

    def test_the_result_of_the_boot_keeps_its_own_keys_only(self):
        self.use_app_attributes(APP_ATTRIBUTES)

        self.run_mode(["--boot"])

        stored = json.loads(self.cache.read_text())
        self.assertTrue(stored)
        self.assertEqual([key for key in stored if not key.startswith("boot_smoke_")], [])
        self.assertEqual(self.published[0]["boot_smoke_status"], "fail")
        self.assertEqual(self.published[0]["app_smoke_status"], "pass")

    def test_a_version_with_a_tilde_reaches_hawkbit_with_an_underscore(self):
        self.install_tool(
            json.dumps(dict(APP_ATTRIBUTES, app_dial_version="1.106.0~beta.3+1845.g5c4f46dc"))
        )

        code, _, _ = self.run_mode(["--attributes"])

        self.assertEqual(code, 0)
        self.assertEqual(
            self.published[0]["app_dial_version"], "1.106.0_beta.3+1845.g5c4f46dc"
        )
        self.assertEqual(self.published[0]["release_version"], "2026M1602-nightly")

    def assert_the_rest_is_published(self, expected_stderr):
        for mode in self.PUBLISHING_MODES:
            with self.subTest(mode=mode):
                code, _, stderr = self.run_mode(mode)

                self.assertEqual(code, 0)
                self.assertIn(expected_stderr, stderr)
                self.assertEqual(len(self.published), 1)
                published = self.published[0]
                self.assertEqual(
                    {key: value for key, value in published.items() if not key.startswith("boot_smoke_")},
                    {**DEVICE_ATTRIBUTES, **SHOT_ATTRIBUTES},
                )
                self.assertEqual("boot_smoke_status" in published, mode in ([], ["--boot"]))

    def test_a_machine_without_the_tool_publishes_the_rest(self):
        self.reporter.APP_UPDATE_TOOL = self.temp / "meticulous-app-update"

        self.assert_the_rest_is_published("is not installed")

    def test_a_failing_tool_leaves_the_rest_of_the_publish(self):
        self.install_tool("app-update: internal error\n", exit_code=1)

        self.assert_the_rest_is_published("Skipping app update attributes: ")

    def test_a_tool_that_raises_in_this_process_leaves_the_rest(self):
        self.reporter.read_app_attributes = mock.Mock(side_effect=OSError("out of memory"))

        self.assert_the_rest_is_published("Skipping app update attributes: out of memory")


class WorkflowTests(unittest.TestCase):
    def test_the_contract_workflow_runs_this_file(self):
        workflow = WORKFLOW.read_text()
        name = f"tests/{Path(__file__).name}"

        # On a pull request and on a push that touch it, and in the test step.
        self.assertEqual(workflow.count(f'- "{name}"'), 2)
        test_steps = [line for line in workflow.splitlines() if "python -m unittest -v" in line]
        self.assertEqual(len(test_steps), 1)
        self.assertIn(name, test_steps[0].split())


if __name__ == "__main__":
    unittest.main()
