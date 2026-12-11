#!/bin/bash
# build-rtl-airband.sh — Build & install RTLSDR-Airband with NFM support on Raspberry Pi 4.
# Run as root on the Pi: sudo ./capture/build-rtl-airband.sh
set -euo pipefail

BUILD_DIR="/tmp/rtlsdr-airband-build"

apt-get update
apt-get install -y \
    build-essential cmake pkg-config git \
    libmp3lame-dev libshout3-dev libconfig++-dev \
    libfftw3-dev librtlsdr-dev

rm -rf "$BUILD_DIR"
git clone --depth 1 https://github.com/rtl-airband/RTLSDR-Airband.git "$BUILD_DIR"
cd "$BUILD_DIR"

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
echo "Installed rtl_airband with NFM support:"
/usr/local/bin/rtl_airband -v || true
