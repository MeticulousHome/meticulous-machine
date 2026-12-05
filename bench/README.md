# App bundle bench checks

An app bundle is a signed RAUC bundle that carries app packages and installs them
through a full custom handler instead of writing a rootfs to the other slot. Before
any machine-side code is written, three assumptions of that design are checked here.

| Check | Assumption | Script |
|---|---|---|
| 1 | A handler bundle leaves slot status and the U-Boot boot counters untouched | `check-handler-bundle.sh` |
| 2 | hawkBit serves full images and app releases from two filters, and a "required migration step" keeps a pending full image (filter auto-assignment only, see "What it does not cover") | `hawkbit-filter-check.py` |
| 3 | Every app package installs cleanly over a newer version of itself, and its service comes back | `check-deb-downgrade.sh` |

All scripts run on a developer Mac (bash 3.2, python3, `ssh`, `gh`). Checks 1 and 3
talk to one bench machine as root over ssh. Check 2 talks to a hawkBit server and
needs no machine. Results go to `bench-results/`, which git ignores.

None of the scripts reboots a machine or changes a value of the boot environment. What
they do cause, indirectly:

- Check 3 restarts the backend and the watcher, and every such restart also restarts
  `meticulous-rauc.service`, which runs `rauc status mark-good` for the booted slot: about
  six times per run. The two U-Boot environment files are rewritten with the same values.
- Check 1 makes RAUC emit its `Completed` signal. The backend reads that as an OS update:
  after either test bundle the Dial shows "Update Complete" in the quick settings until
  the backend restarts, and the backend runs `umount /mnt/possible_updater; rm -r
  /mnt/possible_updater`. The compared items do not show this; the snapshot records
  `os-update-status.txt` and `backend-journal.txt` for it. An app bundle will be announced
  the same way, which is an input for the design.
- Checks 1 and 3 stop `rauc-hawkbit-updater` while they run and start it again at the end.

## Before you start

- Use a bench machine, not one somebody makes coffee with. Check 3 restarts the
  backend, the watcher and the Dial several times.
- ssh must be enabled on the machine (Settings > Advanced on the Dial). The scripts
  open one shared connection, so the root password is asked once at most.
- Run checks 1 and 3 well away from 03:00 machine time: `meticulous-restart.timer`
  restarts the backend and the Dial then. Check 3 tests no app between 02:40 and 03:10.
- No update may be running: both checks stop if `/tmp/updating` exists or RAUC is busy.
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

The check installs with `rauc install` over ssh. A USB stick is not the same path:
`media_rauc_install.sh` stops `rauc-hawkbit-updater` and creates `/tmp/updating`, and on
success leaves both that way until a reboot. After a handler bundle installed by USB,
reboot or run `systemctl start rauc-hawkbit-updater; rm /tmp/updating`.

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

## Tests

`python3 -m unittest -v tests/test_bench_checks.py` covers what runs without a machine:
the manifests, the handler, the snapshot validation, the guards of the hawkBit check and
a full run of it against a stand-in server.

A green run of these tests is not a validation of the three assumptions. Until the bench
runs are done, nothing below has run against the real thing:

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
