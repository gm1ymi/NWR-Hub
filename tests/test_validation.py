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
import subprocess
import sys
import tempfile
import threading
import time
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


gen_mod = load_module("generate_config", "generate-config.py")
moh_mod = load_module("nwr_moh", os.path.join("feeder", "nwr-moh.py"))
ivr_mod = load_module("build_ivr_prompt", os.path.join("feeder", "build-ivr-prompt.py"))
samed_mod = load_module("nwr_samed", os.path.join("samed", "nwr-samed.py"))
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


class TestConfigGenerator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nwr-gen-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_separate_generation(self):
        cfg_path = os.path.join(self.tmp, "nwr.yaml")
        out_dir = os.path.join(self.tmp, "out")
        make_test_yaml(cfg_path, deployment="separate", ivr_extension="4900")
        gen_mod.generate(cfg_path, out_dir)

        with open(os.path.join(out_dir, "rtl_airband.conf"), encoding="utf-8") as f:
            airband = f.read()
        self.assertIn('mode = "multichannel";', airband)
        self.assertIn("centerfreq = 162.4875;", airband)
        self.assertIn("sample_rate = 2.56;", airband)
        self.assertIn("squelch_threshold = -120;", airband)
        self.assertEqual(airband.count('modulation = "nfm";'), 7)
        self.assertEqual(airband.count('type = "udp_stream";'), 14)
        for port in list(range(16400, 16407)) + list(range(17400, 17407)):
            self.assertIn(f"dest_port = {port};", airband)

        with open(os.path.join(out_dir, "musiconhold_nwr.conf"), encoding="utf-8") as f:
            moh = f.read()
        self.assertIn("cachertclasses=yes", moh)
        self.assertEqual(moh.count("mode=custom"), 7)
        self.assertEqual(moh.count("format=slin"), 7)
        self.assertIn("application=/opt/nwr/feeder/nwr-moh.py --config /opt/nwr/nwr.yaml 162.425", moh)

        with open(os.path.join(out_dir, "extensions_nwr_hub.conf"), encoding="utf-8") as f:
            ext_hub = f.read()
        self.assertIn("exten => 5554902,1,NoOp(NWR 162.425 MHz via MeshPhone)", ext_hub)
        self.assertIn("exten => 5554902,n,Set(CONNECTEDLINE(name,i)=WXM45 162.425)", ext_hub)
        self.assertIn("exten => 5554901,n,Set(CONNECTEDLINE(name,i)=NWR 162.400)", ext_hub)
        self.assertIn("exten => 5554902,n,MusicOnHold(nwr-162.425)", ext_hub)
        self.assertIn("exten => 4902,1,Goto(nwr,5554902,1)", ext_hub)
        self.assertNotIn("exten => _555", ext_hub)
        self.assertNotIn("ConfBridge", ext_hub)
        self.assertNotIn("type=user", ext_hub)
        self.assertIn("[nwr-ivr]", ext_hub)
        self.assertIn("Set(CONNECTEDLINE(name,i)=NWR Menu)", ext_hub)
        self.assertIn("Background(/var/lib/nwr/sounds/nwr-ivr)", ext_hub)
        self.assertIn("exten => 4900,1,Goto(nwr,5554900,1)", ext_hub)
        self.assertIn("exten => 2,1,Goto(nwr,5554902,1)", ext_hub)
        self.assertIn("exten => 0,1,Goto(s,1)", ext_hub)

        with open(os.path.join(out_dir, "pbx_nwr_snippets.conf"), encoding="utf-8") as f:
            pbx_snip = f.read()
        self.assertIn("[from-internal-custom]", pbx_snip)
        self.assertIn("exten => 4902,1,Set(CONNECTEDLINE(name,i)=WXM45 162.425)", pbx_snip)
        self.assertIn("exten => 4902,n,Set(CONNECTEDLINE(pres)=allowed)", pbx_snip)
        self.assertIn("exten => 4902,n,Dial(IAX2/nwr-hub/555${EXTEN},,I)", pbx_snip)
        self.assertIn("exten => 4900,1,Set(CONNECTEDLINE(name,i)=NWR Menu)", pbx_snip)
        self.assertIn("exten => 4900,n,Dial(IAX2/nwr-hub/555${EXTEN})", pbx_snip)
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

    def test_colocated_generation(self):
        cfg_path = os.path.join(self.tmp, "nwr.yaml")
        out_dir = os.path.join(self.tmp, "out")
        make_test_yaml(cfg_path, deployment="colocated", ivr_extension="4900")
        gen_mod.generate(cfg_path, out_dir)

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

        # 7.5 kHz tone (stopband, near Nyquist of 16 kHz) -> strongly attenuated
        tone_7k5 = array.array("f", [0.5 * math.sin(2 * math.pi * 7500 * i / 16000) for i in range(n)])
        conv_sb = moh_mod.AudioConverter(in_rate=16000, in_format="f32le")
        sb_s16 = array.array("h")
        sb_s16.frombytes(conv_sb.process(tone_7k5.tobytes()))
        rms_7k5 = math.sqrt(sum(x * x for x in sb_s16[20:]) / (len(sb_s16) - 20))
        self.assertLess(rms_7k5, rms_1k * 0.05)  # >26 dB rejection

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

    def test_clamping(self):
        conv = moh_mod.AudioConverter(in_rate=8000, in_format="f32le")
        raw = array.array("f", [-5.0, -1.0, 0.0, 1.0, 5.0]).tobytes()
        out = array.array("h")
        out.frombytes(conv.process(raw))
        self.assertEqual(list(out), [-32767, -32767, 0, 32767, 32767])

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
            ['\u00a0"036043"', "\u201c025003\u201d", 15395, "03604"],
            err_stream=err,
        )
        self.assertEqual(cleaned, ["036043", "025003", "15395", "03604"])
        warn_text = err.getvalue()
        self.assertIn("sanitized to '036043'", warn_text)
        self.assertIn("sanitized to '025003'", warn_text)
        self.assertIn("octal 15395", warn_text)
        self.assertIn('"036043"', warn_text)
        self.assertIn("invalid counties FIPS entry '03604'", warn_text)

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
            )
        try:
            self.assertIn("sanitized to '036043'", stderr_buf.getvalue())
            self.assertIn("sanitized to 'RWT'", stderr_buf.getvalue())
            now = datetime(2026, 12, 14, 1, 7, tzinfo=timezone.utc)
            line = "[162.425] EAS: ZCZC-WXR-RWT-036043+0015-3480107-KALY/NWS-"
            self.assertEqual(proc.process_line(line, now=now), "notified")
        finally:
            proc.close()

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
        )
        try:
            t2026 = datetime(2026, 12, 8, 18, 1, tzinfo=timezone.utc)
            t2027 = datetime(2027, 12, 8, 18, 1, tzinfo=timezone.utc)
            line = "[162.425] EAS: ZCZC-WXR-RWT-036043+0030-3421800-KALY/NWS-"
            self.assertEqual(proc.process_line(line, now=t2026), "notified")
            self.assertEqual(proc.process_line(line, now=t2026), "duplicate")
            self.assertEqual(proc.process_line(line, now=t2027), "notified")

            # Expiry check: 45 minutes later should fire expiry once, then 0 on repeat
            self.assertEqual(proc.check_expiries(now=t2026 + timedelta(minutes=45)), 1)
            self.assertEqual(proc.check_expiries(now=t2026 + timedelta(minutes=46)), 0)
        finally:
            proc.close()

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
        # RWT (036043) -> 1 notified + 2 dup; SVR (236043 sub-county) -> notified; FFW (036077) -> logged only
        self.assertEqual(out.count("dup (2nd/3rd copy):"), 2)
        self.assertIn("Subject: [NWR] Required Weekly Test — Herkimer County, NY (036043)", out)
        self.assertIn("Subject: [NWR] Severe Thunderstorm Warning — N Herkimer County, NY (236043)", out)
        self.assertIn("Listen live on MeshPhone: dial 555-4902 (4902 locally)", out)
        self.assertNotIn("see nwr.yaml", out)
        self.assertIn("-> outside filter, logged only", out)
        self.assertNotIn("Flash Flood Warning", out)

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
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT, "alertd", "nwr-mailer.py"),
                "--kind",
                "end",
                "--event",
                "TOR",
                "--areas",
                "036043",
                "--station",
                "KALY/NWS",
                "--freq",
                "162.425",
                "--raw",
                "ZCZC-WXR-TOR-036043+0030-3421800-KALY/NWS-",
                "--config",
                self.cfg_path,
                "--env",
                env_path,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        t.join(timeout=3)
        srv.close()

        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(received), 1)
        self.assertIn("[NWR EXPIRED] Tornado Warning", received[0])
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

        # Multi-county prose format, nationwide offline FIPS lookup, and 'an' article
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
            ascii_mode=True,
            max_subject=60,
            wrap_width=78,
        )
        self.assertEqual(multi_subj, "[NWR] Extreme Wind Warning - 5 areas (162.425 MHz)")
        flat_multi = " ".join(multi_body.split())
        self.assertIn("The National Weather Service has issued an Extreme Wind Warning at", flat_multi)
        self.assertIn("local time on", flat_multi)
        self.assertIn(
            "036025 Delaware County, NY\n036065 Oneida County, NY\n"
            "036017 Chenango County, NY\n022001 Acadia Parish, LA\n"
            "006037 Los Angeles County, CA",
            multi_body,
        )
        self.assertIn("This weather alert is in effect for the next 00:15 hours", multi_body)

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
                    "TOR",
                    "--areas",
                    "036043",
                    "--station",
                    "KALY/NWS",
                    "--freq",
                    "162.425",
                    "--raw",
                    "ZCZC-WXR-TOR-036043+0030-3421800-KALY/NWS-",
                    "--config",
                    self.cfg_path,
                    "--env",
                    env_path,
                ],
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
        self.assertIn("Tornado Warning", items["subject"])
        self.assertIn("The National Weather Service has issued a Tornado Warning", items["body"])
        self.assertIn("036043 Herkimer County, NY", items["body"])
        self.assertIn("This weather alert is in effect for the next 00:30 hours", items["body"])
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
        )
        try:
            # Post two overlapping active alerts (+0030 and +0100)
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-TOR-036043+0030-3421800-KALY/NWS-", now=t0
            )
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-FFW-236043+0100-3421800-KALY/NWS-", now=t0
            )

            wx_path = os.path.join(self.aam_dir, "wx.txt")
            self.assertTrue(os.path.exists(wx_path))
            with open(wx_path, encoding="ascii") as f:
                content = f.read()
            self.assertIn("[NWR] TORNADO WARNING - Herkimer County, NY", content)
            self.assertIn("[NWR] FLASH FLOOD WARNING - N Herkimer County, NY", content)
            self.assertIn("Dial MeshPhone 555-4902", content)

            # Serve via built-in HTTP server and verify GET + security rejections
            srv = aam_httpd_mod.create_server("127.0.0.1", 0, self.aam_dir)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/aam/wx.txt", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = resp.read().decode("ascii")
                    self.assertIn("TORNADO WARNING", body)
                    self.assertIn("FLASH FLOOD WARNING", body)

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

            # After 40 minutes: TOR (+0030) expires, FFW (+0100) stays active
            proc.check_expiries(now=t0 + timedelta(minutes=40))
            with open(wx_path, encoding="ascii") as f:
                mid = f.read()
            self.assertNotIn("TORNADO WARNING", mid)
            self.assertIn("FLASH FLOOD WARNING", mid)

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
        )
        try:
            proc.process_line(
                "[162.425] EAS: ZCZC-WXR-SVR-236043+0030-3421800-KALY/NWS-", now=t0
            )
            county_file = os.path.join(self.aam_dir, "036043.txt")
            self.assertTrue(os.path.exists(county_file))
            with open(county_file, encoding="ascii") as f:
                self.assertIn("SEVERE THUNDERSTORM WARNING", f.read())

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

        # SDR capture units must keep /dev/bus/usb access; samed, aam, & asterisk do not
        self.assertNotIn("PrivateDevices=yes", airband)
        self.assertNotIn("PrivateDevices=yes", onech)
        self.assertIn("PrivateDevices=yes", samed)
        self.assertIn("ReadWritePaths=/var/lib/nwr", samed)
        self.assertIn("PrivateDevices=yes", aam_svc)
        self.assertIn("DynamicUser=yes", aam_svc)
        self.assertIn("PrivateDevices=yes", ast_build)
        self.assertIn("ReadWritePaths=/var/lib/asterisk /var/log/asterisk /var/spool/asterisk", ast_build)


if __name__ == "__main__":
    unittest.main(verbosity=2)
