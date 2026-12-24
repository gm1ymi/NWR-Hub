# NWR-Hub — Complete Step-by-Step Installation Guide (Raspberry Pi 4 / Pi 3B)

This guide walks through installing **NWR-Hub** from scratch on a **Raspberry Pi 4** or **Raspberry Pi 3B** running **Raspberry Pi OS Lite (Trixie or Bookworm)** and connecting it to your **MeshPhone PBX**, **SMTP email**, **JNOS / BPQ packet BBS**, and **AREDN Alert Messages (AAM)**.

---

## 1. Hardware Preparation

| Component | Recommendation |
|---|---|
| **Raspberry Pi** | **Pi 4** (2 / 4 / 8 GB recommended) or **Pi 3B** (1 GB supported — see Pi 3B notes below) |
| **Power Supply** | Official **5V / 3A USB-C** (Pi 4) or **5V / 2.5A micro-USB** (Pi 3B) — RTL-SDR draws ~300 mA continuously; weak supplies cause USB brownouts |
| **RTL-SDR Dongle** | RTL-SDR Blog V3/V4 or any R820T2/TCXO dongle (TCXO prevents frequency drift across the 7 narrowband channels) |
| **USB Connection** | On Pi 4, plug into a **black USB 2.0 port** using a short (1–3 ft) shielded USB extension cable (avoids blue USB 3.0 RF noise and keeps the dongle cool); Pi 3B ports are all USB 2.0 |
| **Antenna** | 19" VHF whip or outdoor 1/4-wave VHF antenna tuned near 162 MHz |
| **OS** | Raspberry Pi OS Lite **64-bit** (Trixie or Bookworm); **32-bit Lite** also works and saves ~15–25% RAM on a 1 GB Pi 3B |

### Raspberry Pi 3B (1 GB RAM) Optimization Notes
NWR-Hub runs comfortably on a Pi 3B (~250–350 MB runtime RAM) with four recommended tweaks:
1. **Limit `same_frequencies` in `/opt/nwr/nwr.yaml`:** List only the 2–3 NWR frequencies you actually receive locally (e.g., `same_frequencies: ["162.425", "162.450", "162.550"]`). All 7 channels still stream live audio on Asterisk/MeshPhone, while cutting `nwr-samed` CPU and heat by more than half.
2. **Swap during Asterisk build:** Ensure at least **1 GB of swap** is enabled while compiling Asterisk 22 LTS so GCC does not run out of memory (build scripts already auto-cap to `make -j2`; expect ~40–60 minutes on a Pi 3B vs ~10–15 minutes on a Pi 4).
3. **Smaller `log2ram` allocation (Section 14):** Set `SIZE=64M` in `/etc/log2ram.conf` and `SystemMaxUse=25M` in `journald` instead of `128M`/`40M` so RAM logs stay well within 1 GB.
4. **Check for voltage sag:** After plugging in the RTL-SDR, verify `vcgencmd get_throttled` returns `0x0` (under-voltage drops USB samples and causes missed SAME decodes).

---

## 2. Clone NWR-Hub and Run the Base Installer

SSH into your Raspberry Pi and run:

```bash
sudo apt-get update
sudo apt-get install -y git
git clone https://github.com/gm1ymi/NWR-Hub.git ~/NWR-Hub
cd ~/NWR-Hub
sudo ./install.sh
```

What `install.sh` does:
- Installs `rtl-sdr`, `multimon-ng`, `sox`, `alsa-utils`, `espeak-ng`, `python3`, `python3-yaml`, `sqlite3` (and `asterisk` if your OS has an installable apt candidate).
- Blacklists the Linux DVB-T kernel modules (`dvb_usb_rtl28xxu`, `rtl2832`, `rtl2830`) so they do not claim your RTL-SDR.
- Installs udev permissions (`/etc/udev/rules.d/20-nwr-rtlsdr.rules`, mode `0660`, group `plugdev`) for the `nwr` service user.
- Creates the `nwr` user and copies the kit into `/opt/nwr` (owned `root:root`, with `/var/lib/nwr` owned by `nwr:nwr` and `/opt/nwr/nwr.yaml` readable by group `nwr`).
- Installs all four systemd units (`nwr-airband.service`, `nwr-one-channel@.service`, `nwr-samed.service`, `nwr-aam.service`), `/etc/tmpfiles.d/nwr.conf`, and `/etc/logrotate.d/nwr-hub`.
- Runs the offline validation suite to verify everything locally.

---

## 3. Build RTLSDR-Airband (7-Channel NFM) and Asterisk 22 LTS

### 3a. Build `rtl_airband` with NFM support (~2–3 minutes)
```bash
sudo /opt/nwr/capture/build-rtl-airband.sh
```
Verify it installed cleanly:
```bash
/usr/local/bin/rtl_airband -v
```

### 3b. Build Asterisk 22 LTS (~10–15 minutes on Pi 4; ~40–60 minutes on Pi 3B)
*(Required on Raspberry Pi OS Bookworm and Trixie, where `apt` does not ship an installable `asterisk` package. Skip this step only if `install.sh` installed Asterisk from `apt`.)*

```bash
sudo /opt/nwr/build-asterisk.sh
```
Verify Asterisk is running:
```bash
sudo asterisk -rx "core show version"
```

---

## 4. Plug In the RTL-SDR, Reboot, and Verify Hardware

Plug your RTL-SDR into a **black USB 2.0 port** (via extension cable) and reboot once so the DVB-T kernel blacklist and udev rules take effect:

```bash
sudo reboot
```

After rebooting, confirm the `nwr` user can access the dongle cleanly:
```bash
sudo -u nwr rtl_test -t
```
You should see your R820T/R828D tuner detected without `usb_claim_interface error -6`.

---

## 5. Configure `/opt/nwr/nwr.yaml`

Edit the single master configuration file:
```bash
sudo nano /opt/nwr/nwr.yaml
```

Update these sections for your station (values below are examples — replace with your own office code, extensions, transmitters, and county FIPS codes from https://www.weather.gov/nwr):

1. **MeshPhone office code & trunk settings:**
   ```yaml
   office_code: "315"                # Example: your MeshPhone PBX's 3-digit office code
   deployment: separate              # "separate" (dedicated Pi) or "colocated" (dongle on PBX)

   nwr_hub_host: "nwr-hub.local.mesh"
   nwr_hub_callsign: "NWR-HUB"
   iax_trunk_name: "nwr-hub"         # Peer name used in PBX iax_custom.conf & Dial(IAX2/<name>/...)
   pbx_host: "pbx.local.mesh"        # Your MeshPhone PBX hostname or IP
   pbx_callsign: "N0CALL-PBX"        # Peer/username for your MeshPhone PBX
   ```
   *(Put the shared IAX2 secret in `/opt/nwr/.env` as `IAX_SECRET`, not in `nwr.yaml` — and avoid `;`, which starts a comment in Asterisk `.conf` files.)*

2. **Seven unused 4-digit extensions** (one per NWR channel) + **optional IVR**:
   ```yaml
   extensions:
     "162.400": "3571"
     "162.425": "3572"
     "162.450": "3573"
     "162.475": "3574"
     "162.500": "3575"
     "162.525": "3576"
     "162.550": "3577"

   ivr_extension: "3570"             # Leave "" to disable IVR
   ```

3. **Transmitter labels (spoken by IVR) & callsigns (used for Packet BBS `SB <callsign>@WXALRT`):**
   ```yaml
   # Example NWS transmitters — replace with the stations audible at your location
   channel_labels:
     "162.425": "Middleville"
     "162.450": "Cooperstown"
     "162.550": "Syracuse"

   channel_callsigns:
     "162.425": "WXM45"
     "162.450": "WWH35"
     "162.550": "WXL31"
   ```

4. **County FIPS codes, timezone, & alert notification channels:**
   ```yaml
   # Look up your 6-digit SAME/FIPS county codes at https://www.weather.gov/nwr
   counties:
     - "036043"                      # Example: leading 0 matches partial-county alerts too (or ["*"] for all)
   events: []                        # Empty = all events
   notify_on_expiry: true
   timezone: "America/New_York"      # IANA timezone for timestamps & AAM banners (blank = host tz)
   same_min_votes: 1                 # multimon-ng -q already performs 2-of-3 voting internally
   expiry_grace_minutes: 30          # Suppress stale EXPIRED notices after downtime

   # Station attribution shown in the disclaimer footer of email and packet alerts
   host_callsign: "N0CALL"           # Your callsign
   info_email: "n0call@example.com"  # Public contact email (leave "" to omit)

   email:
     enabled: true

   bbs:
     enabled: true                   # Set false until ready to connect to JNOS/BPQ
     type: "jnos"                    # "jnos" (default) or "bpq"
     host: "jnos.local.mesh"
     port: 23                        # 23 for JNOS, typically 8010 for BPQ
     callsign: "N0CALL"              # Your BBS login callsign
     bbs_command: ""                 # "" for JNOS; "BBS" if BPQ lands at node prompt first
     at_domain: "WXALRT"             # Posts SB <tx-callsign>@WXALRT (e.g. SB WXM45@WXALRT)
     events: []
     exclude_events: []              # Nothing excluded by default
     post_on_expiry: true

   aam:
     enabled: false                  # Set true to publish AREDN Alert Messages (wx.txt)
     output_dir: "/var/lib/nwr/aam"
     group_file: "wx.txt"            # Nodes subscribe to group "wx" (or set "all.txt")
     per_county_files: false         # Optional: also write <0ssccc>.txt per county
     http_host: "0.0.0.0"
     http_port: 8088
   ```

5. **Tuning SDR Gain & NFM Filters (`sdr:`):**
   - The default `sdr.gain: 40.0` is near maximum on an R820T2/R828D RTL-SDR and can overload the 8-bit front end when strong local FM broadcast (`88–108 MHz`), VHF paging, or nearby NWR transmitters are present — raising the noise floor and making weaker NWR channels hissy or dropping SAME headers.
   - R820T2/R828D dongles support hardware gain steps all the way down to `0.0` dB (`0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6`); `rtl_airband` snaps to the nearest step.
   - If weaker channels sound static-y compared to a dedicated VHF receiver on the same antenna, step `sdr.gain` down (e.g., `32.8` → `28.0` → `22.9` → `19.7` → `16.6` → `12.5`), re-run `sudo python3 /opt/nwr/generate-config.py && sudo systemctl restart nwr-airband.service`, and listen for the lowest-noise setting. An inline **88–108 MHz FM Broadcast Block Filter** also dramatically improves weak-channel SNR.
   - `generate-config.py` also configures `RTLSDR-Airband` NFM filtering from `sdr:` defaults tuned for North American NOAA Weather Radio: `bandwidth: 12000` (12 kHz pre-demod I/Q filter; try `14000` if loud peaks sound tight, or `0` to disable), `tau: 750` (750 µs VHF NBFM de-emphasis), `highpass: 100`, and `lowpass: 3000` (preserves 2083.3 Hz SAME AFSK sidebands while cutting high-frequency hiss).

---

## 6. Configure Secrets in `/opt/nwr/.env`

Never put passwords or IAX2 secrets in `nwr.yaml`. Copy `.env.example` to `/opt/nwr/.env` and lock down permissions:

```bash
sudo cp /opt/nwr/.env.example /opt/nwr/.env
sudo nano /opt/nwr/.env
sudo chown nwr:nwr /opt/nwr/.env
sudo chmod 600 /opt/nwr/.env
```

Fill in:
- **IAX2 Trunk:** `IAX_SECRET` (generate with `openssl rand -hex 24`; never use `;`, which starts a comment in Asterisk configs).
- **Email:** `SMTP_HOST`, `SMTP_PORT` (`587` STARTTLS, `465` with `SMTP_SSL=1`, or `25` with `SMTP_STARTTLS=0` for a local relay), `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`, `ALERT_TO`. TLS certificates are verified by default (`SMTP_TLS_VERIFY=1`; set `0` only for a local self-signed relay).
- **Packet BBS:** `BBS_PASS` (and optionally `BBS_USER` if overriding `bbs.callsign`).

---

## 7. Generate Configs and the Spoken IVR Prompt

Generate the RTLSDR-Airband and Asterisk configs as root (so `iax_nwr_*.conf` are written `0640` with your `IAX_SECRET` from `.env`):

```bash
sudo python3 /opt/nwr/generate-config.py
```
Confirm there are no remaining placeholder warnings (`XXX` / `XXXX` / `CHANGE-ME`).

If you set `ivr_extension`, generate the spoken 8 kHz Asterisk WAV menu:
```bash
sudo -u nwr python3 /opt/nwr/feeder/build-ivr-prompt.py
```
This writes `/var/lib/nwr/sounds/nwr-ivr.wav` and prints the spoken text so you can review it.

---

## 8. Install Asterisk Configs on the **NWR-Hub Pi**

Copy the generated files into `/etc/asterisk/` (note `chmod 640` on `iax_nwr.conf` since it contains the IAX2 secret):
```bash
sudo cp /opt/nwr/generated/musiconhold_nwr.conf /etc/asterisk/musiconhold_nwr.conf
sudo cp /opt/nwr/generated/extensions_nwr_hub.conf /etc/asterisk/extensions_nwr.conf
sudo cp /opt/nwr/generated/iax_nwr_hub.conf /etc/asterisk/iax_nwr.conf
sudo chown asterisk:asterisk /etc/asterisk/musiconhold_nwr.conf \
                             /etc/asterisk/extensions_nwr.conf \
                             /etc/asterisk/iax_nwr.conf
sudo chmod 640 /etc/asterisk/iax_nwr.conf
```

Include them from Asterisk's main config files (if not already present):
```bash
echo '#include musiconhold_nwr.conf' | sudo tee -a /etc/asterisk/musiconhold.conf
echo '#include extensions_nwr.conf'  | sudo tee -a /etc/asterisk/extensions.conf
echo '#include iax_nwr.conf'         | sudo tee -a /etc/asterisk/iax.conf
```
> **Tip:** If `/etc/asterisk/musiconhold.conf` already has a `[general]` section, make sure `cachertclasses=yes` is enabled under it and remove the duplicate `[general]` header from `/etc/asterisk/musiconhold_nwr.conf` (or on a dedicated NWR-Hub Pi, simply replace `/etc/asterisk/musiconhold.conf` with `musiconhold_nwr.conf`).

Reload Asterisk on the NWR-Hub Pi:
```bash
sudo asterisk -rx "moh reload"
sudo asterisk -rx "dialplan reload"
sudo asterisk -rx "iax2 reload"
```

---

## 9. Configure Your **MeshPhone PBX** (`deployment: separate`)

Print the two PBX-side files generated on your NWR-Hub Pi:
```bash
cat /opt/nwr/generated/iax_nwr_pbx.conf
cat /opt/nwr/generated/pbx_nwr_snippets.conf
```

On your **MeshPhone PBX**:
1. **IAX2 Trunk:** Paste the contents of `iax_nwr_pbx.conf` into `/etc/asterisk/iax_custom.conf`.
2. **Dialplan Extensions:** Paste the `exten =>` lines from `pbx_nwr_snippets.conf` under **`[from-internal-custom]`** in **`/etc/asterisk/extensions_custom.conf`**.
   > **Important:** Do **not** put these in `meshphone.conf` — automated MeshPhone routing updates overwrite `meshphone.conf`. Putting both 4-digit and 7-digit rules in `[from-internal-custom]` survives updates and works for both local 4-digit callers and remote 7-digit MeshPhone callers.
3. **Reload the MeshPhone PBX:**
   ```bash
   asterisk -rx "iax2 reload"
   asterisk -rx "dialplan reload"
   ```
4. **Verify the IAX2 trunk is up** (should show `OK` latency):
   ```bash
   asterisk -rx "iax2 show peers"
   ```

---

## 10. Start the Services

### Option A — Quick 1-Channel Bench Test First (example: `162.425` MHz)
Replace `162.425` with the strongest NOAA Weather Radio frequency at your location:
```bash
sudo -u nwr /opt/nwr/capture/nwr-one-channel.sh 162.425
```
*(Press `Ctrl-C` when done testing before starting the 7-channel service — only one process can own the RTL-SDR at a time.)*

### Option B — Full 7-Channel Production Services
```bash
sudo systemctl enable --now nwr-airband.service nwr-samed.service
# If aam.enabled: true in nwr.yaml, also enable the built-in AREDN AAM HTTP server:
sudo systemctl enable --now nwr-aam.service
```

Check live status and logs:
```bash
systemctl status nwr-airband.service nwr-samed.service
journalctl -u nwr-airband -u nwr-samed -f
```

---

## 11. End-to-End Verification Tests

1. **Test Local Audio on the Pi (optional — stop Asterisk first so UDP port 16401 is free):**
   ```bash
   python3 /opt/nwr/feeder/nwr-moh.py --host 127.0.0.1 --port 16401 --rate 16000 --format f32le 162.425 \
     | aplay -f S16_LE -r 8000 -c 1
   ```

2. **Test Phone Extensions & IVR from a MeshPhone Phone:**
   - Dial your local 4-digit extension for an active channel (e.g., `3572`) → you should hear live NOAA Weather Radio audio.
   - Dial the full 7-digit number (e.g., `3153572`) → you should hear the exact same live broadcast.
   - Dial your IVR extension (e.g., `3570`) → you should hear the spoken channel menu and switch immediately when pressing `1`–`7` (or `0`/`*` to repeat).

3. **Test SMTP Email:**
   ```bash
   # Dry run first:
   sudo -u nwr python3 /opt/nwr/alertd/nwr-mailer.py \
     --event RWT --areas 036043 --station KALY/NWS --freq 162.425 \
     --raw "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-" \
     --config /opt/nwr/nwr.yaml --test

   # Real send (remove --test):
   sudo -u nwr python3 /opt/nwr/alertd/nwr-mailer.py \
     --event RWT --areas 036043 --station KALY/NWS --freq 162.425 \
     --raw "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-" \
     --config /opt/nwr/nwr.yaml
   ```

4. **Test JNOS / BPQ Packet BBS Bulletin (`SB WXM45@WXALRT`):**
   ```bash
   # Dry run first:
   sudo -u nwr python3 /opt/nwr/alertd/nwr-bbs.py \
     --event RWT --areas 036043 --station KALY/NWS --freq 162.425 \
     --raw "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-" \
     --config /opt/nwr/nwr.yaml --test

   # Live post to JNOS/BPQ (remove --test):
   sudo -u nwr python3 /opt/nwr/alertd/nwr-bbs.py \
     --event RWT --areas 036043 --station KALY/NWS --freq 162.425 \
     --raw "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-" \
     --config /opt/nwr/nwr.yaml
   ```

5. **Test AREDN Alert Messages (if `aam.enabled: true`):**
   ```bash
   sudo -u nwr python3 /opt/nwr/alertd/nwr-aam.py --config /opt/nwr/nwr.yaml
   curl -i http://127.0.0.1:8088/aam/wx.txt
   ```
   On your AREDN node(s) (**Advanced Configuration**), set `aredn.@alerts[0].localpath` to `http://<nwr-hub-host>:8088/aam`, add `wx` to `aredn.@alerts[0].groups`, and set `aredn.@alerts[0].pollrate` in **hours** (e.g., `0.1` for 6 minutes or `0.25` for 15 minutes).

6. **Live Over-the-Air SAME Test:**
   Wait for Wednesday's NWS Required Weekly Test (`RWT`). Decoded headers are logged to `/var/lib/nwr/same.log` and stored in `/var/lib/nwr/alerts.db`, and matching alerts trigger email + JNOS/BPQ bulletins automatically.

---

## 12. Updating Later (Without Overwriting Your Configs)

```bash
cd ~/NWR-Hub
git pull
sudo cp -r capture feeder samed alertd systemd tests generate-config.py nwr_config.py build-asterisk.sh install.sh /opt/nwr/
sudo chown -R root:root /opt/nwr
sudo chown root:nwr /opt/nwr/nwr.yaml && sudo chmod 0640 /opt/nwr/nwr.yaml
sudo chmod 0755 /opt/nwr/generate-config.py /opt/nwr/build-asterisk.sh /opt/nwr/install.sh \
                /opt/nwr/capture/*.sh /opt/nwr/capture/udp-send.py \
                /opt/nwr/feeder/*.py /opt/nwr/samed/*.py /opt/nwr/alertd/*.py
sudo cp systemd/nwr-airband.service systemd/nwr-one-channel@.service systemd/nwr-samed.service systemd/nwr-aam.service /etc/systemd/system/
sudo cp systemd/nwr-tmpfiles.conf /etc/tmpfiles.d/nwr.conf
sudo cp systemd/nwr-logrotate.conf /etc/logrotate.d/nwr-hub
sudo systemctl daemon-reload
sudo systemctl restart nwr-airband.service nwr-samed.service
sudo systemctl try-restart nwr-aam.service
```
*(Your `/opt/nwr/nwr.yaml` and `/opt/nwr/.env` remain untouched.)*

---

## 13. Security Hardening (Built-In + Optional Host Firewall)

All NWR-Hub services run as unprivileged accounts (`nwr` and `asterisk`) with `systemd` sandboxing enabled by default (`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, empty `CapabilityBoundingSet=`, and `PrivateDevices=yes` on `nwr-samed` and `asterisk`). You can inspect the systemd security posture at any time:
```bash
systemd-analyze security nwr-airband.service nwr-samed.service asterisk.service
```

Recommended host-level steps on the Pi:
1. **Restrict IAX2 (`4569/udp`) to your MeshPhone PBX IP only** using `ufw`:
   ```bash
   sudo apt-get install -y ufw
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow 22/tcp
   sudo ufw allow from <YOUR-PBX-IP> to any port 4569 proto udp
   # If using AREDN AAM (nwr-aam.service), allow mesh nodes to fetch /aam/wx.txt:
   sudo ufw allow 8088/tcp
   sudo ufw enable
   ```
2. **Enable automatic Debian security patches:**
   ```bash
   sudo apt-get install -y unattended-upgrades
   sudo dpkg-reconfigure -plow unattended-upgrades
   ```

---

## 14. Optional: SD Card Longevity (`log2ram`)

For 24/7 Raspberry Pi appliances, moving `/var/log` (both `systemd-journald` and `/var/log/asterisk`) into RAM avoids routine SD card wear while keeping `/var/lib/nwr` (`alerts.db`, `same.log`, `aam/wx.txt`) safely persistent on disk.

On **Raspberry Pi OS Trixie**, `log2ram` is in the official Debian repository:
```bash
sudo apt-get update
sudo apt-get install -y log2ram
```
*(On **Bookworm**, install from the upstream `azlux/log2ram` repository, or set `Storage=volatile` in `/etc/systemd/journald.conf.d/volatile.conf` to keep `journald` logs in RAM.)*

Ensure `/etc/log2ram.conf` has `SIZE=128M` (or `256M` on 2+ GB Pis; use **`SIZE=64M`** on a 1 GB Pi 3B), cap `journald` so `/var/log/journal` can never fill the RAM disk (`SystemMaxUse=40M` on Pi 4, or **`25M`** on a 1 GB Pi 3B), and reboot:
```bash
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/log2ram-cap.conf >/dev/null <<'EOF'
[Journal]
SystemMaxUse=40M
EOF
sudo reboot
```

After rebooting, verify `log2ram` is mounted on `/var/log`:
```bash
df -h /var/log
systemctl status log2ram asterisk nwr-airband nwr-samed nwr-aam --no-pager
```

---

## 15. Quick Troubleshooting

| Symptom | What to Check |
|---|---|
| `usb_claim_interface error -6` | Reboot after `install.sh` (or run `sudo rmmod dvb_usb_rtl28xxu`), ensure `nwr-one-channel.sh` isn't also running alongside `nwr-airband.service`. |
| `iax2 show peers` shows `UNREACHABLE` | Verify `nwr_hub_host`/`pbx_host` DNS or IP reachability, UDP port `4569` open between boxes, and identical `IAX_SECRET` + `pbx_callsign` on both sides. |
| 7-digit works, 4-digit is silent | Confirm your 4-digit `exten =>` rules are under `[from-internal-custom]` in `/etc/asterisk/extensions_custom.conf` on the MeshPhone PBX and run `asterisk -rx "dialplan show <ext>@from-internal"`. |
| Call connects but hears silence | Watch `sudo asterisk -rvvv` on the NWR-Hub Pi, confirm `nwr-airband.service` is running, and verify `asterisk -rx "moh show classes"` lists `nwr-162.425`. |
| IVR plays digits instead of full voice menu | Run `sudo -u nwr python3 /opt/nwr/feeder/build-ivr-prompt.py` and verify `/var/lib/nwr/sounds/nwr-ivr.wav` is readable (`chmod 644`). |
| Phone display only shows extension number (not station callsign/freq) | Re-generate configs (`generate-config.py`) to include `CONNECTEDLINE(name,i)` + `Dial(...,,I)`, and in FreePBX set your phone extension's **Advanced → Send RPID** to **`Send P-Asserted-Identity header`** (`send_pai=yes` in PJSIP). |
| JNOS/BPQ post times out | Run `nwr-bbs.py` manually without `--test` to see the exact prompt text where it waited; verify `host`, `port` (`23` JNOS / `8010` BPQ), `bbs_command`, and `BBS_PASS` in `/opt/nwr/.env`. |
| Static on weaker channels or truncated SAME headers in `same.log` | Lower `sdr.gain` in `nwr.yaml` (try `28.0`, `22.9`, `19.7`, `16.6`, `12.5`), re-run `generate-config.py`, and restart `nwr-airband.service`. Also consider an inline `88–108 MHz` FM broadcast notch filter and a shielded USB 2.0 extension away from Pi 4 RF noise. |
