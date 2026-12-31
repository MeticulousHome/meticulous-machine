"""The apps without packaging of their own get a .deb, and the image a lockfile.

package-app-deb.sh versions and packages the web app, the plotter, the crash
reporter and the firmware; generate-app-lock.py records which .deb of each app
an image was built with. The tests that build a package need dpkg-deb and are
skipped where it is missing (macOS).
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


def plain_deb(path: Path, package: str, version: str, architecture: str) -> Path:
    """A minimal .deb, written without dpkg."""

    def tar_gz(files: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    control = (
        f"Package: {package}\nVersion: {version}\nArchitecture: {architecture}\n"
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

        self.assertEqual(lock["schema"], 1)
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
        self.assertEqual(json.loads(self.lock_file.read_text())["image"], {"version": None, "channel": None})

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


if __name__ == "__main__":
    unittest.main()
