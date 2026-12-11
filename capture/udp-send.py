#!/usr/bin/env python3
"""udp-send.py — Read raw audio from stdin and fan it out to UDP targets.

Used by capture/nwr-one-channel.sh so the 1-channel rtl_fm MVP feeds the
exact same localhost UDP ports (and f32le 16 kHz format) as RTLSDR-Airband,
without POSIX FIFO deadlocks or SIGPIPE crashes when a consumer restarts.

Usage:
  sox ... -t raw -r 16000 -e float -b 32 -c 1 - \
    | python3 udp-send.py 127.0.0.1:16401 127.0.0.1:17401
"""
import argparse
import socket
import sys


def parse_target(spec: str):
    host, port_s = spec.rsplit(":", 1)
    return host, int(port_s)


def main():
    ap = argparse.ArgumentParser(description="Fan out stdin audio chunks over UDP.")
    ap.add_argument("targets", nargs="+", help="One or more host:port destinations")
    ap.add_argument(
        "--chunk-bytes",
        type=int,
        default=1280,
        help="UDP payload size in bytes (1280 bytes = 20 ms of 16 kHz f32le)",
    )
    args = ap.parse_args()

    targets = [parse_target(t) for t in args.targets]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    stdin = sys.stdin.buffer
    chunk_size = args.chunk_bytes

    try:
        while True:
            buf = stdin.read(chunk_size)
            if not buf:
                break
            for target in targets:
                try:
                    sock.sendto(buf, target)
                except OSError:
                    # Ignore transient unreachable/buffer errors; never stall capture.
                    pass
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
