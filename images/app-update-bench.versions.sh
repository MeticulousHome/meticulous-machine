#!/bin/bash
# Throwaway bench image for app updates; never merged. Drop a line once its PR is in nightly.
export BACKEND_BRANCH="bench/app-update-p4";                    export BACKEND_REV="HEAD"   # backend downgrade path + empty commit
export DIAL_BRANCH="bench/app-update-p4";                       export DIAL_REV="HEAD"      # dial #685 + empty commit
export WATCHER_BRANCH="bench/app-update-p4";                    export WATCHER_REV="HEAD"   # watcher #21 + empty commit
export FIRMWARE_BRANCH="bench/app-update-p4";                   export FIRMWARE_REV="HEAD"  # nightly + empty commit
export WEB_APP_BRANCH="feat/real-app-version";                  export WEB_APP_REV="HEAD"   # web-ui #34
export PLOTTER_UI_BRANCH="feat/real-app-version";               export PLOTTER_UI_REV="HEAD" # ProfilePlotter #133
export CRASH_REPORTER_BRANCH="feat/real-app-version";           export CRASH_REPORTER_REV="HEAD" # crash-reporter #14
