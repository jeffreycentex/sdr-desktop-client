# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the NumPy/SciPy IQ demodulator."""

import math
import unittest

import numpy as np

from sdrclient.demod import IqDemodulator


def _dominant_freq_hz(pcm, rate):
    x = pcm.astype(np.float64)
    # Skip initial transient
    x = x[len(x) // 4:]
    win = np.hanning(len(x))
    spec = np.abs(np.fft.rfft(x * win))
    freqs = np.fft.rfftfreq(len(x), 1.0 / rate)
    return float(freqs[int(np.argmax(spec))])


class DemodTests(unittest.TestCase):
    def test_usb_passes_upper_and_rejects_lower_sideband(self):
        iq_rate = 240_000.0
        n = 48_000  # 0.2 s
        t = np.arange(n, dtype=np.float64) / iq_rate
        # Upper sideband tone at +1500 Hz
        iq_upper = (0.1 * np.exp(1j * 2 * math.pi * 1500.0 * t)).astype(np.complex64)
        demod_u = IqDemodulator(iq_rate=iq_rate, mode="USB", passband=2800, offset_hz=0.0)
        pcm_u, rssi_u = demod_u.process(iq_upper)
        self.assertGreater(len(pcm_u), 4000)
        self.assertAlmostEqual(_dominant_freq_hz(pcm_u, demod_u.audio_rate), 1500.0, delta=30.0)

        # Lower sideband tone at -1500 Hz should be strongly rejected in USB
        iq_lower = (0.1 * np.exp(1j * 2 * math.pi * (-1500.0) * t)).astype(np.complex64)
        demod_l = IqDemodulator(iq_rate=iq_rate, mode="USB", passband=2800, offset_hz=0.0)
        _, rssi_l = demod_l.process(iq_lower)
        self.assertGreater(rssi_u - rssi_l, 35.0)

    def test_lsb_passes_lower_and_rejects_upper_sideband(self):
        iq_rate = 240_000.0
        n = 48_000
        t = np.arange(n, dtype=np.float64) / iq_rate
        iq_lower = (0.1 * np.exp(1j * 2 * math.pi * (-1200.0) * t)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="LSB", passband=2800, offset_hz=0.0)
        pcm, rssi_l = demod.process(iq_lower)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1200.0, delta=30.0)

        iq_upper = (0.1 * np.exp(1j * 2 * math.pi * (+1200.0) * t)).astype(np.complex64)
        demod2 = IqDemodulator(iq_rate=iq_rate, mode="LSB", passband=2800, offset_hz=0.0)
        _, rssi_u = demod2.process(iq_upper)
        self.assertGreater(rssi_l - rssi_u, 35.0)

    def test_usb_with_frequency_offset(self):
        iq_rate = 240_000.0
        n = 48_000
        t = np.arange(n, dtype=np.float64) / iq_rate
        # Signal sits at +25 kHz offset + 1800 Hz USB tone
        iq = (0.1 * np.exp(1j * 2 * math.pi * (25_000.0 + 1800.0) * t)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="USB", passband=2800, offset_hz=25_000.0)
        pcm, _ = demod.process(iq)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1800.0, delta=30.0)

    def test_am_demodulates_envelope_tone(self):
        iq_rate = 240_000.0
        n = 48_000
        t = np.arange(n, dtype=np.float64) / iq_rate
        # 50% AM modulated at 1000 Hz on a +10 kHz carrier
        env = 0.2 * (1.0 + 0.5 * np.cos(2 * math.pi * 1000.0 * t))
        iq = (env * np.exp(1j * 2 * math.pi * 10_000.0 * t)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="AM", passband=9800, offset_hz=10_000.0)
        pcm, _ = demod.process(iq)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1000.0, delta=30.0)

    def test_fmn_demodulates_frequency_modulation(self):
        iq_rate = 240_000.0
        n = 48_000
        t = np.arange(n, dtype=np.float64) / iq_rate
        fm_hz = 1000.0
        dev_hz = 3000.0
        phase = (dev_hz / fm_hz) * np.sin(2 * math.pi * fm_hz * t)
        iq = (0.2 * np.exp(1j * phase)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="FMN", passband=12000, offset_hz=0.0)
        pcm, _ = demod.process(iq)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1000.0, delta=30.0)

    def test_wfm_demodulates_broadcast_fm(self):
        iq_rate = 1_024_000.0
        n = 102_400  # 0.1 s
        t = np.arange(n, dtype=np.float64) / iq_rate
        fm_hz = 1000.0
        dev_hz = 50_000.0
        phase = (dev_hz / fm_hz) * np.sin(2 * math.pi * fm_hz * t)
        iq = (0.2 * np.exp(1j * phase)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="WFM", passband=200_000, offset_hz=0.0)
        pcm, _ = demod.process(iq)
        self.assertGreater(len(pcm), 3000)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1000.0, delta=40.0)

    def test_streaming_chunked_continuity(self):
        iq_rate = 1_024_000.0
        n = 102_400  # 0.1 s
        t = np.arange(n, dtype=np.float64) / iq_rate
        iq = (0.1 * np.exp(1j * 2 * math.pi * (40_000.0 + 1500.0) * t)).astype(np.complex64)
        demod = IqDemodulator(iq_rate=iq_rate, mode="USB", passband=2800, offset_hz=40_000.0)
        chunks = [demod.process(iq[i:i + 8192])[0] for i in range(0, n, 8192)]
        pcm = np.concatenate(chunks)
        self.assertAlmostEqual(_dominant_freq_hz(pcm, demod.audio_rate), 1500.0, delta=40.0)


if __name__ == "__main__":
    unittest.main()
