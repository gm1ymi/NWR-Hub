#!/usr/bin/env python3
"""nwr-same-bridge.py — Multi-channel UDP -> sox -> multimon-ng -> SameProcessor daemon.

Listens on the localhost UDP SAME ports (default 17400..17406) fed by
RTLSDR-Airband (or capture/nwr-one-channel.sh), resamples each channel from
16 kHz f32le to 22,050 Hz s16le via sox, pipes into line-buffered
`stdbuf -oL multimon-ng -a EAS -t raw /dev/stdin`, logs raw EAS lines to
<data_dir>/same.log, and dispatches structured alerts directly through
nwr-samed.py's SameProcessor.

Supervised directly by systemd/nwr-samed.service (no hidden shell pipelines).
"""
import argparse
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CONFIG = os.path.join(ROOT, "nwr.yaml")

FREQS = [
    "162.400",
    "162.425",
    "162.450",
    "162.475",
    "162.500",
    "162.525",
    "162.550",
]


def _load_samed_module():
    spec = importlib.util.spec_from_file_location(
        "nwr_samed", os.path.join(HERE, "nwr-samed.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ChannelDecoder:
    """Receives UDP audio for one NWR frequency and runs sox | multimon-ng."""

    def __init__(
        self,
        freq,
        host,
        port,
        in_rate,
        in_format,
        processor,
        log_path,
        log_lock,
        stop_event,
    ):
        self.freq = freq
        self.host = host
        self.port = port
        self.in_rate = in_rate
        self.in_format = in_format
        self.processor = processor
        self.log_path = log_path
        self.log_lock = log_lock
        self.stop_event = stop_event
        self._sox = None
        self._mm = None

    def _sox_input_args(self):
        if self.in_format == "f32le":
            return ["-t", "raw", "-r", str(self.in_rate), "-e", "floating-point", "-b", "32", "-c", "1", "-"]
        return ["-t", "raw", "-r", str(self.in_rate), "-e", "signed-integer", "-b", "16", "-c", "1", "-"]

    def _spawn_pipeline(self):
        sox_cmd = [
            "sox",
            "--buffer",
            "1024",
            *self._sox_input_args(),
            "-t",
            "raw",
            "-r",
            "22050",
            "-e",
            "signed-integer",
            "-b",
            "16",
            "-c",
            "1",
            "-",
        ]
        mm_cmd = ["stdbuf", "-oL", "multimon-ng", "-q", "-a", "EAS", "-t", "raw", "/dev/stdin"]
        self._sox = subprocess.Popen(
            sox_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._mm = subprocess.Popen(
            mm_cmd,
            stdin=self._sox.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        # Allow sox to receive SIGPIPE if multimon-ng exits
        self._sox.stdout.close()

    def _cleanup_pipeline(self):
        for p in (self._sox, self._mm):
            if p is None:
                continue
            try:
                if p.stdin:
                    p.stdin.close()
            except OSError:
                pass
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        self._sox = None
        self._mm = None

    def _reader_loop(self, mm_proc):
        try:
            for raw_line in mm_proc.stdout:
                if self.stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                tagged = f"[{self.freq}] {line}"
                with self.log_lock:
                    try:
                        with open(self.log_path, "a", encoding="utf-8") as lf:
                            lf.write(tagged + "\n")
                    except OSError as e:
                        print(f"WARNING: cannot write {self.log_path}: {e}", file=sys.stderr, flush=True)
                self.processor.process_line(tagged, default_freq=self.freq)
        except Exception as e:
            if not self.stop_event.is_set():
                print(f"[{self.freq}] reader error: {e}", file=sys.stderr, flush=True)

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.settimeout(0.5)
        print(f"SAME listener ready on {self.freq} MHz ({self.host}:{self.port})", flush=True)

        try:
            while not self.stop_event.is_set():
                try:
                    self._spawn_pipeline()
                except FileNotFoundError as e:
                    print(f"[{self.freq}] missing binary ({e}); retrying in 10s", file=sys.stderr, flush=True)
                    self.stop_event.wait(10)
                    continue

                reader = threading.Thread(
                    target=self._reader_loop,
                    args=(self._mm,),
                    name=f"same-rd-{self.freq}",
                    daemon=True,
                )
                reader.start()

                try:
                    while not self.stop_event.is_set():
                        if self._sox.poll() is not None or self._mm.poll() is not None:
                            print(f"[{self.freq}] decoder exited; restarting", file=sys.stderr, flush=True)
                            break
                        try:
                            pkt, _ = sock.recvfrom(65536)
                        except socket.timeout:
                            continue
                        try:
                            self._sox.stdin.write(pkt)
                        except (BrokenPipeError, OSError):
                            break
                finally:
                    self._cleanup_pipeline()
                    reader.join(timeout=2)
                    if not self.stop_event.is_set():
                        self.stop_event.wait(2)
        finally:
            sock.close()


def main():
    ap = argparse.ArgumentParser(description="Multi-channel UDP SAME bridge daemon.")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="Path to nwr.yaml")
    ap.add_argument(
        "--freqs",
        nargs="*",
        default=None,
        help="Subset of NWR frequencies to monitor (default: all 7)",
    )
    ap.add_argument("--test", action="store_true", help="Print alert emails instead of sending")
    args = ap.parse_args()

    samed = _load_samed_module()
    cfg = samed.load_yaml_config(args.config)
    audio = cfg.get("audio", {}) or {}
    host = str(audio.get("udp_host", "127.0.0.1"))
    same_base = int(audio.get("same_base_port", 17400))
    in_rate = int(audio.get("udp_sample_rate", 16000))
    in_format = str(audio.get("udp_format", "f32le"))

    data_dir = str(cfg.get("data_dir", "/var/lib/nwr"))
    os.makedirs(data_dir, exist_ok=True)
    db_path = os.path.join(data_dir, "alerts.db")
    log_path = os.path.join(data_dir, "same.log")

    cfg_same_freqs = [str(f).strip() for f in (cfg.get("same_frequencies") or []) if str(f).strip()]
    monitor_freqs = args.freqs or cfg_same_freqs or FREQS
    for fr in monitor_freqs:
        if fr not in FREQS:
            sys.exit(f"Unknown NWR frequency: {fr}")

    processor = samed.SameProcessor(
        db_path=db_path,
        counties=cfg.get("counties", ["036043"]),
        events=cfg.get("events", []),
        config_path=args.config,
        cfg=cfg,
        notify_on_expiry=bool(cfg.get("notify_on_expiry", True)),
        test_mode=args.test,
    )

    stop_event = threading.Event()
    log_lock = threading.Lock()

    def handle_sig(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    threads = []
    for fr in monitor_freqs:
        port = same_base + FREQS.index(fr)
        dec = ChannelDecoder(
            freq=fr,
            host=host,
            port=port,
            in_rate=in_rate,
            in_format=in_format,
            processor=processor,
            log_path=log_path,
            log_lock=log_lock,
            stop_event=stop_event,
        )
        t = threading.Thread(target=dec.run, name=f"same-{fr}", daemon=True)
        t.start()
        threads.append(t)

    try:
        while not stop_event.is_set():
            processor.check_expiries()
            stop_event.wait(30)
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=3)
        processor.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
