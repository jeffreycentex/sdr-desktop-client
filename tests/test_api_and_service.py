# SPDX-License-Identifier: GPL-3.0-or-later
"""Integration tests for SdrService, HTTP API (/api/v1), rigctld, ctl, Data, and FLAMP."""

import io
import os
import socket
import tempfile
import time
import unittest
import urllib.request
import wave

from sdrclient.api import ApiServer
from sdrclient.ctl import ApiClient
from sdrclient.digital import decoder_path
from sdrclient.rigctld import RigctldServer
from sdrclient.service import SdrService


class ApiAndServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = SdrService(record_dir=self.tmp.name, start_ticker=False)
        self.api = ApiServer(self.svc, host="127.0.0.1", port=0)
        self.api.start()
        self.rig = RigctldServer(self.svc.radio, host="127.0.0.1", port=0, service=self.svc)
        self.rig.start()
        self.cli = ApiClient(host="127.0.0.1", port=self.api.port)

    def tearDown(self):
        self.api.stop()
        self.rig.stop()
        self.svc.shutdown()
        self.tmp.cleanup()

    def test_info_and_dsp_returns_none(self):
        code, info = self.cli.info()
        self.assertEqual(code, 200)
        self.assertTrue(info["ok"])
        self.assertFalse(info["capabilities"]["dsp"])
        self.assertIn("audio", info["sources"])
        self.assertIn("soapysdr", info["sources"])

        code, st = self.cli.status()
        self.assertEqual(code, 200)
        self.assertIsNone(st["dsp"])

        code, dsp = self.cli.dsp(nr=True, bandpass_enabled=True)
        self.assertEqual(code, 200)
        self.assertTrue(dsp["ok"])
        self.assertIsNone(dsp["dsp"])

    def test_devices_endpoint(self):
        code, devs = self.cli.devices()
        self.assertEqual(code, 200)
        self.assertIn("audio_inputs", devs)
        self.assertIn("sdr_devices", devs)

    def test_connect_tune_record_clip_and_disconnect(self):
        code, st = self.cli.connect("sim", wait=3)
        self.assertEqual(code, 200)
        self.assertTrue(st["connected"])
        self.assertEqual(st["source"]["kind"], "sim")

        code, tuned = self.cli.tune(freq_khz=14074.0, mode="USB", passband=2800)
        self.assertEqual(code, 200)
        self.assertEqual(tuned["tune"]["freq_hz"], 14_074_000)

        code, rec = self.cli.record_start(name="test_net")
        self.assertEqual(code, 200)
        self.assertTrue(rec["recording"]["active"])
        time.sleep(0.35)

        code, clip = self.cli.audio_clip(seconds=0.5, source="recent", rate=8000)
        self.assertEqual(code, 200)
        self.assertIsInstance(clip, bytes)
        with wave.open(io.BytesIO(clip), "rb") as wf:
            self.assertEqual(wf.getframerate(), 8000)
            self.assertEqual(wf.getnchannels(), 1)
            self.assertGreater(wf.getnframes(), 0)

        code, stopped = self.cli.record_stop()
        self.assertEqual(code, 200)
        self.assertTrue(stopped["was_recording"])
        self.assertTrue(os.path.isfile(stopped["recording"]["path"]))

        code, disc = self.cli.disconnect()
        self.assertEqual(code, 200)
        self.assertFalse(disc["connected"])

    def test_data_and_flamp_api(self):
        if not decoder_path().is_file():
            self.skipTest("native decoder not built")
        flamp_dir = os.path.join(self.tmp.name, "flamp_rx")
        code, fc = self.cli.flamp_configure(dir=flamp_dir, auto_save=True)
        self.assertEqual(code, 200)
        self.assertEqual(fc["flamp"]["directory"], os.path.abspath(flamp_dir))

        code, st = self.cli.connect("sim", wait=3)
        self.assertEqual(code, 200)

        code, ds = self.cli.data_start(mode="MFSK32", sweetspot_hz=1500, squelch=False)
        self.assertEqual(code, 200)
        self.assertTrue(ds["data"]["active"])

        code, sq = self.cli.data_squelch(squelch=True, threshold=25)
        self.assertEqual(code, 200)
        self.assertEqual(sq["data"]["threshold"], 25)

        code, txt = self.cli.data_text(since=0)
        self.assertEqual(code, 200)
        self.assertIn("text", txt)

        code, stop = self.cli.data_stop()
        self.assertEqual(code, 200)
        self.assertTrue(stop["was_active"])

        code, clr = self.cli.flamp_clear()
        self.assertEqual(code, 200)

    def test_rigctld_integration(self):
        with socket.create_connection(("127.0.0.1", self.rig.port), timeout=3) as s:
            s.sendall(b"F 7100000\n")
            self.assertEqual(s.recv(1024).decode().strip(), "RPRT 0")
            s.sendall(b"f\n")
            self.assertEqual(s.recv(1024).decode().strip(), "7100000")
            s.sendall(b"M LSB 2400\n")
            self.assertEqual(s.recv(1024).decode().strip(), "RPRT 0")
            s.sendall(b"m\n")
            lines = s.recv(1024).decode().strip().splitlines()
            self.assertEqual(lines, ["LSB", "2400"])

    def test_security_rejects_bad_host_and_cors(self):
        req = urllib.request.Request(self.api.url + "/status", headers={"Host": "evil.example:7373"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        req2 = urllib.request.Request(self.api.url + "/status", method="OPTIONS")
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            urllib.request.urlopen(req2, timeout=3)
        self.assertEqual(ctx2.exception.code, 405)
        ctx2.exception.close()


if __name__ == "__main__":
    unittest.main()
