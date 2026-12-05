"""The tooling of the app bundle bench checks, as far as it runs without a machine.

make-test-handler-bundle.sh writes the two handler test bundles, whose handler
must stay inert; bench/hawkbit-filter-check.py runs against the production
hawkBit server and must not be able to leave its bench channel. The hawkBit
check is also played through against a small stand-in for the server, to catch
mistakes in the script itself; what the real server does is what the bench run
is for.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH = REPO_ROOT / "bench"
MAKE_BUNDLE = REPO_ROOT / "make-test-handler-bundle.sh"
HANDLER = BENCH / "handler-test" / "handler.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-test-handler-bundle.yml"
FILTER_CHECK = BENCH / "hawkbit-filter-check.py"

SHELL_SCRIPTS = [MAKE_BUNDLE, *sorted(BENCH.rglob("*.sh"))]


def load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def run(*command, **options):
    return subprocess.run([str(part) for part in command], text=True, capture_output=True, **options)


def code_lines(path: Path) -> list[str]:
    """The lines of a shell script that are not comments."""
    return [line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")]


class HandlerBundleContentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def content(self, version="1.2.3-test"):
        done = run(MAKE_BUNDLE, "--content-only", self.folder, "--version", version)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.folder

    def manifest(self, variant: str) -> dict:
        """The manifest as {section: {key: value}}."""
        sections = {}
        for line in (self.content() / variant / "manifest.raucm").read_text().splitlines():
            if line.startswith("["):
                section = sections.setdefault(line.strip("[]"), {})
            elif line:
                key, value = line.split("=", 1)
                section[key] = value
        return sections

    def test_manifest_uses_the_full_custom_handler_and_no_slot_image(self):
        for variant in ("ok", "fail"):
            with self.subTest(variant=variant):
                manifest = self.manifest(variant)
                self.assertEqual(set(manifest), {"update", "bundle", "handler"})
                self.assertEqual(manifest["update"]["compatible"], "rauc-meticulous-update")
                self.assertEqual(manifest["update"]["version"], "1.2.3-test")
                self.assertEqual(manifest["bundle"], {"format": "verity"})
                self.assertEqual(manifest["handler"], {"filename": "handler.sh", "args": f"{variant} 1.2.3-test"})

    def test_bundle_carries_the_handler_as_an_executable(self):
        content = self.content()
        for variant in ("ok", "fail"):
            handler = content / variant / "handler.sh"
            self.assertEqual(handler.read_bytes(), HANDLER.read_bytes())
            self.assertEqual(stat.S_IMODE(handler.stat().st_mode), 0o755)
            self.assertEqual(sorted(path.name for path in (content / variant).iterdir()), ["handler.sh", "manifest.raucm", "padding.bin"])

    def test_version_that_would_split_the_handler_arguments_is_refused(self):
        for version in ("1.0 extra", "1.0;reboot", "$(id)", "a/b"):
            with self.subTest(version=version):
                done = run(MAKE_BUNDLE, "--content-only", self.folder, "--version", version)
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse(any(self.folder.iterdir()))

    def test_signing_needs_cert_and_key(self):
        done = run(MAKE_BUNDLE, "--version", "1.0", "--out", self.folder)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--cert and --key", done.stdout)
        self.assertFalse(any(self.folder.iterdir()))


class HandlerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.marker_dir = self.folder / "handler-test"

    def handler(self, *arguments):
        environment = dict(
            os.environ, HANDLER_TEST_MARKER_DIR=str(self.marker_dir),
            RAUC_CURRENT_BOOTNAME="A", RAUC_BUNDLE_MOUNT_POINT="/run/rauc/bundle", NOT_FOR_THE_MARKER="secret",
        )
        return run("bash", HANDLER, *arguments, env=environment, cwd=self.folder)

    def marker(self) -> list[str]:
        return (self.marker_dir / "last-run.txt").read_text().splitlines()

    def test_ok_variant_writes_the_marker_and_succeeds(self):
        done = self.handler("ok", "1.2.3")

        self.assertEqual(done.returncode, 0, done.stderr)
        marker = self.marker()
        self.assertIn("variant=ok", marker)
        self.assertIn("version=1.2.3", marker)
        self.assertIn("RAUC_CURRENT_BOOTNAME=A", marker)
        self.assertIn("RAUC_BUNDLE_MOUNT_POINT=/run/rauc/bundle", marker)
        self.assertTrue(any(re.fullmatch(r"timestamp=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", line) for line in marker))
        self.assertFalse(any("NOT_FOR_THE_MARKER" in line for line in marker))
        # RAUC logs these; the bench check looks for the first one in the journal.
        self.assertIn("handler-test: variant=ok version=1.2.3", done.stdout)
        self.assertIn("<< handler done", done.stdout)

    def test_fail_variant_writes_the_marker_and_exits_with_its_own_code(self):
        done = self.handler("fail", "1.2.3")

        self.assertEqual(done.returncode, 42)
        self.assertIn("variant=fail", self.marker())
        self.assertIn("code 42", (BENCH / "check-handler-bundle.sh").read_text())

    def test_unknown_variant_fails_without_a_marker(self):
        self.assertEqual(self.handler("surprise", "1.2.3").returncode, 2)
        self.assertFalse(self.marker_dir.exists())

    def test_the_marker_is_the_only_file_written(self):
        self.handler("ok", "1.2.3")
        written = sorted(str(path.relative_to(self.folder)) for path in self.folder.rglob("*") if path.is_file())
        self.assertEqual(written, ["handler-test/last-run.txt"])

    def test_handler_runs_nothing_that_changes_the_machine(self):
        forbidden = re.compile(
            r"\b(systemctl|dpkg|apt|apt-get|reboot|shutdown|poweroff|rauc|fw_setenv|mount|umount|rm|kill|curl|wget)\b(?![=_-])"
        )
        for line in code_lines(HANDLER):
            # What it prints is not what it runs.
            command = re.sub(r'"[^"]*"', '""', line)
            self.assertIsNone(forbidden.search(command), line)

    def test_marker_stays_below_meticulous_user(self):
        text = HANDLER.read_text()
        self.assertIn(':-/meticulous-user/handler-test}"', text)
        self.assertIn('BENCH_MARKER_DIR="/meticulous-user/handler-test"', (BENCH / "lib.sh").read_text())


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()

    def test_runs_on_dispatch_and_on_the_bench_branch_only(self):
        triggers = self.text.split("\npermissions:")[0].split("\non:\n")[1]
        self.assertIn("  workflow_dispatch:", triggers)
        self.assertIn("  push:\n    branches:\n      - bench/handler-bundle\n", triggers)
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)

    def test_signs_like_the_emmc_bundle(self):
        image_workflow = (WORKFLOW.parent / "build-image-channel.yml").read_text()
        for shared in (
            "repository: MeticulousHome/rauc-secrets",
            "token: ${{ secrets.GH_ORG_WORKFLOW }}",
            "--cert components/rauc-secrets/keys/beta.rsa4096.cert.pem --key components/rauc-secrets/keys/beta.rsa4096.key.pem",
            "sudo apt install --reinstall ./components/rauc/build/rauc_*_amd64.deb",
        ):
            self.assertIn(shared, image_workflow)
            self.assertIn(shared, self.text)

    def test_rauc_only_comes_from_an_image_build_of_a_release_branch(self):
        # The package is installed as root in the job that signs.
        download = self.text.split("- name: Download rauc artifact")[1].split("- name: Install Ubuntu dependencies")[0]
        for condition in (
            "(.head_repository.id == .repository.id)",
            '(.head_branch == "nightly" or .head_branch == "beta" or .head_branch == "stable")',
            '.path == ".github/workflows/build-nightly-image.yml"',
            '(.event == "schedule" or .event == "workflow_dispatch")',
            '.conclusion == "success"',
        ):
            self.assertIn(condition, download)
        # Both ways to a run id pass the same test, and nothing else sets it.
        self.assertEqual(re.findall(r"run_id=(.+)", download), ['""', '"$RAUC_RUN_ID"', '"$candidate"'])
        self.assertIn('if ! is_trusted "$RAUC_RUN_ID"; then', download)
        self.assertIn('if is_trusted "$candidate"; then', download)
        self.assertTrue((WORKFLOW.parent / "build-nightly-image.yml").is_file())

    def test_signing_key_is_fetched_last_and_rauc_version_is_asserted(self):
        steps = re.findall(r"^      - name: (.+)$", self.text, flags=re.MULTILINE)
        self.assertEqual(steps.index("Clone private repository") + 1, steps.index("Build handler test bundles"))
        self.assertLess(steps.index("Install Ubuntu dependencies"), steps.index("Clone private repository"))
        self.assertEqual(self.text.count("persist-credentials: false"), 2)
        self.assertIn("rauc --version | grep -q '1\\.12' ||", self.text)

    def test_uploads_nothing_to_hawkbit(self):
        steps = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("hawkbit", steps.lower())
        self.assertIn("uses: actions/upload-artifact@v4", steps)


class ShellScriptTests(unittest.TestCase):
    def test_scripts_parse(self):
        for script in SHELL_SCRIPTS:
            with self.subTest(script=script.name):
                done = run("bash", "-n", script)
                self.assertEqual(done.returncode, 0, done.stderr)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not installed")
    def test_scripts_pass_shellcheck(self):
        done = run("shellcheck", "-x", "-S", "warning", *SHELL_SCRIPTS, cwd=REPO_ROOT)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_scripts_are_executable(self):
        for script in [*SHELL_SCRIPTS, FILTER_CHECK]:
            if script.name == "lib.sh":
                continue
            self.assertTrue(os.access(script, os.X_OK), script)

    def test_mac_side_scripts_avoid_bash_4(self):
        # They run with the bash 3.2 of macOS. The worker runs on the machine.
        for script in sorted(BENCH.glob("*.sh")):
            for line in code_lines(script):
                self.assertIsNone(re.search(r"\b(mapfile|readarray|declare -A|local -n)\b|\$\{[A-Za-z_]+(,,|\^\^)\}", line), line)

    def test_no_bench_script_reboots_or_marks_slots(self):
        for script in SHELL_SCRIPTS:
            for line in code_lines(script):
                self.assertIsNone(re.search(r"\b(fw_setenv|mark-good|mark-bad|mark-active)\b|\b(reboot|poweroff)\s*($|[;\"'])|shutdown -", line), line)

    def test_handler_check_only_installs_handler_test_bundles(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder) / "rauc_meticulous_emmc_nightly_1.raucb"
            bundle.write_bytes(b"")
            # Refused before any ssh: the address is never contacted.
            done = run(BENCH / "check-handler-bundle.sh", "--out", Path(folder) / "out", "192.0.2.1", bundle)
        self.assertEqual(done.returncode, 1)
        self.assertIn("is not a rauc_meticulous_handlertest_ok_", done.stderr)

    def test_downgrade_check_only_takes_app_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            done = run(BENCH / "check-deb-downgrade.sh", "192.0.2.1", "--old", folder, "--new", folder, "--apps", "rauc")
        self.assertEqual(done.returncode, 1)
        self.assertIn("not an app package: rauc", done.stderr)

    def test_firmware_needs_its_flag(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "meticulous-firmware_1_all.deb").write_bytes(b"")
            done = run(BENCH / "check-deb-downgrade.sh", "192.0.2.1", "--old", folder, "--new", folder)
        self.assertEqual(done.returncode, 1)
        self.assertIn("meticulous-firmware: not tested, only with --include-firmware", done.stdout)
        self.assertIn("nothing to test", done.stderr)

    def test_two_builds_of_one_package_stop_the_downgrade_check(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("meticulous-dial.deb", "meticulous-dial_1.0_arm64.deb"):
                (Path(folder) / name).write_bytes(b"")
            script = f'source "{BENCH}/lib.sh"; deb="$(bench_find_deb "{folder}" meticulous-dial)" || echo "status=$? deb=[$deb]"'
            found = run("bash", "-c", script)
            # Refused before any ssh, and not as "no package".
            done = run(BENCH / "check-deb-downgrade.sh", "192.0.2.1", "--old", folder, "--new", folder, "--apps", "meticulous-dial")
        self.assertEqual(found.stdout.strip(), "status=1 deb=[]")
        self.assertEqual(done.returncode, 1)
        self.assertIn("more than one meticulous-dial package", done.stderr)
        self.assertNotIn("no package in both", done.stdout)

    def test_downgrade_check_has_the_update_guards_and_keeps_what_repairs(self):
        mac = (BENCH / "check-deb-downgrade.sh").read_text()
        worker = (BENCH / "remote" / "deb-downgrade-worker.sh").read_text()
        self.assertLess(mac.index("\nbench_preflight\n"), mac.index("Copying packages"))
        self.assertIn('systemctl stop "$UPDATER" && updater_stopped=1', worker)
        self.assertIn("trap finish EXIT", worker)
        # The work folder goes only after a run that left the machine as found.
        self.assertEqual(mac.count("rm -rf"), 1)
        self.assertRegex(mac, r'unstarted \| 0 \| 2\)\n(\s*#.*\n)*\s*mssh "rm -rf \'\$WORK\'"')
        for verdict in ('echo "CHECK 3: PASS"', 'echo "CHECK 3: INCOMPLETE', 'echo "CHECK 3: FAIL"'):
            self.assertIn(verdict, worker)

    def test_apps_are_the_lockfile_apps(self):
        lock = load(REPO_ROOT / "generate-app-lock.py", "generate_app_lock")
        listed = re.search(r'BENCH_APPS="([^"]+)"', (BENCH / "lib.sh").read_text()).group(1)
        self.assertEqual(tuple(listed.split()), lock.APPS)

    def test_find_deb_knows_both_file_name_styles(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "dial").mkdir()
            (Path(folder) / "dial" / "meticulous-dial.deb").write_bytes(b"")
            (Path(folder) / "meticulous-web-ui_1.0.0+g12345678_all.deb").write_bytes(b"")
            script = f'source "{BENCH}/lib.sh"; for app in meticulous-dial meticulous-web-ui meticulous-watcher; do echo "$app=$(bench_find_deb "{folder}" "$app")"; done'
            found = dict(line.split("=", 1) for line in run("bash", "-c", script).stdout.splitlines())
        self.assertTrue(found["meticulous-dial"].endswith("/dial/meticulous-dial.deb"))
        self.assertTrue(found["meticulous-web-ui"].endswith("/meticulous-web-ui_1.0.0+g12345678_all.deb"))
        self.assertEqual(found["meticulous-watcher"], "")


class SnapshotValidationTests(unittest.TestCase):
    """Two probes that fail the same way must not compare as "unchanged"."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        items = re.search(r'BENCH_COMPARED_ITEMS="\\\n([^"]+)"', (BENCH / "lib.sh").read_text()).group(1)
        for item in (line.split(":")[0] for line in items.splitlines()):
            (self.folder / item).write_text("some state\n")
        (self.folder / "boot-counters.txt").write_text("BOOT_A_LEFT=3\nBOOT_B_LEFT=3\nBOOT_ORDER=A B\n")
        slot = {"class": "rootfs", "state": "booted"}
        (self.folder / "rauc-status.json").write_text(json.dumps({"booted": "A", "slots": [{"rootfs.0": slot}, {"rootfs.1": slot}]}))
        (self.folder / "slot-filesystems.txt").write_text("".join(
            f"{device}\nLast mount time: n/a\nLast write time: Thu\nMount count: 3\n" for device in ("/dev/a", "/dev/b")
        ))

    def validate(self):
        return run(BENCH / "snapshot-state.sh", "--validate", self.folder)

    def test_a_real_snapshot_passes(self):
        done = self.validate()
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_missing_evidence_fails(self):
        broken = {
            "boot-counters.txt": ("", "boot-counters.txt is missing or empty"),
            "fw-printenv.txt": ("Cannot open /boot/env/uboot.env\n[exit 1]\n", "fw-printenv.txt: its command failed"),
            "rauc-status.json": ("rauc: command not found\n", "rauc-status.json is not a rauc status"),
            "slot-filesystems.txt": ("/dev/a\n/dev/b\n", "does not have 'Last write time' for both slots"),
            "blkid.txt": (None, "blkid.txt is missing or empty"),
        }
        for item, (content, message) in broken.items():
            with self.subTest(item=item):
                original = (self.folder / item).read_text()
                if content is None:
                    (self.folder / item).unlink()
                else:
                    (self.folder / item).write_text(content)
                done = self.validate()
                (self.folder / item).write_text(original)
                self.assertEqual(done.returncode, 1)
                self.assertIn(message, done.stderr)

    def test_counters_must_all_be_there(self):
        (self.folder / "boot-counters.txt").write_text("BOOT_ORDER=A B\n")
        done = self.validate()
        self.assertEqual(done.returncode, 1)
        self.assertIn("boot-counters.txt has no BOOT_A_LEFT", done.stderr)

    def test_the_handler_check_stops_on_a_bad_snapshot_before_installing(self):
        script = (BENCH / "check-handler-bundle.sh").read_text()
        before, install = script.index('"$dir/before" >/dev/null ||\n        die'), script.index('mssh "rauc install')
        self.assertLess(before, install)
        self.assertIn('validate_snapshot "$out" || die', (BENCH / "snapshot-state.sh").read_text())


CHECK = load(FILTER_CHECK, "hawkbit_filter_check")


class FilterCheckGuardTests(unittest.TestCase):
    def test_production_channels_are_refused(self):
        for channel in ("nightly", "beta", "stable", "Stable", "bench-nightly", "bench-beta-2", "unstable-bench", "bench-STABLE"):
            with self.subTest(channel=channel):
                self.assertRaises(CHECK.Refused, CHECK.check_channel, channel)

    def test_only_plain_bench_names_are_channels(self):
        self.assertEqual(CHECK.check_channel("bench-appbundle"), "bench-appbundle")
        self.assertEqual(CHECK.check_channel("bench-2"), "bench-2")
        for channel in ("", "internal", "appbundle", "bench-", 'bench-a" or name == "*', "bench-*", "bench-a b"):
            with self.subTest(channel=channel):
                self.assertRaises(CHECK.Refused, CHECK.check_channel, channel)

    def test_a_refused_channel_stops_before_any_request(self):
        with mock.patch.object(CHECK, "http", side_effect=AssertionError("no request expected")):
            with mock.patch.dict(os.environ, {"HAWKBIT_PASSWORD": "x"}), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(CHECK.main(["--host", "hawkbit.example", "--channel", "nightly", "--execute"]), 2)
                self.assertEqual(CHECK.main(["--host", "hawkbit.example", "--channel", "stable", "--cleanup"]), 2)
        self.assertIn("REFUSED", errors.getvalue())

    def test_credentials_only_go_over_https(self):
        self.assertEqual(CHECK.server_root("hawkbit.example", 443, False), "https://hawkbit.example:443")
        # A mistyped port is not a switch to plain http.
        self.assertEqual(CHECK.server_root("hawkbit.example", 8080, False), "https://hawkbit.example:8080")
        self.assertEqual(CHECK.server_root("localhost", 8080, True), "http://localhost:8080")
        self.assertRaises(CHECK.Refused, CHECK.server_root, "hawkbit.example", 8080, True)
        with mock.patch.object(CHECK, "http", side_effect=AssertionError("no request expected")):
            with mock.patch.dict(os.environ, {"HAWKBIT_PASSWORD": "x"}), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(CHECK.main(["--host", "hawkbit.example", "--insecure-http"]), 2)
        self.assertIn("REFUSED", errors.getvalue())

    def test_redirects_are_not_followed(self):
        request = CHECK.urllib.request.Request("https://hawkbit.example/rest/v1/targets", headers={"Authorization": "Basic x"})
        self.assertIsNone(CHECK.NoRedirect().redirect_request(request, None, 302, "Found", {}, "https://elsewhere.example/"))
        self.assertTrue(any(isinstance(handler, CHECK.NoRedirect) for handler in CHECK.OPENER.handlers))

    def test_password_only_comes_from_the_environment(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertRaises(SystemExit, CHECK.parse_arguments, ["--host", "h", "--password", "x"])
        with mock.patch.dict(os.environ, clear=True), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(CHECK.main(["--host", "h"]), 2)

    def test_every_name_of_the_check_carries_the_prefix(self):
        names = [CHECK.SIM_TARGET, CHECK.PLATFORM_FILTER, CHECK.APP_FILTER, *(name for name, _, _ in CHECK.SETS.values())]
        for name in names:
            self.assertEqual(CHECK.require_owned(name), name)
        self.assertEqual(CHECK.PREFIX, "bench-appbundle-")
        for name in ("nightly EMMC", "bench-appbundle", "x-bench-appbundle-1", "", None):
            self.assertRaises(CHECK.Refused, CHECK.require_owned, name)

    def test_filter_queries_name_the_simulated_target(self):
        for query in (CHECK.platform_query("bench-appbundle"), CHECK.app_query("bench-appbundle")):
            CHECK.check_filter_query(query)
            self.assertIn('attribute.update_channel == "bench-appbundle"', query)
            self.assertIn('attribute.boot_mode == "bench-sim"', query)
            self.assertIn('controllerId == "bench-appbundle-sim-01"', query)
        self.assertIn('attribute.installed_version != "BENCH-P2"', CHECK.platform_query("bench-appbundle"))
        self.assertIn('attribute.installed_version == "BENCH-P2"', CHECK.app_query("bench-appbundle"))
        self.assertRaises(CHECK.Refused, CHECK.platform_query, "nightly")

    def test_filter_queries_that_could_reach_other_targets_are_refused(self):
        sim = 'controllerId == "bench-appbundle-sim-01"'
        for query in (
            'attribute.update_channel == "bench-appbundle"',
            f'{sim} or attribute.update_channel == "nightly"',
            f'attribute.update_channel == "nightly",{sim}',
            f'({sim}) or name == "x"',
            f'{sim} and name == "*"'.replace(" and ", ";"),
            f'name != "x" and {sim} OR name == "y"',
            f'name != "x" and {sim} Or name == "y"',
            f'{sim} and name == "y*"',
            f'{sim} and name=="y"',
            f'name == "x and {sim}"',
            None,
        ):
            with self.subTest(query=query):
                self.assertRaises(CHECK.Refused, CHECK.check_filter_query, query)


class FilterCheckWriteGuardTests(unittest.TestCase):
    OWNED = {"targetfilters": {7}, "distributionsets": {3}, "softwaremodules": {4}, "rollouts": {9}}
    QUERY = CHECK.platform_query("bench-appbundle")

    def allowed(self, method, path, body=None):
        CHECK.check_write(method, path, body, self.OWNED)

    def refused(self, method, path, body=None):
        self.assertRaises(CHECK.Refused, CHECK.check_write, method, path, body, self.OWNED)

    def test_writes_of_the_check_pass(self):
        sim = CHECK.SIM_TARGET
        self.allowed("POST", "targets", [{"controllerId": sim, "name": sim}])
        self.allowed("DELETE", f"targets/{sim}")
        self.allowed("DELETE", f"targets/{sim}/actions/12?force=true")
        self.allowed("POST", "softwaremodules", [{"name": "bench-appbundle-app", "version": "A1", "type": "os"}])
        self.allowed("POST", "softwaremodules/4/artifacts")
        self.allowed("POST", "distributionsets", [{"name": "bench-appbundle-app", "version": "A1"}])
        self.allowed("POST", "distributionsets/3/assignedTargets", [{"id": sim, "type": "forced"}])
        self.allowed("POST", "targetfilters", {"name": CHECK.APP_FILTER, "query": self.QUERY})
        self.allowed("POST", "targetfilters/7/autoAssignDS", {"id": 3, "type": "forced"})
        self.allowed("DELETE", "targetfilters/7/autoAssignDS")
        for kind, identifier in (("targetfilters", 7), ("distributionsets", 3), ("softwaremodules", 4), ("rollouts", 9)):
            self.allowed("DELETE", f"{kind}/{identifier}")

    def test_other_targets_are_out_of_reach(self):
        self.refused("POST", "targets", [{"controllerId": "meticulous-abc-123", "name": "meticulous-abc-123"}])
        self.refused("POST", "targets", [{"controllerId": CHECK.SIM_TARGET, "name": "meticulousX-123"}])
        self.refused("DELETE", "targets/meticulous-abc-123")
        self.refused("DELETE", "targets/meticulous-abc-123/actions/5")
        self.refused("PUT", f"targets/{CHECK.SIM_TARGET}", {"name": "x"})
        self.refused("POST", "distributionsets/3/assignedTargets", [{"id": CHECK.SIM_TARGET}, {"id": "meticulous-abc-123"}])

    def test_objects_the_check_did_not_create_are_out_of_reach(self):
        for kind in ("targetfilters", "distributionsets", "softwaremodules", "rollouts"):
            self.refused("DELETE", f"{kind}/1")
        self.refused("DELETE", "targetfilters/1/autoAssignDS")
        self.refused("POST", "targetfilters/1/autoAssignDS", {"id": 3})
        self.refused("POST", "targetfilters/7/autoAssignDS", {"id": 1})
        self.refused("POST", "distributionsets/1/assignedTargets", [{"id": CHECK.SIM_TARGET}])
        self.refused("PUT", "targetfilters/7", {"query": 'name == "*"'})
        self.refused("PUT", "distributionsets/3", {"requiredMigrationStep": False})

    def test_names_and_queries_are_checked_on_creation(self):
        self.refused("POST", "distributionsets", [{"name": "nightly EMMC", "version": "1"}])
        self.refused("POST", "softwaremodules", [{"name": "bench-appbundle-ok"}, {"name": "nightly Rootfs EMMC"}])
        self.refused("POST", "targetfilters", {"name": "Failures in nightly", "query": self.QUERY})
        self.refused("POST", "targetfilters", {"name": CHECK.APP_FILTER, "query": 'attribute.update_channel == "nightly"'})
        self.refused("POST", "rollouts", {"name": "bench-appbundle-rollout", "targetFilterQuery": self.QUERY})

    def test_deeper_paths_and_empty_bodies_are_refused(self):
        self.refused("DELETE", "distributionsets/3/assignedSM/4")
        self.refused("DELETE", "targetfilters/7/autoAssignDS/1")
        self.refused("POST", "softwaremodules/4/artifacts/1")
        self.refused("DELETE", f"targets/{CHECK.SIM_TARGET}/actions/12/status")
        self.refused("POST", "targets", [])
        self.refused("POST", "targets")
        self.refused("POST", "distributionsets/3/assignedTargets", [])
        self.refused("POST", "distributionsets/3/assignedTargets")
        self.refused("POST", "distributionsets", [])
        self.refused("POST", "targetfilters")
        self.refused("POST", "targetfilters/7/autoAssignDS")

    def test_nothing_else_is_ever_written(self):
        self.refused("PUT", "system/configs/authentication.targettoken.enabled", {"value": True})
        self.refused("DELETE", "system/configs/rollout.approval.enabled")
        self.refused("POST", "rollouts/9/start")
        self.refused("DELETE", "targets")
        self.refused("DELETE", "distributionsets")

    def test_dry_run_client_sends_no_write(self):
        client = CHECK.Mgmt("https://hawkbit.example:443", "admin", "x", may_write=False)
        with mock.patch.object(CHECK, "http", side_effect=AssertionError("no request expected")):
            self.assertRaises(CHECK.Refused, client.write, "DELETE", f"targets/{CHECK.SIM_TARGET}")

    def test_device_requests_stay_on_the_simulated_target(self):
        device = CHECK.Ddi("https://hawkbit.example:443", "DEFAULT", "TargetToken x")
        self.assertEqual(device.base, "https://hawkbit.example:443/DEFAULT/controller/v1/bench-appbundle-sim-01")
        with mock.patch.object(CHECK, "http", side_effect=AssertionError("no request expected")):
            self.assertRaises(CHECK.Refused, device.call, "GET", "-other/configData")


class FakeHawkbit:
    """Enough of hawkBit 1.0.3 to play the check through: targets with
    attributes, filters with auto-assignment, and the rule that a new
    assignment cancels the open actions unless their set is a required
    migration step. `honour_flag=False` gives a server that ignores the flag."""

    PRODUCTION_FILTER = {
        "id": 1, "name": "Downloads from nightly channel, boots from emmc, needs the latest version assigned",
        "query": 'attribute.update_channel == "nightly" and attribute.boot_mode == "emmc"', "autoAssignDistributionSet": 100,
    }

    def __init__(self, honour_flag=True):
        self.honour_flag = honour_flag
        self.next_id = 1000
        self.targets = {"meticulous-field-0001": self.new_target({"update_channel": "nightly", "boot_mode": "emmc"})}
        self.objects = {
            "targetfilters": {1: dict(self.PRODUCTION_FILTER)},
            "rollouts": {2: {"id": 2, "name": "nightly.raucb", "status": "running", "targetFilterQuery": self.PRODUCTION_FILTER["query"]}},
            "distributionsets": {100: {"id": 100, "name": "nightly EMMC", "version": "1", "requiredMigrationStep": False}},
            "softwaremodules": {101: {"id": 101, "name": "nightly Rootfs EMMC", "version": "1"}},
        }
        self.writes = []
        # Action ids the device side reported a result for.
        self.feedback = []

    @staticmethod
    def new_target(attributes=None):
        return {"attributes": dict(attributes or {}), "actions": [], "installed": None, "assigned": None, "polled": False}

    def identifier(self) -> int:
        self.next_id += 1
        return self.next_id

    # Queries: "and" terms over attributes, controllerId and name.

    def matches(self, query: str, controller_id: str, entry: dict) -> bool:
        for term in query.replace("(", "").replace(")", "").split(" and "):
            field, operator, value = re.fullmatch(r'\s*([\w.]+)\s*(==|!=)\s*"?([^"]*)"?\s*', term).groups()
            if field.startswith("attribute."):
                actual = entry["attributes"].get(field.split(".", 1)[1])
            else:
                actual = controller_id if field == "controllerId" else entry.get("name")
            if actual is None and field.startswith("attribute."):
                # As hawkBit: neither == nor != matches a missing attribute.
                return False
            equal = str(actual).startswith(value[:-1]) if value.endswith("*") else actual == value
            if equal != (operator == "=="):
                return False
        return True

    def page(self, entries: list, parameters: dict) -> dict:
        offset, limit = int(parameters.get("offset", 0)), int(parameters.get("limit", 50))
        return {"content": entries[offset:offset + limit], "total": len(entries)}

    # Assignments

    def assign(self, controller_id: str, set_id: int) -> None:
        target = self.targets[controller_id]
        for action in target["actions"]:
            protected = self.honour_flag and self.objects["distributionsets"][action["set"]]["requiredMigrationStep"]
            if action["active"] and not protected:
                action["type"] = "cancel"
        target["actions"].append({"id": self.identifier(), "set": set_id, "active": True, "type": "update"})
        target["assigned"] = set_id

    def auto_assign(self) -> None:
        for entry in self.objects["targetfilters"].values():
            set_id = entry.get("autoAssignDistributionSet")
            for controller_id, target in self.targets.items():
                had_it = any(action["set"] == set_id for action in target["actions"])
                if set_id in self.objects["distributionsets"] and set_id != 100 and not had_it and self.matches(entry["query"], controller_id, target):
                    self.assign(controller_id, set_id)

    def distribution(self, set_id):
        entry = self.objects["distributionsets"].get(set_id)
        return {"id": entry["id"], "name": entry["name"], "version": entry["version"]} if entry else None

    # The two APIs

    def http(self, method, url, headers, body=None, content_type="application/json"):
        parsed = urllib.parse.urlparse(url)
        parameters = dict(urllib.parse.parse_qsl(parsed.query))
        if isinstance(body, (dict, list)):
            body = json.loads(json.dumps(body))
        if "/controller/v1/" in parsed.path:
            return self.device(method, parsed.path.split("/controller/v1/")[1].split("/"), body)
        if method != "GET":
            self.writes.append((method, parsed.path.split("/rest/v1/")[1]))
        self.auto_assign()
        return self.management(method, parsed.path.split("/rest/v1/")[1].split("/"), parameters, body)

    def device(self, method, parts, body):
        controller_id, rest = parts[0], parts[1:]
        target = self.targets[controller_id]
        self.auto_assign()
        if not rest:
            links = {} if target["polled"] else {"configData": {"href": f"https://x/{controller_id}/configData"}}
            target["polled"] = True
            open_actions = [action for action in target["actions"] if action["active"]]
            # As hawkBit: the newest assignment is the one offered; an action
            # being cancelled only shows when nothing newer is open.
            updates = [action for action in open_actions if action["type"] != "cancel"]
            if open_actions:
                first = updates[-1] if updates else open_actions[0]
                kind = "cancelAction" if first["type"] == "cancel" else "deploymentBase"
                links[kind] = {"href": f"https://x/{controller_id}/{kind}/{first['id']}?c=1"}
            return {"config": {"polling": {"sleep": "00:05:00"}}, "_links": links}
        if rest == ["configData"]:
            target["attributes"].update(body["data"])
            return None
        action = next(action for action in target["actions"] if action["id"] == int(rest[1]))
        if rest[2:] == ["feedback"]:
            assert body["status"]["execution"] == "closed"
            self.feedback.append(action["id"])
            action["active"] = False
            if rest[0] == "deploymentBase":
                target["installed"] = action["set"]
        return {}

    def management(self, method, parts, parameters, body):
        kind, rest = parts[0], parts[1:]
        if kind == "system":
            return {"value": rest[1] in ("authentication.targettoken.enabled", "implicit.lock.enabled")}
        if kind == "targets":
            return self.manage_targets(method, rest, parameters, body)

        entries = self.objects[kind]
        if not rest and method == "GET":
            found = [entry for entry in entries.values() if "q" not in parameters or self.matches(parameters["q"].replace("==", ' == "') + '"', "", entry)]
            return self.page(found, parameters)
        if not rest:
            created = []
            for entry in body if isinstance(body, list) else [body]:
                entry = dict(entry, id=self.identifier(), complete=True)
                entries[entry["id"]] = entry
                created.append(entry)
            return created if isinstance(body, list) else created[0]
        entry = entries[int(rest[0])]
        if method == "GET":
            return entry
        if method == "DELETE" and len(rest) == 1:
            del entries[int(rest[0])]
        elif rest[1] == "autoAssignDS":
            entry["autoAssignDistributionSet"] = body["id"] if method == "POST" else None
        elif rest[1] == "assignedTargets":
            for assignment in body:
                self.assign(assignment["id"], int(rest[0]))
        elif rest[1] == "artifacts":
            assert content_type_is_multipart(body)
            return {"id": self.identifier()}
        return None

    def manage_targets(self, method, rest, parameters, body):
        if not rest and method == "POST":
            for entry in body:
                self.targets[entry["controllerId"]] = self.new_target()
            return [dict(entry, securityToken="token", updateStatus="unknown") for entry in body]
        if not rest:
            found = [{"controllerId": controller_id} for controller_id, target in self.targets.items()
                     if self.matches(parameters["q"] if " " in parameters["q"] else parameters["q"].replace("==", ' == "') + '"', controller_id, target)]
            return self.page(found, parameters)
        target = self.targets.get(rest[0])
        if target is None:
            raise CHECK.HttpError(method, "/".join(rest), 404, "")
        if len(rest) == 1 and method == "DELETE":
            del self.targets[rest[0]]
            return None
        if len(rest) == 1:
            in_sync = target["assigned"] is not None and target["assigned"] == target["installed"] and not any(a["active"] for a in target["actions"])
            return {"controllerId": rest[0], "name": rest[0], "updateStatus": "in_sync" if in_sync else "pending"}
        if rest[1] == "attributes":
            return target["attributes"]
        if rest[1] in ("installedDS", "assignedDS"):
            return self.distribution(target[rest[1][:-2]])
        if len(rest) == 2:
            return self.page([dict(action) for action in target["actions"]], parameters)
        action = next(action for action in target["actions"] if action["id"] == int(rest[2]))
        if method == "DELETE":
            if parameters.get("force") == "true":
                # hawkBit only force-quits an action that is being cancelled.
                assert action["type"] == "cancel"
                action["active"] = False
            action["type"] = "cancel"
            return None
        return dict(action, _links={"distributionset": {"href": f"https://x/rest/v1/distributionsets/{action['set']}"}})


def content_type_is_multipart(body) -> bool:
    return isinstance(body, bytes) and b'Content-Disposition: form-data; name="file"' in body


class FilterCheckRunTests(unittest.TestCase):
    def play(self, server: FakeHawkbit, *arguments):
        output = io.StringIO()
        with mock.patch.object(CHECK, "http", side_effect=server.http), mock.patch.object(CHECK.time, "sleep"), \
                mock.patch.object(CHECK, "AUTO_ASSIGN_WAIT", 0), mock.patch.dict(os.environ, {"HAWKBIT_PASSWORD": "x"}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = CHECK.main(["--host", "hawkbit.example", "--reconciler-wait", "0", *arguments])
        return code, output.getvalue()

    def assert_production_untouched(self, server: FakeHawkbit):
        pristine = FakeHawkbit()
        self.assertEqual(server.targets, pristine.targets)
        self.assertEqual(server.objects, pristine.objects)

    def test_dry_run_reads_and_prints_the_plan(self):
        server = FakeHawkbit()
        code, output = self.play(server)

        self.assertEqual(code, 0, output)
        self.assertEqual(server.writes, [])
        self.assertIn("Plan (nothing below was done", output)
        self.assert_production_untouched(server)

    def test_execute_passes_and_leaves_nothing_behind(self):
        server = FakeHawkbit()
        code, output = self.play(server, "--execute")

        self.assertEqual(code, 0, output)
        self.assertNotIn("FAIL", output)
        for step in range(15):
            self.assertIn(f"Step {step}:", output)
        self.assertIn("the full image stays open and is not being cancelled", output)
        self.assert_production_untouched(server)
        # The upload script's cancel, as it sends it, and what PASS covers.
        cancels = [path for method, path in server.writes if method == "DELETE" and "/actions/" in path]
        self.assertEqual(len(cancels), 2, cancels)
        self.assertEqual(cancels[0], cancels[1])
        self.assertIn("PASS  expected: the flag does not stop that cancel", output)
        self.assertIn("A flagged full image does NOT survive hawkbit-upload.py", output)
        self.assertIn("CHECK 2: PASS (filter auto-assignment and manual assignment only; rollouts and the reconciler were not exercised)", output)

    def test_an_action_of_a_foreign_set_gets_no_feedback_and_stops_the_run(self):
        class Reaching(FakeHawkbit):
            """A production filter starts to match the simulated target in the
            middle of the run, when it reports the new platform."""

            def device(self, method, parts, body):
                answer = super().device(method, parts, body)
                if parts[1:] == ["configData"] and body["data"].get("installed_version") == CHECK.NEW_PLATFORM:
                    self.assign(parts[0], 100)
                    self.foreign = self.targets[parts[0]]["actions"][-1]["id"]
                return answer

        server = Reaching()
        code, output = self.play(server, "--execute")

        self.assertEqual(code, 1, output)
        self.assertRegex(output, r"ABORTED: action #\d+ on the simulated target is for distribution set 100")
        self.assertNotIn(server.foreign, server.feedback)
        # Nothing was answered after it appeared, and the cleanup still ran.
        self.assertTrue(all(identifier < server.foreign for identifier in server.feedback))
        self.assertNotIn("CHECK 2: PASS", output)
        self.assert_production_untouched(server)

    def test_cleanup_goes_on_after_a_failing_or_unreadable_answer(self):
        class Flaky(FakeHawkbit):
            def management(self, method, parts, parameters, body):
                if parts == ["targets", CHECK.SIM_TARGET, "actions"]:
                    raise ValueError("Expecting value: line 1 column 1 (char 0)")
                if method == "DELETE" and parts[0] == "softwaremodules":
                    raise CHECK.HttpError(method, "/".join(parts), 502, "Bad Gateway")
                return super().management(method, parts, parameters, body)

        server = Flaky()
        server.targets[CHECK.SIM_TARGET] = server.new_target()
        server.objects["distributionsets"][50] = {"id": 50, "name": "bench-appbundle-app", "version": "A1", "requiredMigrationStep": False}
        server.objects["softwaremodules"][51] = {"id": 51, "name": "bench-appbundle-app", "version": "A1"}

        code, output = self.play(server, "--cleanup")

        self.assertEqual(code, 1, output)
        self.assertIn(f"FAILED: listing the actions of {CHECK.SIM_TARGET}", output)
        self.assertIn("FAILED: softwaremodule 'bench-appbundle-app:A1' deleted", output)
        # Everything after the failures was still deleted, and what is left is named.
        self.assertNotIn(CHECK.SIM_TARGET, server.targets)
        self.assertNotIn(50, server.objects["distributionsets"])
        self.assertIn("STILL ON THE SERVER:\n    softwaremodules: bench-appbundle-app:A1", output)

    def test_a_server_that_ignores_the_flag_fails_the_check_and_is_still_cleaned(self):
        server = FakeHawkbit(honour_flag=False)
        code, output = self.play(server, "--execute")

        self.assertEqual(code, 1, output)
        self.assertRegex(output, r"FAIL  expected: the full image stays open and is not being cancelled")
        self.assertIn("CHECK 2: FAIL", output)
        self.assert_production_untouched(server)

    def test_leftovers_stop_the_check_and_cleanup_removes_them(self):
        server = FakeHawkbit()
        server.targets[CHECK.SIM_TARGET] = server.new_target()
        server.objects["distributionsets"][50] = {"id": 50, "name": "bench-appbundle-app", "version": "A1", "requiredMigrationStep": False}

        code, output = self.play(server, "--execute")
        self.assertEqual(code, 1, output)
        self.assertIn("run --cleanup first", output)
        self.assertEqual(server.writes, [])

        code, output = self.play(server, "--cleanup")
        self.assertEqual(code, 0, output)
        self.assert_production_untouched(server)

    def test_a_field_machine_on_the_channel_stops_the_check(self):
        server = FakeHawkbit()
        server.targets["meticulous-field-0002"] = server.new_target({"update_channel": "bench-appbundle", "boot_mode": "emmc"})

        code, output = self.play(server, "--execute")

        self.assertEqual(code, 1, output)
        self.assertIn("targets already report the channel", output)
        self.assertEqual(server.writes, [])


if __name__ == "__main__":
    unittest.main()
