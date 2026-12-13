#!/bin/bash
# build-asterisk.sh — Build & install Asterisk 22 LTS from source on Raspberry Pi 4
# (Raspberry Pi OS Trixie / Bookworm, where apt does not ship an asterisk package).
# Run as root: sudo /opt/nwr/build-asterisk.sh
set -euo pipefail

BUILD_DIR="/usr/src/asterisk-build"
TARBALL="asterisk-22-current.tar.gz"
URL="https://downloads.asterisk.org/pub/telephony/asterisk/${TARBALL}"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    build-essential wget curl subversion git pkg-config \
    libssl-dev libncurses-dev libsqlite3-dev uuid-dev libxml2-dev \
    libedit-dev libjansson-dev libsrtp2-dev libsystemd-dev

mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"
rm -rf asterisk-22.* "$TARBALL"
wget -q --show-progress "$URL"
tar -xzf "$TARBALL"
cd asterisk-22.*

# Install any remaining Debian prerequisites non-interactively
contrib/scripts/install_prereq install || true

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
echo "Asterisk installed and running:"
asterisk -rx "core show version" || true
