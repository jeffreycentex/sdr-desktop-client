# SPDX-License-Identifier: GPL-3.0-or-later
"""PySide6 main window for SDR Desktop Client.

All actions go through SdrService so changes made by the HTTP API or rigctld
show up here (via queued events) identically to local UI interactions.
"""

import logging
import math
import os
import shutil
import sys
import time
from collections import deque
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, QStandardPaths, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QFont, QFontDatabase, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QAbstractSpinBox, QButtonGroup, QCheckBox, QComboBox,
    QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSlider, QSpinBox, QScrollArea, QTabWidget, QTableWidget, QTableWidgetItem,
    QHeaderView, QStatusBar, QVBoxLayout, QWidget)

from . import __version__, themes
from .api import DEFAULT_PORT as API_DEFAULT_PORT, ApiServer
from .backends import HAVE_SOAPYSDR, list_soapysdr_devices, list_soapysdr_modules, soapysdr_error
from .digital import DATA_MODES
from .rigctld import RigctldServer
from .service import ApiError, SdrService, default_record_dir
from .sinks import (HAVE_PYAV, HAVE_SOUNDDEVICE, PULSE_PREFIX, create_virtual_cable,
                    default_recording_name, guess_loopback_input, guess_virtual_cable,
                    list_input_devices, list_output_devices, sounddevice_error)
from .state import (DEFAULT_MAX_FREQ_HZ, DEFAULT_PASSBAND, MIN_FREQ_HZ, MODES,
                    SOURCE_AUDIO, SOURCE_SIM, SOURCE_SOAPY, SourceSpec)
from .waterfall import DEFAULT_SPEED, WaterfallController
from .waterfall_view import WaterfallPanel

log = logging.getLogger(__name__)

STEPS_HZ = [10, 100, 500, 1000, 5000, 9000, 10000, 25000, 100000]
SDR_SAMPLE_RATES = [
    ("Auto (1.024 MS/s)", 0),
    ("240 kS/s", 240_000),
    ("250 kS/s", 250_000),
    ("1.024 MS/s", 1_024_000),
    ("2.048 MS/s", 2_048_000),
    ("2.4 MS/s", 2_400_000),
]
AUDIO_SAMPLE_RATES = [
    ("Device default", 0),
    ("48000 Hz", 48000),
    ("44100 Hz", 44100),
    ("16000 Hz", 16000),
    ("8000 Hz", 8000),
]
MAX_PRESETS = 20
MAX_PRESET_FILE_BYTES = 16384
MAX_LOG_LINES = 2000
PRESET_HEADER = (
    '# SDR Desktop Client quick-tune buttons: one per line, "name, frequency in kHz[, mode]".\n'
    '# Up to 20 buttons; names up to 10 characters. Lines starting with # are ignored.\n'
    '# Saved changes show up in the running app. Delete this file to hide the buttons.\n'
    '# 40m FT8, 7074, USB\n'
)

DEFAULT_WINDOW_SIZE = (700, 700)
LAYOUT_VERSION = 1


def s_units(dbm):
    if dbm >= -73:
        over = int(round(dbm + 73))
        return "S9+%d" % over if over >= 1 else "S9"
    s = max(0, 9 + int(round((dbm + 73) / 6)))
    return "S%d" % s


class _Bridge(QObject):
    event = Signal(str, object)


class _LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__()
        self.pending = deque(maxlen=MAX_LOG_LINES)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                                            datefmt="%Y-%m-%d %H:%M:%S"))

    def emit(self, record):
        self.pending.append(self.format(record))

    def drain(self):
        with self.lock:
            batch = "\n".join(self.pending)
            self.pending.clear()
        return batch


def _system_is_dark(app):
    hints = app.styleHints() if app is not None else None
    if hints is not None and hasattr(hints, "colorScheme"):
        scheme = hints.colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    if app is not None:
        if not hasattr(_system_is_dark, "fallback"):
            _system_is_dark.fallback = app.palette().color(QPalette.Window).lightness() < 128
        return _system_is_dark.fallback
    return False


def _set_color_scheme(app, scheme):
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme") and hints.colorScheme() != scheme:
        hints.setColorScheme(scheme)


def apply_theme(app, name=themes.DEFAULT):
    if name in themes.THEMES:
        theme = themes.THEMES[name]
        _set_color_scheme(app, Qt.ColorScheme.Dark if theme.dark else Qt.ColorScheme.Light)
    else:
        if hasattr(Qt, "ColorScheme"):
            _set_color_scheme(app, Qt.ColorScheme.Unknown)
        theme = themes.THEMES["dark" if _system_is_dark(app) else "light"]
    app.setStyle("Fusion")
    app.setPalette(themes.palette(theme))
    return theme


class MainWindow(QMainWindow):
    _STATE_BADGES = {
        "idle": ("IDLE", "#475569"),
        "connected": ("CONNECTED", "#1d4ed8"),
        "connecting": ("CONNECTING…", "#b45309"),
        "failed": ("FAILED", "#b91c1c"),
    }

    def __init__(self):
        super().__init__()
        app = QApplication.instance()
        self.setWindowTitle("SDR Desktop Client %s" % __version__)
        self.settings = QSettings("SDR-Desktop-Client", "SDR Desktop Client")
        self._theme_choice = str(self.settings.value("theme", themes.DEFAULT))
        if self._theme_choice not in themes.CHOICES:
            self._theme_choice = themes.DEFAULT
        self.theme = None
        self._apply_theme(app)
        if hasattr(app.styleHints(), "colorSchemeChanged"):
            app.styleHints().colorSchemeChanged.connect(lambda *_: self._apply_theme(app))

        self._preset_path = Path(QStandardPaths.writableLocation(
            QStandardPaths.AppConfigLocation)) / "quicktune.txt"
        self._preset_file = None
        self._preset_entries = []

        self.bridge = _Bridge()
        self.bridge.event.connect(self._on_event, Qt.QueuedConnection)
        self.service = SdrService(on_event=self.bridge.event.emit)
        self.radio = self.service.radio
        self.waterfall = WaterfallController()
        self.radio.set_waterfall(self.waterfall)
        self.rigctld = None
        self.api = None
        self._rec_started = None
        self._data_session = 0
        self._data_active = False
        self._flamp_transfers = []

        self._build_menus()
        self.resize(*DEFAULT_WINDOW_SIZE)
        self.setMinimumSize(580, 480)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 6)
        root.setSpacing(6)

        header = QHBoxLayout()
        title = QLabel("SDR Desktop Client")
        font = QFont(title.font())
        font.setPointSize(font.pointSize() + 3)
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch()
        self.state_badge = QLabel()
        self.state_badge.setAccessibleName("Receiver connection state")
        self.state_badge.setMinimumWidth(140)
        self.state_badge.setAlignment(Qt.AlignCenter)
        self._set_state_badge("idle")
        header.addWidget(self.state_badge)
        root.addLayout(header)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        for tab_title, builders in (
            ("Listen", (self._build_source_box, self._build_tune_box)),
            ("Audio", (self._build_audio_box, self._build_record_box)),
            ("Automation", (self._build_rigctl_box, self._build_api_box)),
        ):
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.setContentsMargins(6, 6, 6, 6)
            layout.setSpacing(6)
            for builder in builders:
                layout.addWidget(builder())
            if tab_title == "Listen":
                layout.addWidget(self._build_waterfall(), 100)
            layout.addStretch(1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.NoFrame)
            scroll.setWidget(page)
            self.tabs.addTab(scroll, tab_title)

        self.tabs.addTab(self._build_data_tab(), "Data")
        self.tabs.addTab(self._build_flamp_tab(), "FLAMP")
        self.tabs.addTab(self._build_log_tab(), "Log")
        self.setCentralWidget(central)

        self.setStatusBar(QStatusBar())
        self.source_status_label = QLabel("")
        self.source_status_label.setObjectName("subtleText")
        self.statusBar().addPermanentWidget(self.source_status_label)
        self.statusBar().showMessage("Ready · Choose an Audio Input or SoapySDR device to begin")

        self._shortcuts = []
        for title_s, keys, callback in (
            ("Focus input device", "Ctrl+L", lambda: self._focus_control(self.input_device_combo)),
            ("Focus frequency", "Ctrl+F", lambda: self._focus_control(self.freq)),
            ("Start or stop recording", "Ctrl+R", self.rec_btn.click),
            ("Connect or disconnect", "Ctrl+Return", self.connect_btn.click),
        ):
            action = QAction(title_s, self)
            action.setShortcut(QKeySequence(keys))
            action.triggered.connect(callback)
            self.addAction(action)
            self._shortcuts.append(action)

        self._log_buffer = _LogBuffer()
        logging.getLogger().addHandler(self._log_buffer)
        self._load_settings()
        self._reload_quick_tune()
        self._timer = QTimer(self, interval=500, timeout=self._tick)
        self._timer.start()

        if not HAVE_SOUNDDEVICE:
            self.audio_enable.setEnabled(False)
            self.audio_enable.setToolTip("PortAudio not available: %s" % sounddevice_error())
        if self.rig_enable.isChecked():
            self._toggle_rigctld(True)
        if self.api_enable.isChecked():
            self._toggle_api(True)

    def _focus_control(self, widget):
        self.tabs.setCurrentIndex(0)
        self.tabs.widget(0).ensureWidgetVisible(widget)
        widget.setFocus()
        if hasattr(widget, "selectAll"):
            widget.selectAll()
        elif isinstance(widget, QComboBox) and widget.isEditable():
            widget.lineEdit().selectAll()

    # ================================================================== menus & theme
    def _build_menus(self):
        bar = self.menuBar()
        file_menu = bar.addMenu("&File")
        self.exit_action = file_menu.addAction("E&xit", self.close)
        self.exit_action.setShortcut(QKeySequence.Quit)
        self.exit_action.setMenuRole(QAction.QuitRole)
        presets_menu = bar.addMenu("&Presets")
        self.edit_presets_action = presets_menu.addAction("&Edit presets…", self._edit_quick_tune)
        self.import_presets_action = presets_menu.addAction("&Import presets…", self._import_quick_tune)
        self.export_presets_action = presets_menu.addAction("E&xport presets…", self._export_quick_tune)
        theme_menu = bar.addMenu("&Theme")
        self.theme_action_group = QActionGroup(self)
        self.theme_action_group.setExclusive(True)
        self.theme_actions = {}
        for key, label in (("system", "System"),) + tuple((k, t.label) for k, t in themes.THEMES.items()):
            act = theme_menu.addAction(label)
            act.setCheckable(True)
            act.setData(key)
            act.setChecked(key == self._theme_choice)
            act.triggered.connect(lambda _=False, k=key: self._theme_changed(k))
            self.theme_action_group.addAction(act)
            self.theme_actions[key] = act

    def _set_state_badge(self, state, tooltip=None):
        label, color = self._STATE_BADGES.get(state, (state.upper(), "#475569"))
        self.state_badge.setText(label)
        self.state_badge.setStyleSheet(
            "background: %s; color: white; border-radius: 6px; padding: 6px 12px; font-weight: 600;" % color)
        self.state_badge.setToolTip(tooltip or label.capitalize())

    def _apply_theme(self, app):
        if app is None or getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            self.theme = apply_theme(app, self._theme_choice)
            self.setStyleSheet(themes.stylesheet(self.theme))
            if hasattr(self, "waterfall_view"):
                self.waterfall_view.set_theme(self.theme)
        finally:
            self._applying_theme = False

    def _theme_changed(self, choice):
        self._theme_choice = choice if choice in themes.CHOICES else themes.DEFAULT
        self.settings.setValue("theme", self._theme_choice)
        if self._theme_choice in getattr(self, "theme_actions", {}):
            self.theme_actions[self._theme_choice].setChecked(True)
        self._apply_theme(QApplication.instance())

    # ================================================================== Listen: Source
    def _build_source_box(self):
        box = QGroupBox("Input source")
        g = QGridLayout(box)

        self.source_kind = QComboBox()
        self.source_kind.addItem("Audio input (mic / webpage loopback)", SOURCE_AUDIO)
        self.source_kind.addItem("SoapySDR hardware (RTL-SDR, HackRF, Airspy…)", SOURCE_SOAPY)
        self.source_kind.addItem("Simulated IQ (no hardware)", SOURCE_SIM)
        self.source_kind.currentIndexChanged.connect(self._source_kind_changed)

        self.input_device_combo = QComboBox(editable=True)
        self.input_device_combo.setInsertPolicy(QComboBox.NoInsert)
        self.input_device_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.input_device_combo.lineEdit().returnPressed.connect(self._connect_clicked)

        self.refresh_sources_btn = QPushButton("Refresh")
        self.refresh_sources_btn.clicked.connect(self._refresh_input_sources)

        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setObjectName("connectAction")
        self.connect_btn.setToolTip("Connect / disconnect (Ctrl+Return; Command+Return on macOS)")
        self.connect_btn.clicked.connect(self._connect_clicked)

        g.addWidget(QLabel("Source"), 0, 0)
        g.addWidget(self.source_kind, 0, 1, 1, 2)
        g.addWidget(self.connect_btn, 0, 3)

        g.addWidget(QLabel("Device"), 1, 0)
        g.addWidget(self.input_device_combo, 1, 1, 1, 2)
        g.addWidget(self.refresh_sources_btn, 1, 3)

        # Audio-specific options row
        self.audio_opts_widget = QWidget()
        ao = QHBoxLayout(self.audio_opts_widget)
        ao.setContentsMargins(0, 0, 0, 0)
        self.audio_channel_combo = QComboBox()
        self.audio_channel_combo.addItem("Mix (L+R)", "mix")
        self.audio_channel_combo.addItem("Left channel", "left")
        self.audio_channel_combo.addItem("Right channel", "right")
        self.audio_rate_combo = QComboBox()
        for lbl, val in AUDIO_SAMPLE_RATES:
            self.audio_rate_combo.addItem(lbl, val)
        ao.addWidget(QLabel("Channel"))
        ao.addWidget(self.audio_channel_combo)
        ao.addWidget(QLabel("Rate"))
        ao.addWidget(self.audio_rate_combo)
        ao.addStretch(1)
        g.addWidget(self.audio_opts_widget, 2, 1, 1, 3)

        # SDR-specific options row
        self.sdr_opts_widget = QWidget()
        so = QHBoxLayout(self.sdr_opts_widget)
        so.setContentsMargins(0, 0, 0, 0)
        self.sdr_rate_combo = QComboBox()
        for lbl, val in SDR_SAMPLE_RATES:
            self.sdr_rate_combo.addItem(lbl, val)
        self.sdr_agc = QCheckBox("AGC", checked=True)
        self.sdr_agc.toggled.connect(self._sdr_gain_changed)
        self.sdr_gain = QDoubleSpinBox(minimum=0.0, maximum=80.0, singleStep=1.0, value=20.0, suffix=" dB")
        self.sdr_gain.setKeyboardTracking(False)
        self.sdr_gain.setEnabled(False)
        self.sdr_gain.valueChanged.connect(self._sdr_gain_changed)
        self.sdr_direct_samp = QComboBox()
        self.sdr_direct_samp.addItem("Direct: Off", 0)
        self.sdr_direct_samp.addItem("Direct: I (1)", 1)
        self.sdr_direct_samp.addItem("Direct: Q (2, HF)", 2)
        self.sdr_direct_samp.setToolTip("RTL-SDR v3/v4 direct sampling for HF (< 28 MHz)")
        self.sdr_ppm = QDoubleSpinBox(minimum=-200.0, maximum=200.0, singleStep=1.0, value=0.0, suffix=" ppm")
        self.sdr_ppm.setKeyboardTracking(False)
        so.addWidget(self.sdr_rate_combo)
        so.addWidget(self.sdr_agc)
        so.addWidget(self.sdr_gain)
        so.addWidget(self.sdr_direct_samp)
        so.addWidget(self.sdr_ppm)
        so.addStretch(1)
        g.addWidget(self.sdr_opts_widget, 3, 1, 1, 3)

        self.smeter = QProgressBar(minimum=-127, maximum=-13, textVisible=True)
        self.smeter.setFormat("—")
        self.smeter.setValue(-127)
        g.addWidget(QLabel("Signal"), 4, 0)
        g.addWidget(self.smeter, 4, 1, 1, 3)
        g.setColumnStretch(1, 1)
        return box

    def _source_kind_changed(self, *_):
        kind = self.source_kind.currentData()
        self.audio_opts_widget.setVisible(kind == SOURCE_AUDIO)
        self.sdr_opts_widget.setVisible(kind in (SOURCE_SOAPY, SOURCE_SIM))
        self.sdr_agc.setVisible(kind == SOURCE_SOAPY)
        self.sdr_gain.setVisible(kind == SOURCE_SOAPY)
        self.sdr_direct_samp.setVisible(kind == SOURCE_SOAPY)
        self.sdr_ppm.setVisible(kind == SOURCE_SOAPY)
        self._refresh_input_sources()

    def _refresh_input_sources(self, select=None):
        kind = self.source_kind.currentData()
        current = select if isinstance(select, str) and select else self.input_device_combo.currentData()
        text_before = self.input_device_combo.currentText()
        self.input_device_combo.blockSignals(True)
        self.input_device_combo.clear()
        if kind == SOURCE_AUDIO:
            self.input_device_combo.setEditable(False)
            devs = list_input_devices()
            for key, label in devs:
                self.input_device_combo.addItem(label, key)
            if not devs:
                self.input_device_combo.addItem("(no audio input devices found)", "")
            idx = self.input_device_combo.findData(current) if current else -1
            if idx < 0 and devs:
                guess = guess_loopback_input(devs)
                idx = self.input_device_combo.findData(guess) if guess else 0
            self.input_device_combo.setCurrentIndex(max(0, idx))
        elif kind == SOURCE_SOAPY:
            self.input_device_combo.setEditable(True)
            mods = list_soapysdr_modules()
            self.input_device_combo.lineEdit().setPlaceholderText(
                "SoapySDR args, e.g. driver=rtlsdr, driver=airspyhf, driver=hackrf")
            self.input_device_combo.setToolTip(
                ("Loaded SoapySDR modules: %s\nPlug in an SDR and click Refresh, or type SoapySDR args."
                 % ", ".join(mods)) if mods else
                "Plug in an SDR and click Refresh, or type SoapySDR args (e.g. driver=rtlsdr).")
            devs = list_soapysdr_devices()
            for d in devs:
                self.input_device_combo.addItem("%s  [%s]" % (d["label"], d["args"]), d["args"])
            if not devs:
                if HAVE_SOAPYSDR:
                    loaded = (" (%s)" % ", ".join(mods)) if mods else ""
                    self.input_device_combo.addItem(
                        "(no SDR detected — plug in & click Refresh%s)" % loaded, "")
                    for example in ("driver=rtlsdr", "driver=airspyhf", "driver=airspy",
                                    "driver=hackrf", "driver=sdrplay"):
                        self.input_device_combo.addItem(example, example)
                else:
                    self.input_device_combo.addItem(
                        "(SoapySDR not installed — see docs/SOAPYSDR_SETUP.md)", "")
            idx = self.input_device_combo.findData(current) if current else -1
            if idx >= 0:
                self.input_device_combo.setCurrentIndex(idx)
            elif text_before and "=" in text_before:
                self.input_device_combo.setCurrentText(text_before)
        else:
            self.input_device_combo.setEditable(False)
            self.input_device_combo.addItem("Synthetic IQ test generator (1.5 kHz USB tone)", "iq")
        self.input_device_combo.blockSignals(False)

    def _sdr_gain_changed(self, *_):
        agc = self.sdr_agc.isChecked()
        self.sdr_gain.setEnabled(not agc)
        if self.radio.connected and self.radio.source and self.radio.source.kind == SOURCE_SOAPY:
            try:
                self.service.set_sdr_gain(gain=None if agc else self.sdr_gain.value(), agc=agc)
            except (ApiError, ValueError) as e:
                self.statusBar().showMessage(str(e), 5000)

    def _connect_clicked(self, *_):
        if self.radio.running or self.connect_btn.text() == "Disconnect":
            self.service.disconnect(reason="ui")
            return
        kind = self.source_kind.currentData()
        data = self.input_device_combo.currentData()
        text = self.input_device_combo.currentText().strip()
        if kind == SOURCE_SOAPY:
            if not HAVE_SOAPYSDR:
                QMessageBox.warning(
                    self, "SoapySDR not installed",
                    "SoapySDR Python bindings were not found (%s).\n\n"
                    "See docs/SOAPYSDR_SETUP.md for installation instructions." % soapysdr_error())
                return
            device = data if (data and text == self.input_device_combo.itemText(self.input_device_combo.currentIndex())) else text
            spec = SourceSpec(
                kind=SOURCE_SOAPY,
                device=device,
                sample_rate=int(self.sdr_rate_combo.currentData() or 0),
                gain=None if self.sdr_agc.isChecked() else float(self.sdr_gain.value()),
                agc=self.sdr_agc.isChecked(),
                ppm=float(self.sdr_ppm.value()),
                direct_sampling=int(self.sdr_direct_samp.currentData() or 0),
            )
        elif kind == SOURCE_AUDIO:
            spec = SourceSpec(
                kind=SOURCE_AUDIO,
                device=str(data or ""),
                sample_rate=int(self.audio_rate_combo.currentData() or 0),
                audio_channel=str(self.audio_channel_combo.currentData() or "mix"),
            )
        else:
            spec = SourceSpec(
                kind=SOURCE_SIM,
                device="iq",
                sample_rate=int(self.sdr_rate_combo.currentData() or 240_000),
            )
        try:
            self.service.connect(spec)
        except (ApiError, RuntimeError, ValueError) as error:
            self.statusBar().showMessage(str(error), 8000)

    # ================================================================== Tuning
    def _build_tune_box(self):
        box = QGroupBox("Tuning")
        v = QVBoxLayout(box)

        row = QHBoxLayout()
        self.freq = QDoubleSpinBox()
        self.freq.setDecimals(3)
        self.freq.setRange(MIN_FREQ_HZ / 1000.0, DEFAULT_MAX_FREQ_HZ / 1000.0)
        self.freq.setSuffix(" kHz")
        self.freq.setKeyboardTracking(False)
        self.freq.setAccelerated(True)
        self.freq.setButtonSymbols(QAbstractSpinBox.NoButtons)
        f = QFont(self.freq.font())
        f.setPointSize(f.pointSize() + 8)
        f.setBold(True)
        self.freq.setFont(f)
        self.freq.setMinimumWidth(220)
        self.freq.valueChanged.connect(self._freq_edited)
        btn_font = QFont(self.freq.font())
        btn_font.setBold(True)
        self.tune_down_btn = QPushButton("−")
        self.tune_down_btn.setFont(btn_font)
        self.tune_down_btn.setMinimumSize(46, 36)
        self.tune_down_btn.setAutoRepeat(True)
        self.tune_down_btn.setAccessibleName("Tune down")
        self.tune_down_btn.clicked.connect(lambda: self.freq.stepBy(-1))
        self.tune_up_btn = QPushButton("+")
        self.tune_up_btn.setFont(btn_font)
        self.tune_up_btn.setMinimumSize(46, 36)
        self.tune_up_btn.setAutoRepeat(True)
        self.tune_up_btn.setAccessibleName("Tune up")
        self.tune_up_btn.clicked.connect(lambda: self.freq.stepBy(1))
        self.step = QComboBox()
        for s in STEPS_HZ:
            self.step.addItem(("%d Hz" % s) if s < 1000 else ("%g kHz" % (s / 1000)), s)
        self.step.currentIndexChanged.connect(self._step_changed)
        row.addWidget(self.tune_down_btn)
        row.addWidget(self.freq, 1)
        row.addWidget(self.tune_up_btn)
        row.addWidget(QLabel("Step"))
        row.addWidget(self.step)
        v.addLayout(row)

        row = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_buttons = {}
        for name in MODES:
            b = QPushButton(name, checkable=True)
            b.setMinimumWidth(48)
            self.mode_group.addButton(b)
            self.mode_buttons[name] = b
            row.addWidget(b)
        self.mode_group.buttonClicked.connect(self._mode_clicked)
        row.addSpacing(12)
        row.addWidget(QLabel("Bandwidth"))
        self.passband = QSpinBox(minimum=100, maximum=250000, singleStep=100, suffix=" Hz")
        self.passband.setKeyboardTracking(False)
        self.passband.valueChanged.connect(self._passband_edited)
        row.addWidget(self.passband)
        row.addStretch(1)
        v.addLayout(row)
        v.addWidget(self._build_quick_tune())
        return box

    def _build_quick_tune(self):
        self.quick_tune_box = QWidget()
        self.quick_tune_box.setAccessibleName("Quick Tune")
        layout = QGridLayout(self.quick_tune_box)
        layout.setContentsMargins(0, 0, 0, 0)
        self.quick_tune_buttons = []
        for index in range(MAX_PRESETS):
            button = QPushButton()
            button.clicked.connect(lambda checked=False, b=button: self._quick_tune_clicked(b))
            layout.addWidget(button, index // 5, index % 5)
            button.hide()
            self.quick_tune_buttons.append(button)
        self.quick_tune_box.hide()
        return self.quick_tune_box

    def _quick_tune_clicked(self, button):
        khz = button.property("khz")
        mode = button.property("mode")
        try:
            if mode:
                self.service.tune(freq_hz=khz * 1000.0, mode=mode, passband=DEFAULT_PASSBAND[mode])
            else:
                self.service.tune(freq_hz=khz * 1000.0)
        except (ValueError, ApiError) as e:
            self.statusBar().showMessage(str(e), 5000)
            self._show_tune(self.radio.tune)

    def _parse_quick_tune(self, contents):
        entries = []
        problems = []
        for number, line in enumerate(contents.decode("utf-8-sig", errors="replace").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            label = parts[0] if parts else ""
            try:
                if len(parts) < 2 or not label:
                    raise ValueError("expected a name and frequency in kHz")
                khz = float(parts[1])
                if not math.isfinite(khz) or khz < MIN_FREQ_HZ / 1000:
                    raise ValueError("expected a name and frequency in kHz")
                mode = None
                if len(parts) >= 3 and parts[2]:
                    cand = parts[2].upper()
                    if cand not in MODES:
                        raise ValueError("unsupported mode %r" % parts[2])
                    mode = cand
            except ValueError as err:
                msg = "quicktune.txt line %d: %s" % (number, err)
                log.warning("%s", msg)
                problems.append(msg)
                continue
            entries.append((label[:10], khz, mode))
            if len(entries) == MAX_PRESETS:
                break
        return entries, problems

    def _format_quick_tune(self, entries):
        lines = []
        for label, khz, mode in entries:
            lines.append("%s, %g, %s\n" % (label, khz, mode) if mode else "%s, %g\n" % (label, khz))
        return PRESET_HEADER + "".join(lines)

    def _edit_quick_tune(self):
        self._reload_quick_tune()
        dlg = QDialog(self)
        dlg.setWindowTitle("Edit presets")
        dlg.resize(440, 320)
        layout = QVBoxLayout(dlg)
        table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels(["Name", "Freq (kHz)", "Mode"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(table)

        def _add_row(entry=None):
            r = table.rowCount()
            if r >= MAX_PRESETS:
                return
            table.insertRow(r)
            label, khz, mode = entry if entry is not None else ("", None, None)
            table.setItem(r, 0, QTableWidgetItem(label))
            table.setItem(r, 1, QTableWidgetItem(("%g" % khz) if khz is not None else ""))
            mode_cb = QComboBox()
            mode_cb.addItem("", "")
            for m in MODES:
                mode_cb.addItem(m, m)
            if mode:
                mode_cb.setCurrentText(mode)
            table.setCellWidget(r, 2, mode_cb)

        for entry in self._preset_entries:
            _add_row(entry)

        btns = QHBoxLayout()
        add_btn = QPushButton("Add")
        add_btn.clicked.connect(lambda: _add_row(None))
        del_btn = QPushButton("Remove")
        del_btn.clicked.connect(lambda: table.removeRow(table.currentRow()) if table.currentRow() >= 0 else None)
        btns.addWidget(add_btn)
        btns.addWidget(del_btn)
        btns.addStretch(1)
        layout.addLayout(btns)
        box = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        layout.addWidget(box)
        if dlg.exec() != QDialog.Accepted:
            return
        lines = []
        for r in range(table.rowCount()):
            name = (table.item(r, 0).text() if table.item(r, 0) else "").strip()
            khz = (table.item(r, 1).text() if table.item(r, 1) else "").strip()
            if not name and not khz:
                continue
            mode = table.cellWidget(r, 2).currentData() or ""
            parts = [name, khz]
            if mode:
                parts.append(mode)
            lines.append(", ".join(parts))
        entries, problems = self._parse_quick_tune("\n".join(lines).encode("utf-8"))
        if problems:
            QMessageBox.warning(self, "Edit presets", "\n".join(problems))
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_text(self._format_quick_tune(entries), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Edit presets", str(exc))
            return
        self._preset_file = None
        self._reload_quick_tune()

    def _import_quick_tune(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import presets", "", "Frequency files (*.txt *.csv);;All files (*)")
        if not path:
            return
        try:
            with open(path, "rb") as source:
                contents = source.read(MAX_PRESET_FILE_BYTES + 1)
        except OSError as exc:
            QMessageBox.warning(self, "Import presets", str(exc))
            return
        if len(contents) > MAX_PRESET_FILE_BYTES:
            QMessageBox.warning(self, "Import presets",
                                "Preset file exceeds %d bytes." % MAX_PRESET_FILE_BYTES)
            return
        entries, _ = self._parse_quick_tune(contents)
        if not entries:
            QMessageBox.warning(self, "Import presets", "No valid 'name, kHz' entries were found.")
            return
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_bytes(contents)
        except OSError as exc:
            QMessageBox.warning(self, "Import presets", str(exc))
            return
        self._preset_file = None
        self._reload_quick_tune()
        self.statusBar().showMessage("Imported %d preset%s" % (len(entries), "" if len(entries) == 1 else "s"), 5000)

    def _export_quick_tune(self):
        self._reload_quick_tune()
        if not self._preset_entries:
            QMessageBox.information(self, "Export presets", "There are no presets to export.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export presets", "quicktune.txt",
            "Frequency files (*.txt *.csv);;All files (*)")
        if not path:
            return
        try:
            text = (self._preset_file.decode("utf-8-sig", errors="replace")
                    if self._preset_file else self._format_quick_tune(self._preset_entries))
            Path(path).write_text(text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export presets", str(exc))
            return
        self.statusBar().showMessage("Presets exported to %s" % path, 5000)

    def _reload_quick_tune(self):
        try:
            with self._preset_path.open("rb") as presets:
                contents = presets.read(MAX_PRESET_FILE_BYTES + 1)
        except FileNotFoundError:
            contents = b""
        except OSError:
            return
        if contents == self._preset_file:
            return
        self._preset_file = contents
        if len(contents) > MAX_PRESET_FILE_BYTES:
            log.warning("quicktune.txt exceeds %d bytes", MAX_PRESET_FILE_BYTES)
            return
        entries, _ = self._parse_quick_tune(contents)
        self._preset_entries = entries
        for button, (label, khz, mode) in zip(self.quick_tune_buttons, entries):
            button.setText(label.replace("&", "&&"))
            button.setProperty("khz", khz)
            button.setProperty("mode", mode)
            tip = "%s · %g kHz" % (label, khz)
            if mode:
                tip += " · %s" % mode
            button.setToolTip(tip)
            button.show()
        for button in self.quick_tune_buttons[len(entries):]:
            button.hide()
        self.quick_tune_box.setVisible(bool(entries))

    def _build_waterfall(self):
        self.waterfall_view = WaterfallPanel(
            self.waterfall, lambda: self.radio.tune,
            lambda: (self.step.currentData() or 1000) / 1000.0,
            lambda: (self.data_sweetspot.value(), DATA_MODES[self.data_mode.currentText()],
                     self._data_active))
        self.waterfall_view.tune_requested.connect(self._freq_edited)
        return self.waterfall_view

    # ================================================================== Log
    def _build_log_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.log_view = QPlainTextEdit(readOnly=True, maximumBlockCount=MAX_LOG_LINES)
        self.log_view.setAccessibleName("Application log")
        layout.addWidget(self.log_view)
        export = QPushButton("Export log…")
        export.clicked.connect(self._export_log)
        layout.addWidget(export, alignment=Qt.AlignRight)
        return page

    def _refresh_log(self):
        batch = self._log_buffer.drain()
        if batch:
            self.log_view.appendPlainText(batch)

    def _export_log(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export log", "sdr-desktop-client.log",
                                              "Log files (*.log);;Text files (*.txt);;All files (*)")
        if path:
            self._refresh_log()
            try:
                Path(path).write_text(self.log_view.toPlainText() + "\n", encoding="utf-8")
            except OSError as e:
                QMessageBox.warning(self, "Export log", str(e))

    # ================================================================== Data (kept intact)
    def _build_data_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.data_mode = QComboBox()
        self.data_mode.addItems(list(DATA_MODES))
        self.data_mode.setAccessibleName("Digital mode")
        mode_label = QLabel("Mode")
        mode_label.setBuddy(self.data_mode)
        controls.addWidget(mode_label)
        controls.addWidget(self.data_mode)
        self.data_sweetspot = QDoubleSpinBox(decimals=1, singleStep=25, suffix=" Hz")
        self.data_sweetspot.setKeyboardTracking(False)
        self.data_sweetspot.setAccessibleName("Digital signal audio center")
        sweetspot_label = QLabel("Sweetspot")
        sweetspot_label.setBuddy(self.data_sweetspot)
        controls.addWidget(sweetspot_label)
        controls.addWidget(self.data_sweetspot)
        self.data_start = QPushButton("Start decoding")
        self.data_start.clicked.connect(self._toggle_data)
        controls.addWidget(self.data_start)
        controls.addStretch()
        layout.addLayout(controls)
        source_row = QHBoxLayout()
        self.data_source = QComboBox()
        self.data_source.addItems(["Receiver audio", "Audio file"])
        self.data_source.setAccessibleName("Decoder audio source")
        self.data_file = QLineEdit(readOnly=True, placeholderText="Choose an audio recording…")
        self.data_file.setAccessibleName("Audio recording path")
        self.data_choose_file = QPushButton("Choose…")
        self.data_choose_file.clicked.connect(self._choose_data_file)
        source_row.addWidget(self.data_source)
        source_row.addWidget(self.data_file, 1)
        source_row.addWidget(self.data_choose_file)
        layout.addLayout(source_row)
        squelch_row = QHBoxLayout()
        self.data_squelch = QCheckBox("Squelch", checked=True)
        self.data_threshold = QSpinBox(minimum=0, maximum=100, value=20)
        self.data_threshold.setKeyboardTracking(False)
        self.data_threshold.setAccessibleName("Decoder squelch threshold")
        squelch_row.addWidget(self.data_squelch)
        squelch_row.addWidget(self.data_threshold)
        squelch_row.addWidget(QLabel("Quality"))
        self.data_quality = QProgressBar(minimum=0, maximum=100, value=0)
        self.data_quality.setToolTip("Decoder quality, 0–100. Squelch suppresses text below the threshold.")
        squelch_row.addWidget(self.data_quality, 1)
        self.data_gate = QLabel("Closed")
        squelch_row.addWidget(self.data_gate)
        layout.addLayout(squelch_row)
        hint = QLabel("Connect an Audio Input (mic/loopback) or SoapySDR receiver on Listen. "
                      "Sweetspot is the signal's center in audio Hz; Shift+click a signal on "
                      "the SDR waterfall to align it there.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.data_status = QLabel("Decoding stopped")
        self.data_status.setWordWrap(True)
        layout.addWidget(self.data_status)
        self.data_text = QPlainTextEdit(readOnly=True, maximumBlockCount=2000)
        self.data_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.data_text.setAccessibleName("Decoded digital text")
        self.data_text.setPlaceholderText("Decoded text will appear here.")
        layout.addWidget(self.data_text, 1)
        clear = QPushButton("Clear text")
        clear.clicked.connect(self.data_text.clear)
        layout.addWidget(clear, alignment=Qt.AlignRight)
        self.data_mode.currentTextChanged.connect(self._data_mode_changed)
        self.data_source.currentIndexChanged.connect(self._data_source_changed)
        self.data_squelch.toggled.connect(self._data_squelch_changed)
        self.data_threshold.valueChanged.connect(self._data_squelch_changed)
        self._data_mode_changed()
        self._data_source_changed()
        return page

    def _data_mode_changed(self, *_):
        half = DATA_MODES[self.data_mode.currentText()] / 2
        self.data_sweetspot.setRange(half + 1, 3000 - half - 1)
        self.data_sweetspot.setEnabled(not self._data_active and self.data_mode.currentText() != "Auto (RSID)")

    def _data_source_changed(self, *_):
        file_input = self.data_source.currentIndex() == 1
        self.data_file.setEnabled(file_input and not self._data_active)
        self.data_choose_file.setEnabled(file_input and not self._data_active)

    def _choose_data_file(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Choose audio to decode", self.data_file.text(),
            "Audio recordings (*.wav *.m4a *.mp4 *.flac *.ogg *.mp3);;All files (*)")
        if filename:
            self.data_file.setText(filename)

    def _data_squelch_changed(self, *_):
        self.data_threshold.setEnabled(self.data_squelch.isChecked())
        self.data_gate.setText("Open" if not self.data_squelch.isChecked()
                               or self.data_quality.value() >= self.data_threshold.value() else "Closed")
        self.service.set_data_squelch(self.data_squelch.isChecked(), self.data_threshold.value())

    def _toggle_data(self):
        try:
            if self._data_active:
                self.service.stop_data()
            else:
                self.service.start_data(
                    self.data_mode.currentText(), self.data_sweetspot.value(),
                    squelch=self.data_squelch.isChecked(), threshold=self.data_threshold.value(),
                    source=self.data_file.text() if self.data_source.currentIndex() == 1 else None)
        except (ValueError, RuntimeError, OSError) as error:
            self.data_status.setText(str(error))

    def _append_data_text(self, text):
        cursor = self.data_text.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        for part in text.split("\b")[:-1]:
            cursor.insertText(part)
            cursor.deletePreviousChar()
        cursor.insertText(text.rsplit("\b", 1)[-1])
        excess = self.data_text.document().characterCount() - 200000
        if excess > 0:
            cursor.setPosition(0)
            cursor.setPosition(excess, cursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        self.data_text.moveCursor(cursor.MoveOperation.End)

    # ================================================================== FLAMP (kept intact)
    def _build_flamp_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        hint = QLabel("Files received through Data appear here. Valid blocks are retained across "
                      "repeats while the app is open, so later transmissions can fill missing blocks.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        folder_row = QHBoxLayout()
        self.flamp_directory = QLineEdit()
        self.flamp_directory.setAccessibleName("FLAMP receive folder")
        self.flamp_directory.editingFinished.connect(self._configure_flamp)
        choose = QPushButton("Choose folder…")
        choose.clicked.connect(self._choose_flamp_folder)
        folder_row.addWidget(self.flamp_directory, 1)
        folder_row.addWidget(choose)
        layout.addLayout(folder_row)
        self.flamp_auto_save = QCheckBox("Automatically save completed files", checked=True)
        self.flamp_auto_save.toggled.connect(self._configure_flamp)
        layout.addWidget(self.flamp_auto_save)
        self.flamp_table = QTableWidget(0, 5)
        self.flamp_table.setHorizontalHeaderLabels(["File", "Blocks", "Missing", "Status", "ID"])
        self.flamp_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.flamp_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.flamp_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.flamp_table.verticalHeader().hide()
        self.flamp_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.flamp_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.flamp_table.itemSelectionChanged.connect(self._flamp_selection_changed)
        layout.addWidget(self.flamp_table, 1)
        self.flamp_details = QLabel("No FLAMP transfers received")
        self.flamp_details.setTextFormat(Qt.PlainText)
        self.flamp_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.flamp_details.setWordWrap(True)
        layout.addWidget(self.flamp_details)
        self.flamp_status = QLabel("")
        self.flamp_status.setTextFormat(Qt.PlainText)
        self.flamp_status.setWordWrap(True)
        layout.addWidget(self.flamp_status)
        row = QHBoxLayout()
        self.flamp_save = QPushButton("Save selected")
        self.flamp_save.setEnabled(False)
        self.flamp_save.clicked.connect(self._save_flamp)
        self.flamp_clear = QPushButton("Clear selected transfer")
        self.flamp_clear.setEnabled(False)
        self.flamp_clear.clicked.connect(self._clear_flamp)
        row.addWidget(self.flamp_save)
        row.addWidget(self.flamp_clear)
        row.addStretch()
        layout.addLayout(row)
        return page

    def _configure_flamp(self, *_):
        try:
            self.service.configure_flamp(self.flamp_directory.text(), self.flamp_auto_save.isChecked())
            return True
        except (ValueError, RuntimeError) as error:
            self.flamp_status.setText(str(error))
            return False

    def _choose_flamp_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "FLAMP receive folder", self.flamp_directory.text())
        if folder:
            self.flamp_directory.setText(folder)
            self._configure_flamp()

    def _selected_flamp(self):
        row = self.flamp_table.currentRow()
        return self._flamp_transfers[row] if 0 <= row < len(self._flamp_transfers) else None

    def _flamp_selection_changed(self):
        transfer = self._selected_flamp()
        self.flamp_save.setEnabled(bool(transfer and transfer["ready"]))
        self.flamp_clear.setEnabled(transfer is not None)
        if transfer:
            detail = "%s · %s" % (transfer["filename"], transfer["status"])
            if transfer["sender"]:
                detail += "\nFrom " + transfer["sender"]
            if transfer["missing"]:
                detail += "\nMissing blocks: " + transfer["missing"]
            if transfer["path"]:
                detail += "\n" + transfer["path"]
            self.flamp_details.setText(detail)
        else:
            self.flamp_details.setText("No FLAMP transfer selected")

    def _show_flamp_transfers(self, transfers):
        previous = self._selected_flamp()
        identifier = previous["id"] if previous else None
        self._flamp_transfers = transfers
        self.flamp_table.blockSignals(True)
        self.flamp_table.setRowCount(len(transfers))
        for row, transfer in enumerate(transfers):
            total = "?" if transfer["total"] is None else str(transfer["total"])
            values = [transfer["filename"], "%d / %s" % (transfer["received"], total),
                      transfer["missing"], transfer["status"], transfer["id"]]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.flamp_table.setItem(row, column, item)
            if transfer["id"] == identifier:
                self.flamp_table.selectRow(row)
        if transfers and self.flamp_table.currentRow() < 0:
            self.flamp_table.selectRow(0)
        self.flamp_table.blockSignals(False)
        self._flamp_selection_changed()

    def _save_flamp(self):
        transfer = self._selected_flamp()
        if transfer and self._configure_flamp():
            self.service.save_flamp(transfer["id"])

    def _clear_flamp(self):
        transfer = self._selected_flamp()
        if transfer:
            self.service.clear_flamp(transfer["id"])

    # ================================================================== Audio output & Recording
    def _build_audio_box(self):
        box = QGroupBox("Audio output device (virtual cable / monitor speakers)")
        g = QGridLayout(box)
        self.audio_enable = QCheckBox("Play to")
        self.audio_enable.setToolTip("Caution: leave off or use headphones when capturing from a microphone to avoid feedback.")
        self.audio_enable.toggled.connect(self._audio_toggled)
        self.device_combo = QComboBox()
        self.device_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device_combo.currentIndexChanged.connect(self._device_changed)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh_devices)
        self.volume = QSlider(Qt.Horizontal, minimum=0, maximum=200, value=100)
        self.volume.setToolTip("Output gain (100% = unity)")
        self.volume.sliderReleased.connect(self._volume_changed)
        self.volume_label = QLabel("100%")
        self.volume.valueChanged.connect(lambda v: self.volume_label.setText("%d%%" % v))
        self.audio_stats = QLabel("")
        self.audio_stats.setObjectName("subtleText")
        g.addWidget(self.audio_enable, 0, 0)
        g.addWidget(self.device_combo, 0, 1)
        g.addWidget(refresh, 0, 2)
        if sys.platform.startswith("linux") and shutil.which("pactl"):
            mk = QPushButton("Create 'SDRClient' virtual cable")
            mk.clicked.connect(self._create_pulse_sink)
            g.addWidget(mk, 3, 1, 1, 2)
        g.addWidget(QLabel("Gain"), 1, 0)
        g.addWidget(self.volume, 1, 1)
        g.addWidget(self.volume_label, 1, 2)
        g.addWidget(self.audio_stats, 2, 1, 1, 2)
        self.audio_enable2 = QCheckBox("Also play to")
        self.audio_enable2.toggled.connect(lambda on: self._audio_toggled(on, output=2))
        self.device_combo2 = QComboBox()
        self.device_combo2.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device_combo2.currentIndexChanged.connect(lambda *_: self._device_changed(output=2))
        self.volume2 = QSlider(Qt.Horizontal, minimum=0, maximum=200, value=100)
        self.volume2.sliderReleased.connect(lambda: self._volume_changed(output=2))
        self.volume_label2 = QLabel("100%")
        self.volume2.valueChanged.connect(lambda v: self.volume_label2.setText("%d%%" % v))
        self.audio_stats2 = QLabel("")
        self.audio_stats2.setObjectName("subtleText")
        g.addWidget(self.audio_enable2, 4, 0)
        g.addWidget(self.device_combo2, 4, 1, 1, 2)
        g.addWidget(QLabel("Gain"), 5, 0)
        g.addWidget(self.volume2, 5, 1)
        g.addWidget(self.volume_label2, 5, 2)
        g.addWidget(self.audio_stats2, 6, 1, 1, 2)
        g.setColumnStretch(1, 1)
        return box

    def _build_record_box(self):
        box = QGroupBox("Record to file")
        g = QGridLayout(box)
        self.rec_format = QComboBox()
        self.rec_format.addItem("WAV (16-bit PCM, native rate)", ".wav")
        self.rec_format.addItem("M4A (AAC in MP4 container)", ".m4a")
        self.rec_format.addItem("MP4 (AAC, .mp4 extension)", ".mp4")
        if not HAVE_PYAV:
            for i in (1, 2):
                item = self.rec_format.model().item(i)
                item.setEnabled(False)
                item.setToolTip("Install PyAV: pip install av")
        self.rec_dir = QLineEdit()
        self.rec_dir.editingFinished.connect(self._rec_dir_changed)
        browse = QPushButton("Choose…")
        browse.clicked.connect(self._choose_dir)
        self.rec_btn = QPushButton("● Record")
        self.rec_btn.setMinimumWidth(100)
        self.rec_btn.setObjectName("recordAction")
        self.rec_btn.setCheckable(True)
        self.rec_btn.toggled.connect(self._record_toggled)
        self.rec_label = QLabel("Ready to record")
        self.rec_label.setWordWrap(True)
        self.rec_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        g.addWidget(QLabel("Format"), 0, 0)
        g.addWidget(self.rec_format, 0, 1, 1, 2)
        g.addWidget(QLabel("Folder"), 1, 0)
        g.addWidget(self.rec_dir, 1, 1)
        folder_actions = QHBoxLayout()
        folder_actions.addWidget(browse)
        reveal = QPushButton("Open")
        reveal.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(
            os.path.abspath(os.path.expanduser(self.rec_dir.text())))))
        folder_actions.addWidget(reveal)
        g.addLayout(folder_actions, 1, 2)
        g.addWidget(self.rec_btn, 2, 0)
        g.addWidget(self.rec_label, 2, 1, 1, 2)
        g.setColumnStretch(1, 1)
        return box

    # ================================================================== Automation (kept intact)
    def _build_rigctl_box(self):
        box = QGroupBox("Hamlib rigctld (CAT control for WSJT-X, fldigi, JS8Call …)")
        g = QGridLayout(box)
        self.rig_enable = QCheckBox("Enable")
        self.rig_enable.toggled.connect(self._toggle_rigctld)
        self.rig_addr = QComboBox(editable=True)
        self.rig_addr.addItems(["127.0.0.1", "0.0.0.0", "::1"])
        self.rig_port = QSpinBox(minimum=1, maximum=65535, value=4532)
        self.rig_status = QLabel("Off")
        hint = QLabel("In the client choose rig 'Hamlib NET rigctl' (model 2), "
                      "address 127.0.0.1:<port>.")
        hint.setWordWrap(True)
        hint.setObjectName("subtleText")
        g.addWidget(self.rig_enable, 0, 0)
        g.addWidget(QLabel("Address"), 0, 1)
        g.addWidget(self.rig_addr, 0, 2)
        g.addWidget(QLabel("Port"), 0, 3)
        g.addWidget(self.rig_port, 0, 4)
        g.addWidget(self.rig_status, 1, 0, 1, 5)
        g.addWidget(hint, 2, 0, 1, 5)
        return box

    def _build_api_box(self):
        box = QGroupBox("HTTP/JSON Remote Control API")
        g = QGridLayout(box)
        self.api_enable = QCheckBox("API on 127.0.0.1, port")
        self.api_enable.setToolTip("HTTP/JSON API for schedulers and scripts; see docs/API.md")
        self.api_enable.toggled.connect(self._toggle_api)
        self.api_port = QSpinBox(minimum=1, maximum=65535, value=API_DEFAULT_PORT)
        self.api_token = QLineEdit(echoMode=QLineEdit.Password, placeholderText="token (optional)")
        self.api_status = QLabel("Off")
        g.addWidget(self.api_enable, 0, 0, 1, 2)
        g.addWidget(self.api_port, 0, 2)
        g.addWidget(self.api_token, 0, 3, 1, 3)
        g.addWidget(self.api_status, 1, 0, 1, 6)
        return box

    # ================================================================== settings
    def _load_settings(self):
        s = self.settings
        mode = s.value("data_mode", "Auto (RSID)")
        self.data_mode.setCurrentText(mode if mode in DATA_MODES else "Auto (RSID)")
        self.data_sweetspot.setValue(s.value("data_sweetspot_hz", 1500, type=float))
        self.data_squelch.setChecked(s.value("data_squelch", True, type=bool))
        self.data_threshold.setValue(s.value("data_threshold", 20, type=int))
        default_flamp = str(Path(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation))
                            / "SDRClient" / "Received")
        self.flamp_directory.setText(s.value("flamp_directory", default_flamp))
        self.flamp_auto_save.setChecked(s.value("flamp_auto_save", True, type=bool))
        self._configure_flamp()

        saved_kind = s.value("source_kind", SOURCE_AUDIO)
        idx = self.source_kind.findData(saved_kind)
        self.source_kind.setCurrentIndex(max(0, idx))
        self._source_kind_changed()
        saved_dev = s.value("input_device", "")
        if saved_dev:
            self._refresh_input_sources(select=saved_dev)
        self.sdr_agc.setChecked(s.value("sdr_agc", True, type=bool))
        self.sdr_gain.setValue(s.value("sdr_gain", 20.0, type=float))
        self.sdr_gain.setEnabled(not self.sdr_agc.isChecked())
        self.sdr_ppm.setValue(s.value("sdr_ppm", 0.0, type=float))
        ds_idx = self.sdr_direct_samp.findData(s.value("sdr_direct_samp", 0, type=int))
        self.sdr_direct_samp.setCurrentIndex(max(0, ds_idx))

        mode = s.value("mode", "USB")
        mode = mode if mode in MODES else "USB"
        pb = s.value("passband", DEFAULT_PASSBAND[mode], type=int)
        self.service.tune(mode=mode, passband=pb)
        self.service.tune(freq_hz=s.value("freq_hz", 7_074_000, type=int))
        self._show_tune(self.radio.tune)

        idx = self.step.findData(s.value("step", 1000, type=int))
        self.step.setCurrentIndex(idx if idx >= 0 else 3)
        self._step_changed()
        self._refresh_devices(select=s.value("audio_device", ""), select2=s.value("audio_device2", ""))
        self.volume2.setValue(s.value("volume2", 100, type=int))
        self.volume.setValue(s.value("volume", 100, type=int))
        i = self.rec_format.findData(s.value("rec_format", ".wav"))
        self.rec_format.setCurrentIndex(i if i >= 0 and self.rec_format.model().item(i).isEnabled() else 0)
        self.rec_dir.setText(s.value("rec_dir", default_record_dir()))
        self._rec_dir_changed()

        self.api_port.setValue(s.value("api_port", API_DEFAULT_PORT, type=int))
        self.api_token.setText(s.value("api_token", ""))
        self.api_enable.blockSignals(True)
        self.api_enable.setChecked(s.value("api_enable", True, type=bool))
        self.api_enable.blockSignals(False)
        self.rig_addr.setCurrentText(s.value("rig_addr", "127.0.0.1"))
        self.rig_port.setValue(s.value("rig_port", 4532, type=int))
        self.rig_enable.blockSignals(True)
        self.rig_enable.setChecked(s.value("rig_enable", True, type=bool))
        self.rig_enable.blockSignals(False)

        geo = s.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        if s.value("layout_version", 0, type=int) < LAYOUT_VERSION:
            self.resize(*DEFAULT_WINDOW_SIZE)
        self.waterfall_view.load(s.value("waterfall_enabled", True, type=bool),
                                 s.value("waterfall_speed", DEFAULT_SPEED, type=int),
                                 s.value("waterfall_auto_levels", True, type=bool),
                                 s.value("waterfall_floor_dbm", -120, type=int),
                                 s.value("waterfall_ceiling_dbm", -30, type=int))
        if s.value("audio_enable", False, type=bool) and self.device_combo.currentData():
            self.audio_enable.setChecked(True)
        if s.value("audio_enable2", False, type=bool) and self.device_combo2.currentData():
            self.audio_enable2.setChecked(True)

    def _save_settings(self):
        s = self.settings
        s.setValue("data_mode", self.data_mode.currentText())
        s.setValue("data_sweetspot_hz", self.data_sweetspot.value())
        s.setValue("data_squelch", self.data_squelch.isChecked())
        s.setValue("data_threshold", self.data_threshold.value())
        s.setValue("flamp_directory", self.flamp_directory.text())
        s.setValue("flamp_auto_save", self.flamp_auto_save.isChecked())
        s.setValue("source_kind", self.source_kind.currentData())
        s.setValue("input_device", self.input_device_combo.currentData() or self.input_device_combo.currentText())
        s.setValue("sdr_agc", self.sdr_agc.isChecked())
        s.setValue("sdr_gain", self.sdr_gain.value())
        s.setValue("sdr_ppm", self.sdr_ppm.value())
        s.setValue("sdr_direct_samp", self.sdr_direct_samp.currentData())
        st = self.radio.tune
        s.setValue("freq_hz", st.freq_hz)
        s.setValue("mode", st.mode)
        s.setValue("passband", st.passband)
        s.setValue("step", self.step.currentData())
        s.setValue("audio_device", self.device_combo.currentData() or "")
        s.setValue("audio_enable", self.audio_enable.isChecked())
        s.setValue("volume", self.volume.value())
        s.setValue("audio_device2", self.device_combo2.currentData() or "")
        s.setValue("audio_enable2", self.audio_enable2.isChecked())
        s.setValue("volume2", self.volume2.value())
        s.setValue("rec_format", self.rec_format.currentData())
        s.setValue("rec_dir", self.rec_dir.text())
        s.setValue("rig_enable", self.rig_enable.isChecked())
        s.setValue("rig_addr", self.rig_addr.currentText())
        s.setValue("rig_port", self.rig_port.value())
        s.setValue("api_enable", self.api_enable.isChecked())
        s.setValue("api_port", self.api_port.value())
        s.setValue("api_token", self.api_token.text())
        s.setValue("waterfall_enabled", self.waterfall_view.isChecked())
        s.setValue("waterfall_speed", self.waterfall_view.speed.currentData())
        s.setValue("waterfall_auto_levels", self.waterfall_view.auto_levels.isChecked())
        s.setValue("waterfall_floor_dbm", self.waterfall_view.floor.value())
        s.setValue("waterfall_ceiling_dbm", self.waterfall_view.ceiling.value())
        s.setValue("theme", self._theme_choice)
        s.setValue("geometry", self.saveGeometry())
        s.setValue("layout_version", LAYOUT_VERSION)

    # ================================================================== tuning helpers
    def _show_tune(self, st):
        for w in (self.freq, self.passband):
            w.blockSignals(True)
        self.freq.setValue(st.freq_hz / 1000.0)
        self.passband.setValue(st.passband)
        self.mode_buttons[st.mode].setChecked(True)
        for w in (self.freq, self.passband):
            w.blockSignals(False)

    def _step_changed(self, *_):
        step_hz = self.step.currentData() or 1000
        self.freq.setSingleStep(step_hz / 1000.0)

    @Slot(float)
    def _freq_edited(self, khz):
        try:
            self.service.tune(freq_hz=khz * 1000.0)
        except (ValueError, ApiError) as e:
            self.statusBar().showMessage(str(e), 5000)
            self._show_tune(self.radio.tune)

    def _mode_clicked(self, button):
        mode = button.text()
        self.service.tune(mode=mode, passband=DEFAULT_PASSBAND[mode])
        self._show_tune(self.radio.tune)

    @Slot(int)
    def _passband_edited(self, hz):
        self.service.tune(mode=self.radio.tune.mode, passband=hz)

    # ================================================================== audio output helpers
    def _refresh_devices(self, select=None, select2=None):
        devices = list_output_devices()
        for combo, selection in ((self.device_combo, select), (self.device_combo2, select2)):
            current = selection if isinstance(selection, str) and selection else combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for key, label in devices:
                combo.addItem(label, key)
            if not devices:
                combo.addItem("(no output devices found)", None)
            idx = combo.findData(current) if current else -1
            if idx < 0:
                guess = guess_virtual_cable(devices) if combo is self.device_combo else None
                idx = combo.findData(guess) if guess else 0
            combo.setCurrentIndex(max(idx, 0))
            combo.blockSignals(False)

    def _audio_controls(self, output):
        return ((self.audio_enable, self.device_combo, self.volume, self.audio_stats)
                if output == 1 else
                (self.audio_enable2, self.device_combo2, self.volume2, self.audio_stats2))

    @Slot(bool)
    def _audio_toggled(self, on, output=1):
        enable, combo, volume, stats = self._audio_controls(output)
        key = combo.currentData() if on else None
        if on and not key:
            enable.setChecked(False)
            return
        try:
            self.service.set_audio_output(key, volume.value() / 100.0, output=output)
        except Exception as e:
            QMessageBox.warning(self, "Audio device", str(e))
            enable.blockSignals(True)
            enable.setChecked(False)
            enable.blockSignals(False)
            stats.setText("")

    def _create_pulse_sink(self, *_):
        try:
            sink, _ = create_virtual_cable("SDRClient")
        except Exception as e:
            QMessageBox.warning(self, "Virtual cable", str(e))
            return
        self._refresh_devices(select=PULSE_PREFIX + sink)
        self._device_changed()
        QMessageBox.information(
            self, "Virtual cable",
            "Created sink '%s' and input source '%s-RX'." % (sink, sink))

    def _device_changed(self, *_, output=1):
        if self._audio_controls(output)[0].isChecked():
            self._audio_toggled(True, output=output)

    def _volume_changed(self, *_, output=1):
        self.service.set_audio_gain(self._audio_controls(output)[2].value() / 100.0, output=output)

    # ================================================================== recording helpers
    def _choose_dir(self, *_):
        d = QFileDialog.getExistingDirectory(self, "Recording folder", self.rec_dir.text())
        if d:
            self.rec_dir.setText(d)
            self._rec_dir_changed()

    def _rec_dir_changed(self, *_):
        self.service.record_dir = self.rec_dir.text().strip() or default_record_dir()

    @Slot(bool)
    def _record_toggled(self, on):
        self._set_rec_button(not on)
        if not on:
            try:
                self.service.stop_recording(reason="ui")
            except (ApiError, OSError, RuntimeError) as error:
                self.statusBar().showMessage(str(error), 8000)
            return
        st = self.radio.tune
        name = default_recording_name(st.freq_hz, st.mode, self.rec_format.currentData())
        try:
            self._rec_dir_changed()
            self.service.start_recording(path=os.path.join(self.service.record_dir, name),
                                         formats=(".wav", ".m4a", ".mp4"))
        except (ApiError, OSError, ValueError, RuntimeError) as e:
            QMessageBox.warning(self, "Record", str(e))

    def _set_rec_button(self, active):
        self.rec_btn.blockSignals(True)
        self.rec_btn.setChecked(active)
        self.rec_btn.setText("■ Stop" if active else "● Record")
        self.rec_btn.blockSignals(False)
        self.rec_format.setEnabled(not active)
        self.rec_dir.setEnabled(not active)

    # ================================================================== API & rigctld
    @Slot(bool)
    def _toggle_api(self, on):
        if self.api is not None:
            self.api.stop()
            self.api = None
        self.api_port.setEnabled(not on)
        self.api_token.setEnabled(not on)
        if not on:
            self.api_status.setText("Off")
            return
        try:
            self.api = ApiServer(self.service, "127.0.0.1", self.api_port.value(),
                                 self.api_token.text().strip() or None)
            self.api.start()
        except (OSError, ValueError) as e:
            self.api = None
            self.api_status.setText("Could not start: %s" % e)
            self.api_enable.blockSignals(True)
            self.api_enable.setChecked(False)
            self.api_enable.blockSignals(False)
            self.api_port.setEnabled(True)
            self.api_token.setEnabled(True)
            return
        self.api_status.setText("Listening on %s%s" % (self.api.url, "  (token required)" if self.api.token else ""))

    @Slot(bool)
    def _toggle_rigctld(self, on):
        if self.rigctld is not None:
            self.rigctld.stop()
            self.rigctld = None
        self.rig_addr.setEnabled(not on)
        self.rig_port.setEnabled(not on)
        if not on:
            self.rig_status.setText("Off")
            return
        try:
            self.rigctld = RigctldServer(self.radio, self.rig_addr.currentText().strip(),
                                         self.rig_port.value(), on_activity=self._rig_activity, service=self.service)
            self.rigctld.start()
        except OSError as e:
            self.rigctld = None
            self.rig_status.setText("Could not listen: %s" % e)
            self.rig_enable.blockSignals(True)
            self.rig_enable.setChecked(False)
            self.rig_enable.blockSignals(False)
            self.rig_addr.setEnabled(True)
            self.rig_port.setEnabled(True)
            return
        self._rig_activity("clients", (0, None, False))

    def _rig_activity(self, kind, payload):
        self.bridge.event.emit("rig_" + kind, payload)

    # ================================================================== events (GUI thread)
    @Slot(str, object)
    def _on_event(self, kind, payload):
        if kind == "flamp_transfers":
            self._show_flamp_transfers(payload)
        elif kind == "flamp_status":
            self.flamp_status.setText(payload)
        elif kind == "flamp_config":
            for w in (self.flamp_directory, self.flamp_auto_save):
                w.blockSignals(True)
            if payload.get("directory") is not None:
                self.flamp_directory.setText(payload["directory"])
            if payload.get("auto_save") is not None:
                self.flamp_auto_save.setChecked(bool(payload["auto_save"]))
            for w in (self.flamp_directory, self.flamp_auto_save):
                w.blockSignals(False)
        elif kind == "data_squelch":
            for w in (self.data_squelch, self.data_threshold):
                w.blockSignals(True)
            self.data_squelch.setChecked(bool(payload["squelch"]))
            self.data_threshold.setValue(int(payload["threshold"]))
            for w in (self.data_squelch, self.data_threshold):
                w.blockSignals(False)
            self.data_threshold.setEnabled(self.data_squelch.isChecked())
            self.data_gate.setText("Open" if not self.data_squelch.isChecked()
                                   or self.data_quality.value() >= self.data_threshold.value() else "Closed")
        elif kind in ("data_state", "data_text", "data_quality"):
            session = payload["session"]
            if session < self._data_session:
                return
            self._data_session = session
            if kind == "data_text":
                self._append_data_text(payload["text"])
            elif kind == "data_quality":
                self.data_quality.setValue(round(payload["value"]))
                self.data_gate.setText("Open" if not self.data_squelch.isChecked()
                                       or self.data_quality.value() >= self.data_threshold.value() else "Closed")
            else:
                self._data_active = payload["active"]
                if self._data_active:
                    mode_name = payload.get("mode")
                    if mode_name in DATA_MODES and self.data_mode.currentText() != mode_name:
                        self.data_mode.blockSignals(True)
                        self.data_mode.setCurrentText(mode_name)
                        self.data_mode.blockSignals(False)
                    if "sweetspot_hz" in payload:
                        self.data_sweetspot.blockSignals(True)
                        self.data_sweetspot.setValue(payload["sweetspot_hz"])
                        self.data_sweetspot.blockSignals(False)
                self.data_start.setText("Stop decoding" if self._data_active else "Start decoding")
                self.data_mode.setEnabled(not self._data_active)
                self._data_mode_changed()
                self.data_source.setEnabled(not self._data_active)
                self._data_source_changed()
                if not self._data_active:
                    self.data_quality.setValue(0)
                    self.data_gate.setText("Closed" if self.data_squelch.isChecked() else "Open")
                self.data_status.setText(payload["message"])
        elif kind == "tune":
            st, source = payload
            self._show_tune(st)
            self.waterfall.follow_tuning(st.freq_hz / 1000.0)
            if source == "rigctl":
                self.statusBar().showMessage("rigctl: %.3f kHz %s %d Hz"
                                             % (st.freq_hz / 1e3, st.mode, st.passband), 3000)
        elif kind == "status":
            text, level = payload
            self.statusBar().showMessage(text)
            if level == "error":
                self.state_badge.setToolTip(text)
        elif kind == "recording":
            if payload and payload.get("active"):
                self._set_rec_button(True)
                self._rec_started = time.monotonic()
                self.rec_label.setText(os.path.basename(payload["path"]))
            else:
                self._set_rec_button(False)
                self._rec_started = None
                self.rec_label.setText("Ready to record")
        elif kind == "state":
            state = payload[0]
            self._set_state_badge(state, payload[1])
            idle = state in ("idle", "failed")
            self.connect_btn.setText("Connect" if idle else "Disconnect")
            self.source_kind.setEnabled(idle)
            self.input_device_combo.setEnabled(idle)
            if idle:
                self.source_status_label.setText("")
        elif kind == "connected":
            if payload and self.radio.source is not None:
                self.source_status_label.setText(self.radio.source.label())
            elif not payload:
                self.smeter.setValue(-127)
                self.smeter.setFormat("—")
        elif kind == "smeter":
            dbm = float(payload)
            self.smeter.setValue(int(max(-127, min(-13, dbm))))
            self.smeter.setFormat("%s   %.0f dBm" % (s_units(dbm), dbm))
        elif kind == "limits":
            lo, hi = payload
            self.freq.blockSignals(True)
            self.freq.setRange(lo / 1000.0, hi / 1000.0)
            self.freq.blockSignals(False)
        elif kind == "audio_output":
            enable = self._audio_controls(payload["output"])[0]
            enable.blockSignals(True)
            enable.setChecked(payload["enabled"])
            enable.blockSignals(False)
        elif kind == "rig_clients":
            n = payload[0]
            if self.rigctld is not None:
                self.rig_status.setText("Listening on %s:%d — %d client%s"
                                        % (self.rigctld.host, self.rigctld.port, n, "" if n == 1 else "s"))

    def _tick(self, *_):
        self._reload_quick_tune()
        self._refresh_log()
        secs = self.radio.recording_seconds()
        if secs is not None and self._rec_started is not None:
            wall = time.monotonic() - self._rec_started
            self.rec_label.setText("Recording  %02d:%02d:%02d" % (wall // 3600, wall % 3600 // 60, wall % 60)
                                   + ("" if self.radio.connected else "  (waiting for audio)"))
        for output in (1, 2):
            enable, _, _, label = self._audio_controls(output)
            stats = self.radio.audio_stats(output=output)
            if stats:
                label.setText("buffer %.0f ms   clock trim %+.0f ppm   underruns %d"
                              % (stats["buffer_ms"], stats["trim_ppm"], stats["underruns"]))
            elif not enable.isChecked():
                label.setText("")

    def closeEvent(self, ev):
        self._save_settings()
        self.waterfall.shutdown()
        if self.api is not None:
            self.api.stop()
        if self.rigctld is not None:
            self.rigctld.stop()
        self.service.shutdown()
        logging.getLogger().removeHandler(self._log_buffer)
        ev.accept()


def run(argv=None):
    app = QApplication(argv or sys.argv)
    app.setApplicationName("SDR Desktop Client")
    app.setOrganizationName("SDR-Desktop-Client")
    win = MainWindow()
    win.show()
    return app.exec()
