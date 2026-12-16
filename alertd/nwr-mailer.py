#!/usr/bin/env python3
"""nwr-mailer.py — Email one SAME alert (start or expiry).

Called by nwr-samed.py with --event/--areas/--station/--raw/...
SMTP credentials come from environment variables or a .env file
(checked in --env, /opt/nwr/.env, <repo>/.env, and alertd/.env) —
never from nwr.yaml:

  SMTP_HOST, SMTP_PORT (default 587), SMTP_SSL (0/1), SMTP_STARTTLS (1/0),
  SMTP_TLS_VERIFY (1/0, default 1 — set 0 only for self-signed local relays),
  SMTP_USER, SMTP_PASS, SMTP_FROM, ALERT_TO (comma-separated recipients)

With --test, prints the rendered message instead of connecting to SMTP.
"""
import argparse
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nwr_config import load_yaml
from nwr_format import (
    build_alert_message,
    load_county_names,
    load_env,
    resolve_extension,
    resolve_host_attribution,
)


def build_ssl_context():
    """Return a verifying TLS context unless SMTP_TLS_VERIFY=0 is explicitly set."""
    verify_raw = os.environ.get("SMTP_TLS_VERIFY", "1").strip().lower()
    verify = verify_raw not in ("0", "false", "no", "off")
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def build_message(args, county_names, cfg=None):
    extension = args.extension or resolve_extension(args.freq, cfg)
    host_callsign, info_email = resolve_host_attribution(cfg)
    tz_name = str((cfg or {}).get("timezone", "") or "").strip()
    return build_alert_message(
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
        ascii_mode=False,
    )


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
        ctx = build_ssl_context()
        with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as s:
            if user:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as s:
            if use_starttls:
                ctx = build_ssl_context()
                s.starttls(context=ctx)
            if user:
                s.login(user, password)
            s.send_message(msg)


def main():
    ap = argparse.ArgumentParser(description="Send one SAME alert email.")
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
    ap.add_argument("--test", action="store_true", help="Print instead of sending")
    args = ap.parse_args()

    load_env(args.env)
    cfg = load_yaml(args.config) if args.config else {}
    county_names = load_county_names(args.config)
    subject, body = build_message(args, county_names, cfg=cfg)

    if args.test:
        print(f"Subject: {subject}\n\n{body}")
        return 0

    try:
        send_smtp(subject, body)
    except Exception as e:
        print(f"ERROR sending alert email: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
