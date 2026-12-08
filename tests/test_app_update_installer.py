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

    def __init__(self, machine, code):
        self.machine, self.code = machine, code
        self.pid = 4000 + len(machine.processes)
        self.signals = []
        machine.processes.append(self)

    def poll(self):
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
        self.seen_steps = []
        self.dpkg = {}                      # package -> (status, version)
        self.others = {"libc6": ("2.36-9", ""), "postfix": ("3.7", "mail-transport-agent")}
        self.dpkg_fails = lambda fields: False
        self.dpkg_locked = 0
        self.dpkg_breaks_firmware = False
        self.units, self.booting, self.queued = {}, False, set()
        self.mask_works, self.persistent_masks = True, set()
        self.restart_fails = set()
        self.rauc_operation = "idle"
        self.backend_log = ""
        self.esp_version, self.esp_dead = BASE_VERSIONS[FIRMWARE], False
        self.flash_seconds, self.flash_until, self.flash_works = 20.0, None, True
        self.flashing_disabled = False
        self.backend_ready_at, self.backend_init_seconds = 0.0, 4.0
        self.dial_started_at, self.dial_fixed = 0.0, False
        self.notifications = []
        self.smoke_overrides = {}
        self.http_overrides = {}
        self.launcher_api = [1]
        self.smoke_report_works = True
        self.free_user = self.free_root = 4 << 30
        self.write_errors = lambda path: None
        self.delegate = "run"               # or "hang", or an exit code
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
        for name, replacement in replacements.items():
            patcher = mock.patch.object(tool, name, replacement)
            patcher.start()
            self.test.addCleanup(patcher.stop)
        environment = mock.patch.dict(os.environ, {"METICULOUS_APP_UPDATE_ROOT": str(self.root)})
        environment.start()
        self.test.addCleanup(environment.stop)
        for name in ("RAUC_BUNDLE_MOUNT_POINT", "RAUC_CURRENT_BOOTNAME", "METICULOUS_APP_UPDATE_NO_DELEGATE"):
            os.environ.pop(name, None)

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
        if dial["active"] and self.mono >= self.dial_started_at + 3:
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
        elif self.cut_step is not None and place == self.cut_step:
            self.cut_step = None
            self.dying = PowerCut(f"{what} at {place}")
        elif self.die_step is not None and place == self.die_step:
            self.die_step = None
            self.dying = Died(137)
        if self.dying:
            raise self.dying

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
        if self.masked(unit) or unit in self.restart_fails:
            return False
        if state["active"] and not restart:
            return True
        state.update(active=True, pid=state["pid"] + 1000, started=self.mono, entered=self.mono + 0.5)
        if unit == BACKEND_UNIT:
            self.backend_ready_at = self.mono + self.backend_init_seconds
            stamped = tool.firmware_bin_version(self.paths.firmware_bin)
            if stamped != self.esp_version and not self.flashing_disabled and not self.esp_dead:
                # A backend that starts on other firmware files flashes them.
                self.flash_until = self.mono + self.flash_seconds
                self.backend_log += f"Firmware {self.esp_version} is outdated, upgrading\n"
        if unit == DIAL_UNIT:
            self.dial_started_at = self.mono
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
                if unit not in self.units:
                    if unit == RESTART_UNIT and verb == "start":
                        for app in (BACKEND_UNIT, DIAL_UNIT):
                            self.start_unit(app, restart=True)
                    continue
                if self.masked(unit):
                    return (1, "", f"Failed to {verb} {unit}: Unit {unit} is masked.\n")
                if self.booting:
                    self.queued.add(unit)  # the boot gets to it once this unit is out of the way
                    self.test.assertIn("--no-block", flags, "a blocking start at boot waits for itself")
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
            "backend_initialized": self.mono >= self.backend_ready_at,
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
        if self.delegate == "hang":
            return Process(self, None)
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
                if process.code is None:
                    process.code = -signum

    # -- driving it ----------------------------------------------------------

    def main(self, *argv, env=None):
        """Run the installer once. The exit code, or what it died of."""
        out = io.StringIO()
        try:
            with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                return tool.main(list(argv))
        except Died as died:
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
        mark = len(self.calls)
        codes = [self.main("boot")]
        asked = ["systemctl", "start", "--no-block", BOOT_APPLY_UNIT] in self.calls[mark:]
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

    def bundle(self, release, changes=None, revision=BASE_REVISION, payload=None, name=None, **fields):
        """The mounted bundle of an app release: the base with some packages
        at other versions. `payload` limits which of them the bundle brings."""
        changes = changes or {}
        debs = dict(self.base_debs)
        for package, version in changes.items():
            build = ""
            if isinstance(version, tuple):
                version, build = version
            debs[package] = make_deb(package, version, build, **fields.get(package.split("-", 1)[1].replace("-", "_"), {}))
        lock = make_lock(release, "app", debs, revision)
        mount = self.root / "bundles" / (name or release)
        (mount / "debs").mkdir(parents=True)
        (mount / "app-lock.json").write_text(json.dumps(lock))
        shutil.copy(TOOL, mount / "installer")
        for package in changes if payload is None else payload:
            (mount / "debs" / deb_name(package, lock["apps"][package]["version"])).write_bytes(debs[package])
        return mount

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
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.machine = Machine(self, Path(folder.name) / "root", self.slot).install_image()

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


class ApplyTests(InstallerTest):
    def test_a_staged_release_is_installed_checked_and_committed(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"})
        self.assertEqual(machine.stage(mount), 0, machine.last_output())
        tx_id = machine.journal()["staged"]["id"]
        machine.calls.clear()
        machine.events.clear()
        self.assertEqual(machine.run("dial"), 0, machine.last_output())
        self.assertSettled("applied", "R1")


if __name__ == "__main__":
    unittest.main()
