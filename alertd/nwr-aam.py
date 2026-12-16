#!/usr/bin/env python3
"""nwr-aam.py — Maintain AREDN Alert Messages (AAM) plain-text banner files.

Reads currently active (non-expired) matching alerts from the NWR-Hub SQLite
database (<data_dir>/alerts.db) and atomically writes concise, AREDN-ready
banner text files under <aam.output_dir> (default: /var/lib/nwr/aam/):
  - <aam.group_file> (default: wx.txt)
  - Optional per-county files (<0ssccc>.txt) when aam.per_county_files: true

When no active alerts remain, files are truncated to 0 bytes so AREDN nodes
automatically clear the status-page banner on their next poll. If the database
cannot be read (e.g. locked or corrupt), existing banner files are left
untouched and the command exits non-zero.

Usage:
  python3 alertd/nwr-aam.py --config /opt/nwr/nwr.yaml
  python3 alertd/nwr-aam.py --config /opt/nwr/nwr.yaml --test
  python3 alertd/nwr-aam.py --config /opt/nwr/nwr.yaml --clear
"""
import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nwr_config import load_yaml
from nwr_format import (
    EVENT_NAMES,
    _parse_iso_to_local,
    format_area_lines,
    load_county_names,
    resolve_extension,
    to_ascii,
    tz_label,
)

SAFE_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.txt$")
COUNTY_FILE_RE = re.compile(r"^[0-9]{6}\.txt$")


def sanitize_aam_filename(name: str, default: str = "wx.txt") -> str:
    clean = str(name or "").strip().lower()
    if clean and not clean.endswith(".txt"):
        clean += ".txt"
    if SAFE_FILENAME_RE.fullmatch(clean):
        return clean
    return default


def _short_meshphone(freq: str, cfg: dict) -> str:
    ext = resolve_extension(freq, cfg)
    if not ext:
        return ""
    # Trim "(3572 locally)" suffix to keep node status banners crisp
    return ext.split(" (", 1)[0].strip()


def format_banner_line(alert: dict, county_names: dict, cfg: dict) -> str:
    """Format one active alert into a concise single-line AREDN AAM banner."""
    event = str(alert.get("event", "")).upper()
    event_name = EVENT_NAMES.get(event, event).upper()

    area_lines = format_area_lines(alert.get("areas", ""), county_names)
    if len(area_lines) >= 3:
        area_text = f"{len(area_lines)} areas"
    elif area_lines:
        # Strip leading 6-digit FIPS prefix for compact banner readability
        short_areas = [
            ln.split(" ", 1)[1] if " " in ln and ln[:6].isdigit() else ln
            for ln in area_lines
        ]
        area_text = ", ".join(short_areas)
    else:
        area_text = "local area"

    tz_name = str((cfg or {}).get("timezone", "") or "").strip()
    exp_local = _parse_iso_to_local(alert.get("expires_utc", ""), tz_name=tz_name)
    until = (
        f" (until {exp_local.strftime('%H:%M')} {tz_label(exp_local)})"
        if exp_local
        else ""
    )

    dial = _short_meshphone(alert.get("freq", ""), cfg)
    dial_part = f" - Dial MeshPhone {dial}" if dial else ""

    return to_ascii(f"[NWR] {event_name} - {area_text}{until}{dial_part}")


def fetch_active_alerts(db_path: str, now_utc: datetime, events_filter=None, exclude_events=None):
    """Return active (non-expired), matched alerts from alerts.db.

    Returns [] only when the database does not exist yet or contains zero active
    alerts. Raises sqlite3.Error / OSError if an existing database cannot be read
    so callers never wipe live AAM banners on transient DB errors.
    """
    if not db_path or not os.path.exists(db_path):
        return []
    now_iso = now_utc.isoformat()
    allow = {str(e).strip().upper() for e in (events_filter or []) if str(e).strip()}
    deny = {str(e).strip().upper() for e in (exclude_events or []) if str(e).strip()}

    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        rows = conn.execute(
            "SELECT freq, org, event, areas, issue_utc, expires_utc, station, raw "
            "FROM alerts WHERE notified = 1 AND expires_utc > ? "
            "ORDER BY issue_utc DESC, id DESC",
            (now_iso,),
        ).fetchall()
    finally:
        conn.close()

    active = []
    for freq, org, event, areas, issue_utc, expires_utc, station, raw in rows:
        ev = str(event or "").upper()
        if deny and ev in deny:
            continue
        if allow and ev not in allow:
            continue
        active.append(
            {
                "freq": freq or "",
                "org": org or "WXR",
                "event": ev,
                "areas": areas or "",
                "issue_utc": issue_utc or "",
                "expires_utc": expires_utc or "",
                "station": station or "",
                "raw": raw or "",
            }
        )
    return active


def atomic_write(path: str, content: str):
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, mode=0o755, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="ascii", newline="\n") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def update_aam_files(
    cfg: dict,
    db_path: str,
    config_path: str = None,
    out_dir_override: str = None,
    now_utc: datetime = None,
    test_mode: bool = False,
    clear_only: bool = False,
):
    """Rebuild AAM .txt banner files from active SQLite alerts."""
    aam_cfg = (cfg or {}).get("aam", {}) or {}
    out_dir = out_dir_override or str(aam_cfg.get("output_dir", "/var/lib/nwr/aam"))
    group_file = sanitize_aam_filename(aam_cfg.get("group_file", "wx.txt"))
    per_county = bool(aam_cfg.get("per_county_files", False))

    if clear_only:
        active = []
    else:
        now = now_utc or datetime.now(timezone.utc)
        active = fetch_active_alerts(
            db_path,
            now_utc=now,
            events_filter=aam_cfg.get("events") or [],
            exclude_events=aam_cfg.get("exclude_events") or [],
        )

    county_names = load_county_names(config_path)
    all_lines = [format_banner_line(a, county_names, cfg) for a in active]
    group_text = ("\n".join(all_lines) + "\n") if all_lines else ""

    planned = {group_file: group_text}

    if per_county:
        by_county = {}
        for alert, line in zip(active, all_lines):
            for raw_code in [c.strip() for c in alert["areas"].split(",") if c.strip()]:
                if len(raw_code) == 6 and raw_code.isdigit():
                    # Normalize sub-county P (1..9) to whole-county 0SSCCC.txt
                    whole = "0" + raw_code[1:]
                    fname = f"{whole}.txt"
                    by_county.setdefault(fname, [])
                    if line not in by_county[fname]:
                        by_county[fname].append(line)

        for fname, lines in by_county.items():
            planned[fname] = "\n".join(lines) + "\n"

        # Clear any previously written per-county files whose alerts have expired
        if os.path.isdir(out_dir):
            for existing in os.listdir(out_dir):
                if COUNTY_FILE_RE.fullmatch(existing) and existing not in planned:
                    planned[existing] = ""

    if test_mode:
        for fname, text in sorted(planned.items()):
            print(f"AAM {os.path.join(out_dir, fname)}:")
            print(text.rstrip("\n") if text else "(empty — banner cleared)")
        return planned

    if not os.path.exists(out_dir):
        os.makedirs(out_dir, mode=0o755, exist_ok=True)
    for fname, text in planned.items():
        atomic_write(os.path.join(out_dir, fname), text)
    return planned


def main():
    ap = argparse.ArgumentParser(description="Update AREDN Alert Messages (AAM) banner files.")
    ap.add_argument("--config", default=os.path.join(ROOT, "nwr.yaml"), help="Path to nwr.yaml")
    ap.add_argument("--db", default=None, help="Override SQLite alerts.db path")
    ap.add_argument("--out-dir", default=None, help="Override AAM output directory")
    ap.add_argument("--now", default=None, help="Override current UTC ISO timestamp (for testing)")
    ap.add_argument("--clear", action="store_true", help="Clear active AAM banner files immediately")
    ap.add_argument("--test", action="store_true", help="Print banner files without writing")
    args = ap.parse_args()

    cfg = load_yaml(args.config) if args.config else {}
    data_dir = str(cfg.get("data_dir", "/var/lib/nwr"))
    db_path = args.db or os.path.join(data_dir, "alerts.db")
    now_utc = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    try:
        update_aam_files(
            cfg=cfg,
            db_path=db_path,
            config_path=args.config,
            out_dir_override=args.out_dir,
            now_utc=now_utc,
            test_mode=args.test,
            clear_only=args.clear,
        )
    except (sqlite3.Error, OSError) as e:
        print(f"ERROR updating AAM banners (existing files preserved): {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
