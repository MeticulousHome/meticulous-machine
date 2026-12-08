"""The app update installer, scripts/meticulous-app-update, without a machine.

The installer reaches the machine through a handful of functions (commands,
HTTP, clocks, the changes it makes to files). The tests replace them with a
machine made of a folder and a few dictionaries: a dpkg that installs fake
package files, a systemd that keeps units, a backend that answers. Power is
cut by raising at any one of the changes the installer makes, after which no
further change gets through until the machine is booted again; that is how
every step of an install is interrupted and recovered from here.
"""

import contextlib
import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "scripts" / "meticulous-app-update"

PLATFORM = "2026M1601-nightly"
BASE_REVISION = "c4d2e9f1a7b3"
SLOT_ARGS = "console=ttymxc0,115200 root=/dev/mmcblk2p3 rauc.slot={slot} rootwait rw"


def load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


tool = load(TOOL, "meticulous_app_update")

BACKEND, DIAL, WATCHER, WEB_UI, PLOTTER_UI, CRASH_REPORTER, FIRMWARE = tool.APPS
BACKEND_UNIT, DIAL_UNIT, WATCHER_UNIT = tool.BACKEND_UNIT, tool.DIAL_UNIT, tool.WATCHER_UNIT
APP_UNITS = (DIAL_UNIT, BACKEND_UNIT, WATCHER_UNIT)
BOOT_APPLY_UNIT = "meticulous-app-update@boot.service"
ATTRIBUTES_UNIT = "meticulous-hawkbit-attributes.service"
SMOKE_UNIT = "meticulous-smoke-report.service"
RESTART_UNIT = "meticulous-restart.service"
RAUC_UNIT = "meticulous-rauc.service"
BASE_VERSIONS = {
    BACKEND: "1.0.0", DIAL: "1.0.0", WATCHER: "1.0.0", WEB_UI: "1.0.0", PLOTTER_UI: "1.0.0",
    CRASH_REPORTER: "1.0.0", FIRMWARE: "0.2.20",
}


class PowerCut(BaseException):
    """The power went out. Nothing the process still tries gets through."""


class Died(BaseException):
    """The process was killed, or left through its bench hook: os._exit."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Hung(BaseException):
    """The process sleeps for ever."""


class Killed(BaseException):
    """The whole unit was killed, the launcher and what it started."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def architecture(package):
    return "all" if package in (WEB_UI, PLOTTER_UI, FIRMWARE) else "arm64"


def make_deb(package, version, build="", **fields):
    """A package file as the fake dpkg reads it: its control fields as JSON.
    `build` tells two builds of one version apart."""
    control = {"Package": package, "Version": version, "Architecture": architecture(package), **fields}
    return json.dumps(control, sort_keys=True).encode() + b"\n" + (build or "x").encode() * 64


def deb_name(package, version):
    return f"{package}_{version}_{architecture(package)}.deb"


def firmware_image(version):
    """An ESP32 application image with nothing but its version in it."""
    descriptor = struct.pack("<I", 0xABCD5432) + b"\0" * 12 + version.encode().ljust(32, b"\0")
    descriptor = descriptor.ljust(256, b"\0")
    return bytes([0xE9, 1]) + b"\0" * 22 + struct.pack("<II", 0x3C000020, len(descriptor)) + descriptor


def lock_entry(package, data, revision=None):
    fields = json.loads(data.split(b"\n", 1)[0])
    entry = {
        "package": package, "packaged": True, "installed": True, "version": fields["Version"],
        "architecture": fields["Architecture"], "sha256": sha256(data), "size": len(data),
        "filename": f"{package}.deb",
    }
    if package == BACKEND:
        entry["db_revision"] = revision
    return entry


def make_lock(release, kind, debs, revision=BASE_REVISION, platform=PLATFORM):
    return {
        "schema": 2, "release": {"version": release, "kind": kind},
        "image": {"version": platform, "channel": "nightly"},
        "apps": {package: lock_entry(package, debs[package], revision) for package in tool.APPS},
    }


def version_key(version):
    return [int(part) for part in re.findall(r"\d+", version)]


class Process:
    """What the installer holds of a command it started and did not wait for."""

    def __init__(self, machine, code, mode="run"):
        self.machine, self.code, self.mode = machine, code, mode
        self.pid = 4000 + len(machine.processes)
        self.signals = []
        machine.processes.append(self)

    def poll(self):
        if self.code is None and self.mode == "busy":
            # It keeps writing the journal and never gets anywhere.
            stamp = int(self.machine.now * 1000000000)
            os.utime(self.machine.tree / "journal.json", ns=(stamp, stamp))
        return self.code

    def wait(self, timeout=None):
        return self.code


class Machine:
    """A Meticulous machine, as far as the installer can tell."""

    def __init__(self, test, root, slot="A"):
        self.test, self.root, self.slot = test, Path(root), slot
        self.paths = tool.Paths(self.root)
        self.now, self.mono, self.boot_number = 1_800_000_000.0, 500.0, 1
        self.calls, self.events, self.spawned, self.processes, self.output = [], [], [], [], []
        self.dying, self.effects, self.cut_at, self.cut_step, self.die_step = None, 0, None, None, None
        self.die_at, self.cut_when, self.die_when = None, None, None
        self.boot_calls, self.boot_seconds = [], 0.0
        self.seen_steps = []
        self.dpkg = {}                      # package -> (status, version)
        self.others = {"libc6": ("2.36-9", ""), "postfix": ("3.7", "mail-transport-agent")}
        self.dpkg_fails = lambda fields: False
        self.dpkg_locked = 0
        self.dpkg_breaks_firmware = False
        self.units, self.booting, self.queued = {}, False, set()
        self.mask_works, self.persistent_masks = True, set()
        self.start_fails = lambda unit: False   # the start job of a unit fails
        self.broken = set()                     # (package, version) that starts and never works
        self.rauc_operation = "idle"
        self.backend_log = ""
        self.esp_version, self.esp_dead = BASE_VERSIONS[FIRMWARE], False
        self.flash_seconds, self.flash_until, self.flash_works = 20.0, None, True
        self.flashing_disabled = False
        self.backend_ready_at, self.backend_init_seconds = 0.0, 4.0
        self.dial_started_at, self.dial_fixed, self.dial_marks_due = 0.0, False, True
        self.notifications = []
        self.smoke_overrides = {}
        self.http_overrides = {}
        self.launcher_api = [1]
        self.smoke_report_works = True
        self.free_user = self.free_root = 4 << 30
        self.write_errors = lambda path: None
        self.delegate = "run"               # or "hang", "stubborn", "busy", or an exit code
        self.on_command = lambda argv: None
        for folder in ("proc/sys/kernel/random", "opt", "run", "tmp", "meticulous-user", "var/lib", "usr/bin",
                       "usr/local/bin", "opt/meticulous-firmware/esp32-s3"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        (self.root / "proc/cmdline").write_text(SLOT_ARGS.format(slot=slot) + "\n")
        self.new_boot_id()
        shutil.copy(TOOL, self.paths.tool)
        self.paths.smoke_report.write_text("# stands for the smoke report\n")
        self.paths.crash_reporter.write_text("#!/bin/sh\n")
        self.paths.crash_reporter.chmod(0o744)
        self.paths.dial_binary.write_text("#!/bin/sh\n")
        self.paths.dial_binary.chmod(0o755)
        for index, unit in enumerate(APP_UNITS):
            self.units[unit] = {"active": True, "pid": 300 + index, "restarts": 0, "started": 20.0, "entered": 21.0}
        self.patch()

    # -- wiring --------------------------------------------------------------

    def patch(self):
        replacements = {
            "sh": self.sh, "http_json": self.http_json, "clock": lambda: int(self.now),
            "monotonic": lambda: self.mono, "sleep": self.sleep, "checkpoint": self.effect,
            "crash": self.crash, "hang": self.hang, "spawn": self.spawn, "kill_group": self.kill_group,
            "disk_free": self.disk_free, "write_new": self.write_new,
        }
        self.real_write_new = tool.write_new
        self.patchers = [mock.patch.object(tool, name, replacement) for name, replacement in replacements.items()]
        self.patchers.append(mock.patch.dict(os.environ, {"METICULOUS_APP_UPDATE_ROOT": str(self.root)}))
        for patcher in self.patchers:
            patcher.start()
        self.test.addCleanup(self.close)
        for name in ("RAUC_BUNDLE_MOUNT_POINT", "RAUC_CURRENT_BOOTNAME", "METICULOUS_APP_UPDATE_NO_DELEGATE"):
            os.environ.pop(name, None)

    def close(self):
        while self.patchers:
            self.patchers.pop().stop()

    def new_boot_id(self):
        text = hashlib.md5(f"boot {self.boot_number}".encode()).hexdigest()
        (self.root / "proc/sys/kernel/random/boot_id").write_text(text + "\n")

    def tick(self, seconds=0.0):
        if self.dying:
            raise self.dying
        self.mono += seconds
        self.now += seconds
        if self.flash_until is not None and self.mono >= self.flash_until:
            self.flash_until = None
            if self.flash_works:
                self.esp_version = tool.firmware_bin_version(self.paths.firmware_bin)
        dial = self.units[DIAL_UNIT]
        if self.dial_marks_due and dial["active"] and self.mono >= self.dial_started_at + 3:
            # A Dial writes its markers once, a moment after it started.
            self.dial_marks_due = False
            if (DIAL, self.dpkg[DIAL][1]) not in self.broken:
                self.paths.dial_ready.parent.mkdir(parents=True, exist_ok=True)
                self.paths.dial_ready.touch()
                if self.dial_fixed or not self.notifications_at_dial_start:
                    self.paths.dial_home_ready.touch()

    notifications_at_dial_start = False

    def sleep(self, seconds):
        self.tick(seconds)

    def effect(self, what):
        """Every change the installer makes comes through here first."""
        if self.dying:
            raise self.dying
        self.effects += 1
        place = self.place()
        if place and (not self.seen_steps or self.seen_steps[-1] != place):
            self.seen_steps.append(place)
        if self.cut_at is not None and self.effects >= self.cut_at:
            self.cut_at = None
            self.dying = PowerCut(what)
        elif self.die_at is not None and self.effects >= self.die_at:
            self.die_at = None
            self.dying = Killed(what)
        elif self.cut_step is not None and place == self.cut_step:
            self.cut_step = None
            self.dying = PowerCut(f"{what} at {place}")
        elif self.die_step is not None and place == self.die_step:
            self.die_step = None
            self.dying = Killed(f"{what} at {place}")
        elif self.cut_when is not None and self.cut_when(what):
            self.dying = PowerCut(what)
        elif self.die_when is not None and self.die_when(what):
            self.dying = Killed(what)
        if self.dying:
            raise self.dying

    def cut_on(self, match, kind=PowerCut):
        """Cut the power whenever the installer is about to run a command that matches."""
        def hook(argv):
            if match(argv):
                self.dying = kind(" ".join(argv))
                raise self.dying

        self.on_command = hook

    def kill_on(self, match):
        """Kill the unit, the installer and what it started, at such a command."""
        self.cut_on(match, Killed)

    def crash(self, code):
        self.dying = Died(code)
        raise self.dying

    def hang(self):
        self.dying = Hung()
        raise self.dying

    def disk_free(self, path):
        return self.free_user if str(path).startswith(str(self.paths.user)) else self.free_root

    def write_new(self, path, data, sync=True, mode=0o644):
        error = self.write_errors(Path(path))
        if error:
            raise OSError(error, os.strerror(error), str(path))
        return self.real_write_new(path, data, sync=sync, mode=mode)

    # -- commands ------------------------------------------------------------

    def sh(self, argv, timeout=60, env=None):
        argv = [str(part) for part in argv]
        self.tick(0.05)
        self.on_command(argv)
        self.calls.append(argv)
        name = Path(argv[0]).name
        if argv[0] == tool.PYTHON:
            return self.python(argv)
        handler = getattr(self, "cmd_" + name.replace("-", "_"), None)
        if handler is None:
            return tool.Done(127, "", f"{name}: not found")
        result = handler(argv[1:], env or {})
        if isinstance(result, tool.Done):
            return result
        if isinstance(result, tuple):
            return tool.Done(*result)
        return tool.Done(0, result or "", "")

    def python(self, argv):
        if argv[1] == "-I" and argv[-1] == "api":
            return tool.Done(0, json.dumps({"installer_api": self.launcher_api, "journal_schema": 1}), "")
        if argv[1] == str(self.paths.smoke_report):
            self.test.assertEqual(argv[2:6], ["--boot", "--no-publish", "--timeout", "0"])
            if not self.smoke_report_works:
                return tool.Done(1, "", "Traceback")
            checks = self.smoke_checks()
            failed = [name for name, passed in checks.items() if not passed]
            result = {
                "schema": 1, "at": int(self.now), "status": "fail" if failed else "pass", "checks": checks,
                "failed_checks": failed, "firmware_version": self.esp_version, "machine_status": "idle",
            }
            Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(result))
            return tool.Done(0, json.dumps(result), "")
        return tool.Done(2, "", "python: unexpected call")

    def smoke_checks(self):
        backend = self.backend_answer() or {}
        checks = {
            "backend_service": self.units[BACKEND_UNIT]["active"],
            "dial_service": self.units[DIAL_UNIT]["active"],
            "dial_ready": self.paths.dial_ready.exists(),
            "dial_home_ready": self.paths.dial_home_ready.exists(),
            "backend_initialized": backend.get("backend_initialized") is True,
            "esp32_responding": backend.get("esp32_responding") is True,
        }
        checks.update(self.smoke_overrides)
        return checks

    def cmd_dpkg(self, argv, env):
        if argv == ["--version"]:
            return "dpkg 1.21"
        if argv[0] == "--compare-versions":
            first, operator, second = version_key(argv[1]), argv[2], version_key(argv[3])
            holds = {"<<": first < second, "<=": first <= second, "=": first == second,
                     ">=": first >= second, ">>": first > second}[operator]
            return (0 if holds else 1, "", "")
        self.test.assertEqual(argv[:3], ["--force-confold", "--force-confdef", "-i"])
        self.test.assertEqual(env.get("DEBIAN_FRONTEND"), "noninteractive")
        self.test.assertEqual(env.get("PATH"), "/usr/sbin:/usr/bin:/sbin:/bin")
        if self.dpkg_locked:
            self.dpkg_locked -= 1
            return (2, "", "dpkg: error: dpkg frontend lock was locked by another process with pid 812\n")
        for file in argv[3:]:
            fields = json.loads(Path(file).read_bytes().split(b"\n", 1)[0])
            package = fields["Package"]
            self.effect(f"dpkg unpacks {package}")
            if self.dpkg_fails(fields):
                self.dpkg[package] = ("iF ", fields["Version"])
                return (1, "", f"dpkg: error processing package {package} (--install):\n post-installation script failed\n")
            self.dpkg[package] = ("ii ", fields["Version"])
            if package == FIRMWARE and not self.dpkg_breaks_firmware:
                self.paths.firmware_bin.write_bytes(firmware_image(fields.get("Stamp", fields["Version"])))
            if package == DIAL and not self.masked(DIAL_UNIT):
                # What the Dial's own package does once it is in place.
                self.calls.append(["postinst", "systemctl", "restart", DIAL_UNIT])
                self.start_unit(DIAL_UNIT, restart=True)
        return ""

    def cmd_dpkg_deb(self, argv, env):
        if argv == ["--version"]:
            return "dpkg-deb 1.21"
        self.test.assertEqual(argv[0], "-f")
        try:
            fields = json.loads(Path(argv[1]).read_bytes().split(b"\n", 1)[0])
        except (OSError, ValueError):
            return (2, "", "dpkg-deb: error: not a Debian format archive")
        wanted = argv[2:]
        if len(wanted) == 1:
            return str(fields.get(wanted[0], ""))
        return "".join(f"{name}: {fields[name]}\n" for name in wanted if name in fields)

    def cmd_dpkg_query(self, argv, env):
        if argv == ["--version"]:
            return "dpkg-query 1.21"
        self.test.assertEqual(argv[0], "-W")
        if "${Provides}" in argv[1]:
            lines = [f"{name}\tii \t{version}\t{provides}" for name, (version, provides) in self.others.items()]
            lines += [f"{name}\t{status}\t{version}\t" for name, (status, version) in self.dpkg.items()]
            return "\n".join(lines) + "\n"
        lines = [f"{name}\t{self.dpkg[name][0]}\t{self.dpkg[name][1]}" for name in argv[2:] if name in self.dpkg]
        missing = [name for name in argv[2:] if name not in self.dpkg]
        return (1 if missing else 0, "\n".join(lines) + "\n", "".join(f"no packages found matching {n}\n" for n in missing))

    def masked(self, unit):
        link = self.paths.runtime_units / unit
        return unit in self.persistent_masks or (link.is_symlink() and os.readlink(link) == "/dev/null")

    def start_unit(self, unit, restart=False):
        """Start an app unit the way systemd would. False when it cannot."""
        state = self.units[unit]
        if self.masked(unit):
            return False
        if state["active"] and not restart:
            return True
        if self.start_fails(unit):
            state["active"] = False
            return False
        state.update(active=True, pid=state["pid"] + 1000, started=self.mono, entered=self.mono + 0.5)
        if unit == BACKEND_UNIT:
            self.backend_ready_at = self.mono + self.backend_init_seconds
            stamped = tool.firmware_bin_version(self.paths.firmware_bin)
            if stamped != self.esp_version and not self.flashing_disabled and not self.esp_dead:
                # A backend that starts on other firmware files flashes them.
                self.flash_until = self.mono + self.flash_seconds
                self.backend_log += f"Firmware {self.esp_version} is outdated, upgrading\n"
        if unit == DIAL_UNIT:
            self.dial_started_at, self.dial_marks_due = self.mono, True
            self.notifications_at_dial_start = bool(self.notifications)
        return True

    def cmd_systemctl(self, argv, env):
        flags = [part for part in argv if part.startswith("-")]
        words = [part for part in argv if not part.startswith("-")]
        verb, units = words[0], words[1:]
        if verb == "is-active":
            state = self.units.get(units[0])
            return (0 if state and state["active"] else 3, "", "")
        if verb == "show":
            return self.show(argv[1:])
        if verb == "daemon-reload":
            return ""
        self.effect("systemctl " + " ".join(argv))
        if verb == "mask":
            self.test.assertIn("--runtime", flags)
            if self.mask_works:
                self.paths.runtime_units.mkdir(parents=True, exist_ok=True)
                for unit in units:
                    link = self.paths.runtime_units / unit
                    if not link.is_symlink():
                        link.symlink_to("/dev/null")
            return ""
        if verb == "unmask":
            self.test.assertIn("--runtime", flags)
            for unit in units:
                with contextlib.suppress(FileNotFoundError):
                    (self.paths.runtime_units / unit).unlink()
            return ""
        if verb == "reset-failed":
            return ""
        if verb == "stop":
            for unit in units:
                self.units[unit]["active"] = False
            return ""
        if verb in ("start", "restart"):
            for unit in units:
                if unit in self.units and self.masked(unit):
                    return (1, "", f"Failed to {verb} {unit}: Unit {unit} is masked.\n")
                if self.booting and verb == "start":
                    self.queued.add(unit)  # the boot gets to it once this unit is out of the way
                    self.test.assertIn("--no-block", flags, "a blocking start at boot waits for itself")
                    continue
                if unit not in self.units:
                    if unit == RESTART_UNIT and verb == "start":
                        for app in (BACKEND_UNIT, DIAL_UNIT):
                            self.start_unit(app, restart=True)
                    continue
                if not self.start_unit(unit, restart=verb == "restart"):
                    return (1, "", f"Job for {unit} failed.\n")
            return ""
        raise AssertionError(f"systemctl {argv} is not something the installer may run")

    def show(self, argv):
        if argv[:2] == ["-p", "LoadState"]:
            return "masked\n" if self.masked(argv[-1]) else "loaded\n"
        unit, names = argv[0], [part for part in argv[1:] if part != "-p"]
        state = self.units.get(unit)
        values = {"Job": "", "ActiveState": "inactive"}
        if state:
            values.update(
                ActiveState="active" if state["active"] else "inactive", MainPID=str(state["pid"]),
                NRestarts=str(state["restarts"]),
                ExecMainStartTimestampMonotonic=str(int(state["started"] * 1000000)),
                ActiveEnterTimestampMonotonic=str(int(state["entered"] * 1000000)),
            )
        return "".join(f"{name}={values.get(name, '')}\n" for name in names)

    def cmd_busctl(self, argv, env):
        if "get-property" in argv:
            if self.rauc_operation is None:
                return (1, "", "Failed to get property")
            return f's "{self.rauc_operation}"\n'
        self.test.assertEqual(
            argv[:6], ["--system", "emit", "/handlers/AppUpdate", "com.Meticulous.Handler.AppUpdate", "StateChanged", "s"],
        )
        self.events.append(argv[6])
        return ""

    def cmd_journalctl(self, argv, env):
        self.test.assertTrue(argv[argv.index("--since") + 1].startswith("@"), "log queries use epoch times")
        return self.backend_log

    def cmd_psplash_write(self, argv, env):
        return ""

    # -- the backend ---------------------------------------------------------

    def backend_answer(self):
        if not self.units[BACKEND_UNIT]["active"]:
            return None
        flashing = self.flash_until is not None
        return {
            "backend_initialized": self.mono >= self.backend_ready_at and (BACKEND, self.dpkg[BACKEND][1]) not in self.broken,
            "esp32_responding": not flashing and not self.esp_dead,
            "firmware_version": self.esp_version,
        }

    def http_json(self, url, timeout=5):
        self.tick(0.02)
        if url in self.http_overrides:
            return self.http_overrides[url]
        backend = self.backend_answer()
        if url == tool.SMOKE_URL:
            return (200, backend) if backend else (0, None)
        if url == tool.FLASHING_URL:
            return (200, self.flashing_disabled) if backend else (0, None)
        if url == tool.NOTIFICATIONS_URL:
            return (200, list(self.notifications)) if backend else (0, None)
        if url == tool.NGINX_URL:
            return (200, {}) if backend and backend["backend_initialized"] else (502, None)
        if url == tool.WATCHER_URL:
            return (200, {}) if self.units[WATCHER_UNIT]["active"] else (0, None)
        if url in (tool.WEB_UI_URL, tool.PLOTTER_UI_URL):
            return (200, None)
        raise AssertionError(f"unexpected request {url}")

    # -- the release's own installer -----------------------------------------

    def spawn(self, argv, pass_fds=()):
        self.effect("spawn the release's installer")
        self.calls.append(["spawn", *[str(part) for part in argv]])
        self.spawned.append([str(part) for part in argv])
        self.test.assertEqual(argv[:2], [tool.PYTHON, "-I"])
        self.test.assertIn("--delegated", argv)
        self.test.assertTrue(pass_fds, "the delegate inherits the lock")
        if self.delegate in ("hang", "stubborn", "busy"):
            return Process(self, None, self.delegate)
        if isinstance(self.delegate, int):
            return Process(self, self.delegate)
        # The copy in the release's folder is this very file: run it here.
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = tool.main(argv[3:])
        except Died as died:
            code, self.dying = died.code, None
        except Hung:
            code, self.dying = None, None
        finally:
            self.output.append(out.getvalue())
        return Process(self, code)

    def kill_group(self, pid, signum):
        for process in self.processes:
            if process.pid == pid:
                process.signals.append(signum)
                if process.code is None and not (process.mode == "stubborn" and signum == signal.SIGTERM):
                    process.code = -signum

    # -- driving it ----------------------------------------------------------

    def main(self, *argv, env=None):
        """Run the installer once. The exit code, or what it died of."""
        out = io.StringIO()
        try:
            with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                return tool.main(list(argv))
        except (Died, Killed) as died:
            self.dying = None
            return died
        except (PowerCut, Hung) as stopped:
            return stopped
        finally:
            self.output.append(out.getvalue())

    def last_output(self):
        return self.output[-1]

    def failsafe(self):
        """What the units' ExecStopPost does when the installer is gone."""
        for unit in APP_UNITS:
            link = self.paths.runtime_units / unit
            if link.is_symlink():
                link.unlink()
            self.start_unit(unit)

    def reboot(self):
        """Power comes back: a new boot, nothing running, /run empty."""
        self.dying, self.cut_at, self.cut_step, self.die_step = None, None, None, None
        self.die_at, self.cut_when, self.die_when = None, None, None
        for folder in (self.root / "run", self.root / "tmp"):
            shutil.rmtree(folder)
            folder.mkdir()
        self.boot_number += 1
        self.new_boot_id()
        self.mono, self.now = 12.0, self.now + 40
        self.booting, self.queued, self.flash_until = True, set(), None
        self.backend_log = ""
        for state in self.units.values():
            state.update(active=False, started=0.0, entered=0.0)

    def finish_boot(self):
        """The boot goes on after the boot unit: the apps start."""
        self.booting = False
        self.tick(1.0)
        for unit in APP_UNITS:
            self.start_unit(unit)

    def boot(self, apply=True):
        """A whole boot: the boot unit, the apps, and the apply step when the
        boot unit asked for it. Returns the exit codes."""
        self.reboot()
        mark, started = len(self.calls), self.mono
        codes = [self.main("boot")]
        self.boot_calls, self.boot_seconds = self.calls[mark:], self.mono - started
        if isinstance(codes[0], PowerCut):
            return codes
        asked = ["systemctl", "start", "--no-block", BOOT_APPLY_UNIT] in self.boot_calls
        if codes[0] != 0:
            # The unit failed: its ExecStopPost and OnFailure see to the apps
            # and have the apply step go on.
            self.dying, asked = None, True
            self.failsafe()
        self.finish_boot()
        if asked and apply:
            self.tick(2.0)
            codes.append(self.main("run", "--trigger=boot"))
        return codes

    def place(self):
        try:
            tx = json.loads((self.tree / "journal.json").read_text()).get("active")
        except (OSError, ValueError):
            return None
        return f"{tx['state']}:{tx['step']}" if tx else None

    # -- the image and its releases ------------------------------------------

    @property
    def tree(self):
        return self.paths.tree / self.slot

    def install_image(self, revision=BASE_REVISION):
        """An image that can take app releases, freshly installed."""
        self.base_debs = {package: make_deb(package, version) for package, version in BASE_VERSIONS.items()}
        self.paths.base_dir.mkdir(parents=True, exist_ok=True)
        for package, data in self.base_debs.items():
            (self.paths.base_dir / deb_name(package, BASE_VERSIONS[package])).write_bytes(data)
            self.dpkg[package] = ("ii ", BASE_VERSIONS[package])
        self.base_lock = make_lock(PLATFORM, "platform", self.base_debs, revision)
        text = json.dumps(self.base_lock, indent=2) + "\n"
        self.paths.base_lock.write_text(text)
        self.paths.committed_lock.write_text(text)
        self.paths.image_version.write_text(PLATFORM + "\n")
        self.paths.firmware_bin.write_bytes(firmware_image(BASE_VERSIONS[FIRMWARE]))
        return self

    def bundle(self, release, changes=None, revision=BASE_REVISION, payload=None, edit=None, **fields):
        """The mounted bundle of an app release: the base with some packages
        at other versions. `payload` limits which of them the bundle brings,
        `edit` changes the lockfile before it is written, and a keyword such
        as backend={"Depends": "..."} adds control fields to a package."""
        changes = changes or {}
        debs = dict(self.base_debs)
        for package, version in changes.items():
            build = ""
            if isinstance(version, tuple):
                version, build = version
            debs[package] = make_deb(package, version, build, **fields.get(package.split("-", 1)[1].replace("-", "_"), {}))
        lock = make_lock(release, "app", debs, revision)
        if edit:
            edit(lock)
        self.bundles += 1
        mount = self.root / "bundles" / f"{self.bundles}-{release}"
        (mount / "debs").mkdir(parents=True)
        (mount / "app-lock.json").write_text(json.dumps(lock))
        shutil.copy(TOOL, mount / "installer")
        for package in changes if payload is None else payload:
            (mount / "debs" / deb_name(package, lock["apps"][package]["version"])).write_bytes(debs[package])
        return mount

    bundles = 0

    def history_db(self, revision):
        """A shot database at the given revision."""
        self.paths.history_db.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.paths.history_db.unlink()
        connection = sqlite3.connect(self.paths.history_db)
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        if revision is not None:
            connection.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
        connection.commit()
        connection.close()

    def use_slot(self):
        """Have the installer make this slot's folder its own, as its first
        use on a machine does."""
        ctx = tool.Context(self.paths, self.slot, "stage")
        with ctx.journal.locked():
            tool.slot_identity(ctx)
            ctx.journal.read()

    def stage(self, mount, origin="manual", *extra):
        marks = {"usb": self.paths.usb_origin, "hawkbit": self.paths.hawkbit_bundle}
        for mark in marks.values():
            with contextlib.suppress(FileNotFoundError):
                mark.unlink()
        if origin in marks:
            marks[origin].parent.mkdir(parents=True, exist_ok=True)
            marks[origin].write_text("1\n")
        try:
            return self.main(
                "stage", *extra, env={"RAUC_BUNDLE_MOUNT_POINT": str(mount), "RAUC_CURRENT_BOOTNAME": self.slot},
            )
        finally:
            with contextlib.suppress(FileNotFoundError):
                self.paths.usb_origin.unlink()

    def run(self, trigger="manual", *extra, env=None):
        return self.main("run", f"--trigger={trigger}", *extra, env=env)

    def journal(self):
        return json.loads((self.tree / "journal.json").read_text())

    def status(self):
        return json.loads(self.paths.status.read_text())

    def last(self):
        return self.journal()["history"][-1]

    def committed(self):
        return json.loads(self.paths.committed_lock.read_text())

    def versions(self):
        return {package: version for package, (status, version) in self.dpkg.items() if status == "ii "}

    def commands(self, *prefix):
        """The commands run so far that start with the given words."""
        return [call for call in self.calls if call[:len(prefix)] == list(prefix)]


class InstallerTest(unittest.TestCase):
    slot = "A"

    def setUp(self):
        self.machine = None
        self.new_machine()

    def new_machine(self):
        """A freshly installed machine in place of the one the test had."""
        if self.machine is not None:
            self.machine.close()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.machine = Machine(self, Path(folder.name) / "root", self.slot).install_image()
        return self.machine

    def stage(self, release="R1", changes=None, origin="manual", **options):
        """Stage a release; the id of its transaction."""
        machine = self.machine
        mount = machine.bundle(release, {BACKEND: "1.1.0", DIAL: "1.1.0"} if changes is None else changes, **options)
        self.assertEqual(machine.stage(mount, origin), 0, machine.last_output())
        machine.calls.clear()
        machine.events.clear()
        return machine.journal()["staged"]["id"]

    def install(self, release="R1", changes=None, trigger="manual", **options):
        """Stage a release and have a run install it."""
        tx_id = self.stage(release, changes, **options)
        self.assertEqual(self.machine.run(trigger), 0, self.machine.last_output())
        self.assertSettled("applied", release)
        self.machine.calls.clear()
        self.machine.events.clear()
        return tx_id

    def position(self, *prefix, calls=None):
        """Where in the commands run the first one that starts so is."""
        calls = self.machine.calls if calls is None else calls
        for index, call in enumerate(calls):
            if call[:len(prefix)] == list(prefix):
                return index
        self.fail(f"{' '.join(prefix)} was never run")

    def assertSettled(self, state=None, release=None):
        """What every end of an install leaves: no transaction at work, the
        packages of the committed release, nothing masked, the apps running,
        and nothing kept that the journal does not know."""
        machine = self.machine
        journal = machine.journal()
        self.assertIsNone(journal["active"], machine.place())
        if state is not None:
            self.assertEqual(journal["history"][-1]["state"], state, journal["history"][-1].get("error"))
        committed = machine.committed()
        if release is not None:
            self.assertEqual(committed["release"]["version"], release)
        if not journal["history"] or journal["history"][-1]["state"] != "failed":
            for package, entry in committed["apps"].items():
                self.assertEqual(machine.dpkg[package], ("ii ", entry["version"]), package)
            self.assertEqual(
                tool.firmware_bin_version(machine.paths.firmware_bin), committed["apps"][FIRMWARE]["version"],
            )
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit), f"{unit} is masked")
            self.assertTrue(machine.units[unit]["active"], f"{unit} does not run")
        named = {tx["id"] for tx in (journal["staged"],) if tx}
        self.assertEqual({entry.name for entry in (machine.tree / "tx").glob("*")}, named)
        self.assertEqual(list((machine.tree / "incoming").glob("*")), [])
        # The cache holds exactly what the committed release pins and the image does not keep.
        wanted = {
            deb_name(package, entry["version"]) for package, entry in committed["apps"].items()
            if entry["sha256"] != machine.base_lock["apps"][package]["sha256"]
        }
        self.assertEqual({entry.name for entry in (machine.tree / "cache").glob("*")}, wanted)
        self.assertEqual(list(machine.root.rglob("*.tmp")) + list(machine.root.rglob("*.new")), [])


class StageTests(InstallerTest):
    def test_a_release_is_staged_and_nothing_is_installed(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        self.assertEqual(machine.stage(mount, "usb"), 0, machine.last_output())

        journal = machine.journal()
        tx = journal["staged"]
        self.assertIsNone(journal["active"])
        self.assertEqual((tx["state"], tx["step"], tx["origin"], tx["trigger"]), ("staged", None, "usb", None))
        self.assertRegex(tx["id"], r"^1-[0-9a-f]{12}$")
        self.assertTrue(tx["id"].endswith(tx["lock_id"][:12]))
        self.assertEqual(tx["to"]["release"], "R1")
        self.assertEqual(tx["to"]["platform"], PLATFORM)
        self.assertEqual(tx["to"]["apps"][BACKEND]["version"], "1.1.0")
        self.assertEqual(tx["to"]["apps"][BACKEND]["db_revision"], BASE_REVISION)
        self.assertEqual(tx["attempts"], {"install": 0, "verify": 0, "run": 0, "rollback": 0, "delegate": 0})
        self.assertEqual(tx["installer"], {"api": 1, "sha256": sha256(TOOL.read_bytes())})
        self.assertEqual(tx["times"]["staged"], int(machine.now))
        for key in ("from", "observed", "plan", "rollback", "db", "firmware", "services", "baseline", "smoke", "error"):
            self.assertIsNone(tx[key], key)

        folder = machine.tree / "tx" / tx["id"]
        self.assertEqual(
            sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()),
            ["app-lock.json", "debs/meticulous-backend_1.1.0_arm64.deb", "debs/meticulous-dial_1.1.0_arm64.deb",
             "installer"],
        )
        self.assertEqual(stat.S_IMODE((folder / "installer").stat().st_mode), 0o755)
        self.assertEqual((folder / "installer").read_bytes(), TOOL.read_bytes())
        self.assertEqual(json.loads((folder / "app-lock.json").read_text())["release"]["version"], "R1")
        self.assertEqual(list((machine.tree / "incoming").glob("*")), [])
        self.assertEqual((machine.tree / "reserve.bin").stat().st_size, 1 << 20)

        # Nothing was installed, stopped or masked.
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual([call for call in machine.calls if call[0] == "systemctl" and call[1] != "start"], [])
        self.assertEqual(machine.commands("systemctl", "start"), [["systemctl", "start", "--no-block", ATTRIBUTES_UNIT]])
        self.assertEqual(machine.commands("rauc"), [])
        self.assertEqual(machine.events, ["staged"])

        status = machine.status()
        self.assertEqual((status["state"], status["step"], status["slot"]), ("staged", None, "A"))
        self.assertEqual((status["capable"], status["release"], status["release_match"]), (True, PLATFORM, True))
        self.assertIsNone(status["blocked"])
        shown = status["transaction"]
        self.assertEqual((shown["id"], shown["origin"], shown["to_release"], shown["from_release"]),
                         (tx["id"], "usb", "R1", PLATFORM))
        self.assertEqual(shown["changes"], [
            {"package": BACKEND, "from": "1.0.0", "to": "1.1.0"}, {"package": DIAL, "from": "1.0.0", "to": "1.1.0"},
        ])
        self.assertEqual(shown["restarts"], [BACKEND_UNIT, DIAL_UNIT])
        self.assertEqual(stat.S_IMODE(machine.paths.status.stat().st_mode), 0o644)

        outcome = json.loads(machine.paths.last_stage.read_text())
        self.assertEqual((outcome["exit_code"], outcome["reason"], outcome["release"], outcome["origin"]),
                         (0, "ok", "R1", "usb"))
        self.assertEqual(outcome["at"], int(machine.now))

        # The tree is hidden from a factory reset, private, and split by slot.
        self.assertTrue(machine.paths.tree.name.startswith("."))
        self.assertEqual(machine.paths.tree.parent, machine.paths.user)
        self.assertEqual(stat.S_IMODE(machine.paths.tree.stat().st_mode), 0o700)
        marker = json.loads((machine.tree / "slot.json").read_text())
        self.assertEqual(marker["token"], machine.paths.slot_token.read_text().strip())
        self.assertRegex(marker["token"], r"^[0-9a-f]{32}$")
        self.assertEqual(marker["platform"], PLATFORM)
        self.assertEqual(json.loads(machine.paths.booted.read_text())["slot"], "A")
        for line in machine.last_output().splitlines():
            self.assertTrue(line.startswith("app-update: "), line)


    # -- refusals: what RAUC passes on as "Child process exited with code N" --

    def assertRefused(self, result, code, reason, staged=None, versions=None):
        machine = self.machine
        self.assertEqual(result, code, machine.last_output())
        self.assertIn(f"app-update: REFUSED {reason}: ", machine.last_output())
        outcome = json.loads(machine.paths.last_stage.read_text())
        self.assertEqual((outcome["exit_code"], outcome["reason"]), (code, reason))
        self.assertTrue(outcome["message"])
        self.assertEqual(machine.events[-1:], ["stage_refused"])
        # A refusal changes nothing else.
        self.assertEqual(machine.versions(), dict(BASE_VERSIONS, **(versions or {})))
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        journal_file = machine.tree / "journal.json"
        journal = json.loads(journal_file.read_text()) if journal_file.exists() else {"staged": None, "active": None}
        self.assertEqual((journal["staged"] or {}).get("id"), staged)
        self.assertIsNone(journal["active"])
        self.assertEqual([entry.name for entry in (machine.tree / "tx").glob("*")], [staged] if staged else [])
        self.assertEqual(list((machine.tree / "incoming").glob("*")), [])

    def refuse(self, code, reason, changes=None, origin="manual", versions=None, **options):
        mount = self.machine.bundle("R1", {BACKEND: "1.1.0"} if changes is None else changes, **options)
        self.assertRefused(self.machine.stage(mount, origin), code, reason, versions=versions)

    def test_exit_2_without_the_environment_of_a_rauc_handler(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        for env in ({}, {"RAUC_BUNDLE_MOUNT_POINT": str(mount)}, {"RAUC_CURRENT_BOOTNAME": "A"},
                    {"RAUC_BUNDLE_MOUNT_POINT": str(mount / "nowhere"), "RAUC_CURRENT_BOOTNAME": "A"}):
            self.assertEqual(machine.main("stage", env=env), 2)
            self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "usage")
            self.assertEqual(machine.events[-1], "stage_refused")
        self.assertEqual(machine.main("stage", "--no-such-option"), 2)
        self.assertEqual(machine.main("fly"), 2)
        self.assertEqual(machine.main(), 2)
        self.assertFalse(machine.paths.tree.exists())

    def test_exit_1_for_an_error_nobody_foresaw(self):
        mount = self.machine.bundle("R1", {BACKEND: "1.1.0"})
        with mock.patch.object(tool, "assess", side_effect=RuntimeError("boom")):
            self.assertRefused(self.machine.stage(mount), 1, "internal")

    def test_exit_20_on_a_machine_that_cannot_take_app_releases(self):
        def no_deb(machine):
            (machine.paths.base_dir / deb_name(DIAL, "1.0.0")).unlink()

        def short_deb(machine):
            (machine.paths.base_dir / deb_name(DIAL, "1.0.0")).write_bytes(b"short")

        def schema_1(machine):
            lock = dict(machine.base_lock, schema=1)
            machine.paths.base_lock.write_text(json.dumps(lock))

        def no_lock(machine):
            machine.paths.base_lock.unlink()

        def no_revision(machine):
            machine.base_lock["apps"][BACKEND]["db_revision"] = None
            machine.paths.base_lock.write_text(json.dumps(machine.base_lock))

        def unpackaged(machine):
            machine.base_lock["apps"][WEB_UI]["packaged"] = False
            machine.paths.base_lock.write_text(json.dumps(machine.base_lock))

        def other_platform(machine):
            machine.paths.image_version.write_text("2026M1701-nightly\n")

        def old_launcher(machine):
            machine.launcher_api = [0]

        def no_launcher(machine):
            machine.launcher_api = "nonsense"

        def no_dpkg_deb(machine):
            machine.cmd_dpkg_deb = None

        for spoil in (no_deb, short_deb, schema_1, no_lock, no_revision, unpackaged, other_platform, old_launcher,
                      no_launcher, no_dpkg_deb):
            with self.subTest(spoil.__name__):
                spoil(self.new_machine())
                self.refuse(20, "not_capable")

    def test_exit_21_for_a_release_of_another_platform(self):
        self.refuse(21, "platform_mismatch", edit=lambda lock: lock["image"].update(version="2026M1701-nightly"))
        self.assertIn("2026M1701-nightly", json.loads(self.machine.paths.last_stage.read_text())["message"])
        # White space around either version is not a difference.
        self.new_machine().paths.image_version.write_text(f"  {PLATFORM}\n\n")
        mount = self.machine.bundle("R1", {BACKEND: "1.1.0"}, edit=lambda lock: lock["image"].update(version=PLATFORM + "\n"))
        self.assertEqual(self.machine.stage(mount), 0, self.machine.last_output())

    def test_exit_22_for_a_lockfile_that_cannot_be_used(self):
        def drop(key):
            return lambda lock: lock["apps"].pop(key)

        def entry(package, **values):
            return lambda lock: lock["apps"][package].update(values)

        edits = {
            "not an app release": lambda lock: lock["release"].update(kind="platform"),
            "no release": lambda lock: lock.pop("release"),
            "a release name with a space": lambda lock: lock["release"].update(version="R 1"),
            "no platform": lambda lock: lock.pop("image"),
            "an app missing": drop(PLOTTER_UI),
            "an app too many": lambda lock: lock["apps"].update({"meticulous-extra": dict(lock["apps"][DIAL])}),
            "an unpackaged app": entry(WEB_UI, packaged=False),
            "an app that is not installed": entry(WEB_UI, installed=False),
            "no version": entry(DIAL, version=""),
            "a foreign architecture": entry(DIAL, architecture="amd64"),
            "a short sha256": entry(DIAL, sha256="abc"),
            "no size": entry(DIAL, size=0),
            "a database revision that is none": entry(BACKEND, db_revision="latest"),
            "schema 1": lambda lock: lock.update(schema=1),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                self.new_machine()
                self.refuse(22, "lock_invalid", edit=edit)

    def test_exit_22_for_a_bundle_that_is_not_what_its_lockfile_says(self):
        def no_lock(mount):
            (mount / "app-lock.json").unlink()

        def not_json(mount):
            (mount / "app-lock.json").write_text("{")

        def not_an_object(mount):
            (mount / "app-lock.json").write_text("[]")

        def other_content(mount):
            file = mount / "debs" / deb_name(BACKEND, "1.1.0")
            file.write_bytes(file.read_bytes()[:-1] + b"y")

        def other_size(mount):
            file = mount / "debs" / deb_name(BACKEND, "1.1.0")
            file.write_bytes(file.read_bytes() + b"y")

        def unlisted(mount):
            (mount / "debs" / "meticulous-extra_1.0_arm64.deb").write_bytes(make_deb("meticulous-extra", "1.0"))

        def base_name(mount):
            # A package of the lockfile under another name than its pin gives it.
            (mount / "debs" / deb_name(BACKEND, "1.1.0")).rename(mount / "debs" / "meticulous-backend.deb")

        def folder(mount):
            (mount / "debs" / "more").mkdir()

        for spoil in (no_lock, not_json, not_an_object, other_content, other_size, unlisted, base_name, folder):
            with self.subTest(spoil.__name__):
                mount = self.new_machine().bundle("R1", {BACKEND: "1.1.0"})
                spoil(mount)
                self.assertRefused(self.machine.stage(mount), 22, "lock_invalid")

    def test_exit_22_for_a_package_whose_control_fields_are_not_its_pin(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        # The very file the lockfile pins, by size and sha256, under the
        # version the lockfile gives it: but the package says it is 1.1.0.
        lock = json.loads((mount / "app-lock.json").read_text())
        lock["apps"][BACKEND]["version"] = "1.2.0"
        (mount / "app-lock.json").write_text(json.dumps(lock))
        (mount / "debs" / deb_name(BACKEND, "1.1.0")).rename(mount / "debs" / deb_name(BACKEND, "1.2.0"))
        self.assertRefused(machine.stage(mount), 22, "lock_invalid")
        self.assertIn("not the package its name says", machine.last_output())

    def test_exit_29_for_a_lockfile_newer_than_the_installer(self):
        self.refuse(29, "unsupported", edit=lambda lock: lock.update(schema=3))

    def test_exit_23_when_a_pinned_package_has_no_source(self):
        self.refuse(23, "source_missing", payload=[])
        self.assertIn(BACKEND, json.loads(self.machine.paths.last_stage.read_text())["message"])

    def test_exit_24_without_room(self):
        self.machine.free_user = (33 << 20) + 100
        self.refuse(24, "no_space")
        self.new_machine().free_root = (64 << 20) + 100
        self.refuse(24, "no_space")
        # The package is copied to the data partition and unpacked on the root.
        machine = self.new_machine()
        machine.free_user = (33 << 20) + (1 << 20)
        machine.free_root = (64 << 20) + (1 << 20)
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0"})), 0, machine.last_output())

    def test_exit_24_and_28_when_the_copy_fails(self):
        machine = self.machine

        def full(source, target, mode=0o644):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(tool, "fs_copy", full):
            self.refuse(24, "no_space")
        real, copies = tool.fs_copy, []

        def torn(source, target, mode=0o644):
            copies.append(Path(target).name)
            real(source, target, mode)
            if Path(target).suffix == ".deb":
                Path(target).write_bytes(b"torn")

        machine = self.new_machine()
        with mock.patch.object(tool, "fs_copy", torn):
            self.refuse(28, "io_error")
        self.assertEqual(copies.count(deb_name(BACKEND, "1.1.0")), 2, "a copy that does not verify is tried once more")

        def broken(source, target, mode=0o644):
            raise OSError(errno.EIO, "Input/output error")

        self.new_machine()
        with mock.patch.object(tool, "fs_copy", broken):
            self.refuse(28, "io_error")

    def test_exit_25_when_a_dependency_cannot_hold(self):
        cases = {
            "a package that is not installed": {"Depends": "libfoo"},
            "a newer version than is installed": {"Depends": "libc6 (>= 3.0)"},
            "a pre-dependency": {"Pre-Depends": "libfoo (>= 1)"},
            "an app at another version than the release pins": {"Depends": "meticulous-dial (>= 2.0)"},
            "a conflict with an installed package": {"Conflicts": "postfix"},
            "a break of an installed version": {"Breaks": "libc6 (<< 3.0)"},
            "a conflict with something an installed package provides": {"Conflicts": "mail-transport-agent"},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                self.new_machine()
                self.refuse(25, "depends", backend=fields)

    def test_dependencies_that_hold(self):
        fields = {
            "Depends": "libc6 (>= 2.30), meticulous-dial (= 1.1.0) | libfoo, mail-transport-agent, "
                       "libbar [amd64] <!nocheck>, libc6:arm64 (<< 3)",
            "Pre-Depends": "libc6",
            "Conflicts": "libfoo, libc6 (<< 2.0)",
            "Breaks": "meticulous-dial (<< 1.1.0), meticulous-backend (<< 0.5)",
        }
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"}, backend=fields)
        self.assertEqual(machine.stage(mount), 0, machine.last_output())

    def test_the_dependency_grammar(self):
        self.assertEqual(tool.parse_relations(None), [])
        self.assertEqual(tool.parse_relations("  "), [])
        self.assertEqual(
            tool.parse_relations("a, b:any (>= 1.2~rc1) | c-d+e.f (<<2), g(=1:2.0-3) ,"),
            [[("a", None, None)], [("b", ">=", "1.2~rc1"), ("c-d+e.f", "<<", "2")], [("g", "=", "1:2.0-3")]],
        )
        # What the parser does not understand is left to dpkg.
        self.assertEqual(tool.parse_relations("a [arm64], b (> 1), ${misc:Depends}"), [[None], [None], [None]])

    def test_exit_26_when_the_backend_would_change_across_a_database_revision(self):
        self.machine.history_db("0123456789ab")
        self.refuse(26, "db_revision")
        # A release without a revision for its backend is as different.
        self.new_machine().history_db(BASE_REVISION)
        self.refuse(26, "db_revision", revision=None)
        # A database nobody can make sense of is a reason too.
        machine = self.new_machine()
        machine.paths.history_db.parent.mkdir(parents=True)
        connection = sqlite3.connect(machine.paths.history_db)
        connection.execute("CREATE TABLE alembic_version (other TEXT)")
        connection.commit()
        connection.close()
        self.refuse(26, "db_revision")

    def test_the_database_gate_lets_these_through(self):
        def staged(prepare, changes=None, **options):
            machine = self.new_machine()
            prepare(machine)
            mount = machine.bundle("R1", {BACKEND: "1.1.0"} if changes is None else changes, **options)
            self.assertEqual(machine.stage(mount), 0, machine.last_output())

        staged(lambda machine: machine.history_db(BASE_REVISION))
        staged(lambda machine: None)                                            # no database yet
        staged(lambda machine: machine.history_db(None))                        # no row
        staged(lambda machine: machine.history_db("0123456789ab"), {DIAL: "1.1.0"})   # the backend stays

        def garbage(machine):
            machine.paths.history_db.parent.mkdir(parents=True)
            machine.paths.history_db.write_bytes(b"this is not a database, " * 100)

        def no_table(machine):
            machine.paths.history_db.parent.mkdir(parents=True)
            sqlite3.connect(machine.paths.history_db).close()

        staged(garbage)
        staged(no_table)

    def test_a_locked_database_is_no_reason_to_refuse_a_stage(self):
        machine = self.machine
        machine.history_db("0123456789ab")
        holder = sqlite3.connect(machine.paths.history_db, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        self.addCleanup(holder.close)
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        with mock.patch.object(tool, "DB_TIMEOUT", 0.05):
            self.assertEqual(machine.stage(mount), 0, machine.last_output())
            with self.assertRaises(tool.DbBusy):
                tool.db_revision(machine.paths)
        holder.execute("ROLLBACK")
        self.assertEqual(tool.db_revision(machine.paths), "0123456789ab")

    def release_on_another_revision(self):
        """The machine runs a release whose backend is neither the image's
        nor kept anywhere, on a database the image's backend cannot use."""
        machine = self.machine
        debs = dict(machine.base_debs)
        debs[BACKEND] = make_deb(BACKEND, "1.0.5")
        machine.paths.committed_lock.write_text(json.dumps(make_lock("R0", "app", debs, "0123456789ab")))
        machine.dpkg[BACKEND] = ("ii ", "1.0.5")
        machine.history_db("0123456789ab")

    def test_exit_27_when_there_would_be_no_way_back(self):
        self.release_on_another_revision()
        self.refuse(27, "rollback_impossible", revision="0123456789ab", versions={BACKEND: "1.0.5"})

    def test_a_way_back_is_enough(self):
        # The release it came from is in the cache: that is the way back.
        self.release_on_another_revision()
        machine = self.machine
        machine.use_slot()
        (machine.tree / "cache").mkdir(parents=True)
        (machine.tree / "cache" / deb_name(BACKEND, "1.0.5")).write_bytes(make_deb(BACKEND, "1.0.5"))
        mount = machine.bundle("R1", {BACKEND: "1.1.0"}, revision="0123456789ab")
        self.assertEqual(machine.stage(mount, "manual", "--dry-run"), 0, machine.last_output())
        self.assertIn("back to from (R0)", machine.last_output())
        # Without a database the image's own backend makes its own.
        self.new_machine()
        self.release_on_another_revision()
        self.machine.paths.history_db.unlink()
        mount = self.machine.bundle("R1", {BACKEND: "1.1.0"}, revision="0123456789ab")
        self.assertEqual(self.machine.stage(mount, "manual", "--dry-run"), 0, self.machine.last_output())
        self.assertIn(f"back to base ({PLATFORM})", self.machine.last_output())

    def test_exit_31_when_the_stage_runs_past_its_deadline(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        seen = []

        def slow(argv):
            if argv[0] == "dpkg-deb" and "-f" in argv and not seen:
                seen.append(argv)
                time.sleep(5)  # for real: the deadline is a real alarm

        machine.on_command = slow
        started = time.monotonic()
        with mock.patch.object(tool, "STAGE_DEADLINE", 1):
            self.assertRefused(machine.stage(mount), 31, "timeout")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(signal.alarm(0), 0, "no alarm is left behind")

    def test_a_deadline_during_the_copy_leaves_nothing_behind(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        real = tool.fs_copy

        def late(source, target, mode=0o644):
            real(source, target, mode)
            if Path(target).name == deb_name(BACKEND, "1.1.0"):
                raise tool.StageTimeout()

        with mock.patch.object(tool, "fs_copy", late):
            self.assertRefused(machine.stage(mount), 31, "timeout")

    def test_exit_31_when_the_journal_stays_locked(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        machine.paths.run_dir.mkdir(parents=True)
        holder = os.open(machine.paths.journal_lock, os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        before = machine.mono
        self.assertEqual(machine.stage(mount), 31, machine.last_output())
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "timeout")
        self.assertEqual(machine.events, ["stage_refused"])
        self.assertGreaterEqual(machine.mono - before, 30)
        self.assertLess(machine.mono - before, 40)
        fcntl.flock(holder, fcntl.LOCK_UN)
        self.assertEqual(machine.stage(mount), 0, machine.last_output())

    # -- where a pinned package comes from -----------------------------------

    def test_the_order_of_sources(self):
        machine = self.machine
        paths = machine.paths
        cache, payload = machine.tree / "cache", machine.root / "payload"
        cache.mkdir(parents=True)
        payload.mkdir()
        data = make_deb(DIAL, "1.1.0")
        pin = tool.pins_of(make_lock("R1", "app", dict(machine.base_debs, **{DIAL: data})))[DIAL]
        base_pin = tool.pins_of(machine.base_lock)[DIAL]
        name = deb_name(DIAL, "1.1.0")
        observed = {DIAL: {"status": "ii ", "version": "1.1.0"}}

        def resolve(pin, held, observed=observed, package=DIAL, stamped=None):
            return tool.resolve_source(paths, cache, payload, package, pin, held, observed, stamped)

        self.assertIsNone(resolve(pin, base_pin))
        (paths.base_dir / name).write_bytes(data)
        self.assertEqual(resolve(pin, base_pin), ("install", "base", paths.base_dir / name))
        (cache / name).write_bytes(data)
        self.assertEqual(resolve(pin, base_pin), ("install", "cache", cache / name))
        (payload / name).write_bytes(data)
        self.assertEqual(resolve(pin, base_pin), ("install", "payload", payload / name))
        # Installed: only when the committed release pins this very file and dpkg has it sound.
        self.assertEqual(resolve(pin, pin), ("skip", "installed", None))
        self.assertEqual(resolve(pin, dict(pin, sha256="0" * 64))[1], "payload", "another build of the same version")
        self.assertEqual(resolve(pin, pin, {DIAL: {"status": "iF ", "version": "1.1.0"}})[1], "payload")
        self.assertEqual(resolve(pin, pin, {DIAL: {"status": "ii ", "version": "1.0.0"}})[1], "payload")
        self.assertEqual(resolve(pin, None)[1], "payload", "no committed lock")

        # A file that is not what its name says is passed over, and removed
        # from the cache unless the committed release pins it.
        (payload / name).write_bytes(b"other")
        self.assertEqual(resolve(pin, base_pin)[1], "cache")
        (cache / name).write_bytes(b"other")
        self.assertEqual(resolve(pin, pin, {DIAL: {"status": "iF ", "version": "1.1.0"}})[1], "base")
        self.assertTrue((cache / name).exists(), "pinned by the committed release")
        self.assertEqual(resolve(pin, base_pin)[1], "base")
        self.assertFalse((cache / name).exists())

    def test_firmware_is_installed_only_when_its_file_carries_the_pin(self):
        machine = self.machine
        pin = tool.pins_of(machine.base_lock)[FIRMWARE]
        observed = {FIRMWARE: {"status": "ii ", "version": pin["version"]}}

        def resolve(stamped):
            return tool.resolve_source(machine.paths, machine.tree / "cache", None, FIRMWARE, pin, pin, observed, stamped)

        self.assertEqual(resolve(pin["version"]), ("skip", "installed", None))
        # The backend's upload endpoint rewrites the files behind dpkg's back.
        self.assertEqual(resolve("0.2.99")[:2], ("install", "base"))
        self.assertEqual(resolve(None)[:2], ("install", "base"))

    def test_a_set_the_committed_release_does_not_name_is_installed_again(self):
        # Installed by hand: dpkg has the version the release pins, but nobody checked that build.
        machine = self.machine
        machine.dpkg[DIAL] = ("ii ", "1.1.0")
        self.assertEqual(machine.stage(machine.bundle("R1", {DIAL: "1.1.0"}), "manual", "--dry-run"), 0)
        self.assertIn(f"plan: {DIAL} install from payload", machine.last_output())
        self.assertIn(f"plan: {BACKEND} skip from installed", machine.last_output())
        self.assertFalse(machine.paths.last_stage.exists(), "a dry run leaves no trace")
        self.assertEqual(machine.events, [])
        self.assertIsNone(machine.journal()["staged"])
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])

    def test_reading_the_firmware_version(self):
        path = self.machine.root / "firmware.bin"
        path.write_bytes(firmware_image("0.2.24-491-g7220545c"))
        self.assertEqual(tool.firmware_bin_version(path), "0.2.24-491-g7220545c")
        for data in (b"", b"\xe9", b"not an image at all, but long enough to be one", firmware_image("1")[:100],
                     firmware_image("1").replace(struct.pack("<I", 0xABCD5432), b"\0\0\0\0"),
                     firmware_image("\xff\xfe")):
            path.write_bytes(data if isinstance(data, bytes) else data.encode("latin-1"))
            self.assertIsNone(tool.firmware_bin_version(path))
        self.assertIsNone(tool.firmware_bin_version(self.machine.root / "missing.bin"))

    # -- nothing to do, and taking the place of what waits -------------------

    def test_the_same_release_again_is_already_staged(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        self.assertEqual(machine.stage(mount, "hawkbit"), 0)
        before = machine.journal()
        machine.calls.clear()
        self.assertEqual(machine.stage(mount, "usb"), 0)
        after = machine.journal()
        self.assertEqual((after["seq"], after["staged"]), (before["seq"], before["staged"]))
        self.assertEqual(after["staged"]["origin"], "hawkbit")
        outcome = json.loads(machine.paths.last_stage.read_text())
        self.assertEqual((outcome["exit_code"], outcome["reason"], outcome["origin"]), (0, "already_staged", "usb"))
        self.assertEqual(machine.events, ["staged", "stage_noop"])
        self.assertNotIn("REFUSED", machine.last_output())

    def test_a_newer_release_takes_the_place_of_the_one_that_waits(self):
        machine = self.machine
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0"})), 0)
        first = machine.journal()["staged"]
        self.assertEqual(machine.stage(machine.bundle("R2", {BACKEND: "1.2.0"})), 0)
        journal = machine.journal()
        second = journal["staged"]
        self.assertEqual((second["to"]["release"], journal["seq"]), ("R2", 2))
        self.assertTrue(second["id"].startswith("2-"))
        gone = journal["history"][-1]
        self.assertEqual((gone["id"], gone["state"], gone["error"]["reason"]), (first["id"], "superseded", "newer_bundle"))
        self.assertEqual([entry.name for entry in (machine.tree / "tx").glob("*")], [second["id"]])
        self.assertEqual(machine.status()["transaction"]["id"], second["id"])

    def test_delivering_the_installed_release_recalls_the_one_that_waits(self):
        machine = self.machine
        self.assertEqual(machine.stage(machine.bundle("R2", {BACKEND: "1.2.0"})), 0)
        waiting = machine.journal()["staged"]["id"]
        machine.events.clear()
        machine.calls.clear()
        # The release the machine runs, delivered again: here the image's own pins under a release name.
        installed = machine.bundle("R0")
        machine.paths.committed_lock.write_text((installed / "app-lock.json").read_text())
        self.assertEqual(machine.stage(installed, "hawkbit"), 0, machine.last_output())
        journal = machine.journal()
        self.assertIsNone(journal["staged"])
        gone = journal["history"][-1]
        self.assertEqual((gone["id"], gone["state"], gone["error"]["reason"]), (waiting, "superseded", "recalled"))
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "already_installed")
        self.assertEqual(machine.events, ["stage_noop"])
        self.assertEqual(machine.status()["state"], "superseded")
        self.assertIn(["systemctl", "start", "--no-block", ATTRIBUTES_UNIT], machine.calls)
        # Nothing waits any more: the next trigger installs nothing.
        self.assertEqual(machine.run("timer"), 0)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_the_installed_release_is_not_installed_when_dpkg_disagrees(self):
        machine = self.machine
        installed = machine.bundle("R0")
        machine.paths.committed_lock.write_text((installed / "app-lock.json").read_text())
        machine.dpkg[WATCHER] = ("ii ", "0.9.0")
        self.assertEqual(machine.stage(installed), 0)
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "ok")
        self.assertEqual(machine.journal()["staged"]["to"]["release"], "R0")
        # Nor when the firmware file was rewritten behind dpkg's back.
        machine = self.new_machine()
        installed = machine.bundle("R0")
        machine.paths.committed_lock.write_text((installed / "app-lock.json").read_text())
        machine.paths.firmware_bin.write_bytes(firmware_image("9.9.9"))
        self.assertEqual(machine.stage(installed), 0)
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "ok")

    def claim(self):
        """Make the staged transaction the one a run is installing."""
        machine = self.machine
        journal = machine.journal()
        journal["active"], journal["staged"] = journal["staged"], None
        journal["active"].update(state="applying", step="prepare")
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        return journal["active"]

    def test_delivering_the_release_being_installed_recalls_the_one_that_waits(self):
        machine = self.machine
        first = machine.bundle("R1", {BACKEND: "1.1.0"})
        self.assertEqual(machine.stage(first), 0)
        active = self.claim()
        self.assertEqual(machine.stage(machine.bundle("R2", {BACKEND: "1.2.0"})), 0)
        waiting = machine.journal()["staged"]["id"]
        self.assertEqual(machine.stage(first), 0)
        journal = machine.journal()
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "already_staged")
        self.assertEqual(journal["active"]["id"], active["id"])
        self.assertIsNone(journal["staged"])
        self.assertEqual((journal["history"][-1]["id"], journal["history"][-1]["error"]["reason"]), (waiting, "recalled"))
        self.assertEqual([entry.name for entry in (machine.tree / "tx").glob("*")], [active["id"]])

    def test_the_installed_release_is_staged_while_another_is_being_installed(self):
        # "Already installed" may not be true any more once that install is done.
        machine = self.machine
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0"})), 0)
        self.claim()
        installed = machine.bundle("R0")
        machine.paths.committed_lock.write_text((installed / "app-lock.json").read_text())
        self.assertEqual(machine.stage(installed), 0)
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "ok")
        self.assertEqual(machine.journal()["staged"]["to"]["release"], "R0")

    def test_a_release_that_failed_twice_is_refused_from_hawkbit_only(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        self.assertEqual(machine.stage(mount, "hawkbit"), 0)
        journal = machine.journal()
        lock_id = journal["staged"]["lock_id"]

        def failed(count):
            journal = machine.journal()
            journal["staged"] = None
            journal["bad"] = {lock_id: {"count": count, "last": 1, "release": "R1"}}
            (machine.tree / "journal.json").write_text(json.dumps(journal))
            shutil.rmtree(machine.tree / "tx")

        failed(1)
        self.assertEqual(machine.stage(mount, "hawkbit"), 0)
        failed(2)
        self.assertRefused(machine.stage(mount, "hawkbit"), 30, "known_bad")
        # A person with a stick, or at a shell, may try as often as they like.
        self.assertEqual(machine.stage(mount, "usb"), 0)
        self.assertEqual(machine.journal()["staged"]["origin"], "usb")
        failed(2)
        self.assertEqual(machine.stage(mount, "manual"), 0)
        # And another release is none of this one's business.
        failed(2)
        self.assertEqual(machine.stage(machine.bundle("R2", {BACKEND: "1.2.0"}), "hawkbit"), 0)

    def test_where_a_bundle_came_from(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        for origin in ("usb", "hawkbit", "manual"):
            self.assertEqual(machine.stage(mount, origin, "--dry-run"), 0)
        # The stick's mark counts before the file hawkBit's client leaves around.
        machine.paths.hawkbit_bundle.write_text("x")
        machine.paths.usb_origin.write_text("1\n")
        self.assertEqual(machine.main("stage", env={"RAUC_BUNDLE_MOUNT_POINT": str(mount), "RAUC_CURRENT_BOOTNAME": "A"}), 0)
        self.assertEqual(machine.journal()["staged"]["origin"], "usb")

    def test_what_failed_at_boot_is_kept_for_an_install_before_the_apps_run(self):
        machine = self.machine
        machine.paths.boot_smoke.write_text(json.dumps({
            "boot_smoke_status": "fail", "boot_smoke_failed_checks": "dial_home_ready,esp32_responding,other",
            "boot_smoke_at": "2026-12-07T10:00:00.123456+00:00",
        }))
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0"})), 0)
        self.assertEqual(
            machine.journal()["staged"]["stage_baseline"],
            {"failed_checks": ["dial_home_ready", "esp32_responding"], "at": 1796637600},
        )

    # -- what is copied, and how ---------------------------------------------

    def test_a_staged_release_carries_every_package_the_image_does_not_keep(self):
        machine = self.machine
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})), 0)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        cached = machine.tree / "cache" / deb_name(BACKEND, "1.1.0")
        # R2 pins R1's backend without bringing it, the image's own Dial, and a new watcher.
        mount = machine.bundle("R2", {BACKEND: "1.1.0", WATCHER: "1.2.0"}, payload=[WATCHER])
        self.assertEqual(machine.stage(mount), 0, machine.last_output())
        folder = machine.tree / "tx" / machine.journal()["staged"]["id"] / "debs"
        self.assertEqual(sorted(entry.name for entry in folder.glob("*")),
                         [deb_name(BACKEND, "1.1.0"), deb_name(WATCHER, "1.2.0")])
        # From the cache by hardlink: a commit in between cannot take it away, and it costs no room.
        self.assertEqual((folder / deb_name(BACKEND, "1.1.0")).stat().st_ino, cached.stat().st_ino)
        self.assertEqual((folder / deb_name(WATCHER, "1.2.0")).stat().st_nlink, 1)

    def test_a_power_cut_at_any_point_of_a_stage_leaves_all_or_nothing(self):
        cut = on_record = 0
        while True:
            cut += 1
            machine = self.new_machine()
            mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
            machine.cut_at = cut
            result = machine.stage(mount, "usb")
            if not isinstance(result, PowerCut):
                self.assertEqual(result, 0)
                break
            with self.subTest(cut=cut, at=str(result)):
                journal_file = machine.tree / "journal.json"
                staged = json.loads(journal_file.read_text())["staged"] if journal_file.exists() else None
                if staged is not None:
                    # On record means complete: every file is there and is what the lockfile pins.
                    folder = machine.tree / "tx" / staged["id"]
                    self.assertEqual((folder / "installer").read_bytes(), TOOL.read_bytes())
                    for package in (BACKEND, DIAL):
                        self.assertTrue(tool.verified(folder / "debs" / deb_name(package, "1.1.0"), staged["to"]["apps"][package]))
                    on_record += 1
                self.assertEqual(machine.versions(), BASE_VERSIONS)
                codes = machine.boot()
                self.assertEqual(set(codes), {0}, machine.last_output())
                self.assertEqual(list((machine.tree / "incoming").glob("*")), [])
                if staged is None:
                    # Nothing was on record, so nothing is kept, and RAUC never
                    # reported success: the stick is plugged in again, or
                    # hawkBit's client runs its open action again.
                    self.assertEqual(len(codes), 1)
                    self.assertEqual(list((machine.tree / "tx").glob("*")), [])
                    self.assertEqual(machine.versions(), BASE_VERSIONS)
                    self.assertEqual(machine.stage(mount, "usb"), 0, machine.last_output())
                    self.assertEqual(machine.run(), 0, machine.last_output())
                # A release on record was installed by the boot that followed.
                self.assertSettled("applied", "R1")
        self.assertGreater(cut, 20)
        self.assertGreater(on_record, 3)

    def test_what_a_dead_handler_left_is_removed_unless_one_still_works_on_it(self):
        machine = self.machine
        self.assertEqual(machine.stage(machine.bundle("R1", {BACKEND: "1.1.0"})), 0)
        incoming = machine.tree / "incoming"
        (incoming / "dead" / "debs").mkdir(parents=True)
        (incoming / "dead" / ".lock").write_text("")
        (incoming / "alive").mkdir()
        holder = os.open(incoming / "alive" / ".lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        (machine.tree / "tx" / "9-000000000000").mkdir()
        self.assertEqual(machine.run(), 0)
        self.assertEqual([entry.name for entry in incoming.glob("*")], ["alive"])
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])


class ApplyTests(InstallerTest):
    def test_a_staged_release_is_installed_checked_and_committed(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"})
        self.assertEqual(machine.stage(mount, "usb"), 0, machine.last_output())
        tx_id = machine.journal()["staged"]["id"]
        machine.calls.clear()
        machine.events.clear()
        markers = []
        machine.on_command = lambda argv: markers.append(
            (machine.paths.dial_ready.exists(), machine.paths.dial_home_ready.exists())
        ) if argv == ["systemctl", "restart", DIAL_UNIT] else None

        self.assertEqual(machine.run("dial"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.versions(), dict(BASE_VERSIONS, **{BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"}))
        self.assertEqual(machine.paths.committed_lock.read_text(), (mount / "app-lock.json").read_text())

        # The release's own copy did the work, under the launcher's lock.
        folder = machine.tree / "tx" / tx_id
        self.assertEqual(len(machine.spawned), 1)
        spawned = machine.spawned[0]
        self.assertEqual(spawned[:6], [tool.PYTHON, "-I", str(folder / "installer"), "run", "--delegated", "--trigger=dial"])
        self.assertRegex(spawned[6], r"^--lock-fd=\d+$")
        self.assertEqual(spawned[7], "--budget=4500")

        # dpkg ran once, with the units masked and the backend down, backend first.
        installs = machine.commands("dpkg", "--force-confold")
        self.assertEqual(len(installs), 1)
        self.assertEqual(
            [Path(file).name for file in installs[0][4:]],
            [deb_name(BACKEND, "1.1.0"), deb_name(DIAL, "1.1.0"), deb_name(WATCHER, "1.1.0")],
        )
        for file in installs[0][4:]:
            self.assertEqual(Path(file).parent, folder / "debs")
        order = [
            self.position("systemctl", "mask", "--runtime", *APP_UNITS),
            self.position("systemctl", "show", "-p", "LoadState", "--value", WATCHER_UNIT),
            self.position("systemctl", "stop", BACKEND_UNIT),
            self.position("dpkg", "--force-confold"),
            self.position("systemctl", "unmask", "--runtime", *APP_UNITS),
            self.position("systemctl", "daemon-reload"),
            self.position("systemctl", "restart", DIAL_UNIT),
            self.position("systemctl", "reset-failed", RAUC_UNIT),
            self.position("systemctl", "restart", WATCHER_UNIT),
            self.position("systemctl", "reset-failed", BACKEND_UNIT),
            self.position("systemctl", "start", BACKEND_UNIT),
            self.position("busctl", "--system", "emit"),
        ]
        self.assertEqual(order[:-1], sorted(order[:-1]))
        self.assertNotIn(["postinst", "systemctl", "restart", DIAL_UNIT], machine.calls, "the mask keeps dpkg from it")
        self.assertEqual(markers, [(False, False)], "the Dial's markers are stale from the restart on")
        for unit in APP_UNITS:
            self.assertEqual(len(machine.commands("systemctl", "restart", unit)), 0 if unit == BACKEND_UNIT else 1)
        self.assertEqual(len(machine.commands("systemctl", "start", BACKEND_UNIT)), 1)
        self.assertEqual(machine.commands("systemctl", "start", RAUC_UNIT), [])
        self.assertEqual(machine.commands("systemctl", "restart", "--no-block", SMOKE_UNIT), [])
        self.assertEqual(machine.commands("systemctl", "start", "--no-block", ATTRIBUTES_UNIT),
                         [["systemctl", "start", "--no-block", ATTRIBUTES_UNIT]])
        self.assertEqual(machine.commands("psplash-write"), [])
        self.assertEqual(machine.events, ["applying", "verifying", "committing", "applied"])

        journal = machine.journal()
        self.assertEqual((journal["staged"], journal["bad"]), (None, {}))
        tx = journal["history"][-1]
        self.assertEqual((tx["id"], tx["state"], tx["step"], tx["trigger"], tx["origin"], tx["resume"], tx["error"]),
                         (tx_id, "applied", None, "dial", "usb", None, None))
        self.assertEqual((tx["from"]["release"], tx["from"]["apps"][BACKEND]["version"]), (PLATFORM, "1.0.0"))
        self.assertEqual(tx["observed"][BACKEND], {"status": "ii ", "version": "1.0.0"})
        self.assertEqual(tx["observed"]["firmware_file"], BASE_VERSIONS[FIRMWARE])
        self.assertEqual(
            [(entry["package"], entry["action"], entry["source"]) for entry in tx["plan"]],
            [(BACKEND, "install", "payload"), (DIAL, "install", "payload"), (WATCHER, "install", "payload"),
             (WEB_UI, "skip", "installed"), (PLOTTER_UI, "skip", "installed"), (CRASH_REPORTER, "skip", "installed"),
             (FIRMWARE, "skip", "installed")],
        )
        self.assertEqual((tx["rollback"]["target"], tx["rollback"]["fallback"], tx["rollback"]["release"]),
                         ("from", "base", PLATFORM))
        self.assertEqual([entry["package"] for entry in tx["rollback"]["plan"]], [BACKEND, DIAL, WATCHER])
        self.assertEqual(tx["db"], {"current": None, "target": BASE_REVISION, "migration": "none"})
        self.assertEqual(tx["services"], {"stop": [BACKEND_UNIT], "restart": [DIAL_UNIT, WATCHER_UNIT, BACKEND_UNIT]})
        self.assertEqual((tx["baseline"]["source"], set(tx["baseline"]["checks"].values())), ("live", {True}))
        self.assertEqual(tx["baseline"]["units"], {unit: True for unit in APP_UNITS})
        self.assertEqual((tx["firmware"]["changed"], tx["firmware"]["result"]), (False, "unchanged"))
        self.assertEqual(tx["smoke"], {
            "status": "pass", "failed_checks": [], "ignored": [], "waived": [], "unstable": [],
            "app_checks": {DIAL: True, WATCHER: True},
        })
        times = tx["times"]
        self.assertTrue(times["staged"] <= times["started"] <= times["installed"] <= times["finished"])
        self.assertIsInstance(tx["installed_mono"], float)
        self.assertEqual(tx["boot_id"], tool.boot_id())

        status = machine.status()
        self.assertEqual((status["state"], status["release"], status["release_match"]), ("applied", "R1", True))
        self.assertEqual((status["transaction"]["id"], status["transaction"]["trigger"]), (tx_id, "dial"))
        self.assertEqual(status["transaction"]["smoke"], {"status": "pass", "failed_checks": []})
        self.assertEqual(status["transaction"]["finished_at"], times["finished"])
        # The checks of the installer are its own: the boot's result is neither stored nor published.
        self.assertFalse(machine.paths.boot_smoke.exists())
        for call in machine.calls:
            if call[0] == tool.PYTHON and "--result-file" in call:
                self.assertEqual(call[:2] + call[2:6], [tool.PYTHON, str(machine.paths.smoke_report), "--boot",
                                                        "--no-publish", "--timeout", "0"])
        # It holds for half a minute before it believes the apps.
        self.assertGreaterEqual(times["finished"] - times["installed"], 30)

    def test_only_what_changed_is_stopped_and_restarted(self):
        machine = self.machine
        self.install("R1", {DIAL: "1.1.0"})
        machine.calls.clear()
        tx_id = self.stage("R2", {DIAL: "1.2.0"})
        pids = {unit: state["pid"] for unit, state in machine.units.items()}
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertEqual(machine.commands("systemctl", "stop"), [])
        self.assertEqual(machine.commands("systemctl", "start", BACKEND_UNIT), [])
        self.assertEqual(len(machine.commands("systemctl", "restart", DIAL_UNIT)), 1)
        self.assertEqual({unit for unit in APP_UNITS if machine.units[unit]["pid"] != pids[unit]}, {DIAL_UNIT})
        tx = machine.last()
        self.assertEqual(tx["services"], {"stop": [], "restart": [DIAL_UNIT]})
        self.assertEqual(tx["firmware"]["result"], "unchanged")
        self.assertEqual([entry["source"] for entry in tx["rollback"]["plan"]], ["cache"])
        self.assertEqual(tx["id"], tx_id)
        # The web UI, the plotter UI and the crash reporter restart nothing at all.
        machine.calls.clear()
        self.stage("R3", {DIAL: "1.2.0", WEB_UI: "1.1.0", PLOTTER_UI: "1.1.0", CRASH_REPORTER: "1.1.0"},
                   payload=[WEB_UI, PLOTTER_UI, CRASH_REPORTER])
        pids = {unit: state["pid"] for unit, state in machine.units.items()}
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R3")
        self.assertEqual({unit: state["pid"] for unit, state in machine.units.items()}, pids)
        self.assertEqual(machine.commands("systemctl", "restart"), [])
        self.assertEqual(machine.last()["smoke"]["app_checks"], {WEB_UI: True, PLOTTER_UI: True, CRASH_REPORTER: True})

    # -- reasons to wait -----------------------------------------------------

    def assertDeferred(self, reason, tx_id):
        machine = self.machine
        journal = machine.journal()
        self.assertEqual((journal["active"], journal["staged"]["id"], journal["staged"]["state"]), (None, tx_id, "staged"))
        status = machine.status()
        self.assertEqual(status["state"], "staged")
        self.assertEqual(status["blocked"]["reason"], reason)
        self.assertLessEqual(abs(status["blocked"]["at"] - int(machine.now)), 2)
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.commands("systemctl", "stop"), [])
        self.assertEqual(machine.commands("systemctl", "mask"), [])
        self.assertEqual(journal["staged"]["attempts"]["delegate"], 0, "a delegate that ended well is not counted")
        for unit in APP_UNITS:
            self.assertTrue(machine.units[unit]["active"])

    def test_an_install_waits_while_something_else_updates_the_machine(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.shutdown_scheduled.parent.mkdir(parents=True)
        machine.paths.shutdown_scheduled.write_text("USEC=1\n")
        self.assertEqual(machine.run("timer"), 0)
        self.assertDeferred("reboot_scheduled", tx_id)
        machine.paths.shutdown_scheduled.unlink()

        machine.paths.usb_updating.write_text("")
        self.assertEqual(machine.run("manual"), 0)
        self.assertDeferred("usb_update", tx_id)
        machine.paths.usb_updating.unlink()

        machine.rauc_operation = "installing"
        self.assertEqual(machine.run("manual"), 0)
        self.assertDeferred("rauc_busy", tx_id)
        self.assertEqual(machine.events, [])

        # A RAUC that does not answer is not installing anything.
        machine.rauc_operation = None
        self.assertEqual(machine.run("manual"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertIsNone(machine.status()["blocked"])

    def test_the_dials_approval_waits_a_moment_for_rauc_to_finish(self):
        machine = self.machine
        tx_id = self.stage()
        machine.rauc_operation = "installing"
        started = machine.mono

        def done_later(argv):
            if machine.mono - started > 12:
                machine.rauc_operation = "idle"

        machine.on_command = done_later
        self.assertEqual(machine.run("dial"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertGreater(machine.last()["times"]["started"] - int(machine.now - (machine.mono - started)), 11)

        # And gives up after half a minute.
        machine = self.new_machine()
        tx_id = self.stage()
        machine.paths.usb_updating.write_text("")
        started = machine.mono
        self.assertEqual(machine.run("dial"), 0)
        self.assertDeferred("usb_update", tx_id)
        self.assertTrue(30 <= machine.mono - started < 40, machine.mono - started)
        # Any other trigger does not wait at all.
        started = machine.mono
        self.assertEqual(machine.run("timer"), 0)
        self.assertLess(machine.mono - started, 5)
        # A reboot that waits will not go away in seconds.
        machine.paths.usb_updating.unlink()
        machine.paths.shutdown_scheduled.parent.mkdir(parents=True)
        machine.paths.shutdown_scheduled.write_text("")
        started = machine.mono
        self.assertEqual(machine.run("dial"), 0)
        self.assertDeferred("reboot_scheduled", tx_id)
        self.assertLess(machine.mono - started, 5)

    def test_an_install_waits_for_a_locked_database(self):
        machine = self.machine
        machine.history_db(BASE_REVISION)
        tx_id = self.stage()
        holder = sqlite3.connect(machine.paths.history_db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(tool, "DB_TIMEOUT", 0.02):
            self.assertEqual(machine.run(), 0, machine.last_output())
            self.assertDeferred("db_busy", tx_id)
            holder.execute("ROLLBACK")
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["db"], {"current": BASE_REVISION, "target": BASE_REVISION, "migration": "none"})

    def test_a_locked_database_does_not_hold_up_a_release_that_keeps_the_backend(self):
        machine = self.machine
        machine.history_db(BASE_REVISION)
        self.stage("R1", {DIAL: "1.1.0"})
        holder = sqlite3.connect(machine.paths.history_db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(tool, "DB_TIMEOUT", 0.02):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")

    def flash(self):
        """The backend is in the middle of flashing the ESP32."""
        machine = self.machine
        machine.flash_until = machine.mono + 100
        machine.backend_log = "Firmware 0.2.19 is outdated, upgrading\n"

    def test_a_backend_that_is_flashing_is_never_stopped(self):
        machine = self.machine
        tx_id = self.stage()
        self.flash()
        started = machine.mono
        seen = []
        machine.on_command = lambda argv: seen.append(machine.flash_until) if argv[:2] == ["systemctl", "stop"] else None
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(seen, [None], "the backend was stopped once, after the flash")
        self.assertGreaterEqual(machine.last()["times"]["started"] - int(machine.now - (machine.mono - started)), 99)

        # A flash that does not end within ten minutes of its announcement: not now.
        machine = self.new_machine()
        tx_id = self.stage()
        self.flash()
        machine.flash_until = machine.mono + 5000
        started = machine.mono

        def forget(argv):
            if machine.mono - started > 600:
                machine.backend_log = ""  # journalctl --since reaches ten minutes back

        machine.on_command = forget
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertDeferred("firmware_flash", tx_id)
        self.assertTrue(600 <= machine.mono - started < 700, machine.mono - started)

        # A release that leaves the backend alone does not care.
        machine = self.new_machine()
        self.stage("R1", {WATCHER: "1.1.0"})
        self.flash()
        machine.flash_until = machine.mono + 5000
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertLess(machine.mono - started, 120)

    def test_a_silent_esp32_without_an_announced_flash_holds_nothing_up(self):
        machine = self.machine
        self.stage()
        machine.esp_dead = True
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertLess(machine.mono - started, 120)

    # -- refusals at the last moment -----------------------------------------

    def assertRefusedAtApply(self, tx_id, reason, code):
        machine = self.machine
        self.assertSettled("refused", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["code"], tx["error"]["step"]),
                         (tx_id, reason, code, "applying:prepare"))
        self.assertTrue(tx["error"]["message"])
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.commands("systemctl", "stop"), [])
        self.assertEqual(machine.events, ["applying", "refused"])
        self.assertEqual(machine.journal()["bad"], {}, "a refusal is not a failed install")
        self.assertEqual(machine.status()["transaction"]["error"]["reason"], reason)

    def test_the_machine_is_looked_at_again_before_the_install(self):
        def database_moved(machine):
            machine.history_db("0123456789ab")

        def no_room(machine):
            machine.free_root = 1 << 20

        def platform_changed(machine):
            machine.paths.image_version.write_text("2026M1701-nightly\n")
            machine.base_lock["image"]["version"] = "2026M1701-nightly"
            machine.paths.base_lock.write_text(json.dumps(machine.base_lock))

        def not_capable(machine):
            (machine.paths.base_dir / deb_name(WEB_UI, "1.0.0")).unlink()

        def package_spoiled(machine):
            folder = next((machine.tree / "tx").glob("*")) / "debs"
            (folder / deb_name(BACKEND, "1.1.0")).write_bytes(b"spoiled")

        def lock_spoiled(machine):
            folder = next((machine.tree / "tx").glob("*"))
            lock = json.loads((folder / "app-lock.json").read_text())
            lock["apps"][DIAL]["sha256"] = "0" * 64
            (folder / "app-lock.json").write_text(json.dumps(lock))

        def dependency_gone(machine):
            del machine.others["libc6"]

        cases = [
            (database_moved, "db_revision", 26), (no_room, "no_space", 24), (platform_changed, "platform_mismatch", 21),
            (not_capable, "not_capable", 20), (package_spoiled, "source_missing", 23), (lock_spoiled, "lock_invalid", 22),
            (dependency_gone, "depends", 25),
        ]
        for spoil, reason, code in cases:
            with self.subTest(spoil.__name__):
                machine = self.new_machine()
                tx_id = self.stage(backend={"Depends": "libc6"})
                spoil(machine)
                self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertRefusedAtApply(tx_id, reason, code)

    def test_no_way_back_is_found_out_before_anything_changes(self):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0"}, revision="0123456789ab")
        machine.history_db("0123456789ab")
        tx_id = self.stage("R2", {BACKEND: "1.2.0"}, revision="0123456789ab")
        # R1's backend is the only one R2 can go back to on this database, and its package goes missing.
        (machine.tree / "cache" / deb_name(BACKEND, "1.1.0")).unlink()
        (machine.tree / "tx" / tx_id / "debs" / deb_name(BACKEND, "1.1.0")).unlink(missing_ok=True)
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = machine.last()
        self.assertEqual((tx["state"], tx["error"]["reason"], tx["error"]["code"]), ("refused", "rollback_impossible", 27))
        self.assertEqual(machine.versions()[BACKEND], "1.1.0")
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    # -- the checks ----------------------------------------------------------

    def break_after_install(self, change):
        """Something goes wrong once dpkg has installed the release."""
        machine = self.machine
        done = []

        def after(argv):
            if not done and argv[:2] == ["systemctl", "unmask"]:
                done.append(True)
                change(machine)

        machine.on_command = after

    def assertRolledBack(self, tx_id, reason, detail=None, release=PLATFORM, target="from"):
        machine = self.machine
        self.assertSettled("rolled_back", release)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]), (tx_id, reason, detail))
        self.assertEqual(tx["rollback"]["target"], target)
        self.assertEqual(machine.events[-2:], ["rolling_back", "rolled_back"])
        self.assertEqual(machine.journal()["bad"][tx["lock_id"]]["count"], 1)
        self.assertEqual(machine.journal()["bad"][tx["lock_id"]]["release"], tx["to"]["release"])
        self.assertEqual(machine.commands("systemctl", "start", "--no-block", ATTRIBUTES_UNIT)[-1:],
                         [["systemctl", "start", "--no-block", ATTRIBUTES_UNIT]])
        return tx

    def test_a_check_that_passed_before_and_fails_after_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        machine.broken.add((DIAL, "1.1.0"))
        started = machine.mono
        self.assertEqual(machine.run("dial"), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "smoke", "dial_ready,dial_home_ready")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(tx["error"]["step"], "verifying:smoke")
        self.assertEqual((tx["smoke"]["status"], tx["smoke"]["failed_checks"]), ("fail", ["dial_ready", "dial_home_ready"]))
        # It kept asking for three minutes before it gave up on the release.
        self.assertGreaterEqual(machine.mono - started, 180)
        # What was put back was installed by dpkg from the image's packages, and checked too.
        installs = machine.commands("dpkg", "--force-confold")
        self.assertEqual(len(installs), 2)
        self.assertEqual([Path(file).name for file in installs[1][4:]], [deb_name(BACKEND, "1.0.0"), deb_name(DIAL, "1.0.0")])
        self.assertEqual([Path(file).parent for file in installs[1][4:]], [machine.paths.base_dir] * 2)
        self.assertEqual(tx["rollback"]["verify"], {"status": "pass", "failed_checks": [], "ignored": [], "waived": []})
        self.assertEqual(machine.events, ["applying", "verifying", "rolling_back", "rolled_back"])
        status = machine.status()
        self.assertEqual((status["state"], status["release"], status["release_match"]), ("rolled_back", PLATFORM, True))
        attributes = json.loads(self.attributes())
        self.assertEqual(attributes["app_update_error"], "smoke:dial_ready,dial_home_ready")
        # What is installed now is what was put back, and that passed its checks.
        self.assertEqual((attributes["app_smoke_status"], attributes["app_smoke_failed_checks"]), ("pass", "none"))

    def attributes(self):
        self.assertEqual(self.machine.main("attributes"), 0)
        return self.machine.last_output()

    def test_an_app_that_does_not_start_again_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {WATCHER: "1.1.0"})
        machine.start_fails = lambda unit: unit == WATCHER_UNIT and machine.dpkg[WATCHER][1] == "1.1.0"
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "unstable", WATCHER_UNIT)
        # The failed job is on record; what it means was left to the checks.
        self.assertEqual(tx["firmware"]["start_errors"], [f"restart {WATCHER_UNIT}: Job for {WATCHER_UNIT} failed."])
        self.assertNotIn("start_errors", tx["rollback"])

    def test_a_backend_that_does_not_come_up_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0"})
        machine.broken.add((BACKEND, "1.1.0"))
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "smoke", "backend_initialized")
        self.assertEqual(tx["firmware"]["result"], "unchanged")

    def test_a_check_that_failed_before_is_not_held_against_the_release(self):
        machine = self.machine
        machine.esp_dead = True
        machine.smoke_overrides = {"dial_home_ready": False}
        self.install("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        tx = machine.last()
        self.assertEqual(tx["baseline"]["checks"]["esp32_responding"], False)
        self.assertEqual(tx["smoke"]["ignored"], ["dial_home_ready", "esp32_responding"])
        self.assertEqual((tx["smoke"]["status"], tx["smoke"]["failed_checks"]), ("pass", []))
        # Nothing to wait for on an ESP32 that was silent before.
        self.assertEqual(tx["firmware"]["result"], "unchanged")
        self.assertLess(tx["times"]["finished"] - tx["times"]["started"], 120)

    def test_a_smoke_report_without_a_result_counts_as_every_check_failing(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        self.break_after_install(lambda machine: setattr(machine, "smoke_report_works", False))
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "smoke", ",".join(tool.SMOKE_CHECKS))
        # Without a result before the install either, everything counts as having worked.
        machine = self.new_machine()
        machine.smoke_report_works = False
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "smoke", ",".join(tool.SMOKE_CHECKS))
        self.assertEqual((tx["baseline"]["source"], set(tx["baseline"]["checks"].values())), ("none", {True}))

    def test_a_dial_that_shows_a_notification_instead_of_its_home_is_waived(self):
        machine = self.machine
        machine.notifications = [{"id": "wifi", "message": "Wi-Fi lost"}]
        self.install("R1", {DIAL: "1.1.0"})
        tx = machine.last()
        self.assertFalse(machine.paths.dial_home_ready.exists())
        self.assertEqual((tx["smoke"]["status"], tx["smoke"]["waived"], tx["smoke"]["failed_checks"]),
                         ("pass", ["dial_home_ready"], []))
        self.assertTrue(tx["baseline"]["notification_pending"])
        # A notification that was pending right before the restart counts when it is gone afterwards.
        machine = self.new_machine()
        machine.notifications = [{"id": "wifi", "message": "Wi-Fi lost"}]
        self.stage("R1", {DIAL: "1.1.0"})
        machine.on_command = lambda argv: machine.notifications.clear() if argv[:2] == ["systemctl", "reset-failed"] else None
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["smoke"]["waived"], ["dial_home_ready"])
        # A fixed Dial needs no waiver.
        machine = self.new_machine()
        machine.dial_fixed = True
        machine.notifications = [{"id": "wifi", "message": "Wi-Fi lost"}]
        self.install("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.last()["smoke"]["waived"], [])

    def test_the_waiver_covers_the_home_marker_alone(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.notifications = [{"id": "wifi", "message": "Wi-Fi lost"}]
        self.break_after_install(lambda machine: machine.smoke_overrides.update(dial_ready=False))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRolledBack(tx_id, "smoke", "dial_ready,dial_home_ready")
        # And without a notification there is nothing to waive.
        machine = self.new_machine()
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        self.break_after_install(lambda machine: machine.smoke_overrides.update(dial_home_ready=False))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRolledBack(tx_id, "smoke", "dial_home_ready")

    def test_an_app_that_restarts_during_the_hold_takes_the_release_back(self):
        for unit, change in ((BACKEND_UNIT, {"pid": 7777}), (WATCHER_UNIT, {"restarts": 1}), (DIAL_UNIT, {"active": False})):
            with self.subTest(unit):
                machine = self.new_machine()
                tx_id = self.stage("R1", {WEB_UI: "1.1.0"})
                held = []

                def crash(seconds, machine=machine, unit=unit, change=change, held=held, real=machine.sleep):
                    if seconds == tool.STABILITY_HOLD:
                        held.append(seconds)
                        machine.units[unit].update(change)
                    real(seconds)

                with mock.patch.object(tool, "sleep", crash):
                    self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertEqual(held[:1], [30])
                machine.units[DIAL_UNIT]["active"] = True
                tx = self.assertRolledBack(tx_id, "unstable", unit)
                self.assertEqual((tx["smoke"]["status"], tx["smoke"]["unstable"]), ("fail", [unit]))

    def test_a_unit_that_was_down_before_is_not_expected_to_hold(self):
        machine = self.machine
        machine.units[WATCHER_UNIT]["active"] = False
        machine.persistent_masks.add(WATCHER_UNIT)
        self.stage("R1", {WEB_UI: "1.1.0"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = machine.last()
        self.assertEqual((tx["state"], tx["baseline"]["units"][WATCHER_UNIT]), ("applied", False))

    def test_the_apps_the_smoke_checks_do_not_cover_are_checked_when_installed(self):
        def watcher(machine):
            machine.http_overrides[tool.WATCHER_URL] = (500, None)

        def web_ui(machine):
            machine.http_overrides[tool.WEB_UI_URL] = (404, None)

        def plotter_ui(machine):
            machine.http_overrides[tool.PLOTTER_UI_URL] = (0, None)

        def crash_reporter(machine):
            machine.paths.crash_reporter.chmod(0o644)

        def dial(machine):
            machine.paths.dial_binary.chmod(0o644)

        for package, spoil in ((WATCHER, watcher), (WEB_UI, web_ui), (PLOTTER_UI, plotter_ui),
                               (CRASH_REPORTER, crash_reporter), (DIAL, dial)):
            with self.subTest(package):
                machine = self.new_machine()
                tx_id = self.stage("R1", {package: "1.1.0"})
                self.break_after_install(spoil)
                started = machine.mono
                self.assertEqual(machine.run(), 0, machine.last_output())
                tx = self.assertRolledBack(tx_id, "app_check", package)
                self.assertEqual(tx["smoke"]["app_checks"], {package: False})
                self.assertGreaterEqual(machine.mono - started, 60 + 30)
                # The crash reporter is looked at and never run: it reports to Sentry.
                self.assertEqual([call for call in machine.calls if str(machine.paths.crash_reporter) in call], [])
                # An app that was not installed is not checked.
                machine = self.new_machine()
                other = WEB_UI if package != WEB_UI else PLOTTER_UI
                self.stage("R1", {other: "1.1.0"})
                self.break_after_install(spoil)
                self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertSettled("applied", "R1")

    # -- firmware ------------------------------------------------------------

    def test_a_new_firmware_is_waited_for_until_the_esp32_reports_it(self):
        machine = self.machine
        machine.flash_seconds = 95.0
        tx_id = self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual(tx["firmware"], {
            "changed": True, "pinned": "0.2.21", "flashing_disabled": False, "reported": "0.2.21",
            "result": "applied", "backend_started": True,
        })
        # New firmware files only land while the backend is down, and exactly one start follows.
        self.assertEqual(tx["services"], {"stop": [BACKEND_UNIT], "restart": [DIAL_UNIT, BACKEND_UNIT]})
        self.assertLess(self.position("systemctl", "stop", BACKEND_UNIT), self.position("dpkg", "--force-confold"))
        self.assertEqual(len(machine.commands("systemctl", "start", BACKEND_UNIT)), 1)
        self.assertEqual(machine.commands("systemctl", "restart", BACKEND_UNIT), [])
        self.assertGreaterEqual(tx["times"]["finished"] - tx["times"]["installed"], 95)
        self.assertEqual(machine.status()["transaction"]["firmware"], {"changed": True, "result": "applied"})
        self.assertEqual(json.loads(self.attributes())["app_update_firmware"], "applied")
        self.assertEqual(json.loads(self.attributes())["app_firmware_version"], "0.2.21")

    def test_a_firmware_the_user_does_not_want_flashed_is_not_waited_for(self):
        machine = self.machine
        machine.flashing_disabled = True
        self.stage("R1", {FIRMWARE: "0.2.21"})
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["flashing_disabled"], tx["firmware"]["reported"]),
                         ("not_applied", True, "0.2.20"))
        self.assertLess(machine.mono - started, 120)
        self.assertEqual(machine.esp_version, "0.2.20")

    def test_a_firmware_the_esp32_never_reports_takes_the_release_back(self):
        machine = self.machine
        machine.flash_works = False
        tx_id = self.stage("R1", {FIRMWARE: "0.2.21", WATCHER: "1.1.0"})
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "firmware", "timeout")
        self.assertEqual((tx["firmware"]["result"], tx["error"]["step"]), ("timeout", "verifying:firmware"))
        self.assertGreaterEqual(machine.mono - started, 600)
        self.assertEqual(tool.firmware_bin_version(machine.paths.firmware_bin), "0.2.20")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertIsNone(tx["smoke"], "the checks never ran")
        # The files that were put back are what the ESP32 runs: that wait ends at once.
        self.assertEqual(tx["rollback"]["verify"]["firmware"], "applied")
        self.assertEqual(json.loads(self.attributes())["app_update_firmware"], "timeout")

    def test_an_esp32_on_other_firmware_than_the_files_is_not_this_releases_fault(self):
        # The release leaves the firmware alone, the backend restarts, and the
        # ESP32 keeps reporting something else than the files hold.
        machine = self.machine
        machine.esp_version = "0.2.19"
        machine.flash_works = False
        self.stage("R1", {BACKEND: "1.1.0"})
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["changed"], tx["firmware"]["result"], tx["firmware"]["reported"]),
                         (False, "mismatch", "0.2.19"))
        self.assertGreaterEqual(machine.mono - started, 600)
        # When it does flash them, that is waited for, and the release is "unchanged".
        machine = self.new_machine()
        machine.esp_version = "0.2.19"
        machine.flash_seconds = 50.0
        self.stage("R1", {BACKEND: "1.1.0"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["reported"]), ("unchanged", "0.2.20"))
        self.assertGreaterEqual(tx["times"]["finished"] - tx["times"]["installed"], 50)

    def test_firmware_versions_are_compared_as_the_backend_compares_them(self):
        same = [
            ("0.2.24-491-g7220545c", "0.2.24-491-g7220545c"), (" 0.2.24\n", "0.2.24\0\0"), ("v0.2.24", "0.2.24"),
            ("0.2.24-0-gabc", "0.2.24-0-gabc\t"), ("0.2.0", "0.2"), ("V1.2.3-4-gabc-dirty", "1.2.3-4-gabc-dirty"),
        ]
        different = [
            ("0.2.24", "0.2.25"), ("0.2.24-491-g7220545c", "0.2.24"), ("0.2.24-491-g7220545c", "0.2.24-491-g0000000"),
            ("0.2.24-1-gabc", "0.2.24-2-gabc"), ("0.2.24-1-gabc", "0.2.24-1-gabc-dirty"), ("0.2.24", ""), ("", ""),
            (None, "0.2.24"), ("0.2.24", None), ("0.2.24-0", "0.2.24"),
        ]
        for first, second in same:
            self.assertTrue(tool.fw_equal(first, second), (first, second))
            self.assertTrue(tool.fw_equal(second, first), (first, second))
        for first, second in different:
            self.assertFalse(tool.fw_equal(first, second), (first, second))

    def test_a_firmware_file_that_does_not_carry_the_pin_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {FIRMWARE: "0.2.21"}, firmware={"Stamp": "0.2.21-dirty"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "dpkg", FIRMWARE)
        self.assertEqual(tx["error"]["step"], "applying:install")
        self.assertEqual(tool.firmware_bin_version(machine.paths.firmware_bin), "0.2.20")

    # -- commit --------------------------------------------------------------

    def test_a_release_that_only_differs_in_its_name_is_committed_without_an_install(self):
        machine = self.machine
        mount = machine.bundle("R0")
        self.assertEqual(machine.stage(mount, "hawkbit"), 0)
        machine.calls.clear()
        machine.events.clear()
        pids = {unit: state["pid"] for unit, state in machine.units.items()}
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R0")
        self.assertEqual(machine.events, ["applying", "committing", "applied"])
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.commands("systemctl", "mask"), [])
        self.assertEqual(machine.commands("systemctl", "stop"), [])
        self.assertEqual({unit: state["pid"] for unit, state in machine.units.items() if unit != BACKEND_UNIT and unit != DIAL_UNIT},
                         {WATCHER_UNIT: pids[WATCHER_UNIT]})
        tx = machine.last()
        self.assertEqual({entry["action"] for entry in tx["plan"]}, {"skip"})
        self.assertIsNone(tx["smoke"], "nothing was installed, so nothing was checked")
        self.assertEqual(machine.paths.committed_lock.read_text(), (mount / "app-lock.json").read_text())

    def test_a_set_nobody_checked_is_never_committed_unseen(self):
        # dpkg holds what the release pins, by hand: it is installed again and checked.
        machine = self.machine
        machine.dpkg[DIAL] = ("ii ", "1.1.0")
        self.stage("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(len(machine.commands("dpkg", "--force-confold")), 1)
        self.assertEqual(machine.last()["smoke"]["status"], "pass")
        self.assertEqual(machine.events, ["applying", "verifying", "committing", "applied"])

    def test_the_cache_follows_the_committed_release(self):
        machine = self.machine
        cache = machine.tree / "cache"
        self.install("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        self.assertEqual(sorted(entry.name for entry in cache.glob("*")),
                         [deb_name(BACKEND, "1.1.0"), deb_name(DIAL, "1.1.0")])
        # R2 keeps R1's backend without bringing it, and goes back to the image's Dial.
        self.install("R2", {BACKEND: "1.1.0", WATCHER: "1.2.0"}, payload=[WATCHER])
        self.assertEqual(sorted(entry.name for entry in cache.glob("*")),
                         [deb_name(BACKEND, "1.1.0"), deb_name(WATCHER, "1.2.0")])
        tx = machine.last()
        self.assertEqual([(entry["package"], entry["source"]) for entry in tx["plan"] if entry["action"] == "install"],
                         [(DIAL, "base"), (WATCHER, "payload")])
        self.assertEqual([(entry["package"], entry["source"]) for entry in tx["rollback"]["plan"]],
                         [(DIAL, "cache"), (WATCHER, "base")])
        # Back to the image's own release: nothing is left to keep.
        self.install("R3", {})
        self.assertEqual(list(cache.glob("*")), [])
        self.assertEqual({entry["source"] for entry in machine.last()["plan"] if entry["action"] == "install"}, {"base"})

    def test_the_way_back_is_kept_next_to_the_release(self):
        machine = self.machine
        self.install("R1", {DIAL: "1.1.0"})
        tx_id = self.stage("R2", {DIAL: "1.2.0"})
        seen = []

        def look(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not seen:
                folder = machine.tree / "tx" / tx_id / "rollback"
                seen.append(sorted(entry.name for entry in folder.glob("*")))
                seen.append((folder / deb_name(DIAL, "1.1.0")).stat().st_ino)
                seen.append(machine.journal()["active"]["rollback"]["plan"][0]["file"])

        machine.on_command = look
        cached = machine.tree / "cache" / deb_name(DIAL, "1.1.0")
        inode = cached.stat().st_ino
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertEqual(seen, [[deb_name(DIAL, "1.1.0")], inode,
                                str(machine.tree / "tx" / tx_id / "rollback" / deb_name(DIAL, "1.1.0"))])

    # -- rollback ------------------------------------------------------------

    def test_a_dpkg_that_fails_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"})
        machine.dpkg_fails = lambda fields: fields["Package"] == DIAL and fields["Version"] == "1.1.0"
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "dpkg", f"{DIAL},{WATCHER}")
        self.assertEqual(tx["error"]["step"], "applying:install")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.events, ["applying", "rolling_back", "rolled_back"])
        # The units were unmasked after the failed dpkg too, and the backend started again once.
        unmasks = [index for index, call in enumerate(machine.calls) if call[:2] == ["systemctl", "unmask"]]
        self.assertGreaterEqual(len(unmasks), 2)
        self.assertEqual(len(machine.commands("systemctl", "stop", BACKEND_UNIT)), 1)
        self.assertEqual(len(machine.commands("systemctl", "start", BACKEND_UNIT)), 1)
        self.assertEqual(tx["rollback"]["verify"]["status"], "pass")
        self.assertIsNone(tx["times"]["installed"])

    def test_a_package_dpkg_leaves_half_installed_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {WATCHER: "1.1.0"})
        real = machine.cmd_dpkg

        def quiet_failure(argv, env):
            result = real(argv, env)
            if "-i" in argv and machine.dpkg[WATCHER][1] == "1.1.0":
                machine.dpkg[WATCHER] = ("iU ", "1.1.0")  # unpacked, not configured, and dpkg said nothing
            return result

        machine.cmd_dpkg = quiet_failure
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRolledBack(tx_id, "dpkg", WATCHER)

    def test_dpkg_is_waited_for_when_another_process_holds_its_lock(self):
        machine = self.machine
        self.stage("R1", {WATCHER: "1.1.0"})
        machine.dpkg_locked = 3
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(len(machine.commands("dpkg", "--force-confold")), 4)
        self.assertGreaterEqual(machine.mono - started, 15)
        # Not for ever: after two minutes it is a failure like any other.
        machine = self.new_machine()
        tx_id = self.stage("R1", {WATCHER: "1.1.0"})
        machine.dpkg_locked = 26
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRolledBack(tx_id, "dpkg", WATCHER)

    def test_the_images_release_is_the_second_way_back(self):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        tx_id = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0", WATCHER: "1.2.0"})
        # R2 does not install, and R1's Dial does not install any more either.
        machine.dpkg_fails = lambda fields: (fields["Package"], fields["Version"]) in ((WATCHER, "1.2.0"), (DIAL, "1.1.0"))
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "dpkg", WATCHER, release=PLATFORM, target="base")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual((tx["rollback"]["tried"], tx["rollback"]["fallback"], tx["rollback"]["release"]),
                         (["from"], None, PLATFORM))
        self.assertEqual(tx["rollback"]["error"]["reason"], "dpkg")
        self.assertEqual([entry["package"] for entry in tx["rollback"]["plan"]], list(tool.APPS))
        self.assertEqual({entry["source"] for entry in tx["rollback"]["plan"]}, {"base"})
        # The slot is on the image's own release again: its lockfile says so and the cache is empty.
        self.assertEqual(machine.paths.committed_lock.read_bytes(), machine.paths.base_lock.read_bytes())
        self.assertEqual(list((machine.tree / "cache").glob("*")), [])
        self.assertEqual(machine.status()["release"], PLATFORM)
        installs = machine.commands("dpkg", "--force-confold")
        self.assertEqual(len(installs), 3)
        self.assertEqual(len(installs[2][4:]), 7)

    def test_when_nothing_can_be_put_back_the_apps_are_started_on_what_is_there(self):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0"})
        tx_id = self.stage("R2", {BACKEND: "1.2.0", WATCHER: "1.2.0"})
        machine.dpkg_fails = lambda fields: fields["Package"] == WATCHER or fields["Version"] == "1.1.0"
        self.assertEqual(machine.run("dial"), 0, machine.last_output())
        journal = machine.journal()
        tx = journal["history"][-1]
        self.assertIsNone(journal["active"])
        self.assertEqual((tx["id"], tx["state"], tx["error"]["reason"]), (tx_id, "failed", "dpkg"))
        self.assertEqual(tx["rollback"]["tried"], ["from", "base"])
        self.assertEqual(tx["observed_final"][BACKEND], {"status": "ii ", "version": "1.0.0"})
        self.assertEqual(tx["observed_final"][WATCHER]["status"], "iF ")
        self.assertEqual(tx["observed_final"]["firmware_file"], "0.2.20")
        self.assertEqual(journal["bad"][tx["lock_id"]]["count"], 1)
        self.assertEqual(machine.events[-2:], ["rolling_back", "failed"])
        # No dead end: the lockfile still names the last release that was committed,
        # the machine says that it does not run it, and the apps are up.
        status = machine.status()
        self.assertEqual((status["state"], status["release"], status["release_match"]), ("failed", "R1", False))
        self.assertEqual(json.loads(self.attributes())["release_match"], "false")
        self.assertEqual(json.loads(self.attributes())["app_smoke_status"], "none")
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit))
            self.assertTrue(machine.units[unit]["active"])
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        # The next release is checked against dpkg as it is, and installs.
        machine.dpkg_fails = lambda fields: False
        self.install("R3", {BACKEND: "1.3.0", WATCHER: "1.3.0"})
        self.assertEqual(machine.journal()["bad"], {})

    def test_a_release_that_fails_twice_in_a_row_is_not_taken_from_hawkbit_again(self):
        machine = self.machine
        mount = machine.bundle("R1", {DIAL: "1.1.0"})
        machine.broken.add((DIAL, "1.1.0"))
        for count in (1, 2):
            self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
            self.assertEqual(machine.run("timer"), 0, machine.last_output())
            self.assertSettled("rolled_back", PLATFORM)
            self.assertEqual(next(iter(machine.journal()["bad"].values()))["count"], count)
        self.assertEqual(machine.stage(mount, "hawkbit"), 30)
        self.assertEqual(machine.events[-1], "stage_refused")
        # By USB it is staged, and once it installs the count is forgotten.
        machine.broken.clear()
        self.assertEqual(machine.stage(mount, "usb"), 0)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.journal()["bad"], {})

    def test_the_way_back_keeps_to_the_database_too(self):
        # R1's backend runs on another revision than the image's: once the database is
        # there, the image's release is no way back from R2, only R1 is.
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0"}, revision="0123456789ab")
        machine.history_db("0123456789ab")
        self.stage("R2", {BACKEND: "1.2.0"}, revision="0123456789ab")
        self.break_after_install(lambda machine: machine.smoke_overrides.update(backend_initialized=False))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", "R1")
        tx = machine.last()
        self.assertEqual((tx["rollback"]["target"], tx["rollback"]["fallback"]), ("from", None))
        self.assertEqual(machine.versions()[BACKEND], "1.1.0")
        self.assertEqual([entry.name for entry in (machine.tree / "cache").glob("*")], [deb_name(BACKEND, "1.1.0")])


DIRECT = {"METICULOUS_APP_UPDATE_NO_DELEGATE": "1"}
COUNTERS = ("install", "verify", "run", "rollback")
ROLLBACK_STEPS = (
    "rolling_back:migrate", "rolling_back:install", "rolling_back:start", "rolling_back:verify", "rolling_back:commit",
)


class RecoveryTest(InstallerTest):
    def counters(self, tx):
        return {name: tx["attempts"][name] for name in COUNTERS if tx["attempts"][name]}

    def restart(self, trigger="manual", env=None):
        """What systemd does with a run that died: the units' failsafe, and
        the same unit again twenty seconds later."""
        machine = self.machine
        machine.dying = None
        machine.failsafe()
        machine.tick(20)
        return machine.run(trigger, env=env)

    def failing_release(self, release="R1", version="1.1.0"):
        """A release whose last package dpkg cannot install."""
        tx_id = self.stage(release, {BACKEND: version, DIAL: version, WATCHER: version})
        self.machine.dpkg_fails = lambda fields: (fields["Package"], fields["Version"]) == (WATCHER, version)
        return tx_id

    def assertAppsUntouched(self, calls):
        """Nothing in these commands stops or restarts an app, or waits for one."""
        for call in calls:
            if call[0] != "systemctl":
                continue
            words = [part for part in call[1:] if not part.startswith("-")]
            if words[0] in ("stop", "restart", "kill", "try-restart"):
                self.assertEqual(words[1:], [SMOKE_UNIT], call)
            if words[0] == "start":
                self.assertIn("--no-block", call, "a start that waits would wait for this very boot")


class RecoveryTableTests(RecoveryTest):
    """A transaction found unfinished, by the boot unit and by a run."""

    FORWARD_AT_BOOT = {
        "applying:prepare": {"run": 1}, "applying:migrate": {"run": 1}, "applying:install": {"install": 1},
        "applying:start": {"verify": 1}, "verifying:firmware": {"verify": 1}, "verifying:smoke": {"verify": 1},
        "committing:None": {"run": 1},
    }
    FORWARD_IN_THE_SAME_BOOT = {
        "applying:prepare": {"run": 1}, "applying:migrate": {"run": 1}, "applying:install": {"install": 1},
        "applying:start": {"run": 1}, "verifying:firmware": {"run": 1}, "verifying:smoke": {"run": 1},
        "committing:None": {"run": 1},
    }

    def test_a_power_cut_at_each_step_of_an_install_is_recovered_by_the_next_boot(self):
        for place, counted in self.FORWARD_AT_BOOT.items():
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"})
                machine.cut_step = place
                self.assertIsInstance(machine.run("timer"), PowerCut)
                self.assertEqual(machine.place(), place)
                codes = machine.boot()
                # A commit is finished by the boot unit; everything else needs the apps to be checked.
                self.assertEqual(codes, [0] if place == "committing:None" else [0, 0], machine.last_output())
                self.assertSettled("applied", "R1")
                tx = machine.last()
                self.assertEqual((tx["id"], tx["trigger"], self.counters(tx)), (tx_id, "timer", counted))
                self.assertEqual(tx["boot_id"], tool.boot_id())
                self.assertEqual(tx["firmware"]["result"], "applied")
                self.assertAppsUntouched(machine.boot_calls)
                self.assertLess(machine.boot_seconds, 60)
                self.assertEqual(machine.esp_version, "0.2.21")

    def test_a_power_cut_at_each_step_of_a_rollback_is_recovered_by_the_next_boot(self):
        for place in ROLLBACK_STEPS:
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.failing_release()
                machine.cut_step = place
                self.assertIsInstance(machine.run("dial"), PowerCut)
                self.assertEqual(machine.place(), place)
                self.assertEqual(machine.boot(), [0, 0], machine.last_output())
                self.assertSettled("rolled_back", PLATFORM)
                tx = machine.last()
                self.assertEqual((tx["id"], tx["error"]["reason"], self.counters(tx)), (tx_id, "dpkg", {"rollback": 1}))
                self.assertEqual(machine.versions(), BASE_VERSIONS)
                self.assertAppsUntouched(machine.boot_calls)
                self.assertEqual(tx["rollback"]["verify"]["status"], "pass")

    def test_a_run_that_died_at_any_step_of_an_install_is_continued_by_the_next_run(self):
        for place, counted in self.FORWARD_IN_THE_SAME_BOOT.items():
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"})
                machine.die_step = place
                self.assertIsInstance(machine.run("dial"), Killed)
                self.assertEqual(machine.place(), place)
                machine.calls.clear()
                self.assertEqual(self.restart("dial"), 0, machine.last_output())
                self.assertSettled("applied", "R1")
                tx = machine.last()
                self.assertEqual((tx["id"], tx["trigger"], self.counters(tx)), (tx_id, "dial", counted))
                self.assertEqual(tx["firmware"]["result"], "applied")
                if place.split(":")[0] in ("verifying", "committing"):
                    # What started after the packages were installed is not started again.
                    self.assertEqual(machine.commands("systemctl", "restart"), [])
                    self.assertEqual(machine.commands("systemctl", "start", BACKEND_UNIT), [])
                    self.assertEqual(machine.commands("systemctl", "stop"), [])
                    self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
                for unit in (DIAL_UNIT, BACKEND_UNIT):
                    self.assertGreater(machine.units[unit]["started"], tx["installed_mono"], unit)

    def test_an_install_that_died_under_dpkg_is_done_again_with_the_backend_down(self):
        machine = self.machine
        self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"})
        # dpkg had installed the backend and was at the Dial.
        machine.kill_on(lambda argv: False)
        real = machine.effect

        def die_at_the_dial(what):
            if what == f"dpkg unpacks {DIAL}":
                machine.dying = Killed(what)
            real(what)

        with mock.patch.object(machine, "effect", die_at_the_dial):
            self.assertIsInstance(machine.run(), Killed)
        self.assertEqual((machine.dpkg[BACKEND], machine.dpkg[DIAL]), (("ii ", "1.1.0"), ("ii ", "1.0.0")))
        self.assertTrue(machine.masked(DIAL_UNIT))
        machine.calls.clear()
        # The backend restarts in between, as the failsafe has it.
        self.assertEqual(self.restart(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        installs = machine.commands("dpkg", "--force-confold")
        self.assertEqual(len(installs), 1)
        # Only what was not yet there: the backend's package was proven installed by this very step.
        self.assertEqual([Path(file).name for file in installs[0][4:]], [deb_name(DIAL, "1.1.0"), deb_name(WATCHER, "1.1.0")])
        self.assertLess(self.position("systemctl", "stop", BACKEND_UNIT), self.position("dpkg", "--force-confold"))
        self.assertLess(self.position("systemctl", "mask", "--runtime", *APP_UNITS), self.position("dpkg", "--force-confold"))
        self.assertEqual(self.counters(machine.last()), {"install": 1})

    def test_a_run_that_died_at_any_step_of_a_rollback_is_continued_by_the_next_run(self):
        for place in ROLLBACK_STEPS:
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.failing_release()
                machine.die_step = place
                self.assertIsInstance(machine.run("dial"), Killed)
                self.assertEqual(self.restart("dial"), 0, machine.last_output())
                self.assertSettled("rolled_back", PLATFORM)
                tx = machine.last()
                self.assertEqual((tx["id"], tx["error"]["reason"], self.counters(tx)), (tx_id, "dpkg", {"rollback": 1}))
                self.assertEqual(machine.versions(), BASE_VERSIONS)

    def test_a_state_this_version_does_not_know_is_taken_back(self):
        for at_boot in (True, False):
            with self.subTest(at_boot=at_boot):
                machine = self.new_machine()
                tx_id = self.stage()
                machine.die_step = "applying:start"  # the packages are installed
                self.assertIsInstance(machine.run(), Killed)
                journal = machine.journal()
                journal["active"].update(state="polishing", step="shine", glitter=True)
                (machine.tree / "journal.json").write_text(json.dumps(journal))
                if at_boot:
                    self.assertEqual(machine.boot(), [0, 0], machine.last_output())
                else:
                    self.assertEqual(self.restart(), 0, machine.last_output())
                self.assertSettled("rolled_back", PLATFORM)
                tx = machine.last()
                self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"], self.counters(tx)),
                                 (tx_id, "unknown_state", "polishing:shine", {"rollback": 1}))
                self.assertTrue(tx["glitter"], "what another version wrote is kept")

    def test_the_boot_installs_a_release_that_waits_and_the_run_after_it_checks(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"}, origin="hawkbit")
        self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        # The boot unit: dpkg with the units masked and nothing running, and no more than that.
        tx = machine.journal()["active"]
        self.assertEqual((tx["id"], tx["state"], tx["step"], tx["resume"], tx["trigger"]),
                         (tx_id, "verifying", "firmware", "verify", "boot"))
        self.assertEqual(machine.versions(), dict(BASE_VERSIONS, **{BACKEND: "1.1.0", DIAL: "1.1.0"}))
        self.assertEqual(tx["baseline"]["source"], "none")
        self.assertAppsUntouched(machine.boot_calls)
        calls = machine.boot_calls
        self.assertIn(["psplash-write", "MSG Installing update"], calls)
        self.assertLess(self.position("systemctl", "mask", "--runtime", *APP_UNITS, calls=calls),
                        self.position("dpkg", "--force-confold", calls=calls))
        self.assertLess(self.position("dpkg", "--force-confold", calls=calls),
                        self.position("systemctl", "unmask", "--runtime", *APP_UNITS, calls=calls))
        self.assertEqual(calls[-1], ["systemctl", "start", "--no-block", BOOT_APPLY_UNIT])
        self.assertEqual([call for call in calls if "http" in " ".join(call)], [])
        # The mask may have dropped the boot's own start jobs: they are queued again, with the unit that marks the boot good.
        self.assertEqual(machine.queued, {*APP_UNITS, RAUC_UNIT, BOOT_APPLY_UNIT, ATTRIBUTES_UNIT} - {ATTRIBUTES_UNIT})
        spawned = machine.spawned[-1]
        self.assertEqual(spawned[3:6] + spawned[7:], ["boot", "--delegated", "--trigger=boot", "--budget=180"])
        self.assertEqual(machine.status()["state"], "verifying")
        self.assertEqual(machine.events, ["applying", "verifying"])
        self.assertLess(machine.boot_seconds, 30)

        machine.calls.clear()
        self.assertEqual(machine.run("boot"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        # Planned, so nothing is counted, and what the boot started is not started again.
        self.assertEqual(self.counters(tx), {})
        self.assertEqual(machine.commands("systemctl", "restart"), [["systemctl", "restart", "--no-block", SMOKE_UNIT]])
        self.assertEqual(machine.commands("systemctl", "start", BACKEND_UNIT), [])
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.events, ["applying", "verifying", "committing", "applied"])
        self.assertEqual((tx["trigger"], tx["smoke"]["status"], tx["firmware"]["result"]), ("boot", "pass", "unchanged"))

    def test_what_failed_at_the_last_boot_is_not_held_against_a_release_installed_at_boot(self):
        machine = self.machine
        machine.esp_dead = True
        machine.paths.boot_smoke.write_text(json.dumps({
            "boot_smoke_status": "fail", "boot_smoke_failed_checks": "esp32_responding",
            "boot_smoke_at": "2026-12-07T10:00:00+00:00",
        }))
        self.stage("R1", {BACKEND: "1.1.0"})
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["baseline"]["source"], tx["baseline"]["checks"]["esp32_responding"]), ("stage", False))
        self.assertEqual(tx["smoke"]["ignored"], ["esp32_responding"])

    def test_a_release_that_fails_its_checks_after_a_boot_install_is_taken_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.broken.add((DIAL, "1.1.0"))
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]), (tx_id, "smoke", "dial_ready,dial_home_ready"))
        self.assertEqual(machine.commands("systemctl", "restart", "--no-block", SMOKE_UNIT)[-1:],
                         [["systemctl", "restart", "--no-block", SMOKE_UNIT]])

    def test_a_boot_unit_started_by_hand_only_rewrites_the_status(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.status.unlink()
        self.assertEqual(machine.main("boot"), 0)
        self.assertEqual((machine.status()["state"], machine.status()["transaction"]["id"]), ("staged", tx_id))
        self.assertEqual(machine.journal()["staged"]["id"], tx_id)
        self.assertEqual(machine.spawned, [])
        self.assertEqual([call for call in machine.calls if call[:2] == ["systemctl", "start"]], [])
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_a_machine_that_never_staged_anything_does_nothing_at_boot(self):
        machine = self.machine
        machine.reboot()
        self.assertEqual(machine.main("boot"), 0)
        self.assertEqual(machine.calls, [])
        self.assertFalse(machine.paths.tree.exists())
        self.assertFalse(machine.paths.run_dir.exists())


class LimitTests(RecoveryTest):
    """No transaction is tried for ever."""

    def keep_dying(self, times, trigger="manual"):
        """The unit is killed, started again, counts, and is killed again."""
        for _ in range(times):
            self.assertIsInstance(self.restart(trigger, env=DIRECT), Killed, self.machine.last_output())

    def test_the_third_return_to_an_install_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {WATCHER: "1.1.0"})
        machine.cut_on(lambda argv: argv[:2] == ["dpkg", "--force-confold"] and "1.1.0" in argv[-1])
        with mock.patch.dict(os.environ, DIRECT):
            self.assertIsInstance(machine.run("timer"), PowerCut)
            for count in (1, 2):
                codes = machine.boot()
                self.assertEqual(len(codes), 1)
                self.assertIsInstance(codes[0], PowerCut)
                self.assertEqual(self.counters(machine.journal()["active"]), {"install": count})
            self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"], self.counters(tx)),
                         (tx_id, "attempts", "install", {"install": 3}))
        self.assertEqual(machine.spawned, [])
        self.assertAppsUntouched(machine.boot_calls)

    def test_the_third_boot_into_an_unfinished_check_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.cut_step = "verifying:smoke"
        self.assertIsInstance(machine.run("dial"), PowerCut)
        for count in (1, 2):
            self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
            tx = machine.journal()["active"]
            self.assertEqual((tx["state"], tx["step"], tx["resume"], self.counters(tx)),
                             ("verifying", "firmware", "verify", {"verify": count}))
            machine.cut_step = "verifying:smoke"
            self.assertIsInstance(machine.run("boot"), PowerCut)
        spawned = len(machine.spawned)
        self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        # The boot unit puts the packages back itself and leaves the checks of them to the run.
        tx = machine.journal()["active"]
        self.assertEqual((tx["state"], tx["step"], tx["resume"], self.counters(tx)),
                         ("rolling_back", "verify", "verify", {"verify": 3}))
        self.assertEqual(len(machine.spawned), spawned, "over the limit the installed copy works itself")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertAppsUntouched(machine.boot_calls)
        self.assertEqual(machine.run("boot"), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]), (tx_id, "attempts", "verify"))
        self.assertEqual(self.counters(tx), {"verify": 3})

    def test_the_fourth_return_to_a_release_nothing_was_changed_for_refuses_it(self):
        machine = self.machine
        tx_id = self.stage()
        machine.die_step = "applying:prepare"
        self.assertIsInstance(machine.run(env=DIRECT), Killed)
        machine.kill_on(lambda argv: argv[0] == "dpkg-deb")  # looking at the packages again
        self.keep_dying(3)
        self.assertEqual(self.counters(machine.journal()["active"]), {"run": 3})
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("refused", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"], self.counters(tx)),
                         (tx_id, "installer_error", "attempts", {"run": 4}))
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.journal()["bad"], {})

    def test_the_fourth_return_to_an_unfinished_check_in_one_boot_takes_the_release_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.kill_on(lambda argv: argv[0] == tool.PYTHON and str(machine.paths.smoke) in argv)
        self.assertIsInstance(machine.run(env=DIRECT), Killed)
        self.assertEqual(machine.place(), "verifying:smoke")
        self.keep_dying(3)
        self.assertEqual(self.counters(machine.journal()["active"]), {"run": 3})
        machine.on_command = lambda argv: None
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"], self.counters(tx)),
                         (tx_id, "attempts", "run", {"run": 4}))

    def test_a_commit_that_never_gets_done_ends_as_failed_with_the_packages_as_they_are(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.die_when = lambda what: str(machine.paths.committed_lock) in what
        self.assertIsInstance(machine.run(env=DIRECT), Killed)
        self.assertEqual(machine.place(), "committing:None")
        self.keep_dying(3)
        machine.calls.clear()
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("failed", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"], self.counters(tx)),
                         (tx_id, "commit_failed", "attempts", {"run": 4}))
        # dpkg is not touched: the release runs, checked, and only its name is not on record.
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.versions()[DIAL], "1.1.0")
        self.assertEqual(tx["observed_final"][DIAL], {"status": "ii ", "version": "1.1.0"})
        self.assertEqual((machine.status()["release"], machine.status()["release_match"]), (PLATFORM, False))

    def rollback_that_keeps_dying(self):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0"})
        tx_id = self.failing_release("R2", "1.2.0")
        # Whatever is put back, the unit dies under that dpkg.
        machine.kill_on(lambda argv: argv[:2] == ["dpkg", "--force-confold"] and not any("1.2.0" in part for part in argv))
        self.assertIsInstance(machine.run(env=DIRECT), Killed)
        self.assertEqual(machine.place(), "rolling_back:install")
        self.keep_dying(3)
        tx = machine.journal()["active"]
        self.assertEqual((tx["rollback"]["target"], tx["rollback"]["tried"], self.counters(tx)), ("from", [], {"rollback": 3}))
        return tx_id

    def test_a_way_back_that_was_tried_three_times_gives_way_to_the_images_release(self):
        machine = self.machine
        tx_id = self.rollback_that_keeps_dying()
        machine.on_command = lambda argv: None
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["rollback"]["target"], tx["rollback"]["tried"], tx["error"]["reason"]),
                         (tx_id, "base", ["from"], "dpkg"))
        self.assertEqual(self.counters(tx), {}, "the count starts again for the next way back")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.paths.committed_lock.read_bytes(), machine.paths.base_lock.read_bytes())

    def test_when_every_way_back_was_tried_three_times_the_apps_run_on_what_is_there(self):
        machine = self.machine
        tx_id = self.rollback_that_keeps_dying()
        self.keep_dying(1)
        tx = machine.journal()["active"]
        self.assertEqual((tx["rollback"]["target"], tx["rollback"]["tried"], self.counters(tx)), ("base", ["from"], {}))
        self.keep_dying(3)
        self.assertEqual(self.counters(machine.journal()["active"]), {"rollback": 3})
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        journal = machine.journal()
        tx = journal["history"][-1]
        self.assertIsNone(journal["active"])
        self.assertEqual((tx["id"], tx["state"], tx["error"]["reason"], tx["rollback"]["tried"]),
                         (tx_id, "failed", "dpkg", ["from", "base"]))
        self.assertEqual(self.counters(tx), {"rollback": 4})
        self.assertIn(WATCHER, tx["observed_final"])
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit))
            self.assertTrue(machine.units[unit]["active"])
        self.assertEqual(machine.status()["release_match"], False)
        # And that is the end of it: another run finds nothing to do.
        machine.calls.clear()
        self.assertEqual(machine.run(env=DIRECT), 0)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])



class DelegationTests(RecoveryTest):
    """The copy of the tool a release brought does the work on its own
    transaction; the installed copy watches it and ends what it cannot."""

    def assertRefusedByTheLauncher(self, tx_id, detail):
        machine = self.machine
        self.assertSettled("refused", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]), (tx_id, "installer_error", detail))
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.events[-1], "refused")
        self.assertEqual(machine.journal()["bad"], {})

    def assertTakenBackByTheLauncher(self, tx_id, detail):
        machine = self.machine
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]), (tx_id, "installer_error", detail))
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        return tx

    def test_a_copy_that_is_not_the_one_that_was_staged_is_not_run(self):
        def changed(installer):
            installer.write_bytes(installer.read_bytes() + b"\n# changed\n")

        def missing(installer):
            installer.unlink()

        def unrecorded(installer):
            journal = self.machine.journal()
            journal["staged"]["installer"]["sha256"] = None
            (self.machine.tree / "journal.json").write_text(json.dumps(journal))

        for spoil in (changed, missing, unrecorded):
            with self.subTest(spoil.__name__):
                machine = self.new_machine()
                tx_id = self.stage()
                spoil(machine.tree / "tx" / tx_id / "installer")
                self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertEqual(machine.spawned, [])
                self.assertRefusedByTheLauncher(tx_id, "damaged")

    def test_a_copy_damaged_after_the_packages_changed_has_the_release_taken_back(self):
        machine = self.machine
        tx_id = self.stage()
        machine.die_step = "applying:start"
        self.assertIsInstance(machine.run(), Killed)
        installer = machine.tree / "tx" / tx_id / "installer"
        installer.write_bytes(b"#!/bin/false\n")
        self.assertEqual(self.restart(), 0, machine.last_output())
        self.assertEqual(len(machine.spawned), 1)
        tx = self.assertTakenBackByTheLauncher(tx_id, "damaged")
        self.assertEqual(self.counters(tx), {"run": 1})

    def test_a_copy_that_fails_before_anything_changed_has_the_release_refused(self):
        machine = self.machine
        tx_id = self.stage()
        machine.delegate = 3
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertEqual(len(machine.spawned), 1)
        self.assertRefusedByTheLauncher(tx_id, "exit")
        self.assertIn("exit code 3", machine.last_output())

    def test_a_copy_that_fails_right_after_claiming_has_the_release_refused(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.run_fault.write_text("exit@applying:prepare\n")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRefusedByTheLauncher(tx_id, "exit")
        self.assertFalse(machine.paths.run_fault.exists())

    def test_a_copy_that_fails_after_the_packages_changed_has_the_release_taken_back(self):
        for place in ("applying:install", "applying:start", "verifying:firmware", "verifying:smoke"):
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.stage()
                machine.paths.run_fault.write_text(f"exit@{place}\n")
                self.assertEqual(machine.run("dial"), 0, machine.last_output())
                self.assertFalse(machine.paths.run_fault.exists(), "the fault is used up")
                self.assertEqual(len(machine.spawned), 1)
                self.assertIn("exit code 70", machine.last_output())
                tx = self.assertTakenBackByTheLauncher(tx_id, "exit")
                self.assertEqual(tx["attempts"]["delegate"], 1)
                self.assertEqual(self.counters(tx), {}, "the launcher was there all along: nothing came back to a step")
                self.assertEqual(machine.events[-2:], ["rolling_back", "rolled_back"])

    def test_a_copy_that_fails_in_its_rollback_has_the_rollback_finished(self):
        machine = self.machine
        tx_id = self.failing_release()
        (machine.tree / "fault").write_text("exit@rolling_back:start\n")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        # The reason the release failed stays the one on record.
        self.assertEqual((tx["id"], tx["error"]["reason"]), (tx_id, "dpkg"))
        self.assertFalse((machine.tree / "fault").exists())

    def test_a_copy_that_raises_has_the_release_taken_back(self):
        machine = self.machine
        tx_id = self.stage()
        seen = []

        def explode(argv):
            if argv[:2] == ["systemctl", "daemon-reload"] and not seen:
                seen.append(argv)
                raise RuntimeError("a bug in the release's installer")

        machine.on_command = explode
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertTakenBackByTheLauncher(tx_id, "exit")
        self.assertIn("RuntimeError", machine.output[-2])

    def test_a_copy_that_hangs_is_stopped_and_the_release_taken_back(self):
        machine = self.machine
        tx_id = self.stage()
        (machine.tree / "fault").write_text("hang@verifying:smoke\n")
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertTakenBackByTheLauncher(tx_id, "stalled")
        # Twenty minutes without a word in the journal.
        self.assertGreaterEqual(machine.mono - started, 1200)
        self.assertLess(machine.mono - started, 1200 + 600)
        self.assertEqual(machine.processes[-1].signals, [signal.SIGTERM])
        self.assertFalse((machine.tree / "fault").exists())
        self.assertEqual(tx["attempts"]["delegate"], 1)

    def test_a_copy_that_never_starts_working_has_the_release_refused(self):
        machine = self.machine
        tx_id = self.stage()
        machine.delegate = "hang"
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRefusedByTheLauncher(tx_id, "stalled")
        self.assertTrue(1200 <= machine.mono - started < 1260, machine.mono - started)

    def test_a_copy_that_ignores_the_request_to_stop_is_killed(self):
        machine = self.machine
        tx_id = self.stage()
        machine.delegate = "stubborn"
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRefusedByTheLauncher(tx_id, "stalled")
        self.assertEqual(machine.processes[-1].signals, [signal.SIGTERM, signal.SIGKILL])
        self.assertTrue(1210 <= machine.mono - started < 1270, machine.mono - started)

    def test_a_copy_that_works_for_ever_is_stopped_at_its_cap(self):
        machine = self.machine
        tx_id = self.stage()
        machine.delegate = "busy"
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRefusedByTheLauncher(tx_id, "stalled")
        self.assertTrue(4500 <= machine.mono - started < 4560, machine.mono - started)

    def test_a_copy_that_hangs_at_boot_is_stopped_within_the_boots_time(self):
        machine = self.machine
        tx_id = self.stage()
        (machine.tree / "fault").write_text("hang@applying:install\n")
        codes = machine.boot()
        self.assertEqual(codes, [0, 0], machine.last_output())
        tx = self.assertTakenBackByTheLauncher(tx_id, "stalled")
        self.assertTrue(180 <= machine.boot_seconds < 240, machine.boot_seconds)
        self.assertAppsUntouched(machine.boot_calls)
        self.assertEqual(tx["trigger"], "boot")

    def test_a_copy_that_took_the_unit_down_twice_is_not_started_a_third_time(self):
        machine = self.machine
        tx_id = self.stage("R1", {WATCHER: "1.1.0"})
        machine.kill_on(lambda argv: argv[:2] == ["dpkg", "--force-confold"] and "1.1.0" in argv[-1])
        self.assertIsInstance(machine.run(), Killed)
        self.assertIsInstance(self.restart(), Killed)
        tx = machine.journal()["active"]
        self.assertEqual((tx["attempts"]["delegate"], self.counters(tx)), (2, {"install": 1}))
        self.assertEqual(self.restart(), 0, machine.last_output())
        self.assertEqual(len(machine.spawned), 2)
        tx = self.assertTakenBackByTheLauncher(tx_id, "exhausted")
        self.assertEqual(self.counters(tx), {"install": 2})

    def test_a_copy_that_ended_well_is_counted_as_nothing(self):
        machine = self.machine
        tx_id = self.stage()
        machine.rauc_operation = "installing"
        for _ in range(4):
            self.assertEqual(machine.run("timer"), 0)
        self.assertEqual(len(machine.spawned), 4)
        self.assertEqual(machine.journal()["staged"]["attempts"]["delegate"], 0)
        machine.rauc_operation = "idle"
        self.assertEqual(machine.run("timer"), 0)
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["id"], tx_id)

    def test_delegation_can_be_switched_off(self):
        machine = self.machine
        self.stage()
        self.assertEqual(machine.run(env=DIRECT), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.spawned, [])
        self.assertEqual(machine.last()["attempts"]["delegate"], 0)

    def test_a_copy_started_without_its_launcher_does_nothing(self):
        machine = self.machine
        tx_id = self.stage()
        self.assertEqual(machine.main("run", "--delegated", "--trigger=manual"), 2)
        self.assertEqual(machine.main("run", "--delegated", "--trigger=manual", "--lock-fd=987"), 2)
        self.assertEqual(machine.main("boot", "--delegated", "--lock-fd=987", "--budget=10"), 2)
        self.assertEqual(machine.journal()["staged"]["id"], tx_id)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])


class BootTests(RecoveryTest):
    """The boot unit holds up the start of the apps: it has little time and
    must never leave them down."""

    def test_a_boot_without_time_to_install_leaves_the_release_to_the_run(self):
        machine = self.machine
        tx_id = self.stage()
        with mock.patch.object(tool, "BOOT_BUDGET", 100):
            self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        self.assertIn(machine.spawned[-1][-1], ("--budget=99", "--budget=100"))
        self.assertEqual((machine.journal()["staged"]["id"], machine.journal()["active"]), (tx_id, None))
        self.assertEqual([call for call in machine.boot_calls if call[0] in ("dpkg", "psplash-write")], [])
        self.assertEqual(machine.commands("systemctl", "mask"), [])
        self.assertEqual(machine.boot_calls[-1], ["systemctl", "start", "--no-block", BOOT_APPLY_UNIT])
        self.assertEqual(machine.run("boot"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["trigger"], self.counters(machine.last())), ("boot", {}))

    def test_a_boot_without_time_for_dpkg_leaves_an_interrupted_install_to_the_run(self):
        machine = self.machine
        self.stage()
        machine.cut_step = "applying:install"
        self.assertIsInstance(machine.run("dial"), PowerCut)
        with mock.patch.object(tool, "BOOT_BUDGET", 149):
            codes = machine.boot()
        self.assertEqual(codes, [0, 0], machine.last_output())
        self.assertEqual([call for call in machine.boot_calls if call[0] == "dpkg"], [])
        self.assertSettled("applied", "R1")
        # Both entries came back to the step, and both are counted.
        self.assertEqual(self.counters(machine.last()), {"install": 2})

    def test_a_boot_that_cannot_mask_the_units_does_not_install(self):
        machine = self.machine
        tx_id = self.stage()
        machine.mask_works = False
        self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        # Unmasked, the Dial's package would restart the Dial from inside dpkg and wait for this boot.
        self.assertEqual([call for call in machine.boot_calls if call[0] == "dpkg"], [])
        self.assertEqual((machine.journal()["staged"]["id"], machine.journal()["active"]), (tx_id, None))
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertIn(["systemctl", "unmask", "--runtime", *APP_UNITS], machine.boot_calls)
        # With the apps up it only costs an early restart of the Dial.
        machine.calls.clear()
        self.assertEqual(machine.run("boot"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertIn(["postinst", "systemctl", "restart", DIAL_UNIT], machine.calls)
        self.assertIn("could not be masked", "".join(machine.output[-3:]))

    def test_an_interrupted_install_is_not_continued_at_boot_without_the_mask(self):
        machine = self.machine
        self.stage()
        machine.cut_step = "applying:install"
        self.assertIsInstance(machine.run("dial"), PowerCut)
        machine.mask_works = False
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertEqual([call for call in machine.boot_calls if call[0] == "dpkg"], [])
        self.assertSettled("applied", "R1")

    def test_the_boot_unit_ends_within_its_budget_whatever_the_release_does(self):
        machine = self.machine
        self.stage()
        machine.delegate = "busy"
        codes = machine.boot()
        self.assertTrue(180 <= machine.boot_seconds < 240, machine.boot_seconds)
        self.assertEqual(codes, [0], machine.last_output())
        self.assertSettled("refused", PLATFORM)

    def test_a_bus_that_is_not_up_yet_is_asked_once(self):
        machine = self.machine
        self.stage()
        real = machine.cmd_busctl
        machine.cmd_busctl = lambda argv, env: (1, "", "Failed to connect to bus") if machine.booting else real(argv, env)
        self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        self.assertEqual(len([call for call in machine.boot_calls if call[:3] == ["busctl", "--system", "emit"]]), 1)
        self.assertEqual(machine.journal()["active"]["step"], "firmware")


class ExitTests(RecoveryTest):
    """Every way out of a boot or a run leaves the apps unmasked and started."""

    def assertAppsUp(self):
        for unit in APP_UNITS:
            self.assertFalse(self.machine.masked(unit), f"{unit} is masked")
            self.assertTrue(self.machine.units[unit]["active"], f"{unit} does not run")

    def test_an_error_in_the_middle_of_an_install_leaves_the_apps_running(self):
        machine = self.machine
        tx_id = self.stage()
        seen = []

        def explode(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not seen:
                seen.append(argv)
                raise RuntimeError("something nobody foresaw")

        machine.on_command = explode
        self.assertEqual(machine.run("dial", env=DIRECT), 1, machine.last_output())
        self.assertIn("RuntimeError", machine.last_output())
        self.assertAppsUp()
        self.assertEqual(machine.place(), "applying:install")
        self.assertEqual((machine.status()["state"], machine.status()["step"]), ("applying", "install"))
        self.assertIn(["systemctl", "unmask", "--runtime", *APP_UNITS], machine.calls)
        # systemd starts the unit again: the attempt is counted and the install goes on.
        machine.tick(20)
        self.assertEqual(machine.run("dial", env=DIRECT), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["id"], self.counters(machine.last())), (tx_id, {"install": 1}))

    def test_an_error_before_the_journal_is_read_still_starts_the_apps(self):
        machine = self.machine
        self.stage()
        # What a run that was killed under dpkg leaves when nothing cleans up after it.
        machine.cmd_systemctl(["mask", "--runtime", *APP_UNITS], {})
        machine.cmd_systemctl(["stop", BACKEND_UNIT], {})
        machine.calls.clear()
        for command in (("run", "--trigger=dial"), ("boot",)):
            with self.subTest(command[0]):
                with mock.patch.object(tool, "slot_identity", side_effect=RuntimeError("boom")):
                    if command[0] == "boot":
                        machine.reboot()
                        machine.cmd_systemctl(["mask", "--runtime", *APP_UNITS], {})
                    self.assertEqual(machine.main(*command), 1, machine.last_output())
                if command[0] == "boot":
                    self.assertEqual(machine.queued, {*APP_UNITS, RAUC_UNIT, BOOT_APPLY_UNIT})
                    self.assertIn(["systemctl", "reset-failed", RESTART_UNIT], machine.calls)
                    machine.finish_boot()
                self.assertAppsUp()
                self.assertEqual(machine.status()["state"], "staged")

    def test_a_terminated_run_leaves_the_apps_running_and_is_continued(self):
        machine = self.machine
        tx_id = self.stage()
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        sent = []

        def terminate(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not sent:
                sent.append(argv)
                os.kill(os.getpid(), signal.SIGTERM)  # systemctl stop, a shutdown, the unit's timeout
                for _ in range(1000):
                    pass
                self.fail("the signal did not arrive")

        machine.on_command = terminate
        machine.mono = 5000.0
        self.assertEqual(machine.run("timer"), 1, machine.last_output())
        self.assertIn("terminated", machine.last_output())
        self.assertAppsUp()
        self.assertEqual(machine.place(), "applying:install")
        self.assertEqual(machine.status()["state"], "applying")
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN, "the handler of before is back")
        # Whoever stops the unit does not want the night's restart from it.
        self.assertEqual(machine.commands("systemctl", "start", RESTART_UNIT), [])
        self.assertTrue(machine.paths.nightly_pending.exists())
        self.assertEqual(self.restart("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["id"], tx_id)
        self.assertFalse(machine.paths.nightly_pending.exists())

    def test_a_terminated_boot_unit_leaves_the_apps_to_start_and_the_rest_to_the_run(self):
        machine = self.machine
        self.stage()
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        sent = []

        def terminate(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not sent:
                sent.append(argv)
                os.kill(os.getpid(), signal.SIGTERM)
                for _ in range(1000):
                    pass
                self.fail("the signal did not arrive")

        machine.on_command = terminate
        codes = machine.boot()
        self.assertEqual(codes, [1, 0], machine.last_output())
        self.assertEqual(machine.queued, {*APP_UNITS, RAUC_UNIT, BOOT_APPLY_UNIT})
        self.assertSettled("applied", "R1")
        self.assertEqual(self.counters(machine.last()), {"install": 1})

    def test_a_run_that_cannot_finish_says_so_with_its_exit_code(self):
        machine = self.machine
        self.stage()
        # Every write of the next step fails, on both filesystems, and nothing can be put back either.
        with mock.patch.object(tool.Engine, "rollback", side_effect=RuntimeError("no way")), \
                mock.patch.object(tool.Engine, "install", side_effect=RuntimeError("no way")):
            self.assertEqual(machine.run(env=DIRECT), 1, machine.last_output())
        self.assertAppsUp()
        self.assertIsNotNone(machine.journal()["active"])
        self.assertEqual(machine.run(env=DIRECT), 0, machine.last_output())
        self.assertSettled("applied", "R1")

    def test_a_deferral_and_a_refusal_leave_the_apps_as_they_were(self):
        machine = self.machine
        self.stage()
        pids = {unit: state["pid"] for unit, state in machine.units.items()}
        machine.paths.usb_updating.write_text("")
        self.assertEqual(machine.run(), 0)
        machine.paths.usb_updating.unlink()
        machine.free_root = 1 << 20
        self.assertEqual(machine.run(), 0)
        self.assertSettled("refused", PLATFORM)
        self.assertEqual({unit: state["pid"] for unit, state in machine.units.items()}, pids)
        self.assertEqual(machine.commands("systemctl", "mask"), [])

