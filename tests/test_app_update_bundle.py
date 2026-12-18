"""make-app-bundle.sh and the workflow that signs its bundle, without rauc or a key.

The script is run on a copy of itself in a small tree, with packages made up
here. The lock comes from generate-app-lock.py app-release and the installer
is scripts/meticulous-app-update; a checkout that does not have one of them yet
gets a stand-in that follows the same rules, so the script is tested either
way. The workflow's request and its checks on run ids are shell inside the
workflow file; they are cut out of it and run as the runner would run them.
"""

import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
MAKE_BUNDLE = REPO_ROOT / "make-app-bundle.sh"
GENERATOR = REPO_ROOT / "generate-app-lock.py"
INSTALLER = REPO_ROOT / "scripts" / "meticulous-app-update"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-app-bundle.yml"
HANDLER_WORKFLOW = WORKFLOW.parent / "build-test-handler-bundle.yml"
FETCH_DEBS = REPO_ROOT / "bench" / "fetch-debs.sh"

APPS = (
    "meticulous-backend",
    "meticulous-dial",
    "meticulous-watcher",
    "meticulous-web-ui",
    "meticulous-plotter-ui",
    "meticulous-crash-reporter",
    "meticulous-firmware",
)
ARCHITECTURES = {"meticulous-backend": "arm64", "meticulous-dial": "arm64", "meticulous-crash-reporter": "arm64"}
PLATFORM = "2026M1601-nightly"
RELEASE = "2026M1603-nightly"
BASE_DB_REVISION = "c4d2e9f1a7b3"

# A command that runs text as shell: "source", "." or "eval" where a command
# starts. A dot or the word inside a message or a path is not one.
SOURCING = re.compile(r"(^|[;&|(]|\b(then|do|else)\b)\s*(source|eval|\.)\s", flags=re.MULTILINE)

STUB_INSTALLER = '#!/usr/bin/python3 -I\nprint("app-update: stand-in installer")\n'

# What generate-app-lock.py app-release does, on top of the lock code that is
# already in the checkout.
STUB_GENERATOR = '''\
import argparse
import importlib.machinery
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

loader = importlib.machinery.SourceFileLoader("app_lock", {generator!r})
spec = importlib.util.spec_from_loader("app_lock", loader)
app_lock = importlib.util.module_from_spec(spec)
loader.exec_module(app_lock)


def db_revision(deb):
    fields = app_lock.CONTROL_FIELDS
    app_lock.CONTROL_FIELDS = ("Meticulous-Db-Revision",)
    try:
        read = app_lock.control_with_dpkg if shutil.which("dpkg-deb") else app_lock.control_without_dpkg
        return read(deb).get("Meticulous-Db-Revision") or None
    finally:
        app_lock.CONTROL_FIELDS = fields


parser = argparse.ArgumentParser()
command = parser.add_subparsers(dest="command", required=True).add_parser("app-release")
command.add_argument("--base-lock", type=Path, required=True)
command.add_argument("--release", required=True)
command.add_argument("--output", type=Path, required=True)
command.add_argument("--deb", type=Path, action="append", default=[])
command.add_argument("--db-revision")
args = parser.parse_args()

lock = json.loads(args.base_lock.read_text(encoding="utf-8"))
apps = lock.get("apps") or {{}}
if lock.get("schema") != 2 or not all((apps.get(app) or {{}}).get("packaged") for app in app_lock.APPS):
    sys.exit(f"{{args.base_lock}}: not a schema 2 lock with every app packaged")
if args.db_revision is not None and not re.fullmatch("[0-9a-f]{{12}}", args.db_revision):
    sys.exit(f"--db-revision: {{args.db_revision}} is not 12 hex digits")
given = set()
for deb in args.deb:
    try:
        entry = app_lock.deb_entry(deb)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"{{deb}}: {{error}}")
    package = entry["package"]
    if package not in app_lock.APPS:
        sys.exit(f"{{deb}}: {{package}} is not one of the apps")
    if package in given:
        sys.exit(f"{{deb}}: {{package}} was given twice")
    given.add(package)
    if package == "meticulous-backend":
        entry["db_revision"] = db_revision(deb)
        if entry["db_revision"] is None and args.db_revision is None:
            sys.exit(f"{{deb}}: the package states no database revision and --db-revision was not given")
    apps[package] = entry
if args.db_revision is not None:
    apps["meticulous-backend"]["db_revision"] = args.db_revision
lock["release"] = {{"version": args.release, "kind": "app"}}
args.output.write_text(json.dumps(lock, indent=2) + "\\n", encoding="utf-8")
'''


def run(*command, **options):
    return subprocess.run([str(part) for part in command], text=True, capture_output=True, **options)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fake_deb(path: Path, package: str, version: str, db_revision: str = "") -> Path:
    """A minimal .deb, written without dpkg."""

    def tar_gz(files: dict) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    control = (
        f"Package: {package}\nVersion: {version}\nArchitecture: {ARCHITECTURES.get(package, 'all')}\n"
        "Maintainer: Test <test@example.com>\nDescription: test\n"
    )
    if db_revision:
        control += f"Meticulous-Db-Revision: {db_revision}\n"
    members = {
        "debian-binary": b"2.0\n",
        "control.tar.gz": tar_gz({"./control": control.encode()}),
        "data.tar.gz": tar_gz({}),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as deb:
        deb.write(b"!<arch>\n")
        for name, content in members.items():
            deb.write(f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(content):<10}`\n".encode())
            deb.write(content + b"\n" * (len(content) % 2))
    return path


def lock_entry(deb: Path, package: str, version: str) -> dict:
    return {
        "package": package,
        "packaged": True,
        "installed": True,
        "version": version,
        "architecture": ARCHITECTURES.get(package, "all"),
        "sha256": sha256(deb),
        "size": deb.stat().st_size,
        "filename": deb.name,
    }


def canonical(package: str, version: str) -> str:
    return f"{package}_{version}_{ARCHITECTURES.get(package, 'all')}.deb"


class BundleTestCase(unittest.TestCase):
    """A tree with the script, and the lock and packages of a platform image."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        self.tree = self.folder / "tree"
        (self.tree / "scripts").mkdir(parents=True)
        shutil.copy(MAKE_BUNDLE, self.tree / "make-app-bundle.sh")
        if '"app-release"' in GENERATOR.read_text():
            shutil.copy(GENERATOR, self.tree / "generate-app-lock.py")
        else:
            (self.tree / "generate-app-lock.py").write_text(STUB_GENERATOR.format(generator=str(GENERATOR)))
        self.installer = self.tree / "scripts" / "meticulous-app-update"
        if INSTALLER.is_file():
            shutil.copy(INSTALLER, self.installer)
        else:
            self.installer.write_text(STUB_INSTALLER)
        # Not executable here, so the mode in the bundle is the script's doing.
        self.installer.chmod(0o644)

        self.base_debs = {}
        entries = {}
        for package in APPS:
            revision = BASE_DB_REVISION if package == "meticulous-backend" else ""
            deb = fake_deb(self.folder / "base" / canonical(package, "1.0.0"), package, "1.0.0", revision)
            self.base_debs[package] = deb
            entries[package] = lock_entry(deb, package, "1.0.0")
        entries["meticulous-backend"]["db_revision"] = BASE_DB_REVISION
        self.base_lock = self.write_base_lock(
            {
                "schema": 2,
                "release": {"version": PLATFORM, "kind": "platform"},
                "image": {"version": PLATFORM, "channel": "nightly"},
                "apps": entries,
            }
        )
        self.content = self.folder / "content"

    def write_base_lock(self, lock: dict) -> Path:
        path = self.folder / "base" / "app-lock.json"
        path.write_text(json.dumps(lock, indent=2) + "\n")
        return path

    def base(self) -> dict:
        return json.loads(self.base_lock.read_text())

    def new_deb(self, package: str, version: str, name: str = "", db_revision: str = "") -> Path:
        if package == "meticulous-backend" and not db_revision:
            db_revision = BASE_DB_REVISION
        return fake_deb(self.folder / "new" / (name or canonical(package, version)), package, version, db_revision)

    def make(self, *arguments, **options) -> subprocess.CompletedProcess:
        return run("bash", self.tree / "make-app-bundle.sh", *arguments, **options)

    def make_content(self, *arguments, release: str = RELEASE) -> Path:
        done = self.make(
            "--release", release, "--base-lock", self.base_lock, *arguments, "--content-only", self.content
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.content

    def files(self, content: Path) -> list:
        return sorted(str(path.relative_to(content)) for path in content.rglob("*") if path.is_file())


class BundleContentTests(BundleTestCase):
    def test_manifest_names_the_installer_as_handler_and_no_slot_image(self):
        content = self.make_content("--deb", self.new_deb("meticulous-backend", "1.1.0"))
        self.assertEqual(
            (content / "manifest.raucm").read_text(),
            "[update]\n"
            "compatible=rauc-meticulous-update\n"
            f"version={RELEASE}\n"
            f"description=Meticulous app release {RELEASE} for platform {PLATFORM}\n"
            "\n"
            "[bundle]\n"
            "format=verity\n"
            "\n"
            "[handler]\n"
            "filename=installer\n"
            "args=stage\n",
        )

    def test_manifest_matches_the_handler_test_bundles_where_they_agree(self):
        # The bench proved that a machine takes a bundle made like this.
        content = self.make_content()
        made = (content / "manifest.raucm").read_text()
        model = (REPO_ROOT / "make-test-handler-bundle.sh").read_text()
        for line in ("compatible=rauc-meticulous-update", "format=verity"):
            self.assertIn(f"\n{line}\n", made)
            self.assertIn(f"\n{line}\n", model)

    def test_bundle_holds_the_installer_the_lock_and_the_payload_and_nothing_else(self):
        content = self.make_content(
            "--deb", self.new_deb("meticulous-backend", "1.1.0"), "--deb", self.new_deb("meticulous-firmware", "0.3.0")
        )
        self.assertEqual(
            self.files(content),
            [
                "app-lock.json",
                "installer",
                "manifest.raucm",
                "meticulous-backend_1.1.0_arm64.deb",
                "meticulous-firmware_0.3.0_all.deb",
            ],
        )

    def test_installer_is_the_checkouts_file_byte_for_byte_and_executable(self):
        content = self.make_content()
        installer = content / "installer"
        self.assertEqual(installer.read_bytes(), self.installer.read_bytes())
        self.assertEqual(stat.S_IMODE(installer.stat().st_mode), 0o755)
        self.assertEqual(installer.read_bytes().split(b"\n")[0], b"#!/usr/bin/python3 -I")

    def test_lock_is_the_platforms_with_the_pins_of_the_payload(self):
        backend = self.new_deb("meticulous-backend", "1.1.0", db_revision="0a1b2c3d4e5f")
        dial = self.new_deb("meticulous-dial", "2.0.0")
        lock = json.loads((self.make_content("--deb", backend, "--deb", dial) / "app-lock.json").read_text())
        base = self.base()

        self.assertEqual(lock["schema"], 2)
        self.assertEqual(lock["release"], {"version": RELEASE, "kind": "app"})
        self.assertEqual(lock["image"], base["image"])
        self.assertEqual(tuple(lock["apps"]), APPS)
        for package, deb, version in (("meticulous-backend", backend, "1.1.0"), ("meticulous-dial", dial, "2.0.0")):
            entry = lock["apps"][package]
            self.assertEqual(
                (entry["version"], entry["architecture"], entry["sha256"], entry["size"]),
                (version, "arm64", sha256(deb), deb.stat().st_size),
            )
            self.assertTrue(entry["packaged"] and entry["installed"])
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "0a1b2c3d4e5f")
        for package in APPS[2:]:
            self.assertEqual(lock["apps"][package], base["apps"][package])

    def test_payload_is_stored_under_the_names_its_pins_give_it(self):
        # The Dial build names its package meticulous-dial.deb.
        dial = self.new_deb("meticulous-dial", "2.0.0", name="meticulous-dial.deb")
        watcher = self.new_deb("meticulous-watcher", "1.4.0+g0a1b2c3d", name="some folder/watcher build.deb")
        content = self.make_content("--deb", dial, "--deb", watcher)

        stored = {path.name: path for path in content.glob("*.deb")}
        self.assertEqual(
            sorted(stored), ["meticulous-dial_2.0.0_arm64.deb", "meticulous-watcher_1.4.0+g0a1b2c3d_all.deb"]
        )
        self.assertEqual(stored["meticulous-dial_2.0.0_arm64.deb"].read_bytes(), dial.read_bytes())
        self.assertEqual(stored["meticulous-watcher_1.4.0+g0a1b2c3d_all.deb"].read_bytes(), watcher.read_bytes())
        lock = json.loads((content / "app-lock.json").read_text())
        for name, path in stored.items():
            entry = lock["apps"][name.split("_")[0]]
            self.assertEqual((entry["sha256"], entry["size"]), (sha256(path), path.stat().st_size))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_release_without_a_payload_keeps_every_pin_of_the_platform(self):
        content = self.make_content()
        self.assertEqual(self.files(content), ["app-lock.json", "installer", "manifest.raucm"])
        # RAUC refuses a bundle whose content has a folder.
        self.assertEqual([path for path in content.iterdir() if path.is_dir()], [])
        lock = json.loads((content / "app-lock.json").read_text())
        self.assertEqual(lock["apps"], self.base()["apps"])
        self.assertEqual(lock["release"], {"version": RELEASE, "kind": "app"})

    def test_package_the_platform_already_has_may_be_in_the_payload(self):
        content = self.make_content("--deb", self.base_debs["meticulous-web-ui"])
        self.assertEqual(
            (content / "meticulous-web-ui_1.0.0_all.deb").read_bytes(),
            self.base_debs["meticulous-web-ui"].read_bytes(),
        )
        self.assertEqual(json.loads((content / "app-lock.json").read_text())["apps"], self.base()["apps"])

    def test_database_revision_can_be_given_by_hand(self):
        with self.subTest("with a backend package"):
            backend = self.new_deb("meticulous-backend", "1.1.0")
            content = self.make_content("--deb", backend, "--db-revision", "000000000000")
            lock = json.loads((content / "app-lock.json").read_text())
            self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "000000000000")
        with self.subTest("without one"):
            content = self.make_content("--db-revision", "0123456789ab")
            lock = json.loads((content / "app-lock.json").read_text())
            self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "0123456789ab")
        with self.subTest("empty: the one the platform states"):
            content = self.make_content("--db-revision", "")
            lock = json.loads((content / "app-lock.json").read_text())
            self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], BASE_DB_REVISION)

    def test_relative_paths_are_the_callers_not_the_scripts(self):
        self.new_deb("meticulous-plotter-ui", "1.2.0")
        done = self.make(
            "--release", RELEASE, "--base-lock", "base/app-lock.json",
            "--deb", "new/meticulous-plotter-ui_1.2.0_all.deb", "--content-only", "content",
            cwd=self.folder,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue((self.content / "meticulous-plotter-ui_1.2.0_all.deb").is_file())
        self.assertFalse((self.tree / "content").exists())

    def test_earlier_output_is_replaced(self):
        self.make_content("--deb", self.new_deb("meticulous-dial", "2.0.0"))
        content = self.make_content("--deb", self.new_deb("meticulous-dial", "2.1.0"))
        self.assertEqual([path.name for path in content.glob("*.deb")], ["meticulous-dial_2.1.0_arm64.deb"])

    def test_release_refused_at_its_payload_keeps_the_earlier_output(self):
        content = self.make_content("--deb", self.new_deb("meticulous-dial", "2.0.0"))
        before = {name: (content / name).read_bytes() for name in self.files(content)}
        # The lock takes this version, a file name cannot.
        unnameable = fake_deb(self.folder / "new" / "dial.deb", "meticulous-dial", "2/0")
        done = self.make(
            "--release", RELEASE, "--base-lock", self.base_lock, "--deb", unnameable, "--content-only", content
        )
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual({name: (content / name).read_bytes() for name in self.files(content)}, before)

    def test_folder_that_holds_something_else_is_not_replaced(self):
        self.content.mkdir()
        (self.content / "notes.txt").write_text("keep me\n")
        done = self.make("--release", RELEASE, "--base-lock", self.base_lock, "--content-only", self.content)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.files(self.content), ["notes.txt"])

    def test_release_may_use_every_character_a_version_has(self):
        content = self.make_content(release="1.2.3-rc.1+g0a1b2c3d_x")
        self.assertIn("\nversion=1.2.3-rc.1+g0a1b2c3d_x\n", (content / "manifest.raucm").read_text())


class BundleRefusalTests(BundleTestCase):
    def refused(self, *arguments) -> str:
        done = self.make(*arguments, "--content-only", self.content)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(self.content.exists(), "a refused release left a bundle folder")
        return done.stdout + done.stderr

    def test_release_is_required_and_checked(self):
        self.refused("--base-lock", self.base_lock)
        for release in ("", "1.0 beta", "a/b", "../x", "1.0;id", "1.0\n[handler]", "$(id)", "nightly~1"):
            with self.subTest(release=release):
                self.refused("--release", release, "--base-lock", self.base_lock)

    def test_release_cannot_make_the_bundle_look_like_a_full_image(self):
        # "emmc_1" has no _emmc_ itself, the file name it gives has.
        for release in ("2026_emmc_1", "emmc_1"):
            with self.subTest(release=release):
                self.assertIn("_emmc_", self.refused("--release", release, "--base-lock", self.base_lock))

    def test_arguments_are_checked(self):
        cases = {
            "no base lock": ["--release", RELEASE],
            "lock file missing": ["--release", RELEASE, "--base-lock", self.folder / "none.json"],
            "package file missing": [
                "--release", RELEASE, "--base-lock", self.base_lock, "--deb", self.folder / "none.deb",
            ],
            "unknown option": ["--release", RELEASE, "--base-lock", self.base_lock, "--upload"],
            "option without value": ["--base-lock", self.base_lock, "--release"],
        }
        for case, arguments in cases.items():
            with self.subTest(case):
                self.refused(*arguments)

    def test_empty_value_is_not_the_folder_the_script_is_called_from(self):
        work = self.folder / "work"
        work.mkdir()
        done = self.make("--release", RELEASE, "--base-lock", self.base_lock, "--content-only", "", cwd=work)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(list(work.iterdir()), [])
        for option in ("--release", "--base-lock", "--deb", "--cert", "--key", "--out"):
            with self.subTest(option=option):
                rest = [] if option == "--base-lock" else ["--base-lock", self.base_lock]
                self.assertIn(f"{option} needs a value", self.refused("--release", RELEASE, *rest, option, ""))

    def test_payload_the_lock_cannot_take_is_refused(self):
        other = fake_deb(self.folder / "new" / "rauc_1.12_all.deb", "rauc", "1.12")
        not_a_package = self.folder / "new" / "meticulous-dial_9_arm64.deb"
        not_a_package.write_text("not a package\n")
        without_revision = fake_deb(
            self.folder / "new" / "meticulous-backend_1.2.0_arm64.deb", "meticulous-backend", "1.2.0"
        )
        cases = {
            "not one of the apps": ["--deb", other],
            "not a package": ["--deb", not_a_package],
            "the same app twice": [
                "--deb", self.new_deb("meticulous-dial", "2.0.0"), "--deb", self.new_deb("meticulous-dial", "2.1.0"),
            ],
            "the same file twice": ["--deb", self.base_debs["meticulous-dial"], "--deb", self.base_debs["meticulous-dial"]],
            "version that cannot be in a file name": [
                "--deb", fake_deb(self.folder / "new" / "dial.deb", "meticulous-dial", "2/0"),
            ],
            "backend without a database revision": ["--deb", without_revision],
            "revision that is not 12 hex digits": ["--db-revision", "c4d2e9f1a7b"],
            "revision in capitals": ["--db-revision", "C4D2E9F1A7B3"],
        }
        for case, arguments in cases.items():
            with self.subTest(case):
                self.refused("--release", RELEASE, "--base-lock", self.base_lock, *arguments)

    def test_lock_of_an_image_that_cannot_take_app_bundles_is_refused(self):
        legacy = self.base()
        legacy["schema"] = 1
        del legacy["release"]
        unpackaged = self.base()
        unpackaged["apps"]["meticulous-web-ui"].update(packaged=False, version=None, sha256=None, size=None)
        no_platform = self.base()
        no_platform["image"]["version"] = None
        for case, lock in (("schema 1", legacy), ("an app without a package", unpackaged), ("no version", no_platform)):
            with self.subTest(case):
                self.write_base_lock(lock)
                self.refused("--release", RELEASE, "--base-lock", self.base_lock)

    def test_bundle_is_not_made_without_a_runnable_installer(self):
        with self.subTest("wrong interpreter line"):
            self.installer.write_text("#!/usr/bin/env python3\nprint()\n")
            self.assertIn("#!/usr/bin/python3 -I", self.refused("--release", RELEASE, "--base-lock", self.base_lock))
        with self.subTest("missing"):
            self.installer.unlink()
            self.refused("--release", RELEASE, "--base-lock", self.base_lock)


FAKE_RAUC = """\
#!{python}
import os, sys
from pathlib import Path

arguments = sys.argv[1:]
content, bundle = Path(arguments[-2]), Path(arguments[-1])
if bundle.exists():
    sys.exit("rauc: bundle output file already exists")
files = sorted(str(path.relative_to(content)) for path in content.rglob("*") if path.is_file())
Path(os.environ["RAUC_CALLS"]).write_text("\\n".join(arguments) + "\\n")
bundle.write_text("\\n".join(files) + "\\n")
"""


class BundleSigningTests(BundleTestCase):
    """The step after the content, with a stand-in for rauc that records its call."""

    def setUp(self):
        super().setUp()
        tools = self.folder / "tools"
        tools.mkdir()
        (tools / "rauc").write_text(FAKE_RAUC.format(python=sys.executable))
        (tools / "rauc").chmod(0o755)
        self.calls = self.folder / "rauc-calls.txt"
        self.environment = {
            **os.environ,
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "RAUC_CALLS": str(self.calls),
        }
        self.cert = self.folder / "cert.pem"
        self.key = self.folder / "key.pem"
        self.cert.write_text("certificate\n")
        self.key.write_text("key\n")
        self.out = self.folder / "out"

    def sign(self, *arguments, **options) -> subprocess.CompletedProcess:
        return self.make(
            "--release", RELEASE, "--base-lock", self.base_lock, *arguments, env=self.environment, **options
        )

    def test_bundle_is_signed_against_the_certificate_the_machines_trust(self):
        dial = self.new_deb("meticulous-dial", "2.0.0")
        done = self.sign("--deb", dial, "--cert", self.cert, "--key", self.key, "--out", self.out)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        bundle = self.out / f"rauc_meticulous_app_{RELEASE}.raucb"
        calls = self.calls.read_text().splitlines()
        self.assertEqual(
            calls[:7],
            ["--cert", str(self.cert), "--key", str(self.key), "--keyring", "rauc-config/beta.rsa4096.cert.pem", "bundle"],
        )
        self.assertEqual(calls[8:], [str(bundle)])
        self.assertEqual(
            bundle.read_text().splitlines(),
            ["app-lock.json", "installer", "manifest.raucm", "meticulous-dial_2.0.0_arm64.deb"],
        )
        # The folder that was signed is not left behind.
        self.assertFalse(Path(calls[7]).exists())
        self.assertIn(f"version={RELEASE}", done.stdout)

    def test_keyring_is_the_one_the_image_build_uses(self):
        self.assertTrue((REPO_ROOT / "rauc-config" / "beta.rsa4096.cert.pem").is_file())
        self.assertIn('--keyring "$KEYRING" bundle', MAKE_BUNDLE.read_text())

    def test_bundle_of_an_earlier_build_is_replaced(self):
        self.out.mkdir()
        bundle = self.out / f"rauc_meticulous_app_{RELEASE}.raucb"
        bundle.write_text("an earlier bundle\n")
        done = self.sign("--cert", self.cert, "--key", self.key, "--out", self.out)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(bundle.read_text().splitlines(), ["app-lock.json", "installer", "manifest.raucm"])

    def test_bundle_lands_in_the_callers_folder_by_default(self):
        work = self.folder / "work"
        work.mkdir()
        done = self.sign("--cert", self.cert, "--key", self.key, cwd=work)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([path.name for path in work.iterdir()], [f"rauc_meticulous_app_{RELEASE}.raucb"])

    def test_bundle_name_is_not_a_full_images(self):
        self.assertFalse(fnmatch.fnmatch(f"rauc_meticulous_app_{RELEASE}.raucb", "*_emmc_*"))

    def test_nothing_is_signed_without_certificate_and_key(self):
        cases = {
            "neither": [],
            "no key": ["--cert", self.cert],
            "no certificate": ["--key", self.key],
            "certificate file missing": ["--cert", self.folder / "none.pem", "--key", self.key],
            "key file missing": ["--cert", self.cert, "--key", self.folder / "none.pem"],
        }
        for case, arguments in cases.items():
            with self.subTest(case):
                done = self.sign(*arguments, "--out", self.out)
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse(self.calls.exists())
                self.assertFalse(self.out.exists())

    def test_refused_release_is_not_signed(self):
        other = fake_deb(self.folder / "new" / "rauc_1.12_all.deb", "rauc", "1.12")
        done = self.sign("--deb", other, "--cert", self.cert, "--key", self.key, "--out", self.out)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(self.calls.exists())


class ScriptTests(unittest.TestCase):
    def test_script_parses_and_is_executable(self):
        done = run("bash", "-n", MAKE_BUNDLE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(os.access(MAKE_BUNDLE, os.X_OK))

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not installed")
    def test_script_passes_shellcheck(self):
        done = run("shellcheck", "-S", "warning", MAKE_BUNDLE)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_script_does_not_need_the_build_configuration(self):
        # config.sh insists on bash 5; this runs on a Mac and in the tests.
        code = [line for line in MAKE_BUNDLE.read_text().splitlines() if not line.lstrip().startswith("#")]
        self.assertFalse([line for line in code if SOURCING.search(line)])
        self.assertNotIn("config.sh", "\n".join(code))

    def test_script_uploads_nothing(self):
        code = "\n".join(
            line for line in MAKE_BUNDLE.read_text().splitlines() if not line.lstrip().startswith("#")
        ).lower()
        for word in ("hawkbit", "curl", "upload", "aws ", "scp "):
            self.assertNotIn(word, code)


def step_script(name: str) -> str:
    """The shell of one step of the workflow, as the runner hands it to bash."""
    step = WORKFLOW.read_text().split(f"      - name: {name}\n", 1)[1].split("\n      - name: ", 1)[0]
    lines = []
    for line in step.split("        run: |\n", 1)[1].splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines) + "\n"


def step_names() -> list:
    return re.findall(r"^      - name: (.+)$", WORKFLOW.read_text(), flags=re.MULTILINE)


class RequestTests(unittest.TestCase):
    """The step that reads what to build, from the inputs or from the request file."""

    FULL = (
        "# what the bench wants\n"
        "release=2026M1603-nightly\n"
        "base-lock-run-id=46991636906\n"
        "\n"
        "debs-run-id=46991636999\n"
        "apps=backend dial crash-reporter\n"
        "db-revision=c4d2e9f1a7b3\n"
    )

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "bench").mkdir()
        self.script = step_script("Read the request")

    def read(self, request=None, event="push", **inputs):
        """(exit status, outputs, log) of the step."""
        if request is not None:
            (self.folder / "bench" / "app-bundle.request").write_bytes(request.encode())
        output = self.folder / "output.txt"
        output.write_text("")
        environment = {
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_NAME": event,
            "GITHUB_OUTPUT": str(output),
            **{f"INPUT_{key.upper()}": value for key, value in inputs.items()},
        }
        for name in ("INPUT_RELEASE", "INPUT_BASE_LOCK_RUN_ID", "INPUT_DEBS_RUN_ID", "INPUT_APPS", "INPUT_DB_REVISION"):
            environment.setdefault(name, "")
        done = run("bash", "-e", "-c", self.script, env=environment, cwd=self.folder)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return done.returncode, outputs, done.stdout + done.stderr

    def assert_refused(self, request=None, **options):
        status, outputs, log = self.read(request, **options)
        self.assertNotEqual(status, 0, log)
        self.assertEqual(outputs, {})
        self.assertIn("::error::", log)
        # Only what this test put there: nothing in the request ran.
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["bench", "output.txt"])
        return log

    def test_request_file_gives_every_value(self):
        status, outputs, log = self.read(self.FULL)
        self.assertEqual(status, 0, log)
        self.assertEqual(
            outputs,
            {
                "release": "2026M1603-nightly",
                "base-lock-run-id": "46991636906",
                "debs-run-id": "46991636999",
                "apps": "backend dial crash-reporter",
                "db-revision": "c4d2e9f1a7b3",
            },
        )

    def test_request_without_a_payload_needs_no_second_run(self):
        for request in ("release=r1\nbase-lock-run-id=12\n", "release=r1\nbase-lock-run-id=12\napps=\ndebs-run-id=\ndb-revision="):
            with self.subTest(request=request):
                status, outputs, log = self.read(request)
                self.assertEqual(status, 0, log)
                self.assertEqual(
                    outputs,
                    {"release": "r1", "base-lock-run-id": "12", "debs-run-id": "", "apps": "", "db-revision": ""},
                )

    def test_list_of_apps_is_passed_on_with_single_spaces(self):
        status, outputs, log = self.read("release=r1\nbase-lock-run-id=12\ndebs-run-id=13\napps=  web   plotter firmware watcher \n")
        self.assertEqual(status, 0, log)
        self.assertEqual(outputs["apps"], "web plotter firmware watcher")

    def test_inputs_are_used_on_dispatch_and_the_file_is_not(self):
        status, outputs, log = self.read(
            "release=from-the-file\nbase-lock-run-id=1\n",
            event="workflow_dispatch",
            release="2026M1604-nightly", base_lock_run_id="21", debs_run_id="22", apps="firmware", db_revision="",
        )
        self.assertEqual(status, 0, log)
        self.assertEqual(
            outputs,
            {
                "release": "2026M1604-nightly",
                "base-lock-run-id": "21",
                "debs-run-id": "22",
                "apps": "firmware",
                "db-revision": "",
            },
        )

    def test_inputs_pass_the_same_checks_as_the_file(self):
        good = {"release": "r1", "base_lock_run_id": "21", "debs_run_id": "22", "apps": "dial", "db_revision": ""}
        for name, value in (
            ("release", "r1; touch pwned"),
            ("release", ""),
            ("base_lock_run_id", "21 22"),
            ("base_lock_run_id", ""),
            ("debs_run_id", ""),
            ("debs_run_id", "latest"),
            ("apps", "dial *"),
            ("apps", "dial rauc"),
            ("apps", "dial dial"),
            ("db_revision", "c4d2"),
        ):
            with self.subTest(name=name, value=value):
                self.assert_refused(event="workflow_dispatch", **{**good, name: value})

    def test_file_is_required_on_the_bench_branch(self):
        self.assertIn("bench/app-bundle.request", self.assert_refused())

    def test_line_that_is_not_a_known_key_with_a_plain_value_stops_the_job(self):
        good = "release=r1\nbase-lock-run-id=12\n"
        for line in (
            "rauc-run-id=12",
            "RELEASE=r2",
            "export apps=dial",
            " apps=dial",
            "apps = dial",
            "apps",
            "apps=dial # the Dial only",
            "apps=$(touch pwned)",
            "apps=`touch pwned`",
            "apps=dial; touch pwned",
            "apps=dial && touch pwned",
            "apps=\"dial\"",
            "apps='dial'",
            "db-revision=${HOME}",
            "release=r1 > pwned",
            "release=r1|touch pwned",
            "release=r\\1",
            "touch pwned",
            "::set-output name=release::x",
            "apps=dial\r",
        ):
            with self.subTest(line=line):
                # A bad release line stands in for the good one, so that it is
                # refused for what it is and not as a second release.
                rest = "base-lock-run-id=12\n" if line.startswith("release=") else good
                log = self.assert_refused(rest + line + "\n")
                self.assertNotIn("pwned", log)
                self.assertNotIn("set-output", log)

    def test_key_may_be_set_once(self):
        self.assertIn("release again", self.assert_refused("release=r1\nbase-lock-run-id=12\nrelease=r2\n"))

    def test_values_are_checked(self):
        cases = {
            "no release": "base-lock-run-id=12\n",
            "empty release": "release=\nbase-lock-run-id=12\n",
            "release with a space": "release=r1 r2\nbase-lock-run-id=12\n",
            "no lock run": "release=r1\n",
            "lock run that is not a number": "release=r1\nbase-lock-run-id=12a\n",
            "two lock runs": "release=r1\nbase-lock-run-id=12 13\n",
            "apps without their run": "release=r1\nbase-lock-run-id=12\napps=dial\n",
            "package run that is not a number": "release=r1\nbase-lock-run-id=12\ndebs-run-id=1.5\n",
            "unknown app": "release=r1\nbase-lock-run-id=12\ndebs-run-id=13\napps=dial rauc\n",
            "package name instead of artifact name": "release=r1\nbase-lock-run-id=12\ndebs-run-id=13\napps=meticulous-dial\n",
            "app twice": "release=r1\nbase-lock-run-id=12\ndebs-run-id=13\napps=dial web dial\n",
            "apps in capitals": "release=r1\nbase-lock-run-id=12\ndebs-run-id=13\napps=Dial\n",
            "short revision": "release=r1\nbase-lock-run-id=12\ndb-revision=c4d2e9f1a7b\n",
            "long revision": "release=r1\nbase-lock-run-id=12\ndb-revision=c4d2e9f1a7b3c\n",
            "revision that is not hex": "release=r1\nbase-lock-run-id=12\ndb-revision=g4d2e9f1a7b3\n",
        }
        for case, request in cases.items():
            with self.subTest(case):
                self.assert_refused(request)

    def test_last_line_counts_without_a_newline(self):
        status, outputs, log = self.read("release=r1\nbase-lock-run-id=12")
        self.assertEqual(status, 0, log)
        self.assertEqual(outputs["base-lock-run-id"], "12")
        self.assert_refused("release=r1\nbase-lock-run-id=12\napps=$(touch pwned)")

    def test_file_is_matched_against_a_pattern_and_never_run(self):
        self.assertIn("line_pattern='^(release|base-lock-run-id|debs-run-id|apps|db-revision)=([A-Za-z0-9._+ -]*)$'", self.script)
        self.assertIsNone(SOURCING.search(self.script))
        self.assertTrue(SOURCING.search('if true; then . "$request"; fi'))
        self.assertTrue(SOURCING.search('  source bench/app-bundle.request'))
        self.assertTrue(SOURCING.search('[ -f "$request" ] && eval "$(cat "$request")"'))
        # Read as a file of lines and nothing else.
        self.assertEqual(re.findall(r".*\$request.*", self.script)[-1].strip(), 'done <"$request"')

    def test_apps_are_the_artifact_names_the_bench_downloads(self):
        artifacts = re.search(r'^readonly ARTIFACTS="(.+)"$', FETCH_DEBS.read_text(), flags=re.MULTILINE).group(1)
        self.assertIn(artifacts.replace(" ", " | ") + ") ;;", self.script)
        self.assertEqual(len(artifacts.split()), len(APPS))


FAKE_GH = """\
#!/bin/sh
# gh api repos/<repository>/actions/runs/<id> --jq <filter>
echo "$2" >>"$GH_CALLS"
echo "$4" >"$GH_FILTER"
case " $TRUSTED_RUNS " in
*" ${2##*/} "*) echo true ;;
*) echo false ;;
esac
"""


class RunCheckTests(unittest.TestCase):
    """The step that decides whose lock and packages may be signed."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "gh").write_text(FAKE_GH)
        (self.folder / "gh").chmod(0o755)
        self.script = step_script("Check where the lock and the packages come from")

    def check(self, base_lock_run, debs_run, trusted):
        calls = self.folder / "calls.txt"
        calls.write_text("")
        environment = {
            "PATH": f"{self.folder}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "MeticulousHome/meticulous-machine",
            "GH_CALLS": str(calls),
            "GH_FILTER": str(self.folder / "filter.txt"),
            "TRUSTED_RUNS": trusted,
            "BASE_LOCK_RUN_ID": base_lock_run,
            "DEBS_RUN_ID": debs_run,
        }
        done = run("bash", "-e", "-c", self.script, env=environment, cwd=self.folder)
        return done.returncode, calls.read_text().split(), done.stdout + done.stderr

    def test_predicate_names_the_four_branches_and_the_image_build(self):
        for condition in (
            "(.head_repository.id == .repository.id)",
            '(.head_branch == "nightly" or .head_branch == "beta" or .head_branch == "stable"'
            ' or .head_branch == "app-update-bench")',
            '.path == ".github/workflows/build-nightly-image.yml"',
            '(.event == "schedule" or .event == "workflow_dispatch")',
            '.conclusion == "success"',
        ):
            self.assertIn(condition, self.script)
        trusted = self.script.split("trusted='", 1)[1].split("'", 1)[0]
        self.assertEqual(re.findall(r'head_branch == "([^"]+)"', trusted), ["nightly", "beta", "stable", "app-update-bench"])
        self.assertTrue((WORKFLOW.parent / "build-nightly-image.yml").is_file())

    def test_predicate_is_the_handler_bundles_plus_the_bench_branch(self):
        ours = self.script.split("trusted='", 1)[1].split("'", 1)[0]
        theirs = step_script("Download rauc artifact").split("trusted='", 1)[1].split("'", 1)[0]
        handler = HANDLER_WORKFLOW.read_text().split("trusted='", 1)[1].split("'", 1)[0]
        normal = lambda text: " ".join(text.split())  # noqa: E731
        self.assertEqual(normal(ours).replace(' or .head_branch == "app-update-bench"', ""), normal(theirs))
        self.assertEqual(normal(theirs), normal(handler))

    def test_both_runs_are_asked_about_with_that_predicate(self):
        status, calls, log = self.check("101", "202", trusted="101 202")
        self.assertEqual(status, 0, log)
        self.assertEqual(
            calls,
            [
                "repos/MeticulousHome/meticulous-machine/actions/runs/101",
                "repos/MeticulousHome/meticulous-machine/actions/runs/202",
            ],
        )
        self.assertIn('.head_branch == "app-update-bench"', (self.folder / "filter.txt").read_text())

    def test_run_that_fails_the_predicate_stops_the_job(self):
        for case, trusted in (("lock run", "202"), ("package run", "101"), ("both", "")):
            with self.subTest(case):
                status, _, log = self.check("101", "202", trusted=trusted)
                self.assertNotEqual(status, 0)
                self.assertIn("::error::", log)

    def test_lock_run_is_checked_when_there_are_no_packages(self):
        status, calls, log = self.check("101", "", trusted="101")
        self.assertEqual(status, 0, log)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(self.check("101", "", trusted="")[0], 0)

    def test_answer_that_is_not_true_is_not_trusted(self):
        (self.folder / "gh").write_text("#!/bin/sh\necho 'gh: Not Found (HTTP 404)' >&2\nexit 1\n")
        status, _, log = self.check("101", "", trusted="101")
        self.assertNotEqual(status, 0)
        self.assertIn("::error::", log)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.steps = step_names()

    def code(self) -> str:
        return "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))

    def test_runs_on_dispatch_and_on_the_bench_branch_only(self):
        triggers = self.text.split("\npermissions:")[0].split("\non:\n")[1]
        self.assertIn("  workflow_dispatch:", triggers)
        self.assertIn("  push:\n    branches:\n      - bench/app-bundle\n", triggers)
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertEqual(
            re.findall(r"^      ([a-z-]+):$", triggers, flags=re.MULTILINE),
            ["release", "base-lock-run-id", "debs-run-id", "apps", "db-revision"],
        )

    def test_request_file_has_the_keys_of_the_inputs(self):
        pattern = re.search(r"line_pattern='\^\(([^)]+)\)=", step_script("Read the request")).group(1)
        self.assertEqual(pattern.split("|"), ["release", "base-lock-run-id", "debs-run-id", "apps", "db-revision"])

    def test_scripts_only_get_their_values_through_the_environment(self):
        # An expression inside a script is pasted into it before bash sees it.
        scripted = [name for name in self.steps if "        run: |\n" in self.text.split(f"- name: {name}\n")[1].split("- name: ")[0]]
        self.assertGreaterEqual(len(scripted), 7)
        for name in scripted:
            with self.subTest(step=name):
                script = step_script(name)
                self.assertNotIn("${{", script)
                done = run("bash", "-n", "-c", script)
                self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("        run: ${{", self.text)

    def test_later_steps_use_the_checked_values_not_the_inputs(self):
        after = self.text.split("- name: Check where the lock and the packages come from")[1]
        self.assertNotIn("inputs.", after)
        self.assertNotIn("app-bundle.request", after)
        for output in ("release", "base-lock-run-id", "debs-run-id", "apps", "db-revision"):
            self.assertIn(f"steps.request.outputs.{output} }}}}", self.text)

    def test_runs_are_checked_before_anything_is_downloaded(self):
        order = [
            "Read the request",
            "Check where the lock and the packages come from",
            "Download rauc artifact",
            "Install Ubuntu dependencies",
            "Download the platform lock and the packages",
            "Run app bundle tests",
            "Clone private repository",
            "Build app bundle",
            "Show the bundle",
            "Upload app bundle",
        ]
        self.assertEqual(self.steps, ["Checkout repository", *order])
        self.assertNotIn("gh run download", self.text.split("- name: Download rauc artifact")[0])

    def test_rauc_only_comes_from_an_image_build_of_a_release_branch(self):
        # The package is installed as root in the job that signs.
        download = step_script("Download rauc artifact")
        for condition in (
            "(.head_repository.id == .repository.id)",
            '(.head_branch == "nightly" or .head_branch == "beta" or .head_branch == "stable")',
            '.path == ".github/workflows/build-nightly-image.yml"',
            '(.event == "schedule" or .event == "workflow_dispatch")',
            '.conclusion == "success"',
        ):
            self.assertIn(condition, download)
        self.assertNotIn("app-update-bench", download)
        self.assertEqual(re.findall(r"run_id=(.+)", download), ['""', '"$candidate"'])
        self.assertIn('if is_trusted "$candidate"; then', download)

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

    def test_signing_key_is_fetched_last_and_rauc_version_is_asserted(self):
        self.assertEqual(self.steps.index("Clone private repository") + 1, self.steps.index("Build app bundle"))
        self.assertEqual(self.text.count("persist-credentials: false"), 2)
        self.assertIn("rauc --version | grep -q '1\\.12' ||", step_script("Install Ubuntu dependencies"))
        self.assertEqual(self.text.count("secrets."), 1)

    def test_packages_are_downloaded_from_the_checked_runs_and_not_built(self):
        download = step_script("Download the platform lock and the packages")
        self.assertIn('gh run download "$BASE_LOCK_RUN_ID" -R "$GITHUB_REPOSITORY" -n app-lock.json', download)
        self.assertIn('gh run download "$DEBS_RUN_ID" -R "$GITHUB_REPOSITORY" -n "$app"', download)
        self.assertEqual(self.text.count("gh run download"), 3)
        # The image build uploads its lock under this name.
        self.assertIn("name: app-lock.json", (WORKFLOW.parent / "build-image-channel.yml").read_text())
        code = self.code()
        for builder in ("build-all-components", "build-component", "package-app-deb", "docker", "cargo", "make-rootfs"):
            self.assertNotIn(builder, code)

    def test_summary_lists_the_sha256_of_every_package_and_of_the_bundle(self):
        download = step_script("Download the platform lock and the packages")
        self.assertIn('sha256sum "$deb"', download)
        self.assertIn('done <app-bundle-input/debs.list\n} >>"$GITHUB_STEP_SUMMARY"', download)
        show = step_script("Show the bundle")
        self.assertIn('sha256sum "$bundle" | cut', show)
        self.assertIn('>>"$GITHUB_STEP_SUMMARY"', show)

    def test_every_downloaded_package_and_nothing_else_is_given_to_the_script(self):
        build = step_script("Build app bundle")
        self.assertIn('arguments+=(--deb "$deb")\ndone <app-bundle-input/debs.list', build)
        self.assertIn('--base-lock app-bundle-input/base/app-lock.json', build)
        self.assertIn('./make-app-bundle.sh "${arguments[@]}" --cert ', build)
        self.assertIn('echo "$found" >>app-bundle-input/debs.list', step_script("Download the platform lock and the packages"))

    def test_bundle_is_kept_as_an_artifact_and_goes_nowhere_else(self):
        self.assertIn("uses: actions/upload-artifact@v4", self.text)
        self.assertIn("path: rauc_meticulous_app_*.raucb", self.text)
        code = self.code().lower()
        for word in ("hawkbit", "curl", "aws ", "s3", "scp ", "gh release", "contents: write"):
            self.assertNotIn(word, code)
        self.assertIn("permissions:\n  contents: read\n", self.text)

    def test_tests_run_before_the_key_is_there(self):
        tests = step_script("Run app bundle tests")
        self.assertIn("bash -n make-app-bundle.sh", tests)
        self.assertIn("python3 -m unittest -v tests/test_app_update_bundle.py", tests)
        self.assertLess(self.steps.index("Run app bundle tests"), self.steps.index("Clone private repository"))


if __name__ == "__main__":
    unittest.main()
