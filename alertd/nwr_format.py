"""nwr_format.py — Shared SAME alert formatting, .env loading, and address helpers.

Used by both alertd/nwr-mailer.py (SMTP email) and alertd/nwr-bbs.py
(JNOS / BPQ packet BBS bulletin poster) so email and packet bulletins carry
the exact same alert details from a single source of truth.
"""
import os
import re
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

import sys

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


def build_alert_message(
    *,
    kind="start",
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
    county_names = county_names if county_names is not None else DEFAULT_COUNTY_NAMES
    event_name = EVENT_NAMES.get(event, event)
    areas_human = format_areas(areas, county_names)
    dash = "-" if ascii_mode else "—"

    prefix = "[NWR EXPIRED]" if kind == "end" else "[NWR]"
    subject = f"{prefix} {event_name} {dash} {areas_human}"

    lines = [
        f"{event_name} ({event})" + (f" {dash} EXPIRED" if kind == "end" else ""),
        f"Counties: {areas_human}",
        f"Issuing station: {station or 'unknown'}",
    ]
    if freq:
        lines.append(f"Channel: {freq} MHz")
    if issue_utc:
        lines.append(f"Effective (UTC): {issue_utc}")
    if expires_utc:
        lines.append(f"Expires (UTC):   {expires_utc}")
    if purge:
        lines.append(f"Duration (HHMM): +{purge}")
    lines.append(f"SAME header:     {raw}")
    if extension:
        lines.append("")
        lines.append(f"Listen live on MeshPhone: dial {extension}")

    lines += [
        "",
        "----------",
        "Disclaimer: Timeliness of this alert cannot be guaranteed, due to the",
        "store-and-forward processes used in message forwarding. Timeliness can",
        "only be guaranteed through direct reception of the Over The Air signal",
        "from the NOAA Weather Radio transmitter. These alerts via Mesh networking",
        "or packet radio should not be relied upon for the safety of life or",
        "property.",
        "----------",
        "Powered by NWR-Hub - https://github.com/gm1ymi/NWR-Hub",
    ]
    if host_callsign:
        lines.append(f"This NOAA WX receiver hosted by {host_callsign}")
    if info_email:
        lines.append(f"More info: {info_email}")
    lines.append("----------")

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
