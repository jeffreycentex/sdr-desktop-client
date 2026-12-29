# SPDX-License-Identifier: GPL-3.0-or-later
"""Receiver controller (Qt-free).

Owns one worker thread running the active input backend (AudioInputBackend,
SoapySdrBackend, or SimulatedIqBackend) and fans out mono int16 PCM blocks to:
  - SoundCardSink (optional monitor / virtual cable outputs 1 & 2)
  - File recording sink (WAV / M4A)
  - DataDecoderSink (MFSK / Contestia / RSID -> FLAMP)
  - Rolling audio ring & live HTTP stream subscribers
  - WaterfallController (for SDR IQ streams)
"""

import collections
import logging
import queue
import threading
import time

import numpy as np

from .backends import AudioInputBackend, SimulatedIqBackend, SoapySdrBackend
from .sinks import SoundCardSink, make_file_sink
from .state import (DEFAULT_MAX_FREQ_HZ, MIN_FREQ_HZ, SOURCE_AUDIO, SOURCE_SIM,
                    SOURCE_SOAPY, SourceSpec, TuneState, normalize_mode)

log = logging.getLogger(__name__)

# Connection states reported by RadioController.state
IDLE = "idle"
CONNECTING = "connecting"
CONNECTED = "connected"
FAILED = "failed"

SMETER_INTERVAL = 0.1
AUDIO_RING_SECONDS = 60.0
MAX_AUDIO_SUBSCRIBERS = 4


class _BackendCallbacks:
    """Adapter handed to a backend worker so it stays decoupled from RadioController."""

    def __init__(self, controller):
        self._c = controller

    def get_tune(self):
        return self._c.tune

    def pop_pending_gain(self):
        return self._c._pop_pending_gain()

    def on_ready(self, *, sample_rate, freq_limits, info):
        self._c._on_backend_ready(sample_rate, freq_limits, info)

    def on_rate_changed(self, sample_rate):
        self._c._on_rate_changed(sample_rate)

    def on_audio(self, samples, rssi):
        self._c._on_audio(samples, rssi)

    def on_iq(self, center_hz, sample_rate, iq):
        self._c._on_iq(center_hz, sample_rate, iq)


class RadioController:
    def __init__(self, on_event=None, *, sim_signal_generator=None):
        self._on_event = on_event or (lambda kind, payload: None)
        self._sim_signal_generator = sim_signal_generator
        self._lock = threading.RLock()
        self._sink_lock = threading.RLock()
        self._tap_lock = threading.Lock()
        self._tune = TuneState()
        self._limits = (MIN_FREQ_HZ, DEFAULT_MAX_FREQ_HZ)
        self._source = None
        self._state = IDLE
        self._connected = False
        self._rate = 0.0
        self._sinks = {}
        self._audio_muted = False
        self._audio_ring = collections.deque()
        self._audio_ring_seconds = 0.0
        self._audio_subscribers = []
        self._waterfall = None
        self._pending_gain = None
        self._last_smeter = 0.0
        self._stop = threading.Event()
        self._thread = None
        self.rssi = None
        self.last_error = None
        self.connected_since = None
        self.gap_seconds = 0.0

    # ------------------------------------------------------------------ events
    def _emit(self, kind, payload=None):
        try:
            self._on_event(kind, payload)
        except Exception:
            log.exception("event handler failed for %s", kind)

    def _status(self, text, level="info"):
        (log.warning if level == "error" else log.info)(text)
        self._emit("status", (text, level))

    def _set_state(self, state, detail=None):
        if detail is not None:
            self.last_error = detail
        elif state in (CONNECTING, CONNECTED, IDLE):
            self.last_error = None
        if state != self._state or detail is not None:
            self._state = state
            self._emit("state", (state, detail))

    def _set_connected(self, flag):
        if flag != self._connected:
            self._connected = flag
            self.connected_since = time.monotonic() if flag else None
            self._emit("connected", flag)

    # ------------------------------------------------------------------ properties
    @property
    def state(self):
        return self._state

    @property
    def connected(self):
        return self._connected

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def source(self):
        return self._source

    @property
    def tune(self):
        with self._lock:
            return self._tune

    @property
    def freq_limits(self):
        return self._limits

    @property
    def sample_rate(self):
        return self._rate

    @property
    def audio_muted(self):
        return self._audio_muted

    # ------------------------------------------------------------------ waterfall hook
    def set_waterfall(self, controller):
        self._waterfall = controller

    def _on_iq(self, center_hz, sample_rate, iq):
        wf = self._waterfall
        if wf is not None:
            wf.push_iq(center_hz, sample_rate, iq)

    # ------------------------------------------------------------------ tuning & gain
    def set_frequency(self, hz, source="ui"):
        hz = int(round(float(hz)))
        lo, hi = self._limits
        if not lo <= hz <= hi:
            raise ValueError("frequency %.3f kHz outside %.0f-%.0f kHz" % (hz / 1e3, lo / 1e3, hi / 1e3))
        with self._lock:
            if hz == self._tune.freq_hz:
                return self._tune
            self._tune = self._tune.with_freq(hz)
            st = self._tune
        self._emit("tune", (st, source))
        return st

    def set_mode(self, mode, passband=None, source="ui"):
        if normalize_mode(mode) is None:
            raise ValueError("unsupported mode %r" % mode)
        with self._lock:
            new = self._tune.with_mode(mode, passband)
            if new == self._tune:
                return new
            self._tune = new
        self._emit("tune", (new, source))
        return new

    def set_sdr_gain(self, gain=None, agc=None):
        with self._lock:
            cur_agc = True if self._source is None else self._source.agc
            self._pending_gain = (gain, cur_agc if agc is None else bool(agc))

    def _pop_pending_gain(self):
        with self._lock:
            g, self._pending_gain = self._pending_gain, None
            return g

    # ------------------------------------------------------------------ connection
    def _make_backend(self, spec: SourceSpec):
        cb = _BackendCallbacks(self)
        if spec.kind == SOURCE_AUDIO:
            return AudioInputBackend(spec, cb)
        if spec.kind == SOURCE_SOAPY:
            return SoapySdrBackend(spec, cb)
        if spec.kind == SOURCE_SIM:
            return SimulatedIqBackend(spec, cb, signal_generator=self._sim_signal_generator)
        raise ValueError("unsupported source kind: %r" % spec.kind)

    def connect(self, spec: SourceSpec):
        self.disconnect()
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("previous receiver is still stopping; retry shortly")
        self._source = spec
        self._pending_gain = None
        self._set_state(CONNECTING)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(spec, self._stop), name="sdr-worker", daemon=True
        )
        self._thread.start()

    def disconnect(self, timeout=3.0):
        t = self._thread
        if t is None:
            return
        self._stop.set()
        t.join(timeout)
        if not t.is_alive():
            self._thread = None
        if self._state != FAILED:
            self._set_state(IDLE)

    def _run(self, spec: SourceSpec, stop):
        failed = None
        try:
            self._status("Opening %s ..." % spec.label())
            backend = self._make_backend(spec)
            backend.run(stop)
        except Exception as e:
            if not stop.is_set():
                log.exception("receiver backend failed")
                failed = str(e)
                self._status("Receiver error: %s" % failed, "error")
        finally:
            self._set_connected(False)
            self._rate = 0.0
            wf = self._waterfall
            if wf is not None:
                wf.detach()
        if failed is not None:
            self._set_state(FAILED, failed)
        elif self._stop is stop:
            self._set_state(IDLE)
        self._status("Disconnected" if failed is None else "Stopped: %s" % failed,
                     "info" if failed is None else "error")
        self._emit("stopped")

    def _on_backend_ready(self, sample_rate, freq_limits, info):
        self._rate = float(sample_rate)
        self._limits = freq_limits
        wf = self._waterfall
        if wf is not None and self._source is not None:
            if self._source.kind == SOURCE_AUDIO:
                wf.attach_audio()
            else:
                wf.attach_sdr(self.tune.freq_hz / 1000.0)
        with self._sink_lock:
            for name, sink in list(self._sinks.items()):
                self._sink_set_rate(name, sink)
        self._set_connected(True)
        self._set_state(CONNECTED)
        self._emit("rate", self._rate)
        self._emit("limits", self._limits)
        self._status(info)

    def _on_rate_changed(self, sample_rate):
        rate = float(sample_rate)
        if abs(rate - self._rate) < 1e-3:
            return
        self._rate = rate
        with self._sink_lock:
            for name, sink in list(self._sinks.items()):
                self._sink_set_rate(name, sink)
        self._emit("rate", self._rate)

    def _on_audio(self, samples, rssi):
        self.rssi = rssi
        now = time.monotonic()
        if now - self._last_smeter >= SMETER_INTERVAL:
            self._last_smeter = now
            self._emit("smeter", rssi)
        self._record_audio_tap(samples)
        muted_block = None
        with self._sink_lock:
            for name, sink in list(self._sinks.items()):
                try:
                    if name in ("card", "card2") and self._audio_muted:
                        if muted_block is None:
                            muted_block = np.zeros_like(samples)
                        block = muted_block
                    else:
                        block = samples
                    sink.write(block)
                except Exception as e:
                    log.exception("sink %s failed", name)
                    self._drop_sink(name, "Audio output '%s' stopped: %s" % (name, e))

    # ------------------------------------------------------------------ audio tap / mute
    def set_audio_mute(self, muted):
        self._audio_muted = bool(muted)

    def _record_audio_tap(self, samples):
        rate = self._rate
        if not rate or not len(samples):
            return
        pcm = np.asarray(samples, dtype="<i2").tobytes()
        dur = len(samples) / float(rate)
        with self._tap_lock:
            self._audio_ring.append((rate, pcm))
            self._audio_ring_seconds += dur
            while self._audio_ring_seconds > AUDIO_RING_SECONDS and len(self._audio_ring) > 1:
                old_rate, old_pcm = self._audio_ring.popleft()
                self._audio_ring_seconds -= (len(old_pcm) // 2) / float(old_rate)
            for q in list(self._audio_subscribers):
                try:
                    q.put_nowait((rate, pcm))
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait((rate, pcm))
                    except queue.Empty:
                        pass

    def recent_audio(self, seconds, *, raw=False):
        """Return recent (rate, pcm_bytes) segments covering up to `seconds`."""
        with self._tap_lock:
            items = list(self._audio_ring)
        if not items:
            return []
        need = float(seconds)
        acc = 0.0
        selected = []
        for rate, pcm in reversed(items):
            selected.append((rate, pcm))
            acc += (len(pcm) // 2) / float(rate)
            if acc >= need:
                break
        selected.reverse()
        return selected

    def subscribe_audio(self, *, raw=False):
        with self._tap_lock:
            if len(self._audio_subscribers) >= MAX_AUDIO_SUBSCRIBERS:
                raise RuntimeError("too many concurrent audio streams (max %d)" % MAX_AUDIO_SUBSCRIBERS)
            q = queue.Queue(maxsize=64)
            self._audio_subscribers.append(q)
            return q

    def unsubscribe_audio(self, q):
        with self._tap_lock:
            if q in self._audio_subscribers:
                self._audio_subscribers.remove(q)

    def close_audio_streams(self):
        with self._tap_lock:
            subs = list(self._audio_subscribers)
            self._audio_subscribers.clear()
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    # ------------------------------------------------------------------ sinks
    def _sink_set_rate(self, name, sink):
        if not self._rate:
            return True
        try:
            sink.set_input_rate(self._rate)
            return True
        except Exception as e:
            log.exception("sink %s set_input_rate failed", name)
            self._drop_sink(name, "Audio output '%s' failed: %s" % (name, e))
            return False

    def _drop_sink(self, name, msg):
        sink = self._sinks.pop(name, None)
        if sink is not None:
            try:
                sink.close()
            except Exception:
                pass
        self._status(msg, "error")
        if name == "file":
            self._emit("recording", None)

    def _set_sink(self, name, sink):
        old = None
        with self._sink_lock:
            old = self._sinks.pop(name, None)
            if sink is not None:
                self._sinks[name] = sink
                if self._connected and self._rate:
                    if not self._sink_set_rate(name, sink):
                        if old is not None:
                            try:
                                old.close()
                            except Exception:
                                pass
                        return False
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return True

    def set_audio_device(self, device_key, gain=1.0, output=1):
        name = "card" if output == 1 else "card2"
        if not device_key:
            self._set_sink(name, None)
            return True
        try:
            sink = SoundCardSink(device_key, gain=gain)
        except Exception as e:
            self._status("Could not open audio output: %s" % e, "error")
            return False
        return self._set_sink(name, sink)

    def set_audio_gain(self, gain, output=1):
        name = "card" if output == 1 else "card2"
        with self._sink_lock:
            sink = self._sinks.get(name)
            if sink is not None and hasattr(sink, "set_gain"):
                sink.set_gain(gain)

    def audio_stats(self, output=1):
        name = "card" if output == 1 else "card2"
        with self._sink_lock:
            sink = self._sinks.get(name)
            if sink is not None and hasattr(sink, "stats"):
                return sink.stats()
        return None

    def set_data_decoder(self, sink):
        return self._set_sink("data", sink)

    # ------------------------------------------------------------------ recording
    def start_recording(self, path):
        sink = make_file_sink(path)
        self.gap_seconds = 0.0
        if not self._set_sink("file", sink):
            return False
        self._emit("recording", {"active": True, "path": sink.path})
        return True

    def stop_recording(self):
        with self._sink_lock:
            sink = self._sinks.pop("file", None)
        if sink is None:
            return None
        try:
            sink.close()
        except Exception:
            log.exception("error closing recording sink")
        info = {
            "active": False,
            "path": sink.path,
            "seconds": round(sink.seconds(), 1),
            "gap_seconds": round(self.gap_seconds, 1),
        }
        self._emit("recording", None)
        return info

    def recording_path(self):
        with self._sink_lock:
            sink = self._sinks.get("file")
            return sink.path if sink is not None else None

    def recording_seconds(self):
        with self._sink_lock:
            sink = self._sinks.get("file")
            return sink.seconds() if sink is not None else None

    def shutdown(self):
        self.disconnect()
        self.close_audio_streams()
        with self._sink_lock:
            sinks = list(self._sinks.items())
            self._sinks.clear()
        for _, sink in sinks:
            try:
                sink.close()
            except Exception:
                pass
