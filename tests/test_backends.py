# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for AudioInputBackend, SoapySdrBackend (mocked), and SimulatedIqBackend."""

import math
import time
import types
import unittest
from unittest import mock

import numpy as np

from sdrclient import backends
from sdrclient.radio import CONNECTED, IDLE, RadioController
from sdrclient.state import SOURCE_AUDIO, SOURCE_SIM, SOURCE_SOAPY, SourceSpec
from sdrclient.waterfall import WaterfallController


class _FakeInputStream:
    """Mimics sounddevice.InputStream for deterministic unit testing."""

    def __init__(self, *, device, channels, samplerate, blocksize, dtype, callback):
        self.device = device
        self.channels = channels
        self.samplerate = float(samplerate)
        self.blocksize = blocksize
        self.callback = callback
        self._running = False

    def __enter__(self):
        self._running = True
        # Emit a few stereo blocks with distinct left/right amplitudes
        t = np.arange(self.blocksize, dtype=np.float32) / self.samplerate
        left = 0.5 * np.sin(2 * math.pi * 1000.0 * t)
        right = 0.1 * np.sin(2 * math.pi * 1000.0 * t)
        block = np.column_stack([left, right]) if self.channels == 2 else left.reshape(-1, 1)
        for _ in range(4):
            self.callback(block, self.blocksize, None, None)
        return self

    def __exit__(self, *exc):
        self._running = False


class _FakeSoapyRange:
    def __init__(self, lo, hi):
        self._lo = lo
        self._hi = hi

    def minimum(self):
        return self._lo

    def maximum(self):
        return self._hi


class _FakeSoapyDevice:
    def __init__(self, args):
        self.args = backends.parse_soapy_args(args)
        self.rate = 240_000.0
        self.freq = 7_000_000.0
        self.gain = 20.0
        self.agc = True
        self.ppm = 0.0
        self.antenna = "RX"
        self.freq_calls = []
        self.gain_calls = []
        self.settings = {}
        self.closed = False
        self._phase = 0

    def writeSetting(self, key, value):
        self.settings[str(key)] = str(value)

    def getDriverKey(self):
        return self.args.get("driver", "fake")

    def getHardwareKey(self):
        return "FakeSDR"

    def getFrequencyRange(self, direction, ch):
        return [_FakeSoapyRange(24_000_000.0, 1_766_000_000.0)]

    def getSampleRateRange(self, direction, ch):
        return [_FakeSoapyRange(240_000.0, 2_400_000.0)]

    def setSampleRate(self, direction, ch, rate):
        self.rate = float(rate)

    def getSampleRate(self, direction, ch):
        return self.rate

    def setAntenna(self, direction, ch, ant):
        self.antenna = ant

    def setFrequencyCorrection(self, direction, ch, ppm):
        self.ppm = float(ppm)

    def hasGainMode(self, direction, ch):
        return True

    def setGainMode(self, direction, ch, agc):
        self.agc = bool(agc)
        self.gain_calls.append(("agc", self.agc))

    def setGain(self, direction, ch, gain):
        self.gain = float(gain)
        self.gain_calls.append(("gain", self.gain))

    def setFrequency(self, direction, ch, freq):
        self.freq = float(freq)
        self.freq_calls.append(self.freq)

    def getFrequency(self, direction, ch):
        return self.freq

    def setupStream(self, direction, fmt, channels):
        return "stream-handle"

    def activateStream(self, stream):
        pass

    def deactivateStream(self, stream):
        pass

    def closeStream(self, stream):
        self.closed = True

    def readStream(self, stream, buffs, num_elems, timeoutUs=100000):
        n = min(num_elems, 4096)
        t = (self._phase + np.arange(n, dtype=np.float64)) / self.rate
        self._phase += n
        # Put a tone at +50 kHz + 1500 Hz (matches DC-avoidance LO offset)
        buffs[0][:n] = (0.1 * np.exp(1j * 2 * math.pi * 51_500.0 * t)).astype(np.complex64)
        time.sleep(0.01)
        return types.SimpleNamespace(ret=n)


class BackendTests(unittest.TestCase):
    def test_source_spec_parse(self):
        self.assertEqual(SourceSpec.parse("audio").kind, SOURCE_AUDIO)
        self.assertEqual(SourceSpec.parse("audio:BlackHole 2ch").device, "BlackHole 2ch")
        self.assertEqual(SourceSpec.parse("soapysdr:driver=rtlsdr").kind, SOURCE_SOAPY)
        self.assertEqual(SourceSpec.parse("driver=hackrf").kind, SOURCE_SOAPY)
        self.assertEqual(SourceSpec.parse("sim").kind, SOURCE_SIM)
        self.assertEqual(
            backends.parse_soapy_args("Generic RTL2832U OEM :: 00000001  [driver=rtlsdr]"),
            {"driver": "rtlsdr"},
        )

    def test_configure_soapy_paths_when_frozen(self):
        import os
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            mods = os.path.join(tmp, "soapy-modules")
            os.makedirs(mods)
            old_env = os.environ.get("SOAPY_SDR_PLUGIN_PATH")
            try:
                os.environ.pop("SOAPY_SDR_PLUGIN_PATH", None)
                with mock.patch.object(sys, "frozen", True, create=True), \
                     mock.patch.object(sys, "_MEIPASS", tmp, create=True):
                    found = backends._configure_soapy_paths()
                    self.assertIn(mods, found)
                    self.assertIn(mods, os.environ.get("SOAPY_SDR_PLUGIN_PATH", ""))
            finally:
                if old_env is None:
                    os.environ.pop("SOAPY_SDR_PLUGIN_PATH", None)
                else:
                    os.environ["SOAPY_SDR_PLUGIN_PATH"] = old_env

    def test_simulated_iq_backend_end_to_end(self):
        wf = WaterfallController()
        radio = RadioController()
        radio.set_waterfall(wf)
        try:
            radio.connect(SourceSpec(kind=SOURCE_SIM))
            deadline = time.monotonic() + 3.0
            while not radio.connected and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(radio.state, CONNECTED)
            time.sleep(0.25)
            segs = radio.recent_audio(0.2)
            self.assertTrue(len(segs) > 0)
            lines, axis, _ = wf.snapshot()
            self.assertIsNotNone(lines)
            self.assertIsNotNone(axis)
        finally:
            radio.shutdown()
        self.assertEqual(radio.state, IDLE)

    def test_audio_input_backend_mocked(self):
        fake_sd = types.SimpleNamespace(InputStream=_FakeInputStream)
        dev_info = {"name": "BlackHole 2ch", "max_input_channels": 2, "default_samplerate": 48000.0}
        with mock.patch.object(backends, "HAVE_SOUNDDEVICE", True), \
             mock.patch.object(backends, "sd", fake_sd), \
             mock.patch.object(backends, "resolve_input_device", return_value=(0, None, dev_info)):
            radio = RadioController()
            try:
                radio.connect(SourceSpec(kind=SOURCE_AUDIO, device="BlackHole 2ch", audio_channel="left"))
                deadline = time.monotonic() + 2.0
                while not radio.connected and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(radio.connected)
                time.sleep(0.1)
                segs = radio.recent_audio(0.1)
                self.assertTrue(len(segs) > 0)
                self.assertIsNotNone(radio.rssi)
            finally:
                radio.shutdown()

    def test_soapysdr_backend_mocked(self):
        created = []

        def _make_dev(args):
            d = _FakeSoapyDevice(args)
            created.append(d)
            return d

        fake_soapy = types.SimpleNamespace(
            Device=types.SimpleNamespace(
                __call__=_make_dev,
                enumerate=lambda: [{"driver": "rtlsdr", "label": "Generic RTL2832U", "serial": "0001"}],
            )
        )
        # Make Device callable directly
        class _DevCls:
            def __new__(cls, args):
                return _make_dev(args)

            @staticmethod
            def enumerate():
                return [{"driver": "rtlsdr", "label": "Generic RTL2832U", "serial": "0001"}]

        fake_soapy = types.SimpleNamespace(Device=_DevCls)
        with mock.patch.object(backends, "HAVE_SOAPYSDR", True), \
             mock.patch.object(backends, "SoapySDR", fake_soapy), \
             mock.patch.object(backends, "SOAPY_SDR_RX", 1), \
             mock.patch.object(backends, "SOAPY_SDR_CF32", "CF32"):
            devs = backends.list_soapysdr_devices()
            self.assertEqual(len(devs), 1)
            self.assertEqual(devs[0]["driver"], "rtlsdr")

            wf = WaterfallController()
            radio = RadioController()
            radio.set_waterfall(wf)
            try:
                radio.connect(SourceSpec(
                    kind=SOURCE_SOAPY, device="driver=rtlsdr",
                    sample_rate=240_000, direct_sampling=2, agc=False, gain=28.0,
                ))
                deadline = time.monotonic() + 3.0
                while not radio.connected and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(radio.connected)
                self.assertEqual(created[0].settings.get("direct_samp"), "2")
                self.assertLessEqual(radio.freq_limits[0], 100_000)
                # Software retune within bandwidth should not retune hardware LO
                n_lo_before = len(created[0].freq_calls)
                radio.set_frequency(7_080_000)
                time.sleep(0.1)
                self.assertEqual(len(created[0].freq_calls), n_lo_before)
                # Large retune should move hardware LO
                radio.set_frequency(14_074_000)
                time.sleep(0.1)
                self.assertGreater(len(created[0].freq_calls), n_lo_before)
                # Live gain change
                radio.set_sdr_gain(gain=32.0, agc=False)
                time.sleep(0.1)
                self.assertIn(("gain", 32.0), created[0].gain_calls)
            finally:
                radio.shutdown()
            self.assertTrue(created[0].closed)


if __name__ == "__main__":
    unittest.main()
