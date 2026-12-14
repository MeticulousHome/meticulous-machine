#!/bin/bash
# Throwaway bench image for app updates; never merged. Drop a line once its PR is in nightly.
# Second build: backend, Dial, watcher and firmware from bench/app-update (one empty commit
# on top of the branches of the first build), so that their packages differ from the image's.
export BACKEND_BRANCH="bench/app-update";                       export BACKEND_REV="HEAD"   # backend #496 + empty commit
export DIAL_BRANCH="bench/app-update";                          export DIAL_REV="HEAD"      # dial #685 + empty commit
export WATCHER_BRANCH="bench/app-update";                       export WATCHER_REV="HEAD"   # watcher #21 + empty commit
export FIRMWARE_BRANCH="bench/app-update";                      export FIRMWARE_REV="HEAD"  # nightly + empty commit
export WEB_APP_BRANCH="feat/real-app-version";                  export WEB_APP_REV="HEAD"   # web-ui #34
export PLOTTER_UI_BRANCH="feat/real-app-version";               export PLOTTER_UI_REV="HEAD" # ProfilePlotter #133
export CRASH_REPORTER_BRANCH="feat/real-app-version";           export CRASH_REPORTER_REV="HEAD" # crash-reporter #14
