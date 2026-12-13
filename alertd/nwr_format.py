"""nwr_format.py — Shared SAME alert formatting, .env loading, and address helpers.

Used by both alertd/nwr-mailer.py (SMTP email) and alertd/nwr-bbs.py
(JNOS / BPQ packet BBS bulletin poster) so email and packet bulletins carry
the exact same alert details from a single source of truth.
"""
import json
import os
import re
import sys
import textwrap
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import load_yaml

ORIGINATOR_NAMES = {
    "WXR": ("The National Weather Service", "the National Weather Service"),
    "CIV": ("Civil Authorities", "Civil Authorities"),
    "PEP": ("The Primary Entry Point", "the Primary Entry Point"),
    "EAS": ("An EAS Participant", "an EAS Participant"),
    "EAN": ("National Alert System", "the National Alert System"),
}

_RAW_SAME_RE = re.compile(
    r"ZCZC-([A-Z]{3})-([A-Z]{3})-([0-9-]+)\+(\d{4})-(\d{3})(\d{4})-([^-]{1,8})-"
)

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
    """Load key=value pairs from .env without overriding existing env vars."""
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


US_FIPS_PATH = os.path.join(HERE, "us_fips.json")
_US_FIPS_CACHE = None


def _load_bundled_fips():
    global _US_FIPS_CACHE
    if _US_FIPS_CACHE is not None:
        return _US_FIPS_CACHE
    names = dict(DEFAULT_COUNTY_NAMES)
    if os.path.exists(US_FIPS_PATH):
        with open(US_FIPS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            names.update({str(k).strip(): str(v).strip() for k, v in data.items()})
    _US_FIPS_CACHE = names
    return _US_FIPS_CACHE


def load_county_names(config_path=None):
    names = dict(_load_bundled_fips())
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


def _sanitize_packet_call(raw: str) -> str:
    """Keep up to 6 uppercase alphanumeric chars for standard AX.25/BBS TO field."""
    base = str(raw or "").strip().split("/", 1)[0]
    cleaned = re.sub(r"[^A-Za-z0-9]", "", base).upper()
    return cleaned[:6]


def resolve_bbs_recipient(freq: str, station: str, cfg: dict) -> str:
    """Resolve the packet BBS TO callsign (max 6 chars, alphanumeric).

    Primary: NWR transmitter callsign mapped per frequency in nwr.yaml
    (`channel_callsigns`, e.g. "162.425": "WXM45").
    Fallback: sanitized SAME station WFO prefix (e.g. "KALY/NWS" -> "KALY").
    """
    callsigns = (cfg or {}).get("channel_callsigns", {}) or {}
    if freq:
        mapped = _sanitize_packet_call(callsigns.get(str(freq).strip(), ""))
        if mapped:
            return mapped
    fallback = _sanitize_packet_call(station)
    return fallback or "NWR"


def resolve_extension(freq: str, cfg: dict) -> str:
    """Resolve the MeshPhone dial string from nwr.yaml for a channel frequency.

    Returns e.g. "315-3572 (3572 locally)" when office_code and extensions[freq]
    are configured, falling back to the IVR extension ("315-3570 (NWR channel menu)")
    if freq is unmapped, or "" if no extensions are configured yet.
    """
    cfg = cfg or {}
    office = str(cfg.get("office_code", "") or "").strip()
    has_office = bool(office and office != "XXX")

    if freq:
        exts = cfg.get("extensions", {}) or {}
        ext = str(exts.get(str(freq).strip(), "") or "").strip()
        if ext and ext != "XXXX":
            if has_office:
                return f"{office}-{ext} ({ext} locally)"
            return ext

    ivr = str(cfg.get("ivr_extension", "") or "").strip()
    if ivr and ivr != "XXXX":
        if has_office:
            return f"{office}-{ivr} (NWR channel menu)"
        return f"{ivr} (NWR channel menu)"

    return ""


def resolve_host_attribution(cfg: dict):
    """Return (host_callsign, info_email) for the alert disclaimer footer."""
    cfg = cfg or {}
    bbs_cfg = cfg.get("bbs", {}) or {}
    callsign = str(
        cfg.get("host_callsign") or bbs_cfg.get("callsign") or ""
    ).strip()
    info_email = str(cfg.get("info_email") or "").strip()
    return callsign, info_email


def to_ascii(text: str) -> str:
    """Convert UTF-8 alert text to clean 7-bit ASCII for packet radio BBSes."""
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return text.encode("ascii", "ignore").decode("ascii")


def format_area_lines(areas_csv, county_names):
    """Return one formatted line per FIPS code, e.g. '036043 Herkimer County, NY'."""
    out = []
    for raw in [a.strip() for a in areas_csv.split(",") if a.strip()]:
        if raw == "000000":
            out.append("000000 United States")
            continue
        if len(raw) == 6 and raw.isdigit():
            prefix = SUBDIVISION_NAMES.get(raw[0], "")
            base = county_names.get(raw[1:])
            if base:
                out.append(f"{raw} {prefix}{base}")
                continue
        out.append(raw)
    return out


def _indefinite_article(phrase: str) -> str:
    return "an" if phrase and phrase[0].lower() in "aeiou" else "a"


def _resolve_raw_times(raw: str, now=None):
    """Extract (org, purge, issue_dt_utc, expires_dt_utc) from a raw SAME header if valid."""
    m = _RAW_SAME_RE.search(raw or "")
    if not m:
        return "", "", None, None
    org, _, _, purge, jday_s, hhmm, _ = m.groups()
    jday = int(jday_s)
    hour = int(hhmm[:2])
    minute = int(hhmm[2:])
    if not (1 <= jday <= 366 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return org, purge, None, None
    ref = now or datetime.now(timezone.utc)
    candidates = []
    for year in (ref.year - 1, ref.year, ref.year + 1):
        try:
            dt = datetime(year, 1, 1, hour, minute, tzinfo=timezone.utc) + timedelta(days=jday - 1)
            if dt.year == year:
                candidates.append(dt)
        except ValueError:
            continue
    if not candidates:
        return org, purge, None, None
    issue_dt = min(candidates, key=lambda d: abs((d - ref).total_seconds()))
    expires_dt = issue_dt + timedelta(hours=int(purge[:2]), minutes=int(purge[2:]))
    return org, purge, issue_dt, expires_dt


def _parse_iso_to_local(iso_text: str):
    if not iso_text:
        return None
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except ValueError:
        return None


def _format_purge_hhmm(purge: str) -> str:
    p = str(purge or "").strip()
    if len(p) == 4 and p.isdigit():
        return f"{p[:2]}:{p[2:]}"
    return p


def build_alert_message(
    *,
    kind="start",
    org="",
    event="",
    areas="",
    station="",
    raw="",
    freq="",
    extension="",
    issue_utc="",
    expires_utc="",
    purge="",
    host_callsign="",
    info_email="",
    county_names=None,
    ascii_mode=False,
    max_subject=0,
    wrap_width=0,
):
    """Build (subject, body) for an alert start or expiry notification."""
    county_names = county_names if county_names is not None else load_county_names()
    event_name = EVENT_NAMES.get(event, event)
    areas_human = format_areas(areas, county_names)
    area_lines = format_area_lines(areas, county_names)
    dash = "-" if ascii_mode else "—"

    # Fill missing org / purge / timestamps from raw SAME header when invoked standalone
    raw_org, raw_purge, raw_issue_dt, raw_expires_dt = _resolve_raw_times(raw)
    org_code = (org or raw_org or "WXR").strip().upper()
    purge_code = (purge or raw_purge or "").strip()

    issue_local = _parse_iso_to_local(issue_utc) or (
        raw_issue_dt.astimezone() if raw_issue_dt else None
    )
    expires_local = _parse_iso_to_local(expires_utc) or (
        raw_expires_dt.astimezone() if raw_expires_dt else None
    )

    org_title, org_mid = ORIGINATOR_NAMES.get(
        org_code, (f"Originator {org_code}", f"originator {org_code}")
    )

    prefix = "[NWR EXPIRED]" if kind == "end" else "[NWR]"
    if len(area_lines) >= 3:
        area_summary = f"{len(area_lines)} areas" + (f" ({freq} MHz)" if freq else "")
    else:
        area_summary = areas_human
    subject = f"{prefix} {event_name} {dash} {area_summary}"

    lines = []
    if kind == "end":
        if issue_local and expires_local:
            lead = (
                f"The {event_name} issued by {org_mid} at "
                f"{issue_local.strftime('%H:%M')} local time on "
                f"{issue_local.strftime('%Y/%m/%d')} has EXPIRED at "
                f"{expires_local.strftime('%H:%M')} local time for the following areas:"
            )
        elif expires_local:
            lead = (
                f"The {event_name} issued by {org_mid} has EXPIRED at "
                f"{expires_local.strftime('%H:%M')} local time on "
                f"{expires_local.strftime('%Y/%m/%d')} for the following areas:"
            )
        else:
            lead = f"The {event_name} issued by {org_mid} has EXPIRED for the following areas:"
    else:
        article = _indefinite_article(event_name)
        if issue_local:
            lead = (
                f"{org_title} has issued {article} {event_name} at "
                f"{issue_local.strftime('%H:%M')} local time on "
                f"{issue_local.strftime('%Y/%m/%d')} for the following areas:"
            )
        else:
            lead = f"{org_title} has issued {article} {event_name} for the following areas:"

    lines.extend(textwrap.wrap(lead, width=wrap_width or 72))
    lines.append("")
    if area_lines:
        lines.extend(area_lines)
    else:
        lines.append("(none)")

    if kind != "end" and purge_code:
        dur = _format_purge_hhmm(purge_code)
        lines.append("")
        if expires_local:
            lines.append(f"This weather alert is in effect for the next {dur} hours")
            lines.append(f"(expires at {expires_local.strftime('%H:%M')} local time).")
        else:
            lines.append(f"This weather alert is in effect for the next {dur} hours.")

    lines.append("")
    st_label = station or "unknown"
    if freq:
        lines.append(f"Issuing station: {st_label} ({freq} MHz)")
    else:
        lines.append(f"Issuing station: {st_label}")
    if raw:
        lines.append(f"SAME header: {raw}")
    if extension:
        lines.append("")
        lines.append(f"Listen live on MeshPhone: dial {extension}")

    credit_parts = ["NWR-Hub (github.com/gm1ymi/NWR-Hub)"]
    if host_callsign:
        credit_parts.append(f"Host: {host_callsign}")
    if info_email:
        credit_parts.append(info_email)

    lines += [
        "",
        "---",
        "NOTICE: Store-and-forward delivery may be delayed; not for life or",
        "property safety. Rely on direct OTA NOAA Weather Radio for warnings.",
        " | ".join(credit_parts),
    ]

    if ascii_mode:
        subject = to_ascii(subject)
        lines = [to_ascii(line) for line in lines]

    if max_subject and len(subject) > max_subject:
        subject = subject[: max_subject - 3].rstrip() + "..."

    if wrap_width:
        wrapped = []
        for line in lines:
            if not line or len(line) <= wrap_width:
                wrapped.append(line)
            else:
                wrapped.extend(
                    textwrap.wrap(
                        line,
                        width=wrap_width,
                        break_long_words=False,
                        break_on_hyphens=False,
                    )
                )
        lines = wrapped

    return subject, "\n".join(lines) + "\n"
