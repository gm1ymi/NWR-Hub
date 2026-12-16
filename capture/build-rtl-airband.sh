#!/bin/bash
# build-rtl-airband.sh — Build & install a pinned release of RTLSDR-Airband with NFM support on Pi 4.
# Run as root on the Pi: sudo /opt/nwr/capture/build-rtl-airband.sh
#
# Override pinned version if needed:
#   RTLSDR_AIRBAND_REF=v7.0.1 RTLSDR_AIRBAND_COMMIT=040caa693207e7fca0ef9fb2bc1048ea71bdc3f8 sudo -E /opt/nwr/capture/build-rtl-airband.sh
set -euo pipefail

RTLSDR_AIRBAND_REPO="https://github.com/rtl-airband/RTLSDR-Airband.git"
RTLSDR_AIRBAND_REF="${RTLSDR_AIRBAND_REF:-v7.0.1}"
RTLSDR_AIRBAND_COMMIT="${RTLSDR_AIRBAND_COMMIT:-040caa693207e7fca0ef9fb2bc1048ea71bdc3f8}"

BUILD_DIR="$(mktemp -d -t rtlsdr-airband-build.XXXXXX)"
cleanup() {
    rm -rf "$BUILD_DIR"
}
trap cleanup EXIT

apt-get update
apt-get install -y \
    build-essential cmake pkg-config git \
    libmp3lame-dev libshout3-dev libconfig++-dev \
    libfftw3-dev librtlsdr-dev

git clone --depth 1 --branch "$RTLSDR_AIRBAND_REF" "$RTLSDR_AIRBAND_REPO" "$BUILD_DIR/src"
cd "$BUILD_DIR/src"

ACTUAL_COMMIT="$(git rev-parse HEAD)"
if [ -n "$RTLSDR_AIRBAND_COMMIT" ] && [ "$ACTUAL_COMMIT" != "$RTLSDR_AIRBAND_COMMIT" ]; then
    echo "ERROR: RTLSDR-Airband commit mismatch for ${RTLSDR_AIRBAND_REF}:" >&2
    echo "  expected: ${RTLSDR_AIRBAND_COMMIT}" >&2
    echo "  got:      ${ACTUAL_COMMIT}" >&2
    exit 1
fi

# Cap parallel jobs on 1 GB Pi 4 boards to avoid OOM during C++ compilation
MEM_MB="$(awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo)"
JOBS="$(nproc)"
if [ "$MEM_MB" -lt 1500 ] && [ "$JOBS" -gt 2 ]; then
    JOBS=2
fi

mkdir -p build
cd build
# RTLSDR-Airband v5+ uses PLATFORM=native (auto-optimizes for Pi 4 Cortex-A72
# on both 64-bit aarch64 and 32-bit armv7l). Policy floor keeps CMake 4+ happy.
cmake \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    -DPLATFORM=native \
    -DRTLSDR=ON \
    -DSOAPYSDR=OFF \
    -DMIRISDR=OFF \
    -DNFM=ON \
    -DPULSEAUDIO=OFF \
    ..
make -j"$JOBS"
make install

echo
echo "Installed rtl_airband (${RTLSDR_AIRBAND_REF} @ ${ACTUAL_COMMIT}) with NFM support:"
/usr/local/bin/rtl_airband -v || true
