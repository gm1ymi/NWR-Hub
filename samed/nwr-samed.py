#!/usr/bin/env python3
"""nwr-samed.py — Parse multimon-ng EAS output, vote/dedup, log to SQLite, and dispatch alerts.

Accepts both raw multimon-ng lines:
  EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-
  EAS: NNNN
and channel-tagged lines produced by samed/nwr-same-bridge.py:
  [162.425] EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-

Features:
- Optional N-of-3 SAME header voting (default same_min_votes=1 since multimon-ng -q -a EAS
  already performs 2-of-3 voting internally; set same_min_votes=2 for unvoted decoders).
- Strips non-printable ASCII from all OTA-derived fields at parse time.
- Accepts real NWS 8-char station IDs including '/' (e.g. KALY/NWS, KBGM/NWS).
- Matches sub-county FIPS prefixes (036043 matches 036043 and 136043..936043; 000000 national;
  explicit "*" wildcard for all areas; fails closed if counties is empty).
- Year-aware SQLite deduplication with durable per-channel delivery tracking & retry backoff.
- Independent email, packet BBS, and AREDN AAM worker threads so one slow/offline channel
  never blocks the others.
- Stale expiry suppression after downtime and single AAM rebuild per expiry pass.
"""
import argparse
import json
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
from nwr_config import (
    EOM_RE,
    FREQ_TAG_RE,
    SAME_RE,
    load_yaml,
    resolve_issue_datetime,
    sanitize_ota_text,
)

DEFAULT_CONFIG = os.path.join(ROOT, "nwr.yaml")
DEFAULT_MAILER = os.path.join(ROOT, "alertd", "nwr-mailer.py")
DEFAULT_BBS = os.path.join(ROOT, "alertd", "nwr-bbs.py")
DEFAULT_AAM = os.path.join(ROOT, "alertd", "nwr-aam.py")

FIPS_RE = re.compile(r"^\d{6}$")
EVENT_RE = re.compile(r"^[A-Z]{3}$")
_STRAY_CHARS = " \t\r\n\u00a0\ufeff\"'\u201c\u201d\u2018\u2019"

RETRY_BACKOFF_SECONDS = (30, 120, 300, 900)
CLOCK_SKEW_WARN_SECONDS = 12 * 3600


def parse_header(line, now=None):
    """Parse one multimon-ng line into a structured alert dict, or None."""
    clean_line = sanitize_ota_text(line)
    freq = ""
    tm = FREQ_TAG_RE.match(clean_line)
    if tm:
        freq = tm.group(1)
        clean_line = clean_line[tm.end() :]

    m = SAME_RE.search(clean_line)
    if not m:
        return None
    org, event, areas_str, purge, jday_s, hhmm, station = m.groups()
    areas = [a for a in areas_str.split("-") if a]
    if not areas or any(not FIPS_RE.match(a) for a in areas):
        return None

    jday = int(jday_s)
    hour = int(hhmm[:2])
    minute = int(hhmm[2:])
    if not (1 <= jday <= 366 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    ref = now if now is not None else datetime.now(timezone.utc)
    try:
        issue_dt = resolve_issue_datetime(jday, hour, minute, now=ref)
    except ValueError:
        return None

    purge_delta = timedelta(hours=int(purge[:2]), minutes=int(purge[2:]))
    if abs((issue_dt - ref).total_seconds()) > CLOCK_SKEW_WARN_SECONDS:
        print(
            f"WARNING: SAME issue time {issue_dt.isoformat()} differs from system clock "
            f"{ref.isoformat()} by >12h (check NTP/RTC); computing expiry from receipt time.",
            file=sys.stderr,
            flush=True,
        )
        expires_dt = ref + purge_delta
    else:
        expires_dt = issue_dt + purge_delta

    return {
        "freq": sanitize_ota_text(freq).strip(),
        "org": sanitize_ota_text(org).strip().upper(),
        "event": sanitize_ota_text(event).strip().upper(),
        "areas": areas,
        "purge": purge,
        "issue_year": issue_dt.year,
        "issue_jday": jday,
        "issue_hhmm": hhmm,
        "issue_utc": issue_dt.isoformat(),
        "expires_utc": expires_dt.isoformat(),
        "station": sanitize_ota_text(station).strip(),
        "raw": sanitize_ota_text(m.group(0)),
    }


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
    - Unquoted leading-zero FIPS codes parsed by YAML 1.1 as octal integers (e.g. 036043 -> 15395):
      warns loudly and recovers the 6-digit octal code so alerts are not silently dropped.
    - Non-6-digit FIPS typos.
    - Supports explicit "*" wildcard for matching all areas.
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
                    f'as octal {raw}); recovered "{oct_code}". Quote FIPS codes in nwr.yaml.',
                    file=err,
                    flush=True,
                )
                result.append(oct_code)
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

        if cleaned == "*":
            result.append("*")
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
                f'(expected a quoted 6-digit PSSCCC code like "036043" or "*"); '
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

    - Empty configured_counties fails closed (returns False). Use ["*"] for all areas.
    - Explicit "*" matches every area.
    - Nationwide alert "000000" always matches when any county filter is configured.
    - Configured whole-county "0SSCCC" matches any subdivision "PSSCCC" (P=0..9).
    - Whole-county alert "0SSCCC" also matches a configured sub-county "PSSCCC".
    """
    if not configured_counties:
        return False
    cleaned_list = [str(c).strip() for c in configured_counties if str(c).strip()]
    if not cleaned_list:
        return False
    if "*" in cleaned_list:
        return True
    if alert_area == "000000":
        return True
    for c in cleaned_list:
        if len(c) != 6 or len(alert_area) != 6:
            if alert_area == c:
                return True
            continue
        if alert_area == c:
            return True
        if alert_area[1:] == c[1:] and (c[0] == "0" or alert_area[0] == "0"):
            return True
    return False


_ALERTS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS alerts (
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
               UNIQUE(freq, org, event, areas, issue_year, issue_jday, issue_hhmm)
           )"""

_ALERTS_COLUMNS = (
    "id, received_utc, freq, org, event, areas, purge, issue_year, "
    "issue_jday, issue_hhmm, issue_utc, expires_utc, station, raw, "
    "notified, expired_notified"
)


def init_db(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    # Note: alerts.notified == 1 means the alert matched the county/event filter.
    # Actual per-channel delivery status is tracked in alert_deliveries.
    db.execute(_ALERTS_TABLE_SQL)

    # Auto-migrate legacy alerts table that deduplicated across frequencies
    # (UNIQUE(org, event, ...) without freq) to per-frequency UNIQUE(freq, org, ...).
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'"
    ).fetchone()
    if row and row[0] and "UNIQUE(freq," not in row[0].replace(" ", ""):
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(_ALERTS_TABLE_SQL.replace("CREATE TABLE IF NOT EXISTS alerts", "CREATE TABLE alerts_migrated"))
            db.execute(
                f"INSERT INTO alerts_migrated ({_ALERTS_COLUMNS}) "
                f"SELECT {_ALERTS_COLUMNS} FROM alerts"
            )
            db.execute("DROP TABLE alerts")
            db.execute("ALTER TABLE alerts_migrated RENAME TO alerts")
            db.commit()
        except Exception:
            db.rollback()
            raise

    db.execute(
        """CREATE TABLE IF NOT EXISTS alert_deliveries (
               id INTEGER PRIMARY KEY,
               alert_id INTEGER,
               channel TEXT NOT NULL,
               kind TEXT NOT NULL,
               cmd_json TEXT NOT NULL,
               status TEXT NOT NULL DEFAULT 'pending',
               attempts INTEGER NOT NULL DEFAULT 0,
               next_attempt_utc TEXT NOT NULL,
               last_error TEXT DEFAULT '',
               created_utc TEXT NOT NULL,
               updated_utc TEXT NOT NULL,
               UNIQUE(alert_id, channel, kind)
           )"""
    )
    db.commit()
    return db


def load_yaml_config(config_path):
    return load_yaml(config_path)


class SameProcessor:
    """Stateful SAME line processor with voting, SQLite dedup, durable queues, and retries."""

    CHANNELS = ("email", "bbs", "aam")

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
        min_votes=None,
        vote_window_sec=15.0,
        expiry_grace_minutes=None,
        max_retries=5,
        dedup_across_frequencies=None,
    ):
        self.cfg = cfg if cfg is not None else load_yaml_config(config_path)
        self.config_path = config_path
        self.db_path = db_path
        self.counties = sanitize_counties(counties)
        if not self.counties:
            raise ValueError(
                'counties filter in nwr.yaml is empty — configure at least one quoted 6-digit '
                'FIPS code (e.g. "036043") or ["*"] to match all areas.'
            )
        self.events = sanitize_events(events, label="events")
        self.notify_on_expiry = bool(notify_on_expiry)
        self.test_mode = bool(test_mode)
        self.sync_mail = bool(sync_mail or test_mode)
        self.mailer_path = mailer_path
        self.bbs_path = bbs_path
        self.aam_path = aam_path

        cfg_dedup = bool(self.cfg.get("dedup_across_frequencies", False))
        self.dedup_across_frequencies = (
            bool(dedup_across_frequencies) if dedup_across_frequencies is not None else cfg_dedup
        )

        cfg_votes = self.cfg.get("same_min_votes", 1)
        self.min_votes = max(1, int(min_votes if min_votes is not None else cfg_votes))
        self.vote_window_sec = float(vote_window_sec)
        self._votes = {}  # vote_key -> (count, first_seen_utc)
        self._vote_lock = threading.Lock()

        cfg_grace = self.cfg.get("expiry_grace_minutes", 30)
        self.expiry_grace_minutes = max(
            0.0, float(expiry_grace_minutes if expiry_grace_minutes is not None else cfg_grace)
        )
        self.max_retries = max(1, int(max_retries))

        email_cfg = self.cfg.get("email", {}) or {}
        self.email_enabled = bool(email_cfg.get("enabled", True))

        bbs_cfg = self.cfg.get("bbs", {}) or {}
        self.bbs_enabled = bool(bbs_cfg.get("enabled", False))
        self.bbs_events = sanitize_events(bbs_cfg.get("events"), label="bbs.events")
        self.bbs_exclude_events = sanitize_events(
            bbs_cfg.get("exclude_events"), label="bbs.exclude_events"
        )
        self.bbs_post_on_expiry = bool(bbs_cfg.get("post_on_expiry", True))
        bbs_step_timeout = float(bbs_cfg.get("timeout_sec", 15))

        aam_cfg = self.cfg.get("aam", {}) or {}
        self.aam_enabled = bool(aam_cfg.get("enabled", False))

        smtp_timeout = float(os.environ.get("SMTP_TIMEOUT", "15"))
        self.channel_timeouts = {
            "email": max(30.0, smtp_timeout + 15.0),
            "bbs": max(45.0, bbs_step_timeout * 8.0 + 15.0),
            "aam": 30.0,
        }

        self.db = init_db(db_path)
        self.db_lock = threading.Lock()
        self._inflight = set()
        self._inflight_lock = threading.Lock()

        self._queues = {ch: queue.Queue() for ch in self.CHANNELS}
        self._workers = {}
        if not self.sync_mail:
            for ch in self.CHANNELS:
                t = threading.Thread(
                    target=self._channel_worker,
                    args=(ch,),
                    name=f"nwr-notify-{ch}",
                    daemon=True,
                )
                t.start()
                self._workers[ch] = t

    def close(self):
        for ch, t in self._workers.items():
            self._queues[ch].put(None)
        for t in self._workers.values():
            t.join(timeout=10)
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

    def _enqueue_delivery(self, alert_id, channel: str, kind: str, cmd, now=None):
        now_dt = now or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        cmd_json = json.dumps(cmd)
        with self.db_lock:
            self.db.execute(
                "INSERT INTO alert_deliveries "
                "(alert_id, channel, kind, cmd_json, status, attempts, next_attempt_utc, "
                " last_error, created_utc, updated_utc) "
                "VALUES (?,?,?,?, 'pending', 0, ?, '', ?, ?) "
                "ON CONFLICT(alert_id, channel, kind) DO UPDATE SET "
                "cmd_json=excluded.cmd_json, status='pending', next_attempt_utc=excluded.next_attempt_utc, "
                "updated_utc=excluded.updated_utc",
                (alert_id, channel, kind, cmd_json, now_iso, now_iso, now_iso),
            )
            row = self.db.execute(
                "SELECT id FROM alert_deliveries WHERE alert_id = ? AND channel = ? AND kind = ?",
                (alert_id, channel, kind),
            ).fetchone()
            self.db.commit()
        delivery_id = row[0] if row else None
        self._dispatch_delivery(delivery_id, channel, cmd, now=now_dt)

    def _dispatch_delivery(self, delivery_id, channel: str, cmd, now=None):
        if delivery_id is not None:
            with self._inflight_lock:
                if delivery_id in self._inflight:
                    return
                self._inflight.add(delivery_id)
        if self.sync_mail:
            self._execute_delivery(delivery_id, channel, cmd, now=now)
        else:
            self._queues[channel].put((delivery_id, cmd))

    def _channel_worker(self, channel: str):
        q = self._queues[channel]
        while True:
            item = q.get()
            if item is None:
                q.task_done()
                return
            delivery_id, cmd = item
            try:
                self._execute_delivery(delivery_id, channel, cmd)
            finally:
                q.task_done()

    def _execute_delivery(self, delivery_id, channel: str, cmd, now=None):
        timeout = self.channel_timeouts.get(channel, 30.0)
        ok = False
        err_msg = ""
        try:
            res = subprocess.run(
                cmd,
                timeout=timeout,
                check=False,
                capture_output=True,
                text=True,
            )
            if self.test_mode and res.stdout:
                print(res.stdout, end="", flush=True)
            if res.returncode == 0:
                ok = True
            else:
                detail = (res.stderr or res.stdout or "").strip()
                err_msg = f"exit {res.returncode}: {detail[:300]}" if detail else f"exit {res.returncode}"
                print(
                    f"WARNING: {channel} notifier failed ({err_msg})",
                    file=sys.stderr,
                    flush=True,
                )
        except subprocess.TimeoutExpired:
            err_msg = f"timed out after {timeout:.0f}s"
            print(
                f"WARNING: {channel} notifier {err_msg}: {' '.join(cmd)}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as e:
            err_msg = str(e)
            print(
                f"WARNING: {channel} notifier error: {e}",
                file=sys.stderr,
                flush=True,
            )
        finally:
            if delivery_id is not None:
                self._record_delivery_result(delivery_id, ok, err_msg, now=now)
                with self._inflight_lock:
                    self._inflight.discard(delivery_id)

    def _record_delivery_result(self, delivery_id: int, ok: bool, err_msg: str, now=None):
        now_dt = now or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self.db_lock:
            row = self.db.execute(
                "SELECT attempts FROM alert_deliveries WHERE id = ?", (delivery_id,)
            ).fetchone()
            if not row:
                return
            attempts = int(row[0]) + 1
            if ok:
                status = "sent"
                next_iso = now_iso
                err_msg = ""
            elif attempts < self.max_retries:
                status = "retry"
                delay = RETRY_BACKOFF_SECONDS[min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                next_iso = (now_dt + timedelta(seconds=delay)).isoformat()
            else:
                status = "failed"
                next_iso = now_iso
            self.db.execute(
                "UPDATE alert_deliveries "
                "SET status = ?, attempts = ?, next_attempt_utc = ?, last_error = ?, updated_utc = ? "
                "WHERE id = ?",
                (status, attempts, next_iso, err_msg[:500], now_iso, delivery_id),
            )
            self.db.commit()

    def process_retries(self, now=None) -> int:
        """Re-dispatch pending or due-for-retry deliveries from SQLite."""
        now_dt = now or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self.db_lock:
            rows = self.db.execute(
                "SELECT id, channel, cmd_json FROM alert_deliveries "
                "WHERE status IN ('pending', 'retry') AND next_attempt_utc <= ? "
                "ORDER BY id ASC",
                (now_iso,),
            ).fetchall()
        dispatched = 0
        for delivery_id, channel, cmd_json in rows:
            if channel not in self.CHANNELS:
                continue
            with self._inflight_lock:
                if delivery_id in self._inflight:
                    continue
            try:
                cmd = json.loads(cmd_json)
            except ValueError:
                continue
            self._dispatch_delivery(delivery_id, channel, cmd, now=now_dt)
            dispatched += 1
        return dispatched

    def _build_notifier_cmd(self, script_path, alert, kind="start"):
        areas_str = (
            ",".join(alert["areas"])
            if isinstance(alert["areas"], (list, tuple))
            else str(alert["areas"])
        )
        cmd = [
            sys.executable,
            script_path,
            "--kind",
            kind,
            "--org",
            alert["org"],
            "--event",
            alert["event"],
            "--areas",
            areas_str,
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

    def _notify_all(self, alert_id, alert, kind="start", now=None, include_aam=True):
        if self.email_enabled:
            if kind == "start" or self.notify_on_expiry:
                cmd = self._build_notifier_cmd(self.mailer_path, alert, kind=kind)
                if self.test_mode:
                    print("  -> would mail:", " ".join(cmd), flush=True)
                self._enqueue_delivery(alert_id, "email", kind, cmd, now=now)
        if self._bbs_wants_event(alert["event"], kind):
            cmd = self._build_notifier_cmd(self.bbs_path, alert, kind=kind)
            if self.test_mode:
                print("  -> would post BBS:", " ".join(cmd), flush=True)
            self._enqueue_delivery(alert_id, "bbs", kind, cmd, now=now)
        if include_aam and self.aam_enabled:
            cmd = self._build_aam_cmd(now=now)
            if self.test_mode:
                print("  -> would update AAM:", " ".join(cmd), flush=True)
            self._enqueue_delivery(alert_id, "aam", kind, cmd, now=now)

    def _check_vote(self, alert, now_dt: datetime) -> bool:
        """Require min_votes identical copies within vote_window_sec before accepting."""
        if self.min_votes <= 1:
            return True
        vote_key = (
            "" if self.dedup_across_frequencies else alert["freq"],
            alert["org"],
            alert["event"],
            tuple(alert["areas"]),
            alert["purge"],
            alert["issue_year"],
            alert["issue_jday"],
            alert["issue_hhmm"],
            alert["station"],
        )
        with self._vote_lock:
            # Prune expired vote entries
            cutoff = now_dt - timedelta(seconds=self.vote_window_sec)
            stale = [k for k, (_, ts) in self._votes.items() if ts < cutoff]
            for k in stale:
                del self._votes[k]

            count, first_ts = self._votes.get(vote_key, (0, now_dt))
            count += 1
            if count < self.min_votes:
                self._votes[vote_key] = (count, first_ts)
                return False
            self._votes.pop(vote_key, None)
            return True

    def process_line(self, line: str, default_freq: str = "", now=None):
        """Process one line of multimon-ng output. Returns status string."""
        text = line.strip()
        if not text:
            return "empty"

        now_dt = now or datetime.now(timezone.utc)
        alert = parse_header(text, now=now_dt)
        if not alert:
            if EOM_RE.match(sanitize_ota_text(text)):
                print("EOM (end of voice broadcast)", flush=True)
                return "eom"
            return "ignored"

        if not alert["freq"] and default_freq:
            alert["freq"] = sanitize_ota_text(default_freq).strip()

        areas_str = ",".join(alert["areas"])

        # Fast-path duplicate check before voting so 2nd/3rd copies of an already-stored
        # alert on the same frequency (or any frequency if dedup_across_frequencies=True)
        # are immediately recognized as duplicates.
        with self.db_lock:
            if self.dedup_across_frequencies:
                existing = self.db.execute(
                    "SELECT id FROM alerts WHERE org=? AND event=? AND areas=? "
                    "AND issue_year=? AND issue_jday=? AND issue_hhmm=?",
                    (
                        alert["org"],
                        alert["event"],
                        areas_str,
                        alert["issue_year"],
                        alert["issue_jday"],
                        alert["issue_hhmm"],
                    ),
                ).fetchone()
            else:
                existing = self.db.execute(
                    "SELECT id FROM alerts WHERE freq=? AND org=? AND event=? AND areas=? "
                    "AND issue_year=? AND issue_jday=? AND issue_hhmm=?",
                    (
                        alert["freq"],
                        alert["org"],
                        alert["event"],
                        areas_str,
                        alert["issue_year"],
                        alert["issue_jday"],
                        alert["issue_hhmm"],
                    ),
                ).fetchone()
        if existing is not None:
            print(f"dup (2nd/3rd copy): {alert['raw']}", flush=True)
            return "duplicate"

        if not self._check_vote(alert, now_dt):
            return "pending_vote"

        wanted = any(fips_matches(a, self.counties) for a in alert["areas"])
        wanted = wanted and (not self.events or alert["event"] in self.events)

        recv_utc = now_dt.isoformat()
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
            alert_id = cur.lastrowid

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

        self._notify_all(alert_id, alert, kind="start", now=now_dt)
        return "notified"

    def check_expiries(self, now=None):
        """Send expiry notifications for matched alerts whose expires_utc has passed.

        Skips email/BBS notices for stale alerts that expired longer ago than
        expiry_grace_minutes (preventing flood after downtime), and performs at
        most one AAM banner rebuild per pass.
        """
        if not (
            self.notify_on_expiry
            or (self.bbs_enabled and self.bbs_post_on_expiry)
            or self.aam_enabled
        ):
            return 0
        now_dt = now or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self.db_lock:
            rows = self.db.execute(
                "SELECT id, freq, org, event, areas, purge, issue_utc, expires_utc, station, raw "
                "FROM alerts WHERE notified = 1 AND expired_notified = 0 AND expires_utc <= ?",
                (now_iso,),
            ).fetchall()
            if not rows:
                return 0
            ids = [(r[0],) for r in rows]
            self.db.executemany("UPDATE alerts SET expired_notified = 1 WHERE id = ?", ids)
            self.db.commit()

        grace_sec = self.expiry_grace_minutes * 60.0
        sent_count = 0
        last_alert_id = None
        for row in rows:
            aid, freq, org, event, areas, purge, issue_utc, expires_utc, station, raw = row
            last_alert_id = aid
            stale = False
            if grace_sec > 0 and expires_utc:
                try:
                    exp_dt = datetime.fromisoformat(expires_utc)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    if (now_dt - exp_dt).total_seconds() > grace_sec:
                        stale = True
                except ValueError:
                    pass

            if stale:
                print(
                    f"STALE EXPIRY skipped {event} areas={areas} station={station} expired={expires_utc}",
                    flush=True,
                )
                continue

            alert = {
                "freq": freq or "",
                "org": org or "WXR",
                "event": event,
                "areas": areas,
                "purge": purge or "",
                "issue_utc": issue_utc or "",
                "expires_utc": expires_utc or "",
                "station": station or "",
                "raw": raw or "",
            }
            print(
                f"EXPIRED {event} areas={areas} station={station} expired={expires_utc}",
                flush=True,
            )
            self._notify_all(aid, alert, kind="end", now=now_dt, include_aam=False)
            sent_count += 1

        if self.aam_enabled and last_alert_id is not None:
            cmd = self._build_aam_cmd(now=now_dt)
            if self.test_mode:
                print("  -> would update AAM:", " ".join(cmd), flush=True)
            self._enqueue_delivery(last_alert_id, "aam", "end", cmd, now=now_dt)

        return sent_count

    def prune_old_alerts(self, retention_days: int = 90, now=None) -> int:
        """Delete old expired alerts and completed delivery rows beyond retention_days."""
        if retention_days <= 0:
            return 0
        now_dt = now or datetime.now(timezone.utc)
        cutoff = (now_dt - timedelta(days=int(retention_days))).isoformat()
        with self.db_lock:
            cur = self.db.execute(
                "DELETE FROM alert_deliveries WHERE status IN ('sent', 'failed') AND updated_utc < ?",
                (cutoff,),
            )
            cur2 = self.db.execute(
                "DELETE FROM alerts WHERE expires_utc < ? AND id NOT IN "
                "(SELECT DISTINCT alert_id FROM alert_deliveries WHERE status IN ('pending', 'retry'))",
                (cutoff,),
            )
            self.db.commit()
            return cur.rowcount + cur2.rowcount


def main():
    ap = argparse.ArgumentParser(description="Parse SAME alerts from multimon-ng output.")
    ap.add_argument("input", nargs="?", default="-", help="Input file or - for stdin")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="Path to nwr.yaml")
    ap.add_argument("--db", default=None, help="SQLite DB path (defaults to <data_dir>/alerts.db)")
    ap.add_argument("--counties", nargs="*", default=None, help="Override county FIPS list")
    ap.add_argument("--events", nargs="*", default=None, help="Override event filter list")
    ap.add_argument("--freq", default="", help="Default channel frequency for untagged lines")
    ap.add_argument(
        "--min-votes",
        type=int,
        default=None,
        help="Minimum matching SAME header copies required (default: same_min_votes from nwr.yaml or 1; multimon-ng -q already does 2-of-3 voting internally)",
    )
    ap.add_argument("--check-expiries", action="store_true", help="Also run expiry check at exit")
    ap.add_argument("--test", action="store_true", help="Print alerts instead of sending")
    args = ap.parse_args()

    cfg = load_yaml_config(args.config)
    data_dir = str(cfg.get("data_dir", "/var/lib/nwr"))
    db_path = args.db or os.path.join(data_dir, "alerts.db")
    counties = args.counties if args.counties is not None else cfg.get("counties", [])
    events = args.events if args.events is not None else cfg.get("events", [])
    notify_on_expiry = bool(cfg.get("notify_on_expiry", True))

    try:
        proc = SameProcessor(
            db_path=db_path,
            counties=counties,
            events=events,
            config_path=args.config,
            cfg=cfg,
            notify_on_expiry=notify_on_expiry,
            test_mode=args.test,
            sync_mail=(args.input != "-" or args.test),
            min_votes=args.min_votes,
        )
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)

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
