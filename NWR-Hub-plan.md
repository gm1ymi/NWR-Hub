# NWR-Hub — NOAA Weather Radio Gateway for Raspberry Pi

**Project:** `NWR-Hub`
**Goal:** One RTL-SDR on a Raspberry Pi receives **all seven** NOAA Weather Radio (NWR) channels at once via **RTLSDR-Airband** (multichannel NFM), exposes each channel as an **extension on an Asterisk / MeshPhone PBX** via Asterisk `MusicOnHold` (`mode=custom`), decodes SAME alert headers in real time across all channels, and sends SMTP email and JNOS/BPQ packet BBS notifications for the counties and events you care about.

---

## 1. Why this works on one cheap dongle

The seven NWR channels — 162.400, 162.425, 162.450, 162.475, 162.500, 162.525, 162.550 MHz — span only **150 kHz**. An RTL-SDR sampling at **2.56 Msps** (RTLSDR-Airband's native power-of-two FFT rate) swallows the entire band in a single capture, so one dongle + one Pi covers every channel simultaneously. No scanning, no missed alerts while parked on the wrong frequency.

The SDR center frequency is offset slightly to **162.4875 MHz** (+12.5 kHz off the band center) so no NWR channel lands on the DC/LO bin.

One honest limit: if two transmitters share a frequency in your area, the dongle hears the stronger one (capture effect). You get one stream per *channel*, not per *transmitter*.

## 1a. Finding your local transmitters & FIPS codes

Before bench-testing, look up the strongest NOAA Weather Radio transmitter(s) and 6-digit SAME/FIPS county codes for your area at **https://www.weather.gov/nwr** (Station Listing & County Coverage).

- Pick your strongest local channel as `mvp_frequency` in `nwr.yaml` (the kit uses `162.425` MHz / `WXM45` Middleville, `162.450` MHz / `WWH35` Cooperstown, and `162.550` MHz / `WXL31` Syracuse as built-in examples — replace `channel_labels`, `channel_callsigns`, and `counties` with your local transmitters and FIPS codes).
- Use the 6-digit `PSSCCC` FIPS format in `counties:` (leading `0` for a whole county automatically matches partial-county subdivisions `1`–`9`).

## 2. Hardware

| Item | Notes |
|---|---|
| Raspberry Pi 4 (4 GB) or Pi 5 | Pi 4/5 handles RTLSDR-Airband 7× NFM + Asterisk + multimon-ng effortlessly |
| RTL-SDR Blog V3/V4 (R820T2/TCXO) | TCXO keeps all 7 narrowband channels centered without drift |
| VHF antenna | A simple 19" whip works for local transmitters; outdoor = more distant channels |
| Storage | Any decent microSD; audio is streamed over localhost UDP, never written to disk |
| Power/cooling | Official PSU; give the dongle airflow |

## 3. Architecture

```
                 ┌──────────────────────────────────────────────────────────┐
 Antenna ──► RTL-SDR ──► rtl_airband (multichannel NFM, 2.56 Msps, -DNFM=ON)
                         (or capture/nwr-one-channel.sh for 1-ch MVP)
                                              │
                         Localhost UDP bus (16 kHz mono f32le, 7 channels)
                         ┌────────────────────┴────────────────────┐
                         │ ports 16400..16406                      │ ports 17400..17406
                         ▼                                         ▼
              Asterisk MusicOnHold                       samed/nwr-same-bridge.py
           (mode=custom, format=slin,                  sox (22.05 kHz) -> stdbuf -oL
             cachertclasses=yes)                         multimon-ng -a EAS (×7)
           feeder/nwr-moh.py (7-tap FIR                            │
             16 kHz f32le -> 8 kHz s16le)                samed/nwr-samed.py
           one shared stream per channel               dedup (year-aware SQLite) ·
                         │                             sub-county FIPS filter ·
              IAX2 trunk (auth=md5)                     expiry tracking (+TTTT)
                         │                                         │
              MeshPhone PBX extensions                   alertd/nwr-mailer.py
              (4-digit local / 7-digit                  STARTTLS / SMTPS / relay
               MeshPhone + optional IVR)                start & expiry emails w/
                                                        MeshPhone extension
```

## 4. Key Architecture Decisions (Updated)

### 4.1 `RTLSDR-Airband` (`mode = "multichannel"`, `modulation = "nfm"`)
- Compiled with `-DNFM=ON` via [`capture/build-rtl-airband.sh`](capture/build-rtl-airband.sh).
- Much lower CPU and simpler to operate on a Pi than a custom GNU Radio flowgraph.
- Uses `squelch_threshold = -120` per channel so squelch stays open for continuous 24/7 NWR broadcasts.
- Streams each channel to **two** localhost `udp_stream` targets (`16400..16406` for Asterisk, `17400..17406` for SAME) — eliminating raw POSIX FIFO deadlocks and `SIGPIPE` cascades when services restart independently.
- Single-channel MVP (`capture/nwr-one-channel.sh`) uses `rtl_fm` + `sox` + `capture/udp-send.py` to publish the **exact same 16 kHz `f32le` UDP stream**, so downstream Asterisk and SAME code is identical between MVP and 7-channel modes.

### 4.2 Asterisk `MusicOnHold` (`mode=custom`, `format=slin`)
- Replaces the earlier unvalidated EAGI + ConfBridge Local-channel design (Asterisk EAGI fd 3 is read-only and cannot inject audio).
- With `[general] cachertclasses=yes`, Asterisk launches **one** [`feeder/nwr-moh.py`](feeder/nwr-moh.py) helper per NWR channel and broadcasts that single live PCM stream to any number of simultaneous callers.
- Callers are listen-only by definition — no mute/DTMF menu loopholes, no Local-channel origination races, and no separate feeder systemd units.
- `nwr-moh.py` performs click-free 7-tap Hamming-windowed anti-aliasing decimation (16 kHz `f32le` → 8 kHz `s16le`) and emits paced 20 ms silence frames if UDP pauses during capture restarts.
- Supports both **Deployment A (separate NWR-Hub Pi trunked via IAX2 `auth=md5`)** and **Deployment B (colocated on the PBX)**, sets `CONNECTEDLINE(name/num)` so caller phone displays show the transmitter callsign and frequency (e.g., `WXM45 162.425`), and includes an optional spoken DTMF **IVR front door** (`ivr_extension` + `feeder/build-ivr-prompt.py`).

### 4.3 Multi-channel SAME Decoding & Alerting
- [`samed/nwr-same-bridge.py`](samed/nwr-same-bridge.py) listens on UDP `17400..17406`, resamples each channel to 22,050 Hz `s16le` via `sox`, and feeds `stdbuf -oL multimon-ng -a EAS` (preventing glibc 4 KB pipe buffering from delaying alerts).
- [`samed/nwr-samed.py`](samed/nwr-samed.py) accepts real NWS station IDs containing `/` (e.g., `KALY/NWS`), matches whole-county `0SSCCC` against partial-county subdivisions (`1SSCCC`–`9SSCCC`) plus nationwide `000000`, deduplicates with `issue_year` in SQLite, and tracks alert expiration (`issue_utc + purge`).
- [`alertd/nwr_format.py`](alertd/nwr_format.py) + [`alertd/us_fips.json`](alertd/us_fips.json) resolves all 3,295 official U.S. NWS SAME county/parish/territory FIPS codes offline and renders local-time human-readable prose with the MeshPhone extension and compact safety notice.
- [`alertd/nwr-mailer.py`](alertd/nwr-mailer.py) (SMTP STARTTLS/SMTPS/local relay) and [`alertd/nwr-bbs.py`](alertd/nwr-bbs.py) (JNOS/BPQ Telnet `SB <callsign>@WXALRT`) dispatch independently so an internet outage never blocks local packet radio delivery.
- All services run as unprivileged users (`nwr` / `asterisk`) with `systemd` sandboxing (`ProtectSystem=strict`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, empty `CapabilityBoundingSet=`).

## 5. Build Phases

1. **MVP — one channel end to end:** Run `./capture/nwr-one-channel.sh <your-local-freq>` (e.g. `162.425`), verify audio via `nwr-moh.py` and SAME decoding via `nwr-same-bridge.py`, and dial its extension from a MeshPhone phone.
2. **All seven channels:** Build `rtl_airband` with `./capture/build-rtl-airband.sh`, enable `nwr-airband.service` and `nwr-samed.service`, and verify all 7 extensions (and optional spoken IVR).
3. **Alerting (email & packet BBS):** Configure `/opt/nwr/.env`, validate with `tests/test_validation.py`, then confirm live on Wednesday's NWS Required Weekly Test (`RWT`).
4. **Future polish (optional):** FastAPI/WebSocket web dashboard (`nwr-alertd`), optional 90-second alert voice clip recording, USB reset watchdog if dongle wedges.
