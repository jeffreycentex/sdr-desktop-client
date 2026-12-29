# SPDX-License-Identifier: GPL-3.0-or-later
"""Streaming IQ-to-audio demodulator (NumPy + SciPy).

Converts broadband complex64/128 IQ blocks from SoapySDR (or the simulated IQ
backend) into mono int16 audio for USB, LSB, AM, AMN, AMW, and FMN, along with
a passband S-meter (dBm) estimate.

All filters, local-oscillator phase, FM discriminator history, and AGC state
persist across blocks so there are no clicks or phase discontinuities.
"""

import math
import numpy as np
from scipy import signal

from .state import clamp_passband, passband_edges

TARGET_CHANNEL_RATE = 48_000
TARGET_WFM_IF_RATE = 240_000
FM_DEVIATION_HZ = 5_000.0       # narrowband FM (FMN)
WFM_DEVIATION_HZ = 75_000.0     # broadcast wideband FM (WFM)
WFM_DEEMPH_TAU_S = 75e-6        # 75 us North America de-emphasis
RSSI_CAL_OFFSET_DB = -10.0      # maps 0 dBFS IQ to ~-10 dBm (realistic S-meter range)


def _factor_decimation(total):
    """Split an integer decimation factor into stages of at most 8."""
    stages = []
    n = int(total)
    for d in (8, 5, 4, 3, 2):
        while n % d == 0 and n > 1:
            stages.append(d)
            n //= d
    if n > 1:
        stages.append(n)
    return stages


def choose_decimation(iq_rate, target_rate=TARGET_CHANNEL_RATE, min_rate=24_000.0):
    """Return (stages, channel_rate) for decimating iq_rate close to target_rate."""
    iq_rate = float(iq_rate)
    if iq_rate <= target_rate * 1.25:
        return [], iq_rate
    total = max(1, int(round(iq_rate / target_rate)))
    while total > 1 and (iq_rate / total) < min_rate:
        total -= 1
    if total <= 1:
        return [], iq_rate
    return _factor_decimation(total), iq_rate / total


class _ComplexDecimator:
    """Stateful multi-stage complex lowpass decimator."""

    def __init__(self, stages):
        self._stages = []
        for d in stages:
            # Cutoff at 0.8 of the post-decimation Nyquist frequency
            cutoff = 0.8 / d
            sos = signal.butter(4, cutoff, btype="low", output="sos")
            zi = np.zeros((len(sos), 2), dtype=np.complex128)
            self._stages.append([d, sos, zi, 0])

    def process(self, iq):
        x = iq
        for st in self._stages:
            d, sos, zi, phase = st
            if len(x) == 0:
                return x
            y, zi_new = signal.sosfilt(sos, x, zi=zi)
            st[2] = zi_new
            # Keep decimation phase continuous across blocks
            y = y[phase::d]
            st[3] = (phase - len(x)) % d
            x = y
        return x


class _RealDecimator:
    """Stateful real lowpass decimator (used for WFM IF -> audio rate)."""

    def __init__(self, stages):
        self._stages = []
        for d in stages:
            cutoff = 0.8 / d
            sos = signal.butter(4, cutoff, btype="low", output="sos")
            zi = np.zeros((len(sos), 2), dtype=np.float64)
            self._stages.append([d, sos, zi, 0])

    def process(self, x):
        for st in self._stages:
            d, sos, zi, phase = st
            if len(x) == 0:
                return x
            y, zi_new = signal.sosfilt(sos, x, zi=zi)
            st[2] = zi_new
            y = y[phase::d]
            st[3] = (phase - len(x)) % d
            x = y
        return x


class _Agc:
    """Fast-attack, slow-release envelope AGC for SSB and AM audio."""

    def __init__(self, rate, target=0.22, max_gain=2000.0, min_gain=0.05):
        self._rate = float(rate)
        self._target = float(target)
        self._max_gain = float(max_gain)
        self._min_gain = float(min_gain)
        self._gain = 1.0
        # Time constants: fast attack (~15 ms), smooth release (~350 ms)
        self._attack = math.exp(-1.0 / max(1.0, 0.015 * self._rate))
        self._release = math.exp(-1.0 / max(1.0, 0.350 * self._rate))

    def process(self, audio):
        if len(audio) == 0:
            return audio
        # Block-level RMS/peak envelope update (fast in numpy, click-free with ramp)
        peak = float(np.max(np.abs(audio)))
        rms = float(np.sqrt(np.mean(audio * audio) + 1e-18))
        level = max(rms, peak * 0.35)
        desired = self._target / max(level, 1e-6)
        desired = max(self._min_gain, min(self._max_gain, desired))
        dt = len(audio)
        coeff = (self._attack ** dt) if desired < self._gain else (self._release ** dt)
        new_gain = coeff * self._gain + (1.0 - coeff) * desired
        if abs(new_gain - self._gain) > 1e-4:
            ramp = np.linspace(self._gain, new_gain, len(audio), dtype=np.float32)
            out = audio * ramp
        else:
            out = audio * new_gain
        self._gain = new_gain
        return out


class IqDemodulator:
    """Demodulate complex IQ blocks into mono int16 audio + RSSI (dBm)."""

    def __init__(self, iq_rate, mode="USB", passband=None, offset_hz=0.0):
        self.iq_rate = float(iq_rate)
        self.offset_hz = float(offset_hz)
        self.mode = mode
        self.passband = clamp_passband(mode, passband)

        self._lo_phase = 0.0
        self._ssb_phase = 0.0
        self._fm_prev = 0.0j
        self._dc_x1 = 0.0
        self._dc_y1 = 0.0

        self._is_wide = None
        self._decimator = None
        self._wfm_audio_decim = None
        self._if_rate = self.iq_rate
        self.audio_rate = float(TARGET_CHANNEL_RATE)
        self._agc = None

        self._filter_key = None
        self._ch_sos = None
        self._ch_zi = None
        self._fm_af_sos = None
        self._fm_af_zi = None
        self._wfm_deemph_b = None
        self._wfm_deemph_a = None
        self._wfm_deemph_zi = None
        self._ssb_shift_hz = 0.0
        self._configure_decimation()
        self._configure_filters()

    def _configure_decimation(self):
        wide = (self.mode == "WFM")
        if wide == self._is_wide:
            return
        self._is_wide = wide
        if wide:
            iq_stages, self._if_rate = choose_decimation(
                self.iq_rate, target_rate=TARGET_WFM_IF_RATE, min_rate=180_000.0)
            self._decimator = _ComplexDecimator(iq_stages)
            af_stages, self.audio_rate = choose_decimation(
                self._if_rate, target_rate=TARGET_CHANNEL_RATE, min_rate=32_000.0)
            self._wfm_audio_decim = _RealDecimator(af_stages)
        else:
            iq_stages, self._if_rate = choose_decimation(
                self.iq_rate, target_rate=TARGET_CHANNEL_RATE, min_rate=24_000.0)
            self._decimator = _ComplexDecimator(iq_stages)
            self._wfm_audio_decim = None
            self.audio_rate = self._if_rate
        self._fm_prev = 0.0j
        self._agc = _Agc(self.audio_rate)
        self._filter_key = None

    def configure(self, *, mode=None, passband=None, offset_hz=None):
        if offset_hz is not None:
            self.offset_hz = float(offset_hz)
        changed = False
        if mode is not None and mode != self.mode:
            self.mode = mode
            changed = True
        new_pb = clamp_passband(self.mode, passband if passband is not None else self.passband)
        if new_pb != self.passband:
            self.passband = new_pb
            changed = True
        if changed:
            self._configure_decimation()
            self._configure_filters()

    def _configure_filters(self):
        key = (self.mode, self.passband, self._if_rate, self.audio_rate)
        if key == self._filter_key:
            return
        self._filter_key = key
        nyq = self._if_rate / 2.0
        lo, hi = passband_edges(self.mode, self.passband)
        if self.mode in ("USB", "LSB"):
            self._ssb_shift_hz = 0.5 * (lo + hi)
            half_bw = max(50.0, 0.5 * (hi - lo))
            cutoff = min(half_bw / nyq, 0.92)
        elif self.mode == "WFM":
            self._ssb_shift_hz = 0.0
            half_bw = max(50_000.0, 0.5 * self.passband)
            cutoff = min(half_bw / nyq, 0.92)
        elif self.mode == "FMN":
            self._ssb_shift_hz = 0.0
            half_bw = max(3500.0, 0.5 * self.passband)
            cutoff = min(half_bw / nyq, 0.92)
        else:  # AM / AMN / AMW
            self._ssb_shift_hz = 0.0
            half_bw = max(500.0, 0.5 * self.passband)
            cutoff = min(half_bw / nyq, 0.92)

        self._ch_sos = signal.butter(6, cutoff, btype="low", output="sos")
        self._ch_zi = np.zeros((len(self._ch_sos), 2), dtype=np.complex128)

        # Gentle audio lowpass for FMN discriminator output
        af_nyq = self.audio_rate / 2.0
        af_cut = min((15_000.0 if self.mode == "WFM" else 3500.0) / af_nyq, 0.90)
        self._fm_af_sos = signal.butter(4, af_cut, btype="low", output="sos")
        self._fm_af_zi = np.zeros((len(self._fm_af_sos), 2), dtype=np.float64)

        # 75 us 1-pole de-emphasis filter at audio_rate for broadcast WFM
        alpha = 1.0 / (1.0 + WFM_DEEMPH_TAU_S * self.audio_rate)
        self._wfm_deemph_b = np.array([alpha], dtype=np.float64)
        self._wfm_deemph_a = np.array([1.0, -(1.0 - alpha)], dtype=np.float64)
        self._wfm_deemph_zi = np.zeros(1, dtype=np.float64)

    def _mix(self, iq, freq_hz, rate, phase_attr):
        n = len(iq)
        if n == 0 or abs(freq_hz) < 1e-3:
            return iq
        phase = getattr(self, phase_attr)
        step = -2.0 * math.pi * freq_hz / rate
        angles = phase + step * np.arange(n, dtype=np.float64)
        next_phase = (phase + step * n) % (2.0 * math.pi)
        setattr(self, phase_attr, next_phase)
        return iq * np.exp(1j * angles)

    def _remove_dc(self, x):
        """1-pole DC blocker (~25 Hz) for AM envelope audio."""
        if len(x) == 0:
            return x
        r = 1.0 - (2.0 * math.pi * 25.0 / self.audio_rate)
        r = max(0.90, min(0.9995, r))
        # Vectorized IIR via lfilter with state
        b = np.array([1.0, -1.0], dtype=np.float64)
        a = np.array([1.0, -r], dtype=np.float64)
        # Direct form using previous x1, y1
        y = np.empty_like(x, dtype=np.float64)
        x1 = self._dc_x1
        y1 = self._dc_y1
        # Use scipy lfilter for C speed
        zi = np.array([y1 * r - x1], dtype=np.float64)
        y, zf = signal.lfilter(b, a, x.astype(np.float64, copy=False), zi=zi)
        self._dc_x1 = float(x[-1])
        self._dc_y1 = float(y[-1])
        return y.astype(np.float32)

    def process(self, iq):
        """Demodulate a complex IQ block. Returns (pcm_int16, rssi_dbm)."""
        x = np.asarray(iq, dtype=np.complex64)
        if len(x) == 0:
            return np.zeros(0, dtype=np.int16), -120.0

        # 1. Frequency shift to baseband and decimate to channel rate
        if abs(self.offset_hz) >= 1e-3:
            x = self._mix(x, self.offset_hz, self.iq_rate, "_lo_phase")
        ch = self._decimator.process(x)
        if len(ch) == 0:
            return np.zeros(0, dtype=np.int16), -120.0

        # 2. Passband filter & demodulate
        if self.mode in ("USB", "LSB"):
            # Weaver / complex-bandpass SSB: shift sideband center to DC, lowpass, shift back
            shifted = self._mix(ch, self._ssb_shift_hz, self.audio_rate, "_ssb_phase")
            filt, self._ch_zi = signal.sosfilt(self._ch_sos, shifted, zi=self._ch_zi)
            power = float(np.mean(filt.real * filt.real + filt.imag * filt.imag) + 1e-12)
            # Mix back up by +_ssb_shift_hz using the exact same phase progression
            # (re-derive angles from the end of shifted)
            n = len(filt)
            step = 2.0 * math.pi * self._ssb_shift_hz / self.audio_rate
            start_phase = (-self._ssb_phase - step * n)
            angles = start_phase + step * np.arange(n, dtype=np.float64)
            audio = np.real(filt * np.exp(1j * angles)).astype(np.float32)
            audio = self._agc.process(audio)
        elif self.mode in ("FMN", "WFM"):
            filt, self._ch_zi = signal.sosfilt(self._ch_sos, ch, zi=self._ch_zi)
            power = float(np.mean(filt.real * filt.real + filt.imag * filt.imag) + 1e-12)
            prev = np.empty_like(filt)
            prev[0] = self._fm_prev
            prev[1:] = filt[:-1]
            self._fm_prev = filt[-1]
            # Quadrature discriminator
            disc = np.angle(filt * np.conj(prev))
            dev = WFM_DEVIATION_HZ if self.mode == "WFM" else FM_DEVIATION_HZ
            scale = self._if_rate / (2.0 * math.pi * dev)
            audio = (disc * scale * 0.6).astype(np.float64)
            if self.mode == "WFM":
                if self._wfm_audio_decim is not None:
                    audio = self._wfm_audio_decim.process(audio)
                if len(audio):
                    audio, self._wfm_deemph_zi = signal.lfilter(
                        self._wfm_deemph_b, self._wfm_deemph_a, audio, zi=self._wfm_deemph_zi)
            if len(audio):
                audio, self._fm_af_zi = signal.sosfilt(self._fm_af_sos, audio, zi=self._fm_af_zi)
            audio = audio.astype(np.float32)
        else:
            # AM / AMN / AMW
            filt, self._ch_zi = signal.sosfilt(self._ch_sos, ch, zi=self._ch_zi)
            power = float(np.mean(filt.real * filt.real + filt.imag * filt.imag) + 1e-12)
            env = np.abs(filt)
            audio = self._remove_dc(env)
            audio = self._agc.process(audio)

        rssi_dbm = 10.0 * math.log10(power) + RSSI_CAL_OFFSET_DB
        pcm = np.clip(np.rint(audio * 32767.0), -32768, 32767).astype(np.int16)
        return pcm, rssi_dbm
