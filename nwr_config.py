"""nwr_config.py — Shared YAML config loader for NWR-Hub.

Uses PyYAML (`yaml.safe_load`) when available, and falls back to a minimal
built-in parser for the flat/two-level YAML subset used by nwr.yaml so every
script and validation test runs even without python3-yaml installed.
"""
import os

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


def _parse_scalar(text: str):
    s = text.strip()
    if s == "":
        return ""
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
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
    for raw in text.splitlines():
        cleaned = _strip_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if indent == 0:
            if ":" not in stripped:
                continue
            k_raw, v_raw = stripped.split(":", 1)
            key = str(_parse_scalar(k_raw))
            v_str = v_raw.strip()
            if v_str == "":
                data[key] = None
                current_key = key
            else:
                data[key] = _parse_scalar(v_str)
                current_key = None
        else:
            if current_key is None:
                continue
            if stripped.startswith("- "):
                if data[current_key] is None:
                    data[current_key] = []
                data[current_key].append(_parse_scalar(stripped[2:]))
            elif ":" in stripped:
                if data[current_key] is None:
                    data[current_key] = {}
                k_raw, v_raw = stripped.split(":", 1)
                sub_key = str(_parse_scalar(k_raw))
                data[current_key][sub_key] = _parse_scalar(v_raw)

    for k, v in list(data.items()):
        if v is None:
            data[k] = {}
    return data


def load_yaml(path: str) -> dict:
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if _yaml is not None:
        return _yaml.safe_load(text) or {}
    return _fallback_safe_load(text)
