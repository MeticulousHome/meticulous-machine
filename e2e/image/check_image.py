#!/usr/bin/env python3
"""Does the built image boot, and is it what the build says it is?

Phase 1 of the image validation (docs/testing/validation-architecture.md). Runs
against the container e2e/image/boot.sh started: the image's own systemd on an
ARM64 computer, no network, an empty /meticulous-user, the backend on its
built-in ESP32 emulator. Each check prints one line and goes into a Markdown
table (--summary); the exit status is 1 when one fails.

Usage: sudo e2e/image/check_image.py --rootfs DIR --image CHANNEL
           [--versions images/<channel>.versions.sh | config.sh] [--bundle emmc-bundle.raucb]
           [--summary FILE] [--report FILE]
"""

import argparse
import ast
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

MACHINE = "image"
HERE = Path(__file__).resolve().parent

# The services a machine needs to work that need no hardware of their own.
SERVICES = ("meticulous-backend", "meticulous-watcher", "nginx")
UNIT_DIRS = ("etc/systemd/system", "usr/lib/systemd/system", "lib/systemd/system")
SMOKE_REPORT_UNIT = "meticulous-smoke-report.service"
BASE_DEBS = "opt/meticulous-base-debs"
APP_UPDATE_TOOL = "/usr/local/bin/meticulous-app-update"
APP_UPDATE_STATE = "var/lib/meticulous-app-update"


def leader() -> str:
    return subprocess.run(
        ["machinectl", "show", MACHINE, "-p", "Leader", "--value"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def inside(*command: str, timeout: float = 60) -> subprocess.CompletedProcess:
    """Run a command in the image, as root, with the image's own files."""
    return subprocess.run(
        ["nsenter", "--target", leader(), "--all", "--", *command],
        capture_output=True, text=True, timeout=timeout,
    )


def get(url: str, timeout: float = 5) -> tuple[int, str]:
    """An HTTP GET from inside the image's network (it has no other)."""
    script = (
        "import sys, urllib.request, urllib.error\n"
        "try:\n"
        f"    r = urllib.request.urlopen({url!r}, timeout={timeout})\n"
        "    print(r.status); print(r.read().decode(errors='replace'))\n"
        "except urllib.error.HTTPError as e:\n"
        "    print(e.code); print(e.read().decode(errors='replace'))\n"
    )
    done = inside("/usr/bin/python3", "-c", script, timeout=timeout + 10)
    if done.returncode != 0:
        return 0, done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "no answer"
    status, _, body = done.stdout.partition("\n")
    return int(status), body


def until(predicate, timeout_s: float, every_s: float = 2):
    """Poll `predicate` until it returns something truthy; its last answer."""
    deadline = time.monotonic() + timeout_s
    while True:
        answer = predicate()
        if answer or time.monotonic() > deadline:
            return answer
        time.sleep(every_s)


def machine_only_units() -> dict[str, str]:
    """Units that fail here only because the machine's hardware or network is missing."""
    units = {}
    for line in (HERE / "machine-only-units.txt").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            unit, _, reason = line.partition(" ")
            units[unit] = reason.strip()
    return units


# ---- the checks -----------------------------------------------------------------
# Each returns (ok, what it saw). ok is None for what is only reported.


def check_boots(args):
    done = inside("systemctl", "is-system-running", "--wait", timeout=600)
    state = done.stdout.strip()
    return state in ("running", "degraded"), f"systemd reached `{state}`"


def check_failed_units(args):
    done = inside("systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager")
    failed = sorted(line.split()[0] for line in done.stdout.splitlines() if line.strip())
    allowed = machine_only_units()
    unexpected = [u for u in failed if not any(re.fullmatch(pattern, u) for pattern in allowed)]
    expected = [u for u in failed if u not in unexpected]
    seen = f"unexpected: {', '.join(unexpected) or 'none'}; need the machine: {', '.join(expected) or 'none'}"
    return not unexpected, seen


def check_services(args):
    def states():
        answer = {s: inside("systemctl", "is-active", s).stdout.strip() for s in SERVICES}
        return answer if all(v == "active" for v in answer.values()) else None

    answer = until(states, 120) or {s: inside("systemctl", "is-active", s).stdout.strip() for s in SERVICES}
    return all(v == "active" for v in answer.values()), ", ".join(f"{s} {v}" for s, v in answer.items())


def check_backend_api(args):
    def settings():
        status, body = get("http://127.0.0.1:8080/api/v1/settings")
        return (status, body) if status == 200 else None

    answer = until(settings, 180, 3)
    if not answer:
        status, body = get("http://127.0.0.1:8080/api/v1/settings")
        return False, f"/api/v1/settings answered {status}: {body[:200]}"
    status, body = get("http://127.0.0.1:8080/api/v1/smoke-validation")
    smoke = json.loads(body) if status == 200 else {}
    ok = smoke.get("backend_initialized") is True
    return ok, f"settings 200; smoke-validation {status}: backend_initialized={smoke.get('backend_initialized')}"


def check_nginx_routes(args):
    # / is the web app, /api the backend, /health the watcher.
    routes = {path: get(f"http://127.0.0.1{path}")[0] for path in ("/", "/api/v1/settings", "/health/status")}
    ok = all(status == 200 for status in routes.values())
    return ok, ", ".join(f"{p} {s}" for p, s in routes.items())


def check_identity(args):
    channel = (args.rootfs / "opt/image-build-channel").read_text().strip()
    version = (args.rootfs / "opt/image-build-version").read_text().strip()
    ok = channel == args.image and version.endswith(f"-{args.image}")
    return ok, f"/opt/image-build-channel `{channel}`, /opt/image-build-version `{version}`"


def summary_components(rootfs: Path) -> dict[str, dict[str, str]]:
    """What /opt/summary.txt says each component was built from."""
    components, name = {}, None
    for line in (rootfs / "opt/summary.txt").read_text(errors="replace").splitlines():
        if m := re.fullmatch(r"## (.+) ##", line.strip()):
            name = m.group(1)
            components[name] = {}
        elif name and (m := re.match(r"(Branch|Commit): (\S+)", line)):
            components[name].setdefault(m.group(1).lower(), m.group(2))
    return components


def pinned(versions: Path) -> dict[str, dict[str, str]]:
    """What images/<channel>.versions.sh, or config.sh for nightly, asks for:
    {component: {branch, rev}}. config.sh aligns its values after `export`."""
    pins = {}
    for m in re.finditer(r'^export[ \t]+(\w+?)_(BRANCH|REV)="([^"]*)"', versions.read_text(), re.M):
        pins.setdefault(m.group(1).lower().replace("_", "-"), {})[m.group(2).lower()] = m.group(3)
    return pins


def check_versions(args):
    if not args.versions:
        return None, "no versions.sh given"
    built = summary_components(args.rootfs)
    problems, unrecorded = [], []
    for component, pin in pinned(args.versions).items():
        got = built.get(component)
        if got is None:
            # generate-build-info.sh records a fixed list of components, and
            # config.sh declares a few more (mwifiex, mlanutl, dash, mobile).
            unrecorded.append(component)
            continue
        if "branch" in pin and got.get("branch") != pin["branch"]:
            problems.append(f"{component}: branch `{got.get('branch')}`, pinned `{pin['branch']}`")
        rev = pin.get("rev", "HEAD")
        if rev != "HEAD" and not (got.get("commit") or "").startswith(rev):
            problems.append(f"{component}: commit `{(got.get('commit') or '')[:12]}`, pinned `{rev[:12]}`")
    empty = sorted(c for c, info in built.items() if not info)
    seen = "; ".join(problems) or f"{len(built)} components as {args.versions.name} pins them"
    if unrecorded:
        seen += f" (not in /opt/summary.txt, so not checked: {', '.join(sorted(unrecorded))})"
    if empty:
        seen += f" (no branch or commit recorded: {', '.join(empty)})"
    return not problems, seen


def check_firmware(args):
    folder = args.rootfs / "opt/meticulous-firmware/esp32-s3"
    missing = [f for f in ("bootloader.bin", "partitions.bin", "boot_app0.bin", "firmware.bin") if not (folder / f).is_file()]
    if missing:
        return False, f"missing in /opt/meticulous-firmware/esp32-s3: {', '.join(missing)}"
    found = re.search(rb"\d+\.\d+\.\d+-\d+-g([0-9a-f]{7,})", (folder / "firmware.bin").read_bytes())
    commit = summary_components(args.rootfs).get("firmware", {}).get("commit", "")
    if not found:
        return False, "firmware.bin carries no version string"
    version = found.group(0).decode()
    return commit.startswith(found.group(1).decode()), f"firmware.bin `{version}`, built from `{commit[:12]}`"


def app_lock_differences(lock: dict, installed: dict[str, list], image: dict[str, str]) -> list[str]:
    """Where /opt/app-lock.json and the image disagree. `installed` is
    {package: [version, architecture]}, None for a package dpkg has not installed."""
    differences = [
        f"image {key} `{lock.get('image', {}).get(key)}`, the image says `{value}`"
        for key, value in image.items()
        if lock.get("image", {}).get(key) != value
    ]
    for package, entry in lock.get("apps", {}).items():
        got = installed.get(package)
        if entry.get("packaged") and got != [entry.get("version"), entry.get("architecture")]:
            differences.append(f"{package}: lockfile `{entry.get('version')}`, dpkg `{got[0] if got else 'not installed'}`")
        elif not entry.get("packaged") and got:
            differences.append(f"{package}: not packaged in the lockfile, dpkg `{got[0]}`")
    return differences


def check_app_lock(args):
    # Reported only, for now: the lockfile does not decide anything yet, so
    # nothing about it may fail the run either.
    try:
        return compare_app_lock(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return None, f"WARNING: /opt/app-lock.json could not be compared to the image: {error!r}"


def compare_app_lock(args):
    lock_file = args.rootfs / "opt/app-lock.json"
    if not lock_file.is_file():
        return None, "no /opt/app-lock.json"
    lock = json.loads(lock_file.read_text())
    installed = {}
    for package in lock.get("apps", {}):
        done = inside("dpkg-query", "--show", "--showformat=${Version} ${Architecture} ${db:Status-Status}", package)
        fields = done.stdout.split() if done.returncode == 0 else []
        installed[package] = fields[:2] if fields[2:] == ["installed"] else None
    # make-rootfs.sh writes null for a file the build did not have.
    image = {
        key: file.read_text().strip() or None if file.is_file() else None
        for key, file in (
            ("channel", args.rootfs / "opt/image-build-channel"),
            ("version", args.rootfs / "opt/image-build-version"),
        )
    }
    differences = app_lock_differences(lock, installed, image)
    if differences:
        return None, "WARNING: " + "; ".join(differences)
    plain = sorted(package for package, entry in lock["apps"].items() if not entry.get("packaged"))
    seen = f"{len(lock['apps']) - len(plain)} apps installed from the packages /opt/app-lock.json lists"
    if plain:
        seen += f" (without a package: {', '.join(plain)})"
    return True, seen


def sha256_of(file: Path) -> str:
    digest = hashlib.sha256()
    with file.open("rb") as content:
        for chunk in iter(lambda: content.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def base_debs_state(rootfs: Path):
    """Whether the image keeps the packages it was built with, which is what
    lets it take app updates, and what was seen: (True, ...) all of them, as
    its lockfile lists them; (None, why) none, as an image with an app that
    has no package; (False, what is wrong) some, or not the ones listed."""
    folder = rootfs / BASE_DEBS
    if not folder.is_dir():
        return None, f"no /{BASE_DEBS}: this image takes no app updates"
    kept = {file.name for file in folder.glob("*.deb")}
    kept_lock_file = folder / "app-lock.json"
    try:
        kept_lock = json.loads(kept_lock_file.read_text())
        apps = kept_lock["apps"]
        packaged = {package: entry for package, entry in apps.items() if entry.get("packaged")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        # With no package kept nothing depends on it; with some, it is what says which.
        return (False if kept else None), f"/{BASE_DEBS}/app-lock.json could not be read: {error!r}"
    revision = apps.get("meticulous-backend", {}).get("db_revision")
    has_revision = isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{12}", revision) is not None

    if not kept:
        plain = sorted(set(apps) - set(packaged))
        if plain:
            why = f"without a package: {', '.join(plain)}"
        elif not has_revision:
            why = "the backend's package does not state its database revision"
        else:
            why = "the build kept none of them"
        return None, f"no package kept, this image takes no app updates ({why})"

    problems = []
    image_lock_file = rootfs / "opt/app-lock.json"
    if not image_lock_file.is_file() or image_lock_file.read_bytes() != kept_lock_file.read_bytes():
        problems.append(f"/opt/app-lock.json is not /{BASE_DEBS}/app-lock.json")
    listed = set()
    for package, entry in apps.items():
        if package not in packaged:
            problems.append(f"{package} has no package")
            continue
        name = f"{package}_{entry.get('version')}_{entry.get('architecture')}.deb"
        listed.add(name)
        if name not in kept:
            problems.append(f"{name} is missing")
        elif (folder / name).stat().st_size != entry.get("size"):
            problems.append(f"{name} is {(folder / name).stat().st_size} bytes, the lockfile says {entry.get('size')}")
        elif sha256_of(folder / name) != entry.get("sha256"):
            problems.append(f"{name} does not have the sha256 the lockfile says")
    if kept - listed:
        problems.append(f"not in the lockfile: {', '.join(sorted(kept - listed))}")
    if not has_revision:
        problems.append(f"the backend's database revision is `{revision}`, not 12 hexadecimal digits")
    if problems:
        return False, "; ".join(problems)
    return True, f"{len(listed)} packages in /{BASE_DEBS}, each with the size and sha256 of its lockfile; database revision `{revision}`"


def check_base_debs(args):
    return base_debs_state(args.rootfs)


def check_no_app_update_state(args):
    # The tool makes this folder, and the token in it, the first time it runs
    # on a machine: a rootfs without one is how it knows the rootfs is new and
    # what it remembers of that slot is about another. An image that brought
    # its own would never look new.
    state = args.rootfs / APP_UPDATE_STATE
    if state.exists() or state.is_symlink():
        return False, f"/{APP_UPDATE_STATE} is in the image"
    return True, f"no /{APP_UPDATE_STATE}: a machine makes its own"


def expected_capable(rootfs: Path):
    """What the tool must say of this image; None when the image is wrong
    about its own packages and there is nothing right to compare with."""
    kept, _ = base_debs_state(rootfs)
    if kept is not True:
        return None if kept is False else False
    lock = json.loads((rootfs / BASE_DEBS / "app-lock.json").read_text())
    version_file = rootfs / "opt/image-build-version"
    version = version_file.read_text().strip() if version_file.is_file() else ""
    # An app release is made for one platform version: an image that does not
    # know its own takes none.
    return bool(version) and lock.get("image", {}).get("version") == version


def check_app_update_tool(args):
    if not (args.rootfs / APP_UPDATE_TOOL.lstrip("/")).is_file():
        return None, f"no {APP_UPDATE_TOOL}"
    state = args.rootfs / APP_UPDATE_STATE
    had_state = state.exists()
    done = inside("/usr/bin/python3", "-I", APP_UPDATE_TOOL, "status", "--json")
    if done.returncode != 0:
        return False, f"`status --json` exited {done.returncode}: {(done.stderr.strip() or done.stdout.strip())[-300:]}"
    try:
        status = json.loads(done.stdout)
    except ValueError:
        return False, f"`status --json` did not print JSON: {done.stdout.strip()[-300:]}"
    capable = status.get("capable") if isinstance(status, dict) else None
    if not isinstance(capable, bool):
        return False, f"`status --json` has no `capable`: {done.stdout.strip()[-300:]}"
    if state.exists() and not had_state:
        return False, f"`status` wrote /{APP_UPDATE_STATE}, and it must write nothing"

    expected = expected_capable(args.rootfs)
    seen = f"`status --json` exited 0, capable `{str(capable).lower()}`"
    if expected is None:
        return True, f"{seen} (not compared: the packages the image keeps are wrong)"
    # The tool takes its slot from the kernel command line, which is this
    # computer's here: without one it may say it is not capable whatever the image has.
    if status.get("slot") is None and capable is False and expected:
        return True, f"{seen} without a slot (the image keeps its packages; not compared, there is no rauc.slot here)"
    return capable == expected, f"{seen}, the image {'keeps' if expected else 'does not keep'} what an app update needs"


def check_update_channel(args):
    # ota.py: a machine that boots an image it has not run before (a new one,
    # or one just updated) follows that image's channel.
    expected = args.image

    def channel():
        done = inside("cat", "/etc/hawkbit/channel")
        return done.stdout.strip() if done.stdout.strip() == expected else None

    got = until(channel, 60) or inside("cat", "/etc/hawkbit/channel").stdout.strip()
    return got == expected, f"/etc/hawkbit/channel `{got}` on a new machine (expected `{expected}`)"


def check_rauc_bundle(args):
    if not args.bundle:
        return None, "no bundle given"
    # Not under /run: the image mounts its own tmpfs there and would hide it.
    shutil.copy(args.bundle, args.rootfs / "var/tmp/validation-bundle.raucb")
    conf = (args.rootfs / "etc/rauc/system.conf").read_text()
    compatible = re.search(r"^compatible=(.+)$", conf, re.M).group(1).strip()
    keyring = re.search(r"^path=(.+)$", conf.split("[keyring]", 1)[1], re.M).group(1).strip()
    done = inside("rauc", "info", "--output-format=json", "/var/tmp/validation-bundle.raucb", timeout=180)
    if done.returncode != 0:
        print(f"rauc info exited {done.returncode}", "--- stdout", done.stdout, "--- stderr", done.stderr, sep="\n", flush=True)
        errors = [line for line in done.stderr.splitlines() if "rauc-Message" not in line and line.strip()]
        return False, f"the image's rauc refuses this build's bundle: {' / '.join(errors)[-300:] or done.stderr.strip()[-300:]}"
    info = json.loads(done.stdout)
    ok = info.get("compatible") == compatible
    return ok, f"signature verified with `{keyring}`; bundle compatible `{info.get('compatible')}`, image `{compatible}`"


def check_dial(args):
    binary = args.rootfs / "usr/bin/meticulous-dial-qt"
    if not binary.is_file():
        return False, "/usr/bin/meticulous-dial-qt missing"
    head = binary.read_bytes()[:20]
    arm64 = head[:4] == b"\x7fELF" and head[18:20] == b"\xb7\x00"
    qml = (args.rootfs / "usr/share/meticulous-dial-qt/qml/main.qml").is_file()
    state = inside("systemctl", "is-active", "meticulous-dial").stdout.strip()
    return arm64 and qml, (
        f"ARM64 binary installed: {arm64}; QML installed: {qml}; service `{state}` "
        "(it needs the machine's DRM device)"
    )


def python_units(rootfs: Path) -> dict[str, list[str]]:
    """The image's units whose ExecStart runs a Python interpreter: {unit: command}."""
    units, folders = {}, set()
    for folder in UNIT_DIRS:
        path = (rootfs / folder).resolve()
        # lib is usr/lib on a merged /usr; never follow a link out of the image.
        if path in folders or not path.is_dir() or not path.is_relative_to(rootfs.resolve()):
            continue
        folders.add(path)
        for unit in sorted(path.glob("*.service")):
            # A link is an alias or a mask, and may point outside the image.
            if unit.name in units or unit.is_symlink():
                continue
            for line in unit.read_text(errors="replace").splitlines():
                key, _, value = line.strip().partition("=")
                command = shlex.split(value.lstrip("-@:+!")) if key == "ExecStart" else []
                if command and re.fullmatch(r"python3[.\d]*", Path(command[0]).name):
                    units[unit.name] = command
    return units


def imported_modules(script: Path) -> list[str]:
    """Every module a Python file imports, also inside functions, where an
    import fails only when that function runs."""
    modules = set()
    for node in ast.walk(ast.parse(script.read_text(), str(script))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
    return sorted(modules)


IMPORT_PROBE = """\
import importlib, json, sys
failed = {}
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except Exception as error:
        failed[name] = f"{type(error).__name__}: {error}"
print(json.dumps(failed))
"""


def unit_script(command: list[str]) -> str:
    """The script a unit's Python command runs: what follows the interpreter
    and its options, as in `python3 -I /usr/local/bin/script`."""
    return next((argument for argument in command[1:] if not argument.startswith("-")), "")


def check_python_imports(args):
    # /opt/meticulous-venv/bin/python3 was the Python backend's virtualenv; on
    # images with the Rust backend it is the image's own python3, and the smoke
    # report's Sentry alert died on `import sentry_sdk` inside a function that
    # runs only when the Dial fails. Each module is imported here with the
    # interpreter the unit runs. Only this repository's scripts (make-rootfs.sh
    # copies scripts/ to /usr/local/bin): a packaged script may guard an
    # optional import, which this would count as missing.
    problems, fine = [], []
    for unit, command in python_units(args.rootfs).items():
        interpreter, script = command[0], unit_script(command)
        if not script.startswith("/usr/local/bin/"):
            continue
        modules = imported_modules(args.rootfs / script.lstrip("/"))
        done = inside(interpreter, "-I", "-c", IMPORT_PROBE, *modules)
        if done.returncode != 0:
            problems.append(f"{unit}: `{interpreter}` did not run: {done.stderr.strip()[-200:]}")
        elif failed := json.loads(done.stdout.strip().splitlines()[-1]):
            missing = ", ".join(f"`{name}` ({error})" for name, error in failed.items())
            problems.append(f"{unit}: {missing} with `{interpreter}`")
        else:
            fine.append(f"{unit} ({len(modules)} modules, `{interpreter}`)")
    if not problems and not fine:
        return None, "no unit runs a Python script from scripts/"
    return not problems, "; ".join(problems) or "all import: " + ", ".join(fine)


# Sentry, as far as the smoke report can tell, on the image's loopback (the
# image has no other network). It runs the command it is given with the
# report's DSN pointing at itself and prints what it received.
SENTRY_STAND_IN = """\
import http.server, json, subprocess, sys, threading

received = []


class Sentry(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"path": self.path, "body": body.decode("utf-8", "replace")})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sentry)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_address[1]
env = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "METICULOUS_SMOKE_SENTRY_DSN": f"http://public@127.0.0.1:{port}/8",
}
done = subprocess.run(sys.argv[1:], env=env, capture_output=True, text=True, timeout=240)
print(json.dumps({"returncode": done.returncode, "stderr": done.stderr[-3000:], "received": received}))
"""


def check_smoke_report_sentry(args):
    # What a machine whose Dial never shows its home screen sends: the Dial
    # cannot start here, and its home-screen marker is removed besides. The
    # report runs as its unit runs it, with a short wait for the checks; its
    # publish to hawkBit fails without a network, which is not checked here.
    command = python_units(args.rootfs).get(SMOKE_REPORT_UNIT)
    if command is None:
        return False, f"no {SMOKE_REPORT_UNIT} running a Python script"
    inside("rm", "-f", "/run/meticulous-dial-home-ready", "/run/meticulous-smoke-dial-sentry-reported")
    done = inside("/usr/bin/python3", "-I", "-c", SENTRY_STAND_IN, *command, "--timeout", "5", timeout=300)
    if done.returncode != 0:
        return False, f"the Sentry stand-in did not run: {done.stderr.strip()[-300:]}"
    result = json.loads(done.stdout.strip().splitlines()[-1])

    events = []
    for request in result["received"]:
        lines = request["body"].split("\n")
        try:
            item, event = json.loads(lines[1]), json.loads(lines[2])
        except (IndexError, ValueError):
            continue
        if request["path"].partition("?")[0] == "/api/8/envelope/" and item.get("type") == "event":
            events.append(event)
    if len(events) != 1:
        said = [line for line in result["stderr"].splitlines() if "Sentry" in line] or result["stderr"].splitlines()[-3:]
        return False, (
            f"Sentry got {len(events)} events ({len(result['received'])} requests); "
            f"the report said: {' / '.join(said)[-300:] or 'nothing'}"
        )

    tags = events[0].get("tags", {})
    return tags.get("dial_home_ready") == "false", (
        f"Sentry got `{events[0].get('message', {}).get('formatted')}`: "
        f"dial_home_ready={tags.get('dial_home_ready')}, "
        f"serial `{tags.get('serial', '')}` ({tags.get('machine_identity_source')})"
    )


CHECKS = [
    ("The image boots", check_boots),
    ("No service fails, except what needs the machine", check_failed_units),
    ("Backend, watcher and nginx are running", check_services),
    ("The backend answers", check_backend_api),
    ("nginx routes the web app, the API and /health", check_nginx_routes),
    ("The image is the channel it was built for", check_identity),
    ("Every component as images/<channel>.versions.sh, or config.sh for nightly, pins it", check_versions),
    ("It carries the firmware it was built with", check_firmware),
    ("Every app is the package its lockfile lists", check_app_lock),
    ("The image keeps the packages its lockfile lists", check_base_debs),
    ("The image has no app update state of its own", check_no_app_update_state),
    ("The app update tool runs", check_app_update_tool),
    ("A new machine follows its image's update channel", check_update_channel),
    ("Its RAUC accepts this build's update bundle", check_rauc_bundle),
    ("The Dial is installed", check_dial),
    ("Every module the image's Python units import is there", check_python_imports),
    ("A Dial that does not reach its home screen is reported to Sentry", check_smoke_report_sentry),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rootfs", type=Path, required=True)
    parser.add_argument("--image", required=True, help="the channel the image was built for")
    parser.add_argument("--versions", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    results = []
    for title, check in CHECKS:
        try:
            ok, seen = check(args)
        except Exception as error:  # a check that cannot run is a failure, said plainly
            ok, seen = False, f"{type(error).__name__}: {error}"
        mark = {True: "ok", False: "FAIL", None: "--"}[ok]
        print(f"[{mark}] {title}: {seen}", flush=True)
        results.append({"check": title, "ok": ok, "seen": seen})

    failed = [r for r in results if r["ok"] is False]
    if args.summary:
        icon = {True: "✅", False: "❌", None: "➖"}
        lines = [
            f"## The `{args.image}` image boots and is what the build says",
            "",
            "Informative for now: it does not block the upload to hawkBit.",
            "",
            "| | Check | What it saw |",
            "|---|---|---|",
            *(f"| {icon[r['ok']]} | {r['check']} | {r['seen'].replace('|', '/')} |" for r in results),
        ]
        with args.summary.open("a") as summary:
            summary.write("\n".join(lines) + "\n")
    if args.report:
        args.report.write_text(json.dumps(results, indent=1))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
