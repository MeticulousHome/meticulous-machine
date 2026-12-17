#!/usr/bin/env bash
set -eo pipefail

source config.sh

function warn() {
    echo "WARNING: $*" >&2
    if [ -n "${GITHUB_ACTIONS:-}" ]; then
        echo "::warning::$*"
    fi
}

# The web app, the plotter, the crash reporter and the firmware have no
# packaging of their own: package-app-deb.sh makes the .deb that make-rootfs.sh
# installs. A checkout that cannot be given a version, as the ones the legacy
# images pin, gets none, and make-rootfs.sh copies its files as it always did.

# Print the version of the .deb for an app checkout, nothing when it cannot be
# given one. Called before the build: what the build rewrites in the checkout
# (package-lock.json, Cargo.lock) must not make the version dirty.
# $1 - component, as package-app-deb.sh names it
# $2 - checkout
function app_deb_version() {
    local status=0
    bash package-app-deb.sh version --component "$1" --src "$2" || status=$?
    if [ ${status} -ne 0 ] && [ ${status} -ne 3 ]; then
        return ${status}
    fi
}

# True when a failed package-app-deb.sh run only means "no package": the
# checkout or build has no version (3), or, away from CI, this host has nothing
# to run dpkg-deb with (4). CI must not lose a package to a broken runner.
# $1 - exit status of package-app-deb.sh
function ships_unpackaged() {
    [ "$1" -eq 3 ] || { [ "$1" -eq 4 ] && [ -z "${GITHUB_ACTIONS:-}" ]; }
}

# Fill an app's build folder, which is all the image build gets: with the .deb,
# or else with a copy of the build output under unpackaged/. Emptied first,
# because make-rootfs.sh prefers a .deb and would take one from an older build.
# What it leaves there is cached by CI: bump APP_BUILD_LAYOUT in config.sh when
# that changes.
# $1 - component, as package-app-deb.sh names it
# $2 - checkout
# $3 - build output
# $4 - build folder
# $5 - version from app_deb_version
function package_app() {
    local component=$1 src_dir=$2 build_output=$3 build_dir=$4 version=$5

    rm -rf "${build_dir:?}"
    mkdir -p "${build_dir}"
    if [ ! -e "${build_output}" ]; then
        warn "${component}: no build output at ${build_output}, nothing to package"
        return
    fi
    if [ -n "${version}" ]; then
        local status=0
        bash package-app-deb.sh build --component "${component}" --src "${src_dir}" \
            --input "${build_output}" --out "${build_dir}" --version "${version}" || status=$?
        if [ ${status} -eq 0 ]; then
            return
        elif ! ships_unpackaged ${status}; then
            exit ${status}
        fi
        warn "${component}: no .deb could be built on this host, it ships without one"
    else
        warn "${component}: ${src_dir} cannot be given a package version, it ships without a .deb"
    fi
    mkdir -p "${build_dir}/unpackaged"
    cp -r "${build_output}" "${build_dir}/unpackaged/"
}

function build_debian() {
    echo "Building debian"

    pushd $DEBIAN_SRC_DIR >/dev/null
    sudo ./create_rootfs.sh
    popd >/dev/null
}

# The Dial (Qt Quick) builds in Docker: qt/scripts/package-deb.sh builds the image of Debian bookworm's
# Qt 6.4 with the arm64 cross compiler (qt/docker/Dockerfile.bookworm), then the binary and the package.
# qt/build/machine/ gets meticulous-dial.deb, which make-rootfs.sh installs, and the binary with its
# symbols, which build-component.yml uploads to Sentry.
function build_dial() {
    echo "Building Dial app"
    pushd $DIAL_SRC_DIR >/dev/null
    rm -rf qt/build/machine
    mkdir -p qt/build/machine
    # Its first line is the package's path (all of its output is read: no SIGPIPE under pipefail).
    deb=$(bash qt/scripts/package-deb.sh | sed -n 1p)
    cp -v "${deb}" qt/build/machine/meticulous-dial.deb
    cp -v qt/build/arm64/meticulous-dial-qt qt/build/machine/
    popd >/dev/null
}

function build_web() {
    echo "Building WebApp"
    local version
    version=$(app_deb_version web "${WEB_APP_SRC_DIR}")
    pushd $WEB_APP_SRC_DIR >/dev/null
    npm install
    npm run build
    popd >/dev/null
    package_app web "${WEB_APP_SRC_DIR}" "${WEB_APP_SRC_DIR}/out" "${WEB_APP_BUILD_DIR}" "${version}"
}

function build_uboot() {
    if [ ! -d $UBOOT_SRC_DIR ]; then
        echo "uboot is not checked out. Skipping"
        return
    fi

    echo -e "\033[1;32mBuilding Uboot\033[0m"
    if [ ! $(uname -m) == "aarch64" ]; then
        export CROSS_COMPILE="aarch64-linux-gnu-"
        export ARCH="arm64"
        echo -e "\033[1;32mSetting \033[1;34mCROSS_COMPILE=\033[1;35m${CROSS_COMPILE}\033[0m and \033[1;34mARCH=\033[1;35m${ARCH}\033[0m"
    fi

    pushd $UBOOT_SRC_DIR >/dev/null
    make mrproper
    make imx8mn_var_som_meticulous_defconfig
    make -j`nproc`
    echo "Finished building U-Boot"
    popd >/dev/null

    pushd $ATF_SRC_DIR >/dev/null
    echo "Building ATF"
	sed -i 's|ERRORS := -Werror|ERRORS := -Werror -Wno-error=array-bounds|' Makefile
	sed -i '/TF_LDFLAGS.*--gc-sections/a TF_LDFLAGS        +=      --no-warn-rwx-segment' Makefile
    LDFLAGS="" make PLAT=imx8mn clean
    LDFLAGS="" make PLAT=imx8mn bl31
    popd >/dev/null

    cp -v ${ATF_SRC_DIR}/build/imx8mn/release/bl31.bin ${IMX_MKIMAGE_SRC_DIR}/iMX8M/bl31.bin
	cp -v ${IMX_BOOT_TOOLS_SRC_DIR}/ddr4_imem_1d_201810.bin ${IMX_MKIMAGE_SRC_DIR}/iMX8M/ddr4_imem_1d_201810.bin
	cp -v ${IMX_BOOT_TOOLS_SRC_DIR}/ddr4_dmem_1d_201810.bin ${IMX_MKIMAGE_SRC_DIR}/iMX8M/ddr4_dmem_1d_201810.bin
	cp -v ${IMX_BOOT_TOOLS_SRC_DIR}/ddr4_imem_2d_201810.bin ${IMX_MKIMAGE_SRC_DIR}/iMX8M/ddr4_imem_2d_201810.bin
	cp -v ${IMX_BOOT_TOOLS_SRC_DIR}/ddr4_dmem_2d_201810.bin ${IMX_MKIMAGE_SRC_DIR}/iMX8M/ddr4_dmem_2d_201810.bin
	cp -v ${UBOOT_SRC_DIR}/u-boot.bin                               ${IMX_MKIMAGE_SRC_DIR}/iMX8M/
	cp -v ${UBOOT_SRC_DIR}/u-boot-nodtb.bin                         ${IMX_MKIMAGE_SRC_DIR}/iMX8M/
	cp -v ${UBOOT_SRC_DIR}/spl/u-boot-spl.bin                       ${IMX_MKIMAGE_SRC_DIR}/iMX8M/
	cp -v ${UBOOT_SRC_DIR}/arch/arm/dts/imx8mn-var-som-symphony.dtb ${IMX_MKIMAGE_SRC_DIR}/iMX8M/
    cp -v ${UBOOT_SRC_DIR}/tools/mkimage                            ${IMX_MKIMAGE_SRC_DIR}/iMX8M/mkimage_uboot

    # imx-mkimage needs to be patched for non-evk boards
    cp -v ${IMX_BOOT_TOOLS_SRC_DIR}/imx-boot/*.patch ${IMX_MKIMAGE_SRC_DIR}
    pushd ${IMX_MKIMAGE_SRC_DIR}

    git checkout -f

    git apply 0001-iMX8M-soc-allow-dtb-override.patch
    git apply 0002-iMX8M-soc-change-padding-of-DDR4-and-LPDDR4-DMEM-fir.patch
	make SOC=iMX8MN flash_ddr4_evk dtbs=imx8mn-var-som-symphony.dtb

    popd >/dev/null

    mkdir -p ${BOOTLOADER_BUILD_DIR} || true
	cp -v ${IMX_MKIMAGE_SRC_DIR}/iMX8M/flash.bin ${BOOTLOADER_BUILD_DIR}/imx-boot-sd.bin

    mkimage -A arm -O linux -T script -C none -a 0 -e 0 -n "Meticulous Boot Script" -d rauc-config/u-boot.cmd ${BOOTLOADER_BUILD_DIR}/u-boot.scr
}


function build_kernel() {
    if [ ! -d $LINUX_SRC_DIR ]; then
        echo "Linux Kernel is not checked out. Skipping"
        return
    fi

    echo -e "\033[1;32mBuilding Linux Kernel\033[0m"

    mkdir -p ${LINUX_BUILD_DIR}
    rm -rf ${LINUX_BUILD_DIR}/*
    local murata_regdb_cert="$(pwd)/config/usr/lib/firmware/nxp/murata/files/2DL/murata.hex"
    pushd $LINUX_SRC_DIR >/dev/null
    if [ ! $(uname -m) == "aarch64" ]; then
        export CROSS_COMPILE="aarch64-linux-gnu-"
        export ARCH="arm64"
        echo -e "\033[1;32mSetting \033[1;34mCROSS_COMPILE=\033[1;35m${CROSS_COMPILE}\033[0m and \033[1;34mARCH=\033[1;35m${ARCH}\033[0m"
    fi

    export DEBEMAIL="Mimoja <mimoja@meticuloushome.com>"
    export DPKG_DEB_COMPRESSOR_TYPE=xz
    export DEB_BUILD_OPTIONS="parallel=`nproc`"
    make mrproper
    if [ -f "${murata_regdb_cert}" ]; then
        echo "Installing Murata 2DL regulatory certificate into kernel source"
        cp -v "${murata_regdb_cert}" net/wireless/certs/murata.hex
    fi
    make imx8_var_meticulous_defconfig
    make -j`nproc` Image modules dtbs
    make -j`nproc` bindeb-pkg
    popd >/dev/null

    mv -v ${COMPONENTS_DIR}/linux-*.deb ${LINUX_BUILD_DIR}/
    mv -v ${COMPONENTS_DIR}/linux-*.buildinfo ${LINUX_BUILD_DIR}/
    mv -v ${COMPONENTS_DIR}/linux-*.changes ${LINUX_BUILD_DIR}/

    echo -e "\033[1;32mBuilding out-of-tree mwifiex driver\033[0m"
    export KERNELDIR="$(pwd)/${LINUX_SRC_DIR}"
    mlanutl_external_top="$(pwd)/${MLANUTL_SRC_DIR}"
    mlanutl_external_src="$(pwd)/${MLANUTL_SRC_DIR}/mapp/mlanutl"

    pushd $MWIFIEX_SRC_DIR >/dev/null
    if [ ! $(uname -m) == "aarch64" ]; then
        export CROSS_COMPILE="aarch64-linux-gnu-"
        export ARCH="arm64"
        echo -e "\033[1;32mSetting \033[1;34mCROSS_COMPILE=\033[1;35m${CROSS_COMPILE}\033[0m and \033[1;34mARCH=\033[1;35m${ARCH}\033[0m"
    fi
    # patch the Makefile to use all cores
    sed -i 's/$(MAKE) -C/$(MAKE) -j`nproc` -C/' Makefile

    make build
    mlanutl_src=""
    mlanutl_top=""
    if [ -d mapp/mlanutl ]; then
        mlanutl_src="$(pwd)/mapp/mlanutl"
        mlanutl_top="$(pwd)"
    elif [ -d "${mlanutl_external_src}" ]; then
        mlanutl_src="${mlanutl_external_src}"
        mlanutl_top="${mlanutl_external_top}"
    fi
    if [ -n "${mlanutl_src}" ]; then
        echo -e "\033[1;32mBuilding mlanutl from ${mlanutl_src}\033[0m"
        mkdir -p bin_wlan
        make -C "${mlanutl_src}" clean
        make -C "${mlanutl_top}" mapp/mlanutl CC="${CROSS_COMPILE:-}gcc" KERNELDIR="${KERNELDIR}"
        cp -v "${mlanutl_top}/mlanutl" "$(pwd)/bin_wlan/"
    else
        echo "mlanutl source was not found" >&2
        exit 1
    fi
    popd >/dev/null
    mv -v ${MWIFIEX_SRC_DIR}/bin_wlan ${LINUX_BUILD_DIR}/
}

function build_firmware() {
    PLATFORMIO_FRAMEWORK="${HOME}/.platformio/packages/framework-arduinoespressif32"
    if [ -d $FIRMWARE_SRC_DIR ]; then
        echo "Building Firmware for ESP32"
        pushd $FIRMWARE_SRC_DIR >/dev/null
        if [ $(uname -s) == "Darwin" ]; then
            pio pkg update
        fi

        pio run -e fika_latest-s3
        popd >/dev/null

        mkdir -p ${FIRMWARE_OUT_DIR}/esp32-s3
        cp -v ${PLATFORMIO_FRAMEWORK}/tools/partitions/boot_app0.bin ${FIRMWARE_OUT_DIR}/esp32-s3/
        cp -v ${FIRMWARE_SRC_DIR}/.pio/build/fika_latest-s3/bootloader.bin ${FIRMWARE_OUT_DIR}/esp32-s3/
        cp -v ${FIRMWARE_SRC_DIR}/.pio/build/fika_latest-s3/partitions.bin ${FIRMWARE_OUT_DIR}/esp32-s3/
        cp -v ${FIRMWARE_SRC_DIR}/.pio/build/fika_latest-s3/firmware.bin ${FIRMWARE_OUT_DIR}/esp32-s3/

        # The package takes the version stamped into firmware.bin. Without a
        # usable one (a dirty tree, no tag to describe from) there is no
        # package and make-rootfs.sh copies the files.
        rm -f "${FIRMWARE_OUT_DIR}"/meticulous-firmware_*.deb
        local status=0
        bash package-app-deb.sh build --component firmware --src "${FIRMWARE_SRC_DIR}" \
            --input "${FIRMWARE_OUT_DIR}" --out "${FIRMWARE_OUT_DIR}" || status=$?
        if [ ${status} -ne 0 ]; then
            ships_unpackaged ${status} || exit ${status}
            warn "firmware: no .deb for this firmware.bin (package-app-deb.sh says why), it ships without one"
        fi
    else
        echo "Firmware is not checked out. Skipping"
    fi
}

function build_plotter() {
    if [ -d $PLOTTER_UI_SRC_DIR ]; then
        echo "Building Plotter"
        local version
        version=$(app_deb_version plotter "${PLOTTER_UI_SRC_DIR}")
        pushd $PLOTTER_UI_SRC_DIR >/dev/null
        npm install
        npm run build
        popd >/dev/null
        package_app plotter "${PLOTTER_UI_SRC_DIR}" "${PLOTTER_UI_SRC_DIR}/build" "${PLOTTER_UI_BUILD_DIR}" "${version}"
    else
        echo "Plotter is not checked out. Skipping"
    fi
}

function build_rauc() {
    echo "Building RAUC and Hawkbit Updater inside a container"

    # Build the rauc deb package for x86 and arm64
    echo "Building rauc deb package (arm64)..."
    docker run --platform arm64 --rm -v ./${RAUC_BUILD_DIR}:/debs -e CCACHE_DIR=/debs/.ccache -e DEBIAN_FRONTEND=noninteractive -v ./${RAUC_SRC_DIR}:/debs/workspace ${DOCKER_DEB_BUILER_IMAGE}:latest /bin/bash -c "\
        cd /debs/workspace && \
        git config --global --add safe.directory '*' && \
        mk-build-deps -r -i debian/control -t 'apt-get -y -o Debug::pkgProblemResolver=yes --no-install-recommends' && \
        dpkg-buildpackage -b -rfakeroot -us -uc"

    echo "Building rauc deb package (amd64)..."
    docker run --platform amd64 --rm -v ./${RAUC_BUILD_DIR}:/debs -e CCACHE_DIR=/debs/.ccache -e DEBIAN_FRONTEND=noninteractive  -v ./${RAUC_SRC_DIR}:/debs/workspace ${DOCKER_DEB_BUILER_IMAGE}:latest /bin/bash -c "\
        cd /debs/workspace && \
        git config --global --add safe.directory '*' && \
        mk-build-deps -r -i debian/control -t 'apt-get -y -o Debug::pkgProblemResolver=yes --no-install-recommends' && \
        dpkg-buildpackage -b -rfakeroot -us -uc"

    # Build the rauc-hawkbit-updater deb package for arm64 only
    echo "Building hawkbit updater deb package (arm64)..."
    docker run --platform arm64 --rm -v ./${RAUC_BUILD_DIR}:/debs -e CCACHE_DIR=/debs/.ccache -e DEBIAN_FRONTEND=noninteractive -v ./${HAWKBIT_SRC_DIR}:/debs/workspace ${DOCKER_DEB_BUILER_IMAGE}:latest /bin/bash -c "\
        cd /debs/workspace && \
        git config --global --add safe.directory '*' && \
        mk-build-deps -r -i debian/control -t 'apt-get -y -o Debug::pkgProblemResolver=yes --no-install-recommends' && \
        dpkg-buildpackage -b -rfakeroot -us -uc"
}

function build_psplash(){
    echo "Building psplash deb inside a container"

    docker run --platform arm64 --rm -v ./${PSPLASH_BUILD_DIR}:/debs -e CCACHE_DIR=/debs/.ccache -e DEBIAN_FRONTEND=noninteractive -v ./${PSPLASH_SRC_DIR}:/debs/workspace ${DOCKER_DEB_BUILER_IMAGE}:latest /bin/bash -c "\
        cd /debs/workspace && \
        git config --global --add safe.directory '*' && \
        mk-build-deps -r -i debian/control -t 'apt-get -y -o Debug::pkgProblemResolver=yes --no-install-recommends' && \
        dpkg-buildpackage -b -rfakeroot -us -uc"
}

function build_docker() {
    if ! docker buildx inspect meticulous-builder 2>&1 1>/dev/null; then
        docker buildx create --name meticulous-builder --driver docker-container --bootstrap
    fi
    # Docker currently does not support multi-platform builds for buildx
    docker buildx build --builder meticulous-builder --platform linux/arm64,linux/amd64 -t ${DOCKER_DEB_BUILER_IMAGE}:latest -f deb-builder.Dockerfile .
    # So we export the images separately
    docker build --platform linux/arm64 -t ${DOCKER_DEB_BUILER_IMAGE}:latest-arm64 -f deb-builder.Dockerfile .
    docker build --platform linux/amd64 -t ${DOCKER_DEB_BUILER_IMAGE}:latest-amd64 -f deb-builder.Dockerfile .
}

# The backend and the watcher share the log redaction rules as a submodule and
# share the per-device key that makes their tokens match. Check that the pinned
# commit for the submodule is the same in both of them
function check_redactor_pins() {
    if [ -d "$BACKEND_SRC_DIR" ] && [ -d "$WATCHER_SRC_DIR" ]; then
        bash scripts/check-redactor-pins.sh
    fi
}

function build_backend() {
    if [ -d $BACKEND_SRC_DIR ]; then
        echo "Building Backend .deb package"
        mkdir -p ${BACKEND_BUILD_DIR}
        local abs_build_dir=$(cd "${BACKEND_BUILD_DIR}" && pwd)
        pushd $BACKEND_SRC_DIR >/dev/null
        bash build-deb.sh arm64 "${abs_build_dir}"
        popd >/dev/null
    else
        echo "Backend is not checked out. Skipping"
    fi
}

function build_watcher() {
    if [ -d $WATCHER_SRC_DIR ]; then
        echo "Building Watcher .deb package"
        mkdir -p ${WATCHER_BUILD_DIR}
        local abs_build_dir=$(cd "${WATCHER_BUILD_DIR}" && pwd)
        pushd $WATCHER_SRC_DIR >/dev/null
        bash build-deb.sh arm64 "${abs_build_dir}"
        popd >/dev/null
    else
        echo "Watcher is not checked out. Skipping"
    fi
}

function build_crash_reporter() {
    if [ -d $CRASH_REPORTER_SRC_DIR ]; then
        echo "Building Crash Report"
        local version
        version=$(app_deb_version crash-reporter "${CRASH_REPORTER_SRC_DIR}")
        #build the Docker image
        docker build -t build-reporter "$CRASH_REPORTER_SRC_DIR"
        # run the container to build the binary
        # we must know the absolute path for the crash-reporter component directory to mount the volume
        echo "cwd: $(pwd)"
        sudo docker run --rm -v $(pwd)/$CRASH_REPORTER_SRC_DIR:/systemd-crash-reporter build-reporter
        package_app crash-reporter "${CRASH_REPORTER_SRC_DIR}" \
            "${CRASH_REPORTER_SRC_DIR}/target/aarch64-unknown-linux-gnu/release/crash-reporter" \
            "${CRASH_REPORTER_BUILD_DIR}" "${version}"
    else
        echo "Crash Reporter is not checked out. Skipping"
    fi
}


# Function to display help text
show_help() {
    cat <<EOF
Usage: ${0##*/} [OPTIONS]
Run various build functions for Debian, Dial and Dashboard.

By default --all should be used to build all components.
Specific components can be build by passing their names as options.

Available options:
    --all                     Build all components
    --debian                  Build Debian
    --backend                 Build Backend .deb package
    --watcher                 Build Watcher .deb package
    --dial                    Build Dial application
    --web  | --webapp         Build WebApp application
    --firmware                Build ESP32 Firmware
    --linux | --kernel        Build Linux Kernel
    --uboot | --bootloader    Build U-Boot
    --rauc                    Build RAUC and rauc-hawkbit-updater
    --docker                  Build Docker image for building debian packages (not intcluded in --all)
    --history                 Build History UI
    --psplash | --splash      Build psplash
    --crash                   Build systemd crash reporter for sentry
    --help                    Displays this help and exits

EOF
}

any_selected=0
docker_selected=0
all_selected=0
declare -A steps
steps=(
    [build_debian]=0
    [build_backend]=0
    [build_watcher]=0
    [build_dial]=0
    [build_web]=0
    [build_firmware]=0
    [build_plotter]=0
    [build_kernel]=0
    [build_uboot]=0
    [build_rauc]=0
    [build_psplash]=0
    [build_crash_reporter]=0
)

# Parse command line arguments
for arg in "$@"; do
    case $arg in
    --debian) steps[build_debian]=1 ;;
    --backend) steps[build_backend]=1 ;;
    --watcher) steps[build_watcher]=1 ;;
    --dial) steps[build_dial]=1 ;;
    --web) steps[build_web]=1 ;;
    --webapp) steps[build_web]=1 ;;
    --firmware) steps[build_firmware]=1 ;;
    --plotter) steps[build_plotter]=1 ;;
    --kernel) steps[build_kernel]=1 ;;
    --linux) steps[build_kernel]=1 ;;
    --uboot) steps[build_uboot]=1 ;;
    --bootloader) steps[build_uboot]=1 ;;
    --rauc) steps[build_rauc]=1 ;;
    --docker) docker_selected=1 ;;
    --psplash) steps[build_psplash]=1 ;;
    --splash) steps[build_psplash]=1 ;;
    --crash) steps[build_crash_reporter]=1 ;;
    --crash-reporter) steps[build_crash_reporter]=1 ;;
    --help)
        show_help
        exit 0
        ;;
    # Enable all steps via special case
    --all) all_selected=1 ;;
    *)
        echo "Invalid option: $arg"
        show_help
        exit 1
        ;;
    esac
done

if [ $docker_selected -eq 1 ]; then
    build_docker
    any_selected=1
fi

# Before anything is built, not per-component: a mismatch is a property of the
# pair, and finding out after the backend .deb is already built wastes the build.
if [ ${steps[build_backend]} -eq 1 ] ||
    [ ${steps[build_watcher]} -eq 1 ] ||
    [ $all_selected -eq 1 ]; then
    check_redactor_pins
fi

for key in "${!steps[@]}"; do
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
