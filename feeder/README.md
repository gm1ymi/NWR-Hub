# Feeder — How Audio Gets from RTLSDR-Airband into Asterisk

Each NWR channel streams uncompressed 16 kHz mono 32-bit float (`f32le`) audio
over localhost UDP (`127.0.0.1:16400..16406`) directly from `rtl_airband` (or
from `capture/nwr-one-channel.sh` during single-channel MVP bench testing).

## Asterisk `MusicOnHold` (`mode=custom`, `format=slin`)

Instead of EAGI (whose fd 3 in Asterisk is read-only and cannot inject audio)
or managing seven persistent ConfBridge Local channels, this kit uses
Asterisk's built-in `res_musiconhold` streaming architecture:

```ini
[general]
cachertclasses=yes

[nwr-162.425]
mode=custom
format=slin
application=/opt/nwr/feeder/nwr-moh.py --config /opt/nwr/nwr.yaml 162.425
```

Why this is cleaner and more reliable:
- **Single shared stream:** With `cachertclasses=yes`, Asterisk spawns **one**
  `nwr-moh.py` process per channel and fans that live audio out to any number
  of simultaneous callers.
- **Listen-only by design:** Callers cannot unmute, talk over the broadcast,
  or trigger ConfBridge DTMF menus.
- **Decoupled lifecycle:** Because audio arrives over UDP and `nwr-moh.py`
  emits paced 20 ms silence frames if UDP pauses, restarting `rtl_airband`
  never drops active calls, and restarting Asterisk never interrupts SDR
  capture or SAME alert decoding.

## Bench-Testing Without Asterisk

Listen to channel `162.425` directly on your speakers:

```bash
python3 /opt/nwr/feeder/nwr-moh.py --config /opt/nwr/nwr.yaml 162.425 \
  | aplay -f S16_LE -r 8000 -c 1
```
