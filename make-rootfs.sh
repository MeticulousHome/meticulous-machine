#!/usr/bin/env bash
set -eo pipefail

source config.sh

if (($EUID != 0)); then
    echo "Please run as root"
    exit
fi

function a_unpack_base() {
    if [ ! -f ${DEBIAN_SRC_DIR}/rootfs-base.tar.gz ]; then
        echo "#####################"
        echo "DEBIAN IMAGE DOES NOT EXIST!"
        echo "#####################"
        find ${DEBIAN_SRC_DIR} -type f
        exit 1
    fi

    mkdir -p ${ROOTFS_DIR}
    # Unpack the image that includes the packages for Variscite
    echo "Unpacking the debian base image"
    rm -rf ${ROOTFS_DIR}/*
    pv ${DEBIAN_SRC_DIR}/rootfs-base.tar.gz | tar xz -C ${ROOTFS_DIR}
}

function copy_services() {

    rm -f ${ROOTFS_DIR}/lib/systemd/system/rauc-hawkbit-updater.service

    # Install meticulous services
    cp -v ${SERVICES_DIR}/* ${ROOTFS_DIR}/lib/systemd/system
    for service in ${SERVICES_DIR}/*; do
        service_name=$(basename ${service})
        ln -sfv /lib/systemd/system/${service_name} \
            ${ROOTFS_DIR}/etc/systemd/system/multi-user.target.wants/${service_name}
    done
}

# The newest .deb of a package in a build folder, nothing when there is none.
# $1 - build folder
# $2 - package name
# $3 - architecture
function find_app_deb() {
    ls -Art "$1"/"$2"_*_"$3".deb 2>/dev/null | tail -n 1 || true
}

# True when the build output in an app's checkout is newer than what its build
# folder holds: the app was rebuilt by hand after build-components.sh ran.
# $1 - build output in the checkout
# $2 - .deb, or plain copy, in the build folder
function build_output_is_newer() {
    [ -e "$1" ] && [ -n "$(find "$1" -newer "$2" -print -quit)" ]
}

# The .deb to install for an app: none when the checkout holds a newer build,
# which is then copied, as a build by hand always was.
# $1 - .deb from find_app_deb, may be empty
# $2 - build output in the checkout
function current_app_deb() {
    if [ -n "$1" ] && build_output_is_newer "$2" "$1"; then
        echo "Warning: $2 is newer than $1, installing it without a package. build-components.sh packages it." >&2
        return
    fi
    echo "$1"
}

# Install an app from its .deb and note the file for the lockfile.
# The folder is bound at /mnt: not at the package's own path, which dpkg has to
# write to, and not at a new path, which would stay behind in the image as an
# empty folder.
# $1 - path of the .deb
# $2 - where the package installs, relative to the rootfs
function install_app_deb() {
    local deb=$1 install_path=$2
    local deb_dir package
    deb_dir=$(cd "$(dirname "${deb}")" && pwd)
    package=$(basename "${deb}")
    package=${package%%_*}
    # A rootfs that got the app as plain files (--components on an older one)
    # would keep the files the package does not carry, and their modes.
    if [ -e "${ROOTFS_DIR}/${install_path}" ] &&
        [ "$(dpkg-query --admindir="${ROOTFS_DIR}/var/lib/dpkg" --show --showformat='${db:Status-Status}' "${package}" 2>/dev/null || true)" != "installed" ]; then
        echo "Removing ${ROOTFS_DIR}/${install_path}, which ${package} does not own yet"
        rm -rf "${ROOTFS_DIR:?}/${install_path:?}"
    fi
    # --allow-downgrades: the commit decides how two versions sort, and
    # --components installs over what an existing rootfs already has.
    systemd-nspawn -D "${ROOTFS_DIR}" --bind-ro "${deb_dir}:/mnt" bash -c "apt -y install --reinstall --allow-downgrades /mnt/$(basename "${deb}")"
    APP_LOCK_ARGS+=(--deb "${deb}")
}

# What an app without a .deb is copied from: the copy build-components.sh left
# in the build folder, or the build output itself, for a build from before that
# or a newer one made by hand.
# $1 - copy in the build folder
# $2 - build output
function unpackaged_app() {
    if [ -e "$1" ] && ! build_output_is_newer "$2" "$1"; then
        echo "$1"
    else
        echo "$2"
    fi
}

function b_copy_components() {
    # What generate-app-lock.py is told about the apps as they are installed.
    APP_LOCK_ARGS=()
    local app_deb app_files

    echo "Copying components into existing rootfs"

    echo "Installing config files"
    cp -Rv config/* ${ROOTFS_DIR}/etc/

    #Install user packages if any
    echo "rootfs: install user defined packages (user-stage)"
    echo "rootfs: SYSTEM_PACKAGES \"${SYSTEM_PACKAGES}\" "
    echo "rootfs: DEVELOPMENT_PACKAGES \"${DEVELOPMENT_PACKAGES}\" "

    systemd-nspawn -D ${ROOTFS_DIR} apt update
    systemd-nspawn -D ${ROOTFS_DIR} -E DEBIAN_FRONTEND=noninteractive apt dist-upgrade -y
    systemd-nspawn -D ${ROOTFS_DIR} -E DEBIAN_FRONTEND=noninteractive apt install -y -o Debug::pkgProblemResolver=yes ${SYSTEM_PACKAGES} ${DEVELOPMENT_PACKAGES}

    echo "Installing scripts"
    cp -Rv scripts/* ${ROOTFS_DIR}/usr/local/bin/

    echo "Installing services"
    copy_services

    # Install Crash Reporter
    echo "Installing Crash reporter"
    app_deb=$(current_app_deb "$(find_app_deb "${CRASH_REPORTER_BUILD_DIR}" meticulous-crash-reporter arm64)" "${CRASH_REPORTER_SRC_DIR}/target/aarch64-unknown-linux-gnu/release/crash-reporter")
    if [ -n "${app_deb}" ]; then
        install_app_deb "${app_deb}" opt/meticulous-crash-reporter
    else
        echo "Warning: no meticulous-crash-reporter .deb in ${CRASH_REPORTER_BUILD_DIR}, copying the binary"
        app_files=$(unpackaged_app "${CRASH_REPORTER_BUILD_DIR}/unpackaged/crash-reporter" "${CRASH_REPORTER_SRC_DIR}/target/aarch64-unknown-linux-gnu/release/crash-reporter")
        cp -r "${app_files}" "${ROOTFS_DIR}/opt/meticulous-crash-reporter"
        chmod u+x ${ROOTFS_DIR}/opt/meticulous-crash-reporter
        APP_LOCK_ARGS+=(--unpackaged meticulous-crash-reporter)
    fi

    # Install meticulous components
    # Install Dial app
    # Its Qt 6.4 runtime comes from bookworm through the package's Depends.
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro "${DIAL_SRC_DIR}/qt/build/machine/:/opt/meticulous-dial" bash -c "apt -y install --reinstall --no-install-recommends /opt/meticulous-dial/meticulous-dial.deb"
    APP_LOCK_ARGS+=(--deb "${DIAL_SRC_DIR}/qt/build/machine/meticulous-dial.deb")

    # Install Backend
    echo "Installing Backend"
    export LATEST_BACKEND=$(ls -Art ${BACKEND_BUILD_DIR}/meticulous-backend_*_arm64.deb | tail -n 1)
    if [ -z ${LATEST_BACKEND} ]; then
        echo "No backend deb found"
        exit 1
    fi
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro "${BACKEND_BUILD_DIR}:/opt/meticulous-backend-build" bash -c "apt -y install --reinstall /opt/meticulous-backend-build/$(basename ${LATEST_BACKEND})"
    APP_LOCK_ARGS+=(--deb "${LATEST_BACKEND}")

    if [ -d ${DASH_SRC_DIR}/build ]; then
        # Install Dash
        echo "Installing Dash"
        cp -r ${DASH_SRC_DIR}/build ${ROOTFS_DIR}/opt/meticulous-dashboard
    fi

    # Install WebApp
    echo "Installing WebApp"
    app_deb=$(current_app_deb "$(find_app_deb "${WEB_APP_BUILD_DIR}" meticulous-web-ui all)" "${WEB_APP_SRC_DIR}/out")
    if [ -n "${app_deb}" ]; then
        install_app_deb "${app_deb}" opt/meticulous-web-app
    else
        echo "Warning: no meticulous-web-ui .deb in ${WEB_APP_BUILD_DIR}, copying the build output"
        app_files=$(unpackaged_app "${WEB_APP_BUILD_DIR}/unpackaged/out" "${WEB_APP_SRC_DIR}/out")
        cp -r "${app_files}" "${ROOTFS_DIR}/opt/meticulous-web-app"
        APP_LOCK_ARGS+=(--unpackaged meticulous-web-ui)
    fi

    # Install Plotter UI
    app_deb=$(current_app_deb "$(find_app_deb "${PLOTTER_UI_BUILD_DIR}" meticulous-plotter-ui all)" "${PLOTTER_UI_SRC_DIR}/build")
    app_files=$(unpackaged_app "${PLOTTER_UI_BUILD_DIR}/unpackaged/build" "${PLOTTER_UI_SRC_DIR}/build")
    if [ -n "${app_deb}" ]; then
        echo "Installing Plotter UI"
        install_app_deb "${app_deb}" opt/meticulous-plotter-ui
    elif [ -d "${app_files}" ]; then
        echo "Installing Plotter UI"
        echo "Warning: no meticulous-plotter-ui .deb in ${PLOTTER_UI_BUILD_DIR}, copying the build output"
        cp -r "${app_files}" "${ROOTFS_DIR}/opt/meticulous-plotter-ui"
        APP_LOCK_ARGS+=(--unpackaged meticulous-plotter-ui)
    fi

    # Install Watcher
    echo "Installing Watcher"
    export LATEST_WATCHER=$(ls -Art ${WATCHER_BUILD_DIR}/meticulous-watcher_*_arm64.deb | tail -n 1)
    if [ -z ${LATEST_WATCHER} ]; then
        echo "No watcher deb found"
        exit 1
    fi
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro "${WATCHER_BUILD_DIR}:/opt/meticulous-watcher-build" bash -c "apt -y install --reinstall /opt/meticulous-watcher-build/$(basename ${LATEST_WATCHER})"
    APP_LOCK_ARGS+=(--deb "${LATEST_WATCHER}")

    # Install firmware if it exists on disk
    # Its .deb sits next to the files it was made from, which only
    # build-components.sh puts there: there is no newer build to look for.
    app_deb=$(find_app_deb "${FIRMWARE_OUT_DIR}" meticulous-firmware all)
    if [ -n "${app_deb}" ]; then
        echo "Installing ESP32 Firmware"
        install_app_deb "${app_deb}" opt/meticulous-firmware
    elif [ -d $FIRMWARE_OUT_DIR ]; then
        echo "Installing ESP32 Firmware"
        echo "Warning: no meticulous-firmware .deb in ${FIRMWARE_OUT_DIR}, copying the firmware files"
        mkdir -p ${ROOTFS_DIR}/opt/meticulous-firmware
        cp -r $FIRMWARE_OUT_DIR/* ${ROOTFS_DIR}/opt/meticulous-firmware
        APP_LOCK_ARGS+=(--unpackaged meticulous-firmware)
    fi

    chown root:root ${ROOTFS_DIR}/opt/meticulous*

    echo "Installing config files"
    cp -Rv config/* ${ROOTFS_DIR}/

    echo "Installing RAUC config"
    export LATEST_RAUC=$(ls -Art ${RAUC_BUILD_DIR}/rauc_*_arm64.deb | tail -n 1)
    export LATEST_RAUC_SERVICE=$(ls -Art ${RAUC_BUILD_DIR}/rauc-service_*_all.deb | tail -n 1)
    export LATEST_HAWKBIT=$(ls -Art ${RAUC_BUILD_DIR}/rauc-hawkbit-updater_*_arm64.deb | tail -n 1)
    if [ -z ${LATEST_RAUC} ] && [ -z ${LATEST_RAUC_SERVICE} ] && [ -z ${LATEST_HAWKBIT} ]; then
        echo "No rauc, rauc-service, or rauc-hawkbit-updater deb found"
        exit 1
    fi
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${RAUC_BUILD_DIR}:/opt/${RAUC_BUILD_DIR} bash -c "apt install -y /opt/${LATEST_RAUC}"
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${RAUC_BUILD_DIR}:/opt/${RAUC_BUILD_DIR} bash -c "apt install -y /opt/${LATEST_RAUC_SERVICE}"
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${RAUC_BUILD_DIR}:/opt/${RAUC_BUILD_DIR} bash -c "apt install -y /opt/${LATEST_HAWKBIT}"

    sed -i ${ROOTFS_DIR}/etc/rauc/system.conf -e "s/__KEYRING_CERT__/${RAUC_CERT}/g"
    cp -v ${RAUC_CONFIG_DIR}/*.cert.pem ${ROOTFS_DIR}/etc/rauc/

    date -Ru >${ROOTFS_DIR}/opt/ROOTFS_BUILD_DATE

    if [ -f ./image-build-channel ]; then
        cp ./image-build-channel ${ROOTFS_DIR}/opt/
    else
        echo "Warning: image-build-channel not found. Skipping copy."
    fi

    if [ -f ./image-build-version ]; then
        cp ./image-build-version ${ROOTFS_DIR}/opt/
    else
        echo "Warning: image-build-version not found. Skipping copy."
    fi

    if [ -f ./components/repo-info/summary.txt ]; then
        cp ./components/repo-info/summary.txt ${ROOTFS_DIR}/opt/
        echo "summary.txt successfully copied to ${ROOTFS_DIR}/opt/"
    else
        echo "Warning: summary.txt not found. Skipping copy."
    fi

    # Written here because only this function knows which .deb each app was
    # installed from. The copy next to the tarball is for whoever built the
    # image (CI uploads it); the check against dpkg only warns.
    echo "Writing the app lockfile"
    python3 generate-app-lock.py write --output app-lock.json \
        --image-version "$(cat ./image-build-version 2>/dev/null || true)" \
        --channel "$(cat ./image-build-channel 2>/dev/null || true)" \
        "${APP_LOCK_ARGS[@]}"
    install -m 0644 app-lock.json "${ROOTFS_DIR}/opt/app-lock.json"
    # The packages themselves stay in the image, with a copy of the lockfile
    # that is never rewritten: an app update installs from them the apps it
    # does not bring, and goes back to them. An image with an app that has no
    # package keeps only the lockfile, and takes no app update.
    python3 generate-app-lock.py base-debs --lock app-lock.json \
        --dest "${ROOTFS_DIR}/opt/meticulous-base-debs" "${APP_LOCK_ARGS[@]}"
    python3 generate-app-lock.py check --lock "${ROOTFS_DIR}/opt/app-lock.json" --rootfs "${ROOTFS_DIR}"

    export LATEST_KERNEL=$(ls -Art ${LINUX_BUILD_DIR}/linux-image*.deb | tail -n 1) || true
    if [ -z ${LATEST_KERNEL} ]; then
        echo "No Kernel found"
        exit 1
    fi

    echo "Installing kernel"
    KERNEL=$(ls ${LINUX_BUILD_DIR} | grep "^linux-image-" | grep --invert-match dbg | tail -n 1)
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro "${LINUX_BUILD_DIR}:/opt/linux" apt -y install --reinstall /opt/linux/${KERNEL}

    echo "Installing mwifiex driver"
    mkdir -p ${ROOTFS_DIR}/lib/modules/LATEST/updates
    cp ${LINUX_BUILD_DIR}/bin_wlan/*.ko ${ROOTFS_DIR}/lib/modules/LATEST
    if [ -f ${LINUX_BUILD_DIR}/bin_wlan/mlanutl ]; then
        mkdir -p ${ROOTFS_DIR}/usr/local/bin
        cp -v ${LINUX_BUILD_DIR}/bin_wlan/mlanutl ${ROOTFS_DIR}/usr/local/bin/
        chmod 0755 ${ROOTFS_DIR}/usr/local/bin/mlanutl
    fi
    systemd-nspawn -D ${ROOTFS_DIR}  bash -lc 'pushd /lib/modules/LATEST && depmod -a $(basename $(pwd -P))'

    echo "Installing splash"
    export LATEST_SPLASH=$(ls -Art ${PSPLASH_BUILD_DIR}/psplash_*_arm64.deb | tail -n 1)
    if [ -z ${LATEST_SPLASH} ]; then
        echo "No psplash found"
        exit 1
    fi
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${PSPLASH_BUILD_DIR}:/opt/${PSPLASH_BUILD_DIR} bash -c "apt install -y /opt/${LATEST_SPLASH}"
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${PSPLASH_BUILD_DIR}:/opt/${PSPLASH_BUILD_DIR} bash -c "systemctl enable psplash-start"
    systemd-nspawn -D ${ROOTFS_DIR} --bind-ro ${PSPLASH_BUILD_DIR}:/opt/${PSPLASH_BUILD_DIR} bash -c "systemctl enable psplash-systemd"

    echo "Disabeling framebuffer tty getty"
    systemd-nspawn -D ${ROOTFS_DIR} bash -c "systemctl disable getty@"

    echo "Disabeling dnsmasq"
    systemd-nspawn -D ${ROOTFS_DIR} bash -c "systemctl disable dnsmasq"

    echo "Disableing NetworkManager-wait-online.service"
    rm -vf ${ROOTFS_DIR}/etc/systemd/system/network-online.target.wants/NetworkManager-wait-online.service

    echo "Building locales"
    sed -i ${ROOTFS_DIR}/etc/locale.gen -e "s/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/g"
    sed -i ${ROOTFS_DIR}/etc/locale.gen -e "s/# en_GB.UTF-8 UTF-8/en_GB.UTF-8 UTF-8/g"
    sed -i ${ROOTFS_DIR}/etc/locale.gen -e "s/# C.UTF-8 UTF-8/C.UTF-8 UTF-8/g"
    systemd-nspawn -D ${ROOTFS_DIR} bash -c "locale-gen"

    echo "Registering regulatory.db"
    systemd-nspawn -D ${ROOTFS_DIR} bash -c "update-alternatives --install /lib/firmware/regulatory.db regulatory.db /lib/firmware/regulatory.db-murata-2dl 40 --slave /lib/firmware/regulatory.db.p7s regulatory.db.p7s /lib/firmware/regulatory.db.p7s-murata-2dl"
    systemd-nspawn -D ${ROOTFS_DIR} bash -c "update-alternatives --set regulatory.db /lib/firmware/regulatory.db-murata-2dl"

    echo "Cleaning"
    systemd-nspawn -D ${ROOTFS_DIR} bash -lc "rm -rf /root/.cache"
    systemd-nspawn -D ${ROOTFS_DIR} bash -lc "apt autoclean -y"
}

function c_pack_tar() {

    echo "Packing tarball from folder ${ROOTFS_DIR}"
    chown root:root ${ROOTFS_DIR}
    OUTPUT_TARBAL=$(pwd)/meticulous-rootfs.tar.gz
    echo "Remove old tarball ${OUTPUT_TARBAL}"
    rm -f ${OUTPUT_TARBAL}
    pushd ${ROOTFS_DIR} >/dev/null
    echo "Compressing image"
    tar cf ${OUTPUT_TARBAL} . -I pigz
    popd >/dev/null
}

# Function to display help text
show_help() {
    cat <<EOF
Usage: ${0##*/} [OPTIONS]
Run various build functions for Debian, Dial and Dashboard.

By default --all should be used to build all components.
Specific components can be build by passing their names as options.

Available options:
    --all                     Execute all of the following steps
    --clean                   Clean the rootfs folder and start with a cleaned debian image
    --components              Update all components
    --tar                     Compress rootfs into a tarbal
    --help                    Displays this help and exits

EOF
}

any_selected=0
all_selected=0

declare -A steps
steps=(
    [a_unpack_base]=0
    [b_copy_components]=0
    [c_pack_tar]=0
)

# Parse command line arguments
for arg in "$@"; do
    case $arg in
    --clean) steps[a_unpack_base]=1 ;;
    --components) steps[b_copy_components]=1 ;;
    --tar) steps[c_pack_tar]=1 ;;
    --help)
        show_help
        exit 0
        ;;
    # Enable all steps via special case
    --all)
        all_selected=1
        steps[a_unpack_base]=1
        steps[b_copy_components]=1
        steps[c_pack_tar]=1
        ;;
    *)
        echo "Invalid option: $arg"
        show_help
        exit 1
        ;;
    esac
done

for key in a_unpack_base b_copy_components c_pack_tar; do
    if [ ${steps[$key]} -eq 1 ] ||
        [ $all_selected -eq 1 ]; then
        any_selected=1
        # Execute step
        $key
    fi
done

# print help if no step has been executed
if [ $any_selected -eq 0 ]; then
    show_help
fi
