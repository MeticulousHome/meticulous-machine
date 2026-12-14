"""The USB update script and its app bundle helpers, as far as they run without a machine.

rauc, busctl, systemctl and the other machine commands are replaced by small
stand-ins on PATH that write down how they were called. The helpers are called
one by one from a shell that sourced them. The install script is also run as a
whole, from a copy whose three fixed machine paths (/mnt, /tmp and /dev) point
into a scratch folder; nothing else of it is changed.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
USB_UPDATER = REPO_ROOT / "scripts" / "usb_updater"
HELPERS = USB_UPDATER / "app_bundle.sh"
INSTALL = USB_UPDATER / "media_rauc_install.sh"

BASH = shutil.which("bash")

GET_OPERATION = "get-property de.pengutronix.rauc / de.pengutronix.rauc.Installer Operation"
RECOVERY_UPDATE = "busctl --system emit /handlers/MassStorage com.Meticulous.Handler.MassStorage RecoveryUpdate"
UPDATE_FAILED = "busctl --system emit /handlers/Updater com.Meticulous.Handler.Updater UpdateFailed s "
UPDATE_FAILED_APP = "busctl --system emit /handlers/Updater com.Meticulous.Handler.Updater UpdateFailed ss "
UPDATE_FAILED_EMIT = ["--system", "emit", "/handlers/Updater", "com.Meticulous.Handler.Updater", "UpdateFailed"]
STOP_UPDATER = "systemctl stop rauc-hawkbit-updater.service"
RESET_UPDATER = "systemctl reset-failed rauc-hawkbit-updater.service"
RESTART_UPDATER = "systemctl restart rauc-hawkbit-updater.service"

APP_INFO = {"compatible": "rauc-meticulous-update", "version": "2026M1603-nightly", "images": []}
IMAGE_INFO = {
    "compatible": "rauc-meticulous-update",
    "version": "2026M1601-nightly",
    "images": [{"rootfs": {"filename": "rootfs.ext4", "checksum": "0" * 64, "size": 1}}],
}
RAUC_REFUSED = (
    "installing\n"
    "  0% Installing\n"
    "100% Installing failed.\n"
    "  LastError: Installation error: Child process exited with code 21  \n"
    "Installing `/mnt/possible_updater/update.raucb` failed\n"
)

# Every stand-in but "rauc install" also writes down a call made while the
# origin marker exists: anything RAUC installs for someone else at such a moment
# would be taken for the stick's bundle.
SEES_THE_MARKER = '[ ! -e "$STUB_RUN_DIR/usb-origin" ] || echo "{name} $*" >> "$STUB_STATE/marker-seen"\n'
LOG_ONLY = '#!/bin/sh\necho "{name} $*" >> "$STUB_STATE/calls"\n' + SEES_THE_MARKER

STAND_INS = {
    # Answers "rauc info" and "rauc install" with what the test left in the
    # state folder. An install also writes down whether the origin marker was
    # there while it ran, and can leave the record the app update tool leaves.
    "rauc": """#!/bin/sh
echo "rauc $*" >> "$STUB_STATE/calls"
case "$1" in
    info)
        cat "$STUB_STATE/rauc-info.out" 2>/dev/null
        exit "$(cat "$STUB_STATE/rauc-info.rc" 2>/dev/null || echo 0)"
        ;;
    install)
        if [ -e "$STUB_RUN_DIR/usb-origin" ]; then
            echo "usb-origin $(cat "$STUB_RUN_DIR/usb-origin")" >> "$STUB_STATE/calls"
        else
            echo "usb-origin absent" >> "$STUB_STATE/calls"
        fi
        if [ -e "$STUB_STATE/last-stage.json" ]; then
            mkdir -p "$STUB_RUN_DIR"
            sed "s/@NOW@/$(date +%s)/" "$STUB_STATE/last-stage.json" > "$STUB_RUN_DIR/last-stage.json"
        fi
        cat "$STUB_STATE/rauc-install.out" 2>/dev/null
        exit "$(cat "$STUB_STATE/rauc-install.rc" 2>/dev/null || echo 0)"
        ;;
esac
""",
    # Reports the RAUC operations listed in the state folder, one per question;
    # the last one is repeated. "error" makes the question itself fail. Its
    # arguments are also written down one by one, since "$*" hides where an
    # argument ends and busctl refuses a signal whose arguments do not match.
    "busctl": """#!/bin/sh
echo "busctl $*" >> "$STUB_STATE/calls"
printf '%s\\037' "$@" >> "$STUB_STATE/busctl-arguments"
printf '\\036' >> "$STUB_STATE/busctl-arguments"
"""
    + SEES_THE_MARKER.format(name="busctl")
    + """case "$*" in
    *get-property*)
        polls=$(($(cat "$STUB_STATE/polls" 2>/dev/null || echo 0) + 1))
        echo "$polls" > "$STUB_STATE/polls"
        answer="$(sed -n "${polls}p" "$STUB_STATE/operations" 2>/dev/null)"
        [ -n "$answer" ] || answer="$(tail -n 1 "$STUB_STATE/operations" 2>/dev/null)"
        [ -n "$answer" ] || answer="idle"
        if [ "$answer" = "error" ]; then
            echo "Failed to get property Operation" >&2
            exit 1
        fi
        echo "s \\"$answer\\""
        ;;
esac
""",
    "systemctl": LOG_ONLY.format(name="systemctl"),
    "sleep": LOG_ONLY.format(name="sleep"),
    "umount": LOG_ONLY.format(name="umount"),
    # Mounting a partition makes the files of the test's stick appear.
    "mount": """#!/bin/sh
echo "mount $*" >> "$STUB_STATE/calls"
cp -R "$STUB_STATE/stick/." "$2/"
""",
    "timeout": '#!/bin/sh\nshift\nexec "$@"\n',
    # The udev handler announces the device this way.
    "dbus-monitor": "#!/bin/sh\necho '   string \"sda\"'\n",
}


def bash_can_run_the_install_script() -> bool:
    """The install script reads NUL separated names, which bash learned in 4.4."""
    if BASH is None:
        return False
    version = subprocess.run(
        [BASH, "-c", 'echo "${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]}"'], text=True, capture_output=True
    ).stdout.split()
    return len(version) == 2 and (int(version[0]), int(version[1])) >= (4, 4)


class Scratch(unittest.TestCase):
    """A folder with the stand-ins and everything the scripts would touch on a machine."""

    def setUp(self):
        if BASH is None:
            self.skipTest("bash is not installed")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        self.bin = self.folder / "bin"
        self.state = self.folder / "state"
        self.root = self.folder / "root"
        self.run_dir = self.root / "run" / "meticulous-app-update"
        for path in (self.bin, self.state, self.root):
            path.mkdir()
        for name, text in STAND_INS.items():
            stand_in = self.bin / name
            stand_in.write_text(text)
            stand_in.chmod(0o755)

        self.env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "STUB_RUN_DIR": str(self.run_dir),
            "METICULOUS_APP_UPDATE_ROOT": str(self.root),
        }

    def calls(self, *prefixes: str) -> list[str]:
        """What the stand-ins were asked, in order; only the lines with one of the prefixes if any is given."""
        log = self.state / "calls"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if not prefixes or line.startswith(prefixes)]

    def marker_seen_by(self) -> list[str]:
        """The calls, other than "rauc install", that were made while the origin marker existed."""
        log = self.state / "marker-seen"
        return log.read_text().splitlines() if log.exists() else []

    def rauc_info(self, answer, exit_code: int = 0):
        text = answer if isinstance(answer, str) else json.dumps(answer)
        (self.state / "rauc-info.out").write_text(text)
        (self.state / "rauc-info.rc").write_text(str(exit_code))

    def rauc_operations(self, *operations: str):
        (self.state / "operations").write_text("".join(f"{operation}\n" for operation in operations))

    def last_stage(self, **fields):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "last-stage.json").write_text(json.dumps(fields))

    def helper(self, function: str, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [BASH, "-c", 'source "$0"; "$@"', str(HELPERS), function, *arguments],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=60,
        )


class SyntaxTests(unittest.TestCase):
    def test_the_usb_scripts_are_valid_bash(self):
        if BASH is None:
            self.skipTest("bash is not installed")
        for script in sorted(USB_UPDATER.glob("*.sh")):
            with self.subTest(script=script.name):
                result = subprocess.run([BASH, "-n", str(script)], text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_install_script_loads_the_helpers_from_its_own_folder(self):
        self.assertIn('source "$(dirname "${BASH_SOURCE[0]}")/app_bundle.sh"', INSTALL.read_text())

    def test_no_usb_script_starts_the_apply(self):
        """The backend once the machine rests, 03:00 and a boot stay the only ways an app release gets applied."""
        for script in sorted(USB_UPDATER.glob("*.sh")):
            with self.subTest(script=script.name):
                self.assertNotIn("meticulous-app-update@", script.read_text())
                self.assertNotIn("meticulous-app-update run", script.read_text())


class BundleKindTests(Scratch):
    def kind_of(self, bundle: str = "/mnt/possible_updater/update.raucb") -> str:
        result = self.helper("bundle_kind", bundle)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("\n"), 1, result.stdout)
        return result.stdout.strip()

    def test_a_bundle_without_images_is_an_app_bundle(self):
        self.rauc_info(APP_INFO)
        self.assertEqual(self.kind_of(), "app")

    def test_a_bundle_with_images_is_an_image(self):
        self.rauc_info(IMAGE_INFO)
        self.assertEqual(self.kind_of(), "image")

    def test_rauc_is_asked_about_exactly_that_file(self):
        self.rauc_info(APP_INFO)
        self.kind_of("/mnt/possible_updater/my update.raucb")
        self.assertEqual(self.calls(), ["rauc info --output-format=json /mnt/possible_updater/my update.raucb"])

    def test_a_bundle_rauc_cannot_read_is_unknown(self):
        # What rauc printed does not count when it failed, even if it looks like an app bundle.
        self.rauc_info(APP_INFO, exit_code=1)
        self.assertEqual(self.kind_of(), "unknown")

    def test_an_answer_that_cannot_be_understood_is_unknown(self):
        answers = {
            "nothing": "",
            "no json": "rauc-Message: 12:00:00.000: Reading bundle",
            "no images key": {"compatible": "rauc-meticulous-update"},
            "images is null": {"images": None},
            "images is an object": {"images": {}},
            "images is a text": {"images": ""},
            "a list instead of an object": [],
        }
        for name, answer in answers.items():
            with self.subTest(answer=name):
                self.rauc_info(answer)
                self.assertEqual(self.kind_of(), "unknown")

    def test_without_rauc_the_kind_is_unknown(self):
        (self.bin / "rauc").unlink()
        self.env["PATH"] = f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin"
        if shutil.which("rauc", path=self.env["PATH"]):
            self.skipTest("this computer has a real rauc")
        self.assertEqual(self.kind_of(), "unknown")


class WaitRaucIdleTests(Scratch):
    def wait(self, seconds: int) -> int:
        result = self.helper("wait_rauc_idle", str(seconds))
        self.assertEqual(result.stdout, "")
        return result.returncode

    def polls(self) -> list[str]:
        return self.calls("busctl")

    def test_an_idle_rauc_is_not_waited_for(self):
        self.rauc_operations("idle")
        self.assertEqual(self.wait(60), 0)
        self.assertEqual(len(self.polls()), 1)
        self.assertEqual(self.calls("sleep"), [])

    def test_it_asks_the_installer_for_its_operation_on_the_system_bus(self):
        self.rauc_operations("idle")
        self.wait(60)
        (poll,) = self.polls()
        self.assertTrue(poll.startswith("busctl --system "), poll)
        self.assertTrue(poll.endswith(GET_OPERATION), poll)

    def test_it_asks_every_two_seconds_until_rauc_is_idle(self):
        self.rauc_operations("installing", "installing", "idle")
        self.assertEqual(self.wait(60), 0)
        self.assertEqual([line.split()[0] for line in self.calls()], ["busctl", "sleep", "busctl", "sleep", "busctl"])
        self.assertEqual(self.calls("sleep"), ["sleep 2", "sleep 2"])

    def test_it_gives_up_when_the_time_is_over(self):
        self.rauc_operations("installing")
        self.assertEqual(self.wait(60), 1)
        self.assertEqual(self.calls("sleep"), ["sleep 2"] * 30)
        self.assertEqual(len(self.polls()), 31)

    def test_rauc_turning_idle_at_the_last_moment_still_counts(self):
        self.rauc_operations("installing", "installing", "installing", "idle")
        self.assertEqual(self.wait(6), 0)
        self.assertEqual(len(self.polls()), 4)

    def test_no_time_at_all_still_asks_once(self):
        self.rauc_operations("idle")
        self.assertEqual(self.wait(0), 0)
        self.state.joinpath("polls").unlink()
        self.rauc_operations("installing")
        self.assertEqual(self.wait(0), 1)
        self.assertEqual(self.calls("sleep"), [])

    def test_a_question_that_fails_is_not_an_idle_rauc(self):
        self.rauc_operations("error")
        self.assertEqual(self.wait(4), 1)
        self.assertEqual(len(self.polls()), 3)

    def test_a_failed_question_is_asked_again(self):
        self.rauc_operations("error", "idle")
        self.assertEqual(self.wait(60), 0)
        self.assertEqual(len(self.polls()), 2)

    def test_another_operation_whose_name_contains_idle_is_not_idle(self):
        self.rauc_operations("not-idle-at-all")
        self.assertEqual(self.wait(0), 1)


class AppStageErrorTests(Scratch):
    SINCE = 1765076400

    def error(self, output: str = RAUC_REFUSED, since: int = SINCE) -> str:
        result = self.helper("app_stage_error", str(since), output)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def refused(self, **changes):
        fields = {
            "at": self.SINCE + 3,
            "exit_code": 21,
            "reason": "platform_mismatch",
            "message": "This update is for another system version.",
            "release": "2026M1603-nightly",
            "origin": "usb",
        }
        fields.update(changes)
        self.last_stage(**fields)

    def test_the_sentence_of_the_app_update_tool_comes_first(self):
        self.refused()
        self.assertEqual(self.error(), "This update is for another system version.\n")

    def test_a_record_of_the_very_second_the_install_started_belongs_to_it(self):
        self.refused(at=self.SINCE)
        self.assertEqual(self.error(), "This update is for another system version.\n")

    def test_a_record_of_an_earlier_install_is_not_used(self):
        self.refused(at=self.SINCE - 1)
        self.assertEqual(self.error(), "LastError: Installation error: Child process exited with code 21\n")

    def test_a_record_of_a_stage_that_worked_is_not_used(self):
        self.refused(exit_code=0, reason="ok", message="Staged.")
        self.assertEqual(self.error(), "LastError: Installation error: Child process exited with code 21\n")

    def test_without_a_record_rauc_s_last_error_is_the_text(self):
        self.assertEqual(self.error(), "LastError: Installation error: Child process exited with code 21\n")

    def test_the_newest_last_error_wins(self):
        output = "LastError: the first\nmore\n\tLastError: the second\nInstalling failed\n"
        self.assertEqual(self.error(output), "LastError: the second\n")

    def test_without_a_last_error_the_last_line_is_the_text(self):
        output = "rauc-Message: 12:00:00.000: installing\nFailed to connect to the RAUC service\n"
        self.assertEqual(self.error(output), "Failed to connect to the RAUC service\n")

    def test_a_record_that_cannot_be_used_falls_back_to_rauc_s_output(self):
        records = {
            "not json": "{",
            "empty": "",
            "a list": "[]",
            "no time": json.dumps({"exit_code": 21, "message": "refused"}),
            "a time that is no number": json.dumps({"at": "soon", "exit_code": 21, "message": "refused"}),
            "no exit code": json.dumps({"at": self.SINCE + 3, "message": "refused"}),
            "no message": json.dumps({"at": self.SINCE + 3, "exit_code": 21}),
            "an empty message": json.dumps({"at": self.SINCE + 3, "exit_code": 21, "message": "  "}),
        }
        self.run_dir.mkdir(parents=True)
        for name, text in records.items():
            with self.subTest(record=name):
                (self.run_dir / "last-stage.json").write_text(text)
                self.assertEqual(self.error(), "LastError: Installation error: Child process exited with code 21\n")

    def test_with_nothing_to_say_the_text_is_empty(self):
        # The install script then names the exit code of rauc itself.
        self.assertEqual(self.error(""), "\n")

    def test_the_record_is_read_from_the_folder_the_app_update_tool_writes_to(self):
        text = HELPERS.read_text()
        self.assertIn('APP_UPDATE_ROOT="${METICULOUS_APP_UPDATE_ROOT:-/}"', text)
        self.assertIn('APP_UPDATE_RUN_DIR="${APP_UPDATE_ROOT%/}/run/meticulous-app-update"', text)
        self.assertIn('APP_UPDATE_USB_ORIGIN="$APP_UPDATE_RUN_DIR/usb-origin"', text)
        self.assertIn('APP_UPDATE_LAST_STAGE="$APP_UPDATE_RUN_DIR/last-stage.json"', text)

        del self.env["METICULOUS_APP_UPDATE_ROOT"]
        result = subprocess.run(
            [BASH, "-c", 'source "$0"; echo "$APP_UPDATE_USB_ORIGIN"; echo "$APP_UPDATE_LAST_STAGE"', str(HELPERS)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["/run/meticulous-app-update/usb-origin", "/run/meticulous-app-update/last-stage.json"],
        )


@unittest.skipUnless(bash_can_run_the_install_script(), "the install script needs bash 4.4 or newer")
class InstallScriptTests(Scratch):
    """media_rauc_install.sh from the stick being announced to its last command."""

    def setUp(self):
        super().setUp()
        self.mount_point = self.folder / "mnt" / "possible_updater"
        self.mount_point.parent.mkdir()
        self.flag = self.folder / "updating"
        self.dev = self.folder / "dev"
        self.dev.mkdir()
        (self.dev / "sda").write_text("")
        self.stick = self.state / "stick"
        self.stick.mkdir()
        self.origin = self.run_dir / "usb-origin"
        self.bundle = self.mount_point / "update.raucb"
        self.install_call = f"rauc install {self.bundle}"

        self.scripts = self.folder / "usb_updater"
        self.scripts.mkdir()
        shutil.copy(HELPERS, self.scripts / HELPERS.name)
        (self.scripts / INSTALL.name).write_text(self.script_for_the_scratch_folder())

    def script_for_the_scratch_folder(self) -> str:
        text = INSTALL.read_text()
        self.assertNotIn("/dev/null", text)
        for machine, scratch in (
            ('MOUNT_POINT="/mnt/possible_updater"', f'MOUNT_POINT="{self.mount_point}"'),
            ('UPDATING_FLAG_FILE="/tmp/updating"', f'UPDATING_FLAG_FILE="{self.flag}"'),
            # The scratch folder cannot hold a block device.
            ('[ ! -b "/dev/$USB_PATH" ]', '[ ! -e "/dev/$USB_PATH" ]'),
        ):
            self.assertEqual(text.count(machine), 1, machine)
            text = text.replace(machine, scratch)
        return text.replace("/dev/", f"{self.dev}/")

    def plug(self, *bundles: str) -> subprocess.CompletedProcess:
        for name in bundles:
            (self.stick / name).write_text("bundle")
        started = int(time.time())
        result = subprocess.run(
            [BASH, str(self.scripts / INSTALL.name)], env=self.env, text=True, capture_output=True, timeout=120
        )
        self.started, self.finished = started, int(time.time())
        return result

    def rauc_install(self, output: str = "installing\nInstalling succeeded\n", exit_code: int = 0):
        (self.state / "rauc-install.out").write_text(output)
        (self.state / "rauc-install.rc").write_text(str(exit_code))

    def assert_in_order(self, *expected: str):
        """Each expected call, or a call starting with it, appears after the one before it."""
        calls = self.calls()
        position = -1
        for wanted in expected:
            later = [index for index, call in enumerate(calls) if index > position and call.startswith(wanted)]
            self.assertTrue(later, f"{wanted!r} is missing or too early in {calls}")
            position = later[0]

    def update_failed(self) -> list[list[str]]:
        """The arguments after the member name of each UpdateFailed busctl emitted, exactly as busctl got them."""
        log = self.state / "busctl-arguments"
        calls = log.read_text().split("\036")[:-1] if log.exists() else []
        emits = [call.split("\037")[:-1] for call in calls]
        return [emit[len(UPDATE_FAILED_EMIT) :] for emit in emits if emit[: len(UPDATE_FAILED_EMIT)] == UPDATE_FAILED_EMIT]

    # --- an app bundle -------------------------------------------------

    def test_an_app_bundle_is_staged_and_the_machine_goes_back_to_normal(self):
        self.rauc_info(APP_INFO)
        self.rauc_install()
        result = self.plug("update.raucb")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("app bundle staged, no reboot needed", result.stdout)
        self.assertNotIn("restarting machine", result.stdout)
        self.assertNotIn(RECOVERY_UPDATE, self.calls())
        self.assertEqual(self.update_failed(), [])
        self.assertFalse(self.flag.exists(), "the update flag is still there")
        self.assertFalse(self.mount_point.exists())
        self.assert_in_order(
            f"rauc info --output-format=json {self.bundle}",
            STOP_UPDATER,
            self.install_call,
            RESET_UPDATER,
            RESTART_UPDATER,
            "sleep 2",
            f"umount {self.mount_point}",
        )
        self.assertEqual(self.calls(RESTART_UPDATER), [RESTART_UPDATER])

    def test_the_app_update_tool_is_told_about_the_stick_only_while_rauc_installs(self):
        self.rauc_info(APP_INFO)
        self.rauc_install()
        self.plug("update.raucb")

        (seen,) = self.calls("usb-origin")
        self.assertRegex(seen, r"^usb-origin \d+$")
        self.assertTrue(self.started <= int(seen.split()[1]) <= self.finished, seen)
        self.assert_in_order(self.install_call, seen)
        self.assertFalse(self.origin.exists(), "the origin marker outlived the install")
        # The updater is restarted right after the install: the marker must be gone by then.
        self.assertEqual(self.marker_seen_by(), [])

    def test_a_refused_app_bundle_shows_the_reason_of_the_app_update_tool(self):
        self.rauc_info(APP_INFO)
        self.rauc_install(RAUC_REFUSED, exit_code=1)
        (self.state / "last-stage.json").write_text(
            '{"at": @NOW@, "exit_code": 21, "reason": "platform_mismatch",'
            ' "message": "This update is for another system version.",'
            ' "release": "2026M1603-nightly", "origin": "usb"}'
        )
        result = self.plug("update.raucb")

        # The kind "app" lets the backend show the reason without a failed OS update.
        self.assertEqual(self.update_failed(), [["ss", "This update is for another system version.", "app"]])
        self.assertNotIn(RECOVERY_UPDATE, self.calls())
        self.assertNotIn("app bundle staged", result.stdout)
        self.assertIn("Error while installing, not rebooting", result.stdout)
        self.assert_in_order(
            self.install_call,
            UPDATE_FAILED_APP + "This update is for another system version. app",
            RESET_UPDATER,
            RESTART_UPDATER,
        )
        self.assertEqual(self.calls(RESTART_UPDATER), [RESTART_UPDATER])
        self.assertFalse(self.flag.exists())
        self.assertFalse(self.origin.exists(), "the origin marker outlived the install")
        self.assertEqual(self.marker_seen_by(), [])

    def test_an_app_bundle_rauc_rejects_itself_shows_rauc_s_last_error(self):
        # The record is from an earlier bundle: the app update tool never ran for this one.
        self.last_stage(at=int(time.time()) - 100, exit_code=21, reason="platform_mismatch", message="An old refusal.")
        self.rauc_info(APP_INFO)
        self.rauc_install(RAUC_REFUSED.replace("Child process exited with code 21", "signature verification failed"), 1)
        self.plug("update.raucb")

        self.assertEqual(
            self.update_failed(), [["ss", "LastError: Installation error: signature verification failed", "app"]]
        )

    def test_an_app_bundle_that_fails_without_a_word_still_reports_a_failure(self):
        self.rauc_info(APP_INFO)
        self.rauc_install("", exit_code=3)
        self.plug("update.raucb")

        self.assertEqual(self.update_failed(), [["ss", "rauc install failed with exit code 3", "app"]])

    # --- a system image, as before -------------------------------------

    def test_an_image_is_installed_as_before(self):
        self.rauc_info(IMAGE_INFO)
        self.rauc_install()
        result = self.plug("update.raucb")

        self.assertIn("restarting machine in 5 seconds", result.stdout)
        self.assertNotIn("app bundle staged", result.stdout)
        self.assert_in_order(STOP_UPDATER, RECOVERY_UPDATE, self.install_call, "usb-origin absent")
        self.assertEqual(self.update_failed(), [])
        # The reboot that follows an image clears both.
        self.assertTrue(self.flag.exists(), "the update flag is gone before the reboot")
        self.assertEqual(self.calls(RESTART_UPDATER, RESET_UPDATER), [])
        self.assertFalse(self.origin.exists())

    def test_a_bundle_of_unknown_kind_is_installed_as_an_image(self):
        self.rauc_info("", exit_code=1)
        self.rauc_install()
        result = self.plug("update.raucb")

        self.assertIn("restarting machine in 5 seconds", result.stdout)
        self.assert_in_order(RECOVERY_UPDATE, self.install_call, "usb-origin absent")
        self.assertTrue(self.flag.exists())
        self.assertEqual(self.calls(RESTART_UPDATER), [])

    def test_a_failing_bundle_of_unknown_kind_is_reported_as_an_image(self):
        self.rauc_info("", exit_code=1)
        self.rauc_install(RAUC_REFUSED, exit_code=1)
        self.plug("update.raucb")

        # Without the kind "app" the backend ends the OS update as failed, as before.
        self.assertEqual(self.update_failed(), [["s", "Installing `/mnt/possible_updater/update.raucb` failed"]])
        self.assert_in_order(RECOVERY_UPDATE, self.install_call, UPDATE_FAILED, RESET_UPDATER, RESTART_UPDATER)
        self.assertFalse(self.flag.exists())

    def test_a_failed_image_shows_rauc_s_last_line_and_frees_the_updater(self):
        # Even with a fresh record around, an image never shows the app update tool's text.
        self.last_stage(at=int(time.time()) + 3600, exit_code=21, reason="platform_mismatch", message="Not for images.")
        self.rauc_info(IMAGE_INFO)
        self.rauc_install(RAUC_REFUSED, exit_code=1)
        self.plug("update.raucb")

        self.assertEqual(self.update_failed(), [["s", "Installing `/mnt/possible_updater/update.raucb` failed"]])
        self.assert_in_order(RECOVERY_UPDATE, self.install_call, UPDATE_FAILED, RESET_UPDATER, RESTART_UPDATER)
        self.assertFalse(self.flag.exists())

    # --- RAUC is busy --------------------------------------------------

    def test_nothing_is_installed_while_rauc_is_busy_with_another_bundle(self):
        self.rauc_info(APP_INFO)
        self.rauc_operations("installing")
        self.plug("update.raucb")

        self.assertEqual(self.calls("rauc install"), [])
        self.assertEqual(len(self.calls("busctl --system --timeout=5 get-property")), 31)
        self.assertEqual(
            self.update_failed(), [["ss", "another update is being installed, try again in a minute", "app"]]
        )
        self.assert_in_order(STOP_UPDATER, UPDATE_FAILED_APP, RESET_UPDATER, RESTART_UPDATER)
        self.assertFalse(self.flag.exists())
        self.assertFalse(self.origin.exists(), "a bundle of the updater would be taken for the stick's")
        self.assertEqual(self.marker_seen_by(), [], "the marker was there while RAUC installed another bundle")

    def test_an_image_is_not_installed_over_a_busy_rauc_either(self):
        self.rauc_info(IMAGE_INFO)
        self.rauc_operations("installing")
        self.plug("update.raucb")

        self.assertEqual(self.calls("rauc install"), [])
        self.assertEqual(self.update_failed(), [["s", "another update is being installed, try again in a minute"]])

    def test_the_install_starts_once_rauc_is_idle(self):
        self.rauc_info(APP_INFO)
        self.rauc_operations("installing", "installing", "idle")
        self.rauc_install()
        self.plug("update.raucb")

        polls = self.calls("busctl --system --timeout=5 get-property")
        self.assertEqual(len(polls), 3)
        self.assert_in_order(STOP_UPDATER, polls[0], "sleep 2", polls[0], "sleep 2", polls[0], self.install_call)
        self.assertEqual(self.update_failed(), [])
        # The bundle RAUC was busy with is not the stick's.
        self.assertEqual(self.marker_seen_by(), [])
        self.assertRegex(self.calls("usb-origin")[0], r"^usb-origin \d+$")

    # --- the rest of the script is untouched ---------------------------

    def test_several_bundles_on_a_stick_are_refused_as_before(self):
        result = self.plug("one.raucb", "two.raucb")

        self.assertEqual(self.calls("rauc"), [])
        ((signature, text),) = self.update_failed()
        self.assertEqual(signature, "s")
        self.assertIn("multiple RAUC bundles found", text)
        self.assert_in_order(STOP_UPDATER, RECOVERY_UPDATE, UPDATE_FAILED, RESET_UPDATER, RESTART_UPDATER)
        self.assertFalse(self.flag.exists())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_stick_without_a_bundle_is_handed_to_the_backend(self):
        (self.stick / "profile.json").write_text("{}")
        self.plug()

        self.assertEqual(self.calls("rauc", "systemctl"), [])
        self.assertEqual(self.calls(RECOVERY_UPDATE), [])
        self.assertEqual(self.update_failed(), [])
        self.assertIn(
            f"busctl --system emit /handlers/massStorage com.Meticulous.Handler.MassStorage NewUSB s {self.dev}/sda",
            self.calls(),
        )
        self.assertFalse(self.flag.exists())
        self.assertFalse(self.mount_point.exists())

    def test_an_image_still_installs_when_the_helpers_are_missing(self):
        """A recovery image must not depend on the app bundle helpers."""
        (self.scripts / HELPERS.name).unlink()
        self.rauc_install()
        result = self.plug("update.raucb")

        self.assertIn("app_bundle.sh", result.stderr)
        self.assertIn("restarting machine in 5 seconds", result.stdout)
        self.assert_in_order(STOP_UPDATER, RECOVERY_UPDATE, self.install_call)
        self.assertEqual(self.update_failed(), [])
        self.assertTrue(self.flag.exists())

    def test_a_failing_image_without_the_helpers_keeps_the_one_argument_signal(self):
        (self.scripts / HELPERS.name).unlink()
        self.rauc_install(RAUC_REFUSED, exit_code=1)
        self.plug("update.raucb")

        self.assertEqual(self.update_failed(), [["s", "Installing `/mnt/possible_updater/update.raucb` failed"]])
        self.assert_in_order(STOP_UPDATER, RECOVERY_UPDATE, self.install_call, UPDATE_FAILED)
        self.assertFalse(self.flag.exists())


if __name__ == "__main__":
    unittest.main()
