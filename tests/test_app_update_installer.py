"""The app update installer, scripts/meticulous-app-update, without a machine.

The installer reaches the machine through a handful of functions (commands,
HTTP, clocks, the changes it makes to files). The tests replace them with a
machine made of a folder and a few dictionaries: a dpkg that installs fake
package files, a systemd that keeps units, a backend that answers. Power is
cut by raising at any one of the changes the installer makes, after which no
further change gets through until the machine is booted again; that is how
every step of an install is interrupted and recovered from here.
"""

import ast
import contextlib
import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import lzma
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
# Revisions of the shot database, oldest first: the image's backend is at the middle one.
OLD_REVISION, BASE_REVISION, NEW_REVISION = "b71d84a4c2ef", "c4d2e9f1a7b3", "d0e1f2a3b4c5"
REVISIONS = ["ebb6a77afd0e", OLD_REVISION, BASE_REVISION, NEW_REVISION]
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
# The tests replace these with a machine of their own; a few need the real ones.
REAL_SPAWN, REAL_KILL_GROUP = tool.spawn, tool.kill_group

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


class Endless(BaseException):
    """One call of the installer went on for days: on a machine it would never end."""


ENDLESS = 3 * 86400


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


def backend_at(revision):
    """The control fields of a backend that needs this database revision and
    can convert between it and every older one."""
    known = REVISIONS[:REVISIONS.index(revision) + 1]
    return {"Meticulous-Db-Revision": revision, "Meticulous-Db-Revisions": " ".join(known)}


def convert(path, target):
    """Take a shot database to another revision the way the backend does: a
    revision brings a table of its own, and going back below it drops that."""
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        (current,) = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        here, there = REVISIONS.index(current), REVISIONS.index(target)
        for revision in REVISIONS[here + 1:there + 1]:
            connection.execute(f"CREATE TABLE of_{revision} (note)")
        for revision in REVISIONS[there + 1:here + 1]:
            connection.execute(f"DROP TABLE of_{revision}")
        connection.execute("UPDATE alembic_version SET version_num = ?", (target,))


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
        self.fields = {}                    # package -> the control fields of what is installed
        self.migrate_fails = lambda revision: False
        self.converts = True                # whether a backend converts the database when it starts
        self.history_works = None           # whether the running backend could use the database
        self.others = {"libc6": ("2.36-9", ""), "postfix": ("3.7", "mail-transport-agent")}
        self.dpkg_fails = lambda fields: False
        self.dpkg_locked = 0
        self.dpkg_breaks_firmware = False
        self.units, self.booting, self.queued = {}, False, set()
        self.mask_works, self.persistent_masks = True, set()
        self.start_fails = lambda unit: False   # the start job of a unit fails
        self.broken = set()                     # (package, version) that starts and never works
        self.rauc_operation = "idle"
        self.depth, self.entered = 0, 0.0       # calls of the installer under way, and when the first began
        self.backend_log = ""
        self.esp_version, self.esp_dead = BASE_VERSIONS[FIRMWARE], False
        # A backend that holds its flash until the machine rests, and reports
        # firmware_flash_held and firmware_flashing. Without it, the backend
        # of before: it flashes as it starts and the ESP32 is silent meanwhile.
        self.backend_holds, self.hold = False, None
        # A preheat keeps the status "idle", and the backend holds the flash
        # until it ends: the user means to brew soon.
        self.preheating = False
        self.settle_seconds, self.reboot_seconds, self.reboot_until = 120.0, 10.0, None
        # Once it answers again, the new firmware runs its boot purge (status
        # "boot") for some seconds more.
        self.boot_purge_seconds, self.boot_purge_until = 2.5, None
        self.machine_status = "idle"            # what the ESP32 last reported: "heating" in a shot
        self.flash_seconds, self.flash_until, self.flash_works = 20.0, None, True
        self.flashes = []                       # [start, end] of each flash the backend started
        self.flashing_disabled = False
        self.backend_ready_at, self.backend_init_seconds = 0.0, 4.0
        self.dial_started_at, self.dial_fixed, self.dial_marks_due = 0.0, False, True
        self.notifications = []
        self.smoke_overrides = {}
        self.http_overrides = {}
        self.launcher_api, self.launcher_migrates = [1], True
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
        # Power is cut by the tests, not by the host: nothing here needs the disk to have it.
        self.patchers.append(mock.patch.object(os, "fsync", lambda fd: None))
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

    @property
    def machine_status(self):
        return self._machine_status

    @machine_status.setter
    def machine_status(self, status):
        if status != getattr(self, "_machine_status", None):
            self.status_since = self.mono
        self._machine_status = status
        if self.hold is not None and status != "idle":
            self.hold["settle"] = True

    def start_flash(self):
        """The backend flashes the firmware files."""
        self.flash_until = self.mono + self.flash_seconds
        self.flashes.append([self.mono, self.flash_until])
        self.backend_log += f"Firmware {self.esp_version} is outdated, upgrading\n"

    def held_flash_due(self):
        """A held flash starts on an idle machine: at once when the backend
        found it idle, else once it has stayed idle for the settle."""
        hold = self.hold
        if hold is None or self.flash_until is not None or self.machine_status != "idle" or self.preheating:
            return
        if hold["settle"] and self.mono - self.status_since < self.settle_seconds:
            return
        self.hold = None
        self.start_flash()

    def backend_stops(self):
        """SIGTERM: a backend that holds lets a flash that runs end first, and
        its hold goes with it."""
        if self.backend_holds and self.flash_until is not None:
            self.tick(self.flash_until - self.mono)
        self.hold = None

    def tick(self, seconds=0.0):
        if self.dying:
            raise self.dying
        self.mono += seconds
        self.now += seconds
        if self.depth and self.mono - self.entered > ENDLESS:
            raise Endless(f"still at work after {int(self.mono - self.entered)} s")
        if self.flash_until is not None and self.mono >= self.flash_until:
            ended, self.flash_until = self.flash_until, None
            if self.flash_works:
                self.esp_version = tool.firmware_bin_version(self.paths.firmware_bin)
            if self.backend_holds:
                # The ESP32 resets and boots the new firmware: silent a while.
                self.reboot_until = ended + self.reboot_seconds
        if self.reboot_until is not None and self.mono >= self.reboot_until:
            self.boot_purge_until = self.reboot_until + self.boot_purge_seconds
            self.reboot_until = None
        if self.boot_purge_until is not None and self.mono >= self.boot_purge_until:
            self.boot_purge_until = None
        self.held_flash_due()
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
            answer = {"installer_api": self.launcher_api, "journal_schema": 1}
            if self.launcher_migrates:
                answer["db_migration"] = True
            return tool.Done(0, json.dumps(answer), "")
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
            self.dpkg[package], self.fields[package] = ("ii ", fields["Version"]), fields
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
        if "${Meticulous-Db-Revisions}" in argv[1]:
            self.test.assertEqual(argv[2:], [BACKEND])
            return f"{self.dpkg[BACKEND][0]}\t{self.fields.get(BACKEND, {}).get('Meticulous-Db-Revisions', '')}\n"
        lines = [f"{name}\t{self.dpkg[name][0]}\t{self.dpkg[name][1]}" for name in argv[2:] if name in self.dpkg]
        missing = [name for name in argv[2:] if name not in self.dpkg]
        return (1 if missing else 0, "\n".join(lines) + "\n", "".join(f"no packages found matching {n}\n" for n in missing))

    def cmd_meticulous_backend(self, argv, env):
        """`migrate-db` of the installed backend: whole or not at all."""
        self.test.assertEqual((argv[0], len(argv)), ("migrate-db", 2))
        self.test.assertEqual(env, {"HISTORY_PATH": str(self.paths.history_db.parent)})
        self.test.assertFalse(self.units[BACKEND_UNIT]["active"], "the backend still runs")
        known = self.fields.get(BACKEND, {}).get("Meticulous-Db-Revisions", "").split()
        if self.dpkg[BACKEND][0] != "ii " or not known:
            return (2, "", "error: unrecognized subcommand 'migrate-db'\n")
        self.effect(f"the backend begins to convert to {argv[1]}")
        if self.migrate_fails(argv[1]) or argv[1] not in known or tool.db_revision(self.paths) not in known:
            return (1, "", f"database is locked\n")
        convert(self.paths.history_db, argv[1])
        self.effect(f"the backend has converted to {argv[1]}")
        return ""

    def backend_opens_history(self):
        """A backend that starts converts the database to its own revision and
        goes on recording; one that does not know the revision leaves it alone
        and runs without."""
        known = self.fields.get(BACKEND, {}).get("Meticulous-Db-Revisions", "").split()
        if not known or not self.paths.history_db.is_file():
            return
        current = tool.db_revision(self.paths)
        self.history_works = current in known and (self.converts or current == known[-1])
        if self.history_works:
            convert(self.paths.history_db, known[-1])
            self.record("recorded later")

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
        if unit == BACKEND_UNIT and state["active"]:
            self.backend_stops()
        if self.start_fails(unit):
            state["active"] = False
            return False
        state.update(active=True, pid=state["pid"] + 1000, started=self.mono, entered=self.mono + 0.5)
        if unit == BACKEND_UNIT:
            self.backend_opens_history()
            self.backend_ready_at = self.mono + self.backend_init_seconds
            stamped = tool.firmware_bin_version(self.paths.firmware_bin)
            if stamped != self.esp_version and not self.flashing_disabled and not self.esp_dead:
                if self.backend_holds:
                    # It holds the flash while the machine is busy.
                    self.hold = {"settle": self.machine_status != "idle"}
                    self.backend_log += (f"Firmware {self.esp_version} will be upgraded once the machine rests "
                                         f"(status: {self.machine_status})\n")
                    self.held_flash_due()
                else:
                    # A backend that starts on other firmware files flashes them.
                    self.start_flash()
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
                if unit == BACKEND_UNIT and self.units[unit]["active"]:
                    self.backend_stops()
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
        answer = {
            "backend_initialized": self.mono >= self.backend_ready_at and (BACKEND, self.dpkg[BACKEND][1]) not in self.broken,
            "esp32_responding": not flashing and not self.esp_dead,
            "firmware_version": self.esp_version,
            "machine_status": self.machine_status,
        }
        if self.backend_holds:
            # The ESP32 answers with its old firmware until the flash resets
            # it, is silent while it boots, and then reports the new one.
            booting = self.reboot_until is not None
            if self.boot_purge_until is not None:
                answer["machine_status"] = "boot"
            answer.update(
                esp32_responding=not booting and not self.esp_dead,
                firmware_version=None if booting else self.esp_version,
                firmware_flashing=flashing, firmware_flash_held=self.hold is not None,
            )
        return answer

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
        # The copy in the release's folder is this very file: run it here,
        # as the file it was started from.
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(tool, "__file__", argv[2]):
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
        if not self.depth:
            self.entered = self.mono
        self.depth += 1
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
            self.depth -= 1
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
        self.hold, self.reboot_until, self.boot_purge_until, self.status_since = None, None, None, self.mono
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

    def install_image(self, revision=BASE_REVISION, **backend):
        """An image that can take app releases, freshly installed. `backend`
        adds control fields to its backend's package."""
        self.base_debs = {package: make_deb(package, version) for package, version in BASE_VERSIONS.items()}
        self.base_debs[BACKEND] = make_deb(BACKEND, BASE_VERSIONS[BACKEND], **backend)
        self.paths.base_dir.mkdir(parents=True, exist_ok=True)
        for package, data in self.base_debs.items():
            (self.paths.base_dir / deb_name(package, BASE_VERSIONS[package])).write_bytes(data)
            self.dpkg[package] = ("ii ", BASE_VERSIONS[package])
            self.fields[package] = json.loads(data.split(b"\n", 1)[0])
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
        mount.mkdir(parents=True)
        (mount / "app-lock.json").write_text(json.dumps(lock))
        shutil.copy(TOOL, mount / "installer")
        for package in changes if payload is None else payload:
            (mount / deb_name(package, lock["apps"][package]["version"])).write_bytes(debs[package])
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

    def shot_history(self, revision):
        """A shot database with something in it that each revision brought."""
        self.history_db(REVISIONS[0])
        with contextlib.closing(sqlite3.connect(self.paths.history_db)) as connection:
            connection.execute("PRAGMA journal_mode=WAL").fetchall()
            connection.execute("CREATE TABLE shot (name)")
            connection.commit()
        convert(self.paths.history_db, revision)
        self.record("recorded before")
        with contextlib.closing(sqlite3.connect(self.paths.history_db)) as connection, connection:
            for known in REVISIONS[1:REVISIONS.index(revision) + 1]:
                connection.execute(f"INSERT INTO of_{known} VALUES ('only here')")

    def record(self, shot):
        with contextlib.closing(sqlite3.connect(self.paths.history_db)) as connection, connection:
            connection.execute("INSERT INTO shot VALUES (?)", (shot,))

    def read_history(self, path=None):
        """What is in a shot database: its revision, the shots, and the
        revisions whose own data it still has."""
        with contextlib.closing(sqlite3.connect(path or self.paths.history_db)) as connection:
            (revision,) = connection.execute("SELECT version_num FROM alembic_version").fetchone()
            shots = [name for (name,) in connection.execute("SELECT name FROM shot")]
            data = [
                known for known in REVISIONS[1:REVISIONS.index(revision) + 1]
                if connection.execute(f"SELECT note FROM of_{known}").fetchall() == [("only here",)]
            ]
        return revision, shots, data

    def history_files(self):
        """What is in the history's folder, SQLite's own files aside."""
        return sorted(path.name for path in self.paths.history_db.parent.iterdir()
                      if not path.name.endswith(("-wal", "-shm")))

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
            file = mount / deb_name(BACKEND, "1.1.0")
            file.write_bytes(file.read_bytes()[:-1] + b"y")

        def other_size(mount):
            file = mount / deb_name(BACKEND, "1.1.0")
            file.write_bytes(file.read_bytes() + b"y")

        def unlisted(mount):
            (mount / "meticulous-extra_1.0_arm64.deb").write_bytes(make_deb("meticulous-extra", "1.0"))

        def base_name(mount):
            # A package of the lockfile under another name than its pin gives it.
            (mount / deb_name(BACKEND, "1.1.0")).rename(mount / "meticulous-backend.deb")

        def folder(mount):
            (mount / "more.deb").mkdir()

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
        (mount / deb_name(BACKEND, "1.1.0")).rename(mount / deb_name(BACKEND, "1.2.0"))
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
        # It is shown against the release committed when it was called back, not against nothing.
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["from_release"], shown["to_release"]), (waiting, "R0", "R2"))
        self.assertEqual(shown["changes"], [{"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}])
        self.assertEqual((shown["restarts"], shown["firmware"]["changed"]), ([BACKEND_UNIT, DIAL_UNIT], False))
        self.assertIn(["systemctl", "start", "--no-block", ATTRIBUTES_UNIT], machine.calls)
        # Nothing waits any more: the next trigger installs nothing.
        self.assertEqual(machine.run("timer"), 0)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.status()["transaction"], shown)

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

    def test_a_release_that_waited_while_another_was_committed_is_shown_against_that_one(self):
        machine = self.machine
        first = machine.bundle("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.stage(first), 0)
        self.claim()
        waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        self.assertEqual(machine.journal()["staged"]["over"]["release"], PLATFORM)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        # R1 is now what R2 waits to replace.
        self.assertEqual(machine.journal()["staged"]["over"]["release"], "R1")
        self.assertEqual(machine.stage(first, "hawkbit"), 0, machine.last_output())
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "already_installed")
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["error"]["reason"]), (waiting, "recalled"))
        self.assertEqual((shown["from_release"], shown["to_release"]), ("R1", "R2"))
        self.assertEqual(shown["changes"], [
            {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"},
        ])

    def test_a_release_that_waits_is_shown_against_a_commit_of_an_older_copy(self):
        machine = self.machine
        first = machine.bundle("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.stage(first), 0)
        self.claim()
        waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        # A copy of this tool from before `over` commits R1, or this one is
        # cut off between the commit and the end of the transaction.
        with mock.patch.object(tool, "waits_over", lambda paths, record: None):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.journal()["staged"]["over"]["release"], PLATFORM)
        changes = [
            {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"},
        ]
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["from_release"], shown["changes"]), (waiting, "R1", changes))
        # Called back in that state, it keeps R1 as what it waited to replace.
        self.assertEqual(machine.stage(first, "hawkbit"), 0, machine.last_output())
        self.assertEqual(machine.journal()["history"][-1]["over"]["release"], "R1")
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["error"]["reason"]), (waiting, "recalled"))
        self.assertEqual((shown["from_release"], shown["changes"]), ("R1", changes))

    def test_a_release_refused_before_it_was_looked_at_is_shown_against_what_it_waited_for(self):
        machine = self.machine
        first = machine.bundle("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.stage(first), 0)
        self.claim()
        waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        with mock.patch.object(tool, "waits_over", lambda paths, record: None):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        # Its lockfile spoiled meanwhile: refused before `from` is known.
        folder = machine.tree / "tx" / waiting
        lock = json.loads((folder / "app-lock.json").read_text())
        lock["apps"][DIAL]["sha256"] = "0" * 64
        (folder / "app-lock.json").write_text(json.dumps(lock))
        self.assertEqual(machine.run(), 0, machine.last_output())
        last = machine.last()
        self.assertEqual(
            (last["id"], last["state"], last["error"]["reason"], last["from"]), (waiting, "refused", "lock_invalid", None),
        )
        shown = machine.status()["transaction"]
        self.assertEqual((shown["from_release"], shown["changes"]), ("R1", [
            {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"},
        ]))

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

    def test_a_cleanup_never_takes_the_folder_a_handler_has_just_made(self):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"})
        machine.use_slot()
        make, came = tool.fs_mkdir, []

        def clear_up():
            # What a run does as it begins, with the journal locked.
            other = tool.Context(machine.paths, machine.slot, "run")
            try:
                with other.journal.locked(timeout=0):
                    tool.cleanup(other, other.journal.read())
                came.append("cleared up")
            except tool.LockTimeout:
                came.append("had to wait")

        def fs_mkdir(path, mode=0o700):
            make(path, mode)
            if Path(path).parent.name == "incoming":
                clear_up()  # the folder is there, and nobody holds its lock yet

        def later(path):
            if path.name == "app-lock.json" and path.parent.parent.name == "incoming":
                clear_up()  # the first file goes into the folder
            return None

        machine.write_errors = later
        with mock.patch.object(tool, "fs_mkdir", fs_mkdir):
            self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
        self.assertEqual(came, ["had to wait", "cleared up"])
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")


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

        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.versions(), dict(BASE_VERSIONS, **{BACKEND: "1.1.0", DIAL: "1.1.0", WATCHER: "1.1.0"}))
        self.assertEqual(machine.paths.committed_lock.read_text(), (mount / "app-lock.json").read_text())

        # The release's own copy did the work, under the launcher's lock.
        folder = machine.tree / "tx" / tx_id
        self.assertEqual(len(machine.spawned), 1)
        spawned = machine.spawned[0]
        self.assertEqual(spawned[:6], [tool.PYTHON, "-I", str(folder / "installer"), "run", "--delegated", "--trigger=idle"])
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
                         (tx_id, "applied", None, "idle", "usb", None, None))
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
        self.assertEqual((status["transaction"]["id"], status["transaction"]["trigger"]), (tx_id, "idle"))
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

    def test_the_idle_trigger_waits_a_moment_for_rauc_to_finish(self):
        machine = self.machine
        tx_id = self.stage()
        machine.rauc_operation = "installing"
        started = machine.mono

        def done_later(argv):
            if machine.mono - started > 12:
                machine.rauc_operation = "idle"

        machine.on_command = done_later
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertGreater(machine.last()["times"]["started"] - int(machine.now - (machine.mono - started)), 11)

        # And gives up after half a minute.
        machine = self.new_machine()
        tx_id = self.stage()
        machine.paths.usb_updating.write_text("")
        started = machine.mono
        self.assertEqual(machine.run("idle"), 0)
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
        self.assertEqual(machine.run("idle"), 0)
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

    def test_a_backend_that_says_it_flashes_is_never_stopped(self):
        """A newer backend keeps the ESP32 answering with its old firmware
        while it writes the new one, so a silent ESP32 is no sign of its
        flash. Without taking its word the installer stops it in the middle
        of a flash, and a flash that outlasts the backend's own wait leaves
        the ESP32 without firmware."""
        machine = self.machine
        machine.backend_holds = True
        # A boot purge longer than a poll, so a look lands in it.
        machine.boot_purge_seconds = 2 * tool.POLL + 1
        self.stage()
        # Nothing in the log: only the backend's word shows the flash.
        machine.flash_until = machine.mono + 100
        seen = []
        machine.on_command = lambda argv: seen.append(machine.flash_until) if argv[:2] == ["systemctl", "stop"] else None
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(seen, [None], "the backend was stopped once, after the flash")
        self.assertEqual(machine.backend_log, "")
        # Nor before the ESP32 booted the new firmware: what worked before is
        # measured with the ESP32 answering, so a release that breaks it is
        # caught, and not in its boot purge, which reads as a busy machine
        # and puts the release off.
        self.assertIs(machine.last()["baseline"]["checks"]["esp32_responding"], True)

        # A flash that does not end within ten minutes: not now.
        machine = self.new_machine()
        machine.backend_holds = True
        tx_id = self.stage()
        machine.flash_until = machine.mono + 5000
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertDeferred("firmware_flash", tx_id)
        self.assertTrue(tool.FLASH_GUARD <= machine.mono - started < tool.FLASH_GUARD + 100, machine.mono - started)

    def test_a_shot_is_never_cut_short(self):
        for status in ("heating", "closing valve", "purge"):
            with self.subTest(status):
                machine = self.new_machine()
                tx_id = self.stage()
                machine.machine_status = status
                self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertDeferred("machine_busy", tx_id)
                self.assertEqual(machine.events, [])
                # Once the machine is idle again the release goes in.
                machine.machine_status = "idle"
                self.assertEqual(machine.run("timer"), 0, machine.last_output())
                self.assertSettled("applied", "R1")
        # The Dial alone is restarted: it waits all the same.
        machine = self.new_machine()
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.machine_status = "heating"
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertDeferred("machine_busy", tx_id)
        # A release that leaves backend and Dial alone does not wait.
        machine = self.new_machine()
        self.stage("R1", {WATCHER: "1.1.0"})
        machine.machine_status = "heating"
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")

    def test_the_dial_is_not_restarted_in_a_shot_started_from_it_during_the_install(self):
        for seconds, waited in ((100, True), (5000, False)):
            with self.subTest(seconds=seconds):
                machine = self.new_machine()
                self.stage("R1", {DIAL: "1.1.0"})
                shot = {}

                def start_a_shot(argv, machine=machine, shot=shot, seconds=seconds):
                    if argv[:1] == ["dpkg"] and "-i" in argv and not shot:
                        machine.machine_status = "heating"
                        shot["ends"] = machine.mono + seconds

                def nap(duration, machine=machine, shot=shot, real=machine.sleep):
                    real(duration)
                    if shot and machine.mono >= shot["ends"]:
                        machine.machine_status = "idle"

                seen = []
                machine.on_command = lambda argv, hook=start_a_shot, machine=machine: (
                    hook(argv),
                    seen.append(machine.machine_status) if argv == ["systemctl", "restart", DIAL_UNIT] else None,
                )
                with mock.patch.object(tool, "sleep", nap):
                    self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertSettled("applied", "R1")
                if waited:
                    self.assertEqual(seen, ["idle"], "the Dial was restarted once the shot was over")
                else:
                    # A machine that stays busy holds the Dial's restart up for a while only.
                    self.assertEqual(seen, ["heating"])
                    self.assertTrue(tool.SHOT_WAIT <= machine.mono - (shot["ends"] - seconds) < tool.SHOT_WAIT + 200)
                    self.assertIn("the Dial is restarted all the same", "".join(machine.output))

    def test_the_way_back_waits_for_a_shot_started_while_the_release_was_checked(self):
        for seconds, waited in ((200, True), (ENDLESS, False)):
            with self.subTest(seconds=seconds):
                machine = self.new_machine()
                self.stage("R1", {BACKEND: "1.1.0", WEB_UI: "1.1.0"})
                stops, shot = [], {}

                def hook(argv, machine=machine, shot=shot, seconds=seconds, stops=stops):
                    if argv[:2] == ["systemctl", "start"] and BACKEND_UNIT in argv and not shot:
                        # The new backend is up: a shot starts, and the web UI turns out broken.
                        machine.machine_status = "heating"
                        shot["ends"] = machine.mono + seconds
                        machine.http_overrides[tool.WEB_UI_URL] = (502, None)
                    if argv[:2] == ["systemctl", "stop"] and BACKEND_UNIT in argv:
                        stops.append((machine.journal()["active"]["state"], machine.machine_status))

                def nap(duration, machine=machine, shot=shot, real=machine.sleep):
                    real(duration)
                    if shot and machine.mono >= shot["ends"]:
                        machine.machine_status = "idle"

                machine.on_command = hook
                with mock.patch.object(tool, "sleep", nap):
                    self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertEqual(machine.last()["state"], "rolled_back")
                if waited:
                    self.assertEqual(stops, [("applying", "idle"), ("rolling_back", "idle")])
                else:
                    # A machine that stays busy holds the way back up for a while only.
                    self.assertEqual(stops, [("applying", "idle"), ("rolling_back", "heating")])
                    self.assertIn("the backend is stopped all the same", "".join(machine.output))

    def test_the_backend_is_stopped_only_once_the_machine_stayed_idle_a_while(self):
        # The backend writes the shot's debug record as the machine gets idle.
        for again in (None, 5):
            with self.subTest(again=again):
                machine = self.new_machine()
                self.stage("R1", {BACKEND: "1.1.0", WEB_UI: "1.1.0"})
                stops, shots = [], []

                def hook(argv, machine=machine, shots=shots, stops=stops):
                    if argv[:2] == ["systemctl", "start"] and BACKEND_UNIT in argv and not shots:
                        machine.machine_status = "heating"
                        shots.append([machine.mono, machine.mono + 200])
                        machine.http_overrides[tool.WEB_UI_URL] = (502, None)
                    if argv[:2] == ["systemctl", "stop"] and BACKEND_UNIT in argv:
                        stops.append(machine.mono)

                def nap(duration, machine=machine, shots=shots, again=again, real=machine.sleep):
                    real(duration)
                    if not shots:
                        return
                    if machine.machine_status != "idle" and machine.mono >= shots[-1][1]:
                        machine.machine_status = "idle"
                    elif again is not None and len(shots) == 1 and machine.mono >= shots[0][1] + again:
                        # Another shot, a moment after the first.
                        machine.machine_status = "heating"
                        shots.append([machine.mono, machine.mono + 100])

                machine.on_command = hook
                with mock.patch.object(tool, "sleep", nap):
                    self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertEqual(machine.last()["state"], "rolled_back")
                self.assertEqual(len(shots), 1 if again is None else 2)
                idle_at = shots[-1][1]
                self.assertGreaterEqual(stops[-1] - idle_at, 10)
                self.assertLess(stops[-1] - idle_at, tool.IDLE_SETTLE + 3 * tool.POLL)

    def test_a_shot_started_while_the_machine_is_looked_at_holds_the_install(self):
        machine = self.machine
        tx_id = self.stage()

        def start_a_shot(argv):
            if argv[:2] == [tool.PYTHON, str(machine.paths.smoke_report)]:
                machine.machine_status = "heating"

        machine.on_command = start_a_shot
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertDeferred("machine_busy", tx_id)

    def test_a_claimed_release_goes_back_to_waiting_during_a_shot(self):
        machine = self.machine
        tx_id = self.stage()
        journal = machine.journal()
        journal["active"], journal["staged"] = journal["staged"], None
        journal["active"].update(state="applying", step="prepare")
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        machine.machine_status = "heating"
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertDeferred("machine_busy", tx_id)
        self.assertEqual(machine.events, ["staged"])

    def test_what_counts_as_a_busy_machine(self):
        answers = [
            (None, False),  # the backend does not answer
            ({"esp32_responding": True}, False),  # a backend that does not say
            ({"esp32_responding": True, "machine_status": None}, False),
            ({"esp32_responding": True, "machine_status": ""}, False),
            ({"esp32_responding": True, "machine_status": "idle"}, False),
            # The ESP32 is silent: what it last said is not current.
            ({"esp32_responding": False, "machine_status": "heating"}, False),
            ({"esp32_responding": True, "machine_status": "heating"}, True),
            ({"esp32_responding": True, "machine_status": "retracting"}, True),
            ({"esp32_responding": True, "machine_status": "home"}, True),
            ({"esp32_responding": True, "machine_status": "purge"}, True),
            # After a shot, for hours if nobody comes: the backend writes the
            # shot's debug record only once the machine is idle.
            ({"esp32_responding": True, "machine_status": "click to purge"}, True),
            ({"esp32_responding": True, "machine_status": "remove cup"}, True),
        ]
        for answer, busy in answers:
            with self.subTest(answer=answer), mock.patch.object(tool, "backend_state", return_value=answer):
                self.assertIs(tool.machine_busy(), busy)

    def test_what_counts_as_a_running_flash(self):
        """A newer backend says whether it flashes, and the ESP32 is silent
        only while it boots after the flash. Read the old way, its flash goes
        unseen and the backend is stopped in the middle of it; read the new
        way, an older backend's flash would go unseen."""
        logged = "Firmware 0.2.19 is outdated, upgrading\n"
        answers = [
            (None, logged, False),  # the backend does not answer
            # An older backend does not say: a silent ESP32 and a flash announced not long ago.
            ({"esp32_responding": False}, logged, True),
            ({"esp32_responding": False}, "", False),
            ({"esp32_responding": True}, logged, False),
            # A newer one says, and is believed, whatever the ESP32 and the log show.
            ({"esp32_responding": True, "firmware_flashing": True, "firmware_flash_held": False}, "", True),
            # The ESP32 boots right after the flash the backend announced.
            ({"esp32_responding": False, "firmware_flashing": False, "firmware_flash_held": False}, logged, True),
            ({"esp32_responding": False, "firmware_flashing": False, "firmware_flash_held": False}, "", False),
            # A held flash has not started.
            ({"esp32_responding": True, "firmware_flashing": False, "firmware_flash_held": True}, "", False),
        ]
        for answer, log, flashing in answers:
            with self.subTest(answer=answer, log=bool(log)), mock.patch.object(tool, "backend_state", return_value=answer):
                self.machine.backend_log = log
                self.assertIs(tool.flashing_now(), flashing)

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
                # Refused before or after it was looked at: shown against what it was staged over.
                shown = machine.status()["transaction"]
                self.assertEqual((shown["id"], shown["from_release"]), (tx_id, PLATFORM))
                self.assertEqual(shown["changes"], [
                    {"package": BACKEND, "from": "1.0.0", "to": "1.1.0"}, {"package": DIAL, "from": "1.0.0", "to": "1.1.0"},
                ])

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
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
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

    def held_flash(self, idle_after=None):
        """A backend that holds its flash comes up with the machine at "click
        to purge": a shot started on the Dial just before the backend was
        stopped, and the ESP32 ran it on its own. The machine turns idle
        `idle_after` seconds into the firmware wait, if ever. Gives the start
        and end of each firmware wait, and the journal writes as (step, time)."""
        machine = self.machine
        machine.backend_holds = True
        waits, saves = [], []
        real_wait, real_save = tool.Engine.firmware_wait, tool.Engine.save

        def hook(argv):
            if argv[:2] == ["systemctl", "start"] and BACKEND_UNIT in argv and not waits:
                machine.machine_status = "click to purge"

        def nap(duration, real=machine.sleep):
            real(duration)
            if idle_after is not None and waits and machine.machine_status != "idle" and machine.mono >= waits[0] + idle_after:
                machine.machine_status = "idle"

        def firmware_wait(engine, *arguments):
            waits.append(machine.mono)
            try:
                return real_wait(engine, *arguments)
            finally:
                waits.append(machine.mono)

        def save(engine):
            saves.append((engine.tx["step"], machine.mono))
            return real_save(engine)

        machine.on_command = hook
        for patcher in (mock.patch.object(tool, "sleep", nap), mock.patch.object(tool.Engine, "firmware_wait", firmware_wait),
                        mock.patch.object(tool.Engine, "save", save)):
            patcher.start()
            machine.patchers.append(patcher)  # undone with the machine's own, in the right order
        return waits, saves

    def test_a_flash_the_backend_holds_past_the_wait_keeps_the_release(self):
        """A machine left at "click to purge" holds the flash of the new
        firmware for as long as nobody comes. Without "held" the wait runs out
        as a timeout: a release that did nothing wrong is taken back, counted
        bad, and the ESP32 is flashed back once the user clicks purge."""
        machine = self.machine
        waits, saves = self.held_flash()
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["reported"]), ("held", "0.2.20"))
        self.assertIsNone(tx["error"])
        self.assertNotIn("rolling_back", machine.events)
        self.assertEqual(machine.journal()["bad"], {})
        # The machine stayed busy: the wait took its usual time, and nothing was flashed.
        self.assertEqual(len(waits), 2)
        self.assertTrue(tool.FIRMWARE_WAIT <= waits[1] - waits[0] < tool.FIRMWARE_WAIT + 2 * tool.POLL, waits)
        self.assertEqual((machine.esp_version, machine.flashes), ("0.2.20", []))
        self.assertNotIn("outdated, upgrading", machine.backend_log)
        self.assertIn("the backend holds the firmware flash until the machine rests", "".join(machine.output))
        self.assertEqual(machine.status()["transaction"]["firmware"], {"changed": True, "result": "held"})
        self.assertEqual(json.loads(self.attributes())["app_update_firmware"], "held")

    def test_a_held_flash_that_starts_within_the_wait_is_checked_like_any_other(self):
        """The user clicks purge well within the wait, and the backend flashes
        once the machine has rested. Without waiting for it a firmware that
        does not boot would be kept, with no way back."""
        machine = self.machine
        waits, saves = self.held_flash(idle_after=200)
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["reported"]), ("applied", "0.2.21"))
        [(started, ended)] = machine.flashes
        self.assertGreaterEqual(started - (waits[0] + 200), machine.settle_seconds)
        self.assertLess(waits[1] - waits[0], tool.FIRMWARE_WAIT)

        # A firmware the ESP32 does not take is taken back, as without the hold.
        machine = self.new_machine()
        machine.flash_works = False
        waits, saves = self.held_flash(idle_after=200)
        tx_id = self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        tx = self.assertRolledBack(tx_id, "firmware", "timeout")
        self.assertEqual(len(machine.flashes), 1)

    def test_a_held_flash_that_ends_just_before_the_wait_runs_out_is_waited_for(self):
        """The ESP32 reports nothing for some seconds after a flash while it
        boots. Without the grace a flash that ended just before the end of
        the wait reads as a timeout: a good release is taken back, the ESP32
        is flashed a second time, back to the old firmware, and the release
        is counted bad."""
        machine = self.machine
        # Idle for the settle and the flash to end a few seconds before the
        # wait would; the status is looked at once a poll.
        waits, saves = self.held_flash(idle_after=tool.FIRMWARE_WAIT - machine.settle_seconds - machine.flash_seconds - 5)
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["reported"]), ("applied", "0.2.21"))
        [(started, ended)] = machine.flashes
        self.assertTrue(-5 < ended - (waits[0] + tool.FIRMWARE_WAIT) < 0, ended - waits[0])
        self.assertGreater(waits[1] - waits[0], tool.FIRMWARE_WAIT)

    def test_a_held_flash_on_an_idle_machine_at_the_end_of_the_wait_is_waited_for(self):
        """The user clicks purge shortly before the wait runs out, and the
        backend flashes once the machine has rested. Without the wait the
        release is kept as "held" with the flash a minute away and nobody to
        see whether the new firmware boots."""
        machine = self.machine
        waits, saves = self.held_flash(idle_after=tool.FIRMWARE_WAIT - 40)
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["firmware"]["result"], tx["firmware"]["reported"]), ("applied", "0.2.21"))
        [(started, ended)] = machine.flashes
        self.assertGreater(started, waits[0] + tool.FIRMWARE_WAIT)
        self.assertTrue(tool.FIRMWARE_WAIT < waits[1] - waits[0] < tool.FIRMWARE_WAIT + tool.HELD_GRACE, waits)
        # The journal is written as the wait goes past its usual end: the
        # launcher stops a delegate that leaves it alone for too long.
        self.assertTrue([at for step, at in saves if step == "firmware" and waits[0] + tool.FIRMWARE_WAIT <= at < waits[1]], saves)

    def test_a_held_flash_during_a_preheat_is_waited_for_once(self):
        """A preheat keeps the status "idle", and the backend holds the flash
        until it ends. The wait goes on once for a flash that may be about to
        start, then ends as "held". Without the "once" it goes on in steps to
        its cap, about ten minutes more, on every machine left preheating."""
        machine = self.machine
        machine.preheating = True
        waits, saves = self.held_flash(idle_after=10)
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["firmware"]["result"], "held")
        self.assertEqual(machine.flashes, [])
        took = waits[1] - waits[0]
        self.assertTrue(tool.FIRMWARE_WAIT + tool.HELD_GRACE <= took < tool.FIRMWARE_WAIT + tool.HELD_GRACE + 2 * tool.POLL, took)

    def test_a_flash_that_does_not_end_ends_the_wait_at_its_cap(self):
        """A flash that runs on (a stuck espflash) moves the end of the wait
        on every look, up to the cap. Without the cap the installer waits
        until the launcher kills it for a journal left alone, and the release
        is taken back by the failsafe instead of by the installer."""
        machine = self.machine
        machine.flash_seconds = tool.FIRMWARE_WAIT + tool.FLASH_GUARD
        real_start = machine.start_flash

        def start_flash():
            real_start()
            machine.flash_seconds = 20.0  # the flash back after the rollback ends as usual

        machine.start_flash = start_flash
        waits, saves = self.held_flash(idle_after=0)
        tx_id = self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertRolledBack(tx_id, "firmware", "timeout")
        took = waits[1] - waits[0]
        self.assertTrue(tool.FIRMWARE_WAIT + tool.FLASH_GUARD <= took < tool.FIRMWARE_WAIT + tool.FLASH_GUARD + 2 * tool.POLL, took)

    def test_a_backend_that_misses_the_last_look_still_holds_the_flash(self):
        """The backend does not answer the look at the end of the wait (a
        slow reply, a restart): what it said last stands. Without it the
        held flash reads as a timeout, and a good release is taken back and
        counted bad."""
        machine = self.machine
        waits, saves = self.held_flash()
        real_answer = machine.backend_answer

        def answer():
            if len(waits) == 1 and waits[0] + tool.FIRMWARE_WAIT - 3 <= machine.mono <= waits[0] + tool.FIRMWARE_WAIT + 3:
                return None
            return real_answer()

        machine.backend_answer = answer
        self.stage("R1", {FIRMWARE: "0.2.21"})
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["firmware"]["result"], "held")
        self.assertEqual(machine.journal()["bad"], {})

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
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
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
                self.assertIsInstance(machine.run("idle"), PowerCut)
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
                self.assertIsInstance(machine.run("idle"), Killed)
                self.assertEqual(machine.place(), place)
                machine.calls.clear()
                self.assertEqual(self.restart("idle"), 0, machine.last_output())
                self.assertSettled("applied", "R1")
                tx = machine.last()
                self.assertEqual((tx["id"], tx["trigger"], self.counters(tx)), (tx_id, "idle", counted))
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

    def test_an_install_that_is_continued_waits_for_a_flash_and_then_goes_on(self):
        # A flash that ends, and one that outlasts the wait: an install that was begun is not put off again.
        for lasts, earliest, latest in ((100, 99, 130), (650, 600, 640)):
            with self.subTest(lasts=lasts):
                machine = self.new_machine()
                tx_id = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
                machine.die_step = "applying:install"
                self.assertIsInstance(machine.run("idle"), Killed)
                machine.dying = None
                machine.failsafe()
                machine.tick(20)
                machine.flash_until = machine.mono + lasts
                machine.backend_log = "Firmware 0.2.19 is outdated, upgrading\n"
                started = machine.mono
                stopped, masked = [], []

                def note(argv):
                    if argv[:3] == ["systemctl", "stop", BACKEND_UNIT]:
                        stopped.append(machine.mono - started)
                    if argv[:2] == ["systemctl", "mask"]:
                        masked.append(machine.mono - started)
                    if machine.mono - started > 600:
                        machine.backend_log = ""  # journalctl --since reaches ten minutes back

                machine.on_command = note
                machine.calls.clear()
                self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertEqual(len(stopped), 1, stopped)
                self.assertTrue(earliest <= stopped[0] < latest, stopped)
                # The wait comes first: an app that fails during it can still be restarted.
                self.assertTrue(earliest <= masked[0] <= stopped[0], masked)
                self.assertLess(self.position("systemctl", "stop", BACKEND_UNIT), self.position("dpkg", "--force-confold"))
                self.assertSettled("applied", "R1")
                self.assertEqual((machine.last()["id"], machine.status()["blocked"]), (tx_id, None))

    def test_a_run_that_died_at_any_step_of_a_rollback_is_continued_by_the_next_run(self):
        for place in ROLLBACK_STEPS:
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.failing_release()
                machine.die_step = place
                self.assertIsInstance(machine.run("idle"), Killed)
                self.assertEqual(self.restart("idle"), 0, machine.last_output())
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

    def test_a_boot_handoff_restarts_nothing_even_if_units_started_early(self):
        machine = self.machine
        self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        self.assertEqual(machine.boot(apply=False), [0], machine.last_output())
        tx = machine.journal()["active"]
        # Simulate systemd starting units before hand_off completed its timestamp.
        for unit in APP_UNITS:
            machine.units[unit].update(active=True, started=tx["installed_mono"] - 1.0)
        machine.calls.clear()
        self.assertEqual(machine.run("boot"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.commands("systemctl", "restart"), [["systemctl", "restart", "--no-block", SMOKE_UNIT]])
        self.assertEqual(machine.commands("systemctl", "start", BACKEND_UNIT), [])

        machine2 = self.new_machine()
        self.stage("R2", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        machine2.cut_step = "applying:install"
        self.assertIsInstance(machine2.run("idle"), PowerCut)
        machine2.dpkg_fails = lambda fields: fields["Package"] == DIAL and fields["Version"] == "1.1.0"
        self.assertEqual(machine2.boot(apply=False), [0], machine2.last_output())
        tx2 = machine2.journal()["active"]
        self.assertEqual((tx2["state"], tx2["step"], tx2["resume"]), ("rolling_back", "verify", "verify"))
        for unit in APP_UNITS:
            machine2.units[unit].update(active=True, started=tx2["rollback"]["installed_mono"] - 1.0)
        machine2.calls.clear()
        machine2.seen_steps.clear()
        self.assertEqual(machine2.run("boot"), 0, machine2.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertEqual(machine2.commands("systemctl", "restart"), [["systemctl", "restart", "--no-block", SMOKE_UNIT]])
        self.assertEqual(machine2.commands("systemctl", "start", BACKEND_UNIT), [])
        self.assertNotIn("rolling_back:start", machine2.seen_steps)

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
        self.assertIsInstance(machine.run("idle"), PowerCut)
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

    def test_the_reason_on_record_is_the_one_a_release_keeps(self):
        machine = self.machine
        tx_id = self.stage()
        machine.die_step = "verifying:smoke"
        self.assertIsInstance(machine.run(env=DIRECT), Killed)
        # A copy of this tool from another release may have said why before it stopped.
        journal = machine.journal()
        journal["active"]["error"] = dict(tool.make_error("smoke", "The update did not pass its checks."), step="verifying:smoke")
        journal["active"]["attempts"]["run"] = 3
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["step"], self.counters(tx)),
                         (tx_id, "smoke", "verifying:smoke", {"run": 4}))
        self.assertEqual(machine.status()["transaction"]["error"]["reason"], "smoke")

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
                self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertEqual(machine.spawned, [])
                self.assertRefusedByTheLauncher(tx_id, "damaged")
                self.assertEqual(machine.last()["trigger"], "idle")
                # Refused while it waited: shown against what it was staged over.
                status = machine.status()
                shown = status["transaction"]
                self.assertEqual((status["state"], shown["id"], shown["from_release"]), ("refused", tx_id, PLATFORM))
                self.assertEqual(shown["changes"], [
                    {"package": BACKEND, "from": "1.0.0", "to": "1.1.0"}, {"package": DIAL, "from": "1.0.0", "to": "1.1.0"},
                ])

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
                self.assertEqual(machine.run("idle"), 0, machine.last_output())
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

    def test_a_release_that_arrives_as_the_copy_starts_is_not_ended_for_it(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0"})
        mount = machine.bundle("R2", {BACKEND: "1.2.0"})
        start = machine.spawn

        def spawn(argv, pass_fds=()):
            # Another bundle is staged before python3 has opened the file it
            # was given: the file is gone with the release it belonged to.
            self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
            self.assertFalse(Path(argv[2]).exists())
            machine.delegate = 2
            return start(argv, pass_fds)

        with mock.patch.object(tool, "spawn", spawn):
            self.assertEqual(machine.run("timer"), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual([(tx["id"], tx["state"]) for tx in journal["history"]], [(first, "superseded")])
        self.assertEqual(journal["staged"]["to"]["release"], "R2")
        self.assertEqual(journal["staged"]["attempts"]["delegate"], 0)
        self.assertNotIn("refused", machine.events)
        # The next run has the new release's own installer do its work.
        machine.delegate = "run"
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertEqual(len(machine.spawned), 2)

    def test_a_copy_does_no_work_on_a_release_that_took_the_place_of_its_own(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0"})
        mount = machine.bundle("R2", {BACKEND: "1.2.0"})
        start = machine.spawn

        def spawn(argv, pass_fds=()):
            # python3 has opened the file it was given when another bundle is
            # staged, and the copy reads the journal only after that.
            self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
            return start(argv, pass_fds)

        with mock.patch.object(tool, "spawn", spawn):
            self.assertEqual(machine.run("timer"), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual([(tx["id"], tx["state"]) for tx in journal["history"]], [(first, "superseded")])
        self.assertEqual(journal["staged"]["to"]["release"], "R2")
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        # The next run has the new release's own copy install it.
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertEqual([Path(argv[2]).parent.name for argv in machine.spawned], [first, machine.last()["id"]])

    def test_a_copy_that_fails_after_it_ended_its_transaction_has_nothing_taken_back(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0"})
        start = machine.spawn

        def spawn(argv, pass_fds=()):
            process = start(argv, pass_fds)
            # As a copy from another release may leave it: ended, and not filed.
            journal = machine.journal()
            journal["active"] = journal["history"].pop()
            (machine.tree / "journal.json").write_text(json.dumps(journal))
            process.code = 1
            return process

        with mock.patch.object(tool, "spawn", spawn):
            self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["id"], machine.journal()["bad"]), (tx_id, {}))
        self.assertEqual(len(machine.commands("dpkg", "--force-confold")), 1)
        self.assertEqual(machine.versions()[BACKEND], "1.1.0")

    def test_a_copy_that_fails_after_its_release_is_through_ends_no_other_release(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0"})
        mount = machine.bundle("R2", {BACKEND: "1.2.0"})
        start = machine.spawn

        def spawn(argv, pass_fds=()):
            process = start(argv, pass_fds)
            self.assertEqual(process.code, 0)
            self.assertEqual(machine.last()["state"], "applied")
            # The next release is staged, and only then does the copy end, badly.
            self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
            process.code = 1
            return process

        with mock.patch.object(tool, "spawn", spawn):
            self.assertEqual(machine.run("timer"), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual([(tx["id"], tx["state"]) for tx in journal["history"]], [(first, "applied")])
        self.assertEqual(journal["staged"]["to"]["release"], "R2")
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R2")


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
        self.assertIsInstance(machine.run("idle"), PowerCut)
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
        self.assertIsInstance(machine.run("idle"), PowerCut)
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
        self.assertEqual(machine.run("idle", env=DIRECT), 1, machine.last_output())
        self.assertIn("RuntimeError", machine.last_output())
        self.assertAppsUp()
        self.assertEqual(machine.place(), "applying:install")
        self.assertEqual((machine.status()["state"], machine.status()["step"]), ("applying", "install"))
        self.assertIn(["systemctl", "unmask", "--runtime", *APP_UNITS], machine.calls)
        # systemd starts the unit again: the attempt is counted and the install goes on.
        machine.tick(20)
        self.assertEqual(machine.run("idle", env=DIRECT), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["id"], self.counters(machine.last())), (tx_id, {"install": 1}))

    def test_an_error_before_the_journal_is_read_still_starts_the_apps(self):
        machine = self.machine
        self.stage()
        # What a run that was killed under dpkg leaves when nothing cleans up after it.
        machine.cmd_systemctl(["mask", "--runtime", *APP_UNITS], {})
        machine.cmd_systemctl(["stop", BACKEND_UNIT], {})
        machine.calls.clear()
        for command in (("run", "--trigger=idle"), ("boot",)):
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



class SlotTests(RecoveryTest):
    """The slot's folder on the shared partition describes one root filesystem."""

    def prepared(self):
        """A machine on R1 with R2 waiting: something in every corner of the folder."""
        machine = self.machine
        self.install("R1", {WEB_UI: "1.1.0"})
        tx_id = self.stage("R2", {WEB_UI: "1.2.0"})
        journal = machine.journal()
        journal["bad"] = {"0" * 64: {"count": 2, "last": 1, "release": "R9"}}
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        (machine.tree / "incoming" / "left").mkdir(parents=True)
        machine.paths.usb_updating.write_text("")  # the run looks at the folder and installs nothing
        return tx_id

    def token(self):
        return self.machine.paths.slot_token.read_text().strip()

    def marker(self):
        return json.loads((self.machine.tree / "slot.json").read_text())

    def assertKept(self, tx_id):
        machine = self.machine
        journal = machine.journal()
        self.assertEqual(journal["staged"]["id"], tx_id)
        self.assertEqual(len(journal["bad"]), 1)
        self.assertEqual([entry.name for entry in (machine.tree / "cache").glob("*")], [deb_name(WEB_UI, "1.1.0")])
        self.assertTrue((machine.tree / "tx" / tx_id / "installer").exists())

    def assertReset(self, tx_id, key="staged"):
        machine = self.machine
        journal = machine.journal()
        self.assertEqual((journal["staged"], journal["active"], journal["bad"]), (None, None, {}))
        gone = journal["history"][-1]
        self.assertEqual((gone["id"], gone["state"], gone["error"]["reason"]), (tx_id, "superseded", "slot_rewritten"))
        self.assertEqual(journal["history"][0]["state"], "applied", "what happened on this slot stays on record")
        for name in ("tx", "cache", "incoming"):
            self.assertEqual(list((machine.tree / name).glob("*")), [], name)
        self.assertEqual(self.marker()["token"], self.token())
        self.assertIn("superseded", machine.events)

    def test_the_first_use_gives_the_root_filesystem_a_token(self):
        machine = self.machine
        self.assertFalse(machine.paths.slot_token.exists(), "never in the image")
        self.stage()
        self.assertRegex(self.token(), r"^[0-9a-f]{32}$")
        self.assertEqual(stat.S_IMODE(machine.paths.slot_token.stat().st_mode), 0o600)
        self.assertEqual(self.marker(), {"schema": 1, "token": self.token(), "platform": PLATFORM, "build_date": ""})
        self.assertEqual(machine.journal()["history"], [])

    def test_the_same_root_filesystem_keeps_everything(self):
        tx_id = self.prepared()
        token = self.token()
        self.assertEqual(self.machine.run(), 0)
        self.assertEqual(self.token(), token)
        self.assertKept(tx_id)

    def test_a_lost_marker_is_written_again_and_everything_kept(self):
        for spoil in (lambda marker: marker.unlink(), lambda marker: marker.write_text("{")):
            machine = self.new_machine()
            tx_id = self.prepared()
            token = self.token()
            spoil(machine.tree / "slot.json")
            self.assertEqual(machine.run(), 0, machine.last_output())
            self.assertEqual((self.token(), self.marker()["token"]), (token, token))
            self.assertKept(tx_id)

    def test_a_folder_about_another_root_filesystem_is_reset(self):
        machine = self.machine
        tx_id = self.prepared()
        token = self.token()
        marker = self.marker()
        marker["token"] = "f" * 32
        (machine.tree / "slot.json").write_text(json.dumps(marker))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertEqual(self.token(), token)
        # Shown against what it waited to replace on the system that is gone.
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["error"]["reason"], shown["from_release"]), (tx_id, "slot_rewritten", "R1"))
        self.assertEqual(shown["changes"], [{"package": WEB_UI, "from": "1.1.0", "to": "1.2.0"}])
        self.assertReset(tx_id)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_a_new_root_filesystem_under_the_same_slot_name_resets_the_folder(self):
        for entry in ("run", "boot", "stage"):
            with self.subTest(entry):
                machine = self.new_machine()
                tx_id = self.prepared()
                token = self.token()
                # A full image was written over this slot: its packages, its lockfile, no token.
                machine.paths.slot_token.unlink()
                machine.install_image()
                machine.paths.usb_updating.unlink()
                if entry == "run":
                    self.assertEqual(machine.run(), 0, machine.last_output())
                elif entry == "boot":
                    self.assertEqual(machine.boot(), [0], machine.last_output())
                else:
                    self.assertEqual(machine.stage(machine.bundle("R0"), "manual", "--dry-run"), 0, machine.last_output())
                self.assertNotEqual(self.token(), token)
                self.assertReset(tx_id)
                self.assertEqual(machine.versions(), BASE_VERSIONS)
                self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_an_install_cut_short_on_a_system_that_is_gone_is_not_recovered(self):
        machine = self.machine
        self.install("R1", {WEB_UI: "1.1.0"})
        tx_id = self.stage("R2", {BACKEND: "1.2.0"})
        machine.cut_step = "applying:start"
        self.assertIsInstance(machine.run(), PowerCut)
        machine.paths.slot_token.unlink()
        machine.install_image()
        self.assertEqual(machine.boot(), [0], machine.last_output())
        self.assertReset(tx_id)
        self.assertEqual([call for call in machine.boot_calls if call[0] == "dpkg"], [])
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        # Shown against what it was being installed over, not the new image.
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["error"]["reason"], shown["from_release"]), (tx_id, "slot_rewritten", "R1"))
        self.assertEqual(shown["changes"], [
            {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": WEB_UI, "from": "1.1.0", "to": "1.0.0"},
        ])

    def test_a_release_called_back_is_not_shown_against_a_new_image(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                machine = self.new_machine()
                self.install("R1", {DIAL: "1.1.0"})
                waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
                self.assertEqual(machine.stage(machine.bundle("R1", {DIAL: "1.1.0"}), "hawkbit"), 0)
                if legacy:
                    # Written by a copy of this tool from before `over`: the committed lock is all it has.
                    journal = machine.journal()
                    del journal["history"][-1]["over"]
                    (machine.tree / "journal.json").write_text(json.dumps(journal))
                changes = [
                    {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"},
                ]
                shown = machine.status()["transaction"]
                self.assertEqual((shown["id"], shown["from_release"], shown["changes"]), (waiting, "R1", changes))
                # A full image is written over this slot, with nothing waiting.
                machine.paths.slot_token.unlink()
                machine.install_image()
                self.assertEqual(machine.boot(), [0], machine.last_output())
                shown = machine.status()["transaction"]
                self.assertEqual((shown["id"], shown["error"]["reason"]), (waiting, "recalled"))
                if legacy:
                    # What it waited to replace is not known any more.
                    self.assertEqual((shown["from_release"], shown["changes"], shown["restarts"], shown["firmware"]["changed"]),
                                     (None, [], [], False))
                else:
                    self.assertEqual((shown["from_release"], shown["changes"]), ("R1", changes))

    def test_a_release_that_waits_is_not_shown_against_a_new_image_before_the_boot(self):
        machine = self.machine
        self.install("R1", {DIAL: "1.1.0"})
        waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        machine.paths.slot_token.unlink()
        machine.install_image()
        # Nothing has looked at the slot since: the journal still has it waiting.
        self.assertEqual(machine.journal()["staged"]["id"], waiting)
        self.assertEqual(machine.main("status", "--json"), 0)
        shown = json.loads(machine.last_output())["transaction"]
        self.assertEqual((shown["id"], shown["from_release"]), (waiting, "R1"))
        self.assertEqual(shown["changes"], [
            {"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"},
        ])

    def test_status_and_attributes_never_touch_the_token(self):
        machine = self.machine
        self.stage()
        machine.paths.slot_token.unlink()
        for command in (("status", "--json"), ("attributes",), ("api",)):
            self.assertEqual(machine.main(*command), 0)
        self.assertFalse(machine.paths.slot_token.exists())
        self.assertIsNotNone(machine.journal()["staged"])

    # -- the machine ran its other system meanwhile ---------------------------

    def booted(self):
        return json.loads(self.machine.paths.booted.read_text())

    def test_the_stage_and_the_boot_note_which_slot_runs(self):
        machine = self.machine
        self.stage()
        first = self.booted()
        self.assertEqual((first["schema"], first["slot"], first["boot_id"]), (1, "A", tool.boot_id()))
        # It is the boot that says so, not every stage.
        machine.stage(machine.bundle("R2", {DIAL: "1.2.0"}))
        self.assertEqual(self.booted(), first)
        machine.boot(apply=False)
        self.assertEqual((self.booted()["slot"], self.booted()["boot_id"]), ("A", tool.boot_id()))
        self.assertNotEqual(self.booted()["boot_id"], first["boot_id"])

    def test_a_release_that_waited_while_the_other_system_ran_is_dropped(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.booted.write_text(json.dumps({"schema": 1, "slot": "B", "boot_id": "x", "at": 1}))
        self.assertEqual(machine.boot(), [0], machine.last_output())
        journal = machine.journal()
        gone = journal["history"][-1]
        self.assertEqual((journal["staged"], gone["id"], gone["state"], gone["error"]["reason"]),
                         (None, tx_id, "superseded", "slot_switched"))
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertEqual(self.booted()["slot"], "A")
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.events, ["superseded"])
        self.assertEqual(machine.status()["state"], "superseded")
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["from_release"]), (tx_id, PLATFORM))
        self.assertEqual(shown["changes"], [
            {"package": BACKEND, "from": "1.0.0", "to": "1.1.0"}, {"package": DIAL, "from": "1.0.0", "to": "1.1.0"},
        ])

    def test_an_install_cut_short_is_recovered_whatever_ran_meanwhile(self):
        machine = self.machine
        tx_id = self.stage()
        machine.cut_step = "applying:install"
        self.assertIsInstance(machine.run(), PowerCut)
        machine.paths.booted.write_text(json.dumps({"schema": 1, "slot": "B", "boot_id": "x", "at": 1}))
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["id"], tx_id)

    def test_without_a_note_of_the_last_boot_nothing_is_dropped(self):
        machine = self.machine
        self.stage()
        machine.paths.booted.unlink()
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(self.booted()["slot"], "A")

    def test_each_slot_has_a_folder_of_its_own(self):
        machine = self.machine
        tx_id = self.stage()
        token_a = machine.paths.slot_token.read_bytes()
        # The other slot: another root filesystem, the same data partition.
        machine.slot = "B"
        (machine.root / "proc/cmdline").write_text(SLOT_ARGS.format(slot="B") + "\n")
        machine.paths.slot_token.unlink()
        self.assertEqual(machine.boot(), [0], machine.last_output())
        self.assertEqual(self.booted()["slot"], "B")
        other = json.loads((machine.paths.tree / "B" / "journal.json").read_text())
        self.assertEqual((other["slot"], other["staged"], other["active"], other["history"]), ("B", None, None, []))
        self.assertEqual(machine.stage(machine.bundle("R5", {DIAL: "1.5.0"})), 0, machine.last_output())
        self.assertEqual(machine.journal()["staged"]["to"]["release"], "R5")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R5")
        waiting = json.loads((machine.paths.tree / "A" / "journal.json").read_text())["staged"]
        self.assertEqual(waiting["id"], tx_id, "the other slot's folder is not touched")
        # Back on the first slot: what waited there is stale.
        machine.slot = "A"
        (machine.root / "proc/cmdline").write_text(SLOT_ARGS.format(slot="A") + "\n")
        machine.paths.slot_token.write_bytes(token_a)
        machine.install_image()
        self.assertEqual(machine.boot(), [0], machine.last_output())
        self.assertEqual(machine.journal()["history"][-1]["error"]["reason"], "slot_switched")
        self.assertIsNone(machine.journal()["staged"])


class JournalTests(RecoveryTest):
    """The journal is the truth about a slot's transactions, and survives
    losing its last write, both of its files, and the room to write."""

    def spoil(self, *names):
        for name in names:
            (self.machine.tree / name).write_bytes(b'{"schema": 1, "rev": 12, "act')

    def kept_aside(self, family="journal.json.corrupt.*"):
        return sorted(entry.name for entry in self.machine.tree.glob(family))

    def lose(self, *names):
        """What a write that never reached the disk leaves, at whatever moment:
        a file of its own, so that the other name of the generation before
        (the two share a file between the two renames of a write) keeps it."""
        for name in names:
            path = self.machine.tree / name
            if path.exists():
                lost = path.with_name(name + ".lost")
                lost.write_bytes(b'{"schema": 1, "rev": 12, "act')
                os.replace(lost, path)

    def cut_anywhere(self, prepare):
        """A machine whose power went at each change of a run in turn."""
        point = 0
        while True:
            point += 1
            machine = self.new_machine()
            prepare()
            machine.effects, machine.cut_at = 0, point
            result = machine.run("idle")
            if not isinstance(result, PowerCut):
                self.assertEqual(result, 0, machine.last_output())
                self.assertGreater(point, 40)
                return
            yield point, str(result), machine.place()

    def assertOnTheCommittedRelease(self):
        machine = self.machine
        journal, committed = machine.journal(), machine.committed()
        self.assertIsNone(journal["active"], machine.place())
        for package, entry in committed["apps"].items():
            self.assertEqual(machine.dpkg[package], ("ii ", entry["version"]), package)
        self.assertEqual(tool.firmware_bin_version(machine.paths.firmware_bin), committed["apps"][FIRMWARE]["version"])
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit), f"{unit} is masked")
            self.assertTrue(machine.units[unit]["active"], f"{unit} does not run")
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertTrue(machine.status()["release_match"])
        return journal

    def test_every_write_keeps_the_generation_before_it(self):
        machine = self.machine
        self.stage()
        self.assertEqual(machine.run(), 0, machine.last_output())
        main = machine.journal()
        prev = json.loads((machine.tree / "journal.json.prev").read_text())
        self.assertEqual(prev["rev"], main["rev"] - 1)
        self.assertEqual(stat.S_IMODE((machine.tree / "journal.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(machine.tree.stat().st_mode), 0o700)
        self.assertEqual((main["schema"], main["slot"]), (1, "A"))

    def test_a_write_that_is_made_a_second_time_leaves_no_file_behind(self):
        machine = self.machine
        self.stage("R1", {WEB_UI: "1.1.0"})
        failed = []
        effect = machine.effect

        def once(what):
            effect(what)
            if what == f"replace {machine.tree / 'journal.json'}" and machine.place() == "committing:None" and not failed:
                # The generation before is in its place already; the new one does not get into its own.
                failed.append(what)
                raise OSError(errno.EIO, os.strerror(errno.EIO))

        with mock.patch.object(tool, "checkpoint", once):
            self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(len(failed), 1)
        self.assertSettled("applied", "R1")
        self.assertEqual(sorted(entry.name for entry in machine.tree.glob("journal.json*")),
                         ["journal.json", "journal.json.prev"])
        self.assertEqual(json.loads((machine.tree / "journal.json.prev").read_text())["rev"], machine.journal()["rev"] - 1)

    def test_a_release_that_waits_survives_the_loss_of_the_last_write(self):
        machine = self.machine
        tx_id = self.stage()
        machine.rauc_operation = "installing"
        self.assertEqual(machine.run(), 0)  # two writes, both with the release waiting
        machine.rauc_operation = "idle"
        seq = machine.journal()["seq"]
        self.spoil("journal.json")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertIn("going on from the generation before it", "".join(machine.output))
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["id"], tx_id)
        self.assertEqual(machine.journal()["seq"], seq + 1, "the lost write may have given an id away")
        self.assertEqual(len(self.kept_aside()), 1)

    def test_a_release_only_the_lost_write_knew_is_forgotten_with_its_folder(self):
        machine = self.machine
        tx_id = self.stage()
        self.spoil("journal.json")
        self.assertEqual(machine.run(), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual((journal["staged"], journal["active"], journal["history"]), (None, None, []))
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertEqual(machine.status()["state"], "none")
        # It is delivered again, and its id is a new one: the backend remembers the ones it asked about.
        again = self.stage()
        self.assertNotEqual(again, tx_id)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")

    def test_a_missing_journal_is_a_lost_write_too(self):
        machine = self.machine
        tx_id = self.stage()
        machine.rauc_operation = "installing"
        self.assertEqual(machine.run(), 0)
        machine.rauc_operation = "idle"
        (machine.tree / "journal.json").unlink()
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["id"], tx_id)

    def test_an_install_whose_last_step_was_lost_is_done_again_from_dpkg(self):
        for place in ("applying:start", "verifying:firmware", "verifying:smoke"):
            for at_boot in (True, False):
                with self.subTest(place, at_boot=at_boot):
                    machine = self.new_machine()
                    tx_id = self.stage()
                    if at_boot:
                        machine.cut_step = place
                        self.assertIsInstance(machine.run(), PowerCut)
                    else:
                        machine.die_step = place
                        self.assertIsInstance(machine.run(), Killed)
                    self.spoil("journal.json")
                    if at_boot:
                        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
                    else:
                        self.assertEqual(self.restart(), 0, machine.last_output())
                    self.assertSettled("applied", "R1")
                    tx = machine.last()
                    # One step behind what happened: counted and continued as an install.
                    self.assertEqual((tx["id"], self.counters(tx)), (tx_id, {"install": 1}))

    def test_a_commit_whose_record_was_lost_is_finished(self):
        machine = self.machine
        tx_id = self.stage()
        # The release's lockfile is in place; the cut comes before the cache is filled.
        machine.cut_when = lambda what: machine.place() == "committing:None" and "/cache" in what
        self.assertIsInstance(machine.run(), PowerCut)
        self.assertEqual(machine.committed()["release"]["version"], "R1")
        self.assertEqual(json.loads((machine.tree / "journal.json.prev").read_text())["active"]["state"], "verifying")
        self.spoil("journal.json")
        self.assertEqual(machine.boot(), [0], machine.last_output())
        self.assertSettled("applied", "R1")
        tx = machine.last()
        self.assertEqual((tx["id"], self.counters(tx)), (tx_id, {"run": 1}))
        self.assertEqual([call for call in machine.boot_calls if call[0] == "dpkg"], [])

    def test_a_rollback_whose_last_step_was_lost_is_done_again_from_dpkg(self):
        for place in ("rolling_back:start", "rolling_back:verify", "rolling_back:commit"):
            with self.subTest(place):
                machine = self.new_machine()
                tx_id = self.failing_release()
                machine.cut_step = place
                self.assertIsInstance(machine.run(), PowerCut)
                self.spoil("journal.json")
                self.assertEqual(machine.boot(), [0, 0], machine.last_output())
                self.assertSettled("rolled_back", PLATFORM)
                tx = machine.last()
                self.assertEqual((tx["id"], tx["error"]["reason"], self.counters(tx)), (tx_id, "dpkg", {"rollback": 1}))

    def test_the_last_write_lost_at_any_point_of_an_install_or_a_rollback(self):
        for name, prepare in (
            ("install", lambda: self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})), ("rollback", self.failing_release),
        ):
            ends = set()
            for point, at, place in self.cut_anywhere(prepare):
                self.lose("journal.json")
                with self.subTest(name, point=point, at=at, place=place):
                    self.assertEqual(set(self.machine.boot()), {0}, self.machine.last_output())
                    journal = self.assertOnTheCommittedRelease()
                    self.assertIsNone(journal["staged"])
                    # A release only the lost write knew is forgotten; any other one comes to its end.
                    ends.add(journal["history"][-1]["state"] if journal["history"] else None)
            self.assertEqual(ends, {None, "applied" if name == "install" else "rolled_back"})

    def test_both_files_lost_at_any_point_of_an_install_over_another_release(self):
        def prepare():
            self.install("R1", {BACKEND: "1.1.0", WEB_UI: "1.1.0"})
            self.stage("R2", {BACKEND: "1.2.0", WATCHER: "1.2.0"})

        releases = set()
        for point, at, place in self.cut_anywhere(prepare):
            self.lose("journal.json", "journal.json.prev")
            with self.subTest(point=point, at=at, place=place):
                self.assertEqual(set(self.machine.boot()), {0}, self.machine.last_output())
                self.assertOnTheCommittedRelease()
                releases.add(self.machine.committed()["release"]["version"])
        # Whatever was installed is brought to the release that was committed last.
        self.assertEqual(releases, {"R1", "R2"})

    def test_a_lost_journal_over_untouched_packages_starts_empty(self):
        machine = self.machine
        self.install("R1", {WEB_UI: "1.1.0"})
        tx_id = self.stage("R2", {WEB_UI: "1.2.0"})
        (machine.tree / "cache" / "stale_1.0_all.deb").write_bytes(b"left by nobody")
        self.spoil("journal.json", "journal.json.prev")
        self.assertEqual(machine.run(), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual((journal["staged"], journal["active"], journal["history"], journal["bad"]), (None, None, [], {}))
        self.assertGreaterEqual(journal["seq"], int(machine.now) - 5, "ids never come again")
        self.assertEqual(len(self.kept_aside()), 1)
        self.assertEqual(len(self.kept_aside("journal.json.prev.corrupt.*")), 1)
        # What nobody knows of goes; what the committed release pins stays.
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertEqual([entry.name for entry in (machine.tree / "cache").glob("*")], [deb_name(WEB_UI, "1.1.0")])
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.status()["state"], "none")
        again = self.stage("R2", {WEB_UI: "1.2.0"})
        self.assertNotEqual(again, tx_id)
        self.assertGreater(int(again.split("-")[0]), int(tx_id.split("-")[0]))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R2")

    def test_the_newest_three_unreadable_journals_are_kept(self):
        machine = self.machine
        self.stage()
        machine.paths.usb_updating.write_text("")
        for _ in range(5):
            machine.tick(10)
            self.spoil("journal.json", "journal.json.prev")
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertEqual(len(self.kept_aside()), 3)
        self.assertLessEqual(len(self.kept_aside("journal.json.prev.corrupt.*")), 3)
        stamps = [int(name.rsplit(".", 1)[1]) for name in self.kept_aside()]
        self.assertGreater(min(stamps), int(machine.now) - 35)

    def lost_under_an_install(self, at_boot, drop_cache=False):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0"})
        self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        if at_boot:
            machine.cut_step = "applying:start"
            self.assertIsInstance(machine.run(), PowerCut)
        else:
            machine.die_step = "applying:start"
            self.assertIsInstance(machine.run(), Killed)
        self.assertEqual(machine.versions()[BACKEND], "1.2.0")
        self.spoil("journal.json", "journal.json.prev")
        if drop_cache:
            (machine.tree / "cache" / deb_name(BACKEND, "1.1.0")).unlink()
        machine.events.clear()
        if at_boot:
            self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        else:
            self.assertEqual(self.restart(), 0, machine.last_output())
        return machine.last()

    def test_a_lost_journal_over_changed_packages_has_the_committed_release_put_back(self):
        for at_boot in (True, False):
            with self.subTest(at_boot=at_boot):
                machine = self.new_machine()
                tx = self.lost_under_an_install(at_boot)
                self.assertSettled("rolled_back", "R1")
                self.assertEqual((tx["origin"], tx["error"]["reason"], tx["to"]["release"]), ("recovery", "journal_lost", "R1"))
                self.assertEqual((tx["rollback"]["target"], tx["rollback"]["release"]), ("from", "R1"))
                self.assertEqual({entry["package"]: entry["source"] for entry in tx["rollback"]["plan"]},
                                 {BACKEND: "cache", DIAL: "base"})
                self.assertEqual(machine.versions(), dict(BASE_VERSIONS, **{BACKEND: "1.1.0"}))
                self.assertEqual(machine.journal()["bad"], {}, "no release is to blame")
                self.assertEqual(machine.events[-2:], ["rolling_back", "rolled_back"])
                self.assertEqual(tx["rollback"]["verify"]["status"], "pass")
                if at_boot:
                    self.assertAppsUntouched(machine.boot_calls)
                attributes = json.loads((machine.main("attributes"), machine.last_output())[1])
                self.assertEqual((attributes["app_update_origin"], attributes["app_update_error"], attributes["release_match"]),
                                 ("recovery", "journal_lost", "true"))

    def test_without_the_committed_releases_packages_the_images_release_is_put_back(self):
        machine = self.machine
        tx = self.lost_under_an_install(at_boot=True, drop_cache=True)
        self.assertSettled("rolled_back", PLATFORM)
        self.assertEqual((tx["origin"], tx["rollback"]["target"], tx["rollback"]["release"]), ("recovery", "base", PLATFORM))
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.paths.committed_lock.read_bytes(), machine.paths.base_lock.read_bytes())

    def test_the_history_keeps_the_last_twenty(self):
        machine = self.machine
        self.stage()
        journal = machine.journal()
        journal["history"] = [{"id": f"{index}-000000000000", "state": "applied"} for index in range(30)]
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        self.assertEqual(machine.run(), 0, machine.last_output())
        history = machine.journal()["history"]
        self.assertEqual(len(history), 20)
        self.assertEqual((history[0]["id"], history[-1]["state"]), ("11-000000000000", "applied"))

    # -- no room to write ------------------------------------------------------

    def test_a_full_disk_costs_the_reserve_and_not_the_record(self):
        machine = self.machine
        self.stage()
        reserve = machine.tree / "reserve.bin"
        self.assertEqual(reserve.stat().st_size, 1 << 20, "set aside when the release was staged")
        refused = []

        def full(path):
            if path.name == "journal.json.new" and reserve.exists():
                refused.append(machine.place())
                return errno.ENOSPC
            return None

        machine.write_errors = full
        started = machine.mono
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(refused, [None], "one write found the disk full, and freed the megabyte")
        self.assertFalse(machine.paths.journal_fallback.exists())
        self.assertEqual(reserve.stat().st_size, 1 << 20, "and it is set aside again at the end")
        self.assertLess(machine.mono - started, 400)

    def test_a_release_is_not_begun_on_a_disk_that_takes_no_record(self):
        machine = self.machine
        tx_id = self.stage()
        before = (machine.tree / "journal.json").read_bytes()
        machine.write_errors = lambda path: errno.ENOSPC if path.name == "journal.json.new" else None
        for env in (DIRECT, None):
            with self.subTest(direct=bool(env)):
                machine.calls.clear()
                self.assertEqual(machine.run("idle", env=env), 0, machine.last_output())
                self.assertEqual((machine.tree / "journal.json").read_bytes(), before)
                status = machine.status()
                self.assertEqual((status["state"], status["blocked"]["reason"], status["transaction"]["id"]),
                                 ("staged", "journal_unwritable", tx_id))
                self.assertEqual(machine.versions(), BASE_VERSIONS)
                self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
                self.assertEqual(machine.commands("systemctl", "stop"), [])
        # With room again the record on the root filesystem comes home and the release is installed.
        self.assertTrue(machine.paths.journal_fallback.exists())
        machine.write_errors = lambda path: None
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertFalse(machine.paths.journal_fallback.exists())
        self.assertIsNone(machine.status()["blocked"])

    def test_a_disk_that_fills_up_under_an_install_has_the_release_taken_back(self):
        machine = self.machine
        tx_id = self.stage()
        full = []
        machine.on_command = lambda argv: full.append(argv) if argv[:2] == ["dpkg", "--force-confold"] else None
        machine.write_errors = lambda path: errno.ENOSPC if full and path.name == "journal.json.new" else None
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        # No step forward without a record of it: the way back is recorded on the root filesystem.
        record = json.loads(machine.paths.journal_fallback.read_text())
        tx = record["history"][-1]
        self.assertEqual((record["active"], tx["id"], tx["state"], tx["error"]["reason"]),
                         (None, tx_id, "rolled_back", "journal_unwritable"))
        self.assertEqual(stat.S_IMODE(machine.paths.journal_fallback.stat().st_mode), 0o600)
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.place(), "applying:install", "what the data partition still says")
        self.assertEqual(machine.status()["state"], "rolled_back")
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit))
            self.assertTrue(machine.units[unit]["active"])
        self.assertEqual(machine.events[-2:], ["rolling_back", "rolled_back"])
        # Later runs go by the newer record, and bring it home once they can.
        machine.calls.clear()
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertTrue(machine.paths.journal_fallback.exists())
        machine.write_errors = lambda path: None
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertFalse(machine.paths.journal_fallback.exists())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_a_power_cut_after_the_way_back_went_to_the_root_filesystem_is_recovered_from_there(self):
        machine = self.machine
        tx_id = self.stage()
        full = []
        machine.on_command = lambda argv: full.append(argv) if argv[:2] == ["dpkg", "--force-confold"] else None
        machine.write_errors = lambda path: errno.ENOSPC if full and path.name == "journal.json.new" else None
        machine.cut_step = None
        machine.cut_when = lambda what: "dpkg unpacks" in what and len(full) == 2
        self.assertIsInstance(machine.run("idle"), PowerCut)
        self.assertEqual(json.loads(machine.paths.journal_fallback.read_text())["active"]["state"], "rolling_back")
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        tx = json.loads(machine.paths.journal_fallback.read_text())["history"][-1]
        self.assertEqual((tx["id"], tx["state"], tx["error"]["reason"]), (tx_id, "rolled_back", "journal_unwritable"))
        self.assertEqual(machine.versions(), BASE_VERSIONS)

    def test_with_no_place_to_write_at_all_the_release_is_still_taken_back(self):
        machine = self.machine
        self.stage()
        full = []
        machine.on_command = lambda argv: full.append(argv) if argv[:2] == ["dpkg", "--force-confold"] else None

        def nowhere(path):
            if full and path.name == "journal.json.new":
                return errno.ENOSPC
            if full and path.name == "journal.fallback.json.tmp":
                return errno.EROFS
            return None

        machine.write_errors = nowhere
        self.assertEqual(machine.run("idle", env=DIRECT), 0, machine.last_output())
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.status()["state"], "rolled_back")
        for unit in APP_UNITS:
            self.assertFalse(machine.masked(unit))
            self.assertTrue(machine.units[unit]["active"])
        # The disks say less than happened; whoever reads them next ends in a state that holds.
        machine.write_errors = lambda path: None
        self.assertEqual(self.restart("idle", env=DIRECT), 0, machine.last_output())
        self.assertIsNone(machine.journal()["active"])
        self.assertSettled()


    def test_a_disk_that_takes_no_record_from_any_write_of_a_run_on(self):
        # (the root filesystem takes it, the run uses its own code, the release fails, what comes next)
        cases = (
            (True, False, False, "run"), (True, True, False, "run"), (True, False, True, "run"),
            (True, False, False, "boot"), (True, False, False, "boot on the full disk"),
            (False, False, False, "run"), (False, True, False, "boot"), (False, False, True, "boot"),
        )
        for fallback, direct, failing, then in cases:
            env = DIRECT if direct else None
            first, ends = 0, set()
            while True:
                first += 1
                machine = self.new_machine()
                if failing:
                    self.failing_release()
                else:
                    self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
                writes, full = [], [True]

                def refuse(path):
                    if not full[0]:
                        return None
                    if path.name == "journal.json.new":
                        writes.append(path)
                        if len(writes) >= first:
                            return errno.ENOSPC
                    if not fallback and len(writes) >= first and path.name == "journal.fallback.json.tmp":
                        return errno.EROFS
                    return None

                machine.write_errors = refuse
                result = machine.run("idle", env=env)
                if len(writes) < first:
                    self.assertEqual(result, 0, machine.last_output())
                    break
                with self.subTest(fallback=fallback, direct=direct, failing=failing, then=then, first=first,
                                  place=machine.place()):
                    self.assertIn(result, (0, 1), machine.last_output())
                    for unit in APP_UNITS:
                        self.assertFalse(machine.masked(unit), f"{unit} is masked")
                        self.assertTrue(machine.units[unit]["active"], f"{unit} does not run")
                    if then == "boot on the full disk":
                        machine.boot()
                    full[0] = False
                    if then.startswith("boot"):
                        self.assertEqual(set(machine.boot()), {0}, machine.last_output())
                    for _ in range(8):
                        code = self.restart("idle", env=env)
                        self.assertIn(code, (0, 1), machine.last_output())
                        journal = machine.journal()
                        if code == 0 and journal["active"] is None and journal["staged"] is None:
                            break
                    self.assertFalse(machine.paths.journal_fallback.exists())
                    self.assertIsNone(journal["staged"], machine.last_output())
                    self.assertSettled()
                    ends.add(machine.last()["state"])
            self.assertGreater(first, 5)
            self.assertLessEqual(ends, {"rolled_back"} if failing else {"applied", "rolled_back"})


class NightlyTests(RecoveryTest):
    """The 03:00 run also does the restart every night has."""

    def old(self):
        """A machine whose apps have run for more than an hour."""
        machine = self.new_machine()
        machine.mono = 5000.0
        return machine

    def restarts(self):
        return self.machine.commands("systemctl", "start", RESTART_UNIT)

    def test_the_timer_run_restarts_backend_and_dial(self):
        machine = self.old()
        pids = {unit: state["pid"] for unit, state in machine.units.items()}
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual(self.restarts(), [["systemctl", "start", RESTART_UNIT]])
        self.assertFalse(machine.paths.nightly_pending.exists())
        self.assertEqual({unit for unit in APP_UNITS if machine.units[unit]["pid"] != pids[unit]}, {BACKEND_UNIT, DIAL_UNIT})
        # On a machine that never staged a thing there is a status all the same.
        self.assertEqual((machine.status()["state"], machine.status()["transaction"]), ("none", None))
        self.assertFalse(machine.paths.tree.exists())

    def test_no_other_trigger_restarts_them(self):
        machine = self.old()
        for trigger in ("idle", "boot", "manual", "nonsense"):
            self.assertEqual(machine.run(trigger), 0, machine.last_output())
        self.assertEqual(self.restarts(), [])

    def test_a_night_with_an_install_restarts_them_once(self):
        machine = self.old()
        self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(self.restarts(), [], "both were started by the install a moment ago")
        self.assertEqual(len(machine.commands("systemctl", "restart", DIAL_UNIT)), 1)
        self.assertFalse(machine.paths.nightly_pending.exists())

    def test_an_install_that_left_one_of_them_alone_is_followed_by_the_restart(self):
        machine = self.old()
        self.stage("R1", {DIAL: "1.1.0"})
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(len(self.restarts()), 1)
        # After the install, never inside it.
        self.assertGreater(self.position("systemctl", "start", RESTART_UNIT),
                           self.position("systemctl", "start", "--no-block", ATTRIBUTES_UNIT))

    def test_apps_started_within_ten_minutes_are_not_restarted(self):
        machine = self.old()
        for unit in (BACKEND_UNIT, DIAL_UNIT):
            machine.units[unit].update(started=machine.mono - 590, entered=machine.mono - 590)
        self.assertEqual(machine.run("timer"), 0)
        self.assertEqual(self.restarts(), [])
        machine.units[DIAL_UNIT].update(entered=machine.mono - 700)
        self.assertEqual(machine.run("timer"), 0)
        self.assertEqual(len(self.restarts()), 1)

    def test_a_timer_run_behind_another_run_leaves_the_restart_to_it(self):
        machine = self.old()
        machine.paths.run_dir.mkdir(parents=True)
        holder = os.open(machine.paths.apply_lock, os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = machine.mono
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertTrue(120 <= machine.mono - started < 130, machine.mono - started)
        self.assertEqual(self.restarts(), [])
        self.assertTrue(machine.paths.nightly_pending.exists())
        self.assertEqual(machine.commands("systemctl"), [], "it touched nothing")
        # Asked not to wait, it says that the lock is busy.
        started = machine.mono
        self.assertEqual(machine.run("manual", "--no-wait"), 75)
        self.assertLess(machine.mono - started, 1)
        fcntl.flock(holder, fcntl.LOCK_UN)
        # The run that held the lock finds the flag when it is done.
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(len(self.restarts()), 1)
        self.assertFalse(machine.paths.nightly_pending.exists())
        self.assertEqual(machine.run("idle"), 0)
        self.assertEqual(len(self.restarts()), 1)

    def test_a_shot_at_night_is_waited_for_a_while_and_never_cut_short(self):
        for staged in (False, True):
            for seconds, over in ((90, True), (ENDLESS, False)):
                with self.subTest(staged=staged, seconds=seconds):
                    machine = self.old()
                    tx_id = self.stage() if staged else None
                    pids = {unit: state["pid"] for unit, state in machine.units.items()}
                    machine.machine_status = "heating"
                    ends = machine.mono + seconds

                    def nap(duration, machine=machine, ends=ends, real=machine.sleep):
                        real(duration)
                        if machine.mono >= ends:
                            machine.machine_status = "idle"

                    seen = []
                    machine.on_command = lambda argv, machine=machine, seen=seen: (
                        seen.append(machine.machine_status) if argv == ["systemctl", "start", RESTART_UNIT] else None
                    )
                    with mock.patch.object(tool, "sleep", nap):
                        self.assertEqual(machine.run("timer"), 0, machine.last_output())
                    if staged:
                        # Busy at the look before the claim: it waits for another trigger.
                        self.assertEqual((machine.journal()["staged"]["id"], machine.status()["state"]), (tx_id, "staged"))
                        self.assertEqual(machine.status()["blocked"]["reason"], "machine_busy")
                    self.assertFalse(machine.paths.nightly_pending.exists())
                    if over:
                        self.assertEqual(seen, ["idle"], "restarted once the shot was over")
                    else:
                        self.assertEqual(seen, [])
                        self.assertEqual({unit: state["pid"] for unit, state in machine.units.items()}, pids)
                        self.assertIn("no nightly restart tonight: the machine stayed busy", machine.last_output())
                    # Never left for a run in the day: the backend may be waiting for that run to end.
                    machine.machine_status = "idle"
                    machine.tick(9 * 3600)
                    before = len(self.restarts())
                    self.assertEqual(machine.run("idle"), 0, machine.last_output())
                    self.assertEqual(len(self.restarts()), before)
                    if staged:
                        self.assertSettled("applied", "R1")

    def test_a_shot_after_the_install_at_night_brings_no_second_restart(self):
        for seconds in (100, 590, ENDLESS):
            with self.subTest(seconds=seconds):
                machine = self.old()
                self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
                shot = {}

                def start_a_shot(argv, machine=machine, shot=shot, seconds=seconds):
                    # The install is over and published: a shot starts.
                    if argv[:3] == ["systemctl", "start", "--no-block"] and ATTRIBUTES_UNIT in argv and not shot:
                        machine.machine_status = "heating"
                        shot.update(start=machine.mono, ends=machine.mono + seconds)

                def nap(duration, machine=machine, shot=shot, real=machine.sleep):
                    real(duration)
                    if shot and machine.mono >= shot["ends"]:
                        machine.machine_status = "idle"

                machine.on_command = start_a_shot
                with mock.patch.object(tool, "sleep", nap):
                    self.assertEqual(machine.run("timer"), 0, machine.last_output())
                self.assertSettled("applied", "R1")
                self.assertEqual(self.restarts(), [])
                # Their age is looked at before any wait: nothing to wait for.
                self.assertLess(machine.mono - shot["start"], 60)
                self.assertIn("started a moment ago", machine.last_output())

    def test_the_restart_waits_for_a_flash_and_is_skipped_for_one_that_does_not_end(self):
        machine = self.old()
        machine.flash_until = machine.mono + 100
        machine.backend_log = "Firmware 0.2.19 is outdated, upgrading\n"
        seen = []
        machine.on_command = lambda argv: seen.append(machine.flash_until) if argv == ["systemctl", "start", RESTART_UNIT] else None
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual(seen, [None], "the restart came after the flash")

        machine = self.old()
        machine.flash_until = machine.mono + 50000
        machine.backend_log = "Firmware 0.2.19 is outdated, upgrading\n"
        started = machine.mono
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual(self.restarts(), [])
        self.assertTrue(600 <= machine.mono - started < 660, machine.mono - started)
        self.assertFalse(machine.paths.nightly_pending.exists(), "there is no restart this night")
        self.assertIn("no nightly restart", machine.last_output())


class ReadOnlyTests(InstallerTest):
    """status, attributes and api: asked at any moment, by anyone."""

    ATTRIBUTES = {
        "release_version", "release_match", "app_update_capable", "app_backend_version", "app_dial_version",
        "app_watcher_version", "app_web_ui_version", "app_plotter_ui_version", "app_crash_reporter_version",
        "app_firmware_version", "app_update_state", "app_update_target", "app_update_from", "app_update_at",
        "app_update_trigger", "app_update_origin", "app_update_firmware", "app_update_error", "app_smoke_status",
        "app_smoke_failed_checks",
    }

    def ask(self, *command):
        self.assertEqual(self.machine.main(*command), 0, self.machine.last_output())
        return json.loads(self.machine.last_output())

    def snapshot(self):
        return {
            str(path): (path.lstat().st_mtime_ns, path.lstat().st_size, path.lstat().st_ino)
            for path in sorted(self.machine.root.rglob("*"))
        }

    def test_the_api_a_launcher_speaks(self):
        self.assertEqual(self.ask("api"), {"installer_api": [1], "journal_schema": 1, "db_migration": True})
        self.assertEqual(self.machine.calls, [])

    def test_status_of_a_release_that_was_called_back(self):
        machine = self.machine
        self.install("R1", {DIAL: "1.1.0"})
        waiting = self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        self.assertEqual(machine.stage(machine.bundle("R1", {DIAL: "1.1.0"}), "hawkbit"), 0, machine.last_output())
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "already_installed")
        changes = [{"package": BACKEND, "from": "1.0.0", "to": "1.2.0"}, {"package": DIAL, "from": "1.1.0", "to": "1.2.0"}]
        for status in (machine.status(), self.ask("status", "--json")):
            shown = status["transaction"]
            self.assertEqual((status["state"], shown["id"], shown["error"]["reason"]), ("superseded", waiting, "recalled"))
            self.assertEqual((shown["from_release"], shown["to_release"], shown["changes"]), ("R1", "R2", changes))
            self.assertEqual((shown["restarts"], shown["firmware"]["changed"]), ([BACKEND_UNIT, DIAL_UNIT], False))
        attributes = self.ask("attributes")
        self.assertEqual((attributes["app_update_state"], attributes["app_update_from"], attributes["app_update_target"]),
                         ("superseded", "R1", "R2"))

    def test_they_wait_for_no_lock_and_write_nothing(self):
        machine = self.machine
        self.stage()
        machine.cut_step = "applying:install"
        self.assertIsInstance(machine.run(), PowerCut)   # a run is in the middle of it
        machine.dying = None
        holders = []
        for path in (machine.paths.apply_lock, machine.paths.journal_lock):
            holders.append(os.open(path, os.O_RDWR | os.O_CREAT))
            self.addCleanup(os.close, holders[-1])
            fcntl.flock(holders[-1], fcntl.LOCK_EX)
        before, started = self.snapshot(), machine.mono
        machine.calls.clear()
        status = self.ask("status", "--json")
        attributes = self.ask("attributes")
        self.assertEqual(machine.main("status"), 0)
        self.assertEqual(self.ask("api")["installer_api"], [1])
        self.assertEqual(self.snapshot(), before)
        self.assertLess(machine.mono - started, 5)
        self.assertEqual((status["state"], status["step"]), ("applying", "install"))
        self.assertEqual(attributes["app_update_state"], "applying")
        self.assertEqual({call[0] for call in machine.calls}, {"dpkg-query", "dpkg-deb"} & {call[0] for call in machine.calls})

    def test_status_of_a_machine_as_built(self):
        status = self.ask("status", "--json")
        self.assertEqual({key: value for key, value in status.items() if key != "updated_at"}, {
            "schema": 1, "slot": "A", "capable": True, "platform": PLATFORM, "release": PLATFORM,
            "release_match": True, "state": "none", "step": None, "blocked": None, "transaction": None,
        })
        self.assertEqual(status["updated_at"], int(self.machine.now))
        self.assertFalse(self.machine.paths.run_dir.exists())

    def test_status_of_a_release_that_waits(self):
        machine = self.machine
        tx_id = self.stage("R1", {BACKEND: "1.1.0", WEB_UI: "1.1.0", FIRMWARE: "0.2.21"}, origin="usb")
        status = self.ask("status", "--json")
        self.assertEqual(status, json.loads(machine.paths.status.read_text()) | {"updated_at": status["updated_at"]})
        self.assertEqual(status["transaction"], {
            "id": tx_id, "origin": "usb", "trigger": None, "from_release": PLATFORM, "to_release": "R1",
            "changes": [
                {"package": BACKEND, "from": "1.0.0", "to": "1.1.0"}, {"package": WEB_UI, "from": "1.0.0", "to": "1.1.0"},
                {"package": FIRMWARE, "from": "0.2.20", "to": "0.2.21"},
            ],
            "restarts": [BACKEND_UNIT, DIAL_UNIT],
            "firmware": {"changed": True, "result": None}, "smoke": {"status": None, "failed_checks": []},
            "staged_at": status["transaction"]["staged_at"], "started_at": None, "finished_at": None, "error": None,
        })
        self.assertEqual((status["state"], status["step"], status["blocked"]), ("staged", None, None))
        # What stands in the way is looked at now, whatever the last run found.
        machine.paths.usb_updating.write_text("")
        self.assertEqual(self.ask("status", "--json")["blocked"], {"reason": "usb_update", "at": int(machine.now)})
        machine.paths.shutdown_scheduled.parent.mkdir(parents=True)
        machine.paths.shutdown_scheduled.write_text("")
        self.assertEqual(self.ask("status", "--json")["blocked"]["reason"], "reboot_scheduled")
        machine.paths.usb_updating.unlink()
        machine.paths.shutdown_scheduled.unlink()
        machine.rauc_operation = "installing"
        self.assertEqual(self.ask("status", "--json")["blocked"]["reason"], "rauc_busy")
        self.assertIsNone(machine.status()["blocked"], "the file is not this command's to write")

    def test_status_for_a_person(self):
        machine = self.machine
        tx_id = self.stage("R1", {DIAL: "1.1.0"})
        machine.paths.usb_updating.write_text("")
        self.assertEqual(machine.main("status"), 0)
        lines = machine.last_output().splitlines()
        self.assertEqual(lines, [
            f"app-update: slot A, platform {PLATFORM}, release {PLATFORM} (installed)",
            "app-update: this system can take app updates",
            f"app-update: update {tx_id} to release R1: staged",
            f"app-update:   {DIAL}: 1.0.0 -> 1.1.0",
            "app-update:   not installed now: usb_update",
        ])
        for line in lines:
            self.assertFalse(line.startswith("<< "), "RAUC reads lines that start so")

    def test_release_match_says_whether_dpkg_holds_the_committed_release(self):
        machine = self.machine
        self.assertTrue(self.ask("status", "--json")["release_match"])
        machine.dpkg[WATCHER] = ("ii ", "0.9.0")
        self.assertFalse(self.ask("status", "--json")["release_match"])
        machine.dpkg[WATCHER] = ("iU ", "1.0.0")
        self.assertFalse(self.ask("status", "--json")["release_match"])
        machine.dpkg[WATCHER] = ("ii ", "1.0.0")
        machine.paths.firmware_bin.write_bytes(firmware_image("0.2.99"))
        self.assertFalse(self.ask("status", "--json")["release_match"])
        self.assertEqual(self.ask("attributes")["release_match"], "false")

    def test_attributes_of_a_machine_as_built(self):
        attributes = self.ask("attributes")
        self.assertEqual(set(attributes), self.ATTRIBUTES)
        self.assertEqual(attributes, {
            "release_version": PLATFORM, "release_match": "true", "app_update_capable": "true",
            "app_backend_version": "1.0.0", "app_dial_version": "1.0.0", "app_watcher_version": "1.0.0",
            "app_web_ui_version": "1.0.0", "app_plotter_ui_version": "1.0.0", "app_crash_reporter_version": "1.0.0",
            "app_firmware_version": "0.2.20", "app_update_state": "none", "app_update_target": "none",
            "app_update_from": "none", "app_update_at": "none", "app_update_trigger": "none",
            "app_update_origin": "none", "app_update_firmware": "none", "app_update_error": "none",
            "app_smoke_status": "none", "app_smoke_failed_checks": "none",
        })

    def test_attributes_through_an_install(self):
        machine = self.machine
        self.stage("R1", {BACKEND: "1.1.0~rc1+g1a2b3c4d", FIRMWARE: "0.2.21"}, origin="hawkbit")
        staged = self.ask("attributes")
        self.assertEqual(
            {key: staged[key] for key in ("app_update_state", "app_update_target", "app_update_from", "app_update_origin",
                                          "app_update_trigger", "release_version", "app_backend_version")},
            {"app_update_state": "staged", "app_update_target": "R1", "app_update_from": PLATFORM,
             "app_update_origin": "hawkbit", "app_update_trigger": "none", "release_version": PLATFORM,
             "app_backend_version": "1.0.0"},
        )
        self.assertRegex(staged["app_update_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        applied = self.ask("attributes")
        self.assertEqual(set(applied), self.ATTRIBUTES)
        self.assertEqual(
            {key: applied[key] for key in self.ATTRIBUTES - {"app_update_at"}},
            {
                "release_version": "R1", "release_match": "true", "app_update_capable": "true",
                "app_backend_version": "1.1.0~rc1+g1a2b3c4d", "app_dial_version": "1.0.0", "app_watcher_version": "1.0.0",
                "app_web_ui_version": "1.0.0", "app_plotter_ui_version": "1.0.0", "app_crash_reporter_version": "1.0.0",
                "app_firmware_version": "0.2.21", "app_update_state": "applied", "app_update_target": "R1",
                "app_update_from": PLATFORM, "app_update_trigger": "timer", "app_update_origin": "hawkbit",
                "app_update_firmware": "applied", "app_update_error": "none", "app_smoke_status": "pass",
                "app_smoke_failed_checks": "none",
            },
        )
        self.assertGreater(applied["app_update_at"], staged["app_update_at"])
        for value in applied.values():
            self.assertRegex(value, r"^[A-Za-z0-9_.,:@+~-]{1,128}$")

    def test_attributes_of_packages_dpkg_does_not_hold_whole(self):
        machine = self.machine
        machine.dpkg[WATCHER] = ("iF ", "1.0.0")
        machine.dpkg[WEB_UI] = ("rc ", "1.0.0")
        del machine.dpkg[PLOTTER_UI]
        machine.paths.committed_lock.unlink()
        attributes = self.ask("attributes")
        self.assertEqual(
            (attributes["app_watcher_version"], attributes["app_web_ui_version"], attributes["app_plotter_ui_version"]),
            ("broken", "missing", "missing"),
        )
        # Without a lockfile of what runs, the image is its own release, and nobody can say that it runs it.
        self.assertEqual((attributes["release_version"], attributes["release_match"], attributes["app_update_capable"]),
                         (PLATFORM, "false", "true"))
        machine.paths.image_version.unlink()
        self.assertEqual(self.ask("attributes")["release_version"], "unknown")

    def test_a_system_that_was_not_started_from_a_slot(self):
        machine = self.machine
        (machine.root / "proc/cmdline").write_text("console=ttymxc0,115200 root=/dev/mmcblk2p3 rootwait rw\n")
        status = self.ask("status", "--json")
        self.assertEqual((status["slot"], status["capable"], status["state"], status["release"], status["release_match"]),
                         (None, False, "none", PLATFORM, True))
        attributes = self.ask("attributes")
        self.assertEqual(set(attributes), self.ATTRIBUTES)
        self.assertEqual((attributes["app_update_capable"], attributes["release_version"], attributes["app_dial_version"]),
                         ("false", PLATFORM, "1.0.0"))
        self.assertEqual(self.ask("api")["journal_schema"], 1)
        self.assertEqual(machine.main("status"), 0)
        self.assertIn("cannot take app updates", machine.last_output())
        # Nothing to install on, and nothing to break either.
        machine.mono = 5000.0
        self.assertEqual(machine.main("boot"), 0)
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual(machine.commands("systemctl", "start", RESTART_UNIT), [["systemctl", "start", RESTART_UNIT]])
        self.assertEqual(machine.main("restore", "--base"), 20)
        self.assertFalse(machine.paths.tree.exists())
        self.assertEqual(machine.status()["slot"], None)

    def test_a_journal_nobody_can_read_does_not_stop_them(self):
        machine = self.machine
        self.stage()
        (machine.tree / "journal.json").write_bytes(b"\xff\xfe{")
        (machine.tree / "journal.json.prev").write_bytes(b"")
        before = self.snapshot()
        self.assertEqual(self.ask("status", "--json")["state"], "none")
        self.assertEqual(self.ask("attributes")["app_update_state"], "none")
        self.assertEqual(self.snapshot(), before)

    def test_the_folder_on_the_data_partition_survives_a_factory_reset(self):
        # A factory reset removes every entry of /meticulous-user whose name does not start with a dot.
        paths = tool.Paths("/")
        self.assertEqual(str(paths.tree), "/meticulous-user/.app-update")
        self.assertTrue(paths.tree.name.startswith("."))
        self.assertEqual(paths.tree.parent, paths.user)
        self.stage()
        tree = self.machine.paths.tree
        self.assertEqual(stat.S_IMODE(tree.stat().st_mode), 0o700)
        self.assertEqual(sorted(entry.name for entry in tree.iterdir()), ["A", "booted.json"])


class RestoreTests(RecoveryTest):
    """restore --base: back to the image's own release, without a bundle."""

    def test_the_images_release_is_staged_and_a_trigger_installs_it(self):
        machine = self.machine
        self.install("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"})
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        tx = machine.journal()["staged"]
        self.assertEqual((tx["origin"], tx["to"]["release"], tx["state"]), ("manual", PLATFORM, "staged"))
        folder = machine.tree / "tx" / tx["id"]
        # Its installer is the installed copy, and it needs no package the image does not keep.
        self.assertEqual((folder / "installer").read_bytes(), machine.paths.tool.read_bytes())
        self.assertEqual(tx["installer"]["sha256"], sha256(machine.paths.tool.read_bytes()))
        self.assertEqual((folder / "app-lock.json").read_bytes(), machine.paths.base_lock.read_bytes())
        self.assertEqual(list((folder / "debs").glob("*")), [])
        self.assertEqual(machine.versions()[BACKEND], "1.1.0", "nothing is installed yet")
        self.assertEqual(machine.events, ["staged"])
        self.assertEqual(machine.status()["transaction"]["to_release"], PLATFORM)
        self.assertEqual(machine.run("manual"), 0, machine.last_output())
        self.assertSettled("applied", PLATFORM)
        self.assertEqual(machine.versions(), BASE_VERSIONS)
        self.assertEqual(machine.paths.committed_lock.read_bytes(), machine.paths.base_lock.read_bytes())
        self.assertEqual(machine.last()["firmware"]["result"], "applied")
        self.assertEqual(list((machine.tree / "cache").glob("*")), [])

    def test_on_the_images_release_there_is_nothing_to_restore(self):
        machine = self.machine
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        self.assertIsNone(machine.journal()["staged"])
        self.assertFalse(machine.paths.last_stage.exists(), "that file is the handler's")

    def test_packages_installed_by_hand_are_put_back_too(self):
        machine = self.machine
        machine.dpkg[WATCHER] = ("ii ", "9.9.9")
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", PLATFORM)
        self.assertEqual(machine.versions(), BASE_VERSIONS)

    def test_it_takes_the_place_of_a_release_that_waits(self):
        machine = self.machine
        self.install("R1", {DIAL: "1.1.0"})
        waiting = self.stage("R2", {DIAL: "1.2.0"})
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual((journal["history"][-1]["id"], journal["history"][-1]["error"]["reason"]), (waiting, "newer_bundle"))
        self.assertEqual(journal["staged"]["to"]["release"], PLATFORM)

    def test_on_the_images_release_it_calls_back_a_release_that_waits(self):
        machine = self.machine
        waiting = self.stage("R2", {DIAL: "1.2.0"})
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        journal = machine.journal()
        self.assertIsNone(journal["staged"])
        self.assertEqual((journal["history"][-1]["id"], journal["history"][-1]["error"]["reason"]), (waiting, "recalled"))
        shown = machine.status()["transaction"]
        self.assertEqual((shown["id"], shown["from_release"], shown["to_release"]), (waiting, PLATFORM, "R2"))
        self.assertEqual(shown["changes"], [{"package": DIAL, "from": "1.0.0", "to": "1.2.0"}])
        self.assertEqual((shown["restarts"], shown["firmware"]["changed"]), ([DIAL_UNIT], False))

    def test_its_refusals(self):
        machine = self.machine
        self.assertEqual(machine.main("restore"), 2)
        self.install("R1", {DIAL: "1.1.0"})
        (machine.paths.base_dir / deb_name(DIAL, "1.0.0")).unlink()
        self.assertEqual(machine.main("restore", "--base"), 20)
        self.assertIn("REFUSED not_capable", machine.last_output())

        machine = self.new_machine()
        self.install("R1", {DIAL: "1.1.0"})
        machine.free_user = 1 << 20
        self.assertEqual(machine.main("restore", "--base"), 24)

        # A database the image's backend cannot use, and no other backend to go back to.
        machine = self.new_machine()
        self.install("R1", {BACKEND: "1.1.0"}, revision="0123456789ab")
        machine.history_db("0123456789ab")
        self.assertEqual(machine.main("restore", "--base"), 26)
        self.assertIsNone(machine.journal()["staged"])


class FaultTests(RecoveryTest):
    """The bench's way of stopping the installer at a chosen step."""

    def test_exit_at_a_step(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.run_fault.write_text("exit@applying:install\n")
        result = machine.run(env=DIRECT)
        self.assertIsInstance(result, Died)
        self.assertEqual(result.code, 70)
        self.assertFalse(machine.paths.run_fault.exists(), "used up before it acts, or it would act for ever")
        self.assertEqual(machine.place(), "applying:install")
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [], "right after the step was written")
        self.assertIn("bench fault exit@applying:install", machine.last_output())
        self.assertEqual(self.restart(env=DIRECT), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["id"], self.counters(machine.last())), (tx_id, {"install": 1}))

    def test_hang_at_a_step_in_the_folder_that_survives_a_reboot(self):
        machine = self.machine
        self.stage()
        fault = machine.tree / "fault"
        fault.write_text("hang@verifying:smoke")
        self.assertIsInstance(machine.run(env=DIRECT), Hung)
        self.assertFalse(fault.exists())
        self.assertEqual(machine.place(), "verifying:smoke")
        # reboot -ff
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(self.counters(machine.last()), {"verify": 1})

    def test_every_step_can_be_named(self):
        for place in ("applying:prepare", "applying:migrate", "applying:install", "applying:start",
                      "verifying:firmware", "verifying:smoke"):
            with self.subTest(place):
                machine = self.new_machine()
                self.stage()
                machine.paths.run_fault.write_text(f"exit@{place}\n")
                self.assertIsInstance(machine.run(env=DIRECT), Died)
                self.assertEqual(machine.place(), place)
        for place in ROLLBACK_STEPS:
            with self.subTest(place):
                machine = self.new_machine()
                self.failing_release()
                machine.paths.run_fault.write_text(f"hang@{place}\n")
                self.assertIsInstance(machine.run(env=DIRECT), Hung)
                self.assertEqual(machine.place(), place)

    def test_a_file_that_asks_for_nothing_known_is_left_alone(self):
        for text in ("exit@applying:install\nhang@verifying:smoke\n", "explode@applying:install\n", "exit@applying\n",
                     "", "exit@rolling_back:install\n"):
            with self.subTest(text):
                machine = self.new_machine()
                self.stage()
                machine.paths.run_fault.write_text(text)
                self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertSettled("applied", "R1")
                self.assertEqual(machine.paths.run_fault.read_text(), text)

    def test_a_link_is_not_a_fault_file(self):
        machine = self.machine
        self.stage()
        (machine.root / "elsewhere").write_text("exit@applying:install\n")
        machine.paths.run_fault.symlink_to(machine.root / "elsewhere")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")


class PowerCutTests(RecoveryTest):
    """The power goes at every single change the installer makes, one run
    after another, and each time the next boot must end with the machine on
    one whole release, its apps running, and nothing left over."""

    def sweep(self, prepare, expected, die=False, minimum=60):
        point, ends = 0, set()
        while True:
            point += 1
            machine = self.new_machine()
            prepare()
            machine.effects = 0
            if die:
                machine.die_at = point
            else:
                machine.cut_at = point
            result = machine.run("idle")
            if not isinstance(result, (PowerCut, Killed)):
                self.assertEqual(result, 0, machine.last_output())
                break
            with self.subTest(point=point, at=str(result), place=machine.place()):
                if die:
                    codes = [self.restart("idle")]
                else:
                    codes = machine.boot()
                self.assertEqual(set(codes), {0}, machine.last_output())
                self.assertSettled()
                tx = machine.last()
                ends.add(tx["state"])
                self.assertIn(tx["state"], expected, tx.get("error"))
                self.assertLessEqual(sum(self.counters(tx).values()), 1)
        self.assertGreater(point, minimum)
        return ends

    def test_a_power_cut_at_any_point_of_an_install(self):
        ends = self.sweep(lambda: self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"}), {"applied"})
        self.assertEqual(ends, {"applied"})

    def test_a_power_cut_at_any_point_of_an_install_over_another_release(self):
        def prepare():
            self.install("R1", {BACKEND: "1.1.0", WEB_UI: "1.1.0"})
            self.stage("R2", {BACKEND: "1.2.0", WATCHER: "1.2.0"})

        self.assertEqual(self.sweep(prepare, {"applied"}), {"applied"})
        self.assertEqual(self.machine.committed()["release"]["version"], "R2")

    def test_a_power_cut_at_any_point_of_a_rollback(self):
        self.assertEqual(self.sweep(self.failing_release, {"rolled_back"}), {"rolled_back"})

    def test_a_power_cut_at_any_point_of_a_rollback_to_the_images_release(self):
        def prepare():
            self.install("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
            self.stage("R2", {BACKEND: "1.2.0", DIAL: "1.2.0", WATCHER: "1.2.0"})
            # Neither R2 installs nor does R1's Dial any more.
            self.machine.dpkg_fails = lambda fields: (fields["Package"], fields["Version"]) in ((WATCHER, "1.2.0"), (DIAL, "1.1.0"))

        self.assertEqual(self.sweep(prepare, {"rolled_back"}), {"rolled_back"})
        self.assertEqual(self.machine.versions(), BASE_VERSIONS)

    def test_a_power_cut_at_any_point_of_a_release_that_fails_its_checks(self):
        def prepare():
            self.stage("R1", {DIAL: "1.1.0"})
            self.machine.broken.add((DIAL, "1.1.0"))

        self.assertEqual(self.sweep(prepare, {"rolled_back"}), {"rolled_back"})

    def test_a_power_cut_at_any_point_of_an_install_the_boot_begins(self):
        # The release waits when the machine is switched on: the boot unit
        # installs its packages and hands the checks to the apply step.
        point = 0
        while True:
            point += 1
            machine = self.new_machine()
            self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"})
            machine.reboot()
            machine.effects, machine.cut_at = 0, point
            codes = [machine.main("boot")]
            if not isinstance(codes[0], PowerCut):
                machine.finish_boot()
                machine.tick(2.0)
                codes.append(machine.main("run", "--trigger=boot"))
                if not isinstance(codes[1], PowerCut):
                    self.assertEqual(codes, [0, 0], machine.last_output())
                    break
            with self.subTest(point=point, at=str(codes[-1]), place=machine.place()):
                self.assertEqual(set(machine.boot()), {0}, machine.last_output())
                self.assertSettled("applied", "R1")
                self.assertLessEqual(sum(self.counters(machine.last()).values()), 1)
        self.assertGreater(point, 60)
        self.assertSettled("applied", "R1")

    def test_a_run_killed_at_any_point_of_an_install(self):
        ends = self.sweep(lambda: self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"}), {"applied"}, die=True)
        self.assertEqual(ends, {"applied"})

    def test_a_run_killed_at_any_point_of_a_rollback(self):
        self.assertEqual(self.sweep(self.failing_release, {"rolled_back"}, die=True), {"rolled_back"})

    def test_a_run_killed_at_any_command_of_an_install_or_a_rollback(self):
        # Between two commands a run leaves the most undone: the backend
        # stopped and nothing installed yet, the units masked.
        good = {BACKEND: "1.1.0", DIAL: "1.1.0", FIRMWARE: "0.2.21"}
        for prepare, end in ((lambda: self.stage("R1", good), "applied"), (self.failing_release, "rolled_back")):
            index = 0
            while True:
                index += 1
                machine = self.new_machine()
                prepare()
                seen = []

                def kill(argv):
                    seen.append(" ".join(argv))
                    if len(seen) == index:
                        machine.dying = Killed(seen[-1])
                        raise machine.dying

                machine.on_command = kill
                result = machine.run("idle")
                if not isinstance(result, Killed):
                    self.assertEqual(result, 0, machine.last_output())
                    break
                machine.on_command = lambda argv: None
                with self.subTest(end, index=index, at=seen[-1][:70], place=machine.place()):
                    self.assertEqual(self.restart("idle"), 0, machine.last_output())
                    self.assertSettled(end)
                    self.assertLessEqual(sum(self.counters(machine.last()).values()), 1)
            self.assertGreater(index, 40)

    def test_a_second_power_cut_during_the_recovery(self):
        for first in ("applying:install", "verifying:smoke", "rolling_back:install"):
            point = 0
            while True:
                point += 1
                machine = self.new_machine()
                if first.startswith("rolling_back"):
                    self.failing_release()
                else:
                    self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
                machine.cut_step = first
                self.assertIsInstance(machine.run("idle"), PowerCut)
                machine.reboot()
                machine.effects, machine.cut_at = 0, point
                codes = [machine.main("boot")]
                if not isinstance(codes[0], PowerCut):
                    machine.finish_boot()
                    codes.append(machine.main("run", "--trigger=boot"))
                    if not isinstance(codes[1], PowerCut):
                        self.assertEqual(codes, [0, 0], machine.last_output())
                        break
                with self.subTest(first=first, point=point, at=str(codes[-1])):
                    self.assertEqual(set(machine.boot()), {0}, machine.last_output())
                    self.assertSettled()
                    self.assertIn(machine.last()["state"], ("applied", "rolled_back"))
            self.assertGreater(point, 20)


KEPT, PACKED = "history.before-downgrade.sqlite", "history.before-downgrade.sqlite.xz"


class DatabaseTests(RecoveryTest):
    """Releases whose backend needs the shot database at another revision."""

    def new_machine(self):
        if self.machine is not None:
            self.machine.close()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.machine = Machine(self, Path(folder.name) / "root", self.slot)
        self.machine.install_image(**backend_at(BASE_REVISION))
        self.machine.shot_history(BASE_REVISION)
        return self.machine

    def stage_at(self, revision, release="R1", version="1.1.0", **changes):
        """Stage a release whose backend needs the database at `revision`."""
        changes = {BACKEND: version, **{f"meticulous-{name}": value for name, value in changes.items()}}
        return self.stage(release, changes, revision=revision, backend=backend_at(revision))

    def break_backend(self, *versions):
        """Backends that start, and convert the database, and never get ready."""
        self.machine.broken.update((BACKEND, version) for version in versions)

    def kept(self):
        """What is in the copy kept after a downgrade; None without one."""
        paths = self.machine.paths
        if paths.kept_copy.is_file():
            return self.machine.read_history(paths.kept_copy)
        if not paths.packed_copy.is_file():
            return None
        unpacked = self.machine.root / "unpacked.sqlite"
        unpacked.write_bytes(lzma.decompress(paths.packed_copy.read_bytes()))
        return self.machine.read_history(unpacked)

    def assertHistory(self, revision, data, files=("history.sqlite",)):
        """The running backend has its history, at its own revision, with every
        shot there was, and nothing else is left in the folder."""
        machine = self.machine
        self.assertTrue(machine.history_works, "the backend runs without a history")
        found, shots, kept = machine.read_history()
        self.assertEqual((found, kept), (revision, data))
        self.assertEqual(shots[0], "recorded before")
        self.assertEqual(machine.history_files(), sorted(files))

    # -- the gate ------------------------------------------------------------

    def test_a_release_on_an_older_or_a_newer_revision_is_taken(self):
        for revision, way in ((OLD_REVISION, "down"), (NEW_REVISION, "up")):
            with self.subTest(way):
                machine = self.new_machine()
                before = machine.read_history()
                mount = machine.bundle("R1", {BACKEND: "1.1.0"}, revision=revision, backend=backend_at(revision))
                self.assertEqual(machine.stage(mount, "manual", "--dry-run"), 0, machine.last_output())
                self.assertIn(f"the shot database goes {way} from {BASE_REVISION} to {revision}", machine.last_output())
                self.assertEqual(machine.stage(mount), 0, machine.last_output())
                self.assertEqual((machine.read_history(), machine.history_files()), (before, ["history.sqlite"]))

    def assertNotTaken(self, reason, code, detail=None, **options):
        machine = self.machine
        mount = machine.bundle("R1", {BACKEND: "1.1.0"}, **options)
        self.assertEqual(machine.stage(mount), code, machine.last_output())
        self.assertIn(f"REFUSED {reason}", machine.last_output())
        self.assertIsNone(machine.journal()["staged"])
        self.assertHistoryUntouched()
        return detail

    def assertHistoryUntouched(self):
        self.assertEqual(self.machine.read_history(), (BASE_REVISION, ["recorded before"], [OLD_REVISION, BASE_REVISION]))
        self.assertEqual(self.machine.history_files(), ["history.sqlite"])

    def test_a_revision_neither_backend_knows_is_refused(self):
        self.assertNotTaken("db_revision", 26, revision="000000000000", backend={
            "Meticulous-Db-Revision": "000000000000", "Meticulous-Db-Revisions": "ebb6a77afd0e 000000000000",
        })

    def test_a_downgrade_needs_an_installed_backend_that_can_convert(self):
        # Its package says so with the list of revisions. The one of the release does not count: it is the older.
        for spoil in (
            lambda fields: fields.pop("Meticulous-Db-Revisions"),
            lambda fields: fields.update({"Meticulous-Db-Revisions": f"{BASE_REVISION}"}),
            lambda fields: fields.update({"Meticulous-Db-Revisions": f"{OLD_REVISION}, {BASE_REVISION}"}),
            lambda fields: fields.update({"Meticulous-Db-Revisions": f"{BASE_REVISION} {OLD_REVISION} {BASE_REVISION}"}),
        ):
            spoil(self.new_machine().fields[BACKEND])
            self.assertNotTaken("db_revision", 26, revision=OLD_REVISION, backend=backend_at(OLD_REVISION))
        # A backend that is only half installed converts nothing.
        self.new_machine().dpkg[BACKEND] = ("iF ", "1.0.0")
        self.assertNotTaken("db_revision", 26, revision=OLD_REVISION, backend=backend_at(OLD_REVISION))

    def test_an_upgrade_needs_a_release_that_says_what_it_converts(self):
        self.assertNotTaken("db_revision", 26, revision=NEW_REVISION, backend={"Meticulous-Db-Revision": NEW_REVISION})

    def test_a_system_that_could_not_undo_it_does_not_take_it(self):
        # The copy of the tool in the root filesystem ends the transaction when the release's cannot.
        for revision in (OLD_REVISION, NEW_REVISION):
            self.new_machine().launcher_migrates = False
            self.assertNotTaken("db_revision", 26, revision=revision, backend=backend_at(revision))
            # It takes everything else as ever.
            self.assertEqual(self.machine.stage(self.machine.bundle("R2", {BACKEND: "1.1.0"})), 0)

    def test_the_copies_need_room(self):
        machine = self.machine
        with contextlib.closing(sqlite3.connect(machine.paths.history_db)) as connection, connection:
            connection.execute("CREATE TABLE filler (data)")
            connection.execute("INSERT INTO filler VALUES (zeroblob(8 << 20))")
        machine.free_user = tool.USER_HEADROOM + (16 << 20)
        mount = machine.bundle("R1", {BACKEND: "1.1.0"}, revision=OLD_REVISION, backend=backend_at(OLD_REVISION))
        self.assertEqual(machine.stage(mount), 24, machine.last_output())
        self.assertEqual(machine.stage(machine.bundle("R2", {BACKEND: "1.1.0"})), 0, "nothing is converted for this one")
        machine.free_user += 16 << 20
        self.assertEqual(machine.stage(mount), 0, machine.last_output())

    def test_what_a_power_cut_left_in_the_log_is_the_revision(self):
        # A conversion that is only in the write-ahead log, as a power cut leaves it.
        machine = self.machine
        path = machine.paths.history_db
        log = path.with_name(path.name + "-wal")
        connection = sqlite3.connect(path, isolation_level=None)
        connection.execute("PRAGMA wal_autocheckpoint=0").fetchall()
        connection.execute("UPDATE alembic_version SET version_num = ?", (OLD_REVISION,))
        files = {file: file.read_bytes() for file in (path, log)}
        connection.close()
        for file, data in files.items():
            file.write_bytes(data)
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as stale:
            self.assertEqual(stale.execute("SELECT version_num FROM alembic_version").fetchone(), (BASE_REVISION,))
        real, seen = sqlite3.connect, []

        def connect(database, **options):
            seen.append(database)
            if database.endswith("?mode=ro"):
                raise sqlite3.OperationalError("unable to open database file")
            return real(database, **options)

        for file, data in files.items():
            file.write_bytes(data)
        with mock.patch.object(sqlite3, "connect", connect):
            self.assertEqual(tool.db_revision(machine.paths), OLD_REVISION)
            # Without anything in it, the file can be read as it is.
            self.assertFalse(log.exists())
            self.assertEqual(tool.db_revision(machine.paths), OLD_REVISION)
        self.assertEqual([uri.partition("?")[2] for uri in seen],
                         ["mode=ro", "mode=rw", "mode=ro", "mode=ro&immutable=1"])

    # -- down ----------------------------------------------------------------

    def test_the_outgoing_backend_takes_the_database_down(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        backend = str(machine.paths.backend_binary)
        order = [
            self.position("systemctl", "mask"), self.position("systemctl", "stop", BACKEND_UNIT),
            self.position(backend, "migrate-db", OLD_REVISION), self.position("dpkg", "--force-confold"),
            self.position("systemctl", "start", BACKEND_UNIT),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(machine.commands(backend)), 1)
        self.assertEqual(machine.last()["db"], {
            "current": BASE_REVISION, "target": OLD_REVISION, "migration": "down", "moved": True,
        })
        self.assertIn("applying:migrate", machine.seen_steps)
        self.assertHistory(OLD_REVISION, [OLD_REVISION], [PACKED, "history.sqlite"])

    def test_the_copy_of_before_a_downgrade_is_kept_packed(self):
        machine = self.machine
        with contextlib.closing(sqlite3.connect(machine.paths.history_db)) as connection, connection:
            connection.executemany("INSERT INTO shot VALUES (?)", [(f"Espresso number {n}",) for n in range(5000)])
        size = machine.paths.history_db.stat().st_size
        self.stage_at(OLD_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        revision, shots, data = self.kept()
        # It has what the older revision has no place for, and is the database of right before.
        self.assertEqual((revision, data), (BASE_REVISION, [OLD_REVISION, BASE_REVISION]))
        self.assertEqual((shots[0], len(shots)), ("recorded before", 5001))
        self.assertLess(machine.paths.packed_copy.stat().st_size, size / 4)
        self.assertEqual(stat.S_IMODE(machine.paths.packed_copy.stat().st_mode), 0o600)
        self.assertEqual(machine.history_files(), [PACKED, "history.sqlite"])
        self.assertIn("is kept, packed from", machine.last_output())

    def test_the_apps_do_not_wait_for_the_packing(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        ran = []

        def pack(paths):
            ran.append([machine.units[unit]["active"] and not machine.masked(unit) for unit in APP_UNITS])
            self.assertIsNone(machine.journal()["active"])

        with mock.patch.object(tool, "pack_copy", pack):
            self.assertEqual(machine.run(), 0, machine.last_output())
            self.assertEqual(ran, [[True] * 3])
            self.assertEqual(machine.run(), 0, machine.last_output())
            self.assertEqual(len(ran), 2, "the next run packs what is not packed")

    def test_a_copy_that_cannot_be_packed_stays_and_is_packed_later(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        with mock.patch.object(lzma, "open", side_effect=MemoryError()):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertIn("stays unpacked", machine.last_output())
        self.assertEqual(machine.history_files(), [KEPT, "history.sqlite"])
        before = self.kept()
        # A packed file that is not the same is not trusted either.
        with mock.patch.object(tool, "sha256_file", lambda path: "0" * 64):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertEqual(machine.history_files(), [KEPT, "history.sqlite"])
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertEqual((machine.history_files(), self.kept()), ([PACKED, "history.sqlite"], before))

    def test_the_next_release_lets_go_of_the_kept_copy(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        # One that fails does not.
        self.stage("R2", {DIAL: "1.2.0", BACKEND: "1.1.0"}, payload=[DIAL], revision=OLD_REVISION,
                   backend=backend_at(OLD_REVISION))
        machine.broken.add((DIAL, "1.2.0"))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", "R1")
        self.assertEqual(self.kept()[0], BASE_REVISION)
        self.stage("R3", {DIAL: "1.3.0", BACKEND: "1.1.0"}, payload=[DIAL], revision=OLD_REVISION,
                   backend=backend_at(OLD_REVISION))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R3")
        self.assertHistory(OLD_REVISION, [OLD_REVISION])

    def test_another_downgrade_replaces_the_kept_copy(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        oldest = REVISIONS[0]
        self.stage("R2", {BACKEND: "1.0.5"}, revision=oldest, backend=backend_at(oldest))
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertHistory(oldest, [], [PACKED, "history.sqlite"])
        self.assertEqual(self.kept()[0::2], (OLD_REVISION, [OLD_REVISION]))

    def test_a_downgrade_that_fails_gets_the_copy_back(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        self.break_backend("1.1.0")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        # What the older revision had no place for is there again, and no conversion was needed.
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])
        self.assertEqual(len(machine.commands(str(machine.paths.backend_binary))), 1)
        self.assertEqual(machine.read_history()[1], ["recorded before", "recorded later"])
        self.assertFalse(machine.last()["db"]["moved"])
        self.assertNotIn("database", machine.last()["rollback"])

    def test_a_copy_that_cannot_be_put_back_is_kept(self):
        machine = self.machine
        self.stage_at(OLD_REVISION)
        self.break_backend("1.1.0")
        with mock.patch.object(tool, "restore_database", side_effect=tool.DbError("it is in use")):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        # The backend of before converts it up again by itself.
        self.assertHistory(BASE_REVISION, [OLD_REVISION], [PACKED, "history.sqlite"])
        self.assertEqual(self.kept()[0::2], (BASE_REVISION, [OLD_REVISION, BASE_REVISION]))

    def test_a_database_that_cannot_be_converted_is_a_refusal(self):
        def in_use(machine):
            machine.migrate_fails = lambda revision: True

        def no_copy(machine):
            patcher = mock.patch.object(tool, "copy_database", side_effect=tool.DbError("the disk is full"))
            patcher.start()
            self.addCleanup(patcher.stop)

        for spoil in (in_use, no_copy):
            with self.subTest(spoil.__name__):
                machine = self.new_machine()
                tx_id = self.stage_at(OLD_REVISION)
                spoil(machine)
                self.assertEqual(machine.run(), 0, machine.last_output())
                self.assertSettled("refused", PLATFORM)
                tx = machine.last()
                self.assertEqual((tx["id"], tx["error"]["reason"], tx["error"]["detail"]),
                                 (tx_id, "db_revision", "db_conversion"))
                self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
                self.assertEqual(machine.journal()["bad"], {})
                self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])

    def test_a_database_somebody_has_open_is_neither_copied_over_nor_lost(self):
        machine = self.machine
        paths = machine.paths
        saved = paths.history_db.with_name("saved.sqlite")
        tool.copy_database(paths, saved)
        convert(paths.history_db, OLD_REVISION)
        holder = sqlite3.connect(paths.history_db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN")
        holder.execute("SELECT * FROM shot").fetchall()
        with mock.patch.object(tool, "DB_TIMEOUT", 0.05), self.assertRaises(tool.DbError):
            tool.restore_database(paths, saved)
        self.assertEqual(machine.read_history()[0], OLD_REVISION)
        holder.close()
        tool.restore_database(paths, saved)
        self.assertEqual(machine.read_history(), (BASE_REVISION, ["recorded before"], [OLD_REVISION, BASE_REVISION]))
        with contextlib.closing(sqlite3.connect(paths.history_db)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone(), ("wal",))

    def test_a_damaged_database_is_not_taken_for_a_copy(self):
        machine = self.machine
        paths = machine.paths
        with contextlib.closing(sqlite3.connect(paths.history_db)) as connection, connection:
            connection.executemany("INSERT INTO shot VALUES (?)", [("x" * 200,) for _ in range(2000)])
        data = bytearray(paths.history_db.read_bytes())
        data[-40960:-36864] = b"\xff" * 4096
        paths.history_db.write_bytes(data)
        with self.assertRaises(tool.DbError):
            tool.copy_database(paths, paths.kept_copy)
        self.assertFalse(paths.kept_copy.exists())

    # -- up ------------------------------------------------------------------

    def test_a_newer_backend_takes_the_database_up_when_it_starts(self):
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.commands(str(machine.paths.backend_binary)), [])
        self.assertHistory(NEW_REVISION, [OLD_REVISION, BASE_REVISION])
        self.assertEqual(machine.read_history()[1], ["recorded before", "recorded later"])

    def test_an_upgrade_that_fails_keeps_the_shots_made_since(self):
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.break_backend("1.1.0")
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertEqual(machine.commands(str(machine.paths.backend_binary)),
                         [[str(machine.paths.backend_binary), "migrate-db", BASE_REVISION]])
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])
        self.assertEqual(machine.read_history()[1], ["recorded before", "recorded later", "recorded later"])

    def test_an_upgrade_that_cannot_be_converted_back_gets_the_copy_back(self):
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.break_backend("1.1.0")
        machine.migrate_fails = lambda revision: True
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])
        self.assertEqual(machine.read_history()[1], ["recorded before", "recorded later"])

    def test_an_upgrade_whose_backend_does_not_convert_is_taken_back(self):
        # The backend only logs it and runs on without a history.
        machine = self.machine
        self.stage_at(NEW_REVISION)
        machine.converts = False
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        error = machine.last()["error"]
        self.assertEqual((error["reason"], error["detail"]), ("db_revision", "db_not_converted"))
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])

    def test_a_database_that_lagged_behind_before_is_no_fault_of_the_release(self):
        machine = self.machine
        convert(machine.paths.history_db, OLD_REVISION)
        machine.converts = False
        self.stage_at(NEW_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", "R1")

    def test_without_a_database_there_is_nothing_to_convert(self):
        machine = self.machine
        shutil.rmtree(machine.paths.history_db.parent)
        for revision, release, version in ((NEW_REVISION, "R1", "1.1.0"), (OLD_REVISION, "R2", "1.0.5")):
            self.stage_at(revision, release, version)
            self.assertEqual(machine.run(), 0, machine.last_output())
            self.assertSettled("applied", release)
        self.assertFalse(machine.paths.history_db.parent.exists())

    def test_a_factory_reset_meanwhile_is_not_undone(self):
        # The database is gone when the release is taken back: the copy does not bring it back.
        machine = self.machine
        self.stage_at(OLD_REVISION)
        machine.cut_step = "verifying:smoke"
        self.assertIsInstance(machine.run(), PowerCut)
        shutil.rmtree(machine.paths.history_db.parent)
        self.break_backend("1.1.0")
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertFalse(machine.paths.history_db.parent.exists())

    # -- further back ----------------------------------------------------------

    def test_the_images_release_is_a_second_way_back_over_a_revision(self):
        # R1 runs on a newer revision than the image. R2 fails, and so does putting R1 back.
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        with contextlib.closing(sqlite3.connect(machine.paths.history_db)) as connection, connection:
            connection.execute(f"INSERT INTO of_{NEW_REVISION} VALUES ('only here')")
        self.stage_at(NEW_REVISION, "R2", "1.2.0", watcher="1.2.0")
        self.assertEqual(machine.journal()["staged"]["rollback"], None)
        machine.dpkg_fails = lambda fields: (fields["Package"], fields["Version"]) in ((WATCHER, "1.2.0"), (WATCHER, "1.0.0")) \
            and machine.place().startswith(("applying", "rolling_back")) and machine.dpkg[BACKEND][1] != "1.0.0"
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        tx = machine.last()
        self.assertEqual((tx["rollback"]["target"], tx["rollback"]["tried"]), ("base", ["from"]))
        # A downgrade, so the copy of before is kept after it.
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION], [PACKED, "history.sqlite"])
        self.assertEqual(self.kept()[0::2], (NEW_REVISION, [OLD_REVISION, BASE_REVISION, NEW_REVISION]))

    def test_back_to_the_images_release_by_hand(self):
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertEqual(machine.main("restore", "--base"), 0, machine.last_output())
        self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("applied", PLATFORM)
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION], [PACKED, "history.sqlite"])
        self.assertEqual(self.kept()[0], NEW_REVISION)

    def test_a_way_back_without_the_database_is_still_a_way_back(self):
        machine = self.machine
        self.stage_at(NEW_REVISION)
        self.break_backend("1.1.0")
        machine.migrate_fails = lambda revision: True
        with mock.patch.object(tool, "restore_database", side_effect=tool.DbError("no")):
            self.assertEqual(machine.run(), 0, machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertEqual(machine.last()["rollback"]["database"], "failed")
        self.assertFalse(machine.history_works)
        self.assertEqual(machine.read_history()[0], NEW_REVISION, "nothing in it is lost")

    # -- interruptions -------------------------------------------------------

    def test_a_backend_that_ran_in_between_costs_nothing(self):
        # The run dies between the conversion and dpkg, and the units' failsafe starts the old
        # backend: it takes the database up again, without what the older revision had dropped.
        machine = self.machine
        self.stage_at(OLD_REVISION)
        machine.kill_on(lambda argv: argv[:2] == ["dpkg", "--force-confold"])
        self.assertIsInstance(machine.run(), Killed)
        machine.on_command = lambda argv: None
        self.assertEqual((machine.place(), machine.read_history()[0]), ("applying:install", OLD_REVISION))
        self.assertEqual(self.restart(), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertHistory(OLD_REVISION, [OLD_REVISION], [PACKED, "history.sqlite"])
        self.assertEqual(machine.read_history()[1], ["recorded before"] + ["recorded later"] * 2)
        self.assertEqual(self.kept()[0::2], (BASE_REVISION, [OLD_REVISION, BASE_REVISION]))

    def test_a_lost_journal_does_not_lose_the_copy(self):
        def lose_the_journal_at(place):
            machine = self.new_machine()
            self.stage_at(OLD_REVISION)
            machine.cut_step = place
            self.assertIsInstance(machine.run(), PowerCut)
            self.assertEqual(machine.read_history()[0], OLD_REVISION)
            for path in machine.tree.glob("journal.json*"):
                path.write_text("{")
            return machine

        # The release is in, and is taken back with the copy its transaction had.
        machine = lose_the_journal_at("verifying:smoke")
        self.assertEqual(machine.boot(), [0, 0], machine.last_output())
        self.assertSettled("rolled_back", PLATFORM)
        self.assertHistory(BASE_REVISION, [OLD_REVISION, BASE_REVISION])
        # Before dpkg there is nothing to take back, and the old backend converts the database again.
        machine = lose_the_journal_at("applying:install")
        self.assertEqual(machine.boot(), [0], machine.last_output())
        self.assertEqual(machine.run("timer"), 0, machine.last_output())
        self.assertSettled(None, PLATFORM)
        self.assertHistory(BASE_REVISION, [OLD_REVISION], [PACKED, "history.sqlite"])
        self.assertEqual(self.kept()[0::2], (BASE_REVISION, [OLD_REVISION, BASE_REVISION]))

    def test_the_other_slots_copies_are_not_touched(self):
        machine = self.machine
        files = [f"history.update-{slot}-1-0123456789ab.sqlite{end}" for slot in "AB" for end in ("", ".tmp")]
        for name in files:
            machine.paths.history_db.with_name(name).write_bytes(b"a copy")
        machine.use_slot()
        self.assertEqual(machine.run(), 0, machine.last_output())
        # A whole one of this slot that no transaction names is kept, as it may be all there is.
        self.assertEqual(machine.history_files(), [PACKED, "history.sqlite", *files[2:]])
        self.assertEqual(lzma.decompress(machine.paths.packed_copy.read_bytes()), b"a copy")

    CASES = {
        "a downgrade": (OLD_REVISION, False, "applied"),
        "an upgrade": (NEW_REVISION, False, "applied"),
        "a downgrade that fails": (OLD_REVISION, True, "rolled_back"),
        "an upgrade that fails": (NEW_REVISION, True, "rolled_back"),
    }

    def prepare_case(self, revision, fails):
        self.stage_at(revision, dial="1.1.0")
        if fails:
            self.break_backend("1.1.0")

    def assertCaseEnded(self, revision, *states):
        """However it was interrupted: one whole release, its backend on a
        database it can use, and nothing of before lost."""
        machine = self.machine
        if machine.paths.kept_copy.is_file():
            self.assertEqual(machine.run("timer"), 0, machine.last_output())  # the next one packs it
        self.assertSettled()
        state = machine.last()["state"]
        self.assertIn(state, states, machine.last().get("error"))
        found, shots, data = machine.read_history()
        self.assertTrue(machine.history_works)
        self.assertEqual((found, shots[0]), (revision if state == "applied" else BASE_REVISION, "recorded before"))
        # Everything is in the database, or in the copy that is kept. After an interruption there
        # may be one that was not needed.
        kept, everything = self.kept(), [OLD_REVISION, BASE_REVISION]
        if data != everything:
            self.assertIsNotNone(kept, "what the database lost is nowhere")
        if kept is not None:
            self.assertEqual((kept[0], kept[1][0], kept[2]), (BASE_REVISION, "recorded before", everything))
        self.assertEqual(machine.history_files(), ([PACKED] if kept else []) + ["history.sqlite"])

    def sweep_cases(self, interrupt, recover, names=tuple(CASES)):
        for name in names:
            revision, fails, state = self.CASES[name]
            point = 0
            while True:
                point += 1
                machine = self.new_machine()
                self.prepare_case(revision, fails)
                machine.effects = 0
                interrupt(machine, point)
                result = machine.run("idle")
                if not isinstance(result, (PowerCut, Killed)):
                    self.assertEqual(result, 0, machine.last_output())
                    self.assertCaseEnded(revision, state)
                    break
                with self.subTest(name, point=point, at=str(result), place=machine.place()):
                    machine.on_command = lambda argv: None
                    codes = recover(machine)
                    self.assertEqual(set(codes), {0}, machine.last_output())
                    self.assertCaseEnded(revision, state)
                    self.assertLessEqual(sum(self.counters(machine.last()).values()), 1)
            self.assertGreater(point, 60)

    def test_a_power_cut_at_any_point(self):
        self.sweep_cases(lambda machine, point: setattr(machine, "cut_at", point), lambda machine: machine.boot())

    def test_a_run_killed_at_any_point(self):
        self.sweep_cases(
            lambda machine, point: setattr(machine, "die_at", point), lambda machine: [self.restart("idle")],
            ("a downgrade", "a downgrade that fails"),
        )

    def test_a_run_killed_at_any_command(self):
        def interrupt(machine, point):
            seen = []

            def kill(argv):
                seen.append(argv)
                if len(seen) == point:
                    machine.dying = Killed(" ".join(argv)[:80])
                    raise machine.dying

            machine.on_command = kill

        self.sweep_cases(interrupt, lambda machine: [self.restart("idle")])

    def test_a_power_cut_at_any_point_of_an_install_the_boot_begins(self):
        for name in ("a downgrade", "a downgrade that fails"):
            revision, fails, state = self.CASES[name]
            point = 0
            while True:
                point += 1
                machine = self.new_machine()
                self.prepare_case(revision, fails)
                machine.reboot()
                machine.effects, machine.cut_at = 0, point
                codes = [machine.main("boot")]
                if not isinstance(codes[0], PowerCut):
                    machine.finish_boot()
                    machine.tick(2.0)
                    codes.append(machine.main("run", "--trigger=boot"))
                    if not isinstance(codes[1], PowerCut):
                        self.assertEqual(codes, [0, 0], machine.last_output())
                        self.assertCaseEnded(revision, state)
                        break
                with self.subTest(name, point=point, at=str(codes[-1]), place=machine.place()):
                    self.assertEqual(set(machine.boot()), {0}, machine.last_output())
                    self.assertCaseEnded(revision, state)
            self.assertGreater(point, 60)

    def test_a_second_power_cut_during_the_recovery(self):
        # An install that is interrupted twice is taken back.
        for first, name in (("applying:migrate", "a downgrade"), ("rolling_back:migrate", "a downgrade that fails"),
                            ("rolling_back:migrate", "an upgrade that fails")):
            revision, fails, _state = self.CASES[name]
            states = ("rolled_back",) if fails else ("applied", "rolled_back")
            point = 0
            while True:
                point += 1
                machine = self.new_machine()
                self.prepare_case(revision, fails)
                machine.cut_step = first
                self.assertIsInstance(machine.run("idle"), PowerCut)
                machine.reboot()
                machine.effects, machine.cut_at = 0, point
                codes = [machine.main("boot")]
                if not isinstance(codes[0], PowerCut):
                    machine.finish_boot()
                    codes.append(machine.main("run", "--trigger=boot"))
                    if not isinstance(codes[1], PowerCut):
                        self.assertEqual(codes, [0, 0], machine.last_output())
                        self.assertCaseEnded(revision, *states)
                        break
                with self.subTest(name, first=first, point=point, at=str(codes[-1])):
                    self.assertEqual(set(machine.boot()), {0}, machine.last_output())
                    self.assertCaseEnded(revision, *states)
            self.assertGreater(point, 20)


class ProcessTests(InstallerTest):
    """What only real processes show: the file as python3 -I runs it, and the
    copy of a release started, watched and stopped for real."""

    REPORTING = '''#!/usr/bin/python3 -I
import fcntl, json, os, sys
root = os.environ["METICULOUS_APP_UPDATE_ROOT"]
lock = os.path.join(root, "run/meticulous-app-update/apply.lock")
fd = int([part for part in sys.argv if part.startswith("--lock-fd=")][0].split("=")[1])
other = os.open(lock, os.O_RDWR)
try:
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    held = False
except OSError:
    held = True
report = {
    "argv": sys.argv[1:], "isolated": sys.flags.isolated, "pid": os.getpid(), "sid": os.getsid(0),
    "same_lock": os.fstat(fd).st_ino == os.stat(lock).st_ino, "held": held, "stdin": os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev,
}
with open(os.path.join(root, "report.json"), "w") as file:
    json.dump(report, file)
sys.exit(%d)
'''
    SLEEPING = '''#!/usr/bin/python3 -I
import os, signal, subprocess, sys, time
if %r:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
root = os.environ["METICULOUS_APP_UPDATE_ROOT"]
with open(os.path.join(root, "ready.tmp"), "w") as file:
    file.write(str(child.pid))
os.replace(os.path.join(root, "ready.tmp"), os.path.join(root, "ready"))
time.sleep(600)
'''

    def script(self, *argv):
        return subprocess.run(
            [sys.executable, "-I", str(TOOL), *argv], capture_output=True, text=True, timeout=120,
            env=dict(os.environ, PATH=str(self.no_commands())),
        )

    def no_commands(self):
        """A PATH without a single command: nothing of the host is run."""
        folder = self.machine.root / "no-commands"
        folder.mkdir(exist_ok=True)
        return folder

    def plant(self, tx_id, source):
        """Put another program in the place of the release's installer, as the
        one that was staged."""
        machine = self.machine
        installer = machine.tree / "tx" / tx_id / "installer"
        installer.write_text(source)
        journal = machine.journal()
        journal["staged"]["installer"]["sha256"] = sha256(source.encode())
        (machine.tree / "journal.json").write_text(json.dumps(journal))

    @contextlib.contextmanager
    def real_processes(self, stale=600, wait_for=None):
        """The launcher starts and stops real processes, and watches them by a
        clock that really passes, a hundred times as fast."""
        machine = self.machine
        started = []
        log = machine.root / "processes.log"

        def nap(seconds):
            time.sleep(min(seconds, 0.05))
            machine.tick(seconds)

        def spawn(argv, pass_fds=()):
            process = REAL_SPAWN(argv, pass_fds)
            started.append(process)
            deadline = time.monotonic() + 20
            while wait_for is not None and not wait_for.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            return process

        def reap():
            for process in started:
                if process.poll() is None:
                    with contextlib.suppress(OSError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)

        self.addCleanup(reap)
        sys.stdout.flush()
        sys.stderr.flush()
        saved = os.dup(1), os.dup(2)
        with open(log, "ab") as file:  # what the processes print goes here, not into the test's output
            os.dup2(file.fileno(), 1)
            os.dup2(file.fileno(), 2)
        try:
            with mock.patch.object(tool, "spawn", spawn), mock.patch.object(tool, "kill_group", REAL_KILL_GROUP), \
                    mock.patch.object(tool, "PYTHON", sys.executable), mock.patch.object(tool, "sleep", nap), \
                    mock.patch.object(tool, "DELEGATE_STALE", {"run": stale, "boot": stale}), \
                    mock.patch.dict(os.environ, {"PATH": str(self.no_commands())}):
                yield started
        finally:
            for index, fd in enumerate(saved):
                os.dup2(fd, index + 1)
                os.close(fd)

    def gone(self, pid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            # Killed, and nobody has collected it: where no init adopts
            # orphans (a container) it stays in the process table.
            try:
                if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
            except (OSError, IndexError):
                pass
            time.sleep(0.05)
        return False

    def test_the_file_is_a_script_for_the_isolated_interpreter(self):
        self.assertEqual(TOOL.read_text().splitlines()[0], "#!/usr/bin/python3 -I")
        self.assertEqual(stat.S_IMODE(TOOL.stat().st_mode) & 0o111, 0o111)
        done = self.script("api")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(
            json.loads(done.stdout), {"installer_api": [1], "journal_schema": 1, "db_migration": True},
        )
        done = self.script("fly")
        self.assertEqual(done.returncode, 2)
        self.assertTrue(done.stdout.startswith("app-update: usage: "))
        self.assertEqual(self.script("--help").returncode, 0)

    def test_it_imports_nothing_but_the_standard_library(self):
        names = set()
        for node in ast.walk(ast.parse(TOOL.read_text())):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add(node.module.split(".")[0])
        self.assertIn("json", names)
        self.assertEqual(names - set(sys.stdlib_module_names), set())

    def test_status_and_attributes_as_real_processes(self):
        machine = self.machine
        tx_id = self.stage()
        done = self.script("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        status = json.loads(done.stdout)
        self.assertEqual(len(done.stdout.splitlines()), 1)
        self.assertEqual((status["slot"], status["state"], status["transaction"]["id"], status["capable"]),
                         ("A", "staged", tx_id, True))
        # No dpkg to ask on this PATH: then nobody can say that the release is installed.
        self.assertFalse(status["release_match"])
        done = self.script("attributes")
        self.assertEqual(done.returncode, 0, done.stderr)
        attributes = json.loads(done.stdout)
        self.assertEqual((attributes["app_update_state"], attributes["app_dial_version"]), ("staged", "missing"))

    def test_a_real_copy_of_the_tool_defers_as_the_launcher_would(self):
        machine = self.machine
        tx_id = self.stage()
        machine.paths.usb_updating.write_text("")
        machine.paths.status.unlink()
        with self.real_processes() as started:
            self.assertEqual(machine.run("manual"), 0, machine.last_output())
        self.assertEqual([process.poll() for process in started], [0])
        self.assertIn("stays staged: usb_update", (machine.root / "processes.log").read_text())
        self.assertEqual((machine.journal()["staged"]["id"], machine.journal()["staged"]["attempts"]["delegate"]), (tx_id, 0))
        self.assertEqual(machine.status()["blocked"]["reason"], "usb_update")

    def test_a_real_copy_leaves_a_release_that_is_not_its_own_alone(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0"})
        mount = machine.bundle("R2", {BACKEND: "1.2.0"})
        installer = machine.tree / "tx" / first / "installer"
        with self.real_processes() as started:
            start = tool.spawn

            def spawn(argv, pass_fds=()):
                # Another bundle is staged when python3 has the file open
                # already: here the file is put back for it to open.
                copy = installer.read_bytes()
                self.assertEqual(machine.stage(mount, "hawkbit"), 0, machine.last_output())
                installer.parent.mkdir()
                installer.write_bytes(copy)
                return start(argv, pass_fds)

            with mock.patch.object(tool, "spawn", spawn):
                self.assertEqual(machine.run("manual"), 0, machine.last_output())
        self.assertEqual([process.poll() for process in started], [0])
        self.assertIn(f"({first}): left to its own", (machine.root / "processes.log").read_text())
        journal = machine.journal()
        self.assertEqual((journal["staged"]["to"]["release"], journal["history"][-1]["id"]), ("R2", first))
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])
        self.assertEqual(machine.run("manual"), 0, machine.last_output())
        self.assertSettled("applied", "R2")

    def test_the_copy_is_started_in_a_session_of_its_own_under_the_launchers_lock(self):
        machine = self.machine
        tx_id = self.stage()
        self.plant(tx_id, self.REPORTING % 0)
        with self.real_processes() as started:
            self.assertEqual(machine.run("idle"), 0, machine.last_output())
        report = json.loads((machine.root / "report.json").read_text())
        self.assertEqual(report["argv"][:3], ["run", "--delegated", "--trigger=idle"])
        self.assertRegex(report["argv"][3], r"^--lock-fd=\d+$")
        self.assertEqual(report["argv"][4], "--budget=4500")
        self.assertEqual(report["isolated"], 1)
        self.assertEqual((report["sid"], report["pid"]), (started[0].pid, started[0].pid))
        self.assertNotEqual(report["sid"], os.getsid(0))
        self.assertTrue(report["same_lock"], "the descriptor it was given is the lock")
        self.assertTrue(report["held"], "and the lock is held while it runs")
        self.assertTrue(report["stdin"])
        # It said that it handled what it found: the journal is the truth, and here nothing was done.
        self.assertEqual((machine.journal()["staged"]["id"], machine.journal()["staged"]["attempts"]["delegate"]), (tx_id, 0))

    def test_a_real_copy_that_fails_has_the_release_refused(self):
        machine = self.machine
        tx_id = self.stage()
        self.plant(tx_id, self.REPORTING % 3)
        with self.real_processes() as started:
            self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(started[0].poll(), 3)
        self.assertSettled("refused", PLATFORM)
        self.assertEqual((machine.last()["error"]["reason"], machine.last()["error"]["detail"]), ("installer_error", "exit"))

    def test_a_copy_that_cannot_be_executed_has_the_release_refused(self):
        machine = self.machine
        tx_id = self.stage()
        with self.real_processes() as started, mock.patch.object(tool, "PYTHON", str(machine.root / "no-python")):
            self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(started, [])
        self.assertSettled("refused", PLATFORM)
        self.assertEqual((machine.last()["id"], machine.last()["error"]["detail"]), (tx_id, "damaged"))

    def test_a_real_copy_that_hangs_is_terminated_with_everything_it_started(self):
        for stubborn, signum in ((False, signal.SIGTERM), (True, signal.SIGKILL)):
            with self.subTest(stubborn=stubborn):
                machine = self.new_machine()
                tx_id = self.stage()
                self.plant(tx_id, self.SLEEPING % stubborn)
                ready = machine.root / "ready"
                with self.real_processes(stale=60, wait_for=ready) as started:
                    self.assertEqual(machine.run("idle"), 0, machine.last_output())
                self.assertEqual(started[0].poll(), -signum)
                # The whole group got the signal, not only the process the launcher knows.
                self.assertTrue(self.gone(int(ready.read_text())))
                self.assertSettled("refused", PLATFORM)
                self.assertEqual((machine.last()["id"], machine.last()["error"]["detail"]), (tx_id, "stalled"))


class RunTests(RecoveryTest):
    """What a run meets besides a release to install."""

    def test_a_run_with_nothing_to_do_changes_nothing(self):
        machine = self.machine
        self.install("R1", {WEB_UI: "1.1.0"})
        before = (machine.tree / "journal.json").read_bytes()
        spawned = len(machine.spawned)
        for trigger in ("idle", "boot", "manual"):
            self.assertEqual(machine.run(trigger), 0, machine.last_output())
        self.assertEqual(machine.main("boot"), 0)
        self.assertEqual((machine.tree / "journal.json").read_bytes(), before)
        self.assertEqual((machine.events, len(machine.spawned)), ([], spawned))
        self.assertEqual(machine.commands("systemctl", "start", "--no-block", ATTRIBUTES_UNIT), [])
        self.assertEqual(machine.status()["state"], "applied")

    def test_an_unknown_trigger_counts_as_manual(self):
        machine = self.machine
        self.stage()
        self.assertEqual(machine.run("whatever"), 0, machine.last_output())
        self.assertSettled("applied", "R1")
        self.assertEqual(machine.last()["trigger"], "manual")
        self.assertIn("--trigger=manual", machine.spawned[-1])

    def test_a_transaction_that_ended_and_was_not_filed_is_filed(self):
        machine = self.machine
        tx_id = self.stage()
        journal = machine.journal()
        journal["active"], journal["staged"] = journal["staged"], None
        journal["active"].update(state="refused", step=None)
        (machine.tree / "journal.json").write_text(json.dumps(journal))
        self.assertEqual(machine.run(), 0, machine.last_output())
        journal = machine.journal()
        self.assertEqual((journal["active"], journal["history"][-1]["id"], journal["history"][-1]["state"]),
                         (None, tx_id, "refused"))
        self.assertEqual(machine.spawned, [])
        self.assertEqual(machine.run(), 0)
        self.assertEqual(list((machine.tree / "tx").glob("*")), [])
        self.assertEqual(machine.commands("dpkg", "--force-confold"), [])

    def test_a_release_delivered_during_an_install_waits_its_turn(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        mount = machine.bundle("R2", {BACKEND: "1.2.0", DIAL: "1.2.0"})
        delivered = []

        def deliver(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not delivered:
                delivered.append(None)
                delivered[0] = machine.stage(mount, "hawkbit")  # RAUC runs the handler while dpkg is at work

        machine.on_command = deliver
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(delivered, [0])
        self.assertSettled("applied", "R1")
        journal = machine.journal()
        self.assertEqual((journal["history"][-1]["id"], journal["staged"]["to"]["release"]), (first, "R2"))
        self.assertEqual(machine.status()["state"], "staged")
        self.assertEqual(machine.events, ["applying", "staged", "verifying", "committing", "applied"])
        # The commit of the first took nothing the second needs.
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertSettled("applied", "R2")
        self.assertEqual((machine.last()["from"]["release"], machine.last()["rollback"]["release"]), ("R1", "R1"))

    def test_a_release_delivered_at_any_command_of_an_install_waits_its_turn(self):
        index, firsts = 0, set()
        while True:
            index += 1
            machine = self.new_machine()
            first = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
            mount = machine.bundle("R2", {BACKEND: "1.2.0", WATCHER: "1.2.0"})
            seen, delivered = [], []

            def deliver(argv):
                if machine.depth != 1:
                    return  # a command of the handler itself
                seen.append(" ".join(argv))
                if len(seen) == index:
                    delivered.append(machine.stage(mount, "hawkbit"))

            machine.on_command = deliver
            result = machine.run("idle")
            if not delivered:
                break
            with self.subTest(index=index, at=seen[index - 1][:60]):
                self.assertEqual(result, 0, machine.last_output())
                journal = machine.journal()
                self.assertIsNone(journal["active"], machine.place())
                ended = {tx["id"]: tx["state"] for tx in journal["history"]}
                self.assertIn(ended.get(first), ("applied", "superseded"), ended)
                firsts.add(ended[first])
                # The handler runs in this very process here: at a command run
                # with the journal locked it cannot get in, and gives up.
                self.assertIn(delivered[0], (0, 31))
                if delivered[0] == 0:
                    self.assertEqual(journal["staged"]["to"]["release"], "R2")
                    self.assertEqual(machine.run("timer"), 0, machine.last_output())
                self.assertSettled("applied", "R2" if delivered[0] == 0 else "R1")
        self.assertGreater(index, 20)
        self.assertEqual(firsts, {"applied", "superseded"})

    def test_the_release_being_installed_delivered_again_changes_nothing(self):
        machine = self.machine
        first = self.stage("R1", {BACKEND: "1.1.0", DIAL: "1.1.0"})
        mount = machine.root / "bundles" / "1-R1"
        delivered = []

        def deliver(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not delivered:
                delivered.append(None)
                delivered[0] = machine.stage(mount, "hawkbit")

        machine.on_command = deliver
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(delivered, [0])
        self.assertEqual(json.loads(machine.paths.last_stage.read_text())["reason"], "already_staged")
        self.assertSettled("applied", "R1")
        self.assertEqual((machine.last()["id"], machine.journal()["staged"]), (first, None))

    def test_two_runs_never_work_at_the_same_time(self):
        machine = self.machine
        self.stage()
        second = []

        def another(argv):
            if argv[:2] == ["dpkg", "--force-confold"] and not second:
                second.append(None)
                started = machine.mono
                second[0] = (machine.run("idle", "--no-wait"), machine.run("timer"), machine.mono - started)

        machine.on_command = another
        machine.mono = 5000.0
        self.assertEqual(machine.run("idle"), 0, machine.last_output())
        self.assertEqual(second[0][:2], (75, 0))
        self.assertGreaterEqual(second[0][2], 120)
        self.assertSettled("applied", "R1")
        self.assertEqual(len(machine.commands("dpkg", "--force-confold")), 1)
        self.assertEqual(len(machine.spawned), 1)
        # The night's run that gave up left its restart to this one; the install had just restarted both.
        self.assertFalse(machine.paths.nightly_pending.exists())
        self.assertEqual(machine.commands("systemctl", "start", RESTART_UNIT), [])
        self.assertIn("no nightly restart", machine.last_output())

if __name__ == "__main__":
    unittest.main()
