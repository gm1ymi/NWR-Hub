#!/bin/bash
# install.sh — Install NWR-Hub on Raspberry Pi OS (64-bit, Bookworm/Trixie).
# Run on the Pi as root from this directory: sudo ./install.sh
#
# Installs runtime dependencies, creates the nwr service user, installs
# /opt/nwr (owned root:root so service users cannot modify code) and systemd
# units + logrotate config, blacklists the DVB-T kernel driver for RTL-SDR,
# and runs offline smoke tests. Does NOT modify /etc/asterisk automatically.
set -euo pipefail
cd "$(dirname "$0")"

apt-get update
apt-get install -y \
    rtl-sdr multimon-ng sox alsa-utils espeak-ng python3 python3-yaml sqlite3

# Asterisk was dropped from Debian 12 (Bookworm) apt repos. Check whether an
# installable Candidate actually exists (apt-cache show exits 0 on virtual refs).
ASTERISK_MISSING=0
CANDIDATE="$(apt-cache policy asterisk 2>/dev/null | awk '/Candidate:/ {print $2}')"
if [ -n "$CANDIDATE" ] && [ "$CANDIDATE" != "(none)" ]; then
    apt-get install -y asterisk
else
    ASTERISK_MISSING=1
    echo "WARNING: 'asterisk' has no installable apt candidate on this OS (normal on Pi OS Bookworm/Trixie)."
    echo "         Run: sudo /opt/nwr/build-asterisk.sh  to build Asterisk 22 LTS from source."
fi

# Prevent Linux DVB-T driver from claiming the RTL-SDR USB dongle
cat >/etc/modprobe.d/nwr-rtlsdr-blacklist.conf <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF

# Allow plugdev group (used by the nwr service user) — and not arbitrary local users — to open RTL-SDR
cat >/etc/udev/rules.d/20-nwr-rtlsdr.rules <<'EOF'
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", GROUP="plugdev", MODE="0660"
EOF
udevadm control --reload-rules 2>/dev/null || true
udevadm trigger 2>/dev/null || true

id nwr >/dev/null 2>&1 || useradd -r -m -G audio,plugdev nwr
mkdir -p /opt/nwr /var/lib/nwr /var/lib/nwr/aam

cp -r capture feeder samed alertd systemd tests generate-config.py nwr_config.py build-asterisk.sh install.sh .env.example README.md INSTALL.md /opt/nwr/
if [ ! -f /opt/nwr/nwr.yaml ]; then
    cp nwr.yaml /opt/nwr/nwr.yaml
else
    cp nwr.yaml /opt/nwr/nwr.yaml.example
    echo "NOTE: Existing /opt/nwr/nwr.yaml preserved (new template saved to /opt/nwr/nwr.yaml.example)."
fi

# Code & root-run scripts stay owned by root:root (read-only to nwr and asterisk)
chown -R root:root /opt/nwr
chmod 0755 /opt/nwr /opt/nwr/capture /opt/nwr/feeder /opt/nwr/samed /opt/nwr/alertd /opt/nwr/tests
chmod 0755 \
    /opt/nwr/install.sh \
    /opt/nwr/generate-config.py \
    /opt/nwr/build-asterisk.sh \
    /opt/nwr/capture/nwr-one-channel.sh \
    /opt/nwr/capture/udp-send.py \
    /opt/nwr/capture/build-rtl-airband.sh \
    /opt/nwr/feeder/nwr-moh.py \
    /opt/nwr/feeder/build-ivr-prompt.py \
    /opt/nwr/samed/nwr-samed.py \
    /opt/nwr/samed/nwr-same-bridge.py \
    /opt/nwr/alertd/nwr-mailer.py \
    /opt/nwr/alertd/nwr-bbs.py \
    /opt/nwr/alertd/nwr-aam.py \
    /opt/nwr/alertd/nwr-aam-httpd.py

# nwr.yaml is readable by the nwr group (0640 root:nwr), not world-readable or asterisk-readable
chown root:nwr /opt/nwr/nwr.yaml
chmod 0640 /opt/nwr/nwr.yaml

# Preserve tight permissions on .env if present (only nwr user + root can read secrets)
if [ -f /opt/nwr/.env ]; then
    chown nwr:nwr /opt/nwr/.env
    chmod 0600 /opt/nwr/.env
fi

# Service user nwr owns only runtime state under /var/lib/nwr
chown -R nwr:nwr /var/lib/nwr

cp systemd/nwr-airband.service /etc/systemd/system/
cp systemd/nwr-one-channel@.service /etc/systemd/system/
cp systemd/nwr-samed.service /etc/systemd/system/
cp systemd/nwr-aam.service /etc/systemd/system/
cp systemd/nwr-tmpfiles.conf /etc/tmpfiles.d/nwr.conf
if [ -d /etc/logrotate.d ]; then
    cp systemd/nwr-logrotate.conf /etc/logrotate.d/nwr-hub
fi
systemd-tmpfiles --create /etc/tmpfiles.d/nwr.conf || true
systemctl daemon-reload

echo "--- smoke test: offline validation suite ---"
sudo -u nwr python3 /opt/nwr/tests/test_validation.py

echo "--- smoke test: config generator (placeholders expected until nwr.yaml/.env are edited) ---"
python3 /opt/nwr/generate-config.py

echo
echo "Install complete. Next steps:"
echo "  1. Build RTLSDR-Airband (7-channel NFM): sudo /opt/nwr/capture/build-rtl-airband.sh"
echo "  2. Edit /opt/nwr/nwr.yaml (office_code, extensions, IAX2 host, timezone, counties)"
echo "  3. Copy /opt/nwr/.env.example -> /opt/nwr/.env (chown nwr:nwr, chmod 600) with IAX_SECRET, SMTP & BBS credentials"
echo "  4. Re-run: sudo python3 /opt/nwr/generate-config.py"
echo "  5. Follow /opt/nwr/generated/README to install the Asterisk configs (chmod 640 on iax_nwr_*.conf)"
echo "  6. Bench-test MVP (162.425 MHz) or start full 7-channel capture:"
echo "       sudo -u nwr /opt/nwr/capture/nwr-one-channel.sh 162.425"
echo "       # or: sudo systemctl enable --now nwr-airband nwr-samed"
