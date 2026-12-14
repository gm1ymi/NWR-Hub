#!/bin/bash
# install.sh — Install NWR-Hub on Raspberry Pi OS (64-bit, Bookworm/Trixie).
# Run on the Pi as root from this directory: sudo ./install.sh
#
# Installs runtime dependencies, creates the nwr service user, installs
# /opt/nwr and systemd units, blacklists the DVB-T kernel driver for RTL-SDR,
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

# Ensure plugdev group (used by the nwr service user) can open RTL-SDR USB devices
cat >/etc/udev/rules.d/20-nwr-rtlsdr.rules <<'EOF'
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", GROUP="plugdev", MODE="0666"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", GROUP="plugdev", MODE="0666"
EOF
udevadm control --reload-rules 2>/dev/null || true
udevadm trigger 2>/dev/null || true

id nwr >/dev/null 2>&1 || useradd -r -m -G audio,plugdev,dialout nwr
mkdir -p /opt/nwr /var/lib/nwr /var/lib/nwr/aam /run/nwr

cp -r capture feeder samed alertd tests generate-config.py nwr_config.py build-asterisk.sh install.sh .env.example README.md INSTALL.md /opt/nwr/
if [ ! -f /opt/nwr/nwr.yaml ]; then
    cp nwr.yaml /opt/nwr/nwr.yaml
else
    cp nwr.yaml /opt/nwr/nwr.yaml.example
    echo "NOTE: Existing /opt/nwr/nwr.yaml preserved (new template saved to /opt/nwr/nwr.yaml.example)."
fi
chmod +x \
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

chown -R nwr:nwr /opt/nwr /var/lib/nwr /run/nwr

cp systemd/nwr-airband.service /etc/systemd/system/
cp systemd/nwr-one-channel@.service /etc/systemd/system/
cp systemd/nwr-samed.service /etc/systemd/system/
cp systemd/nwr-aam.service /etc/systemd/system/
cp systemd/nwr-tmpfiles.conf /etc/tmpfiles.d/nwr.conf
systemd-tmpfiles --create /etc/tmpfiles.d/nwr.conf || true
systemctl daemon-reload

echo "--- smoke test: offline validation suite ---"
sudo -u nwr python3 /opt/nwr/tests/test_validation.py

echo "--- smoke test: config generator (placeholders expected until nwr.yaml is edited) ---"
sudo -u nwr python3 /opt/nwr/generate-config.py

echo
echo "Install complete. Next steps:"
echo "  1. Build RTLSDR-Airband (7-channel NFM): sudo /opt/nwr/capture/build-rtl-airband.sh"
echo "  2. Edit /opt/nwr/nwr.yaml (office_code, extensions, IAX2 host/secret, counties)"
echo "  3. Copy /opt/nwr/.env.example -> /opt/nwr/.env (chmod 600) with SMTP credentials"
echo "  4. Re-run: sudo -u nwr python3 /opt/nwr/generate-config.py"
echo "  5. Follow /opt/nwr/generated/README to install the Asterisk configs"
echo "  6. Bench-test MVP (162.425 MHz) or start full 7-channel capture:"
echo "       sudo -u nwr /opt/nwr/capture/nwr-one-channel.sh 162.425"
echo "       # or: sudo systemctl enable --now nwr-airband nwr-samed"
