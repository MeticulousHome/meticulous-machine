# Future Codex Sessions: Image Build Workflows

This repo builds Meticulous machine images with GitHub Actions. Image builds now use the workflow branch as the selected image/config channel:

- `github.ref_name`: selected branch and image name for `.github/workflows/build-nightly-image.yml`.
- `image`: internal reusable-workflow input; passed as `github.ref_name`.
- `machine-ref`: internal reusable-workflow input that selects this repo branch for machine config, scripts, services, RAUC config, and workflow implementation; passed as `github.ref_name`.

## Branch Model

- `nightly`, `beta`, and `stable` are branch-backed machine config channels and image names.
- Any custom image branch, such as `factory`, `rel`, or a certification image, is also the image identifier for that build.
- `main` remains the central changelog and GitHub Pages branch, but it is no longer the manual image launcher.
- Manual image builds are dispatched from the branch to build. The branch name must be the image name.
- Custom images require their own branch with the same name as the image and a matching `images/<image>.versions.sh`.
- GitHub Actions schedules run from the default branch. A scheduled run on `nightly` builds directly; a scheduled run on any other branch (if `beta` or `stable` ever becomes the default) dispatches `build-nightly-image.yml` on `nightly` with `upload_emmc_to_hawkbit` and `skip-if-unchanged` set, and builds nothing itself.
- Manual builds can set only `release`, `no-cache`, `upload_emmc_to_hawkbit` and `skip-if-unchanged`.

## Workflow Roles

- `.github/workflows/build-nightly-image.yml` is the user-facing image build workflow on each build branch.
- `.github/workflows/build-nightly-image.yml` passes `github.ref_name` directly to `.github/workflows/build-image-channel.yml` through a local reusable workflow call.
- `.github/workflows/build-image-channel.yml` contains the real image build and accepts `image`, `machine-ref`, `release`, `no-cache`, `upload_emmc_to_hawkbit`, and `skip-if-unchanged`.
- `.github/workflows/build-all-components.yml` calls `.github/workflows/build-component.yml` by local reusable workflow path so the channel branch supplies the component workflow implementation.
- `.github/workflows/upload-bundle.yml` ("Upload built image to hawkBit") publishes the bundle of a finished "Build image" run, a full image or an app release, without rebuilding it. It is for builds that ran with `upload_emmc_to_hawkbit` off or whose upload failed, and it releases the app releases of `beta` and `stable`, which are held (see App Releases). It takes a `run_id` (empty: latest successful build with a bundle of the branch it is dispatched on) and a `dry_run` flag, reads the image and version from the bundle file name, and makes the same `misc/hawkbit-upload.py` call as the build. With `distribution_only` it passes `--distribution-only`, which publishes the distribution set and stops: no rollout, target filter, auto-assignment or action of the channel is touched, so the image reaches a machine only when someone assigns it in the console. It commits the release record to `main`, except for a dry run and for an image with `distribution_only`. It does not commit the changelog or record the image fingerprint.
- All checkouts of this repository inside the image build path must use `machine-ref`. Private repo checkouts, such as `rauc-secrets`, are separate and should not use `machine-ref`.
- Component builds receive `machine-ref` through `build-all-components.yml` and `build-component.yml`; `build-component.yml` falls back to `github.ref_name` only for direct/manual component runs.

## App Releases

A channel gets two kinds of release, chosen with the `release` input of "Build image":

- **Full image** (`platform` in the code): everything, as before. It is only ever built when somebody asks for it. Nothing turns a build into a full image: not a change outside the apps, and not a problem with an app release.
- **App release** (`app`, the default, and what the schedule builds): a signed bundle with the packages of the apps that changed since the last full image, usually a few MB (`make-app-bundle.sh`). Only machines that run that full image take it.

How an app release is made:

- `plan-release.py plan` runs in the `fingerprint` job. It compares the commits of the branches with the records of the channel, and the run stops there when no app changed. Changes outside the apps are listed in the run summary as waiting for a full image.
- An app that changed once stays in every bundle until the next full image, also when the change is reverted.
- Builds are not reproducible, so a package that was released before is downloaded from the run that made it and checked against the recorded checksum. GitHub keeps artifacts for 90 days. If one is gone, only that app is built again; every app release also keeps all the packages of its bundle in its own `app-debs` artifact.
- Only the missing apps and `rauc` are built. `build-app-bundle` collects the packages, signs the bundle and writes the record.
- The run fails with a message when only a full image can help: the channel has no recorded one yet, or its full image takes no app bundles.
- A backend that needs another revision of the shot database is released only when every machine on the full image can get there. From each release a machine may run, the database goes up when the new backend's `Meticulous-Db-Revisions` has both revisions in that order, and down when the backend it replaces has them the other way round. The full image's installer must be able to convert it too (`meticulous-app-update api` answers `"db_migration": true`); its record says so. Otherwise the run fails, as the installer would refuse the release on the machine.

Records: `images/releases/<channel>/<release>.json` on `main`, one per published release, with its commits, its lockfile, the full image it is for, the run that keeps its packages and the database revisions its backend knows. `record-release.yml` commits them as soon as hawkBit has the release. The first app release of a channel needs one full image published by this workflow, because older ones have no record.

In hawkBit (`misc/hawkbit-upload.py --platform <full image>`):

- An app release is the distribution set `<channel> App` with one module and one artifact. It has no rollout, cancels no action and purges nothing; the limit of 3 releases is about full images.
- Two target filters hand out the releases of a channel. The one for the app release matches the machines whose `installed_version` is its full image. The other gives the full image to the machines on any other version that were not given a release of this channel yet.
- The upload is refused when the channel hands out another full image than the one the app release is for. A new full image withdraws the app release of the one before.
- Full images are flagged as a required migration step, so an app release that is assigned while a machine still waits for the image does not cancel it.
- `nightly` app releases go out at once. On every other branch the build publishes the app release and holds it: assign it by hand in the console to test it, then run "Upload built image to hawkBit" with the `run_id` of the build to release it.

A custom image branch that is meant to give a full image must be built with `release` set to `full image`.

## Unchanged-Image Skip

This is about full images. An app release is planned from the records instead, and stops by itself when no app changed.


- `build-image-channel.yml` starts with a `fingerprint` job that checks out every component source and runs `scripts/image-fingerprint.sh <image>`.
- The fingerprint hashes this repo's commit, the URL, branch and checked-out commit of every repository declared in `config.sh` (overlaid by `images/<image>.versions.sh`) that `update-sources.sh` checked out, and the `InRelease` file of each Debian suite the rootfs upgrades against (`<distro>`, `-updates`, `-backports`, `-security`, and `trixie`). The suite list mirrors `debian-fika/create_rootfs.sh`; `make-rootfs.sh` runs `apt dist-upgrade`, so archive uploads change the image even when every component cache hits.
- There is no second list of repositories. `scripts/image-config.sh` discovers every `<NAME>_GIT` / `<NAME>_SRC_DIR` pair from `config.sh`, so adding or re-pointing a repository there is enough. A declared repository that is not checked out (the mobile app, the dashboard) is reported and left out.
- `scripts/component-cache-key.sh <component> <image>` keys each component build on the checked-out commits of its repositories, grouped the same way as the `update_<component>` functions in `update-sources.sh` (linux also covers mwifiex and mlanutl, bootloader covers ATF, imx-mkimage, the vendored `imx-boot-tools` and `rauc-config/u-boot.cmd`, rauc covers the hawkBit updater; web, firmware, plotter and crash-reporter also cover `package-app-deb.sh`, which makes their `.deb`, and `APP_BUILD_LAYOUT` from `config.sh`). Branch names are not part of the key, so a promotion that re-points a branch at the same commit keeps hitting the cache. `build-component.yml` uses the same script.
- `record-fingerprint` saves `image-fingerprint-<image>-<sha>` to actions/cache only after the deployment image was built and the hawkBit upload succeeded. A build without `upload_emmc_to_hawkbit`, or with a failed upload, leaves no fingerprint, so the next run builds and uploads it. An app release saves none: the fingerprint also covers changes that only a full image brings.
- When `skip-if-unchanged` is true and the fingerprint already exists, the `fingerprint` job sets `skip=true`, no component or image job runs, and the reusable workflow reports `skipped=true`; `build-nightly-image.yml` then skips tagging and the changelog commit too.
- `build-nightly-image.yml` enables `skip-if-unchanged` only on the `nightly` branch, when the dispatch input is checked. Full images of `beta`, `stable` and custom image branches are always built.
- If a Debian `InRelease` cannot be fetched, the fingerprint is made unique so the build proceeds rather than skipping on incomplete information.

## Image Validation

- Image names must match `[A-Za-z0-9._-]+`.
- Machine refs must match `[A-Za-z0-9._-]+`; branch names with slashes are intentionally rejected by the image build path.
- `nightly` does not require `images/nightly.versions.sh`; it uses `config.sh`.
- Any non-nightly image must have `images/<image>.versions.sh` on the selected `machine-ref` branch.

## Changelog Behavior

- Changelog files are committed only to `main`, under `images/changes/<image>/`.
- The channel workflow fetches `images/changes` from `origin/main` before running `generate-build-info.sh`; otherwise channel branches would compare against stale changelog history.
- The channel workflow uploads a `version-info` artifact containing `components/repo-info/` and `images/changes/`.
- The branch workflow downloads `version-info`, commits only `images/changes/<image>/` to `main`, then calls `.github/workflows/deploy-changelog.yml@main`.
- Changelog commit/deploy runs only when `upload_emmc_to_hawkbit` is true and the image build succeeds; if upload is disabled or the hawkBit upload fails, changelog publication is skipped.
- The GitHub Pages deploy only runs on `main`, `nightly`, `beta` and `stable`, the branches the `github-pages` environment accepts. A custom branch's changelog is still committed and goes out with the next deploy, and its run no longer ends in failure.
- The changelog of an app release lists only the apps. Everything else keeps the commit of the changelog before, so the full image that brings a change also lists it.
- `.github/workflows/deploy-changelog.yml` explicitly checks out `main` before generating GitHub Pages.

## hawkBit Upload and Rollout Thresholds

- `deploy-emmc-bundle` runs `misc/hawkbit-upload.py`, which uploads the bundle, creates the rollout, and then pins that rollout's auto-resume thresholds. See `docs/hawkbit-rollout-thresholds.md`.
- The Rollout Manager lives in `MeticulousHome/hawkbit-docker-deployment` under `aux/rollout_manager/`; its contract is `docs/RolloutManagerContracts.md` in that repo.
- Its shipped default thresholds match `boot_smoke_version` and `post_update_shot_version` by regex, which accepts any well-formed version rather than the one being rolled out. The upload script rewrites those two matchers to `exact`.
- Both are pinned to `build_version_number`, which the script already receives as its `version` positional argument.
- The admin API is on the same host and port as hawkBit but outside `/rest/v1/`, at `/rollout-manager/`. nginx validates the `Authorization` header against hawkBit `/rest/v1/userinfo`, so `HAWKBIT_USER` and `HAWKBIT_PASSWORD` work unchanged.
- A failed threshold update does not abort the run. The remaining target filter setup still completes and the script exits non-zero, leaving the rollout on the default regex thresholds.

## Build Tags

- After the full image build succeeds, `.github/workflows/build-nightly-image.yml` checks out component sources again and runs `tag-controlled-repos.sh --tag "<image>/<BUILD_VERSION_NUMBER>"`.
- The tag is applied to this repo and to controlled component repos. An app release tags only this repo and the apps (`--apps`).
- Controlled component repos are URLs matching `github.com[:/]MeticulousHome/`; external repos are skipped.
- Build tags are lightweight tags pushed to this repo and each controlled component repo remote.
- Existing remote tags are safe only if they already point to the same commit; if a remote tag points elsewhere, tagging fails.
- Build tags are never force-updated.

## Component Branch Promotion

- `.github/workflows/pin_version.yml` keeps `image` as the destination image and `target_image` as the source image.
- Source image branches must already exist. Pinning from a non-existing source branch fails.
- If the destination image branch does not exist and the source image branch exists, the workflow creates the destination branch from the source branch before writing `images/<destination>.versions.sh`.
- If both source and destination image branches exist, the workflow checks out the destination branch and merges the source branch into it before pinning.
- Controlled component repos are URLs matching `github.com[:/]MeticulousHome/`.
- Controlled component defaults in `config.sh` use `nightly` branches at `HEAD`; external repos keep their upstream branches and pinned revisions.
- `pin_version.yml` promotes component branches only for `nightly -> beta` and `beta -> stable`.
- Direct `nightly -> stable` promotion is forbidden.
- Branch promotion uses `pin-versions.sh --promote <source> <destination>` after `update-sources.sh --image <source>` checks out the source component refs.
- During channel promotion, controlled component repo source commits are merged locally into the destination branch with `git merge --no-ff`.
- Destination branches are pushed with normal fast-forward pushes only after all controlled repo merges and version pins succeed.
- If the destination branch already contains the source commit, no merge commit is created and the current destination branch HEAD is pinned.
- `images/<destination>.versions.sh` records `*_BRANCH=<destination>` plus exact `*_REV=<destination HEAD sha>` pins for controlled repos.
- For `beta` and `stable`, existing `*_REV="HEAD"` entries in the destination versions file are preserved instead of being replaced with SHAs.
- Merge conflicts fail the workflow and the destination versions file is not replaced.
- The final push phase spans multiple repositories, so a network or permission failure during that phase can still require manual recovery.
- Custom destination images are file-only pins. They create or update `images/<custom>.versions.sh` and do not move component branches.

## Important Constraints

- Remote build branches must include `.github/workflows/build-nightly-image.yml`, `.github/workflows/build-image-channel.yml`, `.github/workflows/build-all-components.yml`, `.github/workflows/build-component.yml`, and `.github/workflows/record-release.yml`.
- If a custom image branch is added manually, add or update `images/<custom>.versions.sh` on that branch.
- If a custom image branch is created by `pin_version.yml`, the workflow writes `images/<custom>.versions.sh` on the newly created branch and pushes that branch to `origin`.
- `GH_ORG_WORKFLOW` must be able to push tags to this repo and controlled component repos for build tagging to succeed.
