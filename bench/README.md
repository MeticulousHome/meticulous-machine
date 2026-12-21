# App bundle bench checks

An app bundle is a signed RAUC bundle that carries app packages and installs them
through a full custom handler instead of writing a rootfs to the other slot. Before
any machine-side code was written, three assumptions of that design were checked here.
Check 4 is the bench procedure for the machine-side code itself.

| Check | Assumption | Script |
|---|---|---|
| 1 | A handler bundle leaves slot status and the U-Boot boot counters untouched | `check-handler-bundle.sh` |
| 2 | hawkBit serves full images and app releases from two filters, and a "required migration step" keeps a pending full image (filter auto-assignment only, see "What it does not cover") | `hawkbit-filter-check.py` |
| 3 | Every app package installs cleanly over a newer version of itself, and its service comes back | `check-deb-downgrade.sh` |
| 4 | An app bundle delivered by USB is staged, applied, refused or rolled back as designed, through every trigger and through a power loss | `check-app-bundle.sh` |

All scripts run on a developer Mac (bash 3.2, python3, `ssh`, `gh`). Checks 1, 3 and 4
talk to one bench machine as root over ssh. Check 2 talks to a hawkBit server and
needs no machine. Results go to `bench-results/`, which git ignores.

None of the scripts changes a value of the boot environment or marks a slot. Checks 1
to 3 never reboot a machine. Check 4 does, in the five scenarios that are about a
reboot or a power loss, and only when it is started with `--allow-reboot`. What the
checks do cause, indirectly:

- Check 3 restarts the backend and the watcher, and every such restart also restarts
  `meticulous-rauc.service`, which runs `rauc status mark-good` for the booted slot: about
  six times per run. The two U-Boot environment files are rewritten with the same values.
- Check 1 makes RAUC emit its `Completed` signal. The backend reads that as an OS update:
  after either test bundle the Dial shows "Update Complete" in the quick settings until
  the backend restarts, and the backend runs `umount /mnt/possible_updater; rm -r
  /mnt/possible_updater`. The compared items do not show this; the snapshot records
  `os-update-status.txt` and `backend-journal.txt` for it. An app bundle would be announced
  the same way, which was an input for the design: check 4 expects no "Update Complete"
  after one (scenarios 1 and 5).
- Checks 1 and 3 stop `rauc-hawkbit-updater` while they run and start it again at the end.
- Check 4 installs app releases, restarts backend, Dial and watcher many times, and
  leaves the machine on its base release when it ran to its end. See its own section.

## Before you start

- Use a bench machine, not one somebody makes coffee with. Check 3 restarts the
  backend, the watcher and the Dial several times.
- ssh must be enabled on the machine (Settings > Advanced on the Dial). The scripts
  open one shared connection, so the root password is asked once at most.
- Run checks 1, 3 and 4 well away from 03:00 machine time: `meticulous-restart.timer`
  restarts the backend and the Dial then, and on an image with the app update tool it
  starts the apply step first. Checks 3 and 4 start nothing between 02:40 and 03:10.
- No update may be running: the checks stop if `/tmp/updating` exists or RAUC is busy.
- Wait until the machine has finished booting. `meticulous-rauc.service` must have
  run, otherwise the boot counter of the current boot is still one short.

## Check 1: handler bundle

### 1. Build the two test bundles in CI

The signing key only exists in CI, so the bundles are built there:

```sh
git push origin HEAD:bench/handler-bundle
gh run watch -R MeticulousHome/meticulous-machine \
  "$(gh run list -R MeticulousHome/meticulous-machine --workflow build-test-handler-bundle.yml -L 1 --json databaseId -q '.[0].databaseId')"
gh run download -R MeticulousHome/meticulous-machine -n handler-test-bundles -D bench-results/bundles \
  "$(gh run list -R MeticulousHome/meticulous-machine --workflow build-test-handler-bundle.yml -L 1 --json databaseId -q '.[0].databaseId')"
```

Once the workflow file is on the default branch, `gh workflow run build-test-handler-bundle.yml`
works as well. The workflow uploads nothing to hawkBit. It signs with the same key
and the same rauc package as the EMMC bundle. The rauc package is installed as root
in the job that signs, so it is only taken from a successful image build ("Build
image") of `nightly`, `beta` or `stable` in this repository: the newest that still has
its `rauc` artifact, or the run given as `rauc-run-id`, which has to pass the same
test. The job fails if that package is not RAUC 1.12, and it fetches the signing key
only after everything else is installed and tested.

The artifact holds `rauc_meticulous_handlertest_ok_<version>.raucb` and
`rauc_meticulous_handlertest_fail_<version>.raucb`. Their manifest has a `[handler]`
section and no `[image.*]`. The handler is `handler-test/handler.sh`: it logs its
arguments and `RAUC_*` environment, writes `/meticulous-user/handler-test/last-run.txt`
and exits 0 (`ok`) or 42 (`fail`). It does nothing else.

### 2. Run the check

```sh
bench/check-handler-bundle.sh <ip> \
  bench-results/bundles/rauc_meticulous_handlertest_ok_*.raucb \
  bench-results/bundles/rauc_meticulous_handlertest_fail_*.raucb
```

The script refuses any file that is not a handler test bundle, and it asks the
machine's `rauc info` to confirm the bundle has no image and no hook before it
installs it. It stops `rauc-hawkbit-updater` for the duration, because a real
deployment arriving in the middle would write the other slot, and starts it again
at the end. It removes the copied bundles and the marker when it exits.

`rauc-hawkbit-updater.service` may only start five times in 20000 s. Do not run the
check more than four times in a row on one machine without a reboot, or pass
`--keep-updater` on a machine that cannot receive a deployment.

`bench/snapshot-state.sh <ip> <outdir>` takes the same snapshot on its own. It only
reads. A snapshot has to hold real data: the script fails if a compared item is missing,
empty or the output of a failed command, if a boot counter is missing, if `rauc status`
does not list two rootfs slots or if a slot's superblock could not be read. The check
stops on such a snapshot before it installs anything, because two probes that fail the
same way would otherwise compare as "unchanged". `snapshot-state.sh --validate <outdir>`
runs that test on a snapshot taken earlier.

The check installs with `rauc install` over ssh. A USB stick is not the same path, and
what it leaves depends on the image. On an image whose USB script knows app bundles
(`app_bundle.sh` is installed beside it), `media_rauc_install.sh` takes every signed
bundle without an image for an app bundle, and a handler test bundle is one. It stops
`rauc-hawkbit-updater` and creates `/tmp/updating` for the install and sends no
`RecoveryUpdate`. After the `ok` bundle it removes the flag and restarts the updater, and
its log says "app bundle staged, no reboot needed", although nothing is staged: the test
handler is not the app update tool. After the `fail` bundle it reports the failure
(`UpdateFailed`, with RAUC's `LastError` line and the kind `app`), removes the flag and
restarts the updater. A backend that knows that kind ends the OS update status at `IDLE`,
after a short `FAILED` and `COMPLETE`; an older one leaves it at `FAILED`. No check
asserts that reset: look at `GET /api/v1/machine/OS_update_status` after the `fail`
bundle by stick. Nothing is left to undo either way. On an older image the script takes the
bundle for a full image: it announces a recovery update, and after the `ok` bundle it
leaves the flag and the stopped updater until a reboot, so reboot there or run
`systemctl start rauc-hawkbit-updater; rm /tmp/updating`.

### What PASS looks like

`CHECK 1: PASS`, with every line of the verdict `PASS`:

- `rauc install` exits 0 for the `ok` bundle, and `LastError` is empty.
- `rauc install` fails for the `fail` bundle, and `LastError` names exit code 42.
- The marker carries the variant and the version of the bundle, and the handler's
  lines are in the `rauc` journal.
- `rauc status`, `central.raucs`, `BOOT_ORDER`, `BOOT_A_LEFT`, `BOOT_B_LEFT`, the whole
  `fw_printenv` output and the two environment files are identical before and after.
- The kernel command line and the boot id are the same, the slot filesystems were not
  written, no mount is left, no unit changed state and no reboot is scheduled.

### What a failure means

| Failing item | Meaning for the design |
|---|---|
| `rauc install` of the `ok` bundle fails | RAUC 1.12 does not take a manifest without `[image.*]`, or the handler cannot be executed from the verity mount. The bundle would need a dummy image or another install path. |
| slot status or `central.raucs` changed | RAUC records a handler install against a slot. A later `rauc status` and the hawkBit attributes would show the app bundle as the slot's image. |
| `BOOT_ORDER` or a `BOOT_x_LEFT` changed | A handler bundle can change which slot boots next. App bundles would then need the same reboot handling as a full image, which defeats their purpose. |
| environment files rewritten, values equal | Something ran `rauc status mark-good` during the check. Harmless by itself; look at `unit-states.txt` for what restarted `meticulous-rauc.service`. |
| a mount is left behind | RAUC did not unmount the bundle after the handler. The next install would fail. |
| `fail` bundle changes state, or RAUC is not idle afterwards | A failing handler is not a clean failure. The real handler could then not rely on RAUC to report it, and needs its own guard. |
| a unit changed state or failed | The install path has a side effect outside RAUC; the diff names the unit. |

## Check 2: hawkBit filters

The check creates one simulated target and plays it through the design: it reports an
old platform, gets the full image from the "not on the platform" filter, gets an app
release assigned on top while the full image is pending, installs both, reports the new
platform and gets the app release of the "on the platform" filter. A control run with a
full image that is not a required migration step shows that the flag is what protects.

It is meant for the production server, on a channel of its own:

- The channel must be a `bench-*` name. `nightly`, `beta`, `stable` and any name that
  contains one of them are refused before a single request is sent.
- Every object it creates is named `bench-appbundle-*`. Every write goes through one
  function that refuses anything else: other targets, objects it did not create, tenant
  settings, rollouts.
- Both filters name the simulated target by `controllerId`, and before each filter write
  the server is asked which targets the queries match, with and without that term.
- It never runs `misc/hawkbit-upload.py` and uploads no bundle; the distribution sets
  carry a dummy text artifact.
- The simulated target only answers actions for distribution sets this run created. If
  any other action appears on it (a production filter or rollout that reaches it), the
  run stops with `ABORTED`, sends no feedback for it, and the cleanup cancels it.
- It talks https on every port and follows no redirect. `--insecure-http` is only
  accepted for a server on localhost.

```sh
# Typed, not pasted into a command: it stays out of the shell history.
read -rs HAWKBIT_PASSWORD && export HAWKBIT_PASSWORD

# 1. Read only: tenant configuration, leftovers, and the plan.
bench/hawkbit-filter-check.py --host hawkbit.meticulousespresso.com --user <user>

# 2. The check. Deletes everything it created when it ends.
bench/hawkbit-filter-check.py --host hawkbit.meticulousespresso.com --user <user> --execute

# 3. Only if a run was killed: delete everything named bench-appbundle-*.
bench/hawkbit-filter-check.py --host hawkbit.meticulousespresso.com --user <user> --cleanup
```

The simulated target authenticates with its own target token. If the tenant has target
token authentication switched off, the script stops and says so; it does not change the
setting. `HAWKBIT_GATEWAY_TOKEN` lets it use the gateway token instead.

Step 12 waits five minutes for the reconciler (`--reconciler-wait 0` skips the wait).
Step 14 cancels a flagged full image the way `misc/hawkbit-upload.py` does for every
target of a channel on each upload: `DELETE` of the action, then `DELETE ...?force=true`.

If a delete fails at the end, the script names what is left and exits non-zero; run
`--cleanup`.

### What PASS looks like

`CHECK 2: PASS (filter auto-assignment and manual assignment only; ...)` and "nothing
named bench-appbundle-* is left on the server". The steps that carry the answers:

- Step 3: a machine that reports no `installed_version` is not matched by the `!=` term
  of the platform filter. This is how hawkBit treats a missing attribute, so the
  "not on the platform" side needs its own term for such machines:
  `attribute.installed_version =is= null` matches them.
- Step 9: the full image action stays open and is not being cancelled, but the machine
  is offered the newer app release, not the full image. hawkBit offers the newest
  assignment first, so the installer's platform check is what stops an app release on
  the wrong platform; the flag only keeps the full image from being cancelled.
- Step 11: after the target reports the new platform, it leaves the platform filter,
  enters the app filter, and hawkBit assigns the app release on its own.
- Step 13: without the flag, the same app release does cancel the pending full image.
  The action goes to cancelling and the app release is offered; the machine gets no
  cancel link while a newer assignment is open.

The expectations of steps 3, 9 and 13 are what the production server (hawkBit 1.0.3)
did on 2026-12-04, not what the design first assumed.

- Step 14: the upload script's cancel removes the flagged full image. The flag is only
  read when a new assignment overrides older actions, not on an explicit cancel. So a
  PASS here is a finding against the current upload path: an app release upload must
  skip or scope `deleteAllActionsForChannel`, or it cancels the pending full image the
  flag was meant to keep. The script prints this under "For the design".

Step 12 is reported as `INFO`. It shows whether the reconciler assigns a release the
target has had before; hawkBit's own auto-assignment never does. The line names who
created the action and its rollout, if any, so an assignment by the reconciler can be
told from one by hawkBit.

### What it does not cover

A PASS says nothing about these, and the verdict line repeats it:

- Rollouts. Production assigns a release through a rollout with static groups
  (`generate_rollout_groups`); the script creates none and its write guard refuses them.
  Whether an action created by a rollout start leaves a flagged pending action alone,
  and whether a dynamic rollout picks up a machine that changes platform, is open.
- The reconciler. Its source is not in this repository; step 12 only observes it.
- The production auto-assign filter also carries `assignedDS`/`installedDS` terms that
  the bench filters do not have.

### What a failure means

| Failing step | Meaning for the design |
|---|---|
| 3 | The `!=` term matched a machine without `installed_version`. The server treats missing attributes differently from 1.0.3; the extra `=is= null` term may then be redundant. |
| 8 | Auto-assignment did not assign the full image. Check `rollout.approval.enabled` and the confirmation flow in step 0. |
| 9 | First line: the required migration step does not keep a pending full image open on this server. App releases must then not be assigned while a full image is open, which the upload script would have to enforce. Second line: the server offers the older full image first, which is what the design first assumed. |
| 10 | The app release is lost once the full image is finished. |
| 11 | A machine that changes platform is not picked up by the app filter. The two-filter design needs a rollout or a reconciler change. |
| 13 | The control did not cancel either. Step 9 then proves nothing; look at `repository.actions.autoclose.enabled`. |
| 14 | The explicit cancel left the flagged full image open. The upload script's channel-wide cancel would then not remove it; check the server's hawkBit version before relying on that. |
| 12 shows no action | The reconciler is in dry-run or does not manage the filter. A machine that returns to a release it had before stays without it until that changes. |

## Check 3: package downgrade

### 1. Get two builds of the packages

```sh
bench/fetch-debs.sh <newer run id> bench-results/debs-new
bench/fetch-debs.sh <older run id> bench-results/debs-old
```

The run ids are image build runs of this repository. The script lists which app has a
package in the run and fails if a run holds two packages of one app (remove all but one).
Runs before the app packaging have no package for the web app, the plotter and the crash
reporter; build those with `package-app-deb.sh build --version`.

NEW has to be the higher version for `dpkg`, otherwise installing OLD over it is not a
downgrade. Two things stand in the way:

- Backend and watcher packages are always version `0.1.0`, so OLD over NEW is a
  same-version reinstall. To prove a real downgrade for them, build one of the two with a
  bumped `Version` for the bench run.
- Web app, plotter and crash reporter are versioned `<base>+g<sha8>`. Two builds of one
  base version are ordered by commit hash, not by build time. Use builds with different
  base versions; these three packages need a monotonic component (commit count or build
  date) before a version can say upgrade or downgrade. Record this with the results.

To put the machine back afterwards, one of the packages has to be the build the machine
runs. If neither run is the machine's image (`cat /opt/image-build-version`), fetch that
image's run as well and pass it with `--original`.

### 2. Run the check

```sh
bench/check-deb-downgrade.sh <ip> --old bench-results/debs-old --new bench-results/debs-new \
  [--original bench-results/debs-image] [--apps meticulous-dial,meticulous-backend]
```

For each app with a package in both folders: install NEW with `dpkg -i`, check the
service; install OLD over it with `dpkg -i`, check `dpkg` (status `ii`, version,
`dpkg --audit`, `dpkg -V`) and the service; then install the original build again and
check once more. The script prints its plan first and asks before it starts.

The plan refuses, before anything is changed, when:

- an app cannot be put back because none of the packages is the installed build
  (`--no-restore` accepts that those apps stay on the OLD package);
- NEW is older than OLD (the folders are swapped);
- a package declares `Conflicts` or `Breaks` with an installed package, which `dpkg -i`
  would remove or break (the Qt Dial does, against `meticulous-dial-qt`).

It also stops if a folder holds two packages of one app.

The work runs detached on the machine, so a dropped connection cannot leave a package
between two versions. If the connection drops, the log is `/meticulous-user/bench-debs/worker.log`.
The worker stops `rauc-hawkbit-updater` for the run and starts it again when it ends,
however it ends, and tests no further app once an update is running.

When the run ends with a failure, or the worker died, `/meticulous-user/bench-debs` is
NOT removed: it holds the original packages and the only copy of the image's own files.
The end of `worker.log` lists the `dpkg -i`, `cp` and `systemctl restart` commands that
put the machine back. Remove the folder by hand afterwards.

Things to know:

- Builds of one version are told apart by their files, not by `dpkg`'s version.
- The image replaces `/usr/bin/met-config` of the backend package. The check keeps the
  image's file and puts it back after the package steps: also when the restore fails, and
  with `--no-restore`.
- The restore is not judged by the package's files alone. Unit states (`weston`, Dial,
  backend, watcher, `nginx`, `ssh`, updater), the list of all installed packages and the
  unit files under `/etc/systemd/system` are recorded before and compared at the end. A
  difference left by a maintainer script fails the check and is printed.
- An older backend may migrate the history database down. Back up `/meticulous-user/history`
  on a machine whose data matters.
- Every backend or watcher restart also restarts `meticulous-rauc.service`, which may
  start five times in 20000 s. The check clears that counter before each restart. An app
  bundle handler will meet the same limit.
- `meticulous-firmware` is only tested with `--include-firmware`. The check then installs
  and compares files and never restarts the backend, so nothing is flashed. It refuses
  near 03:00, refuses when the installed files cannot be restored, and refuses to restart
  the backend while the firmware files differ from the ones it found.

### What PASS looks like

`CHECK 3: PASS` and a table with `PASS` in the NEW, OLD and RESTORE columns and
`downgrade` in the OLD-WAS-A column of every app. The exit status is 0.

- `CHECK 3: PASS, but only as a same-version reinstall for: ...` (exit 0): nothing failed,
  but for the apps named `dpkg` saw no downgrade. Today that is always backend and watcher.
- `CHECK 3: INCOMPLETE` (exit 2): nothing failed, but an app was not tested as a downgrade:
  it has no package in both folders, is not installed as a package on this image (web app,
  plotter, crash reporter and firmware on images before the app packaging), is the
  firmware without `--include-firmware`, or was an upgrade by commit hash. The verdict
  names them. This is not a pass of assumption 3.
- `CHECK 3: FAIL` (exit 1): see below.

### What a failure means

| Failing column | Meaning for the design |
|---|---|
| NEW | The package does not install with plain `dpkg -i` on a running machine (missing dependency, failing maintainer script), or the service does not come back. An app bundle could not even upgrade this app. |
| DOWNGRADE | The package cannot be installed over a newer version of itself. The handler would need `apt --allow-downgrades`, a remove-then-install, or the package needs fixing before app bundles can roll back. The log line before `STEP FAILED` says which check failed. |
| DOWNGRADE, service check | `dpkg` is content but the older build does not start on the newer data (configuration, database). Rolling back that app needs a data migration story. |
| RESTORE | The machine is not on its original build. The work folder is kept; run the repair commands at the end of the log before using the machine further. |
| "THE MACHINE IS NOT AS FOUND" | A maintainer script of NEW or OLD changed something the restored package does not put back (a disabled unit, a removed package, a unit file). The handler would inherit that side effect on every rollback; the diff names it. Undo it by hand. |
| "the worker died without a verdict" | The worker was killed (reboot, power loss, full disk). A package may be between two versions; read `worker.log` on the machine. |
| "THE BACKEND STARTED A FIRMWARE FLASH" | The firmware files on the machine did not match the ESP32 before the check. Let the flash finish and do not power off. |
| "THE BACKEND HOLDS A FIRMWARE FLASH" | The same, with a backend that holds the flash until the machine rests: idle, not waiting for a purge and no preheat, for two minutes if it was busy. Its boot then purges, also with the piston at the top. Let the flash run, and do not power off. The restore only reports it: the original build holds the flash as before. |

## Check 4: app bundle by USB

The machine side of app updates is one tool, `meticulous-app-update`. It runs as the
handler of an app bundle and stages the release; the apply step
(`meticulous-app-update@<trigger>.service`) installs, verifies and commits it or rolls it
back, started by the backend once the machine rests (`idle`), the 03:00 timer, a boot, or
by hand. The check plays the 19 scenarios below on a bench machine. The assertions run on
the machine, in `remote/app-bundle-worker.sh`; `check-app-bundle.sh` on the Mac delivers
the bundles, pulls the triggers, takes a snapshot before and after every scenario and
compares slot status and boot environment as check 1 does.

### Before you start

On top of the list at the top of this file:

- The machine runs the bench image (`app-update-bench`), installed as a full image by
  USB, so that both the image and its base packages are the ones the bundles were built
  against. `meticulous-app-update status --json` has to say `"capable": true`; the check
  stops otherwise.
- The Dial is running, and somebody can see it: three items are things only a person
  sees. Without a terminal they are reported as not observed.
- One USB stick. Scenarios 1, 5, 12, 17 and 18 are about the stick; the script says
  which file has to be on it, as its only `.raucb` file, and when to plug it. The
  machine installs whatever bundle the stick holds, so keep full image bundles off it.
- For the scenarios that reboot, log in with an ssh key. The script reconnects after
  every boot and would ask for the root password each time.
- Nothing is assigned to the machine in hawkBit. The check leaves
  `rauc-hawkbit-updater` running, because the USB script has to bring it back by
  itself; a full image that arrives during a scenario would be installed and would
  defer every apply until its reboot.

### 1. Build the bundles

The signing key only exists in CI. Every bundle comes from `build-app-bundle.yml`, which
takes an image build of `app-update-bench` as the platform (`base-lock-run-id`) and
packages from a run of that branch (`debs-run-id`). The check finds a bundle by the role
in its release name: `rauc_meticulous_app_bench-<role>[-<anything>].raucb`.

| Role | `release` | `apps` | What else | What it is |
|---|---|---|---|---|
| `r1` | `bench-r1` | `backend` | | the image with another backend |
| `r2` | `bench-r2` | `backend dial` | | `r1` with another Dial; on top of `r1` it changes the Dial only |
| `r3` | `bench-r3` | `backend dial watcher` | | `r2` with another watcher |
| `base` | `bench-base` | none | | no payload: pins exactly what the image pins |
| `platform` | `bench-platform` | `backend` | `base-lock-run-id` of another image build | a release for another platform |
| `dbgate` | `bench-dbgate` | `backend` | `db-revision` `000000000000` | a backend that claims a database revision nobody knows. The gate is asked only when the backend changes, so scenario 6 starts from the image's backend, or from `r1`'s where the bundle has the image's |
| `dbnext` | `bench-dbnext` | `backend` | a `debs-run-id` with the backend below | the image with a backend whose database is one revision ahead |
| `firmware` | `bench-firmware` | `firmware` | a `debs-run-id` with another firmware | the image with another firmware |

`debs-run-id` is a second build of `app-update-bench`, made after a commit on the
backend, Dial and watcher branches of its version set, so that these three packages
differ from the image's. `r1`, `r2` and `r3` take their packages from that one run.

`dbnext` needs a backend nobody ships: `bench/backend-next-revision.patch` gives the
image's backend one more database revision, `be4c40000001`, with a table of its own. Apply
it on a throwaway branch of meticulous-backend, made from the commit the image was built
with, and build `app-update-bench` with that branch for the `debs-run-id`. The image's own
installer has to be able to convert the database: `meticulous-app-update api` on the machine
prints `"db_migration": true`. Its backend need not: the backend of `dbnext` converts both ways.

```sh
gh workflow run build-app-bundle.yml -R MeticulousHome/meticulous-machine \
  -f release=bench-r1 -f base-lock-run-id=<image run> -f debs-run-id=<second run> -f apps="backend"
gh run download -R MeticulousHome/meticulous-machine -D bench-results/app-bundles <run id>
```

Put the eight `.raucb` files into one folder, without subfolders. The workflow uploads
nothing to hawkBit.

### 2. Run the check

```sh
bench/check-app-bundle.sh --bundles bench-results/app-bundles <ip> 1,2
bench/check-app-bundle.sh --bundles bench-results/app-bundles --allow-reboot <ip> all
```

`all` is 1 to 19 without 13. A scenario can be run on its own; it first brings the
machine to the release it starts from. Every scenario starts by answering all pending
notifications through the API (scenario 17 keeps the ones it is about), masking the
backend's own trigger (see "Trigger" below), `systemctl reset-failed
'meticulous-app-update@*.service'` and removing a leftover fault file, waits for an apply
that an earlier scenario left running, and returns to the base
release with `meticulous-app-update restore --base` and the manual trigger where it
needs to. On another release `restore --base` stages the base release, in the place of a
release that waits. On the base release it stages nothing: a release that waits there
(scenario 1 and `evening` leave one) is taken back, `superseded` with `recalled`, and
there is nothing to trigger. It is not a handler run and writes no `last-stage.json`.

Before the first scenario the script copies every bundle to
`/meticulous-user/bench-app-bundle/` and asks the machine's `rauc info` about it: a
bundle with a slot image or a hook is refused, and the release it names is what the
assertions compare with. Where a scenario is not about the stick, the bundle is
installed from there with `rauc install`, which the handler records as origin `manual`;
`--stick` asks for the stick every time instead.

| # | Scenario | Bundles | Pass when |
|---|---|---|---|
| 1 | Stage by USB stick | `r1` on the stick | handler exit 0, origin `usb`; `/tmp/updating` gone and `rauc-hawkbit-updater` running; no restart announced and no "Update Complete"; no notification about the update, and the Dial seen showing no question or notice about it; the attributes say `staged` |
| 2 | Installs by itself once the machine rests, then a second release through `POST /api/v1/update/app/apply` | `r1`, `r2` | the backend starts `r1` within 600 s of the stage; the call answers 202; both `applied` with trigger `idle`; dpkg at the pins; `/opt/app-lock.json` is the bundle's lockfile; the cache holds the changed package; no notification; attributes published; the boot smoke result untouched |
| 3 | Reboot with a bundle staged | `r1` | the boot unit finished before the backend started; `applied` with trigger `boot`; `meticulous-rauc.service` ran; no notification. Asks whether the splash screen showed "Installing update" |
| 4 | `systemctl start meticulous-app-update@timer.service`, with a release staged and with nothing staged | `r1` | staged: `applied`, backend and Dial started once; nothing staged: backend and Dial restarted once, as every night; no notification either way |
| 5 | Wrong platform | `platform` on the stick | handler exit 21; a notification carries the handler's sentence; no "Update Complete"; the OS update status ends at `IDLE` (needs a backend that knows the kind `app` of `UpdateFailed`; an older one shows `FAILED`. The handler ran, so the status is `IDLE` already when that signal comes: this shows that the script sends the kind, not the backend's reset of a `FAILED` RAUC left); no transaction; packages, files and lockfile unchanged |
| 6 | Database gate: a revision that neither the release's backend nor the installed one can convert to. From the base release, or from `r1` where the image has the bundle's backend | `dbgate`, `r1` | handler exit 26; no transaction; packages, files and lockfile unchanged; the database at its revision. Not run when the bundle has the backend of both the image and `r1` |
| 7 | Rollback: the Dial is masked (`systemctl mask`, while it keeps running), then a release that restarts it is applied | `r1`, `r2` | `rolled_back`; dpkg back at the pins of `r1`; `app_update_error=smoke:...`; `app_smoke_*` set; no crash report started |
| 8 | Back to base: with the `base` bundle, then with `restore --base` | `r1`, `base` | both `applied`; every package the plan installs comes from `base`; the cache is empty |
| 9 | Skip releases both ways: `r1` to `r3`, then `r3` to `r1` | `r1`, `r3` | both `applied`; on the way down Dial and watcher come from `base` |
| 10 | Firmware change, then again with `disallow_firmware_flashing` | `firmware` | first `firmware.result=applied`, then `not_applied` without a wait. Reports the pinned and the reported version and the seconds the transaction took after dpkg. `held` fails it: the machine did not rest (idle, not waiting for a purge and no preheat), so a backend that holds the flash until then did not flash within the wait |
| 11 | Crash and power loss: the installer is stopped at `applying:install`, `verifying:smoke` and `rolling_back:install` and the power is cut each time; then it is made to exit at `applying:install` | `r1`, `r2` | `applied`, `applied`, `rolled_back`, `rolled_back`; dpkg at the pins of the lockfile and the three apps running after each |
| 12 | Concurrency: a second bundle during an apply; a stick during an apply; a stick while the handler of a hawkBit delivery runs | `r1`, `r2`; `r2` on the stick | the second release is staged, and applied by the next trigger; dpkg at the pins of one lockfile; origins `manual`, `usb` and `hawkbit` recorded as delivered |
| 13 | Full image over a slot (by hand, see below) | `r1`, `r2` | the staged transaction is `superseded` (`slot_rewritten`); cache empty; the attributes report this slot's dpkg versions |
| 14 | Verify limit: the power is cut three times while the state is `verifying` | `r1` | the first two boots verify again (`attempts.verify` 1 and 2); the third ends `rolled_back` |
| 15 | Stuck installer copy: a fault that survives the reboot holds the bundle's installer at `applying:install` | `r1` | `rolled_back` with trigger `boot` and `error.reason=installer_error`; the apps run |
| 16 | Recall: `r2` is staged, then the bundle of the installed release arrives | `r1`, `r2` | handler exit 0 `already_installed`; `r2` is `superseded` (`recalled`); the next trigger applies nothing |
| 17 | A notification is pending while a release that restarts only the Dial is applied | `r1`, `r2`; `platform` on the stick if nothing is pending | `applied`; the notification is still pending, and seen on the Dial after its ready animation |
| 18 | Known bad: a hawkBit delivery rolls back twice and arrives a third time; then the same release by USB | `r1`, `r2`; `r2` on the stick | third hawkBit delivery: handler exit 30; by USB: staged with origin `usb` |
| 19 | A newer database and back: `dbnext` is taken back during its checks, then installed; `restore --base` is taken back once the database is converted, then installed with a power loss at that place | `dbnext` | `rolled_back`, `applied`, `rolled_back`, `applied`; each time the database is whole, at the revision of the installed backend and has every shot, and the backend lists them; taken back from the downgrade it still has what only the newer revision has a place for; after the downgrade that is in one packed copy |

How the script gets a machine into these situations:

- **Trigger.** Scenario 2 leaves `r1` to the backend and calls the REST route for `r2`.
  Scenarios 3 and 15 reboot. Everything else starts
  `meticulous-app-update@manual.service`, and scenario 4 the `timer` instance.
- **The backend's trigger.** Once a release is staged and the machine has rested for two
  minutes (idle, no preheat), the backend starts `meticulous-app-update@idle.service` by
  itself and tells the user nothing. A bench machine nearly always rests, so that would
  race every scenario that stages a release and starts the apply step itself. The script
  masks the unit for this boot (`systemctl mask --runtime`) before the first scenario, at
  the start of each one and after every restart; the backend's starts then fail with a
  warning in its log, and after three it leaves that release alone. Within a run only
  scenario 2 lifts it, and only once a release is staged and the script has read its id
  and lockfile: the backend counts the rest from when the machine went idle, so on a
  machine that has rested it starts the apply step at once, before the script could read
  them. For `r1` its next try, one or two minutes later, does the install; for `r2` the
  REST call does. Nobody may use the machine while it waits. The mask is undone at the
  end, unless a release is left staged on purpose (`evening`, 13): then it lasts until
  `morning` or a restart of the machine.
- **Fault.** The installer has a bench hook: a root-owned file with one line,
  `hang@<state>:<step>` or `exit@<state>:<step>`, makes it sleep or exit at that step.
  Scenarios 11, 14, 15, 18 and 19 use it. In 14 it holds the installer at `verifying:smoke`
  so that every power cut lands in the verification.
- **Power loss** is `reboot -ff`: no unit is stopped and nothing is unmounted. `reboot`
  still syncs the file systems first, so it is milder than a pulled plug: a write of the
  last seconds is never lost. Before every restart the script waits until
  `meticulous-rauc.service` has marked the running boot good, and does not restart the
  machine if it has not: U-Boot lowers the boot counter on every start, and three
  starts in a row without that unit boot the other slot. If the
  machine comes back in its other slot anyway, or not at all, the run stops there:
  no further scenario, no return to base, no clean-up in a slot that got none of the
  setup. The last lines say what to run once the machine is back in its slot.
- **After a boot** the script waits for two units, `meticulous-app-update-boot.service`
  and `meticulous-app-update@boot.service`, and takes the transaction for deferred only
  when neither runs any more.
- **hawkBit delivery** (12, 18) is `rauc install` of a copy at
  `/meticulous-user/bundleVerify.raucb`, the file the hawkBit client downloads to, with
  the client stopped meanwhile. No hawkBit server is involved. It is refused while that
  file exists, which is a real download.
- **A busy handler** (12, third part): the worker holds the installer's journal lock for
  25 s, so the handler of the hawkBit delivery waits and RAUC stays busy long enough to
  plug the stick. The handler gives up on that lock after 30 s, so the script first waits
  for Enter from the person holding the stick.
- **Waits**: a step that waits for the machine fails after 600 s at the least
  (`STEP_WAIT`); an apply gets 2400 s and a boot 1200 s. A stick gets 900 s
  (`BENCH_APP_STICK_WAIT`), except in scenario 12, where it is ready before the apply
  starts and gets 600 s. A prompt to press Enter gives up after the stick's time. A wait
  ends as soon as what it waits for happens; only the 20 s in which no notification may
  come always runs out.
- **A failing check** (7, 11): `systemctl mask meticulous-dial.service` while the Dial
  runs. It keeps running, the restart of the apply fails, the checks fail, the release
  is rolled back. The script unmasks and restarts the Dial afterwards, also when it is
  interrupted.

What it changes besides the releases: scenario 19 leaves a packed copy of the history
database in `/meticulous-user/history`, as every downgrade does, until the next app release
is installed; `rauc-hawkbit-updater` is stopped during a hawkBit
delivery and started again; `disallow_firmware_flashing` is set in scenario 10 and put
back once the image's firmware files are installed again; the work folder
`/meticulous-user/bench-app-bundle` is removed at the end. If a run ends with other
firmware files installed, the setting stays, the last lines say so, and the work folder
is kept so that the next run puts it back once the machine is on base. When the run
reaches its end the machine is returned to its base release (`--no-restore` leaves it).
When it is interrupted, the last lines say which release is installed and how to go
back.

The snapshot of every scenario (`<out>/<scenario>/before` and `after`) also holds the
installer's `journal.json` and `status.json`, the listing of `cache/` and `tx/`, the
attributes, the notifications and the journal of the app update units.

### Scenario 13, by hand

The script never switches slots and never installs an image. Run `13` once: it installs
`r1`, so that the cache holds a package, stages `r2` and remembers the slot. Then boot
the other slot (`rauc status mark-active other` and a reboot), install the same image
from there by USB, which writes it over the first slot and boots it, and run `13` again.
It then checks that the rewritten slot dropped the transaction, emptied its cache, is on
the image's own packages and reports them.

### One real night

`check-app-bundle.sh --bundles <dir> <ip> evening` stages `r1` and stops, with the
backend's trigger still masked, so that `r1` waits for 03:00. Leave the machine switched
on: a restart clears the mask, and the backend then installs `r1` by itself. After 03:10
run `check-app-bundle.sh <ip> morning`: the last transaction was applied by the timer at
03:00, backend and Dial were started once since, and no notification is pending. It then
unmasks the backend's trigger.

### What PASS looks like

`CHECK 4: PASS` with every line of the verdict `PASS` or `INFO`, and exit status 0.
Each scenario ends with the items that have to be the same in both snapshots: `rauc
status`, `central.raucs`, `BOOT_ORDER`, `BOOT_A_LEFT`, `BOOT_B_LEFT`, the whole
`fw_printenv` output, the booted slot, and no scheduled shutdown.

- `CHECK 4: INCOMPLETE` (exit 2): nothing failed, but a `NOTRUN` line says what was not
  shown: a scenario that needs `--allow-reboot`, a stick that was not plugged in time,
  an item nobody looked at, a machine without history database (6, 19) or without an ESP32
  that answers (10), an image whose installer cannot convert the database (19).
- `CHECK 4: FAIL` (exit 1): see below. A scenario that fails in its setup stops there;
  the next one starts from the base release again.

Record with the results: the answer to the splash screen question (3), the two firmware
version strings and the durations (10), and whether a restarted Dial showed the pending
notification after its ready animation (17). For the flash, scenario 10 reports when
the backend logged its start and how long the transaction went on after it; that
includes the checks after the flash, so it is an upper bound.

### What a failure means

| Failing item | Meaning |
|---|---|
| handler exit code or reason differs | The refusal table of the installer and what the handler does on this machine disagree. `app-update-last-stage.json` of the snapshot has the handler's own sentence. |
| `/tmp/updating` left, or the updater stopped (1, 5) | The USB script treats the app bundle as a full image: the machine gets no update until it reboots. |
| "Update Complete", or a notification that asks for a reboot | The backend took RAUC's `Completed` for an OS update. |
| a notification about the update, or one that came during the scenario (1, 2, `evening`) | App updates are installed without a word to the user. An `app-update-` id is a backend that still asks or reports; the verdict names any other one with its text. |
| the backend did not start `meticulous-app-update@idle.service` (2) | The machine did not rest for two minutes (a shot, a preheat, a purge), a reboot was scheduled, or the start failed, also three times while the unit was masked: the backend's journal says which. |
| the bundle left nothing staged (2) | The handler did not stage it, or something applied it before the script read it: the backend's trigger was not masked. |
| transaction did not come to an end; "left the transaction at 'staged' (blocked: ...)" | The run deferred the apply: the reason is the installer's (`rauc_busy`, `usb_update`, `reboot_scheduled`, `db_busy`, `firmware_flash`). |
| `rolled_back` where `applied` was expected | The transaction's `error` and `smoke` in `app-update-journal.json` name the step and the failed checks. A lone `dial_home_ready` points at a Dial without the ready-before-notifications fix. |
| dpkg is not at the pins of `/opt/app-lock.json` | A mixed set: the installer ended a transaction without the packages of one lockfile. This is the failure the design exists to prevent. |
| an app unit is not running or still masked | The exit invariant does not hold on that path; `app-update-units-journal.txt` shows whether the failsafe ran. |
| the boot unit finished after the backend started (3) | The apps started on packages dpkg was still changing. |
| scenario 14 never reaches `rolled_back`, or 15 does not within the boot | A power cycle or a stuck installer during an apply does not end by itself. |
| the history database is not at the installed backend's revision, or has fewer shots (19) | The conversion and dpkg came apart. `history.update-*` or `history.before-downgrade.*` in `/meticulous-user/history` is the database of before; keep it before anything else is installed. |
| no packed copy after the downgrade (19) | The installer could not pack it, which its journal says, and tries again at the next run: `history.before-downgrade.sqlite` is the copy. |
| `BOOT_ORDER`, a `BOOT_x_LEFT` or the booted slot changed | An app update reached the boot environment, or a boot was not marked good. After a scenario with power cuts, check the booted slot before anything else. |
| the boot smoke result was rewritten (2) | An apply changed `boot_smoke_*`, which rollout gating reads as the result of the boot. |

## Tests

`python3 -m unittest -v tests/test_bench_checks.py` covers what runs without a machine:
the manifests, the handler, the snapshot validation, the guards of the hawkBit check and
a full run of it against a stand-in server; for check 4 the guards of the Mac side (which
bundles it takes, where and when it may restart a machine), every assertion of the
worker against a folder, stand-ins for `systemctl`, `journalctl`, `dpkg-query` and `rauc`,
and a stand-in backend, and scenarios 2, 6, 8, 9, 13, 16, `evening` and `morning` played
from the first ssh to the verdict against a stand-in installer. The stand-in follows
`scripts/meticulous-app-update` in what the two scripts read from it: the handler's
outcome and exit status, the journal's fields, the reasons a staged release is taken back
for, and what `restore --base` does. It installs nothing. The stand-in backend, like the
backend on a machine that has rested, applies a staged release through the `idle` trigger
at its first look; while that unit is masked its starts fail, it tries again a few
seconds later (a minute or more on a machine), and it gives up after three failed starts.
So a scenario the mask does not cover ends on the wrong trigger, and a bench that reads a
release it left unmasked finds nothing staged.

A green run of these tests is not a validation of the three assumptions, and not a run of
check 4: no scenario of it has been played on a machine, and its stand-ins answer what
the installer and the USB script are written to answer and what the design says the
backend answers. Until the bench runs are done, nothing below has run against the real
thing:

1. `rauc bundle` on the two bundle folders, and both workflows.
2. The handler on a machine: whether it executes from the verity mount, and whether the
   marker folder is writable from `rauc.service`.
3. Every hawkBit behaviour. The only full run is against the stand-in server of the tests,
   which was written alongside the script and shares its assumptions: RSQL `!=` on a
   missing attribute, which action DDI offers when two are open, the timing of
   auto-assignment, token authentication. The hawkBit version of the production server is
   not established; the source read for this check is 1.0.3.
4. The health checks for backend, watcher and Dial, the restart-limit handling, and the
   worker on a real machine (it was only run in a Debian container with a stub package).
5. How backend and Dial react to a handler install. The backend forwards RAUC's
   `Progress`, `LastError` and `Completed` signals as OS update status, so a handler bundle
   is shown as an OS update and the `fail` bundle as a failed one. Read
   `os-update-status.txt` and `backend-journal.txt` of the snapshots after check 1.
