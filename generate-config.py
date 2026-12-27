#!/usr/bin/env python3
"""Generate Asterisk and RTLSDR-Airband configs for NWR-Hub from nwr.yaml.

Reads nwr.yaml next to this script (or --config PATH) and writes generated
configuration files into generated/. Nothing is written directly to /etc —
review and copy them as described in generated/README.

Requires: python3-yaml  (apt install python3-yaml)
"""
import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
ALERTD_DIR = os.path.join(HERE, "alertd")
if ALERTD_DIR not in sys.path:
    sys.path.insert(0, ALERTD_DIR)
from nwr_config import FREQS, load_yaml
from nwr_format import parse_env_file

SECRET_FILES = {"iax_nwr_pbx.conf", "iax_nwr_hub.conf"}

_EXAMPLE_LABELS = {"162.425": "Middleville", "162.450": "Cooperstown", "162.550": "Syracuse"}
_EXAMPLE_CALLSIGNS = {"162.425": "WXM45", "162.450": "WWH35", "162.550": "WXL31"}


def resolve_iax_secret(cfg, env_path=None):
    """Resolve IAX2 shared secret from IAX_SECRET (.env / env) or legacy nwr.yaml.

    Reads .env into a local dict without mutating os.environ so unrelated
    credentials (SMTP/BBS) are never leaked into process environment.
    """
    env_secret = ""
    if env_path is not None:
        env_secret = parse_env_file(env_path).get("IAX_SECRET", "").strip()
    else:
        env_secret = os.environ.get("IAX_SECRET", "").strip()
        if not env_secret:
            for candidate in (os.path.join(HERE, ".env"), "/opt/nwr/.env"):
                val = parse_env_file(candidate).get("IAX_SECRET", "").strip()
                if val:
                    env_secret = val
                    break
    yaml_secret = str(cfg.get("iax_secret", "") or "").strip()
    if env_secret:
        return env_secret, "env"
    if yaml_secret:
        return yaml_secret, "yaml"
    return "CHANGE-ME", "none"


def load_config(config_path, env_path=None):
    cfg = load_yaml(config_path)

    office = str(cfg.get("office_code", "")).strip()
    exts = cfg.get("extensions", {}) or {}
    ivr = str(cfg.get("ivr_extension", "") or "").strip()

    if office in ("", "XXX") or not re.fullmatch(r"\d{3}", office):
        print(
            "WARNING: office_code is still a placeholder or not 3 digits in nwr.yaml.",
            file=sys.stderr,
        )

    missing = []
    seen = {}
    for fr in FREQS:
        ext = str(exts.get(fr, "") or "").strip()
        if ext in ("", "XXXX"):
            missing.append(fr)
            continue
        if not re.fullmatch(r"\d{4}", ext):
            print(
                f"WARNING: extension '{ext}' for {fr} MHz is not 4 digits.",
                file=sys.stderr,
            )
        if ext in seen:
            print(
                f"WARNING: duplicate extension '{ext}' used by both "
                f"{seen[ext]} and {fr} MHz.",
                file=sys.stderr,
            )
        seen[ext] = fr

    if ivr:
        if not re.fullmatch(r"\d{4}", ivr):
            print(f"WARNING: ivr_extension '{ivr}' is not 4 digits.", file=sys.stderr)
        if ivr in seen:
            print(
                f"WARNING: ivr_extension '{ivr}' collides with {seen[ivr]} MHz.",
                file=sys.stderr,
            )

    if missing:
        print(
            f"WARNING: no extension set for {', '.join(missing)} — "
            "those channels are skipped in the generated dialplan.",
            file=sys.stderr,
        )

    secret, secret_src = resolve_iax_secret(cfg, env_path=env_path)
    if secret in ("", "CHANGE-ME"):
        print(
            "WARNING: IAX_SECRET is still unset or 'CHANGE-ME' (set IAX_SECRET in /opt/nwr/.env).",
            file=sys.stderr,
        )
    elif secret_src == "yaml":
        print(
            "WARNING: iax_secret is read from nwr.yaml (deprecated); move it to IAX_SECRET in /opt/nwr/.env.",
            file=sys.stderr,
        )
    if ";" in secret:
        print(
            "WARNING: IAX secret contains ';', which starts a comment in Asterisk configs! Choose a secret without ';'.",
            file=sys.stderr,
        )

    counties = cfg.get("counties") or []
    if not counties:
        print(
            'WARNING: counties is empty in nwr.yaml — SAME daemon will fail closed until 6-digit FIPS code(s) or ["*"] are set.',
            file=sys.stderr,
        )
    if str(cfg.get("host_callsign", "")).strip().upper() == "N0CALL":
        labels = cfg.get("channel_labels") or {}
        callsigns = cfg.get("channel_callsigns") or {}
        if labels == _EXAMPLE_LABELS or callsigns == _EXAMPLE_CALLSIGNS:
            print(
                "WARNING: channel_labels / channel_callsigns / counties still appear to be template examples — review for your area.",
                file=sys.stderr,
            )

    return cfg, office, exts, ivr, secret


def active_channels(exts):
    """Return list of (index, freq, ext) for channels with configured extensions."""
    result = []
    for idx, fr in enumerate(FREQS):
        ext = str(exts.get(fr, "") or "").strip()
        if ext and ext != "XXXX":
            result.append((idx, fr, ext))
    return result


def render_rtl_airband(cfg):
    """Render RTLSDR-Airband multichannel NFM config with dual UDP outputs."""
    sdr = cfg.get("sdr", {}) or {}
    audio = cfg.get("audio", {}) or {}

    dev_idx = int(sdr.get("device_index", 0))
    center_mhz = float(sdr.get("center_freq_mhz", 162.4875))
    sample_rate = float(sdr.get("sample_rate_msps", 2.56))
    gain = float(sdr.get("gain", 40.0))
    ppm = int(sdr.get("ppm", 0))
    squelch = int(sdr.get("squelch_threshold", -120))
    tau = int(sdr.get("tau", 750))
    bandwidth = int(sdr.get("bandwidth", 12000))
    highpass = int(sdr.get("highpass", 100))
    lowpass = int(sdr.get("lowpass", 3000))
    if lowpass > 0 and lowpass < highpass:
        print(
            f"WARNING: sdr.lowpass ({lowpass}) < sdr.highpass ({highpass}); resetting lowpass to 3000.",
            file=sys.stderr,
        )
        lowpass = 3000

    udp_host = str(audio.get("udp_host", "127.0.0.1"))
    moh_base = int(audio.get("moh_base_port", 16400))
    same_base = int(audio.get("same_base_port", 17400))

    lines = [
        "# Generated by generate-config.py from nwr.yaml — do not hand-edit.",
        "# Requires RTLSDR-Airband built with -DNFM=ON (see capture/build-rtl-airband.sh).",
        "# Test foreground: rtl_airband -f -c /opt/nwr/generated/rtl_airband.conf",
        "",
        "devices: (",
        "  {",
        '    type = "rtlsdr";',
        f"    index = {dev_idx};",
        '    mode = "multichannel";',
        f"    sample_rate = {sample_rate:.2f};",
        f"    centerfreq = {center_mhz:.4f};",
        f"    gain = {gain:.1f};",
        f"    correction = {ppm};",
        f"    tau = {tau};",
        "    channels: (",
    ]

    for idx, fr in enumerate(FREQS):
        moh_port = moh_base + idx
        same_port = same_base + idx
        comma = "," if idx < len(FREQS) - 1 else ""
        ch_lines = [
            "      {",
            f"        freq = {float(fr):.3f};",
            '        modulation = "nfm";',
            f"        squelch_threshold = {squelch};",
        ]
        if bandwidth > 0:
            ch_lines.append(f"        bandwidth = {bandwidth};")
        ch_lines += [
            f"        highpass = {highpass};",
            f"        lowpass = {lowpass};",
            "        outputs: (",
            "          {",
            '            type = "udp_stream";',
            f'            dest_address = "{udp_host}";',
            f"            dest_port = {moh_port};",
            "            continuous = true;",
            "          },",
            "          {",
            '            type = "udp_stream";',
            f'            dest_address = "{udp_host}";',
            f"            dest_port = {same_port};",
            "            continuous = true;",
            "          }",
            "        );",
            f"      }}{comma}",
        ]
        lines += ch_lines

    lines += [
        "    );",
        "  }",
        ");",
        "",
    ]
    return "\n".join(lines)


def render_musiconhold(cfg):
    """Render Asterisk musiconhold.conf (mode=custom, format=slin).

    With cachertclasses=yes, Asterisk spawns ONE helper process per channel
    and broadcasts that single live PCM stream to all simultaneous callers
    (listen-only by definition — no ConfBridge, EAGI, or Local feeders needed).
    Explicit UDP flags are passed so Asterisk never needs read access to nwr.yaml.
    """
    install_dir = str(cfg.get("install_dir", "/opt/nwr")).rstrip("/")
    moh_script = f"{install_dir}/feeder/nwr-moh.py"
    audio = cfg.get("audio", {}) or {}
    udp_host = str(audio.get("udp_host", "127.0.0.1"))
    moh_base = int(audio.get("moh_base_port", 16400))
    rate = int(audio.get("udp_sample_rate", 16000))
    fmt = str(audio.get("udp_format", "f32le"))

    lines = [
        "; Generated by generate-config.py from nwr.yaml — do not hand-edit.",
        "; Copy to /etc/asterisk/musiconhold_nwr.conf and #include it from",
        "; /etc/asterisk/musiconhold.conf (or copy directly on a dedicated NWR-Hub Pi).",
        "; Ensure [general] has cachertclasses=yes, then run:",
        ";   asterisk -rx 'moh reload'",
        "",
        "[general]",
        "cachertclasses=yes",
        "",
    ]

    for idx, fr in enumerate(FREQS):
        port = moh_base + idx
        lines += [
            f"[nwr-{fr}]",
            "mode=custom",
            "format=slin",
            f"application={moh_script} --host {udp_host} --port {port} --rate {rate} --format {fmt} {fr}",
            "",
        ]
    return "\n".join(lines)


def _channel_display_name(cfg, fr):
    """Display name shown on caller's phone screen via CONNECTEDLINE(name)."""
    callsigns = cfg.get("channel_callsigns", {}) or {}
    call = str(callsigns.get(fr, "") or "").strip().upper()
    if call:
        return f"{call} {fr}"
    return f"NWR {fr}"


def _call_timing(cfg):
    """Return (call_timeout_sec, ring_wait_sec) from nwr.yaml (defaults: 900s, 9s)."""
    timeout = int(cfg.get("call_timeout_sec", 900))
    ring_wait = int(cfg.get("ring_wait_sec", 9))
    return max(0, timeout), max(0, ring_wait)


def _timeout_line(ext_expr, timeout_sec):
    if timeout_sec <= 0:
        return []
    mins = timeout_sec // 60
    note = f"limit call to {mins} mins" if timeout_sec % 60 == 0 else f"limit call to {timeout_sec}s"
    return [f"exten => {ext_expr},n,Set(TIMEOUT(absolute)={timeout_sec})      ; {note}"]


def _ring_lines(ext_expr, ring_wait_sec):
    if ring_wait_sec <= 0:
        return []
    return [
        f"exten => {ext_expr},n,Ringing()",
        f"exten => {ext_expr},n,Wait({ring_wait_sec})",
    ]


def _render_ivr_block(cfg, office, exts, ivr, target_context, four_digit_only=False):
    """Render optional IVR dialplan with spoken voice instructions & DTMF 1..7."""
    if not ivr:
        return []
    timeout_sec, ring_wait_sec = _call_timing(cfg)
    full_ivr = f"{office}{ivr}"
    primary = ivr if four_digit_only else full_ivr
    data_dir = str(cfg.get("data_dir", "/var/lib/nwr")).rstrip("/")
    prompt_base = f"{data_dir}/sounds/nwr-ivr"
    prompt_wav = f"{prompt_base}.wav"

    lines = [
        f"; Optional IVR front door — dial {ivr} locally or {full_ivr} on MeshPhone",
        f"exten => {primary},1,NoOp(NWR IVR front door)",
        f"exten => {primary},n,NoOp(Caller ID=${{CALLERID(number)}})",
        *_timeout_line(primary, timeout_sec),
        f"exten => {primary},n,Set(CONNECTEDLINE(name,i)=NWR Menu)",
        f"exten => {primary},n,Set(CONNECTEDLINE(num,i)={primary})",
        f"exten => {primary},n,Set(CONNECTEDLINE(pres)=allowed)",
        *_ring_lines(primary, ring_wait_sec),
        f"exten => {primary},n,Answer()",
        f"exten => {primary},n,Goto(nwr-ivr,s,1)",
    ]
    if not four_digit_only:
        lines.append(f"exten => {ivr},1,Goto({target_context},{full_ivr},1)")
    lines += [
        "",
        "[nwr-ivr]",
        "; Spoken menu generated by: python3 /opt/nwr/feeder/build-ivr-prompt.py",
        "; Press 1 (162.400) through 7 (162.550) at any time (barge-in), or 0/* to repeat.",
        "exten => s,1,NoOp(NWR Channel Menu)",
        "exten => s,n,Wait(0.5)",
        f"exten => s,n,GotoIf($[${{STAT(e,{prompt_wav})}}]?playcustom:playfallback)",
        f"exten => s,n(playcustom),Background({prompt_base})",
        "exten => s,n,WaitExten(10)",
        "exten => s,n,Hangup()",
        "; Fallback if custom WAV has not been generated yet (uses built-in Asterisk sounds):",
        "exten => s,n(playfallback),Background(digits/1&digits/2&digits/3&digits/4&digits/5&digits/6&digits/7)",
        "exten => s,n,WaitExten(10)",
        "exten => s,n,Hangup()",
        "",
    ]
    for idx, fr in enumerate(FREQS, start=1):
        ext = str(exts.get(fr, "") or "").strip()
        if not ext or ext == "XXXX":
            continue
        target_ext = ext if four_digit_only else f"{office}{ext}"
        lines += [
            f"; Press {idx} -> {fr} MHz",
            f"exten => {idx},1,Goto({target_context},{target_ext},1)",
        ]
    lines += [
        "; Press 0 or * to repeat the menu",
        "exten => 0,1,Goto(s,1)",
        "exten => *,1,Goto(s,1)",
        "exten => i,1,Playback(pbx-invalid)",
        "exten => i,n,Goto(s,1)",
        "exten => t,1,Hangup()",
        "",
    ]
    return lines


def render_nwr_hub_extensions(cfg, office, exts, ivr):
    """Dialplan for the dedicated NWR-Hub Pi Asterisk (deployment: separate).

    Uses 4-digit extensions only; the MeshPhone PBX dials Dial(IAX2/<trunk>/${EXTEN}).
    """
    timeout_sec, ring_wait_sec = _call_timing(cfg)
    lines = [
        "; Generated by generate-config.py — NWR-Hub side (deployment: separate).",
        "; Copy to /etc/asterisk/extensions_nwr.conf on the NWR-Hub Pi and",
        "; #include it from /etc/asterisk/extensions.conf.",
        "; Incoming 4-digit IAX2 calls from the MeshPhone PBX land in context [nwr].",
        "",
        "[nwr]",
    ]
    for _, fr, ext in active_channels(exts):
        disp = _channel_display_name(cfg, fr)
        lines += [
            f"exten => {ext},1,NoOp(NWR {fr} MHz via MeshPhone)",
            f"exten => {ext},n,NoOp(Caller ID=${{CALLERID(number)}})",
            *_timeout_line(ext, timeout_sec),
            f"exten => {ext},n,Set(CONNECTEDLINE(name,i)={disp})",
            f"exten => {ext},n,Set(CONNECTEDLINE(num,i)={ext})",
            f"exten => {ext},n,Set(CONNECTEDLINE(pres)=allowed)",
            *_ring_lines(ext, ring_wait_sec),
            f"exten => {ext},n,Answer()",
            f"exten => {ext},n,MusicOnHold(nwr-{fr})",
            f"exten => {ext},n,Hangup()",
            "",
        ]
    lines += _render_ivr_block(cfg, office, exts, ivr, "nwr", four_digit_only=True)
    return "\n".join(lines)


def render_colocated_extensions(cfg, office, exts, ivr):
    """Dialplan for deployment: colocated (SDR plugged straight into the PBX)."""
    timeout_sec, ring_wait_sec = _call_timing(cfg)
    lines = [
        "; Generated by generate-config.py — PBX side (deployment: colocated).",
        "; Add inside [from-internal-custom] in /etc/asterisk/extensions_custom.conf",
        "; (never edit meshphone.conf directly, as MeshPhone updates overwrite it).",
        "; Reload with: asterisk -rx 'dialplan reload'",
        "",
        "[from-internal-custom]",
    ]
    for _, fr, ext in active_channels(exts):
        full = f"{office}{ext}"
        disp = _channel_display_name(cfg, fr)
        lines += [
            f"exten => {full},1,NoOp(NWR {fr} MHz, colocated)",
            f"exten => {full},n,NoOp(Caller ID=${{CALLERID(number)}})",
            *_timeout_line(full, timeout_sec),
            f"exten => {full},n,Set(CONNECTEDLINE(name,i)={disp})",
            f"exten => {full},n,Set(CONNECTEDLINE(num,i)={full})",
            f"exten => {full},n,Set(CONNECTEDLINE(pres)=allowed)",
            *_ring_lines(full, ring_wait_sec),
            f"exten => {full},n,Answer()",
            f"exten => {full},n,MusicOnHold(nwr-{fr})",
            f"exten => {full},n,Hangup()",
            f"exten => {ext},1,Goto(from-internal-custom,{full},1)",
            "",
        ]
    lines += _render_ivr_block(cfg, office, exts, ivr, "from-internal-custom")
    return "\n".join(lines)


def _trunk_name(cfg):
    return str(cfg.get("iax_trunk_name", "nwr-hub")).strip() or "nwr-hub"


def render_pbx_snippets(cfg, office, exts, ivr):
    """Snippets for the MeshPhone PBX (FreePBX) when deployment: separate.

    Placed in extensions_custom.conf ([from-internal-custom]) rather than
    meshphone.conf so automated MeshPhone routing updates never overwrite them.
    Dials the 4-digit extension over IAX2 (matching extensions_nwr_hub.conf) and
    sets CONNECTEDLINE(name/num) with Dial 'I' so SIP phones show the NWR
    station callsign and frequency.
    """
    trunk = _trunk_name(cfg)
    lines = [
        "; Generated by generate-config.py — MeshPhone PBX side (deployment: separate).",
        "; Paste under [from-internal-custom] in /etc/asterisk/extensions_custom.conf.",
        "; Do NOT put these in meshphone.conf (external MeshPhone updates overwrite it).",
        "; If [from-internal-custom] already exists in extensions_custom.conf, paste",
        "; only the 'exten =>' lines under the existing heading, then run:",
        ";   asterisk -rx 'dialplan reload'",
        "; Note: for phone displays to show station callsign/frequency, ensure your",
        "; FreePBX extensions have Send RPID set to 'Send P-Asserted-Identity header'",
        "; (or 'Send Remote-Party-ID header' for older SIP phones).",
        "",
        "[from-internal-custom]",
        "; --- 1. Local 4-digit dialing (also handles remote 7-digit calls stripped by MeshPhone) ---",
    ]
    if ivr:
        lines += [
            f"; NWR IVR front door — dial {ivr} locally or {office}{ivr} on MeshPhone",
            f"exten => {ivr},1,Set(CONNECTEDLINE(name,i)=NWR Menu)",
            f"exten => {ivr},n,Set(CONNECTEDLINE(num,i)={office}${{EXTEN}})",
            f"exten => {ivr},n,Set(CONNECTEDLINE(pres)=allowed)",
            f"exten => {ivr},n,Dial(IAX2/{trunk}/${{EXTEN}})",
            f"exten => {ivr},n,Hangup()",
            "",
        ]
    for _, fr, ext in active_channels(exts):
        disp = _channel_display_name(cfg, fr)
        lines += [
            f"; NWR {fr} MHz — dial {ext} locally or {office}{ext} on MeshPhone",
            f"exten => {ext},1,Set(CONNECTEDLINE(name,i)={disp})",
            f"exten => {ext},n,Set(CONNECTEDLINE(num,i)={office}${{EXTEN}})",
            f"exten => {ext},n,Set(CONNECTEDLINE(pres)=allowed)",
            f"exten => {ext},n,Dial(IAX2/{trunk}/${{EXTEN}},,I)",
            f"exten => {ext},n,Hangup()",
            "",
        ]

    lines += [
        "; --- 2. 7-digit dialing from local phones ---",
    ]
    if ivr:
        full_ivr = f"{office}{ivr}"
        lines.append(f"exten => {full_ivr},1,Goto(from-internal-custom,{ivr},1)")
    for _, fr, ext in active_channels(exts):
        full = f"{office}{ext}"
        lines.append(f"exten => {full},1,Goto(from-internal-custom,{ext},1)")

    lines += [
        "",
        "; --- 3. MeshPhone white-pages listing (optional) ---",
    ]
    for _, fr, ext in active_channels(exts):
        lines.append(f";   NOAA Weather Radio {fr} MHz — {office}{ext}")
    if ivr:
        lines.append(f";   NOAA Weather Radio Menu (IVR) — {office}{ivr}")
    return "\n".join(lines) + "\n"


def render_iax_pbx(cfg, secret=None):
    """IAX2 peer definition for the MeshPhone PBX side (iax_custom.conf)."""
    trunk = _trunk_name(cfg)
    nwr_host = str(cfg.get("nwr_hub_host") or cfg.get("nwr_pi_host") or "nwr-hub.local.mesh")
    pbx_user = str(cfg.get("pbx_callsign", "MY-PBX"))
    secret = str(secret if secret is not None else cfg.get("iax_secret", "CHANGE-ME"))

    lines = [
        "; Generated by generate-config.py — IAX2 trunk (MeshPhone PBX side).",
        "; Copy to /etc/asterisk/iax_custom.conf on the MeshPhone PBX (chmod 640,",
        "; chown asterisk:asterisk), then: asterisk -rx 'iax2 reload'",
        "; Codecs follow MeshPhone norms: ulaw, alaw, gsm.",
        "",
        f"[{trunk}]",
        "type=friend",
        f"host={nwr_host}",
        f"username={pbx_user}",
        f"secret={secret}",
        "auth=md5",
        "context=MeshPhone",
        "disallow=all",
        "allow=ulaw",
        "allow=alaw",
        "allow=gsm",
        "qualify=yes",
        "transfer=no",
        "trunk=yes",
        "",
    ]
    return "\n".join(lines)


def render_iax_nwr_hub(cfg, secret=None):
    """Mirrored IAX2 peer definition for the NWR-Hub side (iax.conf)."""
    pbx_host = str(cfg.get("pbx_host", "pbx.local.mesh"))
    pbx_user = str(cfg.get("pbx_callsign", "MY-PBX"))
    secret = str(secret if secret is not None else cfg.get("iax_secret", "CHANGE-ME"))

    # Peer section name matches the username sent by the PBX ([<pbx_callsign>])
    # so Asterisk authenticates incoming IAX2 calls cleanly by username + host.
    lines = [
        "; Generated by generate-config.py — IAX2 trunk (NWR-Hub side).",
        "; Copy to /etc/asterisk/iax_nwr.conf on the NWR-Hub Pi (chmod 640,",
        "; chown asterisk:asterisk) and #include it from /etc/asterisk/iax.conf,",
        "; then: asterisk -rx 'iax2 reload'",
        "",
        f"[{pbx_user}]",
        "type=friend",
        f"host={pbx_host}",
        f"username={pbx_user}",
        f"secret={secret}",
        "auth=md5",
        "context=nwr",
        "disallow=all",
        "allow=ulaw",
        "allow=alaw",
        "allow=gsm",
        "qualify=yes",
        "transfer=no",
        "trunk=yes",
        "",
    ]
    return "\n".join(lines)


def render_readme(deployment):
    return (
        "Generated NWR-Hub configs — review before copying into /etc.\n\n"
        "1. rtl_airband.conf — 7-channel NFM config for RTLSDR-Airband.\n"
        "   Test foreground: rtl_airband -f -c generated/rtl_airband.conf\n"
        "   Service: systemctl enable --now nwr-airband.service\n\n"
        "2. musiconhold_nwr.conf — Asterisk MusicOnHold classes (mode=custom, slin).\n"
        "   Copy to /etc/asterisk/musiconhold_nwr.conf on the box hosting audio\n"
        "   (NWR-Hub Pi for separate, PBX for colocated), #include it in musiconhold.conf,\n"
        "   and run: asterisk -rx 'moh reload'\n\n"
        + (
            "3. extensions_nwr_colocated.conf (deployment: colocated)\n"
            "   Paste under [from-internal-custom] in /etc/asterisk/extensions_custom.conf,\n"
            "   then run: asterisk -rx 'dialplan reload'\n\n"
            if deployment == "colocated"
            else (
                "3. extensions_nwr_hub.conf (deployment: separate — NWR-Hub Pi)\n"
                "   Copy to /etc/asterisk/extensions_nwr.conf on the NWR-Hub Pi,\n"
                "   #include it in extensions.conf, then: asterisk -rx 'dialplan reload'\n\n"
                "4. pbx_nwr_snippets.conf (deployment: separate — MeshPhone PBX)\n"
                "   Paste under [from-internal-custom] in /etc/asterisk/extensions_custom.conf\n"
                "   (do NOT edit meshphone.conf, as external MeshPhone updates overwrite it).\n\n"
                "5. iax_nwr_pbx.conf & iax_nwr_hub.conf (deployment: separate)\n"
                "   Install each file on its respective Asterisk box with chmod 640 and\n"
                "   chown asterisk:asterisk (contains IAX2 secret), then:\n"
                "   asterisk -rx 'iax2 reload'\n\n"
            )
        )
        + "Optional IVR voice menu:\n"
        "   If ivr_extension is set in nwr.yaml, generate the spoken menu WAV on the NWR-Hub Pi:\n"
        "     sudo -u nwr python3 /opt/nwr/feeder/build-ivr-prompt.py\n\n"
        "Test: dial the MVP extension (162.425 MHz) from a MeshPhone phone.\n"
        "If silent, check 'asterisk -rvvv' and 'journalctl -u nwr-airband -f'.\n"
    )


def _write_text_with_mode(path: str, text: str, mode: int):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    os.chmod(path, mode)


def generate(config_path, out_dir, env_path=None):
    cfg, office, exts, ivr, secret = load_config(config_path, env_path=env_path)
    deployment = str(cfg.get("deployment", "separate")).strip()
    os.makedirs(out_dir, exist_ok=True)

    files = {
        "rtl_airband.conf": render_rtl_airband(cfg),
        "musiconhold_nwr.conf": render_musiconhold(cfg),
    }

    if deployment == "colocated":
        files["extensions_nwr_colocated.conf"] = render_colocated_extensions(
            cfg, office, exts, ivr
        )
    else:
        files["extensions_nwr_hub.conf"] = render_nwr_hub_extensions(
            cfg, office, exts, ivr
        )
        files["pbx_nwr_snippets.conf"] = render_pbx_snippets(cfg, office, exts, ivr)
        files["iax_nwr_pbx.conf"] = render_iax_pbx(cfg, secret=secret)
        files["iax_nwr_hub.conf"] = render_iax_nwr_hub(cfg, secret=secret)

    files["README"] = render_readme(deployment)

    written = []
    for name, text in files.items():
        path = os.path.join(out_dir, name)
        mode = 0o640 if name in SECRET_FILES else 0o644
        _write_text_with_mode(path, text, mode)
        written.append(path)
    return written


def main():
    ap = argparse.ArgumentParser(description="Generate NWR-Hub configs from nwr.yaml.")
    ap.add_argument(
        "--config", default=os.path.join(HERE, "nwr.yaml"), help="Path to nwr.yaml"
    )
    ap.add_argument(
        "--env", default=None, help="Explicit .env file path (for IAX_SECRET)"
    )
    ap.add_argument(
        "--out", default=os.path.join(HERE, "generated"), help="Output directory"
    )
    args = ap.parse_args()

    written = generate(args.config, args.out, env_path=args.env)
    for path in written:
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
