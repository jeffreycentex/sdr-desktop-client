# SPDX-License-Identifier: GPL-3.0-or-later
"""Receiver state model shared by the GUI, rigctld, HTTP API, and input backends.

Units: frequency is stored in Hz (hamlib convention).
"""

from dataclasses import dataclass, replace

# Modes exposed in the UI and API. Key = hamlib/rigctl mode name.
MODES = {
    "USB": "usb",
    "LSB": "lsb",
    "AM": "am",
    "AMN": "amn",
    "AMW": "amw",
    "FMN": "nfm",
    "WFM": "wfm",
}

# rigctl clients sometimes ask for modes we don't have; map them to the nearest.
MODE_ALIASES = {
    "PKTUSB": "USB",
    "PKTLSB": "LSB",
    "USBD": "USB",
    "LSBD": "LSB",
    "USB-D": "USB",
    "LSB-D": "LSB",
    "AMS": "AM",
    "SAM": "AM",
    "PKTAM": "AM",
    "AM-D": "AM",
    "FM": "FMN",
    "PKTFM": "FMN",
    "FM-D": "FMN",
    "WBFM": "WFM",
    "FMBC": "WFM",
}

# Default passband width (Hz) per mode, used when a client passes 0 or nothing.
DEFAULT_PASSBAND = {
    "USB": 2800,
    "LSB": 2800,
    "AM": 9800,
    "AMN": 5000,
    "AMW": 12000,
    "FMN": 12000,
    "WFM": 200000,
}

# Low edge of the SSB passband (Hz from carrier). 200 Hz keeps low FT8/JS8/MFSK
# tones while rejecting most hum/carrier leakage.
SSB_LOW_EDGE = 200

MIN_PASSBAND = 100
MAX_PASSBAND = 250000

MIN_FREQ_HZ = 1_000                 # 1 kHz
DEFAULT_MAX_FREQ_HZ = 6_000_000_000  # 6 GHz (HackRF / wideband SDR upper bound)

SOURCE_AUDIO = "audio"
SOURCE_SOAPY = "soapysdr"
SOURCE_SIM = "sim"
VALID_SOURCES = (SOURCE_AUDIO, SOURCE_SOAPY, SOURCE_SIM)


def normalize_mode(name):
    """Return a canonical UI mode name or None if unsupported."""
    if name is None:
        return None
    m = name.strip().upper()
    m = MODE_ALIASES.get(m, m)
    return m if m in MODES else None


def clamp_passband(mode, width):
    """0 or negative means 'default for this mode'."""
    if width is None or width <= 0:
        return DEFAULT_PASSBAND[mode]
    return int(max(MIN_PASSBAND, min(MAX_PASSBAND, width)))


def passband_edges(mode, width):
    """Return (low_cut, high_cut) in Hz relative to the carrier."""
    width = clamp_passband(mode, width)
    if mode == "USB":
        return SSB_LOW_EDGE, SSB_LOW_EDGE + width
    if mode == "LSB":
        return -(SSB_LOW_EDGE + width), -SSB_LOW_EDGE
    half = width // 2
    return -half, half


@dataclass(frozen=True)
class TuneState:
    freq_hz: int = 7_074_000
    mode: str = "USB"
    passband: int = DEFAULT_PASSBAND["USB"]

    def with_freq(self, hz):
        return replace(self, freq_hz=int(round(hz)))

    def with_mode(self, mode, passband=None):
        mode = normalize_mode(mode)
        if mode is None:
            raise ValueError("unsupported mode")
        if passband is None or passband <= 0:
            pb = DEFAULT_PASSBAND[mode] if mode != self.mode else self.passband
        else:
            pb = clamp_passband(mode, passband)
        return replace(self, mode=mode, passband=pb)


@dataclass(frozen=True)
class SourceSpec:
    """Describes a local audio input, a SoapySDR device, or a simulated IQ source."""
    kind: str                       # "audio", "soapysdr", or "sim"
    device: str = ""                # audio device key, SoapySDR args string ("driver=rtlsdr"), or ""
    sample_rate: int = 0            # 0 = backend default (48000 for audio, 240000-2400000 for SDR)
    gain: float | None = None       # dB for SDR, None = AGC / auto
    agc: bool = True                # hardware AGC for SDR
    antenna: str = ""               # optional SDR antenna port
    channel: int = 0                # SDR RX channel index or audio channel (0=mono mix/ch0)
    ppm: float = 0.0                # SDR frequency correction in ppm
    direct_sampling: int = 0        # RTL-SDR direct sampling mode (0=off, 1=I, 2=Q)
    audio_channel: str = "mix"      # "mix", "left", "right" for stereo audio inputs

    def __post_init__(self):
        if self.kind not in VALID_SOURCES:
            raise ValueError("unsupported source kind %r (use %s)" % (self.kind, ", ".join(VALID_SOURCES)))

    def label(self):
        if self.kind == SOURCE_AUDIO:
            dev = self.device.split("|", 1)[0] if self.device else "default"
            return "audio:%s" % dev
        if self.kind == SOURCE_SIM:
            return "sim:%s" % (self.device or "iq")
        return "soapysdr:%s" % (self.device or "auto")

    @staticmethod
    def parse(text):
        """Parse shorthand strings like 'audio:BlackHole 2ch', 'soapysdr:driver=rtlsdr',
        'driver=rtlsdr', or 'sim' into a SourceSpec."""
        if not isinstance(text, str):
            raise TypeError("source specification must be a string")
        t = text.strip()
        if not t:
            raise ValueError("empty source specification")
        low = t.lower()
        if low == "audio":
            return SourceSpec(kind=SOURCE_AUDIO)
        if low.startswith("audio:"):
            return SourceSpec(kind=SOURCE_AUDIO, device=t[6:].strip())
        if low == "sim" or low.startswith("sim:"):
            return SourceSpec(kind=SOURCE_SIM, device=t[4:].strip() if ":" in t else "")
        if low == "soapysdr" or low == "sdr":
            return SourceSpec(kind=SOURCE_SOAPY)
        if low.startswith("soapysdr:"):
            return SourceSpec(kind=SOURCE_SOAPY, device=t[9:].strip())
        if low.startswith("sdr:"):
            return SourceSpec(kind=SOURCE_SOAPY, device=t[4:].strip())
        if "=" in t:
            return SourceSpec(kind=SOURCE_SOAPY, device=t)
        # Default: treat bare device name as audio input if not key=value
        return SourceSpec(kind=SOURCE_AUDIO, device=t)
