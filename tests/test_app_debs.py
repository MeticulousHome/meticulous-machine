"""The apps without packaging of their own get a .deb, and the image a lockfile.

package-app-deb.sh versions and packages the web app, the plotter, the crash
reporter and the firmware; generate-app-lock.py records which .deb of each app
an image was built with, keeps those packages in the image and writes the
lockfile of an app release; check_image.py checks what the image got. The
tests that build a package need dpkg-deb and are skipped where it is missing
(macOS).
"""

import argparse
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_APP_DEB = REPO_ROOT / "package-app-deb.sh"
GENERATE_APP_LOCK = REPO_ROOT / "generate-app-lock.py"
CHECK_IMAGE = REPO_ROOT / "e2e" / "image" / "check_image.py"

NO_VERSION = 3
HAVE_DPKG_DEB = shutil.which("dpkg-deb") is not None


def load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def git(checkout: Path, *arguments: str) -> str:
    environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    done = subprocess.run(
        ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com", *arguments],
        cwd=checkout, env=environment, check=True, text=True, capture_output=True,
    )
    return done.stdout.strip()


def app_checkout(path: Path, manifest: str, version: str) -> str:
    """A checkout with one commit and the app's manifest; its commit."""
    path.mkdir(parents=True)
    git(path, "init", "-q")
    if manifest == "package.json":
        (path / manifest).write_text(json.dumps({"name": "app", "version": version}, indent=2) + "\n")
    else:
        (path / manifest).write_text(
            f'[package]\nname = "crash-reporter"\nversion = "{version}"\n\n'
            '[dependencies]\nsentry = { version = "0.37.0" }\n'
        )
    git(path, "add", manifest)
    git(path, "commit", "-q", "-m", "test commit")
    return git(path, "rev-parse", "HEAD")


def firmware_image(version: str) -> bytes:
    """The start of an ESP32-S3 application image: a header, an IRAM segment,
    then the DROM segment whose first bytes are the app descriptor."""
    descriptor = struct.pack("<I", 0xABCD5432) + bytes(12) + version.encode().ljust(32, b"\0")
    descriptor = descriptor.ljust(256, b"\0")
    image = bytes([0xE9, 2]) + bytes(22)
    image += struct.pack("<II", 0x40380000, 16) + bytes(16)
    image += struct.pack("<II", 0x3C0C0020, len(descriptor)) + descriptor
    return image


def firmware_build(path: Path, version: str) -> Path:
    folder = path / "esp32-s3"
    folder.mkdir(parents=True)
    (folder / "firmware.bin").write_bytes(firmware_image(version))
    for name in ("boot_app0.bin", "bootloader.bin", "partitions.bin"):
        (folder / name).write_bytes(b"\xff" * 16)
    return path


def package_app_deb(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(PACKAGE_APP_DEB), *arguments], text=True, capture_output=True)


def plain_deb(path: Path, package: str, version: str, architecture: str, fields: str = "") -> Path:
    """A minimal .deb, written without dpkg. `fields` is more lines for its control file."""

    def tar_gz(files: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    control = (
        f"Package: {package}\nVersion: {version}\nArchitecture: {architecture}\n{fields}"
        "Maintainer: Test <test@example.com>\nDescription: test\n Version: not this one\n"
    )
    members = {
        "debian-binary": b"2.0\n",
        "control.tar.gz": tar_gz({"./control": control.encode()}),
        "data.tar.gz": tar_gz({}),
    }
    with path.open("wb") as deb:
        deb.write(b"!<arch>\n")
        for name, content in members.items():
            deb.write(f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(content):<10}`\n".encode())
            deb.write(content + b"\n" * (len(content) % 2))
    return path


DB_REVISION = "c4d2e9f1a7b3"

# (package, version, architecture, file name its build gives it)
APP_PACKAGES = (
    ("meticulous-backend", "1.0.0+g0123abcd", "arm64", "meticulous-backend_1.0.0+g0123abcd_arm64.deb"),
    ("meticulous-dial", "1.105.1+1845.g5c4f46d", "arm64", "meticulous-dial.deb"),
    ("meticulous-watcher", "1.0.0+g89abcdef", "arm64", "meticulous-watcher_1.0.0+g89abcdef_arm64.deb"),
    ("meticulous-web-ui", "1.0.0+g0123abcd", "all", "meticulous-web-ui_1.0.0+g0123abcd_all.deb"),
    ("meticulous-plotter-ui", "1.0.0+g0123abcd", "all", "meticulous-plotter-ui_1.0.0+g0123abcd_all.deb"),
    ("meticulous-crash-reporter", "1.0.0+g0123abcd", "arm64", "meticulous-crash-reporter_1.0.0+g0123abcd_arm64.deb"),
    ("meticulous-firmware", "0.2.24-487-g25eef732", "all", "meticulous-firmware_0.2.24-487-g25eef732_all.deb"),
)
CANONICAL_NAMES = sorted(f"{package}_{version}_{architecture}.deb" for package, version, architecture, _ in APP_PACKAGES)


def app_debs(folder: Path, revision: str = DB_REVISION, without: tuple = ()) -> dict[str, Path]:
    """A package of every app, as a build leaves them: {package: file}."""
    folder.mkdir(parents=True, exist_ok=True)
    debs = {}
    for package, version, architecture, filename in APP_PACKAGES:
        if package in without:
            continue
        fields = f"Meticulous-Db-Revision: {revision}\n" if package == "meticulous-backend" and revision else ""
        debs[package] = plain_deb(folder / filename, package, version, architecture, fields)
    return debs


def deb_arguments(debs: dict[str, Path]) -> list[str]:
    return [argument for deb in debs.values() for argument in ("--deb", str(deb))]


def generate_app_lock(*arguments: str) -> subprocess.CompletedProcess:
    environment = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
    return subprocess.run(
        [sys.executable, str(GENERATE_APP_LOCK), *arguments], text=True, capture_output=True, env=environment
    )


def platform_lock(lock_file: Path, debs: dict[str, Path], *arguments: str, version: str = "2026M1601-nightly") -> dict:
    """The lockfile of an image built with these packages."""
    done = generate_app_lock(
        "write", "--output", str(lock_file), "--image-version", version, "--channel", "nightly",
        *deb_arguments(debs), *arguments,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(lock_file.read_text())


class AppVersionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def version(self, component: str, *arguments: str) -> subprocess.CompletedProcess:
        return package_app_deb("version", "--component", component, *arguments)

    def test_version_is_the_manifest_version_and_eight_characters_of_the_commit(self):
        for component, manifest in (("web", "package.json"), ("plotter", "package.json"), ("crash-reporter", "Cargo.toml")):
            with self.subTest(component=component):
                checkout = self.tmp / component
                commit = app_checkout(checkout, manifest, "1.2.3")
                done = self.version(component, "--src", str(checkout))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.strip(), f"1.2.3+g{commit[:8]}")

    def test_cargo_version_is_the_package_one(self):
        checkout = self.tmp / "crash-reporter"
        app_checkout(checkout, "Cargo.toml", "1.0.0")
        manifest = checkout / "Cargo.toml"
        manifest.write_text('[workspace]\nversion = "9.9.9"\n\n' + manifest.read_text())
        done = self.version("crash-reporter", "--src", str(checkout))
        self.assertTrue(done.stdout.startswith("1.0.0+g"), done.stdout + done.stderr)

    def test_cargo_version_may_be_written_as_any_toml_string(self):
        checkout = self.tmp / "crash-reporter"
        commit = app_checkout(checkout, "Cargo.toml", "1.0.0")
        for manifest in (
            "[package] # the crate\nversion = '1.0.0'\n",
            "  [package]\n  version=\"1.0.0\" # first release\n",
            "[package]\r\nversion = \"1.0.0\"\r\n",
        ):
            with self.subTest(manifest=manifest):
                (checkout / "Cargo.toml").write_text(manifest)
                done = self.version("crash-reporter", "--src", str(checkout))
                self.assertEqual(done.stdout.strip(), f"1.0.0+g{commit[:8]}.dirty", done.stderr)

    def test_changed_tracked_file_marks_the_version_dirty_and_an_untracked_one_does_not(self):
        checkout = self.tmp / "web"
        commit = app_checkout(checkout, "package.json", "1.0.0")
        (checkout / "repository-info.txt").write_text("written by update-sources.sh\n")
        self.assertEqual(self.version("web", "--src", str(checkout)).stdout.strip(), f"1.0.0+g{commit[:8]}")
        with (checkout / "package.json").open("a") as manifest:
            manifest.write("\n")
        self.assertEqual(self.version("web", "--src", str(checkout)).stdout.strip(), f"1.0.0+g{commit[:8]}.dirty")

    def test_checkout_from_before_the_apps_were_versioned_has_no_version(self):
        for version in ("0.0.0", "0.1.0", "1.0", "1.0.0-rc1", ""):
            with self.subTest(version=version):
                checkout = self.tmp / f"web-{version or 'empty'}"
                app_checkout(checkout, "package.json", version)
                done = self.version("web", "--src", str(checkout))
                self.assertEqual(done.returncode, NO_VERSION, done.stderr)
                self.assertEqual(done.stdout, "")

    def test_folder_inside_another_repository_has_no_version(self):
        outer = self.tmp / "outer"
        app_checkout(outer, "package.json", "1.0.0")
        inner = outer / "components" / "web"
        inner.mkdir(parents=True)
        (inner / "package.json").write_text('{"version": "1.0.0"}\n')
        done = self.version("web", "--src", str(inner))
        self.assertEqual(done.returncode, NO_VERSION, done.stderr)

    def test_missing_checkout_is_an_error(self):
        done = self.version("web", "--src", str(self.tmp / "missing"))
        self.assertNotIn(done.returncode, (0, NO_VERSION))

    def test_firmware_version_is_the_one_stamped_into_the_image(self):
        build = firmware_build(self.tmp / "firmware", "0.2.24-487-g25eef732")
        done = self.version("firmware", "--input", str(build))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "0.2.24-487-g25eef732")

    def test_firmware_without_a_described_version_has_no_version(self):
        for stamped in ("0.2.24-487-g25eef732-dirty", "0.0.0", "25eef732", ""):
            with self.subTest(stamped=stamped):
                build = firmware_build(self.tmp / f"firmware-{stamped or 'empty'}", stamped)
                done = self.version("firmware", "--input", str(build))
                self.assertEqual(done.returncode, NO_VERSION, done.stderr)
                self.assertEqual(done.stdout, "")

    def test_image_without_an_app_descriptor_has_no_version(self):
        build = firmware_build(self.tmp / "firmware", "0.2.24-487-g25eef732")
        image = bytearray(firmware_image("0.2.24-487-g25eef732"))
        image[-256:-252] = bytes(4)
        (build / "esp32-s3" / "firmware.bin").write_bytes(image)
        done = self.version("firmware", "--input", str(build))
        self.assertEqual(done.returncode, NO_VERSION, done.stderr)

    def test_file_that_is_not_a_firmware_image_is_an_error(self):
        whole = firmware_image("0.2.24-487-g25eef732")
        for name, content in (("text", b"0.2.24-487-g25eef732" * 40), ("empty", b""), ("truncated", whole[:100])):
            with self.subTest(content=name):
                build = firmware_build(self.tmp / f"firmware-{name}", "0.2.24-487-g25eef732")
                (build / "esp32-s3" / "firmware.bin").write_bytes(content)
                done = self.version("firmware", "--input", str(build))
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertEqual(done.stdout, "")


@unittest.skipUnless(HAVE_DPKG_DEB, "dpkg-deb is not installed")
class AppPackageTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def build(self, component: str, *arguments: str) -> Path:
        done = package_app_deb("build", "--component", component, "--out", str(self.tmp / "out"), *arguments)
        self.assertEqual(done.returncode, 0, done.stderr)
        return Path(done.stdout.strip().splitlines()[-1])

    def field(self, deb: Path, name: str) -> str:
        return subprocess.run(["dpkg-deb", "-f", str(deb), name], check=True, text=True, capture_output=True).stdout.strip()

    def contents(self, deb: Path) -> dict[str, tuple[str, str]]:
        """{path: (mode, owner)} of everything in the package."""
        listing = subprocess.run(["dpkg-deb", "-c", str(deb)], check=True, text=True, capture_output=True).stdout
        return {fields[5]: (fields[0], fields[1]) for fields in (line.split() for line in listing.splitlines())}

    def site(self) -> Path:
        site = self.tmp / "site"
        (site / "assets").mkdir(parents=True)
        (site / "index.html").write_text("<html></html>\n")
        (site / "assets" / "index.js").write_text("// app\n")
        os.chmod(site / "assets" / "index.js", 0o600)
        return site

    def test_site_is_installed_where_nginx_serves_it(self):
        for component, package, path in (
            ("web", "meticulous-web-ui", "./opt/meticulous-web-app"),
            ("plotter", "meticulous-plotter-ui", "./opt/meticulous-plotter-ui"),
        ):
            with self.subTest(component=component):
                checkout = self.tmp / component
                commit = app_checkout(checkout, "package.json", "1.0.0")
                deb = self.build(component, "--src", str(checkout), "--input", str(self.site()))
                shutil.rmtree(self.tmp / "site")
                version = f"1.0.0+g{commit[:8]}"
                self.assertEqual(deb.name, f"{package}_{version}_all.deb")
                self.assertEqual(
                    [self.field(deb, name) for name in ("Package", "Version", "Architecture", "Depends")],
                    [package, version, "all", ""],
                )
                self.assertEqual(
                    self.contents(deb),
                    {
                        "./": ("drwxr-xr-x", "root/root"),
                        "./opt/": ("drwxr-xr-x", "root/root"),
                        f"{path}/": ("drwxr-xr-x", "root/root"),
                        f"{path}/assets/": ("drwxr-xr-x", "root/root"),
                        f"{path}/assets/index.js": ("-rw-r--r--", "root/root"),
                        f"{path}/index.html": ("-rw-r--r--", "root/root"),
                    },
                )
                scripts = subprocess.run(["dpkg-deb", "--ctrl-tarfile", str(deb)], check=True, capture_output=True).stdout
                with tarfile.open(fileobj=io.BytesIO(scripts)) as control:
                    self.assertEqual(sorted(control.getnames()), [".", "./control"])

    def test_package_is_built_the_same_under_a_strict_umask(self):
        checkout = self.tmp / "web"
        app_checkout(checkout, "package.json", "1.0.0")
        done = subprocess.run(
            ["bash", "-c", 'umask 077; exec bash "$@"', "bash", str(PACKAGE_APP_DEB), "build", "--component", "web",
             "--src", str(checkout), "--input", str(self.site()), "--out", str(self.tmp / "out")],
            text=True, capture_output=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        contents = self.contents(Path(done.stdout.strip().splitlines()[-1]))
        self.assertEqual(contents["./opt/meticulous-web-app/"], ("drwxr-xr-x", "root/root"))
        self.assertEqual(contents["./opt/meticulous-web-app/index.html"], ("-rw-r--r--", "root/root"))

    def test_new_package_replaces_the_one_of_an_older_build(self):
        checkout = self.tmp / "web"
        app_checkout(checkout, "package.json", "1.0.0")
        first = self.build("web", "--src", str(checkout), "--input", str(self.site()))
        (checkout / "package.json").write_text('{"version": "1.0.1"}\n')
        git(checkout, "commit", "-q", "-a", "-m", "next")
        second = self.build("web", "--src", str(checkout), "--input", str(self.tmp / "site"))
        self.assertNotEqual(first, second)
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir()), [second.name])

    def test_crash_reporter_is_one_file(self):
        checkout = self.tmp / "crash-reporter"
        app_checkout(checkout, "Cargo.toml", "1.0.0")
        binary = self.tmp / "crash-reporter-binary"
        binary.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(11) + b"\xb7\x00" + bytes(44))
        deb = self.build("crash-reporter", "--src", str(checkout), "--input", str(binary))
        self.assertEqual(self.field(deb, "Architecture"), "arm64")
        self.assertEqual(self.field(deb, "Depends"), "libc6 (>= 2.34), libgcc-s1")
        self.assertEqual(self.contents(deb)["./opt/meticulous-crash-reporter"], ("-rwxr--r--", "root/root"))

    def test_binary_for_another_architecture_is_refused(self):
        checkout = self.tmp / "crash-reporter"
        app_checkout(checkout, "Cargo.toml", "1.0.0")
        binary = self.tmp / "crash-reporter-binary"
        binary.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(11) + b"\x3e\x00" + bytes(44))
        done = package_app_deb(
            "build", "--component", "crash-reporter", "--src", str(checkout),
            "--input", str(binary), "--out", str(self.tmp / "out"),
        )
        self.assertNotIn(done.returncode, (0, NO_VERSION))
        self.assertEqual(list((self.tmp / "out").glob("*.deb")), [])

    def test_firmware_package_has_the_version_of_its_image(self):
        build = firmware_build(self.tmp / "firmware", "0.2.24-487-g25eef732")
        (build / "notes.txt").write_text("not firmware\n")
        deb = self.build("firmware", "--input", str(build))
        self.assertEqual(deb.name, "meticulous-firmware_0.2.24-487-g25eef732_all.deb")
        self.assertEqual(self.field(deb, "Version"), "0.2.24-487-g25eef732")
        files = sorted(path for path, (mode, _) in self.contents(deb).items() if mode.startswith("-"))
        self.assertEqual(
            files,
            [f"./opt/meticulous-firmware/esp32-s3/{name}" for name in ("boot_app0.bin", "bootloader.bin", "firmware.bin", "partitions.bin")],
        )

    def test_missing_build_output_is_an_error(self):
        checkout = self.tmp / "web"
        app_checkout(checkout, "package.json", "1.0.0")
        done = package_app_deb(
            "build", "--component", "web", "--src", str(checkout),
            "--input", str(self.tmp / "missing"), "--out", str(self.tmp / "out"),
        )
        self.assertNotIn(done.returncode, (0, NO_VERSION))


class AppLockTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.lock_file = self.tmp / "app-lock.json"

    def write(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GENERATE_APP_LOCK), "write", "--output", str(self.lock_file), *arguments],
            text=True, capture_output=True,
        )

    def test_lockfile_describes_the_packages_it_was_given(self):
        backend = plain_deb(self.tmp / "meticulous-backend_1.0.0+g0123abcd_arm64.deb", "meticulous-backend", "1.0.0+g0123abcd", "arm64")
        dial = plain_deb(self.tmp / "meticulous-dial.deb", "meticulous-dial", "1.105.1+1845.g5c4f46d", "arm64")
        done = self.write(
            "--image-version", "2026M1600-nightly", "--channel", "nightly",
            "--deb", str(backend), "--deb", str(dial), "--unpackaged", "meticulous-web-ui",
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        lock = json.loads(self.lock_file.read_text())

        self.assertEqual(lock["schema"], 2)
        self.assertEqual(list(lock), ["schema", "release", "image", "apps"])
        # An image is the release of its own version.
        self.assertEqual(lock["release"], {"version": "2026M1600-nightly", "kind": "platform"})
        self.assertEqual(lock["image"], {"version": "2026M1600-nightly", "channel": "nightly"})
        self.assertEqual(
            list(lock["apps"]),
            [
                "meticulous-backend", "meticulous-dial", "meticulous-watcher", "meticulous-web-ui",
                "meticulous-plotter-ui", "meticulous-crash-reporter", "meticulous-firmware",
            ],
        )
        self.assertEqual(
            lock["apps"]["meticulous-backend"],
            {
                "package": "meticulous-backend",
                "packaged": True,
                "installed": True,
                "version": "1.0.0+g0123abcd",
                "architecture": "arm64",
                "sha256": hashlib.sha256(backend.read_bytes()).hexdigest(),
                "size": backend.stat().st_size,
                "filename": backend.name,
                "db_revision": None,
            },
        )
        # The Dial's file name carries no version: it is read from the package.
        self.assertEqual(lock["apps"]["meticulous-dial"]["version"], "1.105.1+1845.g5c4f46d")
        self.assertEqual(lock["apps"]["meticulous-dial"]["filename"], "meticulous-dial.deb")
        unpackaged = dict.fromkeys(("version", "architecture", "sha256", "size", "filename"))
        self.assertEqual(
            lock["apps"]["meticulous-web-ui"],
            {"package": "meticulous-web-ui", "packaged": False, "installed": True, **unpackaged},
        )
        self.assertEqual(
            lock["apps"]["meticulous-firmware"],
            {"package": "meticulous-firmware", "packaged": False, "installed": False, **unpackaged},
        )

    def test_image_built_by_hand_has_no_image_version(self):
        self.assertEqual(self.write("--image-version", "", "--channel", "").returncode, 0)
        lock = json.loads(self.lock_file.read_text())
        self.assertEqual(lock["image"], {"version": None, "channel": None})
        self.assertEqual(lock["release"], {"version": None, "kind": "platform"})

    def test_backend_entry_has_the_database_revision_its_package_states(self):
        debs = app_debs(self.tmp / "debs")
        lock = platform_lock(self.lock_file, debs)
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], DB_REVISION)
        for package, entry in lock["apps"].items():
            if package != "meticulous-backend":
                self.assertNotIn("db_revision", entry, package)

    def test_revision_stated_by_another_package_is_not_recorded(self):
        dial = plain_deb(
            self.tmp / "meticulous-dial.deb", "meticulous-dial", "1.105.1+1845.g5c4f46d", "arm64",
            f"Meticulous-Db-Revision: {DB_REVISION}\n",
        )
        self.assertEqual(self.write("--deb", str(dial)).returncode, 0)
        lock = json.loads(self.lock_file.read_text())
        self.assertNotIn("db_revision", lock["apps"]["meticulous-dial"])
        # A backend that is not in the image has none to state.
        self.assertIsNone(lock["apps"]["meticulous-backend"]["db_revision"])

    def test_backend_package_without_a_revision_has_none(self):
        debs = app_debs(self.tmp / "debs", revision="")
        self.assertIsNone(platform_lock(self.lock_file, debs)["apps"]["meticulous-backend"]["db_revision"])

    def test_revision_that_is_not_twelve_hexadecimal_digits_is_refused(self):
        for revision in ("C4D2E9F1A7B3", "c4d2e9f1a7b", "c4d2e9f1a7b3c", "c4d2e9f1a7bz", "${DB_REVISION}", "head"):
            with self.subTest(revision=revision):
                folder = self.tmp / f"debs-{len(revision)}-{revision[:4].strip('${}')}"
                debs = app_debs(folder, revision=revision)
                done = self.write(*deb_arguments(debs))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("Meticulous-Db-Revision", done.stderr)
                self.assertFalse(self.lock_file.exists())

    def test_revision_field_without_a_value_is_refused(self):
        # What a build that lost the revision leaves: the field, with nothing
        # in it. Not a backend from before the field, which has no such line.
        for line in ("Meticulous-Db-Revision:\n", "Meticulous-Db-Revision: \n"):
            with self.subTest(line=line):
                backend = plain_deb(
                    self.tmp / "meticulous-backend_1.0.0_arm64.deb", "meticulous-backend", "1.0.0", "arm64", line
                )
                done = self.write("--deb", str(backend))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("Meticulous-Db-Revision", done.stderr)
                self.assertFalse(self.lock_file.exists())

    def test_revision_is_read_whatever_the_case_of_its_field_name(self):
        module = load(GENERATE_APP_LOCK, "generate_app_lock_field_case_test")
        backend = plain_deb(
            self.tmp / "meticulous-backend_1.0.0_arm64.deb", "meticulous-backend", "1.0.0", "arm64",
            f"meticulous-db-revision: {DB_REVISION}\n",
        )
        self.assertEqual(module.control_without_dpkg(backend)["Meticulous-Db-Revision"], DB_REVISION)

    def test_package_that_is_not_an_app_is_refused(self):
        other = plain_deb(self.tmp / "rauc_1.12_arm64.deb", "rauc", "1.12", "arm64")
        self.assertNotEqual(self.write("--deb", str(other)).returncode, 0)
        self.assertNotEqual(self.write("--unpackaged", "rauc").returncode, 0)
        self.assertFalse(self.lock_file.exists())

    def test_app_given_twice_is_refused(self):
        web = plain_deb(self.tmp / "meticulous-web-ui_1.0.0+g0123abcd_all.deb", "meticulous-web-ui", "1.0.0+g0123abcd", "all")
        self.assertNotEqual(self.write("--deb", str(web), "--unpackaged", "meticulous-web-ui").returncode, 0)

    def test_file_that_is_not_a_package_is_refused(self):
        broken = self.tmp / "meticulous-web-ui_1.0.0_all.deb"
        broken.write_text("not a package\n")
        self.assertNotEqual(self.write("--deb", str(broken)).returncode, 0)

    def test_broken_control_archive_is_refused_with_a_message(self):
        module = load(GENERATE_APP_LOCK, "generate_app_lock_archive_test")
        deb = plain_deb(self.tmp / "meticulous-web-ui_1.0.0_all.deb", "meticulous-web-ui", "1.0.0", "all")
        content = deb.read_bytes()
        start = content.index(b"\x1f\x8b")
        deb.write_bytes(content[:start] + b"\0" * 40 + content[start + 40:])
        with self.assertRaises(ValueError):
            module.control_without_dpkg(deb)

    def test_lockfile_is_compared_to_what_dpkg_has_installed(self):
        module = load(GENERATE_APP_LOCK, "generate_app_lock_test")
        web = plain_deb(self.tmp / "meticulous-web-ui_1.0.0+g0123abcd_all.deb", "meticulous-web-ui", "1.0.0+g0123abcd", "all")
        self.assertEqual(self.write("--deb", str(web), "--unpackaged", "meticulous-firmware").returncode, 0)
        lock = json.loads(self.lock_file.read_text())

        self.assertEqual(module.mismatches(lock, {"meticulous-web-ui": ("1.0.0+g0123abcd", "all")}), [])
        problems = module.mismatches(
            lock, {"meticulous-web-ui": ("1.0.0+gffffffff", "all"), "meticulous-firmware": ("0.2.24-487-g25eef732", "all")}
        )
        self.assertEqual(len(problems), 2)
        self.assertIn("meticulous-web-ui is 1.0.0+g0123abcd (all) in the lockfile", problems[0])
        self.assertIn("meticulous-firmware is not packaged in the lockfile", problems[1])
        self.assertEqual(len(module.mismatches(lock, {})), 1)

    def test_check_only_warns(self):
        web = plain_deb(self.tmp / "meticulous-web-ui_1.0.0+g0123abcd_all.deb", "meticulous-web-ui", "1.0.0+g0123abcd", "all")
        self.assertEqual(self.write("--deb", str(web)).returncode, 0)
        rootfs = self.tmp / "rootfs"
        (rootfs / "var/lib/dpkg").mkdir(parents=True)
        (rootfs / "var/lib/dpkg/status").write_text("")
        done = subprocess.run(
            [sys.executable, str(GENERATE_APP_LOCK), "check", "--lock", str(self.lock_file), "--rootfs", str(rootfs)],
            text=True, capture_output=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("WARNING", done.stderr)


class BaseDebsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.lock_file = self.tmp / "app-lock.json"
        self.dest = self.tmp / "rootfs" / "opt" / "meticulous-base-debs"

    def base_debs(self, debs: dict[str, Path], *arguments: str) -> subprocess.CompletedProcess:
        done = generate_app_lock(
            "base-debs", "--lock", str(self.lock_file), "--dest", str(self.dest), *deb_arguments(debs), *arguments
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def kept(self) -> list[str]:
        return sorted(file.name for file in self.dest.iterdir())

    def assert_only_the_lockfile_is_kept(self, done: subprocess.CompletedProcess, reason: str):
        self.assertEqual(self.kept(), ["app-lock.json"])
        self.assertEqual((self.dest / "app-lock.json").read_bytes(), self.lock_file.read_bytes())
        self.assertIn("this image cannot take app bundles:", done.stderr)
        self.assertIn(reason, done.stderr)

    def test_image_with_every_app_packaged_keeps_its_packages(self):
        debs = app_debs(self.tmp / "debs")
        lock = platform_lock(self.lock_file, debs)
        (self.dest / "old").mkdir(parents=True)
        (self.dest / "old" / "file").write_text("from an earlier build\n")
        (self.dest / "meticulous-dial_0.9.0_arm64.deb").write_text("from an earlier build\n")
        old_umask = os.umask(0o077)  # the build's umask does not decide the modes
        try:
            done = self.base_debs(debs)
        finally:
            os.umask(old_umask)

        self.assertEqual(self.kept(), ["app-lock.json", *CANONICAL_NAMES])
        self.assertEqual((self.dest / "app-lock.json").read_bytes(), self.lock_file.read_bytes())
        self.assertNotIn("WARNING", done.stderr)
        for entry in lock["apps"].values():
            kept = self.dest / f"{entry['package']}_{entry['version']}_{entry['architecture']}.deb"
            self.assertEqual(kept.stat().st_size, entry["size"])
            self.assertEqual(hashlib.sha256(kept.read_bytes()).hexdigest(), entry["sha256"])
        for file in self.dest.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o644, file.name)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o755)
        # The Dial's build names its package without a version.
        self.assertIn("meticulous-dial_1.105.1+1845.g5c4f46d_arm64.deb", self.kept())

    def test_image_with_an_app_without_a_package_keeps_only_its_lockfile(self):
        debs = app_debs(self.tmp / "debs", without=("meticulous-web-ui", "meticulous-firmware"))
        platform_lock(self.lock_file, debs, "--unpackaged", "meticulous-web-ui")
        self.dest.mkdir(parents=True)
        (self.dest / "meticulous-dial_0.9.0_arm64.deb").write_text("from an earlier build\n")
        # Called as make-rootfs.sh calls it: with the arguments `write` got.
        done = self.base_debs(debs, "--unpackaged", "meticulous-web-ui")
        self.assert_only_the_lockfile_is_kept(done, "meticulous-web-ui was installed without a package")
        self.assertIn("meticulous-firmware is not in the image", done.stderr)

    def test_image_whose_backend_states_no_revision_keeps_only_its_lockfile(self):
        debs = app_debs(self.tmp / "debs", revision="")
        platform_lock(self.lock_file, debs)
        self.assert_only_the_lockfile_is_kept(self.base_debs(debs), "does not state its database revision")

    def test_package_that_is_not_the_one_in_the_lockfile_is_not_kept(self):
        debs = app_debs(self.tmp / "debs")
        platform_lock(self.lock_file, debs)
        # Same version, same size, other content.
        content = bytearray(debs["meticulous-watcher"].read_bytes())
        content[-1] ^= 0xFF
        debs["meticulous-watcher"].write_bytes(content)
        done = self.base_debs(debs)
        self.assert_only_the_lockfile_is_kept(done, "is not the meticulous-watcher the lockfile lists (other sha256)")

    def test_app_whose_package_is_not_given_keeps_none(self):
        debs = app_debs(self.tmp / "debs")
        platform_lock(self.lock_file, debs)
        del debs["meticulous-dial"]
        self.assert_only_the_lockfile_is_kept(self.base_debs(debs), "no .deb was given for meticulous-dial")

    def test_lockfile_of_before_the_packages_were_kept_keeps_none(self):
        debs = app_debs(self.tmp / "debs")
        lock = platform_lock(self.lock_file, debs)
        self.lock_file.write_text(json.dumps(dict(lock, schema=1)))
        self.assert_only_the_lockfile_is_kept(self.base_debs(debs), "schema 1")

    def test_lockfile_whose_revision_is_not_one_keeps_none(self):
        debs = app_debs(self.tmp / "debs")
        lock = platform_lock(self.lock_file, debs)
        for revision in ("head", "C4D2E9F1A7B3", 12):
            with self.subTest(revision=revision):
                lock["apps"]["meticulous-backend"]["db_revision"] = revision
                self.lock_file.write_text(json.dumps(lock))
                self.assert_only_the_lockfile_is_kept(self.base_debs(debs), "does not state its database revision")

    def test_warning_is_an_annotation_on_github(self):
        debs = app_debs(self.tmp / "debs", revision="")
        platform_lock(self.lock_file, debs)
        done = subprocess.run(
            [sys.executable, str(GENERATE_APP_LOCK), "base-debs", "--lock", str(self.lock_file),
             "--dest", str(self.dest), *deb_arguments(debs)],
            text=True, capture_output=True, env=dict(os.environ, GITHUB_ACTIONS="true"),
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("::warning title=App lockfile::this image cannot take app bundles:", done.stdout)

    def test_lockfile_that_cannot_be_read_is_an_error_and_nothing_is_emptied(self):
        self.dest.mkdir(parents=True)
        (self.dest / "kept").write_text("still here\n")
        self.lock_file.write_text("{not json")
        done = generate_app_lock("base-debs", "--lock", str(self.lock_file), "--dest", str(self.dest))
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.kept(), ["kept"])


class AppReleaseTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.base_file = self.tmp / "app-lock.json"
        self.release_file = self.tmp / "release" / "app-lock.json"
        self.release_file.parent.mkdir()
        self.base = platform_lock(self.base_file, app_debs(self.tmp / "debs"))

    def app_release(self, *arguments: str, release: str = "2026M1603-nightly") -> subprocess.CompletedProcess:
        return generate_app_lock(
            "app-release", "--base-lock", str(self.base_file), "--release", release,
            "--output", str(self.release_file), *arguments,
        )

    def released(self, *arguments: str) -> dict:
        done = self.app_release(*arguments)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(self.release_file.read_text())

    def refused(self, *arguments: str, **options) -> str:
        done = self.app_release(*arguments, **options)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(self.release_file.exists())
        return done.stderr

    def new_backend(self, revision: str = "0a1b2c3d4e5f") -> Path:
        fields = f"Meticulous-Db-Revision: {revision}\n" if revision else ""
        return plain_deb(
            self.tmp / "meticulous-backend_1.0.1+g0a1b2c3d_arm64.deb", "meticulous-backend", "1.0.1+g0a1b2c3d", "arm64", fields
        )

    def test_release_is_the_platform_with_the_given_packages_replaced(self):
        dial = plain_deb(self.tmp / "meticulous-dial.deb", "meticulous-dial", "1.106.0+1900.g0a1b2c3", "arm64")
        lock = self.released("--deb", str(dial), "--deb", str(self.new_backend()))

        self.assertEqual(list(lock), ["schema", "release", "image", "apps"])
        self.assertEqual(lock["schema"], 2)
        self.assertEqual(lock["release"], {"version": "2026M1603-nightly", "kind": "app"})
        self.assertEqual(lock["image"], self.base["image"])
        self.assertEqual(list(lock["apps"]), list(self.base["apps"]))
        self.assertEqual(
            lock["apps"]["meticulous-dial"],
            {
                "package": "meticulous-dial",
                "packaged": True,
                "installed": True,
                "version": "1.106.0+1900.g0a1b2c3",
                "architecture": "arm64",
                "sha256": hashlib.sha256(dial.read_bytes()).hexdigest(),
                "size": dial.stat().st_size,
                "filename": "meticulous-dial.deb",
            },
        )
        self.assertEqual(lock["apps"]["meticulous-backend"]["version"], "1.0.1+g0a1b2c3d")
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "0a1b2c3d4e5f")
        for package in set(lock["apps"]) - {"meticulous-dial", "meticulous-backend"}:
            self.assertEqual(lock["apps"][package], self.base["apps"][package], package)

    def test_release_without_packages_is_the_platform_under_another_name(self):
        lock = self.released()
        self.assertEqual(lock["release"], {"version": "2026M1603-nightly", "kind": "app"})
        self.assertEqual(lock["apps"], self.base["apps"])

    def test_package_identical_to_the_platform_one_is_allowed(self):
        watcher = self.tmp / "debs" / "meticulous-watcher_1.0.0+g89abcdef_arm64.deb"
        self.assertEqual(self.released("--deb", str(watcher))["apps"], self.base["apps"])

    def test_given_revision_replaces_the_one_of_the_platform_backend(self):
        lock = self.released("--db-revision", "ffffffffffff")
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "ffffffffffff")
        self.assertEqual(lock["apps"]["meticulous-backend"]["sha256"], self.base["apps"]["meticulous-backend"]["sha256"])

    def test_given_revision_replaces_the_one_of_the_given_backend(self):
        lock = self.released("--deb", str(self.new_backend()), "--db-revision", "ffffffffffff")
        self.assertEqual(lock["apps"]["meticulous-backend"]["version"], "1.0.1+g0a1b2c3d")
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "ffffffffffff")

    def test_backend_without_a_revision_needs_one_given(self):
        backend = self.new_backend(revision="")
        self.assertIn("--db-revision", self.refused("--deb", str(backend)))
        lock = self.released("--deb", str(backend), "--db-revision", "ffffffffffff")
        self.assertEqual(lock["apps"]["meticulous-backend"]["db_revision"], "ffffffffffff")

    def test_revision_that_is_not_twelve_hexadecimal_digits_is_refused(self):
        for revision in ("FFFFFFFFFFFF", "fffffffffff", "fffffffffffff", "head", ""):
            with self.subTest(revision=revision):
                self.assertIn("--db-revision", self.refused("--db-revision", revision))
        self.refused("--deb", str(self.new_backend(revision="not-a-revision")))
        # A field without a value is a wrong value, not a package without the field.
        empty = plain_deb(
            self.tmp / "meticulous-backend_1.0.2_arm64.deb", "meticulous-backend", "1.0.2", "arm64",
            "Meticulous-Db-Revision:\n",
        )
        self.assertIn("Meticulous-Db-Revision", self.refused("--deb", str(empty)))

    def test_platform_of_before_app_releases_is_refused(self):
        self.base_file.write_text(json.dumps(dict(self.base, schema=1)))
        self.assertIn("schema 1", self.refused())

    def test_platform_with_an_app_without_a_package_is_refused(self):
        debs = app_debs(self.tmp / "legacy-debs", without=("meticulous-plotter-ui", "meticulous-firmware"))
        platform_lock(self.base_file, debs, "--unpackaged", "meticulous-firmware")
        error = self.refused()
        self.assertIn("meticulous-plotter-ui", error)
        self.assertIn("meticulous-firmware", error)

    def test_package_that_is_not_an_app_is_refused(self):
        other = plain_deb(self.tmp / "rauc_1.12_arm64.deb", "rauc", "1.12", "arm64")
        self.assertIn("rauc is not one of the apps", self.refused("--deb", str(other)))

    def test_app_given_twice_is_refused(self):
        first = plain_deb(self.tmp / "meticulous-web-ui_1.0.1_all.deb", "meticulous-web-ui", "1.0.1", "all")
        second = plain_deb(self.tmp / "meticulous-web-ui_1.0.2_all.deb", "meticulous-web-ui", "1.0.2", "all")
        self.assertIn("given twice", self.refused("--deb", str(first), "--deb", str(second)))

    def test_file_that_is_not_a_package_is_refused(self):
        broken = self.tmp / "meticulous-web-ui_1.0.1_all.deb"
        broken.write_text("not a package\n")
        self.refused("--deb", str(broken))
        self.refused("--deb", str(self.tmp / "missing.deb"))

    def test_release_name_that_could_not_name_a_bundle_is_refused(self):
        for release in ("2026M1603 nightly", "../2026M1603", "2026M1603~rc1", ""):
            with self.subTest(release=release):
                self.assertIn("--release", self.refused(release=release))


class ImageCheckTest(unittest.TestCase):
    LOCK = {
        "image": {"version": "2026M1600-nightly", "channel": "nightly"},
        "apps": {
            "meticulous-backend": {"packaged": True, "version": "1.0.0+g0123abcd", "architecture": "arm64"},
            "meticulous-firmware": {"packaged": False, "version": None, "architecture": None},
        },
    }
    IMAGE = {"channel": "nightly", "version": "2026M1600-nightly"}

    def setUp(self):
        self.differences = load(CHECK_IMAGE, "check_image_app_lock_test").app_lock_differences

    def test_image_that_matches_its_lockfile_has_no_difference(self):
        installed = {"meticulous-backend": ["1.0.0+g0123abcd", "arm64"], "meticulous-firmware": None}
        self.assertEqual(self.differences(self.LOCK, installed, self.IMAGE), [])

    def test_every_difference_is_named(self):
        installed = {"meticulous-backend": None, "meticulous-firmware": ["0.2.24-487-g25eef732", "all"]}
        differences = self.differences(self.LOCK, installed, dict(self.IMAGE, version="2026M1601-nightly"))
        self.assertEqual(len(differences), 3)
        self.assertIn("image version", differences[0])
        self.assertIn("meticulous-backend", differences[1])
        self.assertIn("meticulous-firmware", differences[2])


class ImageCheckNeverFailsTest(unittest.TestCase):
    def check(self, rootfs: Path):
        module = load(CHECK_IMAGE, "check_image_app_lock_run_test")
        module.inside = lambda *command: subprocess.CompletedProcess(command, 1, "", "")
        return module.check_app_lock(argparse.Namespace(rootfs=rootfs))

    def test_lockfile_that_cannot_be_read_is_reported_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rootfs = Path(tmp)
            (rootfs / "opt").mkdir()
            (rootfs / "opt/app-lock.json").write_text("{not json")
            ok, seen = self.check(rootfs)
            self.assertIsNone(ok)
            self.assertIn("WARNING", seen)

    def test_image_built_without_version_files_is_compared_to_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            rootfs = Path(tmp)
            (rootfs / "opt").mkdir()
            lock = {"image": {"version": None, "channel": None}, "apps": {"meticulous-firmware": {"packaged": False}}}
            (rootfs / "opt/app-lock.json").write_text(json.dumps(lock))
            ok, seen = self.check(rootfs)
            self.assertTrue(ok, seen)


class ImageRootfsTest(unittest.TestCase):
    """A rootfs as make-rootfs.sh leaves it, as far as the app packages go."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.rootfs = self.tmp / "rootfs"
        self.base_debs = self.rootfs / "opt" / "meticulous-base-debs"
        self.module = load(CHECK_IMAGE, f"check_image_{type(self).__name__}")
        self.args = argparse.Namespace(rootfs=self.rootfs)

    def build(self, debs: dict[str, Path], *arguments: str, version: str = "2026M1601-nightly") -> dict:
        (self.rootfs / "opt").mkdir(parents=True, exist_ok=True)
        lock_file = self.rootfs / "opt" / "app-lock.json"
        lock = platform_lock(lock_file, debs, *arguments, version=version)
        (self.rootfs / "opt" / "image-build-version").write_text(f"{version}\n")
        (self.rootfs / "opt" / "image-build-channel").write_text("nightly\n")
        done = generate_app_lock(
            "base-debs", "--lock", str(lock_file), "--dest", str(self.base_debs), *deb_arguments(debs), *arguments
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return lock

    def rewrite_locks(self, change):
        """The same change to the image's lockfile and to the copy it keeps."""
        lock = json.loads((self.rootfs / "opt" / "app-lock.json").read_text())
        change(lock)
        for file in (self.rootfs / "opt" / "app-lock.json", self.base_debs / "app-lock.json"):
            file.write_text(json.dumps(lock, indent=2) + "\n")


class BaseDebsImageCheckTest(ImageRootfsTest):
    def check(self):
        return self.module.check_base_debs(self.args)

    def test_image_that_keeps_the_packages_of_its_lockfile_passes(self):
        self.build(app_debs(self.tmp / "debs"))
        ok, seen = self.check()
        self.assertIs(ok, True, seen)
        self.assertIn("7 packages", seen)
        self.assertIn(DB_REVISION, seen)

    def test_image_from_before_the_packages_were_kept_is_only_reported(self):
        (self.rootfs / "opt").mkdir(parents=True)
        ok, seen = self.check()
        self.assertIsNone(ok)
        self.assertIn("no /opt/meticulous-base-debs", seen)

    def test_image_that_keeps_no_package_is_only_reported_with_the_reason(self):
        debs = app_debs(self.tmp / "debs", without=("meticulous-web-ui",))
        self.build(debs, "--unpackaged", "meticulous-web-ui")
        ok, seen = self.check()
        self.assertIsNone(ok)
        self.assertIn("without a package: meticulous-web-ui", seen)

    def test_image_whose_backend_states_no_revision_is_only_reported_with_the_reason(self):
        self.build(app_debs(self.tmp / "debs", revision=""))
        ok, seen = self.check()
        self.assertIsNone(ok)
        self.assertIn("database revision", seen)

    def test_kept_lockfile_that_cannot_be_read_is_only_reported_when_no_package_is_kept(self):
        self.build(app_debs(self.tmp / "debs", revision=""))
        (self.base_debs / "app-lock.json").write_text("{not json")
        self.assertIsNone(self.check()[0])

    def test_missing_package_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        (self.base_debs / "meticulous-firmware_0.2.24-487-g25eef732_all.deb").unlink()
        ok, seen = self.check()
        self.assertIs(ok, False)
        self.assertIn("meticulous-firmware_0.2.24-487-g25eef732_all.deb is missing", seen)

    def test_package_with_another_size_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        with (self.base_debs / "meticulous-dial_1.105.1+1845.g5c4f46d_arm64.deb").open("ab") as deb:
            deb.write(b"\n")
        ok, seen = self.check()
        self.assertIs(ok, False)
        self.assertIn("bytes", seen)

    def test_package_with_another_sha256_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        deb = self.base_debs / "meticulous-dial_1.105.1+1845.g5c4f46d_arm64.deb"
        content = bytearray(deb.read_bytes())
        content[-1] ^= 0xFF
        deb.write_bytes(content)
        ok, seen = self.check()
        self.assertIs(ok, False)
        self.assertIn("sha256", seen)

    def test_package_the_lockfile_does_not_list_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        plain_deb(self.base_debs / "meticulous-dial_0.9.0_arm64.deb", "meticulous-dial", "0.9.0", "arm64")
        ok, seen = self.check()
        self.assertIs(ok, False)
        self.assertIn("not in the lockfile: meticulous-dial_0.9.0_arm64.deb", seen)

    def test_lockfiles_that_differ_fail(self):
        self.build(app_debs(self.tmp / "debs"))
        image_lock = self.rootfs / "opt" / "app-lock.json"
        image_lock.write_text(image_lock.read_text() + "\n")
        ok, seen = self.check()
        self.assertIs(ok, False)
        self.assertIn("/opt/app-lock.json is not /opt/meticulous-base-debs/app-lock.json", seen)

    def test_packages_without_a_database_revision_fail(self):
        self.build(app_debs(self.tmp / "debs"))
        for revision in (None, "C4D2E9F1A7B3", "c4d2e9f1a7b", 12):
            with self.subTest(revision=revision):
                self.rewrite_locks(lambda lock: lock["apps"]["meticulous-backend"].update(db_revision=revision))
                ok, seen = self.check()
                self.assertIs(ok, False)
                self.assertIn("database revision", seen)

    def test_packages_without_their_lockfile_fail(self):
        self.build(app_debs(self.tmp / "debs"))
        (self.base_debs / "app-lock.json").unlink()
        self.assertIs(self.check()[0], False)


class AppUpdateToolCheckTest(ImageRootfsTest):
    TOOL = "usr/local/bin/meticulous-app-update"

    def setUp(self):
        super().setUp()
        self.commands = []

    def install_tool(self):
        (self.rootfs / self.TOOL).parent.mkdir(parents=True, exist_ok=True)
        (self.rootfs / self.TOOL).write_text("#!/usr/bin/python3 -I\n")

    def check(self, status=None, returncode: int = 0, stdout: str = None, effect=None):
        def inside(*command):
            self.commands.append(list(command))
            if effect:
                effect()
            output = json.dumps(status, indent=2) if stdout is None else stdout
            return subprocess.CompletedProcess(command, returncode, output, "boom" if returncode else "")

        self.module.inside = inside
        return self.module.check_app_update_tool(self.args)

    def test_image_without_the_tool_is_skipped(self):
        self.build(app_debs(self.tmp / "debs"))
        ok, seen = self.check({"capable": True})
        self.assertIsNone(ok)
        self.assertEqual(self.commands, [])

    def test_tool_is_run_as_its_units_run_it(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        ok, seen = self.check({"schema": 1, "slot": "A", "capable": True, "state": "none"})
        self.assertIs(ok, True, seen)
        self.assertEqual(
            self.commands, [["/usr/bin/python3", "-I", "/usr/local/bin/meticulous-app-update", "status", "--json"]]
        )

    def test_tool_must_say_what_the_image_keeps(self):
        legacy = app_debs(self.tmp / "legacy", without=("meticulous-web-ui",))
        for name, debs, arguments, capable, expected in (
            ("kept, capable", app_debs(self.tmp / "debs"), (), True, True),
            ("kept, not capable", app_debs(self.tmp / "debs"), (), False, False),
            ("none kept, not capable", legacy, ("--unpackaged", "meticulous-web-ui"), False, True),
            ("none kept, capable", legacy, ("--unpackaged", "meticulous-web-ui"), True, False),
        ):
            with self.subTest(name):
                self.build(debs, *arguments)
                self.install_tool()
                ok, seen = self.check({"slot": "A", "capable": capable})
                self.assertIs(ok, expected, seen)

    def test_image_that_does_not_know_its_version_is_not_capable(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        (self.rootfs / "opt" / "image-build-version").write_text("2026M1700-nightly\n")
        self.assertIs(self.check({"slot": "A", "capable": False})[0], True)
        self.assertIs(self.check({"slot": "A", "capable": True})[0], False)
        (self.rootfs / "opt" / "image-build-version").unlink()
        self.assertIs(self.check({"slot": "A", "capable": False})[0], True)

    def test_tool_without_a_slot_may_say_it_is_not_capable(self):
        # The container has this computer's kernel command line, with no rauc.slot.
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        ok, seen = self.check({"slot": None, "capable": False})
        self.assertIs(ok, True, seen)
        self.assertIn("not compared", seen)
        self.assertIs(self.check({"slot": None, "capable": True})[0], True)

    def test_tool_without_a_slot_may_not_say_more_than_the_image_keeps(self):
        debs = app_debs(self.tmp / "debs", without=("meticulous-web-ui",))
        self.build(debs, "--unpackaged", "meticulous-web-ui")
        self.install_tool()
        self.assertIs(self.check({"slot": None, "capable": True})[0], False)
        self.assertIs(self.check({"slot": None, "capable": False})[0], True)

    def test_wrong_packages_are_left_to_their_own_check(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        (self.base_debs / "meticulous-firmware_0.2.24-487-g25eef732_all.deb").unlink()
        for capable in (True, False):
            ok, seen = self.check({"slot": "A", "capable": capable})
            self.assertIs(ok, True, seen)
            self.assertIn("not compared", seen)

    def test_tool_that_does_not_run_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        ok, seen = self.check({"capable": True}, returncode=1)
        self.assertIs(ok, False)
        self.assertIn("exited 1", seen)
        self.assertIn("boom", seen)

    def test_answer_that_is_not_a_status_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        for stdout in ("app-update: nothing staged\n", "[]", "{}", '{"capable": "yes"}', ""):
            with self.subTest(stdout=stdout):
                self.assertIs(self.check(stdout=stdout)[0], False)

    def test_status_that_writes_its_state_fails(self):
        self.build(app_debs(self.tmp / "debs"))
        self.install_tool()
        state = self.rootfs / "var" / "lib" / "meticulous-app-update"
        ok, seen = self.check({"slot": "A", "capable": True}, effect=lambda: state.mkdir(parents=True))
        self.assertIs(ok, False)
        self.assertIn("must write nothing", seen)


class AppUpdateStateCheckTest(ImageRootfsTest):
    def test_image_without_the_state_folder_passes(self):
        (self.rootfs / "var" / "lib").mkdir(parents=True)
        self.assertIs(self.module.check_no_app_update_state(self.args)[0], True)

    def test_image_with_the_state_folder_fails(self):
        (self.rootfs / "var" / "lib" / "meticulous-app-update").mkdir(parents=True)
        ok, seen = self.module.check_no_app_update_state(self.args)
        self.assertIs(ok, False)
        self.assertIn("/var/lib/meticulous-app-update", seen)

    def test_link_to_nowhere_in_its_place_fails(self):
        (self.rootfs / "var" / "lib").mkdir(parents=True)
        (self.rootfs / "var" / "lib" / "meticulous-app-update").symlink_to("/meticulous-user/missing")
        self.assertIs(self.module.check_no_app_update_state(self.args)[0], False)

    def test_checks_are_in_the_list_that_runs(self):
        titles = {title: check for title, check in self.module.CHECKS}
        self.assertIs(titles["The image keeps the packages its lockfile lists"], self.module.check_base_debs)
        self.assertIs(titles["The app update tool runs"], self.module.check_app_update_tool)
        self.assertIn(self.module.check_no_app_update_state, titles.values())
        # The image is looked at before the tool runs in it.
        checks = [check for _, check in self.module.CHECKS]
        self.assertLess(checks.index(self.module.check_no_app_update_state), checks.index(self.module.check_app_update_tool))


class SchemaTwoLockCheckTest(ImageRootfsTest):
    def check(self, installed: dict):
        def inside(*command):
            # dpkg-query --show --showformat=... PACKAGE
            fields = installed.get(command[-1])
            if fields is None:
                return subprocess.CompletedProcess(command, 1, "", "no packages found")
            return subprocess.CompletedProcess(command, 0, f"{fields[0]} {fields[1]} installed", "")

        self.module.inside = inside
        return self.module.check_app_lock(self.args)

    def test_lockfile_with_a_release_and_a_revision_is_compared_as_before(self):
        lock = self.build(app_debs(self.tmp / "debs"))
        self.assertEqual(lock["schema"], 2)
        installed = {package: [version, architecture] for package, version, architecture, _ in APP_PACKAGES}
        ok, seen = self.check(installed)
        self.assertIs(ok, True, seen)
        self.assertIn("7 apps installed from the packages", seen)

    def test_its_differences_are_still_reported(self):
        self.build(app_debs(self.tmp / "debs"))
        installed = {package: [version, architecture] for package, version, architecture, _ in APP_PACKAGES}
        installed["meticulous-backend"] = ["1.0.1+g0a1b2c3d", "arm64"]
        ok, seen = self.check(installed)
        self.assertIsNone(ok)
        self.assertIn("meticulous-backend: lockfile `1.0.0+g0123abcd`, dpkg `1.0.1+g0a1b2c3d`", seen)


class PythonUnitScriptTest(ImageRootfsTest):
    def test_script_is_what_follows_the_interpreter_and_its_options(self):
        script = self.module.unit_script
        self.assertEqual(script(["/usr/bin/python3", "/usr/local/bin/meticulous-smoke-report", "--boot"]), "/usr/local/bin/meticulous-smoke-report")
        self.assertEqual(script(["/usr/bin/python3", "-I", "/usr/local/bin/meticulous-app-update", "boot"]), "/usr/local/bin/meticulous-app-update")
        self.assertEqual(script(["/usr/bin/python3", "-I", "-u", "/usr/local/bin/tool"]), "/usr/local/bin/tool")
        self.assertEqual(script(["/usr/bin/python3"]), "")
        self.assertEqual(script(["/usr/bin/python3", "-I"]), "")

    def test_imports_of_a_script_run_with_an_interpreter_option_are_checked(self):
        units = self.rootfs / "etc" / "systemd" / "system"
        units.mkdir(parents=True)
        (units / "meticulous-app-update-boot.service").write_text(
            "[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -I /usr/local/bin/meticulous-app-update boot\n"
        )
        (units / "meticulous-smoke-report.service").write_text(
            "[Service]\nExecStart=/opt/meticulous-venv/bin/python3 /usr/local/bin/meticulous-smoke-report --boot\n"
        )
        scripts = self.rootfs / "usr" / "local" / "bin"
        scripts.mkdir(parents=True)
        (scripts / "meticulous-app-update").write_text("import json\nimport sqlite3\n\ndef later():\n    import fcntl\n")
        (scripts / "meticulous-smoke-report").write_text("import argparse\n")
        probed = {}

        def inside(*command):
            probed[command[0]] = list(command[4:])
            return subprocess.CompletedProcess(command, 0, "{}\n", "")

        self.module.inside = inside
        ok, seen = self.module.check_python_imports(self.args)
        self.assertIs(ok, True, seen)
        self.assertEqual(
            probed,
            {"/usr/bin/python3": ["fcntl", "json", "sqlite3"], "/opt/meticulous-venv/bin/python3": ["argparse"]},
        )
        self.assertIn("meticulous-app-update-boot.service (3 modules", seen)


if __name__ == "__main__":
    unittest.main()
