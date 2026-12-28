# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless mode: service + HTTP API + rigctld, no Qt (works without a desktop).

    python -m sdrclient --headless [options]

Stops cleanly on Ctrl+C / SIGTERM, closing any WAV recording properly.
"""

import argparse
import logging
import os
import signal
import threading

from .api import DEFAULT_PORT, ApiServer
from .rigctld import RigctldServer
from .service import SdrService, default_record_dir
from .state import MODES, VALID_SOURCES

log = logging.getLogger(__name__)


def build_parser():
    ap = argparse.ArgumentParser(prog="sdrclient --headless",
                                 description="Run SDR Desktop Client without a window")
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--debug", action="store_true")
    g = ap.add_argument_group("API")
    g.add_argument("--api-host", default="127.0.0.1")
    g.add_argument("--api-port", type=int, default=DEFAULT_PORT)
    g.add_argument("--api-token", default=os.environ.get("SDRCLIENT_API_TOKEN"),
                   help="require this token (default: $SDRCLIENT_API_TOKEN)")
    g = ap.add_argument_group("rigctld")
    g.add_argument("--rigctl-host", default="127.0.0.1")
    g.add_argument("--rigctl-port", type=int, default=4532)
    g.add_argument("--no-rigctl", action="store_true")
    g = ap.add_argument_group("audio output and recording")
    g.add_argument("--audio-device", help="play monitor audio to the output device whose name contains this text")
    g.add_argument("--record-dir", default=default_record_dir())
    g = ap.add_argument_group("startup input source (optional)")
    g.add_argument("--source", choices=VALID_SOURCES,
                   help="input backend to start: 'audio', 'soapysdr', or 'sim'")
    g.add_argument("--device", default="",
                   help="audio input device name/key, or SoapySDR args (e.g. 'driver=rtlsdr')")
    g.add_argument("--sample-rate", type=int, default=0,
                   help="sample rate in Hz (0 = backend default)")
    g.add_argument("--gain", type=float, default=None,
                   help="SDR gain in dB (omitting enables AGC)")
    g.add_argument("--no-agc", action="store_true", help="disable SDR hardware AGC")
    g.add_argument("--antenna", default="", help="SDR antenna port name")
    g.add_argument("--ppm", type=float, default=0.0, help="SDR frequency correction in ppm")
    g.add_argument("--direct-sampling", type=int, choices=(0, 1, 2), default=0,
                   help="RTL-SDR direct sampling mode (0=off, 1=I, 2=Q for HF)")
    g.add_argument("--audio-channel", choices=("mix", "left", "right"), default="mix",
                   help="channel selection for stereo audio inputs")
    g.add_argument("--freq-khz", type=float)
    g.add_argument("--mode", type=str.upper, choices=MODES)
    return ap


def _pick_device(text):
    from .sinks import list_output_devices
    devs = list_output_devices()
    for key, label in devs:
        if text.lower() in label.lower():
            return key
    raise SystemExit("no output device matches %r; available:\n  %s"
                     % (text, "\n  ".join(lbl for _, lbl in devs) or "(none)"))


def run(argv):
    a = build_parser().parse_args(argv)
    logging.getLogger().setLevel(logging.DEBUG if a.debug else logging.INFO)
    svc = SdrService(record_dir=a.record_dir)
    api = ApiServer(svc, a.api_host, a.api_port, a.api_token)
    rig = None if a.no_rigctl else RigctldServer(svc.radio, a.rigctl_host, a.rigctl_port, service=svc)
    done = threading.Event()

    def _stop(signum, frame):
        log.info("signal %d: shutting down", signum)
        done.set()

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is None:
            continue
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass
    try:
        api.start()
        if rig is not None:
            rig.start()
        if a.audio_device:
            svc.radio.set_audio_device(_pick_device(a.audio_device))
        if a.mode or a.freq_khz:
            svc.tune(a.freq_khz * 1000 if a.freq_khz else None, a.mode, source="startup")
        if a.source:
            agc = (not a.no_agc) and (a.gain is None)
            svc.connect(
                a.source, device=a.device, sample_rate=a.sample_rate, gain=a.gain, agc=agc,
                antenna=a.antenna, ppm=a.ppm, direct_sampling=a.direct_sampling,
                audio_channel=a.audio_channel,
            )
        log.info("headless: API %s%s; Ctrl+C to quit", api.url,
                 "" if rig is None else ", rigctld %s:%d" % (rig.host, rig.port))
        while not done.wait(0.5):
            pass
    finally:
        api.stop()
        if rig is not None:
            rig.stop()
        svc.shutdown()
    return 0
