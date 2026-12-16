#!/bin/bash
# build-asterisk.sh — Build & install a pinned, SHA256-verified Asterisk 22 LTS release on Pi 4
# (Raspberry Pi OS Trixie / Bookworm, where apt does not ship an asterisk package).
# Run as root: sudo /opt/nwr/build-asterisk.sh
#
# Override pinned version + checksum if needed:
#   ASTERISK_VERSION=22.12.0 ASTERISK_SHA256=<sha256> sudo -E /opt/nwr/build-asterisk.sh
set -euo pipefail

ASTERISK_VERSION="${ASTERISK_VERSION:-22.12.0}"
ASTERISK_SHA256="${ASTERISK_SHA256:-f8b2ba98aac6c4ff3376bc0a2868bea6ed577ca684efb7ec739ae6e8ce6e35e2}"
TARBALL="asterisk-${ASTERISK_VERSION}.tar.gz"
URL="https://downloads.asterisk.org/pub/telephony/asterisk/releases/${TARBALL}"

BUILD_DIR="$(mktemp -d -t asterisk-build.XXXXXX)"
cleanup() {
    rm -rf "$BUILD_DIR"
}
trap cleanup EXIT

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    build-essential wget curl pkg-config ca-certificates \
    libssl-dev libncurses-dev libsqlite3-dev uuid-dev libxml2-dev \
    libedit-dev libjansson-dev libsrtp2-dev libsystemd-dev \
    libxslt1-dev libgsm1-dev

cd "$BUILD_DIR"
wget -q --show-progress "$URL" -O "$TARBALL"

echo "Verifying SHA-256 checksum for ${TARBALL}..."
echo "${ASTERISK_SHA256}  ${TARBALL}" | sha256sum -c -

tar -xzf "$TARBALL"
cd "asterisk-${ASTERISK_VERSION}"

# GCC 14 (Debian 13 / Trixie) compatibility insurance for bundled C libraries
export CFLAGS="${CFLAGS:-} -Wno-error=implicit-function-declaration -Wno-error=incompatible-pointer-types"

./configure --with-jansson-bundled --with-pjproject-bundled

make menuselect.makeopts
# Avoid architecture-specific BUILD_NATIVE issues on ARM64/ARM32 Pis
menuselect/menuselect --disable BUILD_NATIVE menuselect.makeopts

MEM_MB="$(awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo)"
JOBS="$(nproc)"
if [ "$MEM_MB" -lt 2500 ] && [ "$JOBS" -gt 2 ]; then
    JOBS=2
fi

make -j"$JOBS"
make install
if [ ! -f /etc/asterisk/asterisk.conf ]; then
    make samples
fi
ldconfig

# Create asterisk service user and ensure runtime/state directories are owned by it
id asterisk >/dev/null 2>&1 || useradd -r -M -d /var/lib/asterisk -s /usr/sbin/nologin asterisk
mkdir -p /etc/asterisk /var/lib/asterisk /var/log/asterisk /var/spool/asterisk /run/asterisk
chown -R asterisk:asterisk /etc/asterisk /var/lib/asterisk /var/log/asterisk /var/spool/asterisk /run/asterisk

# Configure Asterisk to run as user/group asterisk
if [ -f /etc/asterisk/asterisk.conf ]; then
    sed -i 's/^;runuser =.*/runuser = asterisk/' /etc/asterisk/asterisk.conf
    sed -i 's/^;rungroup =.*/rungroup = asterisk/' /etc/asterisk/asterisk.conf
fi

# Remove legacy SysV init script if present and install a clean native systemd unit
rm -f /etc/init.d/asterisk
cat >/etc/systemd/system/asterisk.service <<'EOF'
[Unit]
Description=Asterisk PBX
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=asterisk
Group=asterisk
RuntimeDirectory=asterisk
RuntimeDirectoryMode=0755
ExecStart=/usr/sbin/asterisk -f -C /etc/asterisk/asterisk.conf
ExecReload=/usr/sbin/asterisk -rx 'core reload'
Restart=on-failure
RestartSec=5
LimitNOFILE=65536

# Systemd sandboxing (read-only OS except Asterisk state/log/spool/run dirs)
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/asterisk /var/log/asterisk /var/spool/asterisk
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
LockPersonality=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now asterisk

# Wait up to 15s for Asterisk to load modules and open asterisk.ctl
for _ in $(seq 1 15); do
    if [ -S /var/run/asterisk/asterisk.ctl ]; then
        break
    fi
    sleep 1
done

echo
echo "Asterisk ${ASTERISK_VERSION} installed and running:"
asterisk -rx "core show version" || true
