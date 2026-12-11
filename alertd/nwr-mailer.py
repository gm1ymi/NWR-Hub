#!/usr/bin/env python3
"""nwr-mailer.py — Email one SAME alert (start or expiry).

Called by nwr-samed.py with --event/--areas/--station/--raw/...
SMTP credentials come from environment variables or a .env file
(checked in --env, /opt/nwr/.env, <repo>/.env, and alertd/.env) —
never from nwr.yaml:

  SMTP_HOST, SMTP_PORT (default 587), SMTP_SSL (0/1), SMTP_STARTTLS (1/0),
  SMTP_USER, SMTP_PASS, SMTP_FROM, ALERT_TO (comma-separated recipients)

With --test, prints the rendered message instead of connecting to SMTP.
"""
import argparse
import os
import smtplib
import sys
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import load_yaml

# Standard NWS / FCC SAME event codes
EVENT_NAMES = {
    # Weather warnings
    "BZW": "Blizzard Warning",
    "CFW": "Coastal Flood Warning",
    "DSW": "Dust Storm Warning",
    "EWW": "Extreme Wind Warning",
    "FFW": "Flash Flood Warning",
    "FLW": "Flood Warning",
    "FRW": "Fire Warning",
    "FZW": "Freeze Warning",
    "HUW": "Hurricane Warning",
    "HWW": "High Wind Warning",
    "SMW": "Special Marine Warning",
    "SQW": "Snow Squall Warning",
    "SVR": "Severe Thunderstorm Warning",
    "TOR": "Tornado Warning",
    "TRW": "Tropical Storm Warning",
    "TSW": "Tsunami Warning",
    "WSW": "Winter Storm Warning",
    # Weather watches
    "CFA": "Coastal Flood Watch",
    "FFA": "Flash Flood Watch",
    "FLA": "Flood Watch",
    "HUA": "Hurricane Watch",
    "HWA": "High Wind Watch",
    "SVA": "Severe Thunderstorm Watch",
    "TOA": "Tornado Watch",
    "TRA": "Tropical Storm Watch",
    "TSA": "Tsunami Watch",
    "WSA": "Winter Storm Watch",
    # Statements & advisories
    "FFS": "Flash Flood Statement",
    "FLS": "Flood Statement",
    "HLS": "Hurricane Local Statement",
    "SPS": "Special Weather Statement",
    "SVS": "Severe Weather Statement",
    "WWY": "Winter Weather Advisory",
    # Civil / Emergency / Tests
    "ADR": "Administrative Message",
    "AVW": "Avalanche Warning",
    "AVA": "Avalanche Watch",
    "BLU": "Blue Alert",
    "CAE": "Child Abduction Emergency (AMBER Alert)",
    "CDW": "Civil Danger Warning",
    "CEM": "Civil Emergency Message",
    "DMO": "Practice/Demo Warning",
    "EAN": "National Emergency Message",
    "EAT": "Emergency Action Termination",
    "EQW": "Earthquake Warning",
    "EVI": "Evacuation Immediate",
    "HMW": "Hazardous Materials Warning",
    "LAE": "Local Area Emergency",
    "LEW": "Law Enforcement Warning",
    "NAT": "National Audible Test",
    "NIC": "National Information Center",
    "NMN": "Network Message Notification",
    "NPT": "National Periodic Test",
    "NUW": "Nuclear Power Plant Warning",
    "RHW": "Radiological Hazard Warning",
    "RMT": "Required Monthly Test",
    "RWT": "Required Weekly Test",
    "SPW": "Shelter in Place Warning",
    "VOW": "Volcano Warning",
}

SUBDIVISION_NAMES = {
    "0": "",
    "1": "NW ",
    "2": "N ",
    "3": "NE ",
    "4": "W ",
    "5": "Central ",
    "6": "E ",
    "7": "SW ",
    "8": "S ",
    "9": "SE ",
}

DEFAULT_COUNTY_NAMES = {
    "36043": "Herkimer County, NY",
    "36065": "Oneida County, NY",
    "36057": "Montgomery County, NY",
    "36035": "Fulton County, NY",
    "36077": "Otsego County, NY",
    "36041": "Hamilton County, NY",
    "36049": "Lewis County, NY",
    "36053": "Madison County, NY",
    "36095": "Schoharie County, NY",
}


def load_env(explicit_path=None):
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    candidates += [
        os.path.join(ROOT, ".env"),
        os.path.join(HERE, ".env"),
        "/opt/nwr/.env",
    ]
    for env_path in candidates:
        if env_path and os.path.exists(env_path):
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        val = v.strip()
                        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                            val = val[1:-1]
                        os.environ.setdefault(k.strip(), val)
            return env_path
    return None


def load_county_names(config_path):
    names = dict(DEFAULT_COUNTY_NAMES)
    cfg = load_yaml(config_path) if config_path else {}
    for k, v in (cfg.get("county_names", {}) or {}).items():
        names[str(k).strip()] = str(v).strip()
    return names


def format_areas(areas_csv, county_names):
    parts = []
    for raw in [a.strip() for a in areas_csv.split(",") if a.strip()]:
        if raw == "000000":
            parts.append("United States (000000)")
            continue
        if len(raw) == 6 and raw.isdigit():
            prefix = SUBDIVISION_NAMES.get(raw[0], "")
            base = county_names.get(raw[1:])
            if base:
                parts.append(f"{prefix}{base} ({raw})")
                continue
        parts.append(raw)
    return ", ".join(parts) if parts else "(none)"


def build_message(args, county_names):
    event_name = EVENT_NAMES.get(args.event, args.event)
    areas_human = format_areas(args.areas, county_names)
    prefix = "[NWR EXPIRED]" if args.kind == "end" else "[NWR]"
    subject = f"{prefix} {event_name} — {areas_human}"

    lines = [
        f"{event_name} ({args.event})" + (" — EXPIRED" if args.kind == "end" else ""),
        f"Counties: {areas_human}",
        f"Issuing station: {args.station or 'unknown'}",
    ]
    if args.freq:
        lines.append(f"Channel: {args.freq} MHz")
    if args.issue_utc:
        lines.append(f"Effective (UTC): {args.issue_utc}")
    if args.expires_utc:
        lines.append(f"Expires (UTC):   {args.expires_utc}")
    if args.purge:
        lines.append(f"Duration (HHMM): +{args.purge}")
    lines.append(f"SAME header:     {args.raw}")
    lines.append("")
    if args.extension:
        lines.append(f"Listen live on MeshPhone: dial {args.extension}")
    else:
        lines.append("Listen live on MeshPhone — see nwr.yaml for your channel extension.")
    return subject, "\n".join(lines) + "\n"


def send_smtp(subject, body):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    use_ssl = os.environ.get("SMTP_SSL", "0").strip().lower() in ("1", "true", "yes") or port == 465
    use_starttls = os.environ.get("SMTP_STARTTLS", "1").strip().lower() in ("1", "true", "yes")
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    timeout = float(os.environ.get("SMTP_TIMEOUT", "15"))

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = os.environ["ALERT_TO"]
    msg.set_content(body)

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=timeout) as s:
            if user:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as s:
            if use_starttls:
                s.starttls()
            if user:
                s.login(user, password)
            s.send_message(msg)


def main():
    ap = argparse.ArgumentParser(description="Send one SAME alert email.")
    ap.add_argument("--kind", choices=("start", "end"), default="start")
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
    ap.add_argument("--test", action="store_true", help="Print instead of sending")
    args = ap.parse_args()

    load_env(args.env)
    county_names = load_county_names(args.config)
    subject, body = build_message(args, county_names)

    if args.test:
        print(f"Subject: {subject}\n\n{body}")
        return 0

    try:
        send_smtp(subject, body)
    except Exception as e:
        print(f"nwr-mailer: failed to send '{subject}': {e}", file=sys.stderr)
        return 1
    print(f"mailed: {subject}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
