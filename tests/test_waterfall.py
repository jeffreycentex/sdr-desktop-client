# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the local IQ FFT waterfall controller."""

import math
import unittest

import numpy as np

from sdrclient.waterfall import WaterfallController


class WaterfallTests(unittest.TestCase):
    def test_fft_peak_matches_injected_tone_frequency(self):
        wf = WaterfallController(rows=20, bins=1024)
        wf.attach_sdr(tuned_khz=7074.0)
        center_hz = 7_000_000.0
        rate = 240_000.0
        t = np.arange(4096, dtype=np.float64) / rate
        # Tone at +60 kHz -> 7060 kHz
        iq = (0.5 * np.exp(1j * 2 * math.pi * 60_000.0 * t)).astype(np.complex64)
        pushed = wf.push_iq(center_hz, rate, iq, now=1.0)
        self.assertTrue(pushed)
        lines, axis, table = wf.snapshot()
        self.assertIsNotNone(lines)
        self.assertEqual(len(table), 256)
        peak_bin = int(np.argmax(lines[0]))
        peak_khz = axis.khz_at(peak_bin / axis.bins)
        self.assertAlmostEqual(peak_khz, 7060.0, delta=1.0)

    def test_zoom_pan_and_reset(self):
        wf = WaterfallController(rows=10, bins=512)
        wf.attach_sdr(tuned_khz=7000.0)
        iq = np.zeros(4096, dtype=np.complex64)
        wf.push_iq(7_000_000.0, 240_000.0, iq, now=1.0)
        full_span = wf.axis.span_khz
        self.assertAlmostEqual(full_span, 240.0, delta=0.1)

        wf.zoom(2)
        self.assertEqual(wf.viewport.zoom, 2)
        self.assertAlmostEqual(wf.axis.span_khz, 60.0, delta=0.1)

        before = wf.viewport.center_khz
        wf.pan(0.25)
        self.assertGreater(wf.viewport.center_khz, before)

        wf.reset_view()
        self.assertEqual(wf.viewport.zoom, 0)
        self.assertAlmostEqual(wf.axis.span_khz, 240.0, delta=0.1)

    def test_audio_mode_sets_hint(self):
        wf = WaterfallController()
        wf.attach_audio()
        self.assertFalse(wf.running)
        self.assertIn("Audio input mode", wf.status_text)
        wf.detach()
        self.assertEqual(wf.status_text, "")


if __name__ == "__main__":
    unittest.main()
