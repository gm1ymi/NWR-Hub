#!/usr/bin/env python3
"""nwr-aam-httpd.py — Minimal read-only HTTP server for AREDN Alert Messages (AAM).

Serves ONLY lowercase .txt files ([a-z0-9][a-z0-9_-]*.txt) from <aam.output_dir>
(default: /var/lib/nwr/aam) at /aam/<file>.txt (and /<file>.txt).
No directory listings, no path traversal, GET/HEAD only, bounded concurrency,
per-connection timeout, zero external packages.

Point AREDN nodes' Local Message URL (`aredn.@alerts[0].localpath`) to:
  http://<nwr-hub-host>:8088/aam
and add `wx` to Message Groups (or configure group_file: all.txt in nwr.yaml).
"""
import argparse
import os
import re
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nwr_config import load_yaml

SAFE_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.txt$")
DEFAULT_TIMEOUT = 10
DEFAULT_MAX_CONNS = 24


def make_handler(aam_dir: str, timeout: float = DEFAULT_TIMEOUT):
    base_dir = os.path.realpath(aam_dir)
    req_timeout = float(timeout)

    class AAMHandler(BaseHTTPRequestHandler):
        server_version = "NWR-Hub-AAM/1.0"
        timeout = req_timeout

        def log_message(self, fmt, *args):
            sys.stderr.write(f"nwr-aam-httpd: {self.address_string()} - {fmt % args}\n")

        def _resolve_txt(self):
            raw_path = urlsplit(self.path).path
            if raw_path.startswith("/aam/"):
                rel = raw_path[len("/aam/") :]
            elif raw_path.startswith("/"):
                rel = raw_path[1:]
            else:
                return None
            if "/" in rel or "\\" in rel or not SAFE_FILENAME_RE.fullmatch(rel):
                return None
            full = os.path.realpath(os.path.join(base_dir, rel))
            if os.path.dirname(full) != base_dir or not os.path.isfile(full):
                return None
            return full

        def _serve(self, send_body: bool):
            target = self._resolve_txt()
            if not target:
                self.send_error(404, "Not Found")
                return
            try:
                with open(target, "rb") as f:
                    data = f.read()
            except OSError:
                self.send_error(404, "Not Found")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=us-ascii")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if send_body:
                self.wfile.write(data)

        def do_GET(self):
            self._serve(send_body=True)

        def do_HEAD(self):
            self._serve(send_body=False)

    return AAMHandler


def create_server(
    host: str,
    port: int,
    aam_dir: str,
    timeout: float = DEFAULT_TIMEOUT,
    max_connections: int = DEFAULT_MAX_CONNS,
) -> ThreadingHTTPServer:
    sem = threading.BoundedSemaphore(max(1, int(max_connections)))

    class BoundedHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

        def process_request(self, request, client_address):
            if not sem.acquire(blocking=False):
                try:
                    request.sendall(
                        b"HTTP/1.0 503 Service Unavailable\r\n"
                        b"Content-Type: text/plain; charset=us-ascii\r\n"
                        b"Content-Length: 19\r\n"
                        b"Connection: close\r\n\r\n"
                        b"Service Unavailable"
                    )
                except OSError:
                    pass
                self.shutdown_request(request)
                return
            super().process_request(request, client_address)

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                sem.release()

    return BoundedHTTPServer((host, port), make_handler(aam_dir, timeout=timeout))


def main():
    ap = argparse.ArgumentParser(description="Read-only HTTP server for AREDN AAM files.")
    ap.add_argument("--config", default=os.path.join(ROOT, "nwr.yaml"), help="Path to nwr.yaml")
    ap.add_argument("--dir", dest="aam_dir", default=None, help="Directory holding AAM .txt files")
    ap.add_argument("--host", default=None, help="Bind address override (default: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=None, help="Bind port override (default: 8088)")
    ap.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help="Per-connection socket timeout (s)"
    )
    args = ap.parse_args()

    cfg = load_yaml(args.config) if args.config else {}
    aam_cfg = cfg.get("aam", {}) or {}
    aam_dir = args.aam_dir or str(aam_cfg.get("output_dir", "/var/lib/nwr/aam"))
    host = args.host or str(aam_cfg.get("http_host", "0.0.0.0"))
    port = args.port if args.port is not None else int(aam_cfg.get("http_port", 8088))

    srv = create_server(host, port, aam_dir, timeout=args.timeout)

    def handle_sig(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    print(f"NWR-Hub AAM server listening on http://{host}:{port}/aam (dir={aam_dir})", flush=True)
    try:
        srv.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
