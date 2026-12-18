"""The tooling of the app bundle bench checks, as far as it runs without a machine.

make-test-handler-bundle.sh writes the two handler test bundles, whose handler
must stay inert; bench/hawkbit-filter-check.py runs against the production
hawkBit server and must not be able to leave its bench channel. The hawkBit
check is also played through against a small stand-in for the server, to catch
mistakes in the script itself; what the real server does is what the bench run
is for.

bench/check-app-bundle.sh installs app releases on a bench machine and, when
told to, restarts it. Its guards are tested here, and the assertions of its
worker are run against a folder that stands in for the machine. The scenarios
themselves need the machine.
"""

import contextlib
import datetime
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import lzma
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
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
APP_CHECK = BENCH / "check-app-bundle.sh"
APP_WORKER = BENCH / "remote" / "app-bundle-worker.sh"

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


# A command that restarts or stops a machine, as opposed to the word in a message.
RESTART_COMMAND = r"systemctl[^|;&]*\b(reboot|poweroff|halt|kexec)\b|\b(reboot|poweroff|halt)\s+-|\bshutdown\s+(-|now|\+)"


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
                self.assertIsNone(re.search(r"\b(fw_setenv|mark-good|mark-bad|mark-active)\b", line), line)
                # The app bundle check restarts the machine in the scenarios
                # that are about that; AppBundleCheckTests says where and when.
                if script != APP_CHECK:
                    self.assertIsNone(re.search(r"\b(reboot|poweroff)\s*($|[;\"'])|shutdown -|" + RESTART_COMMAND, line), line)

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

    def test_a_firmware_flash_fails_the_downgrade_check_of_the_backend(self):
        """A backend that starts on other firmware files than the ESP32 runs
        flashes them. A newer backend holds the flash while the machine is
        busy and logs no "outdated, upgrading" until it runs. Without asking
        it, the check passes a downgrade that leaves a flash to run on the
        bench machine once the check is over."""
        worker = BENCH / "remote" / "deb-downgrade-worker.sh"
        backend = FakeBackend()
        self.addCleanup(backend.close)
        functions = shell_function(worker, "http_true") + shell_function(worker, "health").replace("http://127.0.0.1:8080", backend.url)
        # Everything else the backend's check asks passes.
        stubs = (
            'function log() { echo "$*"; }\n'
            "function wait_for() { return 0; }\n"
            "function http_ok() { return 0; }\n"
            'function systemctl() { case "$1" in is-failed) return 1 ;; is-active) [ "$2" = -q ] || echo active ;; esac; }\n'
            'function journalctl() { printf "%s" "$JOURNAL"; }\n'
            "ssh_before=active activated_at=@1765076400\n"
        )
        logged = "Firmware 0.2.24 is outdated, upgrading\n"
        held = "Firmware 0.2.24 will be upgraded once the machine rests (status: click to purge)\n"
        cases = [
            # An older backend has no such key.
            ({"esp32_responding": True}, "", None),
            ({"esp32_responding": True}, logged, "THE BACKEND STARTED A FIRMWARE FLASH"),
            ({"esp32_responding": True, "firmware_flash_held": False, "firmware_flashing": False}, "", None),
            ({"esp32_responding": True, "firmware_flash_held": True, "firmware_flashing": False}, held, "THE BACKEND HOLDS A FIRMWARE FLASH"),
            (None, "", None),  # no answer to read: nothing held
        ]
        for smoke, journal, failure in cases:
            with self.subTest(smoke=smoke, journal=journal):
                backend.smoke = smoke
                done = run("bash", "-c", f"{stubs}{functions}\nhealth meticulous-backend", env=dict(os.environ, JOURNAL=journal))
                self.assertEqual(done.returncode, 1 if failure else 0, done.stdout + done.stderr)
                if failure:
                    self.assertIn(f"meticulous-backend: {failure}", done.stdout)

        # The restore put the original build back, and its backend holds the
        # flash as it did before the check: no "NOT RESTORED", which would
        # send the operator to reinstall a package that is in place.
        backend.smoke = {"esp32_responding": True, "firmware_flash_held": True, "firmware_flashing": False}
        done = run("bash", "-c", f"{stubs}{functions}\nhealth meticulous-backend restoring", env=dict(os.environ, JOURNAL=held))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("the backend holds a firmware flash until the machine rests", done.stdout)
        self.assertIn('activate "$app" && health "$app" restoring', worker.read_text())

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


def shell_function(script: Path, name: str) -> str:
    """The text of one function of a shell script."""
    found = re.search(rf"^function {name}\(\) \{{\n.*?^\}}\n", script.read_text(), re.S | re.M)
    assert found, name
    return found.group(0)


class AppBundleCheckTests(unittest.TestCase):
    """The Mac side of check 4. Everything here stops before the first ssh."""

    MACHINE = "192.0.2.1"  # TEST-NET-1: never contacted

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.bundles = self.folder / "bundles"
        self.bundles.mkdir()
        self.script = APP_CHECK.read_text()

    def bundle(self, name: str):
        (self.bundles / name).write_bytes(b"")

    def check(self, *arguments, **options):
        return run(APP_CHECK, "--out", self.folder / "out", "--bundles", self.bundles, *arguments, **options)

    def scenario_table(self) -> list[str]:
        """The first column of the scenario table of the README."""
        section = (BENCH / "README.md").read_text().split("## Check 4: app bundle by USB")[1].split("\n## ")[0]
        return re.findall(r"^\| (\d+) \|", section, re.M)

    def test_every_scenario_of_the_procedure_has_its_function(self):
        numbers = [str(number) for number in range(1, 20)]
        self.assertEqual(self.scenario_table(), numbers)
        for name in [*numbers, "evening", "morning"]:
            self.assertIn(f"\nfunction scenario_{name}() {{\n", self.script)
            self.assertIn(f'begin {name} "', shell_function(APP_CHECK, f"scenario_{name}"))
        everything = re.search(r'ALL_SCENARIOS="([^"]+)"', self.script).group(1).split()
        # 13 needs an image install by hand in its middle.
        self.assertEqual(everything, [number for number in numbers if number != "13"])

    def test_an_unknown_scenario_is_refused(self):
        for wanted in ("20", "0", "1,nightly", "reboot"):
            with self.subTest(wanted=wanted):
                done = self.check(self.MACHINE, wanted)
                self.assertEqual(done.returncode, 1)
                self.assertIn("not a scenario:", done.stderr)

    def test_a_scenario_that_restarts_the_machine_needs_its_flag(self):
        restarting = re.search(r'REBOOT_SCENARIOS="([^"]+)"', self.script).group(1).split()
        self.assertEqual(restarting, ["3", "11", "14", "15", "19"])
        for name in restarting:
            with self.subTest(scenario=name):
                self.assertIn("reboot_machine ", shell_function(APP_CHECK, f"scenario_{name}") + shell_function(APP_CHECK, "power_cut_at"))
                done = self.check(self.MACHINE, f"1,{name}")
                self.assertEqual(done.returncode, 1)
                self.assertIn(f"scenario {name} restarts the machine: pass --allow-reboot", done.stderr)
        # Nothing else restarts it.
        for name in re.findall(r"^function (scenario_\w+)\(\)", self.script, re.M):
            if name.removeprefix("scenario_") not in restarting:
                self.assertNotIn("reboot_machine", shell_function(APP_CHECK, name), name)
                self.assertNotIn("power_cut_at", shell_function(APP_CHECK, name), name)

    def test_the_machine_is_only_restarted_in_one_place_and_behind_the_flag(self):
        body = shell_function(APP_CHECK, "reboot_machine")
        outside = self.script.replace(body, "")
        for line in outside.splitlines():
            if not line.lstrip().startswith("#"):
                self.assertIsNone(re.search(RESTART_COMMAND, line), line)
        self.assertEqual(len(re.findall(RESTART_COMMAND, body)), 2)
        # First the flag, then the boot counter, then the restart.
        flag = body.index('[ -n "$allow_reboot" ] || die')
        counter = body.index("worker wait-marked-good")
        self.assertLess(flag, counter)
        self.assertLess(counter, re.search(RESTART_COMMAND, body).start())
        # As part of "all" such a scenario is left out, not run.
        self.assertIn('verdict NOTRUN "this scenario restarts the machine; run it with --allow-reboot"', self.script)

    def test_a_machine_that_comes_back_in_its_other_slot_stops_the_run(self):
        body = shell_function(APP_CHECK, "reboot_machine")
        before = body.index('slot_before="$(worker booted-slot)"')
        after = body.index('slot_after="$(worker booted-slot)"')
        self.assertLess(before, re.search(RESTART_COMMAND, body).start())
        self.assertLess(body.index('wait_boot "$before"'), after)
        self.assertRegex(body[after:], r'if \[ "\$slot_after" != "\$slot_before" \]; then\n\s+verdict FAIL [^\n]+\n\s+stopped=1\n\s+return 1')
        # No scenario runs after that, the machine is not "restored", and
        # nothing is undone in a slot that did not get it.
        loop = self.script.split('\nstopped=""\n')[1]
        self.assertLess(loop.index('if [ -n "$stopped" ]; then'), loop.index('"scenario_$name"'))
        self.assertIn('[ -z "$keep_state" ] && [ -z "$stopped" ]', loop)
        cleanup = shell_function(APP_CHECK, "cleanup")
        self.assertLess(cleanup.index('if [ -n "$stopped" ]; then'), cleanup.index("worker.sh' $leave"))

    def test_after_a_boot_both_units_are_waited_for(self):
        units = re.search(r'BOOT_UNITS="([^"]+)"', self.script).group(1).split()
        self.assertEqual(units, ["meticulous-app-update-boot.service", "meticulous-app-update@boot.service"])
        self.assertIn('worker wait-terminal "$1" "$APPLY_WAIT" $BOOT_UNITS', shell_function(APP_CHECK, "wait_after_boot"))
        # Every restart is followed by that wait or by a wait for the fault.
        for name in ("scenario_3", "scenario_11", "scenario_14", "scenario_15", "scenario_19", "power_cut_at"):
            body = shell_function(APP_CHECK, name)
            if "reboot_machine" in body:
                self.assertIn("wait_after_boot", body, name)
        self.assertNotIn("meticulous-app-update@boot.service ||", self.script)

    def test_the_worker_never_reads_what_the_person_types(self):
        self.assertIn('mssh "bash \'$WORK/worker.sh\'$(quoted "$@")" </dev/null', shell_function(APP_CHECK, "worker"))

    def test_a_scenario_first_waits_for_what_an_earlier_one_left(self):
        body = shell_function(APP_CHECK, "begin")
        self.assertLess(body.index("worker between keep"), body.index('worker wait-no-active "$APPLY_WAIT"'))

    def test_the_return_to_base_waits_for_an_apply_that_is_still_running(self):
        # A scenario that stops early can leave its apply on the way. A base
        # release staged meanwhile would be left staged by that run.
        end = self.script.split('\nscenario="end"\n')[1]
        self.assertLess(end.index('worker wait-no-active "$APPLY_WAIT"'), end.index("to_base"))

    def test_the_backend_of_the_database_scenario_is_the_patched_one(self):
        patch = (BENCH / "backend-next-revision.patch").read_text()
        self.assertEqual(set(re.findall(r'\+pub const DB_VERSION_REQUIRED: &str = "(\w+)"', patch)), {"be4c40000001"})
        self.assertIn("`be4c40000001`", (BENCH / "README.md").read_text())
        # What the worker looks for, so that a downgrade has something to lose.
        self.assertIn("CREATE TABLE bench_note", patch)
        self.assertIn("SELECT count(*) FROM bench_note", APP_WORKER.read_text())
        # Down with a power loss between the conversion and dpkg, and nowhere before it.
        body = shell_function(APP_CHECK, "scenario_19")
        self.assertLess(body.index("hang@applying:install"), body.index("reboot_machine power"))
        self.assertEqual(body.count("reboot_machine"), 1)

    def test_the_firmware_scenario_first_puts_back_what_an_earlier_run_left(self):
        # With flashing still switched off its first half could only fail.
        body = shell_function(APP_CHECK, "scenario_10")
        self.assertLess(body.index("to_base || return"), body.index("worker flashing restore"))
        self.assertLess(body.index("worker flashing restore"), body.index('stage firmware "$delivery"'))

    def test_a_backend_that_does_not_answer_has_no_pending_notification(self):
        function = shell_function(APP_CHECK, "pending_notifications")
        for worker, expected in (("echo 2", 0), ("echo 0", 1), ("return 3", 1), ("echo", 1)):
            with self.subTest(worker=worker):
                done = run("bash", "-c", f"{function}\nfunction worker() {{ {worker}; }}\npending_notifications")
                self.assertEqual(done.returncode, expected, done.stderr)
        body = shell_function(APP_CHECK, "scenario_17")
        self.assertIn('expect "the notification is still pending after the apply" pending_notifications', body)
        self.assertNotIn("pending-count", body)

    def test_bundles_are_found_by_role_and_nothing_else_is_taken(self):
        done = self.check(self.MACHINE, "5")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no bundle for role platform", done.stderr)

        # An image bundle is not a bundle of any role, whatever else its name says.
        self.bundle("rauc_meticulous_emmc_nightly_bench-platform.raucb")
        self.bundle("rauc_meticulous_app_bench-platformx.raucb")
        self.assertIn("no bundle for role platform", self.check(self.MACHINE, "5").stderr)

        self.bundle("rauc_meticulous_app_bench-platform.raucb")
        self.bundle("rauc_meticulous_app_bench-platform-2.raucb")
        done = self.check(self.MACHINE, "5")
        self.assertEqual(done.returncode, 1)
        self.assertIn("more than one bundle for role platform", done.stderr)

    def test_without_bundles_nothing_starts(self):
        done = run(APP_CHECK, "--out", self.folder / "out", self.MACHINE, "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("need the bundles of the roles r1", done.stderr)

    def test_a_complete_set_of_bundles_gets_as_far_as_the_machine(self):
        roles = re.search(r'ROLES="([^"]+)"', self.script).group(1).split()
        for role in roles:
            self.bundle(f"rauc_meticulous_app_bench-{role}-7.raucb")
        # A stand-in ssh that reaches nothing: the first contact is the stop.
        tools = self.folder / "tools"
        tools.mkdir()
        (tools / "ssh").write_text("#!/bin/sh\necho \"$@\" >>\"$SSH_LOG\"\nexit 255\n")
        (tools / "ssh").chmod(0o755)
        environment = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", SSH_LOG=str(self.folder / "ssh.log"))
        done = self.check("--yes", self.MACHINE, "all", env=environment)
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"cannot ssh to root@{self.MACHINE}", done.stderr)
        self.assertEqual(len((self.folder / "ssh.log").read_text().splitlines()), 1)
        # Every role a scenario asks for is a role there is.
        for name in [*map(str, range(1, 20)), "evening", "morning"]:
            listed = run("bash", "-c", f'eval "$(sed -n "/^function roles_of/,/^}}/p" "{APP_CHECK}")"; roles_of {name}')
            self.assertEqual(listed.returncode, 0, name)
            self.assertLessEqual(set(listed.stdout.split()), set(roles), name)

    def test_only_bundles_without_a_slot_image_are_used(self):
        # The machine's rauc is asked about every bundle before the first scenario.
        self.assertLess(self.script.index("rauc info --output-format=json"), self.script.index('"scenario_$name"'))
        self.assertIn('info["images"] or info["hooks"]', self.script)
        # The Mac side installs nothing itself: the worker does, from the folder
        # the checked bundles were copied to.
        self.assertNotIn("rauc install", "\n".join(code_lines(APP_CHECK)).replace("rauc install of the", ""))
        self.assertEqual(set(re.findall(r'worker rauc-install "([^"]+)"', self.script)), {"$WORK/bundles/$role.raucb", "$WORK/bundles/r1.raucb"})

    def test_every_command_sent_to_the_worker_exists_there(self):
        worker = APP_WORKER.read_text()
        used = set(re.findall(r"\b(?:worker|check) ([a-z][a-z0-9-]+)", "\n".join(code_lines(APP_CHECK))))
        self.assertGreater(len(used), 30)
        for command in used:
            self.assertIn(f"\nfunction cmd_{command.replace('-', '_')}() {{\n", worker, command)
        # The clean-up is the worker's too, and runs however the Mac side ends.
        self.assertIn("bash '$WORK/worker.sh' $leave", shell_function(APP_CHECK, "cleanup"))
        self.assertIn("\nfunction cmd_leave() {\n", worker)
        self.assertIn("\ntrap cleanup EXIT\n", self.script)

    def test_every_scenario_compares_slots_and_boot_environment(self):
        compared = re.search(r'BENCH_APP_COMPARED_ITEMS="\\\n([^"]+)"', (BENCH / "lib.sh").read_text()).group(1)
        items = [line.split(":")[0] for line in compared.splitlines()]
        for item in ("rauc-status.json", "central-raucs.txt", "boot-counters.txt", "fw-printenv.txt", "cmdline.txt"):
            self.assertIn(item, items)
        snapshot = (BENCH / "snapshot-state.sh").read_text()
        refused = re.search(r'BENCH_APP_REFUSED_ITEMS="\\\n([^"]+)"', (BENCH / "lib.sh").read_text()).group(1)
        for item in [*items, *(line.split(":")[0] for line in refused.splitlines())]:
            self.assertIn(f"\nitem {item} ", snapshot)
        # 13 is two halves around a boot of the other slot; the other two are
        # the two ends of a night.
        for name in re.findall(r"^function (scenario_\w+)\(\)", self.script, re.M):
            body = shell_function(APP_CHECK, name)
            if name in ("scenario_13", "scenario_evening", "scenario_morning"):
                continue
            self.assertIn("open_scenario", body, name)
            self.assertIn("\n    close_scenario", body, name)
        # A refusal must leave the packages alone as well.
        for name in ("scenario_5", "scenario_6"):
            self.assertIn('close_scenario "$BENCH_APP_REFUSED_ITEMS"', shell_function(APP_CHECK, name))

    def test_the_snapshot_records_what_an_app_update_leaves(self):
        snapshot = (BENCH / "snapshot-state.sh").read_text()
        library = (BENCH / "lib.sh").read_text()
        # Hidden, so that a factory reset does not take the journal away.
        self.assertIn('BENCH_APP_TREE="/meticulous-user/.app-update"', library)
        self.assertIn('BENCH_APP_RUN="/run/meticulous-app-update"', library)
        self.assertIn("'$BENCH_APP_TREE' '$BENCH_APP_RUN'", snapshot)
        for item, source in {
            "app-update-journal.json": '"$(app_slot_tree)/journal.json"',
            "app-update-status.json": '"$app_run/status.json"',
            "app-update-files.txt": "app_update_files",
            "app-update-units-journal.txt": "app_update_units_journal",
        }.items():
            self.assertRegex(snapshot, rf"\nitem {re.escape(item)} .*{re.escape(source)}")
        self.assertIn('"$slot_tree/cache" "$slot_tree/tx"', snapshot)
        self.assertIn("-u 'meticulous-app-update*'", snapshot)
        # For reading afterwards only: an image without the installer still
        # gives a snapshot that validates.
        compared = re.search(r'BENCH_COMPARED_ITEMS="\\\n([^"]+)"', library).group(1)
        self.assertNotIn("app-update", compared)

    def test_the_backend_s_own_trigger_is_masked_wherever_a_release_could_wait(self):
        # After the preflight, before the first scenario.
        setup = self.script.split('\nproblems="$(worker preflight)"')[1]
        self.assertLess(setup.index("worker mask-idle || die"), setup.index('"scenario_$name"'))
        # At the start of every scenario, before anything is waited for or staged.
        begin = shell_function(APP_CHECK, "begin")
        self.assertLess(begin.index("mask_idle_trigger"), begin.index("worker wait-no-active"))
        # After every restart, which clears it.
        reboot = shell_function(APP_CHECK, "reboot_machine")
        self.assertLess(reboot.index('wait_boot "$before"'), reboot.index("mask_idle_trigger"))
        # Before the return to base at the end.
        end = self.script.split('\nscenario="end"\n')[1]
        self.assertLess(end.index("mask_idle_trigger"), end.index("to_base"))
        # Only scenario 2 and "morning" lift it, and the clean-up unless a
        # release was left to wait for 03:00 or the image install.
        lifting = [name for name in re.findall(r"^function (\w+)\(\)", self.script, re.M) if "unmask-idle" in shell_function(APP_CHECK, name)]
        self.assertEqual(lifting, ["installs_by_itself", "scenario_morning"])
        self.assertIn('[ -z "$keep_state" ] || leave="leave hold"', shell_function(APP_CHECK, "cleanup"))
        for name in ("scenario_evening", "scenario_13"):
            self.assertIn("keep_state=1", shell_function(APP_CHECK, name))

    def test_scenario_2_stages_and_reads_each_release_with_the_trigger_masked(self):
        # On a machine that has rested the backend starts the apply step as
        # soon as it sees a release: unmasked, the id and the lockfile could be
        # gone before the bench reads them. "begin" masked it.
        self.assertNotIn("unmask-idle", shell_function(APP_CHECK, "scenario_2").split("installs_by_itself")[0])
        masked, unmasks = True, 0
        for line in shell_function(APP_CHECK, "installs_by_itself").splitlines():
            if line.lstrip().startswith("#"):
                continue
            if "mask_idle_trigger" in line:
                masked = True
            elif "worker unmask-idle" in line:
                masked, unmasks = False, unmasks + 1
            elif re.search(r"\bstage r\d|staged_tx|record-lock|boot-smoke-sum", line):
                self.assertTrue(masked, line)
        self.assertEqual(unmasks, 2)

    def test_waits_and_log_queries_use_epoch_times(self):
        for script in (APP_CHECK, APP_WORKER):
            for line in code_lines(script):
                if "--since" in line:
                    self.assertRegex(line, r'--since "@\$', line)
        self.assertIn('"@$scenario_since"', self.script)


class FakeBackend:
    """The few backend routes the worker talks to, and for a whole run the
    backend's own trigger. The backend counts the rest from when the machine
    went idle, and a bench machine has rested for long: so it starts
    meticulous-app-update@idle.service, without a word to the user, at its
    first look at a staged release. It looks twice at once, as on the
    installer's "staged" and on RAUC's end of the run right after it. While
    the unit is masked a start fails, and the next try comes RETRY seconds
    later (a minute on a machine), twice as long after each try; after
    STARTS_MAX failed starts the release is left alone. The REST route
    answers as the backend's does."""

    RETRY = 3.0
    STARTS_MAX = 3

    def __init__(self):
        self.notifications = []
        self.requests = []
        # For a whole run: the journal to follow, what starts the idle
        # trigger, and where the runtime mask of that unit would be.
        self.journal_file = None
        self.apply = None
        self.idle_mask = None
        # Which run is followed: the ids of transactions repeat from run to run.
        self.run = 0
        # The backend's own start and the REST route run the same unit.
        self.applying = threading.Lock()
        self.stopped = threading.Event()
        self.settings = {"disallow_firmware_flashing": False}
        self.os_status = {"status": "IDLE", "progress": 0}
        self.smoke = {"esp32_responding": True, "firmware_version": "0.2.24-491-g7220545c"}
        self.history_stats = (200, {"totalSavedShots": 3, "byProfile": [], "mileage": None})
        backend = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/v1/notifications?acknowledged=false":
                    self.answer(200, backend.pending())
                elif self.path == "/api/v1/settings/disallow_firmware_flashing":
                    self.answer(200, backend.settings["disallow_firmware_flashing"])
                elif self.path == "/api/v1/settings":
                    self.answer(200, backend.settings)
                elif self.path == "/api/v1/machine/OS_update_status":
                    self.answer(200, backend.os_status)
                elif self.path == "/api/v1/smoke-validation":
                    self.answer(200, backend.smoke)
                elif self.path == "/api/v1/history/stats":
                    self.answer(*backend.history_stats)
                else:
                    self.answer(404, {"error": "no such route"})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else None
                backend.requests.append((self.path, body))
                if self.path == "/api/v1/notifications/acknowledge":
                    backend.notifications = [note for note in backend.notifications if note["id"] != body["id"]]
                    self.answer(200, {"status": "ok"})
                elif self.path == "/api/v1/update/app/apply":
                    staged = backend.staged()
                    if backend.journal_file and not staged:
                        self.answer(409, {"status": "error", "error": "no update is staged"})
                    elif backend.idle_masked():
                        self.answer(500, {"status": "error", "error": "Unit meticulous-app-update@idle.service is masked."})
                    else:
                        backend.start_apply()
                        self.answer(202, {"status": "started", "transaction": staged["id"] if staged else "7-3fa9c1d2e4b6"})
                elif self.path == "/api/v1/settings":
                    backend.settings.update(body)
                    self.answer(200, backend.settings)
                else:
                    self.answer(404, {"error": "no such route"})

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        threading.Thread(target=self.rest_and_apply, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def staged(self):
        if not self.journal_file:
            return None
        return json.loads(self.journal_file.read_text()).get("staged")

    def pending(self) -> list:
        """What is listed as unacknowledged: only what a test put there."""
        return list(self.notifications)

    def follow(self, journal_file=None, apply=None, idle_mask=None):
        """What a run of a test follows; nothing when called without. Waits
        for an apply on the way, which writes into the test's folder."""
        with self.applying:
            self.journal_file, self.apply, self.idle_mask = journal_file, apply, idle_mask
            self.run += 1

    def start_apply(self):
        with self.applying:
            if self.apply:
                self.apply()

    def idle_masked(self) -> bool:
        try:
            return self.idle_mask is not None and os.readlink(self.idle_mask) == "/dev/null"
        except OSError:
            return False

    def rest_and_apply(self):
        tried, failures, spacing, due = None, 0, 0.0, 0.0
        while not self.stopped.wait(0.05):
            # A test may end, and take its folder away, at any moment.
            with contextlib.suppress(Exception):
                staged = self.staged() if self.apply else None
                if not staged:
                    tried = None
                    continue
                if (self.run, staged["id"]) != tried:
                    tried, failures, spacing, looks = (self.run, staged["id"]), 0, 0.0, 2
                elif failures < self.STARTS_MAX and time.monotonic() >= due:
                    looks = 1
                else:
                    continue
                for _ in range(looks):
                    started = not self.idle_masked()
                    if started:
                        self.start_apply()
                    else:
                        failures += 1
                    # Also after a run that left the release staged.
                    spacing = spacing * 2 if spacing else self.RETRY
                    due = time.monotonic() + spacing
                    if started or failures >= self.STARTS_MAX:
                        break

    def close(self):
        self.stopped.set()
        self.server.shutdown()
        self.server.server_close()


STUBS = {
    # Units listed in $STUB/active are running; "show" reads $STUB/show/<unit>.<property>.
    # A runtime mask is the link under /run that systemd makes.
    "systemctl": r"""
echo "systemctl $*" >>"$STUB/calls"
masks="$BENCH_APP_ROOT/run/systemd/system"
case "$1" in
is-active)
    for last in "$@"; do :; done
    grep -qx "$last" "$STUB/active" 2>/dev/null
    ;;
show)
    for last in "$@"; do :; done
    cat "$STUB/show/$last.$3" 2>/dev/null || echo ""
    ;;
mask)
    [ "$2" != --runtime ] || { mkdir -p "$masks" && ln -sf /dev/null "$masks/$3"; }
    ;;
unmask)
    [ "$2" != --runtime ] || rm -f "$masks/$3"
    ;;
start)
    for last in "$@"; do :; done
    if [ "$(readlink "$masks/$last" 2>/dev/null)" = /dev/null ]; then
        echo "Failed to start $last: Unit $last is masked." >&2
        exit 1
    fi
    echo "$last" >>"$STUB/active"
    case "$last" in
    meticulous-app-update@*) [ ! -x "$STUB/bin/fake-machine" ] || "$STUB/bin/fake-machine" apply "$last" ;;
    esac
    ;;
stop) for last in "$@"; do :; done; grep -vx "$last" "$STUB/active" >"$STUB/active.new"; mv "$STUB/active.new" "$STUB/active" ;;
esac
""",
    # $STUB/journal.<unit> if there is one for the unit asked for, else $STUB/journal.
    "journalctl": r"""
echo "journalctl $*" >>"$STUB/calls"
unit=""
while [ $# -gt 0 ]; do
    [ "$1" != "-u" ] || unit="$2"
    shift
done
if [ -f "$STUB/journal.$unit" ]; then cat "$STUB/journal.$unit"; else cat "$STUB/journal" 2>/dev/null; fi
""",
    # $STUB/dpkg/<package> holds "ii <version>".
    "dpkg-query": r"""
for last in "$@"; do :; done
case "$*" in
*'-f=${Version} '*) sed 's/^...//' "$STUB/dpkg/$last" 2>/dev/null ;;
*) cat "$STUB/dpkg/$last" 2>/dev/null ;;
esac
""",
    "busctl": "echo 's \"idle\"'\n",
    "rauc": r"""
if [ -e "$BENCH_APP_ROOT/meticulous-user/bundleVerify.raucb" ]; then download=present; else download=absent; fi
echo "rauc $* (hawkBit download: $download; client: $(grep -cx rauc-hawkbit-updater.service "$STUB/active"))" >>"$STUB/calls"
if [ -x "$STUB/bin/fake-machine" ]; then
    for last in "$@"; do :; done
    [ "$1" != mount ] || exec "$STUB/bin/fake-machine" mount "$last" "${2#--mount=}"
    exec "$STUB/bin/fake-machine" "$1" "$last"
fi
echo "installing"
exit "$(cat "$STUB/rauc-exit" 2>/dev/null || echo 0)"
""",
    "flock": 'echo "flock $*" >>"$STUB/calls"\n',
    # What "rauc mount" put there goes away with the mount.
    "umount": 'echo "umount $*" >>"$STUB/calls"\nrm -r "$1"\n',
    # Stands in for /usr/local/bin/meticulous-app-update.
    "app-update": r"""
echo "app-update $*" >>"$STUB/calls"
case "$1" in
status) cat "$STUB/status.json" ;;
attributes) cat "$STUB/attributes.json" ;;
api) cat "$STUB/api.json" 2>/dev/null || echo '{"installer_api":[1],"journal_schema":1}' ;;
restore)
    [ ! -x "$STUB/bin/fake-machine" ] || exec "$STUB/bin/fake-machine" restore
    exit "$(cat "$STUB/restore-exit" 2>/dev/null || echo 0)"
    ;;
esac
""",
}

# For a whole run of the Mac side: ssh and scp that end on this computer, in
# the folder that stands in for the machine.
RUN_STUBS = {
    "ssh": r"""
while [ $# -gt 0 ]; do
    case "$1" in
    -o | -O) shift 2 ;;
    -*) shift ;;
    *) break ;;
    esac
done
shift
[ $# -gt 0 ] || exit 0
command="$*"
exec bash -c "${command//\/meticulous-user/$BENCH_APP_ROOT/meticulous-user}"
""",
    "scp": r"""
files=()
while [ $# -gt 0 ]; do
    case "$1" in
    -o) shift 2 ;;
    -q) shift ;;
    *) files+=("$1"); shift ;;
    esac
done
last=$((${#files[@]} - 1))
destination="${files[$last]#*:}"
unset "files[$last]"
exec cp "${files[@]}" "${destination//\/meticulous-user/$BENCH_APP_ROOT/meticulous-user}"
""",
    "hostname": "echo meticulous-bench\n",
    # Never near 03:00, whenever the tests run.
    "date": 'case "$1" in +%H%M) echo 1130 ;; *) exec /bin/date "$@" ;; esac\n',
    # What snapshot-state.sh leaves, without a machine to read it from.
    "snapshot-state.sh": r"""
mkdir -p "$2"
for item in rauc-status.json central-raucs.txt fw-printenv.txt cmdline.txt blkid.txt scheduled-shutdown.txt \
    image-identity.txt app-packages.txt app-files.txt; do
    echo "$item of the stand-in" >"$2/$item"
done
left=3
[ -z "${3:-}" ] || left="${SNAPSHOT_LEFT_AFTER:-3}"
printf 'BOOT_A_LEFT=%s\nBOOT_B_LEFT=3\nBOOT_ORDER=A B\n' "$left" >"$2/boot-counters.txt"
echo "$2 ${3:-}" >>"$STUB/snapshots"
""",
}

# What scripts/meticulous-app-update does, as far as the Mac side can tell the
# difference: it stages what "rauc install" hands it, applies what is staged
# when the apply step is started, and keeps the journal. Not the installer: it
# installs nothing. Where the installer changes what the bench reads (the
# handler's outcome, a reason, what "restore --base" does), this has to follow.
FAKE_MACHINE = r'''#!/usr/bin/env python3
import hashlib, json, os, shutil, sys, time
from pathlib import Path

ROOT, STUB = Path(os.environ["BENCH_APP_ROOT"]), Path(os.environ["STUB"])
SLOT = ROOT / "meticulous-user" / ".app-update" / "A"
RUN = ROOT / "run" / "meticulous-app-update"
COMMITTED, BASE = ROOT / "opt" / "app-lock.json", ROOT / "opt" / "meticulous-base-debs" / "app-lock.json"


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    # The stand-in backend reads the journal while this runs.
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(value))
    os.replace(part, path)


def pins(lock):
    return {name: (app["version"], app["sha256"]) for name, app in lock["apps"].items()}


def lock_id(lock):
    return hashlib.sha256(json.dumps([lock["release"]["version"], pins(lock)], sort_keys=True).encode()).hexdigest()


def outcome(code, reason, release, origin):
    write(RUN / "last-stage.json", {"at": int(time.time()), "exit_code": code, "reason": reason,
                                    "message": f"{release}: {reason}.", "release": release, "origin": origin})
    return 0 if code == 0 else 1


def stage(lock, origin, refuse=None, fails=False, handler=True):
    journal, release, identifier = read(SLOT / "journal.json"), lock["release"]["version"], lock_id(lock)
    if refuse:
        return outcome(refuse[0], refuse[1], release, origin)

    def done(code, reason):
        if handler:
            return outcome(code, reason, release, origin)
        # "restore --base" is the tool called by hand, not a handler run: it
        # says what it did and leaves no outcome behind.
        print(f"app-update: {release}: {reason}.")
        return code

    def supersede(reason):
        journal["history"].append(dict(journal["staged"], state="superseded", error={"reason": reason}))
        shutil.rmtree(SLOT / "tx" / journal["staged"]["id"])
        journal["staged"] = None

    staged = journal["staged"]
    if identifier == lock_id(read(COMMITTED)):
        if staged:
            supersede("recalled")
            write(SLOT / "journal.json", journal)
        return done(0, "already_installed")
    if staged and staged["lock_id"] == identifier:
        return done(0, "already_staged")
    if origin == "hawkbit" and journal["bad"].get(identifier, {}).get("count", 0) >= 2:
        return outcome(30, "known_bad", release, origin)
    if staged:
        supersede("newer_bundle")
    journal["seq"] += 1
    name = f"{journal['seq']}-{identifier[:12]}"
    (SLOT / "tx" / name).mkdir(parents=True)
    write(SLOT / "tx" / name / "app-lock.json", lock)
    journal["staged"] = {"id": name, "lock_id": identifier, "origin": origin, "trigger": None, "state": "staged", "step": None,
                         "to": {"release": release}, "times": {"staged": int(time.time()), "finished": None}, "error": None, "fails": fails}
    write(SLOT / "journal.json", journal)
    return done(0, "ok")


def bundle_lock(bundle):
    lock = read(BASE)
    lock["release"] = {"version": bundle["release"], "kind": "app"}
    for package, version in bundle.get("apps", {}).items():
        content = f"{package}={version}".encode()
        lock["apps"][package] = {"version": version, "architecture": "arm64", "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    return lock


def apply(trigger):
    journal = read(SLOT / "journal.json")
    done = journal["staged"]
    if not done:
        return 0
    lock, committed, base = read(SLOT / "tx" / done["id"] / "app-lock.json"), pins(read(COMMITTED)), pins(read(BASE))
    plan = []
    for package, pin in pins(lock).items():
        if pin == committed[package]:
            plan.append({"package": package, "action": "skip", "source": "installed", "file": None})
        else:
            plan.append({"package": package, "action": "install", "source": "base" if pin == base[package] else "payload", "file": "x"})
    done.update(trigger=trigger, plan=plan)
    done["times"]["started"] = int(time.time())
    if done.pop("fails"):
        done.update(state="rolled_back", error={"reason": "smoke"})
        bad = journal["bad"].setdefault(done["lock_id"], {"count": 0})
        bad["count"] += 1
    else:
        write(COMMITTED, lock)
        shutil.rmtree(SLOT / "cache")
        (SLOT / "cache").mkdir()
        for package, (version, _) in pins(lock).items():
            (STUB / "dpkg" / package).write_text(f"ii {version}")
            if pins(lock)[package] != base[package]:
                (SLOT / "cache" / f"{package}_{version}_arm64.deb").write_text(f"{package}={version}")
        done.update(state="applied", smoke={"status": "pass"})
        journal["bad"] = {}
    done["times"]["finished"] = int(time.time())
    journal["history"].append(done)
    journal["staged"] = None
    shutil.rmtree(SLOT / "tx" / done["id"])
    write(SLOT / "journal.json", journal)
    write(STUB / "status.json", {"schema": 1, "capable": True, "release_match": True, "state": done["state"],
                                 "release": read(COMMITTED)["release"]["version"]})
    return 0


def main(command, argument=None, prefix=None):
    if command == "restore":
        return stage(read(BASE), "manual", handler=False)
    if command == "apply":
        return apply(argument.split("@")[1].split(".")[0])
    bundle = read(Path(argument))
    if command == "info":
        print(json.dumps({"compatible": "rauc-meticulous-update", "version": bundle["release"], "images": bundle.get("images", []), "hooks": [],
                          "description": f"Meticulous app release {bundle['release']} for platform {bundle.get('platform', '2026M1602-bench')}"}))
        return 0
    if command == "mount":
        (Path(prefix) / "bundle").mkdir(parents=True)
        write(Path(prefix) / "bundle" / "app-lock.json", bundle_lock(bundle))
        return 0
    if command == "install":
        origin = "usb" if (RUN / "usb-origin").exists() else "hawkbit" if argument.endswith("bundleVerify.raucb") else "manual"
        return stage(bundle_lock(bundle), origin, bundle.get("refuse"), bundle.get("fails", False))
    return 64


sys.exit(main(*sys.argv[1:]))
'''

BACKEND_PIN = {"version": "1.0.1+g0a1b2c3d", "architecture": "arm64", "sha256": "", "size": 4}


class MachineStandIn(unittest.TestCase):
    """A folder that stands in for the machine, stand-ins for systemctl,
    journalctl, dpkg-query, rauc and the installer, and a stand-in backend.
    What the real ones answer is what the bench is for."""

    APPS = None

    @classmethod
    def setUpClass(cls):
        cls.APPS = load(REPO_ROOT / "generate-app-lock.py", "generate_app_lock").APPS
        cls.backend = FakeBackend()
        cls.addClassCleanup(cls.backend.close)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.root = self.folder / "root"
        self.stub = self.folder / "stub"
        self.work = self.folder / "work"
        self.slot = self.root / "meticulous-user" / ".app-update" / "A"
        self.run_dir = self.root / "run" / "meticulous-app-update"
        for path in (self.slot / "cache", self.slot / "tx", self.run_dir, self.root / "proc", self.root / "opt" / "meticulous-base-debs",
                     self.root / "tmp", self.stub / "show", self.stub / "dpkg", self.stub / "bin", self.work):
            path.mkdir(parents=True)
        (self.root / "proc" / "cmdline").write_text("console=ttymxc1,115200 rauc.slot=A root=/dev/mmcblk2p3\n")
        (self.root / "proc" / "uptime").write_text("5000.25 9000.10\n")
        shutil.copy(APP_WORKER, self.work / "worker.sh")
        for name, text in STUBS.items():
            (self.stub / "bin" / name).write_text("#!/bin/sh\n" + text.lstrip())
            (self.stub / "bin" / name).chmod(0o755)
        (self.stub / "calls").write_text("")
        self.active("meticulous-backend.service", "meticulous-dial.service", "meticulous-watcher.service", "rauc-hawkbit-updater.service")
        self.backend.notifications = []
        self.backend.requests = []
        self.backend.settings = {"disallow_firmware_flashing": False}
        self.backend.follow()
        self.addCleanup(self.backend.follow)
        self.environment = dict(
            os.environ, PATH=f"{self.stub / 'bin'}:{os.environ['PATH']}", STUB=str(self.stub),
            BENCH_APP_ROOT=str(self.root), BENCH_APP_API=self.backend.url, BENCH_APP_POLL="0",
            BENCH_APP_QUIET="0", BENCH_APP_TOOL=str(self.stub / "bin" / "app-update"),
        )
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged", origin="usb"))
        self.lock("committed", "2026M1602-bench", "platform")
        self.lock("base", "2026M1602-bench", "platform")
        self.status(release="2026M1602-bench")

    # --- The machine's state ---

    def active(self, *units):
        (self.stub / "active").write_text("".join(f"{unit}\n" for unit in units))

    def transaction(self, identifier, state, step=None, **fields):
        return {"id": identifier, "state": state, "step": step, "to": {"release": "bench-r1"},
                "times": {"staged": 100, "installed": None, "finished": None}, "error": None, **fields}

    def journal(self, active=None, staged=None, history=()):
        (self.slot / "journal.json").write_text(json.dumps(
            {"schema": 1, "rev": 9, "slot": "A", "seq": 7, "active": active, "staged": staged, "history": list(history), "bad": {}}))

    def lock(self, which, release, kind, **pins):
        apps = {app: {"version": "1.0.0", "architecture": "arm64", "sha256": "0" * 64, "size": 1} for app in self.APPS}
        apps.update(pins)
        path = self.root / "opt" / ("app-lock.json" if which == "committed" else "meticulous-base-debs/app-lock.json")
        path.write_text(json.dumps({"schema": 2, "release": {"version": release, "kind": kind}, "apps": apps}, indent=2))
        if which == "committed":
            for app, pin in apps.items():
                (self.stub / "dpkg" / app).write_text(f"ii {pin['version']}")

    def status(self, **fields):
        (self.stub / "status.json").write_text(json.dumps({"schema": 1, "capable": True, "release_match": True, "state": "none", **fields}))

    def stage_outcome(self, **fields):
        (self.run_dir / "last-stage.json").write_text(json.dumps(
            {"at": 150, "exit_code": 0, "reason": "ok", "message": "Release bench-r1 is staged.", "release": "bench-r1", "origin": "usb", **fields}))

    def calls(self) -> list[str]:
        return (self.stub / "calls").read_text().splitlines()

    def worker(self, *arguments):
        return run("bash", self.work / "worker.sh", *arguments, env=self.environment)

    def assert_passes(self, *arguments):
        done = self.worker(*arguments)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("FAIL ", done.stdout)
        return done.stdout

    def assert_fails(self, *arguments):
        done = self.worker(*arguments)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("FAIL ", done.stdout)
        return done.stdout


class AppBundleWorkerTests(MachineStandIn):
    """The worker's commands, one at a time."""

    # --- Reading the journal ---

    def test_a_transaction_is_found_by_its_place_or_its_id(self):
        old = self.transaction("5-aaaaaaaaaaaa", "rolled_back")
        last = self.transaction("6-bbbbbbbbbbbb", "applied")
        self.journal(active=self.transaction("8-cccccccccccc", "verifying", "smoke"),
                     staged=self.transaction("9-dddddddddddd", "staged"), history=[old, last])
        for selector, identifier in {"active": "8-cccccccccccc", "staged": "9-dddddddddddd", "last": "6-bbbbbbbbbbbb",
                                     "current": "8-cccccccccccc", "5-aaaaaaaaaaaa": "5-aaaaaaaaaaaa"}.items():
            self.assertEqual(self.worker("tx-id", selector).stdout.strip(), identifier, selector)
        self.assertEqual(self.worker("journal-summary").stdout.strip(), "active=8-cccccccccccc staged=9-dddddddddddd last=6-bbbbbbbbbbbb:applied")

        self.journal(history=[old, last])
        self.assertEqual(self.worker("tx-id", "current").stdout.strip(), "6-bbbbbbbbbbbb")
        for selector in ("active", "staged", "1-000000000000"):
            done = self.worker("tx-id", selector)
            self.assertEqual((done.returncode, done.stdout), (1, ""), selector)

    def test_a_journal_that_is_missing_or_torn_is_no_transaction(self):
        for content in (None, '{"schema": 1, "sta'):
            (self.slot / "journal.json").unlink(missing_ok=True)
            if content:
                (self.slot / "journal.json").write_text(content)
            self.assertEqual(self.worker("tx-id", "current").returncode, 1)
            self.assertIn("FAIL the journal has no transaction 'staged'", self.assert_fails("expect-tx", "staged", "state=staged"))

    def test_fields_are_compared_as_patterns_and_a_miss_fails_the_command(self):
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "rolled_back", trigger="boot", attempts={"verify": 2},
                                               error={"reason": "installer_error"}, firmware={"changed": True, "result": None})])
        output = self.assert_passes("expect-tx", "last", "state=rolled_back", "trigger=boot", "attempts.verify=2",
                                    "error.reason=installer_*", "firmware.changed=true", "firmware.result=", "trigger!=dial")
        self.assertIn('PASS transaction 6-bbbbbbbbbbbb: error.reason is "installer_error"', output)
        self.assertEqual(output.count("PASS "), 7)

        output = self.assert_fails("expect-tx", "last", "state=applied", "trigger=boot", "error.reason!=installer_error")
        self.assertIn('FAIL transaction 6-bbbbbbbbbbbb: state is "rolled_back", expected "applied"', output)
        self.assertIn('expected anything but "installer_error"', output)
        self.assertEqual(output.count("PASS "), 1)

        self.assert_passes("expect-journal", "staged=", "active=", "rev=9")
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged"))
        self.assert_fails("expect-journal", "staged=")

    def test_status_and_attributes_come_from_the_installer(self):
        self.status(release="bench-r1", state="staged")
        (self.stub / "attributes.json").write_text(json.dumps({"app_update_state": "rolled_back", "app_update_error": "smoke:dial_service,dial_ready",
                                                              "app_smoke_status": "fail", "app_smoke_failed_checks": "dial_service"}))
        self.assert_passes("expect-status", "release=bench-r1", "state=staged", "capable=true")
        self.assert_passes("expect-attr", "app_update_state=rolled_back", "app_update_error=smoke:*", "app_smoke_status!=none", "app_smoke_failed_checks!=none")
        self.assert_fails("expect-attr", "app_update_error=none")
        self.assertIn("app-update status --json", self.calls())
        self.assertIn("app-update attributes", self.calls())

        (self.stub / "attributes.json").write_text("Traceback")
        self.assertIn("is missing or not JSON", self.assert_fails("expect-attr", "app_update_state=staged"))

    def test_the_handler_outcome_must_be_newer_than_the_delivery(self):
        self.stage_outcome()
        output = self.assert_passes("expect-stage", "150", "0", "ok", "usb", "bench-r1")
        self.assertIn("INFO handler message: Release bench-r1 is staged.", output)
        self.assertIn("no handler outcome since the delivery", self.assert_fails("expect-stage", "151", "0", "ok"))

        self.stage_outcome(exit_code=21, reason="platform_mismatch", message="This update is for another platform.")
        self.assert_passes("expect-stage", "100", "21", "platform_mismatch", "usb")
        self.assertIn('exit_code is "21", expected "0"', self.assert_fails("expect-stage", "100", "0", "ok"))

        self.assert_passes("wait-stage", "150", "5")
        done = self.worker("wait-stage", "151", "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no handler ran within 1 s", done.stdout)

    def test_a_delivery_starts_after_the_second_of_the_outcome_before_it(self):
        # The installer writes whole seconds, and "since" itself counts as new.
        self.assertEqual(self.worker("stage-since").returncode, 0)
        self.stage_outcome(at=int(time.time()) - 5)
        self.assertLessEqual(abs(int(self.worker("stage-since").stdout) - time.time()), 2)

        left = int(time.time())
        self.stage_outcome(at=left)
        since = int(self.worker("stage-since").stdout)
        self.assertGreater(since, left)
        self.assertIn("no handler outcome since the delivery", self.assert_fails("expect-stage", str(since), "0", "ok"))
        self.assertEqual(self.worker("wait-stage", str(since), "1").returncode, 1)
        (self.run_dir / "last-stage.json").unlink()
        self.assertEqual(self.worker("wait-stage", "0", "1").returncode, 1)

    def test_waiting_for_a_state_ends_with_it_or_with_the_time(self):
        self.journal(active=self.transaction("7-3fa9c1d2e4b6", "verifying", "smoke"))
        for place in ("verifying", "verifying:smoke", "verifying:*", "appl*"):
            done = self.worker("wait-state", "7-3fa9c1d2e4b6", "1", "applying", place)
            self.assertEqual(done.returncode, 0 if place != "appl*" else 1, place)
        self.assertIn("still at 'verifying:smoke' after 1 s", self.worker("wait-state", "active", "1", "applied").stdout)

        done = self.worker("wait-terminal", "7-3fa9c1d2e4b6", "1")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.worker("wait-no-active", "1").returncode, 1)
        for state in ("applied", "rolled_back", "failed", "refused", "superseded"):
            self.journal(history=[self.transaction("7-3fa9c1d2e4b6", state)])
            self.assertEqual(self.worker("wait-terminal", "7-3fa9c1d2e4b6", "1").returncode, 0, state)
            # A transaction that is over is not waited for at a place it left.
            done = self.worker("wait-state", "7-3fa9c1d2e4b6", "30", "applying", "verifying")
            self.assertEqual(done.returncode, 1, state)
            self.assertIn(f"the transaction is over ('{state}')", done.stdout)
        self.assertEqual(self.worker("wait-state", "7-3fa9c1d2e4b6", "1", "superseded").returncode, 0)
        self.assertEqual(self.worker("wait-no-active", "1").returncode, 0)
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged"))
        self.assertEqual(self.worker("wait-no-active", "1").returncode, 0)

    def test_waiting_for_a_release_to_be_staged_and_for_a_unit_to_end(self):
        self.assertEqual(self.worker("wait-staged", "bench-r1", "1").returncode, 0)
        done = self.worker("wait-staged", "bench-r2", "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("release bench-r2 was not staged within 1 s", done.stdout)

        unit = "meticulous-app-update@timer.service"
        (self.stub / "show" / f"{unit}.ActiveState").write_text("inactive\n")
        self.assertEqual(self.worker("wait-unit", unit, "1").returncode, 0)
        (self.stub / "show" / f"{unit}.ActiveState").write_text("activating\n")
        done = self.worker("wait-unit", unit, "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"{unit} is still running after 1 s", done.stdout)

    def test_a_run_that_ended_without_ending_the_transaction_is_a_deferral(self):
        (self.run_dir / "status.json").write_text(json.dumps({"blocked": {"reason": "rauc_busy", "at": 160}}))
        (self.stub / "show" / "meticulous-app-update@manual.service.ActiveState").write_text("inactive\n")
        done = self.worker("wait-terminal", "7-3fa9c1d2e4b6", "30", "meticulous-app-update@manual.service")
        self.assertEqual(done.returncode, 2)
        self.assertIn("left the transaction at 'staged' (blocked: rauc_busy)", done.stdout)

        (self.stub / "show" / "meticulous-app-update@manual.service.ActiveState").write_text("activating\n")
        done = self.worker("wait-terminal", "7-3fa9c1d2e4b6", "1", "meticulous-app-update@manual.service")
        self.assertEqual(done.returncode, 1)

    def test_after_a_boot_the_run_is_gone_only_when_both_units_are(self):
        boot, step = "meticulous-app-update-boot.service", "meticulous-app-update@boot.service"
        self.journal(active=self.transaction("7-3fa9c1d2e4b6", "applying", "install"))
        # The boot unit is installing and the apply step has not been started.
        (self.stub / "show" / f"{boot}.ActiveState").write_text("activating\n")
        (self.stub / "show" / f"{step}.ActiveState").write_text("inactive\n")
        done = self.worker("wait-terminal", "7-3fa9c1d2e4b6", "1", boot, step)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("still at 'applying:install' after 1 s", done.stdout)

        (self.stub / "show" / f"{boot}.ActiveState").write_text("inactive\n")
        (self.stub / "show" / f"{step}.ActiveState").write_text("failed\n")
        done = self.worker("wait-terminal", "7-3fa9c1d2e4b6", "30", boot, step)
        self.assertEqual(done.returncode, 2)
        self.assertIn(f"{boot} {step} ended and left the transaction at 'applying:install'", done.stdout)

    def test_the_installer_hangs_once_its_fault_file_is_used_up(self):
        self.journal(active=self.transaction("7-3fa9c1d2e4b6", "verifying", "smoke"))
        (self.slot / "fault").write_text("hang@verifying:smoke\n")
        self.assertEqual(self.worker("wait-hang", "verifying:smoke", "1").returncode, 1)
        (self.slot / "fault").unlink()
        self.assertEqual(self.worker("wait-hang", "verifying:smoke", "1").returncode, 0)
        done = self.worker("wait-hang", "applying:install", "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("did not stop at applying:install", done.stdout)

    # --- Assertions on the installed set ---

    def test_dpkg_is_compared_with_the_installed_lockfile(self):
        self.lock("committed", "bench-r1", "app", **{"meticulous-backend": BACKEND_PIN})
        self.status(release="bench-r1")
        self.assertIn("PASS dpkg holds all seven packages at the pins of release bench-r1", self.assert_passes("expect-installed"))

        for found in ("ii 1.0.0", "iF 1.0.1+g0a1b2c3d", ""):
            (self.stub / "dpkg" / "meticulous-backend").write_text(found)
            output = self.assert_fails("expect-installed")
            self.assertIn(f"meticulous-backend (dpkg: '{found}', pinned: '1.0.1+g0a1b2c3d')", output)
        (self.stub / "dpkg" / "meticulous-backend").write_text("ii 1.0.1+g0a1b2c3d")

        # The installer also reads the firmware file, which dpkg does not see.
        self.status(release="bench-r1", release_match=False)
        self.assertIn('release_match is "false"', self.assert_fails("expect-installed"))

    def test_the_machine_is_on_base_only_with_the_image_lockfile_and_nothing_pending(self):
        self.journal()
        self.assertEqual(self.worker("release-state").stdout.strip(), "base")

        # A release that pins what the image pins is still not the image's own.
        self.lock("committed", "bench-base", "app")
        self.status(release="bench-base")
        self.assertEqual(self.worker("release-state").stdout.strip(), "bench-base")
        # Nor is one that carries the image's name and another package.
        self.lock("committed", "2026M1602-bench", "platform", **{"meticulous-backend": BACKEND_PIN})
        self.status(release="2026M1602-bench")
        self.assertEqual(self.worker("release-state").stdout.strip(), "2026M1602-bench")
        (self.root / "opt" / "app-lock.json").unlink()
        self.assertEqual(self.worker("release-state").stdout.strip(), "2026M1602-bench")

        # The image's release and packages are base, however the installer
        # wrote the lockfile when it put them back.
        self.lock("committed", "2026M1602-bench", "app")
        self.assertEqual(self.worker("release-state").stdout.strip(), "base")

        self.lock("committed", "2026M1602-bench", "platform")
        self.status(release="2026M1602-bench", release_match=False)
        self.assertEqual(self.worker("release-state").stdout.strip(), "unsettled")
        self.status(release="2026M1602-bench")
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged"))
        self.assertEqual(self.worker("release-state").stdout.strip(), "unsettled")

    def test_the_cache_is_judged_by_the_pin(self):
        self.assertIn("PASS the cache is empty", self.assert_passes("expect-cache", "empty"))
        deb = self.slot / "cache" / "meticulous-backend_1.0.1+g0a1b2c3d_arm64.deb"
        deb.write_bytes(b"deb!")
        self.assertIn("the cache is not empty", self.assert_fails("expect-cache", "empty"))

        self.lock("committed", "bench-r1", "app", **{"meticulous-backend": dict(BACKEND_PIN, sha256="0" * 64)})
        self.assert_fails("expect-cache", "meticulous-backend")
        self.lock("committed", "bench-r1", "app", **{"meticulous-backend": dict(BACKEND_PIN, sha256=hashlib.sha256(b"deb!").hexdigest())})
        self.assertIn("PASS the cache holds meticulous-backend_1.0.1+g0a1b2c3d_arm64.deb", self.assert_passes("expect-cache", "meticulous-backend"))
        self.assert_fails("expect-cache", "meticulous-dial")

    def test_the_installed_lockfile_is_the_one_the_bundle_brought(self):
        staged = self.slot / "tx" / "7-3fa9c1d2e4b6"
        staged.mkdir()
        brought = {"schema": 2, "release": {"version": "bench-r1", "kind": "app"}, "apps": {}}
        (staged / "app-lock.json").write_text(json.dumps(brought))
        self.assertEqual(self.worker("record-lock", "7-3fa9c1d2e4b6").returncode, 0)
        shutil.rmtree(staged)  # as the commit does

        self.assert_fails("expect-committed-lock", "7-3fa9c1d2e4b6")
        # Written again by the installer: the same content, not the same bytes.
        (self.root / "opt" / "app-lock.json").write_text(json.dumps(brought, indent=4, sort_keys=True))
        self.assert_passes("expect-committed-lock", "7-3fa9c1d2e4b6")
        self.assert_fails("expect-committed-lock", "8-000000000000")

    def test_the_plan_says_where_each_package_came_from(self):
        plan = [{"package": "meticulous-backend", "action": "install", "source": "payload", "file": "x"},
                {"package": "meticulous-dial", "action": "install", "source": "base", "file": "y"},
                {"package": "meticulous-watcher", "action": "skip", "source": "installed", "file": None}]
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", plan=plan)])
        self.assert_passes("expect-plan", "last", "meticulous-dial=base", "meticulous-backend=payload")
        self.assert_fails("expect-plan", "last", "all=base")
        # A package that was skipped did not come from anywhere.
        self.assert_fails("expect-plan", "last", "meticulous-watcher=installed")

        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", plan=plan[1:])])
        self.assert_passes("expect-plan", "6-bbbbbbbbbbbb", "all=base")
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", plan=plan[2:])])
        self.assertIn("it installs nothing", self.assert_fails("expect-plan", "last", "all=base"))

    def test_a_superseded_transaction_names_its_reason(self):
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "superseded", error={"reason": "recalled", "message": "x"})])
        self.assert_passes("expect-superseded", "6-bbbbbbbbbbbb", "recalled")
        self.assert_fails("expect-superseded", "6-bbbbbbbbbbbb", "slot_rewritten")
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", error={"reason": "recalled"})])
        self.assert_fails("expect-superseded", "6-bbbbbbbbbbbb", "recalled")

    def test_a_second_bundle_that_came_too_late_is_not_a_failure_and_not_a_pass(self):
        first = self.transaction("6-bbbbbbbbbbbb", "applied", times={"staged": 100, "finished": 300})
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged", times={"staged": 250}), history=[first])
        self.assertIn("PASS transaction 7-3fa9c1d2e4b6 was staged while 6-bbbbbbbbbbbb was being applied", self.assert_passes("expect-overlap", "6-bbbbbbbbbbbb", "7-3fa9c1d2e4b6"))

        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged", times={"staged": 301}), history=[first])
        done = self.worker("expect-overlap", "6-bbbbbbbbbbbb", "7-3fa9c1d2e4b6")
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.startswith("NOTRUN "), done.stdout)

    # --- The exit invariant, units and the journal of systemd ---

    def test_apps_must_be_started_and_unmasked(self):
        self.assertEqual(self.assert_passes("expect-apps-running", "1").count("PASS "), 3)

        self.active("meticulous-backend.service", "meticulous-watcher.service")
        self.assertIn("FAIL meticulous-dial.service is not running", self.assert_fails("expect-apps-running", "1"))

        self.active("meticulous-backend.service", "meticulous-dial.service", "meticulous-watcher.service")
        masks = self.root / "run" / "systemd" / "system"
        masks.mkdir(parents=True)
        (masks / "meticulous-dial.service").symlink_to("/dev/null")
        self.assertIn("FAIL meticulous-dial.service is still masked for this boot", self.assert_fails("expect-apps-running", "1"))

    def journal_of_systemd(self, *lines):
        (self.stub / "journal").write_text("".join(json.dumps(dict(
            {"_PID": "1", "UNIT": unit, "MESSAGE": message, "__MONOTONIC_TIMESTAMP": str(int(at * 1e6))})) + "\n" for at, unit, message in lines))

    def test_starts_are_counted_from_systemd_s_own_lines(self):
        self.journal_of_systemd((10, "meticulous-backend.service", "Started Meticulous backend."),
                                (11, "meticulous-backend.service", "meticulous-backend.service: Deactivated successfully."))
        with (self.stub / "journal").open("a") as file:
            # The backend's own words do not count, whatever they say.
            file.write(json.dumps({"_PID": "812", "MESSAGE": "Started listening on 8080"}) + "\nnot json\n")
        self.assert_passes("expect-starts", "1765076400", "1", "meticulous-backend.service")
        self.assertIn("was started 1 time(s) since the trigger, expected 2", self.assert_fails("expect-starts", "1765076400", "2", "meticulous-backend.service"))
        self.assertIn("journalctl -u meticulous-backend.service --since @1765076400 -o json --no-pager", self.calls())

    def test_the_boot_unit_has_to_finish_before_the_backend_starts(self):
        boot, backend = "meticulous-app-update-boot.service", "meticulous-backend.service"
        self.journal_of_systemd((8.5, boot, "Starting Meticulous app update: recovery and staged apply before the apps start..."),
                                (21.0, boot, "Finished Meticulous app update: recovery and staged apply before the apps start."),
                                (21.4, backend, "Started Meticulous backend."),
                                (40.0, backend, "Started Meticulous backend."))
        self.assertIn("finished 21.0 s into the boot, before meticulous-backend.service started at 21.4 s", self.assert_passes("expect-boot-order"))

        self.journal_of_systemd((8.5, backend, "Started Meticulous backend."), (21.0, boot, "Finished x."))
        self.assertIn("FAIL meticulous-backend.service started 8.5 s into the boot", self.assert_fails("expect-boot-order"))
        # A boot unit that ran into its limit did not finish.
        self.journal_of_systemd((8.5, boot, "Starting x..."), (548.5, boot, "Failed to start x."), (549.0, backend, "Started Meticulous backend."))
        self.assertIn("did not finish in this boot", self.assert_fails("expect-boot-order"))

    def test_marked_good_is_the_result_of_the_unit_not_its_state(self):
        show = self.stub / "show"
        for values, good in ((("success", "0", "0"), False), (("success", "0", "23456789"), True), (("exit-code", "1", "23456789"), False)):
            for name, value in zip(("Result", "ExecMainStatus", "ExecMainExitTimestampMonotonic"), values):
                (show / f"meticulous-rauc.service.{name}").write_text(value + "\n")
            self.assertEqual(self.worker("wait-marked-good", "1").returncode, 0 if good else 1, values)
            self.assertIn("PASS " if good else "FAIL ", self.worker("expect-marked-good", "1").stdout)

    def test_the_nightly_restart_needs_apps_that_ran_for_a_while(self):
        for unit, entered in (("meticulous-backend.service", 4000), ("meticulous-dial.service", 4300)):
            (self.stub / "show" / f"{unit}.ActiveEnterTimestampMonotonic").write_text(f"{entered * 1000000}\n")
        self.assertEqual(self.worker("apps-settled", "600").returncode, 0)
        self.assertEqual(self.worker("apps-settled", "800").returncode, 1)

    def test_a_publish_counts_when_its_unit_finished_since(self):
        unit = "meticulous-hawkbit-attributes.service"
        self.journal_of_systemd((30, unit, "Starting Publish the machine's attributes to hawkBit..."),
                                (33, unit, "Finished Publish the machine's attributes to hawkBit."))
        self.assertIn("PASS the attributes were published", self.assert_passes("expect-published", "1765076400"))
        self.assertIn(f"journalctl -u {unit} --since @1765076400 -o json --no-pager", self.calls())

    def test_the_boot_smoke_result_must_keep_its_bytes(self):
        cache = self.root / "run" / "meticulous-boot-smoke-attributes.json"
        cache.write_text('{"boot_smoke_status": "pass"}')
        before = self.worker("boot-smoke-sum").stdout.strip()
        self.assertEqual(before, hashlib.sha256(cache.read_bytes()).hexdigest())
        self.assert_passes("expect-boot-smoke", before)
        cache.write_text('{"boot_smoke_status": "fail"}')
        self.assertIn("FAIL the boot smoke result (boot_smoke_*) was rewritten", self.assert_fails("expect-boot-smoke", before))
        # A machine that has none must not get one from an apply either.
        cache.unlink()
        self.assertEqual(self.worker("boot-smoke-sum").stdout.strip(), "absent")
        self.assert_passes("expect-boot-smoke", "absent")

    def test_a_crash_report_is_any_line_of_its_units(self):
        output = self.assert_passes("expect-no-crash-report", "1765076400")
        self.assertIn("PASS no crash report was started", output)
        self.assertIn("INFO look at Sentry as well", output)
        self.assertIn("journalctl -u crash-reporter@* --since @1765076400 -o cat --no-pager", self.calls())
        (self.stub / "journal").write_text("Reporting crash of meticulous-smoke-report.service\n")
        self.assertIn("FAIL crash-reporter@ ran since the trigger (1 journal lines)", self.assert_fails("expect-no-crash-report", "1765076400"))

    def test_the_attributes_carry_the_versions_of_dpkg(self):
        keys = ["app_backend_version", "app_dial_version", "app_watcher_version", "app_web_ui_version",
                "app_plotter_ui_version", "app_crash_reporter_version", "app_firmware_version"]
        (self.stub / "attributes.json").write_text(json.dumps(dict.fromkeys(keys, "1.0.0")))
        self.assert_passes("expect-versions-reported")
        (self.stub / "attributes.json").write_text(json.dumps(dict(dict.fromkeys(keys, "1.0.0"), app_web_ui_version="missing")))
        self.assertIn("not the dpkg version of this slot: app_web_ui_version", self.assert_fails("expect-versions-reported"))

    def test_the_stick_has_to_come_while_the_first_handler_runs(self):
        first = self.transaction("6-bbbbbbbbbbbb", "superseded", times={"staged": 1765076430})
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged"), history=[first])
        (self.stub / "journal").write_text("1765076410.123456 meticulous usb-rauc-install[812]: device mounted\n")
        self.assertIn("PASS the stick was plugged while the first handler was still running", self.assert_passes("expect-usb-waited", "1765076400", "6-bbbbbbbbbbbb"))
        self.assertIn("journalctl -u usb-rauc-install.service --since @1765076400 -o short-unix --no-pager", self.calls())

        (self.stub / "journal").write_text("1765076431.000001 meticulous usb-rauc-install[812]: device mounted\n")
        done = self.worker("expect-usb-waited", "1765076400", "6-bbbbbbbbbbbb")
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.startswith("NOTRUN "), done.stdout)
        (self.stub / "journal").write_text("")
        self.assert_fails("expect-usb-waited", "1765076400", "6-bbbbbbbbbbbb")

    def test_the_firmware_numbers_are_reported_not_judged(self):
        firmware = {"changed": True, "pinned": "0.2.25-3-gabcdef01", "reported": "0.2.25-3-gabcdef01", "result": "applied"}
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", firmware=firmware,
                                               times={"staged": 100, "installed": 1765076400, "finished": 1765076700})])
        (self.stub / "journal").write_text("1765076412.5 meticulous backend[900]: Firmware 0.2.24 is outdated, upgrading\n")
        output = self.assert_passes("firmware-report", "6-bbbbbbbbbbbb")
        self.assertEqual(output.count("INFO "), 3)
        self.assertIn("pinned '0.2.25-3-gabcdef01', the ESP32 reported '0.2.25-3-gabcdef01', result applied", output)
        self.assertIn("from the end of dpkg to the end of the transaction: 300 s", output)
        self.assertIn("started the flash 12 s after the end of dpkg; the transaction ended 288 s later", output)
        self.assertIn("journalctl -u meticulous-backend.service --since @1765076400 --until @1765076700 -o short-unix --no-pager", self.calls())

        (self.stub / "journal").write_text("")
        self.assertIn("the backend logged no flash", self.assert_passes("firmware-report", "6-bbbbbbbbbbbb"))
        # A transaction that never installed has no times to subtract.
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "refused", firmware=None)])
        self.assertEqual(self.assert_passes("firmware-report", "6-bbbbbbbbbbbb").count("INFO "), 1)

    def test_last_night_is_judged_by_the_transaction_and_the_starts_since_three(self):
        three = int(run("python3", "-c", "import datetime; print(int(datetime.datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp()))").stdout)
        self.lock("committed", "bench-r1", "app")
        self.status(release="bench-r1")
        for unit in ("meticulous-backend.service", "meticulous-dial.service"):
            (self.stub / f"journal.{unit}").write_text(json.dumps({"_PID": "1", "UNIT": unit, "MESSAGE": "Started x."}) + "\n")
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", trigger="timer", times={"staged": three - 9000, "started": three + 4})])
        output = self.assert_passes("morning")
        self.assertIn("PASS it was started by the 03:00 timer (4 s after 03:00)", output)
        self.assertIn(f"journalctl -u meticulous-dial.service --since @{three} -o json --no-pager", self.calls())

        # Installed by the backend once the machine rested in the evening is
        # not the night's run.
        self.journal(history=[self.transaction("6-bbbbbbbbbbbb", "applied", trigger="idle", times={"staged": three - 9000, "started": three - 8000})])
        output = self.assert_fails("morning")
        self.assertIn('trigger is "idle", expected "timer"', output)
        self.assertIn("FAIL it was not started at 03:00 today", output)
        self.journal(staged=self.transaction("7-3fa9c1d2e4b6", "staged"))
        self.assertIn("FAIL the journal has no finished transaction", self.assert_fails("morning"))

    # --- The backend ---

    def history(self, path, revision, shots, note=False):
        path.parent.mkdir(exist_ok=True)
        path.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            database.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
            database.execute("CREATE TABLE history (id INTEGER)")
            database.executemany("INSERT INTO history VALUES (?)", [(number,) for number in range(shots)])
            if note:
                database.execute("CREATE TABLE bench_note (note TEXT)")
                database.execute("INSERT INTO bench_note VALUES ('only the newer revision has this')")
            database.commit()
        return path

    def test_the_history_database_is_whole_and_the_backend_uses_it(self):
        self.environment["BENCH_APP_STEP_WAIT"] = "0"
        path = self.root / "meticulous-user" / "history" / "history.sqlite"
        self.history(path, "c4d2e9f1a7b3", 3)
        self.assertEqual(self.worker("history-shots").stdout.strip(), "3")
        self.assertEqual(self.assert_passes("expect-history", "c4d2e9f1a7b3", "3").count("PASS "), 4)
        # A shot more is none lost; one less is, and so is another revision.
        self.assert_passes("expect-history", "c4d2e9f1a7b3", "2")
        output = self.assert_fails("expect-history", "be4c40000001", "4", "with-note")
        for text in ("is at revision 'c4d2e9f1a7b3', expected 'be4c40000001'", "has '3' shots, there were 4",
                     "lost what only the newer revision has a place for", "the backend does not list the 4 shots"):
            self.assertIn(text, output)
        self.history(path, "be4c40000001", 3, note=True)
        self.assertEqual(self.assert_passes("expect-history", "be4c40000001", "3", "with-note").count("PASS "), 5)
        # What the backend answers on a database that does not fit it.
        self.backend.history_stats = (500, {"error": "no such column"})
        self.addCleanup(setattr, self.backend, "history_stats", (200, {"totalSavedShots": 3}))
        self.assertIn("the backend does not list the 3 shots: HTTP 500", self.assert_fails("expect-history", "be4c40000001", "3"))
        path.write_bytes(b"not a database, " * 100)
        self.assertIn("the history database is damaged or cannot be read", self.assert_fails("expect-history", "be4c40000001", "3"))

    def test_the_copy_of_before_a_downgrade_is_packed_and_complete(self):
        self.environment["BENCH_APP_STEP_WAIT"] = "0"
        folder = self.root / "meticulous-user" / "history"
        packed = folder / "history.before-downgrade.sqlite.xz"
        self.history(folder / "history.sqlite", "c4d2e9f1a7b3", 3)
        self.assertEqual(self.assert_passes("expect-kept-copy", "none").count("PASS "), 2)
        self.assertIn("there is no packed copy", self.assert_fails("expect-kept-copy", "be4c40000001", "3"))

        plain = self.history(folder / "history.before-downgrade.sqlite", "be4c40000001", 3, note=True)
        packed.write_bytes(lzma.compress(plain.read_bytes()))
        self.assertIn("left next to the history database", self.assert_fails("expect-kept-copy", "be4c40000001", "3"))
        plain.unlink()
        self.assertEqual(self.assert_passes("expect-kept-copy", "be4c40000001", "3").count("PASS "), 5)
        self.assertIn("a copy is kept that nothing needs", self.assert_fails("expect-kept-copy", "none"))
        (folder / "history.update-A-7-3fa9c1d2e4b6.sqlite").write_bytes(b"")
        self.assertIn("history.update-A-7-3fa9c1d2e4b6.sqlite", self.assert_fails("expect-kept-copy", "be4c40000001", "3"))
        (folder / "history.update-A-7-3fa9c1d2e4b6.sqlite").unlink()
        # A copy of the wrong database is no copy of before.
        self.history(plain, "c4d2e9f1a7b3", 3)
        packed.write_bytes(lzma.compress(plain.read_bytes()))
        plain.unlink()
        self.assert_fails("expect-kept-copy", "be4c40000001", "3")

    def test_the_gates_of_two_scenarios_are_read_from_the_machine(self):
        # The database gate has nothing to refuse without a history database.
        self.assertEqual(self.worker("history-revision").returncode, 1)
        history = self.root / "meticulous-user" / "history"
        history.mkdir()
        with contextlib.closing(sqlite3.connect(history / "history.sqlite")) as database:
            database.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            database.commit()
            self.assertEqual(self.worker("history-revision").returncode, 1)
            database.execute("INSERT INTO alembic_version VALUES ('c4d2e9f1a7b3')")
            database.commit()
        self.assertEqual(self.worker("history-revision").stdout.strip(), "c4d2e9f1a7b3")

        # With the backend down, a conversion can still be in the write-ahead log alone.
        path, log = history / "history.sqlite", history / "history.sqlite-wal"
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as database:
            database.execute("PRAGMA journal_mode=WAL").fetchall()
            database.execute("PRAGMA wal_autocheckpoint=0").fetchall()
            database.execute("UPDATE alembic_version SET version_num = 'be4c40000001'")
            files = {file: file.read_bytes() for file in (path, log)}
        for file, data in files.items():
            file.write_bytes(data)
        self.assertEqual(self.worker("history-revision").stdout.strip(), "be4c40000001")

        # A downgrade needs an image whose installer can convert the database.
        self.assertEqual(self.worker("db-migration").stdout.strip(), "no")
        (self.stub / "api.json").write_text('{"installer_api": [1], "journal_schema": 1, "db_migration": true}')
        self.assertEqual(self.worker("db-migration").stdout.strip(), "yes")

        # The firmware scenario has nothing to wait for without an ESP32.
        done = self.worker("esp-responding")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "0.2.24-491-g7220545c"))
        self.backend.smoke = {"esp32_responding": False, "firmware_version": ""}
        self.addCleanup(setattr, self.backend, "smoke", {"esp32_responding": True, "firmware_version": "0.2.24-491-g7220545c"})
        self.assertEqual(self.worker("esp-responding").returncode, 1)

    def test_going_back_to_base_is_the_installer_s_own_command(self):
        done = self.worker("restore-base")
        self.assertEqual(done.returncode, 0)
        self.assertIn("restore --base: exit 0", done.stdout)
        self.assertIn("app-update restore --base", self.calls())
        (self.stub / "restore-exit").write_text("27")
        self.assertEqual(self.worker("restore-base").returncode, 27)

    REFUSAL = {"id": "update-failed", "message": "Recovery Update Failed: This update is for another platform.", "responses": ["Ok"]}

    def test_an_update_comes_without_a_word_to_the_user(self):
        # What was pending when the scenario began is not the update's.
        self.backend.notifications = [dict(self.REFUSAL)]
        self.assertEqual(self.worker("between", "keep").returncode, 0)
        output = self.assert_passes("expect-no-update-notification")
        self.assertIn("PASS no notification about the update, and none came since the scenario began", output)
        # Nor is the progress of a USB install, which the backend empties when RAUC is done.
        self.backend.notifications.append({"id": "progress", "message": "", "image": "", "responses": []})
        self.assert_passes("expect-no-update-notification")

        # Anything else that came since is named with its text.
        self.backend.notifications.append({"id": "later", "message": "Update bench-r1 is ready.\nInstall now?", "responses": ["Skip", "Update"]})
        self.assertIn("FAIL a notification came since the scenario began: later (Update bench-r1 is ready. Install now?)",
                      self.assert_fails("expect-no-update-notification"))
        # An app update notification fails whenever it came and whatever it says.
        self.backend.notifications = [{"id": "app-update-result-7-3fa9c1d2e4b6", "message": "", "responses": ["Ok"]}]
        self.assertIn("FAIL the backend lists a notification about an app update: app-update-result-7-3fa9c1d2e4b6",
                      self.assert_fails("expect-no-update-notification"))

        # A scenario that began on a backend that did not answer knows of nothing pending.
        self.backend.notifications = [dict(self.REFUSAL)]
        environment = dict(self.environment, BENCH_APP_API=self.backend.url + "/nowhere")
        run("bash", self.work / "worker.sh", "between", "keep", env=environment)
        self.assertIn("FAIL a notification came since the scenario began: update-failed", self.assert_fails("expect-no-update-notification"))

    def test_a_notification_that_comes_late_is_still_seen(self):
        self.worker("between", "keep")
        late = threading.Timer(0.5, self.backend.notifications.append, [{"id": "app-update-prompt-7-3fa9c1d2e4b6", "message": "Install now?"}])
        late.start()
        self.addCleanup(late.cancel)
        output = self.assert_fails("expect-no-update-notification", "10")
        self.assertIn("app-update-prompt-7-3fa9c1d2e4b6", output)

    def test_the_rest_call_has_to_answer_202(self):
        self.assertIn("answers 202 for transaction 7-3fa9c1d2e4b6", self.assert_passes("api-apply"))
        self.assertEqual(self.backend.requests, [("/api/v1/update/app/apply", None)])
        environment = dict(self.environment, BENCH_APP_API=self.backend.url + "/nowhere")
        done = run("bash", self.work / "worker.sh", "api-apply", env=environment)
        self.assertEqual(done.returncode, 1)
        self.assertIn("FAIL POST /api/v1/update/app/apply answers HTTP 404", done.stdout)

    def test_notifications_are_counted_and_judged_by_their_id(self):
        self.backend.notifications = [{"id": "app-update-result-7-3fa9c1d2e4b6", "message": "Update bench-r1 installed.", "responses": ["Ok"]},
                                      dict(self.REFUSAL)]
        self.assertEqual(self.worker("pending-count").stdout.strip(), "2")

        self.assertIn("FAIL pending: app-update-result-7-3fa9c1d2e4b6", self.assert_fails("expect-no-notification", "app-update-*"))
        self.assert_passes("expect-no-notification", "app-update-prompt-*")

        self.stage_outcome(exit_code=21, reason="platform_mismatch", message="This update is for another platform.")
        self.assertIn("PASS a notification tells the user why", self.assert_passes("expect-refusal-shown"))

    def test_no_notification_is_only_seen_on_a_backend_that_answers(self):
        environment = dict(self.environment, BENCH_APP_API=self.backend.url + "/nowhere")
        for command in (["expect-no-update-notification"], ["expect-no-notification", "app-update-*"]):
            done = run("bash", self.work / "worker.sh", *command, env=environment)
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn("FAIL the backend does not list its notifications (HTTP 404)", done.stdout)
            self.assertNotIn("PASS ", done.stdout)

    def test_every_notification_is_answered_as_a_press_on_the_dial_would(self):
        self.backend.notifications = [{"id": "choice", "message": "Descale now?", "responses": ["Later", "Now"]},
                                      {"id": "plain", "message": "Hello", "responses": []}]
        done = self.worker("acknowledge-all")
        self.assertEqual(done.returncode, 0, done.stdout)
        # With the first response, the one the Dial has selected.
        self.assertEqual(self.backend.requests, [
            ("/api/v1/notifications/acknowledge", {"id": "choice", "response": "Later"}),
            ("/api/v1/notifications/acknowledge", {"id": "plain"}),
        ])
        self.assertEqual(self.worker("pending-count").stdout.strip(), "0")

    def test_an_app_bundle_is_not_announced_as_an_os_update(self):
        self.assertEqual(self.assert_passes("expect-no-os-update-text").count("PASS "), 2)
        self.backend.notifications = [{"id": "os", "message": "OS updated. Remove USB and reboot your machine", "responses": ["Ok"]}]
        self.assert_fails("expect-no-os-update-text")
        self.backend.notifications = []
        self.backend.os_status = {"status": "COMPLETE", "progress": 100}
        self.addCleanup(setattr, self.backend, "os_status", {"status": "IDLE", "progress": 0})
        self.assert_fails("expect-no-os-update-text")

    def test_a_refused_app_bundle_leaves_the_os_update_status_idle(self):
        self.assertIn("PASS the OS update status is IDLE", self.assert_passes("expect-os-update-idle"))
        self.addCleanup(setattr, self.backend, "os_status", {"status": "IDLE", "progress": 0})
        for status in ("FAILED", "COMPLETE", "INSTALLING"):
            self.backend.os_status = {"status": status, "progress": 0}
            self.assertIn(f'"status": "{status}"', self.assert_fails("expect-os-update-idle"))
        # A body without a status is no IDLE either.
        self.backend.os_status = {"progress": 0}
        self.assert_fails("expect-os-update-idle")
        environment = dict(self.environment, BENCH_APP_API=self.backend.url + "/nowhere")
        done = run("bash", self.work / "worker.sh", "expect-os-update-idle", env=environment)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("FAIL the OS update status is: HTTP 404", done.stdout)
        # Only the refusal by stick checks it, and only once the refusal is
        # shown: the backend sets the final status when it posts that text.
        scenario_5 = shell_function(APP_CHECK, "scenario_5")
        self.assertLess(scenario_5.index("check expect-refusal-shown"), scenario_5.index("check expect-os-update-idle"))
        self.assertNotIn("expect-os-update-idle", shell_function(APP_CHECK, "scenario_1"))

    def test_flashing_is_switched_and_put_back(self):
        self.backend.settings["disallow_firmware_flashing"] = False
        self.assertEqual(self.worker("flashing", "get").stdout.strip(), "false")
        self.assertEqual(self.worker("flashing", "set", "true").returncode, 0)
        self.assertEqual(self.worker("flashing", "set", "true").returncode, 0)
        self.assertIs(self.backend.settings["disallow_firmware_flashing"], True)
        self.assertEqual(self.backend.requests[0], ("/api/v1/settings", {"disallow_firmware_flashing": True}))
        # What it was before the first switch, not before the last.
        self.assertEqual(self.worker("flashing", "restore").returncode, 0)
        self.assertIs(self.backend.settings["disallow_firmware_flashing"], False)
        self.assertFalse((self.work / "flashing-was").exists())
        self.assertEqual(self.worker("flashing", "set", "maybe").returncode, 3)

    def test_flashing_is_not_switched_when_what_it_was_cannot_be_noted(self):
        # Without the note nothing would ever put the setting back.
        self.backend.settings["disallow_firmware_flashing"] = None
        done = self.worker("flashing", "set", "true")
        self.assertEqual(done.returncode, 3, done.stdout)
        self.assertEqual(self.backend.requests, [])
        self.assertFalse((self.work / "flashing-was").exists())
        # A value that is no setting leaves no note either.
        self.backend.settings["disallow_firmware_flashing"] = False
        self.assertEqual(self.worker("flashing", "set", "maybe").returncode, 3)
        self.assertFalse((self.work / "flashing-was").exists())
        # An empty note of an earlier attempt does not stand for a value.
        (self.work / "flashing-was").write_text("")
        self.assertEqual(self.worker("flashing", "set", "true").returncode, 0)
        self.assertEqual((self.work / "flashing-was").read_text().strip(), "false")

    # --- What changes the machine ---

    def test_a_fault_is_one_line_of_the_hook_and_never_creates_the_slot_tree(self):
        self.assertEqual(self.worker("set-fault", "slot", "hang@verifying:smoke").returncode, 0)
        self.assertEqual((self.slot / "fault").read_text(), "hang@verifying:smoke\n")
        self.assertEqual(stat.S_IMODE((self.slot / "fault").stat().st_mode), 0o600)
        self.assertEqual(self.worker("set-fault", "run", "exit@applying:install").returncode, 0)
        self.assertEqual((self.run_dir / "fault").read_text(), "exit@applying:install\n")
        self.assertEqual(self.worker("clear-faults").returncode, 0)
        self.assertFalse((self.slot / "fault").exists() or (self.run_dir / "fault").exists())

        for fault in ("hang@verifying", "sleep@applying:install", "exit@applying:install; reboot", "hang@Applying:install", ""):
            self.assertEqual(self.worker("set-fault", "run", fault).returncode, 3, fault)
        self.assertEqual(self.worker("set-fault", "tmp", "hang@verifying:smoke").returncode, 64)
        self.assertFalse((self.run_dir / "fault").exists())

        # A tree made here would look like another rootfs's to the installer.
        shutil.rmtree(self.slot)
        self.assertEqual(self.worker("set-fault", "slot", "hang@verifying:smoke").returncode, 3)
        self.assertFalse(self.slot.exists())

    def test_a_hawkbit_delivery_looks_like_one_and_leaves_nothing_behind(self):
        bundle = self.folder / "r2.raucb"
        bundle.write_bytes(b"bundle")
        download = self.root / "meticulous-user" / "bundleVerify.raucb"

        done = self.worker("rauc-install", bundle, "hawkbit")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("rauc install: exit 0", done.stdout)
        # The handler saw the client's download file, and the real client was stopped.
        self.assertIn(f"rauc install {download} (hawkBit download: present; client: 0)", self.calls())
        self.assertFalse(download.exists())
        calls = [call for call in self.calls() if "rauc-hawkbit-updater" in call and "is-active" not in call]
        self.assertEqual(calls, ["systemctl stop rauc-hawkbit-updater.service", "systemctl reset-failed rauc-hawkbit-updater.service",
                                 "systemctl start rauc-hawkbit-updater.service"])
        self.assertEqual(self.worker("rauc-install", bundle, "hawkbit").returncode, 0)

        # Also when the handler refuses.
        (self.stub / "rauc-exit").write_text("1")
        done = self.worker("rauc-install", bundle, "hawkbit")
        self.assertEqual(done.returncode, 0)
        self.assertIn("rauc install: exit 1", done.stdout)
        self.assertFalse(download.exists())
        self.assertIn("rauc-hawkbit-updater.service", (self.stub / "active").read_text())

    def test_a_real_download_is_never_overwritten(self):
        bundle = self.folder / "r2.raucb"
        bundle.write_bytes(b"bundle")
        download = self.root / "meticulous-user" / "bundleVerify.raucb"
        download.write_bytes(b"a deployment from hawkBit")

        done = self.worker("rauc-install", bundle, "hawkbit")
        self.assertEqual(done.returncode, 3)
        self.assertEqual(download.read_bytes(), b"a deployment from hawkBit")
        self.assertFalse(any(call.startswith(("rauc ", "systemctl stop")) for call in self.calls()))

    def test_a_plain_install_leaves_the_client_alone_and_a_hold_stays_below_the_handler_s_limit(self):
        bundle = self.folder / "r1.raucb"
        bundle.write_bytes(b"bundle")
        self.assertEqual(self.worker("rauc-install", bundle).returncode, 0)
        self.assertIn(f"rauc install {bundle} (hawkBit download: absent; client: 1)", self.calls())
        self.assertFalse(any("rauc-hawkbit-updater" in call for call in self.calls()))

        self.assertEqual(self.worker("rauc-install", bundle, "ssh", "25").returncode, 0)
        self.assertIn(f"flock {self.run_dir}/journal.lock sleep 25", self.calls())
        self.assertEqual(self.worker("rauc-install", bundle, "ssh", "30").returncode, 3)
        self.assertEqual(self.worker("rauc-install", self.folder / "missing.raucb").returncode, 3)

    def test_the_apply_step_is_started_as_its_triggers_start_it(self):
        self.assertEqual(self.worker("trigger", "manual").returncode, 0)
        self.assertEqual(self.calls(), ["systemctl reset-failed meticulous-app-update@*.service", "systemctl start --no-block meticulous-app-update@manual.service"])
        # The backend's and the boot's own units are not the bench's to start.
        for instance in ("idle", "boot", "manual.service; reboot"):
            self.assertEqual(self.worker("trigger", instance).returncode, 64, instance)

    def test_the_dial_is_masked_while_it_runs_and_always_put_back(self):
        self.assertEqual(self.worker("mask-dial").returncode, 0)
        self.assertIn("systemctl mask meticulous-dial.service", self.calls())
        self.assertNotIn("--runtime", " ".join(self.calls()))
        self.backend.settings["disallow_firmware_flashing"] = False
        self.worker("flashing", "set", "true")
        (self.slot / "fault").write_text("hang@verifying:smoke\n")
        (self.work / "bundles").mkdir()

        done = self.worker("leave")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("WARNING", done.stdout)
        calls = self.calls()
        self.assertLess(calls.index("systemctl unmask meticulous-dial.service"), calls.index("systemctl restart meticulous-dial.service"))
        self.assertIs(self.backend.settings["disallow_firmware_flashing"], False)
        self.assertFalse((self.slot / "fault").exists() or (self.work / "bundles").exists() or (self.work / "dial-masked").exists())

        # Nothing to undo: nothing is touched.
        (self.stub / "calls").write_text("")
        self.assertEqual(self.worker("leave").returncode, 0)
        self.assertEqual(self.calls(), [])

        self.active("meticulous-backend.service")
        self.assertEqual(self.worker("mask-dial").returncode, 1)

    def test_the_backend_s_trigger_is_masked_for_this_boot_and_put_back(self):
        mask = self.root / "run" / "systemd" / "system" / "meticulous-app-update@idle.service"
        self.assertEqual(self.worker("mask-idle").returncode, 0)
        self.assertEqual(os.readlink(mask), "/dev/null")
        # Under /run, which a restart clears. Masking twice is masking once.
        self.assertEqual(self.worker("mask-idle").returncode, 0)
        self.assertEqual(self.calls(), ["systemctl mask --runtime meticulous-app-update@idle.service"])
        # What the backend would start fails now.
        done = run(self.stub / "bin" / "systemctl", "start", "meticulous-app-update@idle.service", env=self.environment)
        self.assertEqual(done.returncode, 1)

        # A release left staged on purpose keeps it.
        done = self.worker("leave", "hold")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(mask.is_symlink())
        self.assertNotIn("unmask", " ".join(self.calls()))
        done = self.worker("leave")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("WARNING", done.stdout)
        self.assertFalse(mask.is_symlink())
        self.assertIn("systemctl unmask --runtime meticulous-app-update@idle.service", self.calls())

        # Nothing to undo: nothing is touched.
        (self.stub / "calls").write_text("")
        self.assertEqual(self.worker("unmask-idle").returncode, 0)
        self.assertEqual(self.worker("leave").returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.worker("leave", "now").returncode, 64)

        # A mask systemctl could not make is a failure.
        shutil.rmtree(self.root / "run" / "systemd")
        (self.root / "run" / "systemd").write_text("")
        done = self.worker("mask-idle")
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_what_the_usb_script_leaves_for_an_app_bundle(self):
        (self.stub / "journal").write_text("device mounted\napp bundle staged, no reboot needed\nunmounting usb\n")
        self.assertEqual(self.assert_passes("expect-usb-done", "1765076400", "staged").count("PASS "), 5)
        self.assertIn("journalctl -u usb-rauc-install.service --since @1765076400 -o cat --no-pager", self.calls())

        (self.root / "tmp" / "updating").write_text("")
        (self.run_dir / "usb-origin").write_text("1765076400\n")
        (self.stub / "journal").write_text("rauc install completed successfully\nrestarting machine in 5 seconds\n")
        output = self.assert_fails("expect-usb-done", "1765076400", "staged")
        self.assertEqual(output.count("FAIL "), 4)

        (self.root / "tmp" / "updating").unlink()
        (self.run_dir / "usb-origin").unlink()
        (self.stub / "journal").write_text("Error while installing, not rebooting\n")
        self.assertEqual(self.assert_passes("expect-usb-done", "1765076400", "refused").count("PASS "), 4)

    def test_the_slot_rewrite_scenario_remembers_its_first_half(self):
        self.assertEqual(self.worker("booted-slot").stdout.strip(), "A")
        self.assertEqual(self.worker("thirteen", "load").stdout, "")
        self.worker("thirteen", "save", "7-3fa9c1d2e4b6")
        self.assertEqual(self.worker("thirteen", "load").stdout.strip(), "A 7-3fa9c1d2e4b6")
        self.worker("thirteen", "clear")
        self.assertEqual(self.worker("thirteen", "load").stdout, "")

    def test_the_preflight_names_what_is_in_the_way(self):
        self.journal()
        with mock.patch.dict(self.environment, {"PATH": self.path_with_date("1130")}):
            self.assertEqual(self.worker("preflight").stdout, "")
            self.assertEqual(self.worker("near-restart").stdout.strip(), "no")

            self.status(capable=False)
            self.active("meticulous-backend.service")
            self.journal(active=self.transaction("7-3fa9c1d2e4b6", "applying", "install"))
            output = self.worker("preflight").stdout
            for problem in ("cannot take app bundles (status says capable=false)", "the Dial is not running", "7-3fa9c1d2e4b6 is still being applied (applying:install)"):
                self.assertIn(problem, output)

        for time, near in (("0239", "no"), ("0240", "yes"), ("0300", "yes"), ("0309", "yes"), ("0310", "no")):
            with mock.patch.dict(self.environment, {"PATH": self.path_with_date(time)}):
                self.assertEqual(self.worker("near-restart").stdout.strip(), near, time)

    def path_with_date(self, hour_minute: str) -> str:
        """A PATH whose date says it is that time of day."""
        tools = self.folder / f"date-{hour_minute}"
        tools.mkdir(exist_ok=True)
        (tools / "date").write_text(f'#!/bin/sh\ncase "$1" in +%H%M) echo {hour_minute} ;; *) exec /bin/date "$@" ;; esac\n')
        (tools / "date").chmod(0o755)
        return f"{tools}:{self.environment['PATH']}"

    def test_an_unknown_command_does_nothing(self):
        for arguments in ((), ("reboot",), ("rm", "-rf", "/"), ("cmd_leave",)):
            done = self.worker(*arguments)
            self.assertEqual(done.returncode, 64, arguments)
            self.assertEqual(self.calls(), [])


class AppBundleRunTests(MachineStandIn):
    """The Mac side played from its first ssh to its verdict, against the
    stand-in machine and a stand-in installer that answers as the real one
    does. It shows that the two scripts fit together; the scenarios themselves
    need the machine, the real installer, a stick and somebody at the Dial."""

    MACHINE = "192.0.2.1"  # TEST-NET-1; the stand-in ssh never leaves this computer

    def setUp(self):
        super().setUp()
        self.journal()
        (self.stub / "bin" / "fake-machine").write_text(FAKE_MACHINE)
        (self.stub / "bin" / "fake-machine").chmod(0o755)
        for name, text in RUN_STUBS.items():
            if name != "snapshot-state.sh":
                (self.stub / "bin" / name).write_text("#!/bin/bash\n" + text.lstrip())
                (self.stub / "bin" / name).chmod(0o755)
        # The real scripts, next to a snapshot script that needs no machine.
        self.bench = self.folder / "bench"
        shutil.copytree(BENCH, self.bench)
        (self.bench / "snapshot-state.sh").write_text("#!/bin/bash\n" + RUN_STUBS["snapshot-state.sh"].lstrip())
        self.bundles = self.folder / "bundles"
        self.bundles.mkdir()
        for role, content in {
            "r1": {"apps": {"meticulous-backend": "2.0.0"}},
            "r2": {"apps": {"meticulous-backend": "2.0.0", "meticulous-dial": "2.0.0"}},
            "r3": {"apps": {"meticulous-backend": "2.0.0", "meticulous-dial": "2.0.0", "meticulous-watcher": "2.0.0"}},
            "base": {"apps": {}},
            "dbgate": {"apps": {"meticulous-backend": "2.0.1"}, "refuse": [26, "db_revision"]},
            "platform": {"apps": {"meticulous-backend": "2.0.0"}, "platform": "2026M1600-other", "refuse": [21, "platform_mismatch"]},
        }.items():
            (self.bundles / f"rauc_meticulous_app_bench-{role}.raucb").write_text(json.dumps(dict(content, release=f"bench-{role}")))
        # This boot is marked good, the apply step is not running, and the
        # attributes were published.
        show = self.stub / "show"
        for name, value in {"meticulous-rauc.service.Result": "success", "meticulous-rauc.service.ExecMainStatus": "0",
                            "meticulous-rauc.service.ExecMainExitTimestampMonotonic": "23456789", "meticulous-rauc.service.ActiveState": "inactive",
                            "meticulous-app-update@manual.service.ActiveState": "inactive", "meticulous-app-update@idle.service.ActiveState": "inactive"}.items():
            (show / name).write_text(value + "\n")
        (self.stub / "journal.meticulous-hawkbit-attributes.service").write_text(
            json.dumps({"_PID": "1", "UNIT": "meticulous-hawkbit-attributes.service", "MESSAGE": "Finished Publish attributes."}) + "\n")
        history = self.root / "meticulous-user" / "history"
        history.mkdir()
        with contextlib.closing(sqlite3.connect(history / "history.sqlite")) as database:
            database.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            database.execute("INSERT INTO alembic_version VALUES ('c4d2e9f1a7b3')")
            database.commit()
        # The backend's own trigger, and the route that starts it now.
        self.backend.follow(self.slot / "journal.json",
                            lambda: run(self.stub / "bin" / "fake-machine", "apply", "meticulous-app-update@idle.service", env=self.environment),
                            self.root / "run" / "systemd" / "system" / "meticulous-app-update@idle.service")

    def play(self, scenarios, *options, **environment):
        done = run(self.bench / "check-app-bundle.sh", "--yes", "--out", self.folder / "out", "--bundles", self.bundles, *options,
                   self.MACHINE, scenarios, env=dict(self.environment, **environment), stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout + done.stderr

    def verdicts(self) -> list[str]:
        return (self.folder / "out" / "verdict.txt").read_text().splitlines()

    def history(self) -> list[tuple]:
        journal = json.loads((self.slot / "journal.json").read_text())
        return [(done["to"]["release"], done["state"], done.get("trigger"), done["origin"]) for done in journal["history"]]

    def test_a_refusal_changes_nothing_and_passes(self):
        code, output = self.play("6")

        self.assertEqual(code, 0, output)
        self.assertIn("CHECK 4: PASS", output)
        verdicts = self.verdicts()
        self.assertIn('PASS   [6] handler outcome: exit_code is "26"', verdicts)
        self.assertIn('PASS   [6] handler outcome: reason is "db_revision"', verdicts)
        self.assertIn("PASS   [6] no transaction was created or moved", verdicts)
        self.assertIn("PASS   [6] the history database is at the revision it was at", verdicts)
        # Slots and boot environment, and for a refusal the packages too.
        for text in ("BOOT_ORDER and BOOT_x_LEFT unchanged", "slot status unchanged (rauc status)", "app packages unchanged"):
            self.assertIn(f"PASS   [6] {text}", verdicts)
        self.assertFalse([line for line in verdicts if not line.startswith(("PASS ", "INFO "))], verdicts)
        self.assertEqual(self.history(), [])
        # The bundle went through the worker, from the folder it was checked in.
        installs = [call for call in self.calls() if call.startswith("rauc install")]
        self.assertEqual(len(installs), 1)
        self.assertIn(f"{self.root}/meticulous-user/bench-app-bundle/bundles/dbgate.raucb", installs[0])
        # Before and after, with the journal read from the start of the scenario.
        before, after = (self.stub / "snapshots").read_text().splitlines()
        self.assertRegex(before, r"/out/6/before $")
        self.assertRegex(after, r"/out/6/after @\d+$")
        # Nothing of the run is left on the machine.
        self.assertFalse((self.root / "meticulous-user" / "bench-app-bundle").exists())

    def test_the_database_gate_starts_from_r1_when_the_image_has_the_bundles_backend(self):
        # A dbgate built from the image's own backend: from the base release
        # the backend does not change, so nothing would ask the gate.
        (self.bundles / "rauc_meticulous_app_bench-dbgate.raucb").write_text(
            json.dumps({"release": "bench-dbgate", "apps": {}, "refuse": [26, "db_revision"]}))

        code, output = self.play("6")

        self.assertEqual(code, 0, output)
        self.assertIn("setup: the image has the backend of the dbgate bundle (1.0.0), so the scenario starts from r1", output)
        self.assertIn('PASS   [6] handler outcome: reason is "db_revision"', self.verdicts())
        self.assertEqual(self.history()[0][:2], ("bench-r1", "applied"))
        installs = [call.split()[2] for call in self.calls() if call.startswith("rauc install")]
        self.assertEqual([Path(bundle).name for bundle in installs[:2]], ["r1.raucb", "dbgate.raucb"])
        # Each bundle that was read was unmounted again.
        mounts = [call for call in self.calls() if call.startswith("rauc mount")]
        self.assertEqual(len(mounts), 2)
        self.assertEqual(len([call for call in self.calls() if call.startswith("umount ")]), 2)

    def test_the_database_gate_is_not_run_when_nothing_would_ask_it(self):
        for role in ("r1", "dbgate"):
            (self.bundles / f"rauc_meticulous_app_bench-{role}.raucb").write_text(
                json.dumps({"release": f"bench-{role}", "apps": {}, "refuse": [26, "db_revision"]}))

        code, output = self.play("6")

        self.assertEqual(code, 2, output)
        self.assertEqual(self.verdicts(), ["NOTRUN [6] the dbgate bundle has the backend of both the image and r1 (1.0.0), "
                                           "so nothing is converted and the gate is never asked: build it from another backend"])
        self.assertFalse(any(call.startswith("rauc install") for call in self.calls()))

    def test_a_release_installs_by_itself_and_through_the_rest_call(self):
        code, output = self.play("2")

        self.assertEqual(code, 0, output)
        self.assertEqual(self.history(), [
            ("bench-r1", "applied", "idle", "manual"),
            ("bench-r2", "applied", "idle", "manual"),
            # The run leaves the machine as it found it.
            ("2026M1602-bench", "applied", "manual", "manual"),
        ])
        posts = [(path, body) for path, body in self.backend.requests if path != "/api/v1/settings"]
        # Nothing was asked, so nothing was answered.
        self.assertEqual(posts, [("/api/v1/update/app/apply", None)])
        verdicts = "\n".join(self.verdicts())
        for text in ("/opt/app-lock.json is the lockfile the bundle brought", "the cache holds meticulous-backend_2.0.0_arm64.deb",
                     "the cache holds meticulous-dial_2.0.0_arm64.deb", "the attributes were published after the state change",
                     "the boot smoke result (boot_smoke_*) is untouched", "POST /api/v1/update/app/apply answers 202"):
            self.assertIn(f"PASS   [2] {text}", verdicts)
        self.assertEqual(verdicts.count("PASS   [2] no notification about the update, and none came since the scenario began"), 2)
        self.assertNotIn("FAIL", verdicts)
        self.assertNotIn("NOTRUN", verdicts)
        self.assertEqual(json.loads((self.root / "opt" / "app-lock.json").read_text())["release"]["kind"], "platform")

        # r1 and r2 were staged with the backend's trigger masked, which the
        # stand-in backend, starting at its first look, would otherwise have
        # applied before the bench read them; so was the base release at the
        # end. Nothing is left masked.
        masking = [call for call in self.calls() if "@idle" in call and "mask" in call or call.startswith(("rauc install", "app-update restore"))]
        def masked_at(what):
            before = [call for call in masking[:next(index for index, call in enumerate(masking) if what in call)] if "mask" in call]
            return before[-1].startswith("systemctl mask")
        self.assertTrue(masked_at("bundles/r1.raucb"))
        self.assertTrue(masked_at("bundles/r2.raucb"))
        self.assertTrue(masked_at("app-update restore --base"))
        self.assertTrue(masking[-1].startswith("systemctl unmask"), masking)
        self.assertFalse((self.root / "run" / "systemd" / "system" / "meticulous-app-update@idle.service").is_symlink())

    def test_base_skipping_and_recall_are_played_to_a_pass(self):
        code, output = self.play("8,9,16")

        self.assertEqual(code, 0, output)
        self.assertIn("CHECK 4: PASS", output)
        verdicts = "\n".join(self.verdicts())
        self.assertEqual(verdicts.count("PASS   [8] the plan installs every package from base (it installs meticulous-backend from base)"), 2)
        self.assertEqual(verdicts.count("PASS   [8] the cache is empty"), 2)
        self.assertIn("PASS   [8] the machine is on its base release again", verdicts)
        self.assertIn("PASS   [9] the plan installs meticulous-dial from base", verdicts)
        self.assertIn("PASS   [9] the plan installs meticulous-watcher from base", verdicts)
        self.assertIn('PASS   [16] handler outcome: reason is "already_installed"', verdicts)
        self.assertRegex(verdicts, r"PASS   \[16\] transaction \S+ was superseded \(recalled\)")
        self.assertNotIn("FAIL", verdicts)
        self.assertNotIn("NOTRUN", verdicts)
        # Scenario 16 alone: the recalled release was never applied.
        releases = [entry[:2] for entry in self.history()]
        self.assertEqual(releases[-3:], [("bench-r1", "applied"), ("bench-r2", "superseded"), ("2026M1602-bench", "applied")])
        # The backend, which applies a release that stays staged, was held
        # off the whole time.
        self.assertEqual({entry[2] for entry in self.history() if entry[1] != "superseded"}, {"manual"})

    def left_by_evening(self) -> str:
        """As "evening" leaves the machine: on base, r1 staged, and the
        backend's trigger masked until the machine restarts."""
        masks = self.root / "run" / "systemd" / "system"
        masks.mkdir(parents=True)
        (masks / "meticulous-app-update@idle.service").symlink_to("/dev/null")
        run(self.stub / "bin" / "fake-machine", "install", self.bundles / "rauc_meticulous_app_bench-r1.raucb", env=self.environment)
        return json.loads((self.slot / "journal.json").read_text())["staged"]["id"]

    def test_a_release_left_staged_by_an_earlier_scenario_is_applied_by_the_setup(self):
        waiting = self.left_by_evening()

        code, output = self.play("16")

        # The handler answers "already staged" to the setup's own delivery.
        self.assertEqual(code, 0, output)
        self.assertNotIn("FAIL", "\n".join(self.verdicts()))
        journal = json.loads((self.slot / "journal.json").read_text())
        self.assertEqual([(done["id"], done["state"]) for done in journal["history"]][0], (waiting, "applied"))

    def test_the_setup_takes_back_a_release_that_waits_on_the_base_release(self):
        waiting = self.left_by_evening()

        code, output = self.play("6")

        # On its base release the installer has nothing to stage for
        # "restore --base": it takes the waiting release back and exits 0.
        self.assertEqual(code, 0, output)
        self.assertIn("restore --base: exit 0", output)
        self.assertIn("setup: nothing is staged, so the base release was installed already and nothing is triggered", output)
        self.assertNotIn("FAIL", "\n".join(self.verdicts()))
        journal = json.loads((self.slot / "journal.json").read_text())
        self.assertEqual([(done["id"], done["state"], done["error"]) for done in journal["history"]],
                         [(waiting, "superseded", {"reason": "recalled"})])
        self.assertIsNone(journal["staged"])
        # Nothing was triggered for it.
        self.assertFalse(any(call.startswith("systemctl start") and "meticulous-app-update@" in call for call in self.calls()))

    def test_restore_base_is_no_handler_run(self):
        # As the run has it, so that the base release stays staged.
        self.worker("mask-idle")
        outcome = self.run_dir / "last-stage.json"
        # On the base release with nothing staged: nothing to do.
        done = self.worker("restore-base")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("already_installed", done.stdout)
        self.assertIsNone(json.loads((self.slot / "journal.json").read_text())["staged"])
        self.assertFalse(outcome.exists(), "that file is the handler's")

        # On another release: the base release is staged, by hand.
        fake = self.stub / "bin" / "fake-machine"
        run(fake, "install", self.bundles / "rauc_meticulous_app_bench-r1.raucb", env=self.environment)
        run(fake, "apply", "meticulous-app-update@manual.service", env=self.environment)
        outcome.unlink()
        done = self.worker("restore-base")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        staged = json.loads((self.slot / "journal.json").read_text())["staged"]
        self.assertEqual((staged["origin"], staged["to"]["release"]), ("manual", "2026M1602-bench"))
        self.assertFalse(outcome.exists(), "that file is the handler's")

    def test_a_release_left_for_the_night_waits_for_03_00(self):
        mask = self.root / "run" / "systemd" / "system" / "meticulous-app-update@idle.service"
        code, output = self.play("evening")

        self.assertEqual(code, 0, output)
        verdicts = "\n".join(self.verdicts())
        self.assertIn("PASS   [evening] no notification about the update, and none came since the scenario began", verdicts)
        self.assertIn("INFO   [evening] meticulous-app-update@idle.service stays masked until 'morning' or a restart of the machine, so bench-r1 waits for 03:00", verdicts)
        self.assertIn("meticulous-app-update@idle.service stays masked until the machine restarts", output)
        # The clean-up kept the mask, so the backend leaves the release alone,
        # also at its tries after the stage.
        self.assertTrue(mask.is_symlink())
        time.sleep(2 * FakeBackend.RETRY + 0.5)
        self.assertEqual(json.loads((self.slot / "journal.json").read_text())["staged"]["to"]["release"], "bench-r1")

        # 03:00: the timer applies it, and backend and Dial start once.
        three = int(datetime.datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp())
        run(self.stub / "bin" / "fake-machine", "apply", "meticulous-app-update@timer.service", env=self.environment)
        journal = json.loads((self.slot / "journal.json").read_text())
        journal["history"][-1]["times"]["started"] = three + 4
        (self.slot / "journal.json").write_text(json.dumps(journal))
        for unit in ("meticulous-backend.service", "meticulous-dial.service"):
            (self.stub / f"journal.{unit}").write_text(json.dumps({"_PID": "1", "UNIT": unit, "MESSAGE": "Started x."}) + "\n")

        code, output = self.play("morning")

        self.assertEqual(code, 0, output)
        verdicts = "\n".join(self.verdicts())
        self.assertIn("PASS   [morning] it was started by the 03:00 timer (4 s after 03:00)", verdicts)
        self.assertNotIn("FAIL", verdicts)
        self.assertEqual(self.history(), [("bench-r1", "applied", "timer", "manual"), ("2026M1602-bench", "applied", "manual", "manual")])
        self.assertFalse(mask.is_symlink())

    def test_flashing_stays_off_while_the_firmware_files_are_not_the_image_s(self):
        firmware = {"meticulous-firmware": {"version": "0.2.25", "architecture": "all", "sha256": "f" * 64, "size": 4}}
        self.lock("committed", "bench-firmware", "app", **firmware)
        self.status(release="bench-firmware")
        self.backend.settings["disallow_firmware_flashing"] = False
        work = self.root / "meticulous-user" / "bench-app-bundle"
        work.mkdir()
        shutil.copy(APP_WORKER, work / "worker.sh")
        self.assertEqual(run("bash", work / "worker.sh", "flashing", "set", "true", env=self.environment).returncode, 0)

        # The run ends without getting the machine back to its base release.
        (self.stub / "restore-exit").write_text("27")
        (self.stub / "bin" / "fake-machine").unlink()
        code, output = self.play("morning")

        self.assertEqual(code, 1, output)
        # With these files in place the next backend start would flash them.
        self.assertIs(self.backend.settings["disallow_firmware_flashing"], True)
        self.assertIn("WARNING: disallow_firmware_flashing STAYS true", output)
        # What it was is kept for the run that can put it back.
        self.assertEqual((work / "flashing-was").read_text().strip(), "false")

        self.lock("committed", "2026M1602-bench", "platform")
        self.status(release="2026M1602-bench")
        done = run("bash", work / "worker.sh", "leave", env=self.environment)
        self.assertNotIn("WARNING", done.stdout)
        self.assertIs(self.backend.settings["disallow_firmware_flashing"], False)
        self.assertFalse((work / "flashing-was").exists())

    def test_a_changed_boot_counter_fails_the_run(self):
        code, output = self.play("6", SNAPSHOT_LEFT_AFTER="2")

        self.assertEqual(code, 1, output)
        self.assertIn("FAIL   [6] BOOT_ORDER and BOOT_x_LEFT unchanged", self.verdicts())
        self.assertIn("-BOOT_A_LEFT=3", output)
        self.assertIn("CHECK 4: FAIL", output)

    def test_a_release_that_does_not_apply_fails_its_scenario(self):
        (self.bundles / "rauc_meticulous_app_bench-r1.raucb").write_text(
            json.dumps({"release": "bench-r1", "apps": {"meticulous-backend": "2.0.0"}, "fails": True}))

        code, output = self.play("8")

        self.assertEqual(code, 1, output)
        self.assertIn("FAIL   [8] setup: the machine is not on the r1 release", self.verdicts())
        self.assertEqual(self.history()[0][:2], ("bench-r1", "rolled_back"))
        self.assertIn("The machine is left on: base", output)

    def test_a_stick_nobody_plugs_is_not_a_pass(self):
        code, output = self.play("1", BENCH_APP_STICK_WAIT="1")

        self.assertEqual(code, 2, output)
        self.assertEqual(self.verdicts(), ["NOTRUN [1] no USB stick with a bundle was seen within 1 s"])
        self.assertIn("CHECK 4: INCOMPLETE", output)
        self.assertIn("rauc_meticulous_app_bench-r1.raucb has to be the only .raucb file on the stick", output)
        self.assertFalse(any(call.startswith("rauc install") for call in self.calls()))

    def plug_stick(self, scenario: str, release: str, built_for: str, machine: str = "2026M1602-bench"):
        """Leaves, once the scenario waits for the stick, what the handler
        leaves for a stick with that release built for that platform: the
        refusal scripts/meticulous-app-update writes."""
        snapshots = self.stub / "snapshots"
        stop = threading.Event()

        def plug():
            while not stop.is_set() and not (snapshots.exists() and f"/out/{scenario}/before" in snapshots.read_text()):
                time.sleep(0.1)
            if stop.is_set():
                return
            # Later than the delivery's stage-since, however slow the run.
            outcome = self.run_dir / "last-stage.json"
            outcome.with_name("last-stage.json.part").write_text(json.dumps({
                "at": int(time.time()) + 5, "exit_code": 21, "reason": "platform_mismatch", "origin": "usb", "release": release,
                "message": f"This update is for system {built_for}, this machine runs {machine}."}))
            os.replace(outcome.with_name("last-stage.json.part"), outcome)

        self.run_dir.mkdir(parents=True, exist_ok=True)
        plugger = threading.Thread(target=plug, daemon=True)
        plugger.start()
        self.addCleanup(plugger.join, 5)
        self.addCleanup(stop.set)

    def test_a_stick_with_a_bundle_of_another_build_is_not_run(self):
        # The bundles of every build share their names and releases. A stick
        # left with an older one is refused for its platform, which is the
        # stick's fault and says nothing about the machine.
        self.plug_stick("1", "bench-r1", "2026M1599-bench")
        code, output = self.play("1", BENCH_APP_STICK_WAIT="30", BENCH_APP_STEP_WAIT="1")

        self.assertEqual(code, 2, output)
        bundle = self.bundles / "rauc_meticulous_app_bench-r1.raucb"
        self.assertEqual(self.verdicts(), [f"NOTRUN [1] the r1 bundle on the stick is built for 2026M1599-bench, this run's for 2026M1602-bench: "
                                           f"copy {bundle} to the stick and run the scenario again"])
        self.assertIn(f">>> copied from {bundle}. The bundles of other builds have the same name.", output)

    def test_a_stick_with_this_runs_bundle_that_is_refused_fails(self):
        # The run's own bundle, built for this machine, refused for its
        # platform: that is the machine's fault.
        self.plug_stick("1", "bench-r1", "2026M1602-bench")
        code, output = self.play("1", BENCH_APP_STICK_WAIT="30", BENCH_APP_STEP_WAIT="1")

        self.assertEqual(code, 1, output)
        verdicts = self.verdicts()
        self.assertIn('FAIL   [1] handler outcome: reason is "platform_mismatch", expected "ok"', verdicts)
        self.assertFalse([line for line in verdicts if "on the stick is built for" in line], verdicts)

    def test_a_platform_bundle_of_another_build_is_still_refused_as_wanted(self):
        # The platform bundle is built for another machine on purpose, so one
        # of an older build on the stick is just as good for scenario 5.
        self.plug_stick("5", "bench-platform", "2026M1599-other")
        code, output = self.play("5", BENCH_APP_STICK_WAIT="30", BENCH_APP_STEP_WAIT="1")

        verdicts = self.verdicts()
        self.assertIn('PASS   [5] handler outcome: reason is "platform_mismatch"', verdicts, output)
        self.assertFalse([line for line in verdicts if "on the stick is built for" in line], verdicts)

    def test_the_slot_rewrite_is_played_in_two_runs_around_the_image_install(self):
        code, output = self.play("13")

        self.assertEqual(code, 0, output)
        self.assertIn("part 1 of 2 done: bench-r1 is installed and transaction 9-", output)
        self.assertIn("PASS   [13] the cache holds meticulous-backend_2.0.0_arm64.deb", self.verdicts())
        # Left as it is for the second half: the release, the staged
        # transaction and the note of which slot this was.
        journal = json.loads((self.slot / "journal.json").read_text())
        self.assertEqual(journal["staged"]["to"]["release"], "bench-r2")
        work = self.root / "meticulous-user" / "bench-app-bundle"
        self.assertEqual((work / "scenario13").read_text().split(), ["A", journal["staged"]["id"]])

        # Run again without the image install: nothing to look at yet.
        (self.root / "proc" / "cmdline").write_text("console=ttymxc1,115200 rauc.slot=B root=/dev/mmcblk2p4\n")
        (self.root / "meticulous-user" / ".app-update" / "B").mkdir()
        (self.root / "meticulous-user" / ".app-update" / "B" / "journal.json").write_text(
            json.dumps({"schema": 1, "rev": 1, "slot": "B", "seq": 1, "active": None, "staged": None, "history": [], "bad": {}}))
        code, output = self.play("13")
        self.assertEqual(code, 2, output)
        self.assertIn("NOTRUN [13] part 2 of 2: the machine is not booted from slot A", output)
        self.assertTrue((work / "scenario13").exists())

        # What the installer does when it finds its slot rewritten with an image.
        (self.root / "proc" / "cmdline").write_text("console=ttymxc1,115200 rauc.slot=A root=/dev/mmcblk2p3\n")
        journal["history"].append(dict(journal["staged"], state="superseded", error={"reason": "slot_rewritten"}))
        journal["staged"] = None
        (self.slot / "journal.json").write_text(json.dumps(journal))
        shutil.rmtree(self.slot / "cache")
        self.lock("committed", "2026M1602-bench", "platform")
        self.status(release="2026M1602-bench")
        (self.stub / "attributes.json").write_text(json.dumps({
            f"app_{app.removeprefix('meticulous-').replace('-', '_')}_version": "1.0.0" for app in self.APPS}))

        code, output = self.play("13")

        self.assertEqual(code, 0, output)
        verdicts = "\n".join(self.verdicts())
        self.assertIn(f"PASS   [13] transaction {journal['history'][-1]['id']} was superseded (slot_rewritten)", verdicts)
        for text in ("the cache is empty", "the attributes report the dpkg versions of this slot", "the rewritten slot is on its base release"):
            self.assertIn(f"PASS   [13] {text}", verdicts)
        self.assertFalse(work.exists())

    def test_a_bundle_with_a_slot_image_is_refused_before_any_scenario(self):
        (self.bundles / "rauc_meticulous_app_bench-r1.raucb").write_text(json.dumps({"release": "bench-r1", "images": [{"rootfs": {}}]}))

        code, output = self.play("8")

        self.assertEqual(code, 1, output)
        self.assertIn("carries a slot image or a hook; refusing to use it", output)
        self.assertFalse(any(call.startswith("rauc install") for call in self.calls()))
        self.assertNotIn("=== Scenario", output)


if __name__ == "__main__":
    unittest.main()
