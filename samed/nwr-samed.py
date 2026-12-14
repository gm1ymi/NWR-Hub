#!/usr/bin/env python3
"""nwr-samed.py — Parse multimon-ng EAS output, dedup, log to SQLite, and trigger alerts.

Accepts both raw multimon-ng lines:
  EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-
  EAS: NNNN
and channel-tagged lines produced by samed/nwr-same-bridge.py:
  [162.425] EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-

Features:
- Accepts real NWS 8-char station IDs including '/' (e.g. KALY/NWS, KBGM/NWS).
- Matches sub-county FIPS prefixes (036043 matches 036043 and 136043..936043; 000000 national).
- Year-aware SQLite deduplication (no annual rollover collisions).
- Computes effective and expiration timestamps (issue_utc + purge HHMM).
- Optional alert-expiry email notifications when alerts pass their purge time.
- Reads counties, events, extensions, and data_dir from nwr.yaml by default.

Usage:
  python3 samed/nwr-samed.py samed/sample-same.txt --test
  multimon-ng -a EAS -t raw /dev/stdin | python3 samed/nwr-samed.py
"""
import argparse
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import load_yaml

DEFAULT_CONFIG = os.path.join(ROOT, "nwr.yaml")
DEFAULT_MAILER = os.path.join(ROOT, "alertd", "nwr-mailer.py")
DEFAULT_BBS = os.path.join(ROOT, "alertd", "nwr-bbs.py")
DEFAULT_AAM = os.path.join(ROOT, "alertd", "nwr-aam.py")

# Optional leading channel tag like "[162.425] "
FREQ_TAG_RE = re.compile(r"^\[(\d{3}\.\d{3})\]\s*")

# SAME header: ZCZC-ORG-EEE-PSSCCC[-PSSCCC...]+TTTT-JJJHHMM-LLLLLLLL-
# Station field LLLLLLLL allows '/', '.', spaces, alphanumerics (e.g. "KALY/NWS").
SAME_RE = re.compile(
    r"ZCZC-([A-Z]{3})-([A-Z]{3})-([0-9-]+)\+(\d{4})-(\d{3})(\d{4})-([^-]{1,8})-"
)
FIPS_RE = re.compile(r"^\d{6}$")
EVENT_RE = re.compile(r"^[A-Z]{3}$")
_STRAY_CHARS = " \t\r\n\u00a0\ufeff\"'\u201c\u201d\u2018\u2019"


def parse_header(line, now=None):
    """Parse one multimon-ng line into a structured alert dict, or None."""
    freq = ""
    tm = FREQ_TAG_RE.match(line)
    if tm:
        freq = tm.group(1)
        line = line[tm.end() :]

    m = SAME_RE.search(line)
    if not m:
        return None

    org, event, areas_raw, purge, jday_s, hhmm, station = m.groups()
    areas = [a for a in areas_raw.split("-") if re.fullmatch(r"\d{6}", a)]
    if not areas:
        return None

    jday = int(jday_s)
    hour = int(hhmm[:2])
    minute = int(hhmm[2:])
    if not (1 <= jday <= 366 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    purge_h = int(purge[:2])
    purge_m = int(purge[2:])
    issue_dt = resolve_issue_datetime(jday, hour, minute, now=now)
    expires_dt = issue_dt + timedelta(hours=purge_h, minutes=purge_m)

    return {
        "freq": freq,
        "org": org,
        "event": event,
        "areas": areas,
        "purge": purge,
        "issue_year": issue_dt.year,
        "issue_jday": jday,
        "issue_hhmm": hhmm,
        "issue_utc": issue_dt.isoformat(),
        "expires_utc": expires_dt.isoformat(),
        "station": station.strip(),
        "raw": m.group(0),
    }


def resolve_issue_datetime(jday: int, hour: int, minute: int, now=None) -> datetime:
    """Resolve SAME Julian day + HHMM to a UTC datetime, handling year boundaries."""
    if now is None:
        now = datetime.now(timezone.utc)
    candidates = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            dt = datetime(year, 1, 1, hour, minute, tzinfo=timezone.utc) + timedelta(
                days=jday - 1
            )
            if dt.year == year:
                candidates.append(dt)
        except ValueError:
            continue
    # Pick the candidate closest in time to now (handles Dec 31 / Jan 1 boundary cleanly).
    return min(candidates, key=lambda d: abs((d - now).total_seconds()))


def _strip_stray_wrapping(text: str) -> str:
    """Strip Unicode whitespace (including NBSP/BOM) and stray straight/curly quotes."""
    cleaned = text
    while True:
        nxt = cleaned.strip(_STRAY_CHARS)
        if nxt == cleaned:
            return cleaned
        cleaned = nxt


def sanitize_counties(raw_counties, err_stream=None):
    """Normalize configured counties list and warn loudly on malformed FIPS entries.

    Catches common YAML copy-paste hazards:
    - Non-breaking spaces (\\u00a0) or curly/smart quotes leaving literal quotes in strings.
    - Unquoted leading-zero FIPS codes parsed by YAML 1.1 as octal integers (e.g. 036043 -> 15395).
    - Non-6-digit FIPS typos.
    """
    err = err_stream if err_stream is not None else sys.stderr
    result = []
    for raw in raw_counties or []:
        if raw is None:
            continue
        if isinstance(raw, bool):
            print(
                f"WARNING: invalid counties FIPS entry {raw!r} "
                f'(expected a quoted 6-digit PSSCCC code like "036043").',
                file=err,
                flush=True,
            )
            result.append(str(raw))
            continue
        if isinstance(raw, int):
            oct_code = f"0{raw:o}" if raw >= 0 else ""
            if len(oct_code) == 6:
                print(
                    f"WARNING: counties entry {raw!r} was parsed as an integer "
                    f"(missing quotes in nwr.yaml? YAML 1.1 parses unquoted {oct_code} "
                    f'as octal {raw}). Quote FIPS codes as strings like "{oct_code}".',
                    file=err,
                    flush=True,
                )
            else:
                print(
                    f"WARNING: counties entry {raw!r} was parsed as an integer "
                    f'(missing quotes in nwr.yaml?). Quote 6-digit FIPS codes like "036043".',
                    file=err,
                    flush=True,
                )
            result.append(str(raw))
            continue

        text = str(raw)
        ascii_trimmed = text.strip(" \t\r\n")
        if not ascii_trimmed:
            continue
        cleaned = _strip_stray_wrapping(text)
        if not cleaned:
            continue

        if cleaned != ascii_trimmed and FIPS_RE.match(cleaned):
            print(
                f"WARNING: counties entry {text!r} contained stray quotes or non-ASCII "
                f"whitespace; sanitized to {cleaned!r}. Clean up nwr.yaml to silence this warning.",
                file=err,
                flush=True,
            )
        elif not FIPS_RE.match(cleaned):
            print(
                f"WARNING: invalid counties FIPS entry {text!r} "
                f'(expected a quoted 6-digit PSSCCC code like "036043"); '
                f"it will not match standard SAME alerts.",
                file=err,
                flush=True,
            )
        result.append(cleaned)
    return result


def sanitize_events(raw_events, label="events", err_stream=None):
    """Normalize configured 3-letter SAME event filter codes and warn on bad entries."""
    err = err_stream if err_stream is not None else sys.stderr
    result = []
    for raw in raw_events or []:
        if raw is None:
            continue
        text = str(raw)
        ascii_trimmed = text.strip(" \t\r\n")
        if not ascii_trimmed:
            continue
        cleaned = _strip_stray_wrapping(text).upper()
        if not cleaned:
            continue

        if cleaned != ascii_trimmed.upper() and EVENT_RE.match(cleaned):
            print(
                f"WARNING: {label} entry {text!r} contained stray quotes or non-ASCII "
                f"whitespace; sanitized to {cleaned!r}. Clean up nwr.yaml to silence this warning.",
                file=err,
                flush=True,
            )
        elif not EVENT_RE.match(cleaned):
            print(
                f"WARNING: invalid {label} entry {text!r} "
                f'(expected a 3-letter SAME event code like "TOR" or "SVR").',
                file=err,
                flush=True,
            )
        result.append(cleaned)
    return result


def fips_matches(alert_area: str, configured_counties) -> bool:
    """Match 6-digit PSSCCC FIPS codes with sub-county wildcard support.

    - Nationwide alert "000000" always matches when any county filter is set.
    - Configured whole-county "0SSCCC" matches any subdivision "PSSCCC" (P=0..9).
    - Whole-county alert "0SSCCC" also matches a configured sub-county "PSSCCC".
    """
    if not configured_counties:
        return True
    if alert_area == "000000":
        return True
    for c in configured_counties:
        c = str(c).strip()
        if len(c) != 6 or len(alert_area) != 6:
            if alert_area == c:
                return True
            continue
        if alert_area == c:
            return True
        if alert_area[1:] == c[1:] and (c[0] == "0" or alert_area[0] == "0"):
            return True
    return False


def init_db(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute(
        """CREATE TABLE IF NOT EXISTS alerts (
               id INTEGER PRIMARY KEY,
               received_utc TEXT,
               freq TEXT,
               org TEXT,
               event TEXT,
               areas TEXT,
               purge TEXT,
               issue_year INTEGER,
               issue_jday INTEGER,
               issue_hhmm TEXT,
               issue_utc TEXT,
               expires_utc TEXT,
               station TEXT,
               raw TEXT,
               notified INTEGER DEFAULT 0,
               expired_notified INTEGER DEFAULT 0,
               UNIQUE(org, event, areas, issue_year, issue_jday, issue_hhmm)
           )"""
    )
    db.commit()
    return db


def load_yaml_config(config_path):
    return load_yaml(config_path)


class SameProcessor:
    """Stateful SAME line processor with SQLite dedup, filtering, and alert dispatch."""

    def __init__(
        self,
        db_path,
        counties,
        events=None,
        config_path=DEFAULT_CONFIG,
        cfg=None,
        notify_on_expiry=True,
        test_mode=False,
        sync_mail=False,
        mailer_path=DEFAULT_MAILER,
        bbs_path=DEFAULT_BBS,
        aam_path=DEFAULT_AAM,
    ):
        self.cfg = cfg if cfg is not None else load_yaml_config(config_path)
        self.config_path = config_path
        self.db_path = db_path
        self.db = init_db(db_path)
        self.db_lock = threading.Lock()
        self.counties = sanitize_counties(counties)
        self.events = sanitize_events(events, label="events")
        self.notify_on_expiry = bool(notify_on_expiry)
        self.test_mode = bool(test_mode)
        self.sync_mail = bool(sync_mail or test_mode)
        self.mailer_path = mailer_path
        self.bbs_path = bbs_path
        self.aam_path = aam_path

        email_cfg = self.cfg.get("email", {}) or {}
        self.email_enabled = bool(email_cfg.get("enabled", True))

        bbs_cfg = self.cfg.get("bbs", {}) or {}
        self.bbs_enabled = bool(bbs_cfg.get("enabled", False))
        self.bbs_events = sanitize_events(bbs_cfg.get("events"), label="bbs.events")
        self.bbs_exclude_events = sanitize_events(
            bbs_cfg.get("exclude_events"), label="bbs.exclude_events"
        )
        self.bbs_post_on_expiry = bool(bbs_cfg.get("post_on_expiry", True))

        aam_cfg = self.cfg.get("aam", {}) or {}
        self.aam_enabled = bool(aam_cfg.get("enabled", False))

        self._mail_queue = queue.Queue()
        self._mail_thread = None
        if not self.sync_mail:
            self._mail_thread = threading.Thread(
                target=self._mail_worker, name="nwr-notify-worker", daemon=True
            )
            self._mail_thread.start()

    def close(self):
        if self._mail_thread is not None:
            self._mail_queue.put(None)
            self._mail_thread.join(timeout=5)
        with self.db_lock:
            self.db.close()

    def _lookup_extension(self, freq):
        office = str(self.cfg.get("office_code", "") or "").strip()
        has_office = bool(office and office != "XXX")
        if freq:
            exts = self.cfg.get("extensions", {}) or {}
            ext = str(exts.get(str(freq).strip(), "") or "").strip()
            if ext and ext != "XXXX":
                return f"{office}-{ext} ({ext} locally)" if has_office else ext
        ivr = str(self.cfg.get("ivr_extension", "") or "").strip()
        if ivr and ivr != "XXXX":
            if has_office:
                return f"{office}-{ivr} (NWR channel menu)"
            return f"{ivr} (NWR channel menu)"
        return ""

    def _dispatch_cmd(self, cmd):
        if self.sync_mail:
            self._run_notifier(cmd)
        else:
            self._mail_queue.put(cmd)

    def _mail_worker(self):
        while True:
            cmd = self._mail_queue.get()
            if cmd is None:
                return
            self._run_notifier(cmd)

    def _run_notifier(self, cmd):
        label = os.path.basename(cmd[1]) if len(cmd) > 1 else "notifier"
        try:
            subprocess.run(cmd, check=False, timeout=30)
        except subprocess.TimeoutExpired:
            print(f"WARNING: {label} timed out after 30s", file=sys.stderr, flush=True)
        except OSError as e:
            print(f"WARNING: failed to invoke {label}: {e}", file=sys.stderr, flush=True)

    def _build_notifier_cmd(self, script_path, alert, kind="start"):
        cmd = [
            sys.executable,
            script_path,
            "--kind",
            kind,
            "--org",
            alert.get("org", "WXR"),
            "--event",
            alert["event"],
            "--areas",
            ",".join(alert["areas"]) if isinstance(alert["areas"], list) else str(alert["areas"]),
            "--station",
            alert["station"],
            "--raw",
            alert["raw"],
            "--issue-utc",
            alert["issue_utc"],
            "--expires-utc",
            alert["expires_utc"],
            "--purge",
            alert["purge"],
        ]
        if alert.get("freq"):
            cmd += ["--freq", alert["freq"]]
            ext = self._lookup_extension(alert["freq"])
            if ext:
                cmd += ["--extension", ext]
        if self.config_path and os.path.exists(self.config_path):
            cmd += ["--config", self.config_path]
        if self.test_mode:
            cmd.append("--test")
        return cmd

    def _bbs_wants_event(self, event_code: str, kind: str) -> bool:
        if not self.bbs_enabled:
            return False
        if kind == "end" and not self.bbs_post_on_expiry:
            return False
        ev = event_code.upper()
        if self.bbs_exclude_events and ev in self.bbs_exclude_events:
            return False
        if self.bbs_events and ev not in self.bbs_events:
            return False
        return True

    def _build_aam_cmd(self, now=None):
        cmd = [sys.executable, self.aam_path, "--db", self.db_path]
        if self.config_path and os.path.exists(self.config_path):
            cmd += ["--config", self.config_path]
        if now is not None:
            cmd += ["--now", now.isoformat()]
        if self.test_mode:
            cmd.append("--test")
        return cmd

    def _notify_all(self, alert, kind="start", now=None):
        if self.email_enabled:
            if kind == "start" or self.notify_on_expiry:
                cmd = self._build_notifier_cmd(self.mailer_path, alert, kind=kind)
                if self.test_mode:
                    print("  -> would mail:", " ".join(cmd), flush=True)
                self._dispatch_cmd(cmd)
        if self._bbs_wants_event(alert["event"], kind):
            cmd = self._build_notifier_cmd(self.bbs_path, alert, kind=kind)
            if self.test_mode:
                print("  -> would post BBS:", " ".join(cmd), flush=True)
            self._dispatch_cmd(cmd)
        if self.aam_enabled:
            cmd = self._build_aam_cmd(now=now)
            if self.test_mode:
                print("  -> would update AAM:", " ".join(cmd), flush=True)
            self._dispatch_cmd(cmd)

    def process_line(self, line: str, default_freq: str = "", now=None):
        """Process one line of multimon-ng output. Returns status string."""
        text = line.strip()
        if not text:
            return "empty"
        if "NNNN" in text:
            print("EOM (end of voice broadcast)", flush=True)
            return "eom"

        alert = parse_header(text, now=now)
        if not alert:
            return "ignored"
        if not alert["freq"] and default_freq:
            alert["freq"] = default_freq

        areas_str = ",".join(alert["areas"])
        wanted = any(fips_matches(a, self.counties) for a in alert["areas"])
        wanted = wanted and (not self.events or alert["event"] in self.events)

        recv_utc = (now or datetime.now(timezone.utc)).isoformat()
        with self.db_lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO alerts "
                "(received_utc, freq, org, event, areas, purge, issue_year, "
                " issue_jday, issue_hhmm, issue_utc, expires_utc, station, raw, notified) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    recv_utc,
                    alert["freq"],
                    alert["org"],
                    alert["event"],
                    areas_str,
                    alert["purge"],
                    alert["issue_year"],
                    alert["issue_jday"],
                    alert["issue_hhmm"],
                    alert["issue_utc"],
                    alert["expires_utc"],
                    alert["station"],
                    alert["raw"],
                    1 if wanted else 0,
                ),
            )
            self.db.commit()
            rowcount = cur.rowcount

        if rowcount == 0:
            print(f"dup (2nd/3rd copy): {alert['raw']}", flush=True)
            return "duplicate"

        ch = f" [{alert['freq']} MHz]" if alert["freq"] else ""
        print(
            f"ALERT{ch} {alert['event']} {alert['org']} areas={areas_str} "
            f"station={alert['station']} expires={alert['expires_utc']} raw={alert['raw']}",
            flush=True,
        )
        if not wanted:
            print("  -> outside filter, logged only", flush=True)
            return "logged"

        self._notify_all(alert, kind="start", now=now)
        return "notified"

    def check_expiries(self, now=None):
        """Send expiry notifications for notified alerts whose expires_utc has passed."""
        if not (
            self.notify_on_expiry
            or (self.bbs_enabled and self.bbs_post_on_expiry)
            or self.aam_enabled
        ):
            return 0
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        with self.db_lock:
            rows = self.db.execute(
                "SELECT id, freq, org, event, areas, purge, issue_utc, expires_utc, station, raw "
                "FROM alerts WHERE notified = 1 AND expired_notified = 0 AND expires_utc <= ?",
                (now_iso,),
            ).fetchall()
            if not rows:
                return 0
            ids = [r[0] for r in rows]
            self.db.executemany(
                "UPDATE alerts SET expired_notified = 1 WHERE id = ?",
                [(i,) for i in ids],
            )
            self.db.commit()

        for row in rows:
            _, freq, org, event, areas, purge, issue_utc, expires_utc, station, raw = row
            alert = {
                "freq": freq or "",
                "org": org,
                "event": event,
                "areas": areas,
                "purge": purge,
                "issue_utc": issue_utc,
                "expires_utc": expires_utc,
                "station": station,
                "raw": raw,
            }
            print(
                f"EXPIRED {event} areas={areas} station={station} expired={expires_utc}",
                flush=True,
            )
            self._notify_all(alert, kind="end", now=now)
        return len(rows)


def main():
    ap = argparse.ArgumentParser(description="Parse SAME alerts from multimon-ng output.")
    ap.add_argument("input", nargs="?", default="-", help="Input file or - for stdin")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="Path to nwr.yaml")
    ap.add_argument("--db", default=None, help="SQLite DB path (defaults to <data_dir>/alerts.db)")
    ap.add_argument("--counties", nargs="*", default=None, help="Override county FIPS list")
    ap.add_argument("--events", nargs="*", default=None, help="Override event filter list")
    ap.add_argument("--freq", default="", help="Default channel frequency for untagged lines")
    ap.add_argument("--check-expiries", action="store_true", help="Also run expiry check at exit")
    ap.add_argument("--test", action="store_true", help="Print emails instead of sending via SMTP")
    args = ap.parse_args()

    cfg = load_yaml_config(args.config)
    data_dir = str(cfg.get("data_dir", "/var/lib/nwr"))
    db_path = args.db or os.path.join(data_dir, "alerts.db")
    counties = args.counties if args.counties is not None else cfg.get("counties", [])
    events = args.events if args.events is not None else cfg.get("events", [])
    notify_on_expiry = bool(cfg.get("notify_on_expiry", True))

    proc = SameProcessor(
        db_path=db_path,
        counties=counties,
        events=events,
        config_path=args.config,
        cfg=cfg,
        notify_on_expiry=notify_on_expiry,
        test_mode=args.test,
        sync_mail=(args.input != "-" or args.test),
    )

    try:
        if args.input == "-":
            for line in sys.stdin:
                proc.process_line(line, default_freq=args.freq)
        else:
            with open(args.input, encoding="utf-8") as stream:
                for line in stream:
                    proc.process_line(line, default_freq=args.freq)
        if args.check_expiries:
            proc.check_expiries()
    finally:
        proc.close()


if __name__ == "__main__":
    main()
