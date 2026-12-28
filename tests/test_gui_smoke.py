# SPDX-License-Identifier: GPL-3.0-or-later
"""Offscreen Qt smoke test for SDR Desktop Client MainWindow."""

import os
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_window_tabs_and_sim_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tmp)
            QSettings.setDefaultFormat(QSettings.IniFormat)
            from sdrclient.gui import MainWindow
            win = MainWindow()
            try:
                tab_names = [win.tabs.tabText(i) for i in range(win.tabs.count())]
                self.assertEqual(tab_names, ["Listen", "Audio", "Automation", "Data", "FLAMP", "Log"])
                self.assertNotIn("DSP", tab_names)

                # Switch source to Simulated IQ and connect
                idx = win.source_kind.findData("sim")
                self.assertGreaterEqual(idx, 0)
                win.source_kind.setCurrentIndex(idx)
                win._connect_clicked()
                deadline = time.monotonic() + 3.0
                while not win.radio.connected and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.05)
                self.app.processEvents()
                self.assertTrue(win.radio.connected)
                self.assertEqual(win.state_badge.text(), "CONNECTED")

                # Disconnect cleanly
                win._connect_clicked()
                deadline = time.monotonic() + 2.0
                while win.radio.running and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.05)
                self.app.processEvents()
                self.assertFalse(win.radio.connected)
            finally:
                win.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
