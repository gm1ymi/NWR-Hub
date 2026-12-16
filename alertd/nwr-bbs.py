#!/usr/bin/env python3
"""nwr-bbs.py — Post a SAME alert bulletin (SB) to a JNOS or BPQ packet BBS.

Connects via TCP/Telnet (pure socket + lightweight Telnet IAC handler, safe on
Python 3.13+ where telnetlib was removed), logs in, posts:
  SB <NWR_TX_CALLSIGN>@<AT_DOMAIN>   (e.g. SB WXM45@WXALRT)
with the same alert details as email in clean 7-bit ASCII, terminates with /EX,
and disconnects cleanly with B (Bye).

Settings come from nwr.yaml (`bbs:` + `channel_callsigns:`), while the BBS
password comes from environment / .env (`BBS_PASS`, optional `BBS_USER`) —
never committed to nwr.yaml.

With --test, prints the exact SB command, title, and body without connecting.
"""
import argparse
import os
import re
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nwr_config import load_yaml, sanitize_ota_text
from nwr_format import (
    build_alert_message,
    load_county_names,
    load_env,
    resolve_bbs_recipient,
    resolve_extension,
    resolve_host_attribution,
)

# Telnet protocol bytes (RFC 854)
IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240

PRESETS = {
    "jnos": {
        "port": 23,
        "bbs_command": "",
        "login_re": r"(?:login|callsign)\s*:",
        "password_re": r"password\s*:",
        "node_re": r">\s*$",
        "bbs_prompt_re": r"(?:area:[^\n]*>|>\s*$)",
        "title_re": r"(?:subject|title)[^\n]*:",
        "body_re": r"(?:enter message|end with /ex)",
    },
    "bpq": {
        "port": 8010,
        "bbs_command": "BBS",
        "login_re": r"(?:user|callsign|login)\s*:",
        "password_re": r"password\s*:",
        "node_re": r"(?:connected|de\s+\S+|\)\s*$|>\s*$)",
        "bbs_prompt_re": r">\s*$",
        "title_re": r"(?:enter title|subject)[^\n]*:",
        "body_re": r"(?:enter message|end with /ex)",
    },
}


class TelnetSession:
    """Minimal raw-socket Telnet client with IAC negotiation, prompt expect, and overall deadline."""

    def __init__(self, host: str, port: int, timeout: float = 15.0, max_duration: float = None):
        self.default_timeout = float(timeout)
        self._overall_deadline = (
            time.monotonic() + float(max_duration) if max_duration is not None else None
        )
        connect_timeout = self._effective_timeout(self.default_timeout)
        self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        self.sock.settimeout(connect_timeout)
        self._buf = ""
        self._iac_state = 0  # 0=data, 1=IAC, 2=cmd(DO/DONT/WILL/WONT), 3=SB, 4=SB_IAC
        self._iac_cmd = 0

    def _effective_timeout(self, step_timeout: float) -> float:
        if self._overall_deadline is None:
            return step_timeout
        rem = self._overall_deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("BBS session exceeded overall time limit")
        return min(step_timeout, rem)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _process_bytes(self, raw: bytes) -> str:
        out = bytearray()
        reply = bytearray()
        for b in raw:
            if self._iac_state == 0:
                if b == IAC:
                    self._iac_state = 1
                elif b != 0:  # ignore NUL padding from Telnet CRLF/CRNUL
                    out.append(b)
            elif self._iac_state == 1:
                if b == IAC:
                    out.append(IAC)
                    self._iac_state = 0
                elif b in (DO, DONT, WILL, WONT):
                    self._iac_cmd = b
                    self._iac_state = 2
                elif b == SB:
                    self._iac_state = 3
                else:
                    self._iac_state = 0
            elif self._iac_state == 2:
                # Politely decline all Telnet options so the stream stays plain ASCII
                if self._iac_cmd == DO:
                    reply.extend((IAC, WONT, b))
                elif self._iac_cmd == WILL:
                    reply.extend((IAC, DONT, b))
                self._iac_state = 0
            elif self._iac_state == 3:
                if b == IAC:
                    self._iac_state = 4
            elif self._iac_state == 4:
                if b == SE:
                    self._iac_state = 0
                elif b != IAC:
                    self._iac_state = 3
        if reply:
            self.sock.sendall(bytes(reply))
        return out.decode("ascii", "ignore")

    def expect(self, pattern: str, timeout: float = None) -> str:
        rx = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        step_timeout = timeout if timeout is not None else self.default_timeout
        deadline = time.monotonic() + self._effective_timeout(step_timeout)
        while True:
            m = rx.search(self._buf)
            if m:
                matched = self._buf[: m.end()]
                self._buf = self._buf[m.end() :]
                return matched
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tail = self._buf[-200:].replace("\r", "\\r").replace("\n", "\\n")
                raise TimeoutError(f"Timed out waiting for /{pattern}/ (got: {tail!r})")
            self.sock.settimeout(min(remaining, 1.0))
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                tail = self._buf[-200:].replace("\r", "\\r").replace("\n", "\\n")
                raise ConnectionError(f"BBS closed connection waiting for /{pattern}/ (got: {tail!r})")
            self._buf += self._process_bytes(chunk)

    def send_line(self, line: str):
        clean = sanitize_ota_text(line)
        data = (clean + "\r\n").encode("ascii", "ignore")
        self.sock.sendall(data)


def escape_body_lines(body: str):
    """Prepare body lines so no content line can prematurely trigger /EX or control codes."""
    safe = []
    for raw_line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = sanitize_ota_text(raw_line)
        stripped = line.lstrip().lower()
        if stripped.startswith("/ex"):
            safe.append(" " + line)
        else:
            safe.append(line)
    # Trim trailing single empty line from join
    while safe and safe[-1] == "":
        safe.pop()
    return safe


def post_bulletin(
    *,
    bbs_type: str,
    host: str,
    port: int,
    callsign: str,
    password: str,
    to_addr: str,
    at_domain: str,
    subject: str,
    body: str,
    bbs_command: str = "",
    timeout: float = 15.0,
    max_duration: float = None,
):
    """Connect to a JNOS or BPQ Telnet BBS and post an SB bulletin."""
    preset = PRESETS.get(bbs_type.lower(), PRESETS["jnos"])
    sb_target = f"{to_addr}@{at_domain}" if at_domain else to_addr
    overall = max_duration if max_duration is not None else max(30.0, float(timeout) * 8.0)

    with TelnetSession(host, port, timeout=timeout, max_duration=overall) as sess:
        sess.expect(preset["login_re"])
        sess.send_line(callsign)

        if password:
            sess.expect(preset["password_re"])
            sess.send_line(password)

        if bbs_command:
            sess.expect(preset["node_re"])
            sess.send_line(bbs_command)

        sess.expect(preset["bbs_prompt_re"])
        sess.send_line(f"SB {sb_target}")

        sess.expect(preset["title_re"])
        sess.send_line(subject)

        sess.expect(preset["body_re"])
        for line in escape_body_lines(body):
            sess.send_line(line)
        sess.send_line("/EX")

        # Wait for confirmation / return to BBS command prompt before Bye
        sess.expect(preset["bbs_prompt_re"])
        sess.send_line("B")


def main():
    ap = argparse.ArgumentParser(description="Post one SAME alert bulletin to JNOS/BPQ BBS.")
    ap.add_argument("--kind", choices=("start", "end"), default="start")
    ap.add_argument("--org", default="")
    ap.add_argument("--event", required=True)
    ap.add_argument("--areas", default="")
    ap.add_argument("--station", default="")
    ap.add_argument("--raw", default="")
    ap.add_argument("--freq", default="")
    ap.add_argument("--extension", default="")
    ap.add_argument("--issue-utc", default="")
    ap.add_argument("--expires-utc", default="")
    ap.add_argument("--purge", default="")
    ap.add_argument("--config", default=os.path.join(ROOT, "nwr.yaml"))
    ap.add_argument("--env", default=None, help="Explicit .env file path")
    ap.add_argument("--type", dest="bbs_type", choices=("jnos", "bpq"), default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--to", dest="to_override", default=None, help="Override TO callsign")
    ap.add_argument("--at", dest="at_override", default=None, help="Override @domain (default WXALRT)")
    ap.add_argument("--test", action="store_true", help="Print SB bulletin without connecting")
    args = ap.parse_args()

    load_env(args.env)
    cfg = load_yaml(args.config) if args.config else {}
    bbs_cfg = cfg.get("bbs", {}) or {}
    county_names = load_county_names(args.config)

    bbs_type = (args.bbs_type or str(bbs_cfg.get("type", "jnos"))).strip().lower()
    preset = PRESETS.get(bbs_type, PRESETS["jnos"])
    host = args.host or str(bbs_cfg.get("host", "jnos.local.mesh")).strip()
    port = args.port if args.port is not None else int(bbs_cfg.get("port", preset["port"]))
    callsign = (
        os.environ.get("BBS_USER", "").strip()
        or str(bbs_cfg.get("callsign", "")).strip()
    )
    password = os.environ.get("BBS_PASS", "")
    bbs_command = str(
        bbs_cfg.get("bbs_command", preset["bbs_command"]) or ""
    ).strip()
    timeout = float(bbs_cfg.get("timeout_sec", 15))

    to_addr = (
        args.to_override.strip().upper()[:6]
        if args.to_override
        else resolve_bbs_recipient(args.freq, args.station, cfg)
    )
    at_domain = (
        args.at_override.strip().upper()
        if args.at_override is not None
        else str(bbs_cfg.get("at_domain", "WXALRT")).strip().upper()
    )

    extension = args.extension or resolve_extension(args.freq, cfg)
    host_callsign, info_email = resolve_host_attribution(cfg)
    tz_name = str(cfg.get("timezone", "") or "").strip()
    subject, body = build_alert_message(
        kind=args.kind,
        org=args.org,
        event=args.event,
        areas=args.areas,
        station=args.station,
        raw=args.raw,
        freq=args.freq,
        extension=extension,
        issue_utc=args.issue_utc,
        expires_utc=args.expires_utc,
        purge=args.purge,
        host_callsign=host_callsign,
        info_email=info_email,
        county_names=county_names,
        tz_name=tz_name,
        ascii_mode=True,
        max_subject=60,
        wrap_width=78,
    )

    sb_target = f"{to_addr}@{at_domain}" if at_domain else to_addr
    if args.test:
        print(
            f"BBS ({bbs_type} {host}:{port} as {callsign or '(unset)'})\n"
            f"SB {sb_target}\n"
            f"Subject: {subject}\n\n"
            f"{body}/EX"
        )
        return 0

    if not callsign:
        print("nwr-bbs: missing callsign (set bbs.callsign in nwr.yaml or BBS_USER in .env)", file=sys.stderr)
        return 1

    try:
        post_bulletin(
            bbs_type=bbs_type,
            host=host,
            port=port,
            callsign=callsign,
            password=password,
            to_addr=to_addr,
            at_domain=at_domain,
            subject=subject,
            body=body,
            bbs_command=bbs_command,
            timeout=timeout,
        )
    except Exception as e:
        print(f"nwr-bbs: failed to post SB {sb_target} on {host}:{port}: {e}", file=sys.stderr)
        return 1

    print(f"bbs posted: SB {sb_target} — {subject}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
