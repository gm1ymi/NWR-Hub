"""nwr_format.py — Shared SAME alert formatting, .env loading, and address helpers.

Used by alertd/nwr-mailer.py (SMTP email), alertd/nwr-bbs.py (JNOS/BPQ packet
BBS bulletin poster), and alertd/nwr-aam.py (AREDN AAM banners) so all channels
share a single source of truth for event names, FIPS labels, timezones, and
OTA text sanitization.
"""
import json
import os
import re
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from nwr_config import SAME_RE, load_yaml, resolve_issue_datetime, sanitize_ota_text

ORIGINATOR_NAMES = {
    "WXR": ("The National Weather Service", "the National Weather Service"),
    "CIV": ("Civil Authorities", "Civil Authorities"),
    "PEP": ("The Primary Entry Point", "the Primary Entry Point"),
    "EAS": ("An EAS Participant", "an EAS Participant"),
    "EAN": ("National Alert System", "the National Alert System"),
}

# Standard NWS / FCC Part 11 SAME event codes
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
    "LSW": "Lakeshore Flood Warning",
    "SMW": "Special Marine Warning",
    "SQW": "Snow Squall Warning",
    "SSW": "Storm Surge Warning",
    "SVR": "Severe Thunderstorm Warning",
    "TOR": "Tornado Warning",
    "TRW": "Tropical Storm Warning",
    "TSW": "Tsunami Warning",
    "WSW": "Winter Storm Warning",
    # Weather watches
    "CFA": "Coastal Flood Watch",
    "FFA": "Flash Flood Watch",
    "FLA": "Flood Watch",
    "FZA": "Freeze Watch",
    "HUA": "Hurricane Watch",
    "HWA": "High Wind Watch",
    "LSA": "Lakeshore Flood Watch",
    "SSA": "Storm Surge Watch",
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
    "AVA": "Avalanche Watch",
    "AVW": "Avalanche Warning",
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
    "TOE": "911 Telephone Outage Emergency",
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

_ASCII_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _parse_env_value(raw_val: str) -> str:
    """Parse one .env value: honor single/double quotes and strip unquoted # comments."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    # Strip inline comment preceded by whitespace
    for i, ch in enumerate(val):
        if ch == "#" and (i == 0 or val[i - 1].isspace()):
            return val[:i].rstrip()
    return val


def parse_env_file(env_path: str) -> dict:
    """Parse key=value pairs from a .env file into a dict without mutating os.environ."""
    values = {}
    if not env_path or not os.path.exists(env_path):
        return values
    with open(env_path, encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export ") or line.startswith("export\t"):
                line = line[6:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            if not key:
                continue
            values[key] = _parse_env_value(v)
    return values


def load_env(explicit_path=None):
    """Load key=value pairs from .env into os.environ.

    When explicit_path is given (--env), its entries take precedence over
    inherited environment variables so isolated runs never leak live credentials.
    Otherwise, existing process environment variables take precedence.
    """
    if explicit_path:
        if os.path.exists(explicit_path):
            for key, val in parse_env_file(explicit_path).items():
                os.environ[key] = val
            return explicit_path
        return None

    for env_path in (
        os.path.join(ROOT, ".env"),
        os.path.join(HERE, ".env"),
        "/opt/nwr/.env",
    ):
        if env_path and os.path.exists(env_path):
            for key, val in parse_env_file(env_path).items():
                os.environ.setdefault(key, val)
            return env_path
    return None


def resolve_timezone(tz_name=None):
    """Resolve an optional IANA timezone name to a tzinfo (None = host system local tz)."""
    name = str(tz_name or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        print(
            f"WARNING: unknown timezone {name!r} in nwr.yaml; falling back to system timezone.",
            file=sys.stderr,
            flush=True,
        )
        return None


def to_display_tz(dt: datetime, tz_name=None) -> datetime:
    """Convert an aware datetime to the configured IANA timezone (or host local tz)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz = resolve_timezone(tz_name)
    return dt.astimezone(tz) if tz is not None else dt.astimezone()


def tz_label(dt: datetime) -> str:
    """Return a concise timezone abbreviation (e.g. 'EST', 'EDT', 'UTC') or 'local'."""
    abbr = (dt.tzname() or "").strip()
    return abbr if abbr else "local"


US_FIPS_PATH = os.path.join(HERE, "us_fips.json")
_US_FIPS_CACHE = None


def _load_bundled_fips():
    global _US_FIPS_CACHE
    if _US_FIPS_CACHE is not None:
        return _US_FIPS_CACHE
    names = {}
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
        parts.append(sanitize_ota_text(raw))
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
    """Convert UTF-8 alert text to clean printable 7-bit ASCII (keeps newlines/tabs)."""
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    cleaned = text.encode("ascii", "ignore").decode("ascii")
    return _ASCII_CTRL_KEEP_NL_RE.sub("", cleaned)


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
        out.append(sanitize_ota_text(raw))
    return out


def _indefinite_article(phrase: str) -> str:
    return "an" if phrase and phrase[0].lower() in "aeiou" else "a"


def _resolve_raw_times(raw: str, now=None):
    """Extract (org, purge, issue_dt_utc, expires_dt_utc) from a raw SAME header if valid."""
    m = SAME_RE.search(sanitize_ota_text(raw or ""))
    if not m:
        return "", "", None, None
    org, _, _, purge, jday_s, hhmm, _ = m.groups()
    jday = int(jday_s)
    hour = int(hhmm[:2])
    minute = int(hhmm[2:])
    if not (1 <= jday <= 366 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return org, purge, None, None
    try:
        issue_dt = resolve_issue_datetime(jday, hour, minute, now=now)
    except ValueError:
        return org, purge, None, None
    expires_dt = issue_dt + timedelta(hours=int(purge[:2]), minutes=int(purge[2:]))
    return org, purge, issue_dt, expires_dt


def _parse_iso_to_local(iso_text: str, tz_name=None):
    if not iso_text:
        return None
    try:
        dt = datetime.fromisoformat(iso_text)
        return to_display_tz(dt, tz_name=tz_name)
    except ValueError:
        return None


def format_purge_duration(purge: str) -> str:
    """Format SAME HHMM purge duration naturally (e.g. '30 minutes', '1 hour 30 minutes')."""
    p = str(purge or "").strip()
    if len(p) == 4 and p.isdigit():
        hours = int(p[:2])
        mins = int(p[2:])
        parts = []
        if hours:
            parts.append(f"{hours} hour" if hours == 1 else f"{hours} hours")
        if mins or not parts:
            parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
        return " ".join(parts)
    return sanitize_ota_text(p)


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
    tz_name="",
    ascii_mode=False,
    max_subject=0,
    wrap_width=0,
):
    """Build (subject, body) for an alert start or expiry notification."""
    county_names = county_names if county_names is not None else load_county_names()
    event = sanitize_ota_text(event).strip().upper()
    station = sanitize_ota_text(station).strip()
    raw = sanitize_ota_text(raw).strip()
    freq = sanitize_ota_text(freq).strip()
    event_name = EVENT_NAMES.get(event, event)
    areas_human = format_areas(areas, county_names)
    area_lines = format_area_lines(areas, county_names)
    dash = "-" if ascii_mode else "—"

    # Fill missing org / purge / timestamps from raw SAME header when invoked standalone
    raw_org, raw_purge, raw_issue_dt, raw_expires_dt = _resolve_raw_times(raw)
    org_code = sanitize_ota_text(org or raw_org or "WXR").strip().upper()
    purge_code = sanitize_ota_text(purge or raw_purge or "").strip()

    issue_local = _parse_iso_to_local(issue_utc, tz_name=tz_name) or (
        to_display_tz(raw_issue_dt, tz_name=tz_name) if raw_issue_dt else None
    )
    expires_local = _parse_iso_to_local(expires_utc, tz_name=tz_name) or (
        to_display_tz(raw_expires_dt, tz_name=tz_name) if raw_expires_dt else None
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
                f"{issue_local.strftime('%H:%M')} {tz_label(issue_local)} on "
                f"{issue_local.strftime('%Y/%m/%d')} has EXPIRED at "
                f"{expires_local.strftime('%H:%M')} {tz_label(expires_local)} for the following areas:"
            )
        elif expires_local:
            lead = (
                f"The {event_name} issued by {org_mid} has EXPIRED at "
                f"{expires_local.strftime('%H:%M')} {tz_label(expires_local)} on "
                f"{expires_local.strftime('%Y/%m/%d')} for the following areas:"
            )
        else:
            lead = f"The {event_name} issued by {org_mid} has EXPIRED for the following areas:"
    else:
        article = _indefinite_article(event_name)
        if issue_local:
            lead = (
                f"{org_title} has issued {article} {event_name} at "
                f"{issue_local.strftime('%H:%M')} {tz_label(issue_local)} on "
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
        dur = format_purge_duration(purge_code)
        lines.append("")
        if expires_local:
            lines.append(f"This weather alert is in effect for the next {dur}")
            lines.append(
                f"(expires at {expires_local.strftime('%H:%M')} {tz_label(expires_local)})."
            )
        else:
            lines.append(f"This weather alert is in effect for the next {dur}.")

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
    else:
        subject = sanitize_ota_text(subject) if "\n" in subject else _ASCII_CTRL_KEEP_NL_RE.sub("", subject)
        lines = [_ASCII_CTRL_KEEP_NL_RE.sub("", line) for line in lines]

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
