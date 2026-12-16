"""nwr_config.py — Shared YAML config loader and SAME protocol primitives for NWR-Hub.

Uses PyYAML (`yaml.safe_load`) when available, and falls back to a strict
built-in parser for the flat/two-level YAML subset used by nwr.yaml so offline
validation tests still run when python3-yaml is not installed. Unsupported YAML
constructs raise ValueError loudly rather than silently dropping keys.
"""
import os
import re
from datetime import datetime, timedelta, timezone

try:
    import yaml as _yaml
except ImportError:
    _yaml = None

FREQS = [
    "162.400",
    "162.425",
    "162.450",
    "162.475",
    "162.500",
    "162.525",
    "162.550",
]

# Optional leading channel tag like "[162.425] "
FREQ_TAG_RE = re.compile(r"^\[(\d{3}\.\d{3})\]\s*")

# SAME header: ZCZC-ORG-EEE-PSSCCC[-PSSCCC...]+TTTT-JJJHHMM-LLLLLLLL-
# Station field LLLLLLLL allows '/', '.', spaces, alphanumerics (e.g. "KALY/NWS").
SAME_RE = re.compile(
    r"ZCZC-([A-Z]{3})-([A-Z]{3})-([0-9-]+)\+(\d{4})-(\d{3})(\d{4})-([^-]{1,8})-"
)

# Strict End-Of-Message marker line (never matches NNNN embedded in a ZCZC header)
EOM_RE = re.compile(r"^(?:\[\d{3}\.\d{3}\]\s*)?(?:EAS:\s*)?NNNN\s*$")

_NON_PRINTABLE_ASCII_RE = re.compile(r"[^\x20-\x7e]")


def sanitize_ota_text(text: str) -> str:
    """Strip any characters outside printable 7-bit ASCII (0x20..0x7E) from OTA fields."""
    if not text:
        return ""
    return _NON_PRINTABLE_ASCII_RE.sub("", str(text))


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
    if not candidates:
        raise ValueError(f"Invalid SAME date/time: jday={jday}, {hour:02d}:{minute:02d}")
    # Pick the candidate closest in time to now (handles Dec 31 / Jan 1 boundary cleanly).
    return min(candidates, key=lambda d: abs((d - now).total_seconds()))


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i]
    return line


def _parse_key(text: str) -> str:
    """Parse a YAML mapping key as a raw string (preserving trailing zeros like 162.400)."""
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_scalar(text: str):
    s = text.strip()
    if s == "":
        return ""
    if s in ("|", ">", "|-", ">-", "|+", ">+"):
        raise ValueError(
            f"Unsupported YAML block scalar {s!r} in fallback parser; install python3-yaml."
        )
    if s[0] in ("&", "*"):
        raise ValueError(
            f"Unsupported YAML anchor/alias {s!r} in fallback parser; install python3-yaml."
        )
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("{") and s.endswith("}"):
        raise ValueError(
            f"Unsupported YAML flow mapping {s!r} in fallback parser; install python3-yaml."
        )
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        if "{" in inner or "[" in inner:
            raise ValueError(
                f"Unsupported nested YAML flow sequence {s!r} in fallback parser; install python3-yaml."
            )
        return [_parse_scalar(part) for part in inner.split(",")]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        return s


def _fallback_safe_load(text: str) -> dict:
    data = {}
    current_key = None
    sub_indent = None
    for lineno, raw in enumerate(text.splitlines(), start=1):
        cleaned = _strip_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        if cleaned.startswith("\t"):
            raise ValueError(f"Tab indentation on line {lineno} is invalid YAML.")
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if indent == 0:
            if ":" not in stripped:
                raise ValueError(
                    f"Unsupported top-level YAML line {lineno}: {stripped!r}; install python3-yaml."
                )
            k_raw, v_raw = stripped.split(":", 1)
            key = _parse_key(k_raw)
            v_str = v_raw.strip()
            sub_indent = None
            if v_str == "":
                data[key] = None
                current_key = key
            else:
                data[key] = _parse_scalar(v_str)
                current_key = None
        else:
            if current_key is None:
                raise ValueError(
                    f"Unexpected indentation on line {lineno}: {stripped!r}; install python3-yaml."
                )
            if sub_indent is None:
                sub_indent = indent
            elif indent > sub_indent:
                raise ValueError(
                    f"Unsupported YAML nesting deeper than 2 levels on line {lineno}; install python3-yaml."
                )
            elif indent < sub_indent:
                raise ValueError(
                    f"Inconsistent YAML indentation on line {lineno}; install python3-yaml."
                )

            if stripped.startswith("- "):
                if data[current_key] is None:
                    data[current_key] = []
                if not isinstance(data[current_key], list):
                    raise ValueError(
                        f"Mixed mapping/list under {current_key!r} on line {lineno}."
                    )
                data[current_key].append(_parse_scalar(stripped[2:]))
            elif ":" in stripped:
                if data[current_key] is None:
                    data[current_key] = {}
                if not isinstance(data[current_key], dict):
                    raise ValueError(
                        f"Mixed list/mapping under {current_key!r} on line {lineno}."
                    )
                k_raw, v_raw = stripped.split(":", 1)
                sub_key = _parse_key(k_raw)
                v_str = v_raw.strip()
                if v_str == "":
                    raise ValueError(
                        f"Unsupported nested block under {current_key}.{sub_key} on line {lineno}; install python3-yaml."
                    )
                data[current_key][sub_key] = _parse_scalar(v_str)
            else:
                raise ValueError(
                    f"Unsupported YAML line {lineno}: {stripped!r}; install python3-yaml."
                )

    for k, v in list(data.items()):
        if v is None:
            data[k] = {}
    return data


def _normalize_keys(obj):
    """Ensure YAML dict keys that look like NWR floats (e.g. 162.4 -> '162.400') stay strings."""
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        if isinstance(k, float):
            ks = f"{k:.3f}" if f"{k:.3f}" in FREQS else str(k)
        else:
            ks = str(k)
        out[ks] = _normalize_keys(v) if isinstance(v, dict) else v
    return out


def load_yaml(path: str) -> dict:
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if _yaml is not None:
        return _normalize_keys(_yaml.safe_load(text) or {})
    return _fallback_safe_load(text)
