# SPDX-License-Identifier: GPL-3.0-or-later
"""Qt-free local FFT waterfall controller for SDR IQ streams.

Feeds `WaterfallCanvas` / `WaterfallPanel` in `waterfall_view.py` with the same
snapshot / axis / zoom / pan / levels interface as the original Kiwi waterfall,
computed locally from the SDR's complex IQ stream via NumPy FFT.
"""

from dataclasses import dataclass
import math
import threading
import time

import numpy as np

# Waterfall line rate options (lines per second)
SPEEDS = {
    1: "1/s",
    2: "2/s",
    5: "5/s",
    10: "10/s",
    15: "15/s",
}
DEFAULT_SPEED = 10

WATERFALL_BINS = 1024
WATERFALL_ROWS = 240
FFT_SIZE = 2048
MAX_ZOOM = 8


def _make_color_table():
    """256-entry ARGB uint32 palette (black -> deep blue -> cyan -> green -> yellow -> red -> white)."""
    stops = [
        (0,   (0,   0,   0)),
        (32,  (0,   0,  80)),
        (80,  (0,  40, 180)),
        (128, (0, 180, 220)),
        (170, (40, 230,  80)),
        (210, (240, 230,  0)),
        (240, (255,  80,  0)),
        (255, (255, 255, 255)),
    ]
    table = []
    for i in range(256):
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if p0 <= i <= p1:
                t = (i - p0) / max(1, p1 - p0)
                r = int(round(c0[0] + t * (c1[0] - c0[0])))
                g = int(round(c0[1] + t * (c1[1] - c0[1])))
                b = int(round(c0[2] + t * (c1[2] - c0[2])))
                table.append((0xFF << 24) | (r << 16) | (g << 8) | b)
                break
    return table


COLOR_TABLE = _make_color_table()


@dataclass(frozen=True)
class WaterfallAxis:
    start_khz: float
    end_khz: float
    bins: int = WATERFALL_BINS

    @property
    def span_khz(self):
        return max(0.0, self.end_khz - self.start_khz)

    def fraction(self, khz):
        span = self.span_khz
        if span <= 0:
            return 0.5
        return (khz - self.start_khz) / span

    def khz_at(self, frac):
        return self.start_khz + float(frac) * self.span_khz

    def tune_target(self, frac, step_khz):
        khz = self.khz_at(frac)
        if step_khz and step_khz > 0:
            khz = round(khz / step_khz) * step_khz
        return round(khz * 1000.0) / 1000.0


@dataclass
class Viewport:
    zoom: int = 0
    center_khz: float = 0.0


class WaterfallController:
    """Computes and stores rolling FFT waterfall lines from local IQ blocks."""

    def __init__(self, rows=WATERFALL_ROWS, bins=WATERFALL_BINS):
        self._lock = threading.Lock()
        self._rows = int(rows)
        self._bins = int(bins)
        self._lines = None
        self._axis = None
        self._full_start_khz = None
        self._full_end_khz = None
        self.viewport = Viewport(zoom=0, center_khz=0.0)
        self._generation = 0
        self._enabled = True
        self._visible = True
        self._running = False
        self._speed = DEFAULT_SPEED
        self._auto_levels = True
        self._floor_db = -120.0
        self._ceiling_db = -30.0
        self._status = "idle"
        self._status_text = ""
        self._last_line_t = 0.0
        self._window = np.hanning(FFT_SIZE).astype(np.float32)
        self._win_norm = float(np.sum(self._window))

    # ------------------------------------------------------------------ properties
    @property
    def generation(self):
        return self._generation

    @property
    def axis(self):
        with self._lock:
            return self._axis

    @property
    def running(self):
        return self._running

    @property
    def visible(self):
        return self._visible

    @property
    def status(self):
        return self._status

    @property
    def status_text(self):
        return self._status_text

    @property
    def can_zoom_in(self):
        return self.viewport.zoom < MAX_ZOOM

    @property
    def can_zoom_out(self):
        return self.viewport.zoom > 0

    # ------------------------------------------------------------------ lifecycle
    def attach_sdr(self, tuned_khz=None):
        with self._lock:
            self._running = True
            self._status = "waiting"
            self._status_text = ""
            self._lines = None
            self._axis = None
            self.viewport = Viewport(zoom=0, center_khz=tuned_khz or 0.0)
            self._generation += 1

    def attach_audio(self):
        with self._lock:
            self._running = False
            self._status = "idle"
            self._status_text = "Audio input mode (RF waterfall available with SDR sources)"
            self._lines = None
            self._axis = None
            self._generation += 1

    def detach(self):
        with self._lock:
            self._running = False
            self._status = "idle"
            self._status_text = ""
            self._lines = None
            self._axis = None
            self._full_start_khz = None
            self._full_end_khz = None
            self._generation += 1

    def follow_tuning(self, khz):
        with self._lock:
            if self._axis is None or self.viewport.zoom == 0:
                return
            if not (self._axis.start_khz <= khz <= self._axis.end_khz):
                self.viewport.center_khz = float(khz)
                self._clamp_viewport_locked()
                self._lines = None
                self._generation += 1

    def shutdown(self):
        self.detach()

    # ------------------------------------------------------------------ controls
    def set_enabled(self, on):
        with self._lock:
            self._enabled = bool(on)
            self._generation += 1

    def set_visible(self, on):
        with self._lock:
            self._visible = bool(on)

    def set_speed(self, speed):
        if speed in SPEEDS:
            self._speed = int(speed)

    def set_levels(self, auto, floor_db, ceiling_db):
        with self._lock:
            self._auto_levels = bool(auto)
            self._floor_db = float(floor_db)
            self._ceiling_db = max(self._floor_db + 10.0, float(ceiling_db))

    def _clamp_viewport_locked(self):
        if self._full_start_khz is None or self._full_end_khz is None:
            return
        full_span = self._full_end_khz - self._full_start_khz
        if full_span <= 0:
            return
        span = full_span / (2 ** self.viewport.zoom)
        half = span / 2.0
        lo = self._full_start_khz + half
        hi = self._full_end_khz - half
        if lo >= hi:
            self.viewport.center_khz = 0.5 * (self._full_start_khz + self._full_end_khz)
        else:
            self.viewport.center_khz = max(lo, min(hi, self.viewport.center_khz))
        self._axis = WaterfallAxis(self.viewport.center_khz - half,
                                   self.viewport.center_khz + half,
                                   self._bins)

    def zoom(self, steps, anchor_khz=None):
        with self._lock:
            if self._full_start_khz is None or self._axis is None:
                return
            old_zoom = self.viewport.zoom
            new_zoom = max(0, min(MAX_ZOOM, old_zoom + int(steps)))
            if new_zoom == old_zoom:
                return
            if anchor_khz is not None:
                frac = self._axis.fraction(anchor_khz)
                new_span = (self._full_end_khz - self._full_start_khz) / (2 ** new_zoom)
                self.viewport.center_khz = anchor_khz + (0.5 - frac) * new_span
            self.viewport.zoom = new_zoom
            self._clamp_viewport_locked()
            self._lines = None
            self._generation += 1

    def pan(self, fraction):
        with self._lock:
            if self._axis is None:
                return
            self.viewport.center_khz += float(fraction) * self._axis.span_khz
            self._clamp_viewport_locked()
            self._lines = None
            self._generation += 1

    def reset_view(self):
        with self._lock:
            if self._full_start_khz is None:
                return
            self.viewport.zoom = 0
            self.viewport.center_khz = 0.5 * (self._full_start_khz + self._full_end_khz)
            self._clamp_viewport_locked()
            self._lines = None
            self._generation += 1

    # ------------------------------------------------------------------ IQ input
    def push_iq(self, center_hz, sample_rate, iq, *, now=None):
        """Compute one FFT waterfall line from `iq` if enabled and due."""
        if not self._running or not self._enabled or not self._visible:
            return False
        t = time.monotonic() if now is None else float(now)
        min_dt = 1.0 / max(1, self._speed)
        if t - self._last_line_t < min_dt:
            return False
        if len(iq) < FFT_SIZE:
            return False
        self._last_line_t = t

        # Windowed FFT on the most recent FFT_SIZE samples
        seg = np.asarray(iq[-FFT_SIZE:], dtype=np.complex64)
        spec = np.fft.fftshift(np.fft.fft(seg * self._window))
        mag = np.abs(spec) / self._win_norm
        db = 20.0 * np.log10(mag + 1e-12) - 10.0

        full_start = (center_hz - sample_rate / 2.0) / 1000.0
        full_end = (center_hz + sample_rate / 2.0) / 1000.0
        full_span = full_end - full_start

        with self._lock:
            lo_changed = (
                self._full_start_khz is None
                or abs(self._full_start_khz - full_start) > 1e-3
                or abs(self._full_end_khz - full_end) > 1e-3
            )
            self._full_start_khz = full_start
            self._full_end_khz = full_end
            if lo_changed:
                if self.viewport.zoom == 0 or not (full_start <= self.viewport.center_khz <= full_end):
                    self.viewport.center_khz = center_hz / 1000.0
                self._clamp_viewport_locked()
                self._lines = None
            axis = self._axis
            if axis is None:
                self._clamp_viewport_locked()
                axis = self._axis

            # Slice FFT bins covering the current viewport [axis.start_khz, axis.end_khz]
            i0 = int(max(0, math.floor((axis.start_khz - full_start) / full_span * FFT_SIZE)))
            i1 = int(min(FFT_SIZE, math.ceil((axis.end_khz - full_start) / full_span * FFT_SIZE)))
            if i1 <= i0:
                i0, i1 = 0, FFT_SIZE
            view_db = db[i0:i1]
            # Resample to self._bins using peak-hold when shrinking or linear interp when expanding
            if len(view_db) > self._bins:
                edges = (np.arange(self._bins) * len(view_db)) // self._bins
                line_db = np.maximum.reduceat(view_db, edges)
            elif len(view_db) < self._bins:
                xs = np.linspace(0, len(view_db) - 1, self._bins)
                line_db = np.interp(xs, np.arange(len(view_db)), view_db)
            else:
                line_db = view_db

            if self._auto_levels:
                floor = float(np.percentile(line_db, 15)) - 3.0
                ceil = max(floor + 45.0, float(np.percentile(line_db, 99.5)) + 5.0)
            else:
                floor, ceil = self._floor_db, self._ceiling_db

            scaled = np.clip((line_db - floor) / max(1.0, ceil - floor) * 255.0, 0, 255).astype(np.uint8)
            if self._lines is None:
                self._lines = np.zeros((self._rows, self._bins), dtype=np.uint8)
            else:
                self._lines[1:] = self._lines[:-1]
            self._lines[0] = scaled
            self._status = "running"
            self._status_text = ""
            self._generation += 1
        return True

    def snapshot(self):
        with self._lock:
            if self._lines is None or self._axis is None:
                return None, self._axis, COLOR_TABLE
            return self._lines.copy(), self._axis, COLOR_TABLE
