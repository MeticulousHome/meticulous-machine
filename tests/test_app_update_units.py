"""The systemd side of the app update, as far as it can be checked without a machine.

Three units start the update tool: one at boot before the apps, a template for
every other trigger, and a failsafe. The 03:00 timer that used to restart the
backend and the Dial now starts the template instead. A small shell script
makes sure the apps are left unmasked and started whatever happened to the
tool; it is run here against stand-ins for systemctl and readlink.
"""

import itertools
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
# Everything in this folder is linked into multi-user.target.wants by the image
# build, so it starts at every boot.
BOOT_WANTED = REPO_ROOT / "system-services"
# Units the image only installs.
INSTALLED_ONLY = REPO_ROOT / "config" / "usr" / "lib" / "systemd" / "system"

BOOT_UNIT = BOOT_WANTED / "meticulous-app-update-boot.service"
APPLY_UNIT = INSTALLED_ONLY / "meticulous-app-update@.service"
FAILSAFE_UNIT = INSTALLED_ONLY / "meticulous-app-update-failsafe.service"
TIMER = BOOT_WANTED / "meticulous-restart.timer"
RESTART_UNIT = BOOT_WANTED / "meticulous-restart.service"
SMOKE_REPORT_UNIT = BOOT_WANTED / "meticulous-smoke-report.service"
APP_UPDATE = REPO_ROOT / "scripts" / "meticulous-app-update"
FAILSAFE = REPO_ROOT / "scripts" / "meticulous-app-update-failsafe"
# Where the image build puts scripts/.
INSTALLED_FAILSAFE = "/usr/local/bin/meticulous-app-update-failsafe"

BOOT_UNIT_TEXT = """\
[Unit]
Description=Meticulous app update: recovery and staged apply before the apps start
ConditionKernelCommandLine=rauc.slot
ConditionPathIsDirectory=/meticulous-user/.app-update
After=local-fs.target
Before=meticulous-backend.service meticulous-dial.service meticulous-watcher.service
OnFailure=meticulous-app-update@boot.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/bin/meticulous-app-update boot
ExecStopPost=-/usr/local/bin/meticulous-app-update-failsafe boot
TimeoutStartSec=9min
User=root

[Install]
WantedBy=multi-user.target
"""

APPLY_UNIT_TEXT = """\
[Unit]
Description=Meticulous app update: apply step (%i)
After=meticulous-app-update-boot.service
StartLimitIntervalSec=14h
StartLimitBurst=6
OnFailure=meticulous-app-update-failsafe.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/bin/meticulous-app-update run --trigger=%i
ExecStopPost=-/usr/local/bin/meticulous-app-update-failsafe run
Restart=on-failure
RestartSec=20
TimeoutStartSec=135min
User=root
"""

FAILSAFE_UNIT_TEXT = """\
[Unit]
Description=Meticulous app update: make sure the apps are started

[Service]
Type=oneshot
ExecStart=/usr/local/bin/meticulous-app-update-failsafe run
User=root
"""

APPS = ["meticulous-backend.service", "meticulous-dial.service", "meticulous-watcher.service"]
GOOD_MARKING = "meticulous-rauc.service"
NIGHTLY_RESTART = "meticulous-restart.service"


def without_comments(path: Path) -> str:
    """A unit file as systemd reads it: the text without its comment lines."""
    lines = [line for line in path.read_text().splitlines() if not line.startswith(("#", ";"))]
    return "\n".join(lines).strip("\n") + "\n"


def sections(path: Path) -> dict[str, list[tuple[str, str]]]:
    """The settings of a unit file by section, in file order."""
    found: dict[str, list[tuple[str, str]]] = {}
    current = None
    for line in without_comments(path).splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = found.setdefault(line[1:-1], [])
        elif line:
            key, _, value = line.partition("=")
            current.append((key.strip(), value.strip()))
    return found


def values(path: Path, section: str, key: str) -> list[str]:
    return [value for name, value in sections(path).get(section, []) if name == key]


class UnitTextTests(unittest.TestCase):
    """The units say exactly what was agreed; only comments may be added."""

    maxDiff = None

    def test_boot_unit(self):
        self.assertEqual(without_comments(BOOT_UNIT), BOOT_UNIT_TEXT)

    def test_apply_unit(self):
        self.assertEqual(without_comments(APPLY_UNIT), APPLY_UNIT_TEXT)

    def test_failsafe_unit(self):
        self.assertEqual(without_comments(FAILSAFE_UNIT), FAILSAFE_UNIT_TEXT)

    def test_comments_do_not_hide_a_setting(self):
        # systemd has no trailing comments: "Key=value # note" would make the
        # note part of the value.
        for unit in (BOOT_UNIT, APPLY_UNIT, FAILSAFE_UNIT, TIMER):
            for line in unit.read_text().splitlines():
                if line.startswith(("#", ";")):
                    continue
                with self.subTest(unit=unit.name, line=line):
                    self.assertNotIn(" #", line)
                    self.assertEqual(line, line.strip())


class UnitPlacementTests(unittest.TestCase):
    def test_boot_unit_starts_at_every_boot(self):
        self.assertTrue(BOOT_UNIT.is_file())
        self.assertFalse((INSTALLED_ONLY / BOOT_UNIT.name).exists())

    def test_template_and_failsafe_are_not_started_at_boot(self):
        # A template cannot be started without an instance, and the failsafe is
        # for a failed apply only.
        for unit in (APPLY_UNIT, FAILSAFE_UNIT):
            with self.subTest(unit=unit.name):
                self.assertTrue(unit.is_file())
                self.assertFalse((BOOT_WANTED / unit.name).exists())

    def test_no_template_is_started_at_boot(self):
        self.assertEqual([path.name for path in BOOT_WANTED.iterdir() if "@." in path.name], [])

    def test_units_start_the_script_the_image_installs(self):
        self.assertTrue(FAILSAFE.is_file())
        self.assertEqual(INSTALLED_FAILSAFE, f"/usr/local/bin/{FAILSAFE.name}")
        commands = (
            values(BOOT_UNIT, "Service", "ExecStopPost")
            + values(APPLY_UNIT, "Service", "ExecStopPost")
            + values(FAILSAFE_UNIT, "Service", "ExecStart")
        )
        self.assertEqual(
            commands,
            [f"-{INSTALLED_FAILSAFE} boot", f"-{INSTALLED_FAILSAFE} run", f"{INSTALLED_FAILSAFE} run"],
        )

    def test_units_refer_to_each_other_by_their_real_names(self):
        self.assertEqual(values(BOOT_UNIT, "Unit", "OnFailure"), ["meticulous-app-update@boot.service"])
        self.assertEqual(APPLY_UNIT.name, "meticulous-app-update@.service")
        self.assertEqual(values(APPLY_UNIT, "Unit", "OnFailure"), [FAILSAFE_UNIT.name])
        self.assertEqual(values(APPLY_UNIT, "Unit", "After"), [BOOT_UNIT.name])

    def test_boot_unit_only_orders_the_apps(self):
        # The apps must start even when the boot unit fails or times out.
        unit = sections(BOOT_UNIT)["Unit"]
        self.assertEqual(values(BOOT_UNIT, "Unit", "Before"), [" ".join(APPS)])
        for key in ("Requires", "Requisite", "BindsTo", "PartOf", "Wants", "RequiredBy"):
            self.assertNotIn(key, [name for name, _ in unit])
        for app in APPS:
            self.assertTrue((BOOT_WANTED / app).is_file(), app)


class NightlyTimerTests(unittest.TestCase):
    def test_timer_starts_the_apply_step(self):
        self.assertEqual(values(TIMER, "Timer", "Unit"), ["meticulous-app-update@timer.service"])

    def test_timer_still_fires_at_three_and_does_not_catch_up(self):
        self.assertEqual(values(TIMER, "Timer", "OnCalendar"), ["*-*-* 03:00:00"])
        self.assertEqual(values(TIMER, "Timer", "Persistent"), ["false"])
        self.assertEqual(values(TIMER, "Install", "WantedBy"), ["timers.target"])

    def test_timer_description_names_the_app_update(self):
        (description,) = values(TIMER, "Unit", "Description")
        self.assertIn("app update", description)

    def test_it_is_the_only_timer_at_three(self):
        # Two timers at one instant cannot be ordered, and the nightly restart
        # must not land inside an apply.
        at_three = [
            path.name
            for folder in (BOOT_WANTED, INSTALLED_ONLY)
            for path in sorted(folder.glob("*.timer"))
            if any("03:00" in value for value in values(path, "Timer", "OnCalendar"))
        ]
        self.assertEqual(at_three, [TIMER.name])

    def test_nightly_restart_unit_is_unchanged(self):
        # The apply step ends by starting it, and it still runs at every boot.
        self.assertEqual(
            without_comments(RESTART_UNIT),
            "[Unit]\n"
            "Description=Restart backend and dial\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            "ExecStart=/bin/systemctl restart meticulous-backend.service meticulous-dial.service\n",
        )

    def test_a_restart_of_the_smoke_report_is_no_crash(self):
        # After a boot-time apply or rollback the script restarts the smoke
        # report, often while the boot run still waits for the Dial. systemd
        # counts the SIGTERM of a oneshot as a failure unless it is listed, and
        # the failure reaches Sentry as a crash.
        self.assertIn('"systemctl", "restart", "--no-block", SMOKE_UNIT', APP_UPDATE.read_text())
        self.assertIn(f'SMOKE_UNIT = "{SMOKE_REPORT_UNIT.name}"', APP_UPDATE.read_text())
        self.assertEqual(values(SMOKE_REPORT_UNIT, "Service", "Type"), ["oneshot"])
        self.assertEqual(values(SMOKE_REPORT_UNIT, "Service", "SuccessExitStatus"), ["SIGTERM"])
        self.assertEqual(values(SMOKE_REPORT_UNIT, "Unit", "OnFailure"), ["crash-reporter@.service"])
        # An overrun is still a failure: only the stop is made clean.
        self.assertEqual(values(SMOKE_REPORT_UNIT, "Service", "TimeoutStartSec"), ["4min"])


SYSTEMCTL_STUB = """\
#!/bin/sh
# Stand-in for systemctl: records the call, answers is-active from a list and
# fails the calls the test names.
printf '%s\\n' "$*" >> "$STUB_DIR/calls"
listed() {
    [ -f "$1" ] || return 1
    while IFS= read -r line; do
        [ "$line" = "$2" ] && return 0
    done < "$1"
    return 1
}
for unit; do :; done
if [ "$1" = is-active ]; then
    listed "$STUB_DIR/active" "$unit" && exit 0
    exit 3
fi
listed "$STUB_DIR/failing" "$1" && exit 1
exit 0
"""

# The script asks about /run/systemd/system; the stand-in answers from a folder
# of the test with the real readlink, so a mask is a real link to /dev/null.
READLINK_STUB = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_DIR/asked"
exec READLINK "$STUB_DIR/root$1"
"""


def shells() -> list[str]:
    """The POSIX shells of this host, by full path; on the machine /bin/sh is dash."""
    found = {}
    for name in ("sh", "dash"):
        path = shutil.which(name)
        if path:
            found.setdefault(os.path.realpath(path), path)
    return list(found.values())


SHELLS = shells()


def write_stand_ins(bin_dir: Path):
    bin_dir.mkdir()
    # The stand-ins run many times per test; dash starts faster than a bash
    # that is installed as sh.
    shell = shutil.which("dash") or "/bin/sh"
    stand_ins = {
        "systemctl": SYSTEMCTL_STUB,
        "readlink": READLINK_STUB.replace("READLINK", shutil.which("readlink")),
    }
    for name, text in stand_ins.items():
        (bin_dir / name).write_text(text.replace("#!/bin/sh", f"#!{shell}", 1))
        (bin_dir / name).chmod(0o755)


class Failsafe:
    """One run of the failsafe script against the stand-ins."""

    def __init__(self, folder: Path, bin_dir: Path):
        self.folder = folder
        self.bin_dir = bin_dir
        self.runtime_units = folder / "root" / "run" / "systemd" / "system"
        self.runtime_units.mkdir(parents=True)

    def mask(self, *units):
        for unit in units:
            (self.runtime_units / unit).symlink_to("/dev/null")

    def run(self, *arguments, active=(), failing=(), shell=None):
        (self.folder / "active").write_text("".join(f"{unit}\n" for unit in active))
        (self.folder / "failing").write_text("".join(f"{verb}\n" for verb in failing))
        for record in ("calls", "asked"):
            (self.folder / record).write_text("")
        # Only the stand-ins are on the PATH: any other command the script
        # might call fails and shows on stderr. The shell is named by its full
        # path for the same reason.
        done = subprocess.run(
            [shell or SHELLS[0], str(FAILSAFE), *arguments],
            env={"PATH": str(self.bin_dir), "STUB_DIR": str(self.folder)},
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.calls = (self.folder / "calls").read_text().splitlines()
        self.asked = (self.folder / "asked").read_text().splitlines()
        return done

    def verb(self, name: str) -> list[str]:
        """The arguments of every systemctl call with this verb."""
        return [call[len(name) :].strip() for call in self.calls if call.split()[0] == name]


def expected_calls(mode: str, masked: set, active: set) -> list[str]:
    """What the failsafe may ask of systemctl, in order, for one state of the machine."""
    calls = [f"unmask --runtime {unit}" for unit in APPS if unit in masked]
    if calls:
        calls.append("daemon-reload")
    units = list(APPS)
    if mode == "boot":
        units.append(GOOD_MARKING)
        calls.append(f"reset-failed {NIGHTLY_RESTART}")
    for unit in units:
        calls.append(f"is-active -q {unit}")
        if unit not in active:
            calls += [f"reset-failed {unit}", f"start --no-block {unit}"]
    return calls


class FailsafeScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        # One copy of the stand-ins for all runs: some hosts inspect every new
        # executable the first time it runs, which makes a copy per run slow.
        # What a run sees and records is in a folder of its own.
        cls.bin_dir = cls.folder / "bin"
        write_stand_ins(cls.bin_dir)
        cls.count = itertools.count()

    def failsafe(self) -> Failsafe:
        return Failsafe(self.folder / f"run{next(self.count)}", self.bin_dir)

    def assertClean(self, done):
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_file(self):
        self.assertEqual(FAILSAFE.read_text().splitlines()[0], "#!/bin/sh")
        # The group and other write bits follow the umask of the checkout.
        executable = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        self.assertEqual(FAILSAFE.stat().st_mode & executable, executable)

    def test_git_keeps_it_executable(self):
        if not shutil.which("git") or not (REPO_ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        done = subprocess.run(
            ["git", "ls-files", "-s", "--", str(FAILSAFE.relative_to(REPO_ROOT))],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
        )
        if not done.stdout.strip():
            self.skipTest("the script is not in the index yet")
        self.assertEqual(done.stdout.split()[0], "100755")

    def test_parses_in_every_shell(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                done = subprocess.run([shell, "-n", str(FAILSAFE)], text=True, capture_output=True)
                self.assertEqual((done.returncode, done.stderr), (0, ""))

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not installed")
    def test_passes_shellcheck(self):
        done = subprocess.run(
            ["shellcheck", "-S", "warning", str(FAILSAFE)], text=True, capture_output=True
        )
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_healthy_machine_is_left_alone(self):
        for mode, units in (("run", APPS), ("boot", [*APPS, GOOD_MARKING])):
            with self.subTest(mode=mode):
                failsafe = self.failsafe()
                self.assertClean(failsafe.run(mode, active=units))
                self.assertEqual(failsafe.verb("unmask"), [])
                self.assertEqual(failsafe.verb("daemon-reload"), [])
                self.assertEqual(failsafe.verb("start"), [])
                self.assertEqual(failsafe.verb("is-active"), [f"-q {unit}" for unit in units])

    def test_unmasks_only_what_is_masked(self):
        failsafe = self.failsafe()
        failsafe.mask("meticulous-dial.service")
        self.assertClean(failsafe.run("run", active=["meticulous-backend.service"]))
        self.assertEqual(failsafe.verb("unmask"), ["--runtime meticulous-dial.service"])
        self.assertEqual(failsafe.verb("daemon-reload"), [""])

    def test_reloads_after_the_unmask_and_before_any_start(self):
        failsafe = self.failsafe()
        failsafe.mask(*APPS)
        self.assertClean(failsafe.run("run"))
        verbs = [call.split()[0] for call in failsafe.calls]
        self.assertEqual(verbs[:4], ["unmask", "unmask", "unmask", "daemon-reload"])
        self.assertEqual(verbs.count("daemon-reload"), 1)
        self.assertGreater(verbs.index("start"), verbs.index("daemon-reload"))

    def test_only_a_runtime_mask_counts(self):
        # A runtime unit file or a link to anything but /dev/null is not a
        # mask, and /etc is never looked at: a unit somebody masked for good
        # stays masked.
        failsafe = self.failsafe()
        (failsafe.runtime_units / "meticulous-backend.service").write_text("[Service]\n")
        (failsafe.runtime_units / "meticulous-dial.service").symlink_to("/dev/zero")
        self.assertClean(failsafe.run("run", active=APPS))
        self.assertEqual(failsafe.verb("unmask"), [])
        self.assertEqual(failsafe.verb("daemon-reload"), [])
        self.assertEqual(failsafe.asked, [f"/run/systemd/system/{unit}" for unit in APPS])

    def test_no_reload_when_the_unmask_failed(self):
        failsafe = self.failsafe()
        failsafe.mask("meticulous-backend.service")
        done = failsafe.run("run", failing=["unmask"])
        self.assertEqual(done.returncode, 0)
        self.assertEqual(failsafe.verb("unmask"), ["--runtime meticulous-backend.service"])
        self.assertEqual(failsafe.verb("daemon-reload"), [])
        # The starts are still asked for.
        self.assertEqual(failsafe.verb("start"), [f"--no-block {unit}" for unit in APPS])

    def test_starts_only_what_is_not_active(self):
        failsafe = self.failsafe()
        self.assertClean(failsafe.run("run", active=["meticulous-dial.service"]))
        self.assertEqual(
            failsafe.verb("start"),
            ["--no-block meticulous-backend.service", "--no-block meticulous-watcher.service"],
        )
        # A unit that failed before starts again only once its state is cleared.
        self.assertEqual(
            failsafe.verb("reset-failed"),
            ["meticulous-backend.service", "meticulous-watcher.service"],
        )

    def test_good_marking_unit_only_at_boot(self):
        at_boot = self.failsafe()
        self.assertClean(at_boot.run("boot"))
        self.assertIn(f"start --no-block {GOOD_MARKING}", at_boot.calls)
        # The nightly restart unit runs at every boot and fails on a masked
        # unit; its state is cleared, and it is not started.
        self.assertIn(f"reset-failed {NIGHTLY_RESTART}", at_boot.calls)
        self.assertNotIn(NIGHTLY_RESTART, " ".join(at_boot.verb("start")))

        in_a_run = self.failsafe()
        self.assertClean(in_a_run.run("run"))
        self.assertNotIn(GOOD_MARKING, " ".join(in_a_run.calls))
        self.assertNotIn(NIGHTLY_RESTART, " ".join(in_a_run.calls))

    def test_without_an_argument_it_is_a_run(self):
        failsafe = self.failsafe()
        self.assertClean(failsafe.run())
        self.assertEqual(failsafe.calls, expected_calls("run", set(), set()))

    def test_always_exits_zero(self):
        # It runs from ExecStopPost and as the last resort: a failing systemctl
        # must neither stop it early nor fail the unit.
        failsafe = self.failsafe()
        failsafe.mask(*APPS)
        done = failsafe.run("boot", failing=["unmask", "daemon-reload", "reset-failed", "start"])
        self.assertEqual(done.returncode, 0)
        self.assertEqual(
            failsafe.verb("start"), [f"--no-block {unit}" for unit in [*APPS, GOOD_MARKING]]
        )

    def test_every_state_of_the_machine(self):
        # Every set of masked units and every set of active units, in both
        # modes and in every shell: the calls are exactly the expected ones, so
        # it never stops or restarts anything and never waits for a start.
        # The script handles masks first and starts second, so each set is
        # tried against "none" and "all" of the other kind, not against every
        # set of it, and a second shell only gets the four corners: the full
        # product is slow where a process is expensive.
        allowed = {"unmask", "daemon-reload", "is-active", "reset-failed", "start"}

        def subsets(units):
            return [
                frozenset(chosen)
                for size in range(len(units) + 1)
                for chosen in itertools.combinations(units, size)
            ]

        for shell in SHELLS:
            for mode in ("run", "boot"):
                units = [*APPS, GOOD_MARKING] if mode == "boot" else APPS
                none, every_app, every_unit = frozenset(), frozenset(APPS), frozenset(units)
                states = {(masked, active) for masked in (none, every_app) for active in (none, every_unit)}
                if shell == SHELLS[0]:
                    states |= {(masked, active) for masked in subsets(APPS) for active in (none, every_unit)}
                    states |= {(masked, active) for masked in (none, every_app) for active in subsets(units)}
                for masked, active in sorted(states, key=lambda state: [sorted(part) for part in state]):
                    with self.subTest(shell=shell, mode=mode, masked=sorted(masked), active=sorted(active)):
                        failsafe = self.failsafe()
                        failsafe.mask(*masked)
                        self.assertClean(failsafe.run(mode, active=active, shell=shell))
                        self.assertEqual(failsafe.calls, expected_calls(mode, masked, active))
                        self.assertLessEqual({call.split()[0] for call in failsafe.calls}, allowed)
                        for call in failsafe.calls:
                            self.assertNotIn("restart", call.split())
                            self.assertNotIn("stop", call.split())
                        for arguments in failsafe.verb("start"):
                            self.assertTrue(arguments.startswith("--no-block "), arguments)


@unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is not installed")
class SystemdVerifyTests(unittest.TestCase):
    """systemd itself reads the units and finds nothing to complain about."""

    UNITS = (BOOT_UNIT, APPLY_UNIT, FAILSAFE_UNIT, TIMER)

    def verify(self, edit=lambda name, text: text) -> list[str]:
        """Run systemd-analyze verify on copies of the units; the lines that are about them."""
        with tempfile.TemporaryDirectory() as folder:
            copies = []
            for unit in self.UNITS:
                text = unit.read_text()
                # The commands must exist where systemd looks, and this host is
                # not an image: point them at what is here instead.
                text = text.replace(INSTALLED_FAILSAFE, str(FAILSAFE))
                if not Path("/usr/bin/python3").exists():
                    text = text.replace("/usr/bin/python3", shutil.which("python3") or "/bin/sh")
                copy = Path(folder) / unit.name
                copy.write_text(edit(unit.name, text))
                copies.append(str(copy))
            done = subprocess.run(
                ["systemd-analyze", "verify", "--man=no", *copies],
                text=True,
                capture_output=True,
                timeout=120,
            )
        # A host has units of its own that systemd may complain about; only
        # what names these units counts.
        return [
            line
            for line in (done.stdout + done.stderr).splitlines()
            if "meticulous-app-update" in line or "meticulous-restart" in line
        ]

    def test_units_are_accepted(self):
        self.assertEqual(self.verify(), [])

    def test_a_broken_unit_would_be_noticed(self):
        # Guards the check above: an unknown setting and a setting systemd
        # refuses both show up in the lines it looks at.
        def unknown_setting(name, text):
            return text.replace("TimeoutStartSec=", "TimeoutStartSeconds=") if name == BOOT_UNIT.name else text

        def refused_setting(name, text):
            return text.replace("Restart=on-failure", "Restart=always") if name == APPLY_UNIT.name else text

        self.assertTrue(any(BOOT_UNIT.name in line for line in self.verify(unknown_setting)))
        self.assertNotEqual(self.verify(refused_setting), [])


if __name__ == "__main__":
    unittest.main()
