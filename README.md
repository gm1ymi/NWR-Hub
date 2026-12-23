# NWR-Hub

One RTL-SDR on a **Raspberry Pi 4 or Raspberry Pi 3B** receives all seven NOAA Weather Radio (NWR)
channels simultaneously with **RTLSDR-Airband (multichannel NFM)**, exposes each
channel as an extension (plus optional spoken IVR) on your **MeshPhone PBX** via Asterisk `MusicOnHold`
(`mode=custom`), decodes **SAME** alert headers across all channels, and sends
start/expiry notifications via SMTP email, JNOS/BPQ packet BBS (`SB <callsign>@WXALRT`),
and **AREDN Alert Messages (AAM)**.

## Quick Start

> For a full walkthrough from a fresh **Raspberry Pi 4 or Raspberry Pi 3B** (including Pi 3B 1 GB tuning) through Asterisk, MeshPhone PBX, IVR, SMTP, JNOS/BPQ, and AREDN AAM setup, see **[`INSTALL.md`](INSTALL.md)**.

### 1. Fill in `nwr.yaml`
Edit [`nwr.yaml`](nwr.yaml) — it is the single source of truth for everything in this kit:

| Key | Purpose |
|---|---|
| `office_code` | Your MeshPhone PBX's 3-digit office code |
| `extensions` | Seven unused 4-digit extensions (one per NWR frequency) |
| `ivr_extension` | Optional 4-digit IVR extension ("press 1..7") |
| `nwr_hub_host`, `pbx_host`, `pbx_callsign` | IAX2 trunk settings (for `deployment: separate`; put `IAX_SECRET` in `.env`) |
| `counties` | 6-digit SAME/FIPS county codes for your area (see `weather.gov/nwr`; leading `0` automatically matches partial-county warnings) |

Copy `.env.example` to `.env` (or `/opt/nwr/.env` on the Pi), fill in `IAX_SECRET` and your SMTP/BBS
credentials, and lock it down with `chmod 600 .env`.

### 2. Generate configs & run offline validation
```bash
python3 generate-config.py
python3 tests/test_validation.py
```

Generated files are written under `generated/`:
- `generated/rtl_airband.conf` — 7-channel NFM config with dual localhost UDP outputs
- `generated/musiconhold_nwr.conf` — Asterisk `MusicOnHold` classes (`mode=custom`, `format=slin`)
- `generated/extensions_nwr_hub.conf` (or `extensions_nwr_colocated.conf`) — dialplan + optional IVR
- `generated/pbx_nwr_snippets.conf` — `[from-internal-custom]` routing rules for `/etc/asterisk/extensions_custom.conf` on the PBX (leaves `meshphone.conf` untouched)
- `generated/iax_nwr_pbx.conf` & `generated/iax_nwr_hub.conf` — mirrored IAX2 trunk (`auth=md5`)

### Optional IVR Front Door (Spoken Menu)
If you want a single extension callers can dial to pick any NWR channel by DTMF:
1. In `nwr.yaml`, set `ivr_extension` to a free 4-digit extension (e.g. `"3570"`) and optionally customize `channel_labels` (e.g. `"162.425": "Middleville"`).
2. Re-run `sudo python3 /opt/nwr/generate-config.py`.
3. Generate the spoken 8 kHz Asterisk voice prompt on the NWR-Hub Pi:
   ```bash
   sudo -u nwr python3 /opt/nwr/feeder/build-ivr-prompt.py
   ```
   This creates `/var/lib/nwr/sounds/nwr-ivr.wav` (*"NOAA Weather Radio. Press 1 for 162 point 400. Press 2 for 162 point 425, Middleville. ... Press 0 to repeat this menu."*).
4. Copy the updated `extensions_nwr_hub.conf` to `/etc/asterisk/extensions_nwr.conf` on the NWR-Hub Pi, add the IVR lines from `generated/pbx_nwr_snippets.conf` under `[from-internal-custom]` in `/etc/asterisk/extensions_custom.conf` on your MeshPhone PBX, and run `asterisk -rx 'dialplan reload'` on both boxes.
5. Callers can press `1`–`7` at any time during the announcement (barge-in) to jump straight to that channel, or `0`/`*` to repeat the menu.

### Optional Packet BBS Bulletins (JNOS / BPQ)
Alongside (or instead of) SMTP email, `nwr-samed` can log into a **JNOS** or **BPQ** packet BBS over TCP/Telnet and post a bulletin (`SB <NWR_CALLSIGN>@WXALRT`, e.g. `SB WXM45@WXALRT`) containing the same alert details in clean 7-bit ASCII:
1. In `nwr.yaml`, check `channel_callsigns` (maps each NWR frequency to its transmitter callsign; unmapped channels fall back to the SAME WFO ID) and configure `bbs:`:
   - Set `enabled: true`, `type: "jnos"` (or `"bpq"`), `host`, `port` (`23` for JNOS, `8010` for BPQ), `callsign`, and `at_domain: "WXALRT"`.
2. Add `BBS_PASS=<your-password>` to `/opt/nwr/.env` (`chmod 600`).
3. Dry-run and live-test from the Pi:
   ```bash
   # Dry run (prints exact SB command, title, and ASCII body):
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

### Optional AREDN Alert Messages (AAM) Banner Server
`NWR-Hub` can also maintain live plain-text banner files (default `wx.txt`) for **AREDN Alert Messages** and serve them via a built-in hardened read-only HTTP server (`nwr-aam.service`, port `8088`):
1. In `nwr.yaml`, set `aam.enabled: true` (uses `group_file: "wx.txt"`, `per_county_files: false`, `http_port: 8088` by default).
2. Enable the AAM server and restart `nwr-samed`:
   ```bash
   sudo systemctl enable --now nwr-aam.service
   sudo systemctl restart nwr-samed.service
   ```
3. On each AREDN mesh node (**Advanced Configuration**):
   - Set **Local Message URL** (`alerts.localpath`) to `http://<nwr-hub-host>:8088/aam`
   - Add **`wx`** to **Message Groups** (`alerts.groups`)
   - Set a short local poll interval (e.g. 5–15 minutes) for timely weather banners.
4. Active alerts appear automatically at the top of node status pages and clear automatically when their purge time expires.

### 3. Deploy on Raspberry Pi 4 (Raspberry Pi OS 64-bit, Bookworm/Trixie)
```bash
sudo ./install.sh
sudo /opt/nwr/capture/build-rtl-airband.sh
sudo /opt/nwr/build-asterisk.sh    # if apt did not have an asterisk package (Bookworm/Trixie)
```

> **Raspberry Pi 4 notes:**
> - **OS:** Raspberry Pi OS Lite **64-bit** is recommended (32-bit also works; `build-rtl-airband.sh` uses `-DPLATFORM=native` for Cortex-A72 and disables unused `SOAPYSDR`/`MIRISDR` backends).
> - **Asterisk on Bookworm/Trixie:** Neither Debian 12 (Bookworm) nor Debian 13 (Trixie) ships an installable `asterisk` apt package. `install.sh` skips it cleanly and `build-asterisk.sh` builds Asterisk 22 LTS from source with GCC 14 compatibility and `chan_iax2` + `res_musiconhold` enabled.
> - **USB port & power:** Plug the RTL-SDR into a **black USB 2.0 port** using a short (1–3 ft) shielded USB extension cable — the Pi 4's blue USB 3.0 ports radiate VHF/UHF noise and direct insertion traps heat. Use the official 5V/3A USB-C PSU to avoid dongle brownouts.
> - **CPU headroom:** A Pi 4 easily handles all 7 channels (`rtl_airband` + 7× `sox`/`multimon-ng` + Asterisk). If you want even lower heat/CPU, list only your audible channels under `same_frequencies` in `nwr.yaml` (e.g. `["162.425", "162.450", "162.550"]`).

Install the generated Asterisk files following `generated/README`, then reload Asterisk:
```bash
asterisk -rx 'moh reload'
asterisk -rx 'dialplan reload'
asterisk -rx 'iax2 reload'
```

### 4. Bench-test one channel (example: `162.425` MHz)
> **Tip:** Replace `162.425` with the strongest NOAA Weather Radio frequency at your location (look up local transmitters at https://www.weather.gov/nwr).

```bash
# Terminal 1 — capture one channel onto the localhost UDP bus
sudo -u nwr /opt/nwr/capture/nwr-one-channel.sh 162.425

# Terminal 2 — verify audio locally (or dial that channel's MeshPhone extension)
python3 /opt/nwr/feeder/nwr-moh.py --config /opt/nwr/nwr.yaml 162.425 \
  | aplay -f S16_LE -r 8000 -c 1

# Terminal 3 — verify SAME decoder
sudo -u nwr python3 /opt/nwr/samed/nwr-same-bridge.py --config /opt/nwr/nwr.yaml --freqs 162.425 --test
```

### 5. Run all seven channels as services
```bash
sudo systemctl enable --now nwr-airband.service nwr-samed.service
```

## Layout

```
nwr.yaml                     single config file
.env.example                 SMTP credentials template (never commit .env)
generate-config.py           renders RTLSDR-Airband + Asterisk configs into generated/
INSTALL.md                   complete step-by-step Raspberry Pi 4 installation & test guide
install.sh                   Raspberry Pi OS installer + DVB-T blacklist + udev rules + smoke tests
build-asterisk.sh            compiles & enables Asterisk 22 LTS on Pi 4 (Bookworm/Trixie)
nwr_config.py                shared YAML loader (PyYAML + built-in fallback)
capture/
  build-rtl-airband.sh       compiles RTLSDR-Airband with -DNFM=ON
  nwr-one-channel.sh         1-channel rtl_fm MVP -> UDP bus (same format as rtl_airband)
  udp-send.py                non-blocking stdin -> UDP fan-out helper
feeder/
  nwr-moh.py                 Asterisk MusicOnHold custom app (UDP 16 kHz f32le -> 8 kHz s16le)
  build-ivr-prompt.py        generates spoken 8 kHz WAV menu (/var/lib/nwr/sounds/nwr-ivr.wav)
  README.md                  how Asterisk MusicOnHold streaming works
samed/
  nwr-same-bridge.py         7-channel UDP -> sox (22.05 kHz) -> stdbuf -oL multimon-ng -> SameProcessor
  nwr-samed.py               SAME parser, sub-county FIPS filter, year-aware SQLite dedup, expiry tracker
  sample-same.txt            offline test corpus (KALY/NWS, partial county, triple header, EOM)
alertd/
  us_fips.json               offline NWS SAME county/parish/territory FIPS table (3,295 entries)
  nwr_format.py              shared alert formatting, county/event lookup, ASCII wrapping
  nwr-mailer.py              SMTP mailer (STARTTLS / SMTPS / local relay, county & event names, extension)
  nwr-bbs.py                 JNOS / BPQ Telnet packet BBS bulletin poster (SB <callsign>@WXALRT)
  nwr-aam.py                 AREDN Alert Messages (AAM) wx.txt banner updater (auto-clears on expiry)
  nwr-aam-httpd.py           built-in read-only HTTP server for /aam/*.txt (port 8088)
systemd/                     nwr-airband.service, nwr-one-channel@.service, nwr-samed.service, nwr-aam.service, tmpfiles
tests/
  test_validation.py         offline validation suite
```

## Safety note

This is a listening and notification convenience layer, not a life-safety device.
Keep a dedicated commercial NOAA weather radio or phone Wireless Emergency Alerts
as your primary warning backstop.
