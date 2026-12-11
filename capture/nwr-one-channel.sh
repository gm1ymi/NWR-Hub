#!/bin/bash
# nwr-one-channel.sh — MVP single-channel capture using rtl_fm -> UDP bus.
# Usage: ./nwr-one-channel.sh [freq_mhz] [gain] [ppm]
# Example: ./nwr-one-channel.sh 162.425
#
# Streams 16 kHz mono f32le audio over localhost UDP to BOTH the channel's
# Asterisk MoH port (16400..16406) and SAME decoder port (17400..17406) —
# matching RTLSDR-Airband's exact wire format with zero FIFO deadlocks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
CONFIG="${NWR_CONFIG:-$ROOT_DIR/nwr.yaml}"

FREQ="${1:-}"
GAIN="${2:-}"
PPM="${3:-}"

# Read defaults and UDP port mapping from nwr.yaml
read -r CFG_FREQ CFG_GAIN CFG_PPM UDP_HOST MOH_PORT SAME_PORT < <(
python3 - "$ROOT_DIR" "$CONFIG" "$FREQ" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from nwr_config import FREQS, load_yaml
cfg = load_yaml(sys.argv[2])
freq = sys.argv[3] or str(cfg.get("mvp_frequency", "162.425"))
if freq not in FREQS:
    sys.exit(f"Unknown NWR frequency: {freq}")
idx = FREQS.index(freq)
sdr = cfg.get("sdr", {}) or {}
audio = cfg.get("audio", {}) or {}
print(
    freq,
    sdr.get("gain", 40.0),
    sdr.get("ppm", 0),
    audio.get("udp_host", "127.0.0.1"),
    int(audio.get("moh_base_port", 16400)) + idx,
    int(audio.get("same_base_port", 17400)) + idx,
)
PY
)

FREQ="${FREQ:-$CFG_FREQ}"
GAIN="${GAIN:-$CFG_GAIN}"
PPM="${PPM:-$CFG_PPM}"

echo "NWR MVP capture: ${FREQ} MHz (gain=${GAIN}, ppm=${PPM})"
echo "  -> Asterisk MoH UDP : ${UDP_HOST}:${MOH_PORT} (16 kHz f32le)"
echo "  -> SAME decoder UDP : ${UDP_HOST}:${SAME_PORT} (16 kHz f32le)"
echo "Listen locally with: python3 $ROOT_DIR/feeder/nwr-moh.py $FREQ | aplay -f S16_LE -r 8000 -c 1"

# rtl_fm outputs 22050 Hz s16le mono -> sox converts to 16000 Hz f32le mono
# -> udp-send.py fans out to MoH and SAME ports without blocking.
exec rtl_fm -f "${FREQ}M" -M fm -s 22050 -g "$GAIN" -p "$PPM" - \
  | sox --buffer 1024 -t raw -r 22050 -e signed -b 16 -c 1 - \
        -t raw -r 16000 -e float -b 32 -c 1 - \
  | python3 "$SCRIPT_DIR/udp-send.py" "${UDP_HOST}:${MOH_PORT}" "${UDP_HOST}:${SAME_PORT}"
