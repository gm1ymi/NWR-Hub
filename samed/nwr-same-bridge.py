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
import errno
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import FREQS

DEFAULT_CONFIG = os.path.join(ROOT, "nwr.yaml")


def _load_samed_module():
    spec = importlib.util.spec_from_file_location(
        "nwr_samed", os.path.join(HERE, "nwr-samed.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RotatingLogWriter:
    """Thread-safe append writer that stays open and handles logrotate renames."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._fp = None
        self._inode = None

    def _ensure_open(self):
        if self._fp is not None:
            try:
                st = os.stat(self.path)
                if st.st_ino == self._inode:
                    return
            except FileNotFoundError:
                pass
            self._close_unlocked()
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fp = open(self.path, "a", encoding="utf-8", buffering=1)
        self._inode = os.fstat(self._fp.fileno()).st_ino

    def _close_unlocked(self):
        if self._fp is not None:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None
            self._inode = None

    def write_line(self, line: str):
        with self._lock:
            self._ensure_open()
            self._fp.write(line + "\n")

    def close(self):
        with self._lock:
            self._close_unlocked()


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
        log_writer=None,
    ):
        self.freq = freq
        self.host = host
        self.port = port
        self.in_rate = in_rate
        self.in_format = in_format
        self.processor = processor
        self.log_path = log_path
        self.log_lock = log_lock
        self.log_writer = log_writer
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

    def _log_line(self, tagged: str):
        if self.log_writer is not None:
            try:
                self.log_writer.write_line(tagged)
            except OSError as e:
                print(f"WARNING: cannot write {self.log_path}: {e}", file=sys.stderr, flush=True)
            return
        with self.log_lock:
            try:
                with open(self.log_path, "a", encoding="utf-8") as lf:
                    lf.write(tagged + "\n")
            except OSError as e:
                print(f"WARNING: cannot write {self.log_path}: {e}", file=sys.stderr, flush=True)

    def _reader_loop(self, mm_proc):
        try:
            for raw_line in mm_proc.stdout:
                if self.stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                tagged = f"[{self.freq}] {line}"
                self._log_line(tagged)
                try:
                    self.processor.process_line(tagged, default_freq=self.freq)
                except Exception as e:
                    print(
                        f"[{self.freq}] ERROR processing SAME line ({e}); continuing",
                        file=sys.stderr,
                        flush=True,
                    )
        except Exception as e:
            if not self.stop_event.is_set():
                print(f"[{self.freq}] reader stream error: {e}", file=sys.stderr, flush=True)

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((self.host, self.port))
        except OSError as e:
            sock.close()
            if e.errno == errno.EADDRINUSE:
                print(
                    f"[{self.freq}] ERROR: UDP {self.host}:{self.port} is already in use "
                    "(is another SAME decoder running?)",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    f"[{self.freq}] ERROR: cannot bind UDP {self.host}:{self.port}: {e}",
                    file=sys.stderr,
                    flush=True,
                )
            self.stop_event.set()
            return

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
                        if (
                            self._sox.poll() is not None
                            or self._mm.poll() is not None
                            or not reader.is_alive()
                        ):
                            print(
                                f"[{self.freq}] decoder or reader exited; restarting",
                                file=sys.stderr,
                                flush=True,
                            )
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
    retention_days = int(cfg.get("db_retention_days", 90))

    cfg_same_freqs = [str(f).strip() for f in (cfg.get("same_frequencies") or []) if str(f).strip()]
    monitor_freqs = args.freqs or cfg_same_freqs or FREQS
    for fr in monitor_freqs:
        if fr not in FREQS:
            sys.exit(f"Unknown NWR frequency: {fr}")

    try:
        processor = samed.SameProcessor(
            db_path=db_path,
            counties=cfg.get("counties", []),
            events=cfg.get("events", []),
            config_path=args.config,
            cfg=cfg,
            notify_on_expiry=bool(cfg.get("notify_on_expiry", True)),
            test_mode=args.test,
        )
    except ValueError as e:
        sys.exit(f"ERROR: {e}")

    stop_event = threading.Event()
    log_lock = threading.Lock()
    log_writer = RotatingLogWriter(log_path)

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
            log_writer=log_writer,
        )
        t = threading.Thread(target=dec.run, name=f"same-{fr}", daemon=True)
        t.start()
        threads.append(t)

    ticks = 0
    try:
        while not stop_event.is_set():
            processor.process_retries()
            processor.check_expiries()
            if ticks % 2880 == 0:
                processor.prune_old_alerts(retention_days=retention_days)
            ticks += 1
            stop_event.wait(30)
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=3)
        log_writer.close()
        processor.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
