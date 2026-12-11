#!/usr/bin/env python3
"""nwr-moh.py — Asterisk MusicOnHold (mode=custom, format=slin) UDP receiver.

Invoked by Asterisk's res_musiconhold:
  [nwr-162.425]
  mode=custom
  format=slin
  application=/opt/nwr/feeder/nwr-moh.py --config /opt/nwr/nwr.yaml 162.425

Listens on the channel's localhost UDP port (fed by RTLSDR-Airband or
capture/nwr-one-channel.sh), converts incoming mono audio (default: 16 kHz
32-bit IEEE float, f32le) into 8 kHz signed 16-bit little-endian PCM (slin),
and writes continuously to stdout.

When capture is silent or restarting, paced 20 ms silence frames are emitted
so Asterisk never stalls or tears down the MusicOnHold class.
"""
import argparse
import array
import os
import signal
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import FREQS, load_yaml

# 7-tap Hamming-windowed sinc low-pass filter (fc = 3.4 kHz at fs = 16 kHz),
# normalized for unity DC gain, used before 2:1 decimation to 8 kHz.
FIR_TAPS = (
    -0.006915,
    0.023992,
    0.255295,
    0.455256,
    0.255295,
    0.023992,
    -0.006915,
)

OUT_RATE = 8000
FRAME_DURATION = 0.020  # 20 ms
SILENCE_FRAME = b"\x00\x00" * int(OUT_RATE * FRAME_DURATION)  # 320 bytes


class AudioConverter:
    """Stateful converter from UDP f32le/s16le (16 kHz or 8 kHz) to 8 kHz s16le."""

    def __init__(self, in_rate=16000, in_format="f32le", gain=1.0):
        if in_rate not in (8000, 16000):
            raise ValueError(f"Unsupported udp_sample_rate: {in_rate} (use 8000 or 16000)")
        if in_format not in ("f32le", "s16le"):
            raise ValueError(f"Unsupported udp_format: {in_format} (use f32le or s16le)")
        self.in_rate = in_rate
        self.in_format = in_format
        self.gain = float(gain)
        self._sample_size = 4 if in_format == "f32le" else 2
        self._byte_rem = b""
        # Keep 6 previous float samples across packets for click-free 7-tap FIR
        self._fir_hist = [0.0] * (len(FIR_TAPS) - 1)
        self._phase = 0  # tracks odd/even sample alignment across packets

    def process(self, payload: bytes) -> bytes:
        data = self._byte_rem + payload
        usable = (len(data) // self._sample_size) * self._sample_size
        self._byte_rem = data[usable:]
        if usable == 0:
            return b""
        chunk = data[:usable]

        if self.in_format == "f32le":
            arr = array.array("f")
            arr.frombytes(chunk)
            if sys.byteorder != "little":
                arr.byteswap()
            samples = [x * self.gain for x in arr]
        else:
            arr = array.array("h")
            arr.frombytes(chunk)
            if sys.byteorder != "little":
                arr.byteswap()
            scale = self.gain / 32768.0
            samples = [x * scale for x in arr]

        if self.in_rate == 16000:
            out_floats = self._decimate_2x(samples)
        else:
            out_floats = samples

        out = array.array("h")
        for x in out_floats:
            val = int(round(x * 32767.0))
            if val > 32767:
                val = 32767
            elif val < -32767:
                val = -32767
            out.append(val)
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()

    def _decimate_2x(self, samples):
        t0, t1, t2, t3, t4, t5, t6 = FIR_TAPS
        buf = self._fir_hist + samples
        n_new = len(samples)
        out = []
        i = self._phase
        # Output sample corresponds to FIR centered on buf[i + 3] (window buf[i..i+6])
        while i < n_new:
            y = (
                buf[i] * t0
                + buf[i + 1] * t1
                + buf[i + 2] * t2
                + buf[i + 3] * t3
                + buf[i + 4] * t4
                + buf[i + 5] * t5
                + buf[i + 6] * t6
            )
            out.append(y)
            i += 2
        self._phase = i - n_new
        self._fir_hist = buf[-6:]
        return out


def resolve_settings(args):
    cfg = load_yaml(args.config) if args.config else {}

    audio = cfg.get("audio", {}) or {}
    host = args.host or str(audio.get("udp_host", "127.0.0.1"))
    base_port = int(audio.get("moh_base_port", 16400))
    rate = args.rate or int(audio.get("udp_sample_rate", 16000))
    fmt = args.format or str(audio.get("udp_format", "f32le"))

    if args.port is not None:
        port = args.port
    else:
        if args.freq not in FREQS:
            sys.exit(f"nwr-moh: unknown NWR frequency '{args.freq}' (pass --port to override)")
        port = base_port + FREQS.index(args.freq)

    return host, port, rate, fmt


def main():
    ap = argparse.ArgumentParser(description="UDP to Asterisk MusicOnHold slin bridge.")
    ap.add_argument("freq", nargs="?", default="162.425", help="NWR frequency (e.g. 162.425)")
    ap.add_argument(
        "--config",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "nwr.yaml"),
        help="Path to nwr.yaml",
    )
    ap.add_argument("--host", default=None, help="UDP bind address override")
    ap.add_argument("--port", type=int, default=None, help="UDP bind port override")
    ap.add_argument("--rate", type=int, default=None, help="Incoming sample rate (8000 or 16000)")
    ap.add_argument("--format", choices=("f32le", "s16le"), default=None, help="Incoming sample format")
    ap.add_argument("--gain", type=float, default=1.0, help="Linear audio gain multiplier")
    args = ap.parse_args()

    host, port, rate, fmt = resolve_settings(args)
    converter = AudioConverter(in_rate=rate, in_format=fmt, gain=args.gain)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.settimeout(FRAME_DURATION)

    stop = False

    def handle_sig(signum, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    stdout = sys.stdout.buffer
    next_silence = time.monotonic() + FRAME_DURATION

    try:
        while not stop:
            try:
                pkt, _ = sock.recvfrom(65536)
                pcm = converter.process(pkt)
                if pcm:
                    stdout.write(pcm)
                    stdout.flush()
                next_silence = time.monotonic() + FRAME_DURATION
            except socket.timeout:
                now = time.monotonic()
                if now >= next_silence:
                    stdout.write(SILENCE_FRAME)
                    stdout.flush()
                    next_silence = now + FRAME_DURATION
            except (BrokenPipeError, OSError):
                break
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
