#!/usr/bin/env python3
"""Offline local validation suite for NWR-Hub.

Validates:
  1. Config generation (separate + IVR, colocated, RTLSDR-Airband libconfig,
     Asterisk MusicOnHold, dialplan, mirrored IAX2 trunks).
  2. Audio DSP converter (16 kHz f32le -> 8 kHz s16le anti-aliasing filter,
     clamping, chunk boundary continuity) + live localhost UDP round-trip
     through capture/udp-send.py -> feeder/nwr-moh.py (including silence fallback).
  3. SAME parser (KALY/NWS slash station IDs, sub-county FIPS wildcards,
     triple-header dedup, year rollover, expiry notifications, CLI sample test).
  4. Mailer (.env parsing, start/expiry templates, live local mock SMTP delivery).
  5. Bash syntax checks on all shell scripts.
"""
import array
from contextlib import redirect_stderr
import importlib.util
import io
import math
import os
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module(name, rel_path):
    path = os.path.join(ROOT, rel_path)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cfg_mod = load_module("nwr_config_test", "nwr_config.py")
gen_mod = load_module("generate_config", "generate-config.py")
moh_mod = load_module("nwr_moh", os.path.join("feeder", "nwr-moh.py"))
ivr_mod = load_module("build_ivr_prompt", os.path.join("feeder", "build-ivr-prompt.py"))
samed_mod = load_module("nwr_samed", os.path.join("samed", "nwr-samed.py"))
bridge_mod = load_module("nwr_same_bridge", os.path.join("samed", "nwr-same-bridge.py"))
mailer_mod = load_module("nwr_mailer", os.path.join("alertd", "nwr-mailer.py"))
fmt_mod = load_module("nwr_format", os.path.join("alertd", "nwr_format.py"))
bbs_mod = load_module("nwr_bbs", os.path.join("alertd", "nwr-bbs.py"))
aam_mod = load_module("nwr_aam", os.path.join("alertd", "nwr-aam.py"))
aam_httpd_mod = load_module("nwr_aam_httpd", os.path.join("alertd", "nwr-aam-httpd.py"))


def make_test_yaml(path, deployment="separate", ivr_extension="4900"):
    text = f"""
office_code: "555"
deployment: {deployment}
nwr_hub_host: "nwr-hub.local.mesh"
nwr_hub_callsign: "NWR-HUB"
iax_trunk_name: "nwr-hub"
pbx_host: "pbx.local.mesh"
pbx_callsign: "N0CALL-PBX"
iax_secret: "s3cr3t-test"
extensions:
  "162.400": "4901"
  "162.425": "4902"
  "162.450": "4903"
  "162.475": "4904"
  "162.500": "4905"
  "162.525": "4906"
  "162.550": "4907"
ivr_extension: "{ivr_extension}"
channel_labels:
  "162.425": "Middleville"
  "162.450": "Cooperstown"
channel_callsigns:
  "162.425": "WXM45"
  "162.450": "WWH35"
  "162.550": "WXL31"
sdr:
  device_index: 0
  center_freq_mhz: 162.4875
  sample_rate_msps: 2.56
  gain: 38.6
  ppm: 2
  squelch_threshold: -120
audio:
  udp_host: "127.0.0.1"
  moh_base_port: 16400
  same_base_port: 17400
  udp_sample_rate: 16000
  udp_format: "f32le"
mvp_frequency: "162.425"
counties:
  - "036043"
events: []
notify_on_expiry: true
host_callsign: "N0CALL"
info_email: "n0call@example.com"
data_dir: "/var/lib/nwr"
install_dir: "/opt/nwr"
"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.strip() + "\n")


def clean_test_env():
    """Return a copy of os.environ scrubbed of any live SMTP/BBS/IAX credentials."""
    env = dict(os.environ)
    for k in list(env.keys()):
        if k.startswith(("SMTP_", "BBS_")) or k in ("ALERT_TO", "IAX_SECRET"):
            env.pop(k, None)
    return env


class TestConfigGenerator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nwr-gen-")
        self.empty_env = os.path.join(self.tmp, ".empty.env")
        with open(self.empty_env, "w", encoding="utf-8") as f:
            f.write("")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_separate_generation(self):
        cfg_path = os.path.join(self.tmp, "nwr.yaml")
        out_dir = os.path.join(self.tmp, "out")
        make_test_yaml(cfg_path, deployment="separate", ivr_extension="4900")
        gen_mod.generate(cfg_path, out_dir, env_path=self.empty_env)

        with open(os.path.join(out_dir, "rtl_airband.conf"), encoding="utf-8") as f:
            airband = f.read()
        self.assertIn('mode = "multichannel";', airband)
        self.assertIn("centerfreq = 162.4875;", airband)
        self.assertIn("sample_rate = 2.56;", airband)
        self.assertIn("tau = 750;", airband)
        self.assertIn("squelch_threshold = -120;", airband)
        self.assertEqual(airband.count("bandwidth = 12000;"), 7)
        self.assertEqual(airband.count("highpass = 100;"), 7)
        self.assertEqual(airband.count("lowpass = 3000;"), 7)
        self.assertEqual(airband.count('modulation = "nfm";'), 7)
        self.assertEqual(airband.count('type = "udp_stream";'), 14)
        for port in list(range(16400, 16407)) + list(range(17400, 17407)):
            self.assertIn(f"dest_port = {port};", airband)

        with open(os.path.join(out_dir, "musiconhold_nwr.conf"), encoding="utf-8") as f:
            moh = f.read()
        self.assertIn("cachertclasses=yes", moh)
        self.assertEqual(moh.count("mode=custom"), 7)
        self.assertEqual(moh.count("format=slin"), 7)
        self.assertIn(
            "application=/opt/nwr/feeder/nwr-moh.py --host 127.0.0.1 --port 16401 --rate 16000 --format f32le 162.425",
            moh,
        )
        self.assertNotIn("--config", moh)

        with open(os.path.join(out_dir, "extensions_nwr_hub.conf"), encoding="utf-8") as f:
            ext_hub = f.read()
        # 4-digit extensions only on NWR-Hub side, with Caller ID NoOp, 15-min timeout, Ringing(), Wait(9)
        self.assertIn("exten => 4902,1,NoOp(NWR 162.425 MHz via MeshPhone)", ext_hub)
        self.assertIn("exten => 4902,n,NoOp(Caller ID=${CALLERID(number)})", ext_hub)
        self.assertIn("exten => 4902,n,Set(TIMEOUT(absolute)=900)      ; limit call to 15 mins", ext_hub)
        self.assertIn("exten => 4902,n,Set(CONNECTEDLINE(name,i)=WXM45 162.425)", ext_hub)
        self.assertIn("exten => 4902,n,Set(CONNECTEDLINE(num,i)=4902)", ext_hub)
        self.assertIn("exten => 4901,n,Set(CONNECTEDLINE(name,i)=NWR 162.400)", ext_hub)
        self.assertIn("exten => 4902,n,Ringing()", ext_hub)
        self.assertIn("exten => 4902,n,Wait(9)", ext_hub)
        self.assertIn("exten => 4902,n,MusicOnHold(nwr-162.425)", ext_hub)
        self.assertNotIn("exten => 5554902", ext_hub)
        self.assertNotIn("exten => 5554900", ext_hub)
        self.assertNotIn("exten => _555", ext_hub)
        self.assertNotIn("ConfBridge", ext_hub)
        self.assertNotIn("type=user", ext_hub)
        self.assertIn("[nwr-ivr]", ext_hub)
        self.assertIn("exten => 4900,1,NoOp(NWR IVR front door)", ext_hub)
        self.assertIn("Set(CONNECTEDLINE(name,i)=NWR Menu)", ext_hub)
        self.assertIn("Background(/var/lib/nwr/sounds/nwr-ivr)", ext_hub)
        self.assertIn("exten => 2,1,Goto(nwr,4902,1)", ext_hub)
        self.assertIn("exten => 0,1,Goto(s,1)", ext_hub)

        with open(os.path.join(out_dir, "pbx_nwr_snippets.conf"), encoding="utf-8") as f:
            pbx_snip = f.read()
        self.assertIn("[from-internal-custom]", pbx_snip)
        self.assertIn("exten => 4902,1,Set(CONNECTEDLINE(name,i)=WXM45 162.425)", pbx_snip)
        self.assertIn("exten => 4902,n,Set(CONNECTEDLINE(pres)=allowed)", pbx_snip)
        self.assertIn("exten => 4902,n,Dial(IAX2/nwr-hub/${EXTEN},,I)", pbx_snip)
        self.assertIn("exten => 4900,1,Set(CONNECTEDLINE(name,i)=NWR Menu)", pbx_snip)
        self.assertIn("exten => 4900,n,Dial(IAX2/nwr-hub/${EXTEN})", pbx_snip)
        self.assertIn("exten => 5554902,1,Goto(from-internal-custom,4902,1)", pbx_snip)
        self.assertIn("exten => 5554900,1,Goto(from-internal-custom,4900,1)", pbx_snip)

        with open(os.path.join(out_dir, "iax_nwr_pbx.conf"), encoding="utf-8") as f:
            iax_pbx = f.read()
        with open(os.path.join(out_dir, "iax_nwr_hub.conf"), encoding="utf-8") as f:
            iax_hub = f.read()
        self.assertIn("[nwr-hub]", iax_pbx)
        self.assertIn("auth=md5", iax_pbx)
        self.assertIn("username=N0CALL-PBX", iax_pbx)
        self.assertIn("[N0CALL-PBX]", iax_hub)
        self.assertIn("context=nwr", iax_hub)
        # Issue #5: generated IAX2 secret files must not be world-readable (0640)
        for secret_name in ("iax_nwr_pbx.conf", "iax_nwr_hub.conf"):
            mode = stat.S_IMODE(os.stat(os.path.join(out_dir, secret_name)).st_mode)
            self.assertEqual(mode, 0o640)

    def test_iax_secret_from_env_and_fallback_yaml_safety(self):
        # Issue #5: IAX_SECRET in .env takes precedence over nwr.yaml and warns on ';'
        cfg_path = os.path.join(self.tmp, "env-nwr.yaml")
        env_path = os.path.join(self.tmp, ".env")
        out_dir = os.path.join(self.tmp, "out-env")
        make_test_yaml(cfg_path)
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(
                'export IAX_SECRET="env-strong-secret" # inline comment\n'
                'BBS_PASS=should-not-leak-into-environ\n'
            )
        old_val = os.environ.pop("IAX_SECRET", None)
        old_bbs = os.environ.pop("BBS_PASS", None)
        try:
            gen_mod.generate(cfg_path, out_dir, env_path=env_path)
            with open(os.path.join(out_dir, "iax_nwr_hub.conf"), encoding="utf-8") as f:
                self.assertIn("secret=env-strong-secret", f.read())
            # Must not pollute os.environ with unrelated .env keys
            self.assertNotIn("BBS_PASS", os.environ)
        finally:
            os.environ.pop("IAX_SECRET", None)
            os.environ.pop("BBS_PASS", None)
            if old_val is not None:
                os.environ["IAX_SECRET"] = old_val
            if old_bbs is not None:
                os.environ["BBS_PASS"] = old_bbs

        # Issue #13: fallback YAML parser preserves unquoted 162.400 key and rejects unsupported constructs
        parsed = cfg_mod._fallback_safe_load('extensions:\n  162.400: "4901"\n')
        self.assertEqual(parsed["extensions"]["162.400"], "4901")
        with self.assertRaises(ValueError):
            cfg_mod._fallback_safe_load("a:\n  b:\n    c: 1\n")
        with self.assertRaises(ValueError):
            cfg_mod._fallback_safe_load("a: {x: 1}\n")

    def test_colocated_generation(self):
        cfg_path = os.path.join(self.tmp, "nwr.yaml")
        out_dir = os.path.join(self.tmp, "out")
        make_test_yaml(cfg_path, deployment="colocated", ivr_extension="4900")
        gen_mod.generate(cfg_path, out_dir, env_path=self.empty_env)

        with open(os.path.join(out_dir, "extensions_nwr_colocated.conf"), encoding="utf-8") as f:
            coloc = f.read()
        self.assertIn("[from-internal-custom]", coloc)
        self.assertIn("exten => 5554902,n,MusicOnHold(nwr-162.425)", coloc)
        self.assertIn("exten => 2,1,Goto(from-internal-custom,5554902,1)", coloc)
        self.assertFalse(os.path.exists(os.path.join(out_dir, "iax_nwr_pbx.conf")))

    def test_ivr_prompt_text(self):
        cfg_path = os.path.join(self.tmp, "nwr.yaml")
        make_test_yaml(cfg_path)
        cfg = gen_mod.load_yaml(cfg_path)
        text = ivr_mod.build_prompt_text(cfg)
        self.assertIn("NOAA Weather Radio.", text)
        self.assertIn("Press 2 for 162 point 425, Middleville.", text)
        self.assertIn("Press 3 for 162 point 450, Cooperstown.", text)
        self.assertIn("Press 0 to repeat this menu.", text)

    def test_nwr_yaml_parses_cleanly(self):
        cfg = gen_mod.load_yaml(os.path.join(ROOT, "nwr.yaml"))
        self.assertIn(str(cfg["mvp_frequency"]), gen_mod.FREQS)
        self.assertIsInstance(cfg["sdr"], dict)
        self.assertIsInstance(cfg["audio"], dict)
        self.assertIsInstance(cfg["extensions"], dict)
        self.assertIsInstance(cfg["counties"], list)
        self.assertIsInstance(cfg["events"], list)


class TestAudioDSPAndUDP(unittest.TestCase):
    def test_converter_passband_stopband_and_continuity(self):
        # 1 kHz tone (passband) at 16 kHz -> should survive decimation strongly
        n = 1600  # 100 ms
        tone_1k = array.array("f", [0.5 * math.sin(2 * math.pi * 1000 * i / 16000) for i in range(n)])
        conv = moh_mod.AudioConverter(in_rate=16000, in_format="f32le")
        out_bytes = conv.process(tone_1k.tobytes())
        out_s16 = array.array("h")
        out_s16.frombytes(out_bytes)
        self.assertEqual(len(out_s16), n // 2)
        rms_1k = math.sqrt(sum(x * x for x in out_s16[20:]) / (len(out_s16) - 20))
        self.assertGreater(rms_1k, 9000)  # ~0.5 * 32767 / sqrt(2) ~= 11585

        # 5.5 kHz & 7.5 kHz stopband tones -> strongly attenuated by 31-tap Blackman FIR (Issue #14)
        for sb_freq in (5500, 7500):
            tone_sb = array.array("f", [0.5 * math.sin(2 * math.pi * sb_freq * i / 16000) for i in range(n)])
            conv_sb = moh_mod.AudioConverter(in_rate=16000, in_format="f32le")
            sb_s16 = array.array("h")
            sb_s16.frombytes(conv_sb.process(tone_sb.tobytes()))
            rms_sb = math.sqrt(sum(x * x for x in sb_s16[40:]) / (len(sb_s16) - 40))
            self.assertLess(rms_sb, rms_1k * 0.01)  # >40 dB rejection

        # Chunk-boundary continuity: arbitrary odd byte/sample splits match contiguous run
        raw = tone_1k.tobytes()
        conv_split = moh_mod.AudioConverter(in_rate=16000, in_format="f32le")
        pieces = []
        idx = 0
        for step in (7, 13, 33, 500, 111, 2000, len(raw)):
            if idx >= len(raw):
                break
            pieces.append(conv_split.process(raw[idx : idx + step]))
            idx += step
        self.assertEqual(b"".join(pieces), out_bytes)

    def test_clamping_and_nonfinite_floats(self):
        # Issue #14: clamping plus NaN / +Inf / -Inf must never crash AudioConverter
        conv = moh_mod.AudioConverter(in_rate=8000, in_format="f32le")
        raw = array.array("f", [-5.0, -1.0, 0.0, 1.0, 5.0, float("nan"), float("inf"), float("-inf")]).tobytes()
        out = array.array("h")
        out.frombytes(conv.process(raw))
        self.assertEqual(list(out), [-32767, -32767, 0, 32767, 32767, 0, 0, 0])

        conv16 = moh_mod.AudioConverter(in_rate=16000, in_format="f32le")
        raw16 = array.array("f", [float("nan"), 0.25] * 40).tobytes()
        out16 = array.array("h")
        out16.frombytes(conv16.process(raw16))
        self.assertEqual(len(out16), 40)

    def test_udp_port_conflict_fails_loudly(self):
        # Issue #8: removing SO_REUSEADDR makes duplicate UDP bindings fail with EADDRINUSE
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(("127.0.0.1", 0))
        port = holder.getsockname()[1]
        try:
            res = subprocess.run(
                [
                    sys.executable,
                    os.path.join(ROOT, "feeder", "nwr-moh.py"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--rate",
                    "16000",
                    "--format",
                    "f32le",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("already in use", res.stderr)
        finally:
            holder.close()

    def test_live_udp_pipeline_and_silence_fallback(self):
        # Pick an ephemeral free UDP port
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        moh_proc = subprocess.Popen(
            [
                sys.executable,
                os.path.join(ROOT, "feeder", "nwr-moh.py"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--rate",
                "16000",
                "--format",
                "f32le",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Wait briefly so nwr-moh.py binds and emits at least one silence frame
            silence = moh_proc.stdout.read(320)
            self.assertEqual(silence, b"\x00" * 320)

            # Send 100 ms of 1 kHz float32 audio through capture/udp-send.py
            samples = array.array("f", [0.6 * math.sin(2 * math.pi * 1000 * i / 16000) for i in range(1600)])
            sender = subprocess.run(
                [sys.executable, os.path.join(ROOT, "capture", "udp-send.py"), f"127.0.0.1:{port}"],
                input=samples.tobytes(),
                check=True,
                timeout=5,
            )
            self.assertEqual(sender.returncode, 0)

            # Read converted audio from nwr-moh.py stdout and verify non-zero signal
            received = moh_proc.stdout.read(3200)
            pcm = array.array("h")
            pcm.frombytes(received)
            peak = max(abs(x) for x in pcm)
            self.assertGreater(peak, 10000)
        finally:
            moh_proc.terminate()
            moh_proc.wait(timeout=3)
            moh_proc.stdout.close()
            moh_proc.stderr.close()


class TestSameParserAndMailer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nwr-same-")
        self.cfg_path = os.path.join(self.tmp, "nwr.yaml")
        make_test_yaml(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_slash_station_and_fips_matching(self):
        now = datetime(2026, 12, 8, 18, 5, tzinfo=timezone.utc)
        alert = samed_mod.parse_header(
            "[162.425] EAS: ZCZC-WXR-SVR-236043+0045-3421800-KALY/NWS-", now=now
        )
        self.assertIsNotNone(alert)
        self.assertEqual(alert["freq"], "162.425")
        self.assertEqual(alert["station"], "KALY/NWS")
        self.assertEqual(alert["areas"], ["236043"])
        self.assertEqual(alert["issue_year"], 2026)
        self.assertTrue(samed_mod.fips_matches("236043", ["036043"]))
        self.assertTrue(samed_mod.fips_matches("036043", ["236043"]))
        self.assertTrue(samed_mod.fips_matches("000000", ["036043"]))
        self.assertFalse(samed_mod.fips_matches("036077", ["036043"]))

    def test_county_and_event_sanitization_warnings(self):
        # Valid entries produce zero warnings
        clean_err = io.StringIO()
        self.assertEqual(
            samed_mod.sanitize_counties(["036043", " 025003 "], err_stream=clean_err),
            ["036043", "025003"],
        )
        self.assertEqual(clean_err.getvalue(), "")

        # NBSP + literal quotes, smart quotes, YAML 1.1 octal integer (0o36043 == 15395), and typo
        err = io.StringIO()
        cleaned = samed_mod.sanitize_counties(
            ['\u00a0"036043"', "\u201c025003\u201d", 15395, "03604", "*"],
            err_stream=err,
        )
        # Issue #13: octal 15395 is recovered to "036043" with a loud warning
        self.assertEqual(cleaned, ["036043", "025003", "036043", "03604", "*"])
        warn_text = err.getvalue()
        self.assertIn("sanitized to '036043'", warn_text)
        self.assertIn("sanitized to '025003'", warn_text)
        self.assertIn("octal 15395", warn_text)
        self.assertIn('"036043"', warn_text)
        self.assertIn("invalid counties FIPS entry '03604'", warn_text)

        # Issue #13: empty counties fails closed; explicit ["*"] matches all areas
        self.assertFalse(samed_mod.fips_matches("036043", []))
        self.assertTrue(samed_mod.fips_matches("036043", ["*"]))
        with self.assertRaises(ValueError):
            samed_mod.SameProcessor(
                db_path=os.path.join(self.tmp, "empty-counties.db"),
                counties=[],
                config_path=self.cfg_path,
                test_mode=True,
            )

        # Events sanitization: strips stray NBSP/quotes and warns on invalid 3-letter code
        ev_err = io.StringIO()
        cleaned_ev = samed_mod.sanitize_events(
            ["TOR", '\u00a0"rwt"', "TORNADO"], label="events", err_stream=ev_err
        )
        self.assertEqual(cleaned_ev, ["TOR", "RWT", "TORNADO"])
        self.assertIn("sanitized to 'RWT'", ev_err.getvalue())
        self.assertIn("invalid events entry 'TORNADO'", ev_err.getvalue())

        # SameProcessor end-to-end: NBSP-corrupted county still matches after warning + sanitization
        db_path = os.path.join(self.tmp, "sanitize.db")
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            proc = samed_mod.SameProcessor(
                db_path=db_path,
                counties=['\u00a0"036043"'],
                events=["\u201cRWT\u201d"],
                config_path=self.cfg_path,
                test_mode=True,
                min_votes=1,
            )
        try:
            self.assertIn("sanitized to '036043'", stderr_buf.getvalue())
            self.assertIn("sanitized to 'RWT'", stderr_buf.getvalue())
            now = datetime(2026, 12, 14, 1, 7, tzinfo=timezone.utc)
            line = "[162.425] EAS: ZCZC-WXR-RWT-036043+0015-3480107-KALY/NWS-"
            self.assertEqual(proc.process_line(line, now=now), "notified")
        finally:
            proc.close()

    def test_same_voting_sanitization_and_strict_eom(self):
        # Issue #15: 2-of-3 voting rejects corrupted 1st copy, dispatches on 2nd valid copy
        db_path = os.path.join(self.tmp, "vote.db")
        proc = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=True,
            min_votes=2,
        )
        try:
            t0 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
            corrupt = "[162.425] EAS: ZCZC-WXR-TOR-036049+0030-3421800-KALY/NWS-"
            good = "[162.425] EAS: ZCZC-WXR-TOR-036043+0030-3421800-KALY/NWS-"
            self.assertEqual(proc.process_line(corrupt, now=t0), "pending_vote")
            self.assertEqual(proc.process_line(good, now=t0 + timedelta(seconds=1)), "pending_vote")
            self.assertEqual(proc.process_line(good, now=t0 + timedelta(seconds=2)), "notified")
            self.assertEqual(proc.process_line(good, now=t0 + timedelta(seconds=3)), "duplicate")

            # Strict EOM: header containing NNNN in station field must NOT be treated as EOM
            nnnn_hdr = "[162.425] EAS: ZCZC-WXR-RWT-036043+0015-3421805-NNNN/NWS-"
            self.assertEqual(proc.process_line(nnnn_hdr, now=t0), "pending_vote")
            self.assertEqual(proc.process_line("[162.425] EAS: NNNN", now=t0), "eom")

            # OTA control-character stripping at parse time
            ctrl_alert = samed_mod.parse_header(
                "[162.425] EAS: ZCZC-WXR-RWT-036043+0015-3421805-KA\x07\x1aLY/NWS-",
                now=t0,
            )
            self.assertEqual(ctrl_alert["station"], "KALY/NWS")
            self.assertNotIn("\x1a", ctrl_alert["raw"])
        finally:
            proc.close()

    def test_durable_delivery_retries_and_restart_recovery(self):
        # Issues #2 & #3: failed notifier is retried and unsent rows survive restart
        db_path = os.path.join(self.tmp, "durable.db")
        flag_path = os.path.join(self.tmp, "allow-send")
        fake_mailer = os.path.join(self.tmp, "fake_mailer.py")
        with open(fake_mailer, "w", encoding="utf-8") as f:
            f.write(
                "import os, sys\n"
                f"if not os.path.exists({flag_path!r}):\n"
                "    sys.stderr.write('simulated SMTP outage\\n')\n"
                "    sys.exit(1)\n"
                "sys.exit(0)\n"
            )

        t0 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
        proc = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=False,
            sync_mail=True,
            mailer_path=fake_mailer,
            min_votes=1,
        )
        try:
            # Verify independent channel queues & dynamic BBS timeout > 30s (Issue #3)
            self.assertEqual(set(proc._queues.keys()), {"email", "bbs", "aam"})
            self.assertGreater(proc.channel_timeouts["bbs"], 30.0)

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                self.assertEqual(
                    proc.process_line(
                        "[162.425] EAS: ZCZC-WXR-TOR-036043+0030-3421800-KALY/NWS-", now=t0
                    ),
                    "notified",
                )
            self.assertIn("simulated SMTP outage", stderr_buf.getvalue())
            row = proc.db.execute(
                "SELECT status, attempts FROM alert_deliveries WHERE channel='email'"
            ).fetchone()
            self.assertEqual(row, ("retry", 1))
        finally:
            proc.close()

        # Simulate daemon restart + SMTP recovery -> process_retries delivers cleanly
        with open(flag_path, "w", encoding="utf-8") as f:
            f.write("ok\n")
        proc2 = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=False,
            sync_mail=True,
            mailer_path=fake_mailer,
            min_votes=1,
        )
        try:
            dispatched = proc2.process_retries(now=t0 + timedelta(seconds=60))
            self.assertEqual(dispatched, 1)
            row = proc2.db.execute(
                "SELECT status, attempts, last_error FROM alert_deliveries WHERE channel='email'"
            ).fetchone()
            self.assertEqual(row, ("sent", 2, ""))
        finally:
            proc2.close()

    def test_stale_expiry_suppression_and_single_aam_rebuild(self):
        # Issue #12: alerts expired beyond grace window do not flood EXPIRED notices,
        # and check_expiries triggers only ONE AAM rebuild per pass.
        db_path = os.path.join(self.tmp, "stale.db")
        aam_count_file = os.path.join(self.tmp, "aam_runs.txt")
        fake_aam = os.path.join(self.tmp, "fake_aam.py")
        with open(fake_aam, "w", encoding="utf-8") as f:
            f.write(
                f"with open({aam_count_file!r}, 'a', encoding='utf-8') as f: f.write('1\\n')\n"
            )
        cfg = gen_mod.load_yaml(self.cfg_path)
        cfg["aam"] = {"enabled": True}
        cfg["email"] = {"enabled": True}
        proc = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            cfg=cfg,
            test_mode=True,
            sync_mail=True,
            aam_path=fake_aam,
            min_votes=1,
            expiry_grace_minutes=30,
        )
        try:
            t0 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
            proc.process_line("[162.425] EAS: ZCZC-WXR-TOR-036043+0015-3421800-KALY/NWS-", now=t0)
            proc.process_line("[162.425] EAS: ZCZC-WXR-SVR-036043+0030-3421800-KALY/NWS-", now=t0)
            # Clear count from start events
            if os.path.exists(aam_count_file):
                os.remove(aam_count_file)
            # 3 hours later: both expired >30 min ago -> 0 expiry notices sent, 1 AAM rebuild
            sent = proc.check_expiries(now=t0 + timedelta(hours=3))
            self.assertEqual(sent, 0)
            with open(aam_count_file, encoding="utf-8") as f:
                self.assertEqual(len(f.read().splitlines()), 1)
        finally:
            proc.close()

    def test_reader_loop_exception_recovery_and_restart(self):
        # Issue #1: exception on line 1 must not prevent processing line 2
        processed = []

        class FlakyProcessor:
            def process_line(self, line, default_freq=""):
                processed.append(line)
                if len(processed) == 1:
                    raise sqlite3.OperationalError("database is locked")

        class FakeProc:
            def __init__(self, lines):
                self.stdout = io.StringIO("\n".join(lines) + "\n")

        stop_ev = threading.Event()
        dec = bridge_mod.ChannelDecoder(
            freq="162.425",
            host="127.0.0.1",
            port=0,
            in_rate=16000,
            in_format="f32le",
            processor=FlakyProcessor(),
            log_path=os.path.join(self.tmp, "same.log"),
            log_lock=threading.Lock(),
            stop_event=stop_ev,
        )
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            dec._reader_loop(
                FakeProc(
                    [
                        "EAS: ZCZC-WXR-RWT-036043+0015-3421800-KALY/NWS-",
                        "EAS: ZCZC-WXR-SVR-036043+0030-3421805-KALY/NWS-",
                    ]
                )
            )
        self.assertEqual(len(processed), 2)
        self.assertIn("database is locked", stderr_buf.getvalue())

        # Issue #1 acceptance: if reader thread dies, ChannelDecoder.run() restarts the pipeline
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        stop_ev2 = threading.Event()
        spawn_count = [0]

        class DummyProc:
            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.StringIO("")
            def poll(self):
                return None
            def terminate(self):
                pass
            def wait(self, timeout=None):
                return 0
            def kill(self):
                pass

        dec2 = bridge_mod.ChannelDecoder(
            freq="162.425",
            host="127.0.0.1",
            port=free_port,
            in_rate=16000,
            in_format="f32le",
            processor=FlakyProcessor(),
            log_path=os.path.join(self.tmp, "same2.log"),
            log_lock=threading.Lock(),
            stop_event=stop_ev2,
        )

        def fake_spawn():
            spawn_count[0] += 1
            dec2._sox = DummyProc()
            dec2._mm = DummyProc()
            if spawn_count[0] >= 2:
                stop_ev2.set()

        dec2._spawn_pipeline = fake_spawn
        # Reader returns immediately (empty stdout) -> run() must detect dead reader and respawn
        orig_wait = stop_ev2.wait
        def fast_wait(timeout=None):
            return orig_wait(min(timeout or 0.05, 0.05))
        stop_ev2.wait = fast_wait

        t = threading.Thread(target=dec2.run, daemon=True)
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(spawn_count[0], 2)

    def test_year_boundary_and_rollover_dedup(self):
        # Alert issued Dec 31 23:55 UTC, received Jan 1 00:02 UTC -> must resolve to previous year
        jan1 = datetime(2027, 1, 1, 0, 2, tzinfo=timezone.utc)
        a_dec31 = samed_mod.parse_header(
            "EAS: ZCZC-WXR-WSW-036043+0200-3652355-KALY/NWS-", now=jan1
        )
        self.assertEqual(a_dec31["issue_year"], 2026)

        # Same jday/hhmm one year later must NOT be dropped as a duplicate
        db_path = os.path.join(self.tmp, "alerts.db")
        proc = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=True,
            min_votes=1,
        )
        try:
            t2026 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
            t2027 = datetime(2027, 12, 8, 18, 1, tzinfo=timezone.utc)
            line = "[162.425] EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-"
            self.assertEqual(proc.process_line(line, now=t2026), "notified")
            self.assertEqual(proc.process_line(line, now=t2026), "duplicate")
            self.assertEqual(proc.process_line(line, now=t2027), "notified")

            # Expiry check: 45 minutes later (15 min past expiry, within 30 min grace) fires once
            self.assertEqual(proc.check_expiries(now=t2026 + timedelta(minutes=45)), 1)
            self.assertEqual(proc.check_expiries(now=t2026 + timedelta(minutes=46)), 0)
        finally:
            proc.close()

    def test_per_frequency_alerts_and_legacy_db_migration(self):
        # Create a legacy alerts.db with old UNIQUE(org, event, ...) constraint (without freq)
        db_path = os.path.join(self.tmp, "legacy-dedup.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            """CREATE TABLE alerts (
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
                   UNIQUE(org, event, areas, issue_year, issue_jday, issue_hhmm)
               )"""
        )
        t0 = datetime(2026, 12, 29, 18, 1, tzinfo=timezone.utc)
        conn.execute(
            "INSERT INTO alerts VALUES (1,?,'162.425','WXR','RWT','036043','0015',"
            "2026,363,'1800',?,?,'KALY/NWS','ZCZC-WXR-RWT-036043+0015-3631800-KALY/NWS-',1,0)",
            (t0.isoformat(), t0.isoformat(), (t0 + timedelta(minutes=15)).isoformat()),
        )
        conn.commit()
        conn.close()

        # Default (dedup_across_frequencies=False): migrates table, preserves row 1,
        # allows 162.450 to post the same SAME header, while still deduping repeat on 162.425.
        proc = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=True,
            min_votes=1,
        )
        try:
            same_hdr = "EAS: ZCZC-WXR-RWT-036043+0015-3631800-KALY/NWS-"
            self.assertEqual(proc.process_line(f"[162.425] {same_hdr}", now=t0), "duplicate")
            self.assertEqual(proc.process_line(f"[162.450] {same_hdr}", now=t0), "notified")
            self.assertEqual(proc.process_line(f"[162.450] {same_hdr}", now=t0), "duplicate")
            count = proc.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
            self.assertEqual(count, 2)
        finally:
            proc.close()

        # Opt-in dedup_across_frequencies=True still suppresses a 3rd frequency
        proc_dedup = samed_mod.SameProcessor(
            db_path=db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            test_mode=True,
            min_votes=1,
            dedup_across_frequencies=True,
        )
        try:
            self.assertEqual(
                proc_dedup.process_line(f"[162.550] {same_hdr}", now=t0), "duplicate"
            )
        finally:
            proc_dedup.close()

    def test_sample_file_end_to_end_cli(self):
        db_path = os.path.join(self.tmp, "cli.db")
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT, "samed", "nwr-samed.py"),
                os.path.join(ROOT, "samed", "sample-same.txt"),
                "--config",
                self.cfg_path,
                "--db",
                db_path,
                "--test",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        out = res.stdout
        # Default min_votes=1 (multimon-ng -q already votes 2-of-3 internally):
        # 3 bursts of 3 copies each -> 1 processed + 2 dup per burst = 6 dups total
        self.assertEqual(out.count("dup (2nd/3rd copy):"), 6)
        self.assertIn("Subject: [NWR] Required Weekly Test — Herkimer County, NY (036043)", out)
        self.assertIn("Subject: [NWR] Severe Thunderstorm Warning — N Herkimer County, NY (236043)", out)
        self.assertIn("Listen live on MeshPhone: dial 555-4902 (4902 locally)", out)
        self.assertNotIn("see nwr.yaml", out)
        self.assertIn("-> outside filter, logged only", out)
        self.assertNotIn("Flash Flood Warning", out)

    def test_mailer_tls_verification_default(self):
        # Issue #4: default TLS context must verify hostnames and certificates
        old = os.environ.pop("SMTP_TLS_VERIFY", None)
        try:
            ctx = mailer_mod.build_ssl_context()
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

            os.environ["SMTP_TLS_VERIFY"] = "0"
            ctx_off = mailer_mod.build_ssl_context()
            self.assertFalse(ctx_off.check_hostname)
            self.assertEqual(ctx_off.verify_mode, ssl.CERT_NONE)
        finally:
            os.environ.pop("SMTP_TLS_VERIFY", None)
            if old is not None:
                os.environ["SMTP_TLS_VERIFY"] = old

    def test_mailer_local_mock_smtp(self):
        received = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def smtp_server():
            conn, _ = srv.accept()
            with conn:
                conn.sendall(b"220 localhost ESMTP mock\r\n")
                data_mode = False
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    if not data_mode:
                        while b"\r\n" in buf:
                            line, buf = buf.split(b"\r\n", 1)
                            cmd = line.decode("ascii", "ignore").upper()
                            if cmd.startswith(("EHLO", "HELO")):
                                conn.sendall(b"250 localhost\r\n")
                            elif cmd.startswith(("MAIL FROM", "RCPT TO")):
                                conn.sendall(b"250 OK\r\n")
                            elif cmd == "DATA":
                                conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                                data_mode = True
                                break
                            elif cmd == "QUIT":
                                conn.sendall(b"221 Bye\r\n")
                                return
                    if data_mode and b"\r\n.\r\n" in buf:
                        body, buf = buf.split(b"\r\n.\r\n", 1)
                        received.append(body.decode("utf-8", "replace"))
                        conn.sendall(b"250 Queued\r\n")
                        data_mode = False

        t = threading.Thread(target=smtp_server, daemon=True)
        t.start()

        env_path = os.path.join(self.tmp, ".env")
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(
                f"SMTP_HOST=127.0.0.1\n"
                f"SMTP_PORT={port}\n"
                f"SMTP_SSL=0\n"
                f"SMTP_STARTTLS=0\n"
                f"SMTP_USER=\n"
                f"SMTP_PASS=\n"
                f"SMTP_FROM='nwr@local.mesh'\n"
                f'ALERT_TO="alerts@local.mesh"\n'
            )

        # Standalone nwr-mailer.py resolves extension from nwr.yaml without --extension
        # Always use RWT (Required Weekly Test) and a scrubbed env so tests never touch live creds.
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT, "alertd", "nwr-mailer.py"),
                "--kind",
                "end",
                "--event",
                "RWT",
                "--areas",
                "036043",
                "--station",
                "KALY/NWS",
                "--freq",
                "162.425",
                "--raw",
                "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-",
                "--config",
                self.cfg_path,
                "--env",
                env_path,
            ],
            env=clean_test_env(),
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        t.join(timeout=3)
        srv.close()

        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(received), 1)
        self.assertIn("[NWR EXPIRED] Required Weekly Test", received[0])
        self.assertIn("036043 Herkimer County, NY", received[0])
        self.assertIn("has EXPIRED", received[0])
        self.assertIn("Listen live on MeshPhone: dial 555-4902 (4902 locally)", received[0])
        self.assertIn("NOTICE: Store-and-forward delivery may be delayed", received[0])
        self.assertIn("NWR-Hub (github.com/gm1ymi/NWR-Hub)", received[0])
        self.assertIn("Host: N0CALL", received[0])
        self.assertIn("n0call@example.com", received[0])


class TestPacketBBS(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nwr-bbs-")
        self.cfg_path = os.path.join(self.tmp, "nwr.yaml")
        make_test_yaml(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_recipient_and_ascii_formatting(self):
        cfg = gen_mod.load_yaml(self.cfg_path)
        self.assertEqual(fmt_mod.resolve_bbs_recipient("162.425", "KALY/NWS", cfg), "WXM45")
        self.assertEqual(fmt_mod.resolve_bbs_recipient("162.450", "KBGM/NWS", cfg), "WWH35")
        # Unmapped channel falls back to sanitized SAME WFO prefix
        self.assertEqual(fmt_mod.resolve_bbs_recipient("162.400", "KALY/NWS", cfg), "KALY")
        self.assertEqual(fmt_mod.resolve_bbs_recipient("", "", cfg), "NWR")

        subj, body = fmt_mod.build_alert_message(
            kind="start",
            event="SVR",
            areas="236043",
            station="KALY/NWS",
            raw="ZCZC-WXR-SVR-236043+0045-3421915-KALY/NWS-",
            freq="162.425",
            extension="3153572 (local 3572)",
            ascii_mode=True,
            max_subject=60,
            wrap_width=78,
        )
        # Pure 7-bit ASCII, <= 60 chars subject, <= 78 chars per body line
        subj.encode("ascii")
        body.encode("ascii")
        self.assertLessEqual(len(subj), 60)
        self.assertNotIn("\u2014", subj)
        for line in body.splitlines():
            self.assertLessEqual(len(line), 78)

        # Extension resolution: channel -> IVR fallback -> omitted when unconfigured
        self.assertEqual(fmt_mod.resolve_extension("162.425", cfg), "555-4902 (4902 locally)")
        self.assertEqual(fmt_mod.resolve_extension("", cfg), "555-4900 (NWR channel menu)")
        self.assertEqual(fmt_mod.resolve_extension("162.425", {"office_code": "XXX", "extensions": {"162.425": "XXXX"}}), "")

        _, body_no_ext = fmt_mod.build_alert_message(
            kind="start",
            event="RWT",
            areas="036043",
            station="KALY/NWS",
            raw="ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-",
            extension="",
            ascii_mode=True,
        )
        self.assertNotIn("nwr.yaml", body_no_ext)
        self.assertNotIn("MeshPhone", body_no_ext)

        # Multi-county prose format, explicit IANA timezone, nationwide offline FIPS lookup, & duration
        multi_subj, multi_body = fmt_mod.build_alert_message(
            kind="start",
            org="WXR",
            event="EWW",
            areas="036025,036065,036017,022001,006037",
            station="KALY/NWS",
            raw="ZCZC-WXR-EWW-036025-036065-036017-022001-006037+0015-3431703-KALY/NWS-",
            freq="162.425",
            extension="315-3572 (3572 locally)",
            purge="0015",
            tz_name="America/Chicago",
            ascii_mode=True,
            max_subject=60,
            wrap_width=78,
        )
        self.assertEqual(multi_subj, "[NWR] Extreme Wind Warning - 5 areas (162.425 MHz)")
        flat_multi = " ".join(multi_body.split())
        self.assertIn("The National Weather Service has issued an Extreme Wind Warning at", flat_multi)
        self.assertIn("11:03 CST on", flat_multi)
        self.assertIn(
            "036025 Delaware County, NY\n036065 Oneida County, NY\n"
            "036017 Chenango County, NY\n022001 Acadia Parish, LA\n"
            "006037 Los Angeles County, CA",
            multi_body,
        )
        self.assertIn("This weather alert is in effect for the next 15 minutes", multi_body)
        self.assertIn("(expires at 11:18 CST).", multi_body)
        # Issue #16: natural duration formatting & expanded SAME codes
        self.assertEqual(fmt_mod.format_purge_duration("0130"), "1 hour 30 minutes")
        self.assertEqual(fmt_mod.format_purge_duration("0200"), "2 hours")
        self.assertIn("TOE", fmt_mod.EVENT_NAMES)
        self.assertIn("SSW", fmt_mod.EVENT_NAMES)
        self.assertIn("SSA", fmt_mod.EVENT_NAMES)

        # Verify nwr.yaml county_names overrides still take precedence over bundled table
        ov_cfg = os.path.join(self.tmp, "override.yaml")
        with open(ov_cfg, "w", encoding="utf-8") as f:
            f.write('county_names:\n  "36043": "Herkimer Custom"\n')
        ov_names = fmt_mod.load_county_names(ov_cfg)
        self.assertEqual(ov_names["36043"], "Herkimer Custom")
        self.assertEqual(ov_names["36025"], "Delaware County, NY")

        # /EX escaping in body lines
        escaped = bbs_mod.escape_body_lines("hello\n/EX\n/ex sneaky\nnormal\n")
        self.assertEqual(escaped, ["hello", " /EX", " /ex sneaky", "normal"])

    def _run_mock_bbs(self, mode):
        transcript = []
        iac_replies = bytearray()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def read_line(conn, rem):
            while b"\n" not in rem:
                chunk = conn.recv(4096)
                if not chunk:
                    return None, rem
                # Separate any Telnet IAC replies from plain ASCII lines
                i = 0
                clean = bytearray()
                while i < len(chunk):
                    if chunk[i] == 255 and i + 2 < len(chunk):
                        iac_replies.extend(chunk[i : i + 3])
                        i += 3
                    else:
                        clean.append(chunk[i])
                        i += 1
                rem += bytes(clean)
            line, rem = rem.split(b"\n", 1)
            return line.rstrip(b"\r").decode("ascii", "ignore"), rem

        def server():
            conn, _ = srv.accept()
            rem = b""
            with conn:
                if mode == "jnos":
                    # Send Telnet IAC WILL ECHO + DO SGA followed by JNOS login prompt
                    conn.sendall(bytes([255, 251, 1, 255, 253, 3]) + b"JNOS 2.0o\r\nlogin: ")
                    user, rem = read_line(conn, rem)
                    transcript.append(("user", user))
                    conn.sendall(b"Password: ")
                    pw, rem = read_line(conn, rem)
                    transcript.append(("pass", pw))
                    conn.sendall(b"Welcome to JNOS BBS\r\nArea: n0call (#1) > ")
                    cmd, rem = read_line(conn, rem)
                    transcript.append(("cmd", cmd))
                    conn.sendall(b"Subject: ")
                    subj, rem = read_line(conn, rem)
                    transcript.append(("subject", subj))
                    conn.sendall(b"Enter message.  End with /EX or ^Z in first column:\r\n")
                else:
                    conn.sendall(b"BPQ32 Telnet Server\r\nuser:")
                    user, rem = read_line(conn, rem)
                    transcript.append(("user", user))
                    conn.sendall(b"Password:")
                    pw, rem = read_line(conn, rem)
                    transcript.append(("pass", pw))
                    conn.sendall(b"Connected to N0CALL-7 Node)\r\n")
                    node_cmd, rem = read_line(conn, rem)
                    transcript.append(("node_cmd", node_cmd))
                    conn.sendall(b"[BPQ-6.0.24]\r\nde N0CALL-1>")
                    cmd, rem = read_line(conn, rem)
                    transcript.append(("cmd", cmd))
                    conn.sendall(b"Enter Title (only): ")
                    subj, rem = read_line(conn, rem)
                    transcript.append(("subject", subj))
                    conn.sendall(b"Enter Message Text (end with /ex or ctrl/z)\r\n")

                body_lines = []
                while True:
                    line, rem = read_line(conn, rem)
                    if line is None or line.upper() == "/EX":
                        break
                    body_lines.append(line)
                transcript.append(("body", "\n".join(body_lines)))
                conn.sendall(b"Message: 42 Saved\r\nArea: n0call (#1) > ")
                bye, rem = read_line(conn, rem)
                transcript.append(("bye", bye))

        t = threading.Thread(target=server, daemon=True)
        t.start()
        return srv, port, t, transcript, iac_replies

    def test_live_mock_jnos_post(self):
        srv, port, t, transcript, iac_replies = self._run_mock_bbs("jnos")
        env_path = os.path.join(self.tmp, ".env")
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("BBS_USER=N0CALL\nBBS_PASS=jnos-secret\n")
        try:
            res = subprocess.run(
                [
                    sys.executable,
                    os.path.join(ROOT, "alertd", "nwr-bbs.py"),
                    "--type",
                    "jnos",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--event",
                    "RWT",
                    "--areas",
                    "036043",
                    "--station",
                    "KALY/NWS",
                    "--freq",
                    "162.425",
                    "--raw",
                    "ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-",
                    "--config",
                    self.cfg_path,
                    "--env",
                    env_path,
                ],
                env=clean_test_env(),
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0)
        finally:
            t.join(timeout=3)
            srv.close()

        items = dict(transcript)
        self.assertEqual(items["user"], "N0CALL")
        self.assertEqual(items["pass"], "jnos-secret")
        self.assertEqual(items["cmd"], "SB WXM45@WXALRT")
        self.assertIn("Required Weekly Test", items["subject"])
        self.assertIn("The National Weather Service has issued a Required Weekly Test", items["body"])
        self.assertIn("036043 Herkimer County, NY", items["body"])
        self.assertIn("This weather alert is in effect for the next 30 minutes", items["body"])
        self.assertIn("Listen live on MeshPhone: dial 555-4902 (4902 locally)", items["body"])
        self.assertIn("NOTICE: Store-and-forward delivery may be delayed", items["body"])
        self.assertIn("NWR-Hub (github.com/gm1ymi/NWR-Hub)", items["body"])
        self.assertIn("Host: N0CALL", items["body"])
        self.assertIn("n0call@example.com", items["body"])
        self.assertEqual(items["bye"], "B")
        # Verified Telnet IAC replies (DONT 1, WONT 3) were sent back to JNOS
        self.assertEqual(bytes(iac_replies), bytes([255, 254, 1, 255, 252, 3]))

    def test_live_mock_bpq_post(self):
        srv, port, t, transcript, _ = self._run_mock_bbs("bpq")
        try:
            bbs_mod.post_bulletin(
                bbs_type="bpq",
                host="127.0.0.1",
                port=port,
                callsign="N0CALL",
                password="bpq-secret",
                to_addr="WXM45",
                at_domain="WXALRT",
                subject="[NWR] Required Weekly Test - Herkimer County, NY",
                body="Required Weekly Test (RWT)\nCounties: Herkimer County, NY (036043)\n",
                bbs_command="BBS",
                timeout=5.0,
            )
        finally:
            t.join(timeout=3)
            srv.close()

        items = dict(transcript)
        self.assertEqual(items["user"], "N0CALL")
        self.assertEqual(items["pass"], "bpq-secret")
        self.assertEqual(items["node_cmd"], "BBS")
        self.assertEqual(items["cmd"], "SB WXM45@WXALRT")
        self.assertEqual(items["bye"], "B")

    def test_samed_dispatches_email_and_bbs_with_defaults(self):
        with open(self.cfg_path, "a", encoding="utf-8") as f:
            f.write(
                "\nemail:\n  enabled: true\n"
                "bbs:\n  enabled: true\n  type: jnos\n  host: 127.0.0.1\n  port: 23\n"
                "  callsign: N0CALL\n  at_domain: WXALRT\n  exclude_events: []\n  post_on_expiry: true\n"
            )
        db_path = os.path.join(self.tmp, "both.db")
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT, "samed", "nwr-samed.py"),
                os.path.join(ROOT, "samed", "sample-same.txt"),
                "--config",
                self.cfg_path,
                "--db",
                db_path,
                "--test",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        # Both email and JNOS SB WXM45@WXALRT fire for RWT (not excluded by default) and SVR
        self.assertIn("-> would mail:", res.stdout)
        self.assertIn("-> would post BBS:", res.stdout)
        self.assertEqual(res.stdout.count("SB WXM45@WXALRT"), 2)


class TestAREDNAAM(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nwr-aam-")
        self.cfg_path = os.path.join(self.tmp, "nwr.yaml")
        self.aam_dir = os.path.join(self.tmp, "aam")
        self.db_path = os.path.join(self.tmp, "alerts.db")
        make_test_yaml(self.cfg_path)
        with open(self.cfg_path, "a", encoding="utf-8") as f:
            f.write(
                f"\nemail:\n  enabled: false\n"
                f"aam:\n  enabled: true\n  output_dir: \"{self.aam_dir}\"\n"
                f"  group_file: \"wx.txt\"\n  per_county_files: false\n"
                f"  http_host: \"127.0.0.1\"\n  http_port: 0\n"
            )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_aam_lifecycle_and_http_server(self):
        cfg = gen_mod.load_yaml(self.cfg_path)
        t0 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
        proc = samed_mod.SameProcessor(
            db_path=self.db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            cfg=cfg,
            test_mode=False,
            sync_mail=True,
            min_votes=1,
        )
        try:
            # Post two overlapping test alerts (+0030 RWT and +0100 DMO Practice/Demo)
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-", now=t0
            )
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-DMO-236043+0100-3421800-KALY/NWS-", now=t0
            )

            wx_path = os.path.join(self.aam_dir, "wx.txt")
            self.assertTrue(os.path.exists(wx_path))
            with open(wx_path, encoding="ascii") as f:
                content = f.read()
            self.assertIn("[NWR] REQUIRED WEEKLY TEST - Herkimer County, NY", content)
            self.assertIn("[NWR] PRACTICE/DEMO WARNING - N Herkimer County, NY", content)
            self.assertIn("Dial MeshPhone 555-4902", content)

            # Serve via built-in HTTP server and verify GET + security headers/timeout (Issue #9)
            srv = aam_httpd_mod.create_server("127.0.0.1", 0, self.aam_dir)
            self.assertEqual(srv.RequestHandlerClass.timeout, 10.0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/aam/wx.txt", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertIn("charset=us-ascii", resp.headers.get("Content-Type", ""))
                    body = resp.read().decode("ascii")
                    self.assertIn("REQUIRED WEEKLY TEST", body)
                    self.assertIn("PRACTICE/DEMO WARNING", body)

                # Directory listing & traversal must return 404
                for bad_path in ("/aam/", "/aam/../nwr.yaml", "/nwr.yaml", "/etc/passwd"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{bad_path}", timeout=5)
                    self.assertEqual(ctx.exception.code, 404)
                    ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

            # Issue #10: DB read error must NOT wipe live wx.txt banner
            bad_db = os.path.join(self.tmp, "corrupt.db")
            with open(bad_db, "wb") as f:
                f.write(b"not a valid sqlite database")
            res = subprocess.run(
                [
                    sys.executable,
                    os.path.join(ROOT, "alertd", "nwr-aam.py"),
                    "--config",
                    self.cfg_path,
                    "--db",
                    bad_db,
                    "--out-dir",
                    self.aam_dir,
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            with open(wx_path, encoding="ascii") as f:
                self.assertIn("REQUIRED WEEKLY TEST", f.read())

            # After 40 minutes: RWT (+0030) expires, DMO (+0100) stays active
            proc.check_expiries(now=t0 + timedelta(minutes=40))
            with open(wx_path, encoding="ascii") as f:
                mid = f.read()
            self.assertNotIn("REQUIRED WEEKLY TEST", mid)
            self.assertIn("PRACTICE/DEMO WARNING", mid)

            # After 70 minutes: both expired -> wx.txt cleared to 0 bytes
            proc.check_expiries(now=t0 + timedelta(minutes=70))
            with open(wx_path, encoding="ascii") as f:
                cleared = f.read()
            self.assertEqual(cleared, "")
        finally:
            proc.close()

    def test_aam_per_county_files_when_enabled(self):
        with open(self.cfg_path, encoding="utf-8") as f:
            text = f.read().replace("per_county_files: false", "per_county_files: true")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(text)
        cfg = gen_mod.load_yaml(self.cfg_path)
        t0 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
        proc = samed_mod.SameProcessor(
            db_path=self.db_path,
            counties=["036043"],
            config_path=self.cfg_path,
            cfg=cfg,
            test_mode=False,
            sync_mail=True,
            min_votes=1,
        )
        try:
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-RWT-236043+0030-3421800-KALY/NWS-", now=t0
            )
            county_file = os.path.join(self.aam_dir, "036043.txt")
            self.assertTrue(os.path.exists(county_file))
            with open(county_file, encoding="ascii") as f:
                self.assertIn("REQUIRED WEEKLY TEST", f.read())

            # Clear on expiry
            aam_mod.update_aam_files(
                cfg=cfg,
                db_path=self.db_path,
                config_path=self.cfg_path,
                now_utc=t0 + timedelta(minutes=45),
            )
            with open(county_file, encoding="ascii") as f:
                self.assertEqual(f.read(), "")
        finally:
            proc.close()


class TestShellScripts(unittest.TestCase):
    def test_bash_syntax(self):
        scripts = [
            os.path.join(ROOT, "install.sh"),
            os.path.join(ROOT, "build-asterisk.sh"),
            os.path.join(ROOT, "capture", "nwr-one-channel.sh"),
            os.path.join(ROOT, "capture", "build-rtl-airband.sh"),
        ]
        for script in scripts:
            res = subprocess.run(["bash", "-n", script], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"bash -n failed for {script}: {res.stderr}")

    def test_systemd_hardening_directives(self):
        def slurp(*parts):
            with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
                return f.read()

        airband = slurp("systemd", "nwr-airband.service")
        samed = slurp("systemd", "nwr-samed.service")
        onech = slurp("systemd", "nwr-one-channel@.service")
        aam_svc = slurp("systemd", "nwr-aam.service")
        ast_build = slurp("build-asterisk.sh")

        for text in (airband, samed, onech, aam_svc, ast_build):
            self.assertIn("NoNewPrivileges=yes", text)
            self.assertIn("ProtectSystem=strict", text)
            self.assertIn("ProtectHome=yes", text)
            self.assertIn("PrivateTmp=yes", text)
            self.assertIn("CapabilityBoundingSet=", text)

        # SDR capture units must keep /dev/bus/usb access & conflict with each other (#16)
        self.assertNotIn("PrivateDevices=yes", airband)
        self.assertNotIn("PrivateDevices=yes", onech)
        self.assertIn("Conflicts=nwr-one-channel@.service", airband)
        self.assertIn("Conflicts=nwr-airband.service", onech)
        self.assertIn("PrivateDevices=yes", samed)
        self.assertIn("After=network.target time-sync.target", samed)
        self.assertIn("ReadWritePaths=/var/lib/nwr", samed)
        self.assertIn("PrivateDevices=yes", aam_svc)
        self.assertIn("DynamicUser=yes", aam_svc)
        self.assertIn("TasksMax=", aam_svc)
        self.assertIn("LimitNOFILE=", aam_svc)
        self.assertIn("PrivateDevices=yes", ast_build)
        self.assertIn("ReadWritePaths=/var/lib/asterisk /var/log/asterisk /var/spool/asterisk", ast_build)

        # Issues #6 & #7: least-privilege install & pinned/verified build scripts
        install_sh = slurp("install.sh")
        airband_build = slurp("capture", "build-rtl-airband.sh")
        self.assertIn("chown -R root:root /opt/nwr", install_sh)
        self.assertIn('MODE="0660"', install_sh)
        self.assertNotIn('MODE="0666"', install_sh)
        self.assertNotIn("dialout", install_sh)
        self.assertIn("sha256sum -c -", ast_build)
        self.assertIn("mktemp -d", ast_build)
        self.assertNotIn("install_prereq install || true", ast_build)
        self.assertIn("mktemp -d", airband_build)
        self.assertIn("RTLSDR_AIRBAND_COMMIT", airband_build)


if __name__ == "__main__":
    unittest.main(verbosity=2)
