#!/usr/bin/env python3
"""build-ivr-prompt.py — Generate the spoken 8 kHz mono WAV menu for [nwr-ivr].

Reads nwr.yaml to find configured channels and optional channel_labels, then
renders a crisp 8 kHz 16-bit signed PCM WAV file at:
  <data_dir>/sounds/nwr-ivr.wav   (default: /var/lib/nwr/sounds/nwr-ivr.wav)

Asterisk's [nwr-ivr] context plays this file with Background() so callers hear
full spoken instructions and can press 1..7 at any time to jump straight to a
channel (or 0 to repeat the menu).

Requires: espeak-ng (or espeak) and sox.
  sudo apt install espeak-ng sox
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import FREQS, load_yaml


def build_prompt_text(cfg):
    """Build the spoken IVR script from nwr.yaml extensions and channel_labels."""
    exts = cfg.get("extensions", {}) or {}
    labels = cfg.get("channel_labels", {}) or {}

    parts = ["NOAA Weather Radio."]
    any_configured = False
    for idx, fr in enumerate(FREQS, start=1):
        ext = str(exts.get(fr, "") or "").strip()
        if not ext or ext == "XXXX":
            continue
        any_configured = True
        spoken_freq = fr.replace(".", " point ")
        label = str(labels.get(fr, "") or "").strip()
        if label:
            parts.append(f"Press {idx} for {spoken_freq}, {label}.")
        else:
            parts.append(f"Press {idx} for {spoken_freq}.")

    if not any_configured:
        # Fallback script when nwr.yaml still has placeholder extensions
        for idx, fr in enumerate(FREQS, start=1):
            spoken_freq = fr.replace(".", " point ")
            label = str(labels.get(fr, "") or "").strip()
            if label:
                parts.append(f"Press {idx} for {spoken_freq}, {label}.")
            else:
                parts.append(f"Press {idx} for {spoken_freq}.")

    parts.append("Press 0 to repeat this menu.")
    return " ".join(parts)


def find_tts():
    for name in ("espeak-ng", "espeak"):
        path = shutil.which(name)
        if path:
            return path
    return None


def synthesize_wav(text, out_wav, voice="en-us", speed=145):
    tts = find_tts()
    if not tts:
        sys.exit(
            "espeak-ng (or espeak) is not installed.\n"
            "Install it on the Pi with: sudo apt install -y espeak-ng sox"
        )
    sox = shutil.which("sox")
    if not sox:
        sys.exit("sox is not installed: sudo apt install -y sox")

    out_dir = os.path.dirname(os.path.abspath(out_wav))
    os.makedirs(out_dir, exist_ok=True)
    os.chmod(out_dir, 0o755)

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        raw_wav = tf.name

    try:
        subprocess.run(
            [tts, "-v", voice, "-s", str(speed), "-w", raw_wav, text],
            check=True,
        )
        # Convert to Asterisk native telephony WAV: 8 kHz, 16-bit signed PCM, mono
        subprocess.run(
            [
                sox,
                raw_wav,
                "-r",
                "8000",
                "-c",
                "1",
                "-b",
                "16",
                "-e",
                "signed-integer",
                out_wav,
                "norm",
                "-3",
            ],
            check=True,
        )
        os.chmod(out_wav, 0o644)
    finally:
        if os.path.exists(raw_wav):
            os.unlink(raw_wav)


def main():
    ap = argparse.ArgumentParser(description="Build spoken Asterisk WAV prompt for NWR IVR.")
    ap.add_argument(
        "--config",
        default=os.path.join(ROOT, "nwr.yaml"),
        help="Path to nwr.yaml",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="Output WAV path (default: <data_dir>/sounds/nwr-ivr.wav)",
    )
    ap.add_argument("--voice", default="en-us", help="espeak-ng voice (default: en-us)")
    ap.add_argument("--speed", type=int, default=145, help="Speech speed in WPM (default: 145)")
    ap.add_argument(
        "--print-only",
        action="store_true",
        help="Print the spoken prompt script and exit without generating audio",
    )
    args = ap.parse_args()

    cfg = load_yaml(args.config)
    text = build_prompt_text(cfg)
    print(f"IVR prompt text:\n  {text}")
    if args.print_only:
        return 0

    data_dir = str(cfg.get("data_dir", "/var/lib/nwr")).rstrip("/")
    out_wav = args.out or os.path.join(data_dir, "sounds", "nwr-ivr.wav")
    synthesize_wav(text, out_wav, voice=args.voice, speed=args.speed)
    print(f"wrote {out_wav}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
