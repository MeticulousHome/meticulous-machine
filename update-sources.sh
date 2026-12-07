#!/usr/bin/env bash
set -eo pipefail

source config.sh

# Taken from var-debian
# get sources from git repository
# $1 - git repository
# $2 - branch name
# $3 - output dir
# $4 - commit id
function get_git_src() {
    if ! [ -d $3 ]; then
        echo "${3} does not exist, creating folder and empty repo"
        # clone src code
        mkdir -p ${3}
        pushd ${3}
        git -c init.defaultbranch=main init
        popd
    fi
    pushd ${3}

    repo_remote="origin"
    if [[ ! $(git config --get remote.${repo_remote}.url) ]]; then
        echo "Repository ${3} has no origin"
        git remote add origin ${1}
    fi
    # get the original cloning repo
    origin=$(git config --get remote.origin.url)
    echo "repo origin is \"${origin}\""
    if [ ${origin} != ${1} ]; then
        echo "Repository ${3} is not the original repository"
        echo "Original repository: ${origin}"
        echo "Current repository: ${1}"
        new_remote=$(basename ${1})
        if [ $(git config --get "remote.${new_remote}.url") ]; then
            echo "Using existing remote ${new_remote}"
        else
            echo "Creating new remote as ${new_remote}"
            git remote add ${new_remote} ${1}
        fi
        repo_remote=${new_remote}
    fi

    target=${4}
    if [ -z "${target}" ] || [ "${target}" == "HEAD" ]; then
        target=${2}
    fi

    if [ ${metadata_only} -eq 1 ]; then
        # History and trees only: no file contents, no working tree, no
        # submodules. Point the branch at the fetched commit without checking
        # it out, since a checkout would download every file.
        git fetch --depth 2 --filter=blob:none ${repo_remote} ${target}
        git update-ref refs/heads/${2} "$(git rev-parse 'FETCH_HEAD^{commit}')"
        git symbolic-ref HEAD refs/heads/${2}
    else
        git fetch --depth 2 ${repo_remote} --recurse-submodules ${target}
        git checkout FETCH_HEAD -B ${2} -f --recurse-submodules
        git reset --hard ${4}
        git submodule update --init
    fi

    {
        echo "Repository: $(basename ${3})"
        echo "URL: ${1}"
        echo "Branch: ${2}"
        echo "Commit: ${4}"
        echo "Last commit details:"
        git log -1 --pretty=format:"%h - %s (%cr) <%an>"
        echo
        echo "Modified files:"
        git diff --name-only HEAD~1 HEAD
    } > repository-info.txt

    echo "Generated repository information at: $(pwd)/repository-info.txt"
    echo "Content of repository-info.txt:"
    cat repository-info.txt

    popd
}

function install_ubuntu_dependencies() {
    echo "Installing host dependencies"
    if [ -z "$(which sudo)" ]; then
        apt update
        apt install -y sudo
    fi

    sudo apt update
    sudo apt install -y lsb-release

    ubuntu_release=$(lsb_release -cs)

    sudo rm -rf /etc/apt/sources.list.d/ubuntu.sources

    if [ -e /etc/apt/sources.list.d/ubuntu.sources ]; then
        echo "Ubuntu >= 24.04 detected"
        rm -rf /etc/apt/sources.list.d/ubuntu.sources
    fi

    echo "deb [arch=amd64] http://archive.ubuntu.com/ubuntu/  ${ubuntu_release} main restricted universe multiverse" | sudo tee /etc/apt/sources.list
    echo "deb [arch=amd64] http://archive.ubuntu.com/ubuntu/  ${ubuntu_release}-updates main restricted universe multiverse" | sudo tee -a /etc/apt/sources.list
    echo "deb [arch=amd64] http://security.ubuntu.com/ubuntu/ ${ubuntu_release}-security main restricted universe multiverse" | sudo tee -a /etc/apt/sources.list

    echo "deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports/ ${ubuntu_release} main restricted universe multiverse" | sudo tee /etc/apt/sources.list.d/ubuntu_arm64.list
    echo "deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports/ ${ubuntu_release}-updates main restricted universe multiverse" | sudo tee -a /etc/apt/sources.list.d/ubuntu_arm64.list
    echo "deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports/ ${ubuntu_release}-security main restricted universe multiverse" | sudo tee -a /etc/apt/sources.list.d/ubuntu_arm64.list

    sudo dpkg --add-architecture 'arm64'

    sudo apt update
    sudo apt -y install libssl-dev:arm64
    sudo apt -y install ${HOST_PACKAGES}

    if [ -z "$(which node)" ]; then
        curl -fsSL https://deb.nodesource.com/setup_current.x | sudo -E bash - &&
            sudo apt-get install -y nodejs
    fi

    if [ -z "$(which pio)" ]; then
        wget -O get-platformio.py https://raw.githubusercontent.com/platformio/platformio-core-installer/master/get-platformio.py
        python3 get-platformio.py
        echo "export PATH=$PATH:$HOME/.platformio/penv/bin" >>$HOME/.bashrc
        export PATH=$PATH:$HOME/.platformio/penv/bin
        rm get-platformio.py
        rm -rf .piocore-installer-*
    fi
    if [ -z "$(which bundle)" ]; then
        sudo apt install -y ruby ruby-bundler
    fi
}

function update_debian() {
    echo "Cloning / Updating Debian Repository"
    get_git_src ${DEBIAN_GIT} ${DEBIAN_BRANCH} \
        ${DEBIAN_SRC_DIR} ${DEBIAN_REV}
}

function update_backend() {
    echo "Cloning / Updating Backend Repository"
    get_git_src ${BACKEND_GIT} ${BACKEND_BRANCH} \
        ${BACKEND_SRC_DIR} ${BACKEND_REV}
}

function update_watcher() {
    echo "Cloning / Updating Watcher Repository"
    get_git_src ${WATCHER_GIT} ${WATCHER_BRANCH} \
        ${WATCHER_SRC_DIR} ${WATCHER_REV}
}

function update_dial() {
    echo "Cloning / Updating Dial Repository"
    get_git_src ${DIAL_GIT} ${DIAL_BRANCH} \
        ${DIAL_SRC_DIR} ${DIAL_REV}
    # The Dial's package version counts the commits (qt/scripts/package-deb.sh).
    if [ ${metadata_only} -eq 0 ]; then
        pushd ${DIAL_SRC_DIR}
        git fetch --unshallow || true
        popd
    fi
}


function update_web() {
    echo "Cloning / Updating WebApp Repository"
    get_git_src ${WEB_APP_GIT} ${WEB_APP_BRANCH} \
        ${WEB_APP_SRC_DIR} ${WEB_APP_REV}
}

function update_firmware() {
    echo "Cloning / Updating Firmware Repository"
    get_git_src ${FIRMWARE_GIT} ${FIRMWARE_BRANCH} \
        ${FIRMWARE_SRC_DIR} ${FIRMWARE_REV}
    if [ ${metadata_only} -eq 0 ]; then
        pushd ${FIRMWARE_SRC_DIR}
        git fetch --unshallow
        popd
    fi
}

function update_plotter() {
    echo "Cloning / Updating Plotter UI Repository"
    get_git_src ${PLOTTER_UI_GIT} ${PLOTTER_UI_BRANCH} \
        ${PLOTTER_UI_SRC_DIR} ${PLOTTER_UI_REV}
    pushd $PLOTTER_UI_SRC_DIR
    popd
}

function update_mobile() {
    echo "Cloning / Updating Mobile App Repository"
    get_git_src ${MOBILE_GIT} ${MOBILE_BRANCH} \
        ${MOBILE_SRC_DIR} ${MOBILE_REV}
    pushd $MOBILE_SRC_DIR
    npm ci
    if [[ "$OSTYPE" == "darwin"* ]]; then
        echo "Detected macOS. Installing iOS dependencies."
        bundle install
        npx pod-install
    fi
    popd
}


function update_rauc() {
    echo "Cloning / Updating rauc and rauc-hawkbit-updater Repositories"
    get_git_src ${RAUC_GIT} ${RAUC_BRANCH} \
        ${RAUC_SRC_DIR} ${RAUC_REV}

    get_git_src ${HAWKBIT_GIT} ${HAWKBIT_BRANCH} \
        ${HAWKBIT_SRC_DIR} ${HAWKBIT_REV}
}

function update_linux() {
    echo "Cloning / Updating linux Repositories"
    get_git_src ${LINUX_GIT} ${LINUX_BRANCH} \
        ${LINUX_SRC_DIR} ${LINUX_REV}

    echo "Cloning / Updating mwifiex for linux Repository"
    get_git_src ${MWIFIEX_GIT} ${MWIFIEX_BRANCH} \
        ${MWIFIEX_SRC_DIR} ${MWIFIEX_REV}

    echo "Cloning / Updating mlanutl source Repository"
    get_git_src ${MLANUTL_GIT} ${MLANUTL_BRANCH} \
        ${MLANUTL_SRC_DIR} ${MLANUTL_REV}
}

function update_uboot() {
    echo "Cloning / Updating uboot Repositories"
    get_git_src ${UBOOT_GIT} ${UBOOT_BRANCH} \
        ${UBOOT_SRC_DIR} ${UBOOT_REV}

    get_git_src ${ATF_GIT} ${ATF_BRANCH} \
        ${ATF_SRC_DIR} ${ATF_REV}

    get_git_src ${IMX_MKIMAGE_GIT} ${IMX_MKIMAGE_BRANCH} \
        ${IMX_MKIMAGE_SRC_DIR} ${IMX_MKIMAGE_REV}
}

function update_psplash() {
    echo "Cloning / Updating psplash Repositories"
    get_git_src ${PSPLASH_GIT} ${PSPLASH_BRANCH} \
        ${PSPLASH_SRC_DIR} ${PSPLASH_REV}
}

function update_crash_reporter() {
    echo "Cloning / Updating Crash Reporter Repository"
    get_git_src ${CRASH_REPORTER_GIT} ${CRASH_REPORTER_BRANCH} \
        ${CRASH_REPORTER_SRC_DIR} ${CRASH_REPORTER_REV}
}

function show_help() {
    cat <<EOF
Usage: ${0##*/} [OPTIONS]
Run various functions to install dependencies and checkout or update components.

By default --all functions should be used to get a full initial checkout.
Specific components can be fetched and updated by passing their names as options.

Available options:
    --all                           Checkout / Update All repositories except for the firmware
    --image [IMAGE]                 Checkout a specific image version / pinning
    --metadata-only                 Fetch only commits and trees, without file contents
                                    or a working tree (enough for generate-build-info.sh).
                                    Meant for fresh directories: an existing checkout is
                                    left out of sync with its branch.

    --install_ubuntu_dependencies   Install dependencies for Ubuntu

    --debian                        Checkout / Update Debian repository
    --backend                       Checkout / Update Backend repository
    --watcher                       Checkout / Update Watcher repository
    --dial                          Checkout / Update Dial repository
    --dash / --dashboard            Checkout / Update Dashboard repository
    --web / --webapp                Checkout / Update WebApp repository
    --linux / --kernel              Checkout / Update Linux Kernel repository
    --uboot / --bootloader          Checkout / Update U-Boot repository
    --rauc                          Checkout / Update rauc and rauc-hawkbit-updater repositories
    --firmware                      Checkout / Update Firmware repository (Requires explicit access)
    --mobile                        Checkout / Update Mobile app repository (Requires explicit access)
    --history                       Checkout / Update History UI repository (Requires explicit access)
    --plotter                       Checkout / Update Plotter UI repository (Requires explicit access)
    --rauc                          Checkout / Update rauc and rauc-hawkbit-updatere repositories
    --psplash / --splash            Checkout / Update psplash repository
    --help                          Display this help and exit
EOF
}

any_selected=0
all_selected=0
metadata_only=0
firmware_selected=0
mobile_selected=0
install_ubuntu_dependencies_selected=0
plotter_ui_selected=0
declare -A steps
steps=(
    [update_debian]=0
    [update_backend]=0
    [update_watcher]=0
    [update_dial]=0
    [update_web]=0
    [update_linux]=0
    [update_uboot]=0
    [update_rauc]=0
    [update_psplash]=0
    [update_crash_reporter]=0
)

# Parse command line arguments, enable steps when selected
while [[ $# -gt 0 ]]; do
    arg="$1"

    case $arg in
        --image)
            if [[ -n $2 && $2 != --* ]]; then
                IMAGE_NAME="$2"
                shift
            else
                echo "Error: --image requires a NAME argument."
                exit 1
            fi
            ;;
        --install_ubuntu_dependencies) install_ubuntu_dependencies_selected=1 ;;
        --debian) steps[update_debian]=1 ;;
        --backend) steps[update_backend]=1 ;;
        --watcher) steps[update_watcher]=1 ;;
        --dial) steps[update_dial]=1 ;;
        --web) steps[update_web]=1 ;;
        --webapp) steps[update_web]=1 ;;
        --firmware) firmware_selected=1 ;;
        --mobile) mobile_selected=1 ;;
        --rauc) steps[update_rauc]=1 ;;
        --plotter) plotter_ui_selected=1 ;;
        --linux) steps[update_linux]=1 ;;
        --kernel) steps[update_linux]=1 ;;
        --uboot) steps[update_uboot]=1 ;;
        --bootloader) steps[update_uboot]=1 ;;
        --psplash) steps[update_psplash]=1 ;;
        --splash) steps[update_psplash]=1 ;;
        --crash) steps[update_crash_reporter]=1 ;;
        --crash-reporter) steps[update_crash_reporter]=1 ;;
        --help) show_help; exit 0 ;;

        # Enable all steps via special case
        --all) all_selected=1 ;;
        --metadata-only) metadata_only=1 ;;
        *)
            echo "Invalid option: $arg"
            show_help
            exit 1
            ;;
        esac
    shift # Shift past the argument
done

if [[ ${IMAGE_NAME} && ${IMAGE_NAME} != "nightly" ]]; then
    VERSIONS_FILE="images/${IMAGE_NAME}.versions.sh"
    if [[ -f "$VERSIONS_FILE" ]]; then
        echo "Sourcing $VERSIONS_FILE"
        source "$VERSIONS_FILE"
    else
        echo "Versions file $VERSIONS_FILE does not exist."
        exit 1
    fi
elif [[ ${IMAGE_NAME} == "nightly" ]]; then
    echo "Nightly image was requested, always using the defaults in config.sh"
else
    echo "No image name provided, using default versions."
fi

if [ ${install_ubuntu_dependencies_selected} -eq 1 ]; then
    install_ubuntu_dependencies
    any_selected=1
fi

for key in "${!steps[@]}"; do
    if [ ${steps[$key]} -eq 1 ] ||
        [ $all_selected -eq 1 ]; then
        any_selected=1
        # Execute step
        $key
    fi
done

if [ ${firmware_selected} -eq 1 ]; then
    update_firmware
    any_selected=1
fi

if [ ${mobile_selected} -eq 1 ]; then
    update_mobile
    any_selected=1
fi

if [ ${plotter_ui_selected} -eq 1 ]; then
    update_plotter
    any_selected=1
fi

# Print help if no step has been executed
if [ $any_selected -eq 0 ]; then
    show_help
fi
