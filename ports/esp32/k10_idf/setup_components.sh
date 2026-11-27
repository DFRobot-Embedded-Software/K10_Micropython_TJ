#!/bin/bash
# Install the IDF components this board compiles against.
# K10 sources stay as they are; only component revisions are pinned here.
set -euo pipefail

if [[ $# -ne 1 || -z ${1:-} ]]; then
    echo "usage: $0 IDF_PATH" >&2
    exit 1
fi

IDF_PATH=$1
COMPONENTS=$IDF_PATH/components
OVERLAY=$(cd "$(dirname "$0")" && pwd)
REPO_ROOT=$(cd "$OVERLAY/../../.." && pwd)

if [[ ! -d $IDF_PATH/tools ]]; then
    echo "ESP-IDF not found at $IDF_PATH" >&2
    exit 1
fi

ensure_repo() {
    local dest=$1 url=$2 rev=$3
    local toplevel=""
    if [[ -d $dest/.git ]]; then
        toplevel=$(git -C "$dest" rev-parse --show-toplevel)
    fi
    if [[ $toplevel != "$dest" ]]; then
        rm -rf "$dest"
        git clone --filter=blob:none "$url" "$dest"
    fi
    local head
    head=$(git -C "$dest" rev-parse HEAD)
    if [[ $head != "$rev" ]]; then
        git -C "$dest" fetch --depth 1 origin "$rev"
        git -C "$dest" checkout --detach FETCH_HEAD
    fi
}

echo "MicroPython submodules"
git -C "$REPO_ROOT" submodule update --init --filter=blob:none \
    lib/berkeley-db-1.xx \
    lib/tinyusb \
    lib/micropython-lib

echo "esp32-camera v2.0.15"
ensure_repo "$COMPONENTS/esp32-camera" \
    https://github.com/espressif/esp32-camera.git \
    229adc65d4c5833ca40f99f7a5dcc6018392022d

echo "esp-sr v2.0.0"
ensure_repo "$COMPONENTS/esp-sr" \
    https://github.com/espressif/esp-sr.git \
    1c0503e7e2dc5e1ecb2fd3da0a5d7e51e3574842

echo "esp-dl idfv5.3"
ensure_repo "$COMPONENTS/esp-dl" \
    https://github.com/espressif/esp-dl.git \
    78a81eb0a20c19ff2ad982850082784eba7594e1
cp "$OVERLAY/esp-dl/CMakeLists.txt" "$COMPONENTS/esp-dl/CMakeLists.txt"
cp "$OVERLAY/esp-dl/dl_image_warp_affine.cpp" "$COMPONENTS/esp-dl/dl_image_warp_affine.cpp"

echo "esp-code-scanner from esp-who v1.1.0"
WHO=$COMPONENTS/.esp-who-v1.1.0
who_top=""
if [[ -d $WHO/.git ]]; then
    who_top=$(git -C "$WHO" rev-parse --show-toplevel)
fi
if [[ $who_top != "$WHO" ]]; then
    rm -rf "$WHO"
    git clone --filter=blob:none --depth 1 --sparse --branch v1.1.0 \
        https://github.com/espressif/esp-who.git "$WHO"
    git -C "$WHO" sparse-checkout set components/esp-code-scanner
fi
rm -rf "$COMPONENTS/esp-code-scanner"
cp -a "$WHO/components/esp-code-scanner" "$COMPONENTS/esp-code-scanner"
cp "$OVERLAY/esp-code-scanner/include/esp_code_scanner.h" \
    "$COMPONENTS/esp-code-scanner/include/esp_code_scanner.h"

echo "K10 IDF components are ready"
