# SPDX-License-Identifier: GPL-3.0-or-later
"""Qt-free application service: the single entry point for connect, disconnect,
tune, recording, Data decoding, FLAMP, and audio streaming.

The GUI, HTTP API, rigctld, and headless mode all drive SdrService so changes
from any interface are reflected everywhere.

Locking: the receiver emits events from its worker thread, and disconnect()
joins that thread. Never call radio.connect()/disconnect() while holding
self._lock, and never take self._lock in _on_radio_event.
"""

import logging
import math
import os
import re
import string
import threading
import time

from . import __version__
from .backends import list_all_sources
from .commands import CommandQueue, command
from .radio import CONNECTED, FAILED, RadioController
from .state import SourceSpec

log = logging.getLogger(__name__)

TICK_SECONDS = 0.5


class ApiError(Exception):
    """Error with a stable machine-readable code (used by the HTTP API)."""

    def __init__(self, code, message, http_status=400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


_SAFE = re.compile(r"[^A-Za-z0-9._+-]+")


def _safe(text):
    return _SAFE.sub("_", str(text)).strip("._") or "x"


def s_units(dbm):
    """dBm -> 'S7', 'S9+20' (HF convention: S9 = -73 dBm, 6 dB per S-unit)."""
    if dbm >= -73:
        over = int(round(dbm + 73))
        return "S9+%d" % over if over >= 1 else "S9"
    s = max(0, 9 + int(round((dbm + 73) / 6)))
    return "S%d" % s


class SdrService:
    def __init__(self, on_event=None, record_dir=None, clock=time.monotonic,
                 start_ticker=True, sim_signal_generator=None):
        self._on_event = on_event or (lambda kind, payload: None)
        self.record_dir = record_dir or default_record_dir()
        self._clock = clock
        self._lock = threading.RLock()
        self._commands = CommandQueue()
        self._rec_deadline = None
        self._rec_max = None
        self._data_session = 0
        self._data_decoder = None
        self._data_lock = threading.Lock()
        self._data_log_file = None
        self._data_log_path = None
        self._data_text_buf = ""
        self._data_text_base = 0
        self._data_text_seq = 0
        self._data_info = {
            "active": False, "state": "stopped", "mode": None,
            "sweetspot_hz": None, "squelch": True, "threshold": 20,
            "quality": 0, "log_path": None,
        }
        from .flamp import FlampWorker
        self._flamp = FlampWorker(self._emit)
        self.radio = RadioController(
            on_event=self._on_radio_event,
            sim_signal_generator=sim_signal_generator,
        )
        self._stop = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._closed = False
        self._ticker = None
        if start_ticker:
            self._ticker = threading.Thread(target=self._tick_loop, name="sdr-service", daemon=True)
            self._ticker.start()

    # ------------------------------------------------------------------ events
    def _emit(self, kind, payload=None):
        try:
            self._on_event(kind, payload)
        except Exception:
            log.exception("event handler failed for %s", kind)

    def _on_radio_event(self, kind, payload):
        # Runs on the worker thread: never take self._lock here.
        self._emit(kind, payload)

    def _on_data_event(self, kind, payload):
        if payload["session"] != self._data_session:
            return
        if kind == "data_raw":
            self._flamp.feed(payload["data"])
            return
        if kind == "data_text":
            text = payload["text"]
            with self._data_lock:
                self._data_text_buf += text
                self._data_text_seq += len(text)
                if len(self._data_text_buf) > 65536:
                    drop = len(self._data_text_buf) - 65536
                    self._data_text_buf = self._data_text_buf[drop:]
                    self._data_text_base += drop
                log_file = self._data_log_file
                if log_file is not None:
                    try:
                        log_file.write(text)
                        log_file.flush()
                    except OSError:
                        log.exception("digital text log write failed")
                        self._close_data_log_locked()
        elif kind == "data_quality":
            with self._data_lock:
                self._data_info["quality"] = round(payload["value"])
        elif kind == "data_state":
            from .digital import api_data_mode
            with self._data_lock:
                self._data_info["active"] = bool(payload["active"])
                self._data_info["state"] = payload["state"]
                if "mode" in payload:
                    self._data_info["mode"] = api_data_mode(payload["mode"])
                if "sweetspot_hz" in payload:
                    self._data_info["sweetspot_hz"] = payload["sweetspot_hz"]
                if not payload["active"]:
                    self._data_info["quality"] = 0
                    self._close_data_log_locked()
                    self._data_info["log_path"] = None
            if not payload["active"]:
                try:
                    self._flamp.submit("flush")
                except RuntimeError as error:
                    self._emit("flamp_status", str(error))
        self._emit(kind, payload)

    def _close_data_log_locked(self):
        f, self._data_log_file = self._data_log_file, None
        self._data_log_path = None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass

    # ------------------------------------------------------------------ devices
    def list_sources(self):
        return list_all_sources()

    # ------------------------------------------------------------------ audio output
    @command
    def set_audio_output(self, device_key, gain=1.0, output=1):
        self._validate_audio_output(output, gain)
        ok = self.radio.set_audio_device(device_key, gain, output=output)
        self._emit("audio_output", {"output": output, "enabled": bool(device_key) and ok})
        return ok

    @command
    def set_audio_gain(self, gain, output=1):
        self._validate_audio_output(output, gain)
        self.radio.set_audio_gain(gain, output=output)

    @staticmethod
    def _validate_audio_output(output, gain):
        if output not in (1, 2):
            raise ValueError("audio output must be 1 or 2")
        if not math.isfinite(gain) or not 0 <= gain <= 2:
            raise ValueError("audio gain must be between 0 and 2")

    # ------------------------------------------------------------------ connection
    def connect(self, source, *, device="", sample_rate=0, gain=None, agc=True,
                antenna="", channel=0, ppm=0.0, direct_sampling=0,
                audio_channel="mix", wait=0.0):
        spec = self._build_spec(
            source, device=device, sample_rate=sample_rate, gain=gain, agc=agc,
            antenna=antenna, channel=channel, ppm=ppm, direct_sampling=direct_sampling,
            audio_channel=audio_channel,
        )
        self._connect(spec)
        end = time.monotonic() + max(0.0, float(wait))
        while (time.monotonic() < end and self.radio.source == spec
               and self.radio.state not in (CONNECTED, FAILED)):
            time.sleep(0.05)
        return self.status()

    @staticmethod
    def _build_spec(source, *, device="", sample_rate=0, gain=None, agc=True,
                    antenna="", channel=0, ppm=0.0, direct_sampling=0, audio_channel="mix"):
        if isinstance(source, SourceSpec):
            return source
        if not isinstance(source, str) or not source.strip():
            raise ApiError("bad_request", "source is required ('audio', 'soapysdr', or 'sim')")
        low = source.strip().lower()
        if low in ("audio", "soapysdr", "sim"):
            try:
                return SourceSpec(
                    kind=low,
                    device=str(device or ""),
                    sample_rate=int(sample_rate or 0),
                    gain=None if gain is None else float(gain),
                    agc=bool(agc),
                    antenna=str(antenna or ""),
                    channel=int(channel or 0),
                    ppm=float(ppm or 0.0),
                    direct_sampling=int(direct_sampling or 0),
                    audio_channel=str(audio_channel or "mix"),
                )
            except (ValueError, TypeError) as e:
                raise ApiError("bad_request", "invalid source parameters: %s" % e)
        try:
            base = SourceSpec.parse(source)
            return SourceSpec(
                kind=base.kind,
                device=str(device) if device else base.device,
                sample_rate=int(sample_rate or 0),
                gain=None if gain is None else float(gain),
                agc=bool(agc),
                antenna=str(antenna or ""),
                channel=int(channel or 0),
                ppm=float(ppm or 0.0),
                direct_sampling=int(direct_sampling or 0),
                audio_channel=str(audio_channel or "mix"),
            )
        except (ValueError, TypeError) as e:
            raise ApiError("bad_request", "invalid source: %s" % e)

    @command
    def _connect(self, spec: SourceSpec):
        self.radio.disconnect()
        if self.radio.running:
            raise ApiError("conflict", "previous receiver is still stopping; retry shortly", 409)
        self.radio.connect(spec)
        return spec

    @command
    def disconnect(self, reason="requested"):
        """Stops any active recording too: a disconnected recording would only collect gaps."""
        try:
            rec = self.stop_recording(reason="disconnect")
        except Exception as e:
            log.warning("stopping recording during disconnect failed: %s", e)
            rec = None
        self.radio.disconnect()
        st = self.status()
        st["recording_stopped"] = rec
        return st

    # ------------------------------------------------------------------ tuning & SDR gain
    @command
    def tune(self, freq_hz=None, mode=None, passband=None, source="api"):
        try:
            if mode is not None or passband is not None:
                self.radio.tune.with_mode(mode or self.radio.tune.mode, passband)
            if freq_hz is not None:
                hz = int(round(float(freq_hz)))
                lo, hi = self.radio.freq_limits
                if not lo <= hz <= hi:
                    raise ValueError("frequency outside receiver range")
            if mode is not None or passband is not None:
                self.radio.set_mode(mode or self.radio.tune.mode, passband, source=source)
            if freq_hz is not None:
                self.radio.set_frequency(freq_hz, source=source)
        except (ValueError, TypeError, OverflowError) as e:
            raise ApiError("bad_request", str(e))
        return self.tune_info()

    def tune_info(self):
        st = self.radio.tune
        return {"freq_hz": st.freq_hz, "mode": st.mode, "passband": st.passband}

    @command
    def set_sdr_gain(self, gain=None, agc=None):
        if gain is not None and (isinstance(gain, bool) or not isinstance(gain, (int, float)) or not math.isfinite(gain)):
            raise ApiError("bad_request", "gain must be a finite number")
        if agc is not None and not isinstance(agc, bool):
            raise ApiError("bad_request", "agc must be a boolean")
        self.radio.set_sdr_gain(gain=gain, agc=agc)
        return {"gain": gain, "agc": agc}

    # ------------------------------------------------------------------ DSP (dropped; returns None)
    def dsp_info(self):
        return None

    @command
    def api_set_dsp(self, settings=None):
        return None

    # ------------------------------------------------------------------ Data decoder
    def _start_data_impl(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20,
                         source=None, log_path=None):
        from .digital import DataDecoderSink, api_data_mode, validate_data_mode
        from .sinks import _reserve_file
        center = validate_data_mode(mode, sweetspot_hz)
        if type(threshold) is not int or not 0 <= threshold <= 100:
            raise ValueError("squelch threshold must be between 0 and 100")
        if source is not None:
            from .audiofile import local_audio_path
            source = local_audio_path(source)
        self._stop_data_impl()
        self._flamp.submit("reset")
        opened_path = None
        opened_file = None
        if log_path is not None:
            import io
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            opened_path, raw_file, _ = _reserve_file(log_path)
            opened_file = io.TextIOWrapper(raw_file, encoding="utf-8")
        self._data_session += 1
        with self._data_lock:
            self._data_log_file = opened_file
            self._data_log_path = opened_path
            self._data_info.update({
                "active": True, "state": "waiting",
                "mode": api_data_mode(mode), "sweetspot_hz": center,
                "squelch": bool(squelch), "threshold": threshold,
                "quality": 0, "log_path": opened_path,
            })
        try:
            sink = DataDecoderSink(mode, center, self._on_data_event, self._data_session,
                                   squelch=squelch, threshold=threshold, source=source)
            try:
                if source is None and not self.radio.set_data_decoder(sink):
                    raise RuntimeError("Could not start digital decoder")
            except Exception:
                sink.close()
                raise
        except Exception:
            with self._data_lock:
                self._close_data_log_locked()
                self._data_info.update({"active": False, "state": "stopped", "log_path": None})
            raise
        self._data_decoder = sink

    def _stop_data_impl(self):
        was_active = self._data_decoder is not None
        self.radio.set_data_decoder(None)
        sink, self._data_decoder = self._data_decoder, None
        if sink is not None and sink.source is not None:
            sink.close()
        with self._data_lock:
            self._close_data_log_locked()
            self._data_info["active"] = False
            self._data_info["state"] = "stopped"
            self._data_info["quality"] = 0
            self._data_info["log_path"] = None
        return was_active

    @command
    def start_data(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20, source=None, log_path=None):
        self._start_data_impl(mode, sweetspot_hz, squelch=squelch, threshold=threshold,
                              source=source, log_path=log_path)

    @command
    def stop_data(self):
        return self._stop_data_impl()

    @command
    def set_data_squelch(self, enabled, threshold):
        if type(threshold) is not int or not 0 <= threshold <= 100:
            raise ValueError("squelch threshold must be between 0 and 100")
        with self._data_lock:
            self._data_info["squelch"] = bool(enabled)
            self._data_info["threshold"] = threshold
        if self._data_decoder is not None:
            self._data_decoder.set_squelch(enabled, threshold)
        self._emit("data_squelch", {"squelch": bool(enabled), "threshold": threshold})

    def data_info(self):
        with self._data_lock:
            return dict(self._data_info)

    def data_text_since(self, since=0):
        if isinstance(since, bool) or not isinstance(since, int) or since < 0:
            raise ApiError("bad_request", "since must be a non-negative integer")
        with self._data_lock:
            truncated = since < self._data_text_base
            start = 0 if truncated else min(since - self._data_text_base, len(self._data_text_buf))
            return {
                "seq": self._data_text_seq,
                "text": self._data_text_buf[start:],
                "truncated": truncated,
            }

    @command
    def api_start_data(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20,
                       log_path=None, log_dir=None, log_name=None):
        from .digital import normalize_api_data_mode
        try:
            _, ui_mode = normalize_api_data_mode(mode)
        except ValueError as e:
            raise ApiError("bad_request", str(e)) from e
        resolved_log = None
        if log_path is not None or log_dir is not None or log_name is not None:
            resolved_log = self.recording_path_for(
                path=log_path, directory=log_dir, name=log_name, ext=".txt", formats=(".txt",))
        try:
            self._start_data_impl(ui_mode, sweetspot_hz, squelch=bool(squelch),
                                  threshold=threshold, log_path=resolved_log)
        except ValueError as e:
            raise ApiError("bad_request", str(e)) from e
        except (OSError, RuntimeError) as e:
            raise ApiError("io_error", str(e), 500) from e
        return self.data_info()

    @command
    def api_stop_data(self):
        was_active = self._stop_data_impl()
        return was_active, self.data_info()

    @command
    def api_set_data_squelch(self, squelch=None, threshold=None):
        with self._data_lock:
            cur_sq = self._data_info["squelch"]
            cur_th = self._data_info["threshold"]
        sq = cur_sq if squelch is None else bool(squelch)
        th = cur_th if threshold is None else threshold
        if type(th) is not int or not 0 <= th <= 100:
            raise ApiError("bad_request", "threshold must be an integer between 0 and 100")
        with self._data_lock:
            self._data_info["squelch"] = sq
            self._data_info["threshold"] = th
        if self._data_decoder is not None:
            self._data_decoder.set_squelch(sq, th)
        self._emit("data_squelch", {"squelch": sq, "threshold": th})
        return self.data_info()

    # ------------------------------------------------------------------ FLAMP
    def flamp_info(self):
        return self._flamp.state()

    @command
    def configure_flamp(self, directory, auto_save=True):
        folder = os.path.abspath(os.path.expanduser(str(directory)))
        if not str(directory).strip():
            raise ValueError("Choose a FLAMP receive folder")
        self._flamp.submit("configure", (folder, bool(auto_save)))

    @command
    def save_flamp(self, identifier):
        self._flamp.submit("save", identifier)

    @command
    def clear_flamp(self, identifier=None):
        self._flamp.submit("clear", identifier)

    @command
    def api_configure_flamp(self, directory=None, auto_save=None):
        cur = self._flamp.state()
        target_dir = cur["directory"] if directory is None else directory
        if target_dir is None or not str(target_dir).strip():
            raise ApiError("bad_request", "dir is required when no FLAMP receive folder is configured")
        folder = os.path.abspath(os.path.expanduser(str(target_dir)))
        target_auto = cur["auto_save"] if auto_save is None else bool(auto_save)
        try:
            self._flamp.submit("configure", (folder, target_auto))
        except RuntimeError as e:
            raise ApiError("internal_error", str(e), 500) from e
        self._emit("flamp_config", {"directory": folder, "auto_save": target_auto})
        return {"directory": folder, "auto_save": target_auto, "transfers": cur["transfers"]}

    @command
    def api_clear_flamp(self, identifier=None):
        if identifier is not None:
            identifier = str(identifier).strip().upper()
            if not re.fullmatch(r"[0-9A-F]{4}", identifier):
                raise ApiError("bad_request", "id must be a 4-character hex FLAMP transfer ID")
        try:
            self._flamp.submit("clear", identifier)
        except RuntimeError as e:
            raise ApiError("internal_error", str(e), 500) from e
        return self.flamp_info()

    # ------------------------------------------------------------------ audio mute / clip
    def audio_info(self):
        return {
            "output": any(name in self.radio._sinks for name in ("card", "card2")),
            "muted": bool(self.radio.audio_muted),
        }

    @command
    def api_set_audio(self, mute=None):
        if mute is None:
            raise ApiError("bad_request", "give mute (true or false)")
        if not isinstance(mute, bool):
            raise ApiError("bad_request", "mute must be a boolean")
        self.radio.set_audio_mute(mute)
        info = self.audio_info()
        self._emit("audio", info)
        return info

    def capture_audio_clip(self, seconds=10.0, *, source="recent", raw=False, rate=48000):
        """Return a mono 16-bit WAV clip from the rolling ring or live stream."""
        import io
        import queue
        import wave
        import numpy as np
        from .resample import StreamResampler

        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
            raise ApiError("bad_request", "seconds must be a finite number")
        seconds = float(seconds)
        if not 0.5 <= seconds <= 60.0:
            raise ApiError("bad_request", "seconds must be between 0.5 and 60")
        if source not in ("recent", "live"):
            raise ApiError("bad_request", "source must be 'recent' or 'live'")
        if rate not in (8000, 16000, 24000, 48000):
            raise ApiError("bad_request", "rate must be one of 8000, 16000, 24000, 48000")

        if source == "recent":
            segments = self.radio.recent_audio(seconds, raw=bool(raw))
        else:
            try:
                q = self.radio.subscribe_audio(raw=bool(raw))
            except RuntimeError as e:
                raise ApiError("conflict", str(e), 409) from e
            segments = []
            got_s = 0.0
            deadline = time.monotonic() + seconds + 2.0
            try:
                while got_s < seconds and time.monotonic() < deadline:
                    wait = min(0.2, max(0.01, deadline - time.monotonic()))
                    try:
                        item = q.get(timeout=wait)
                    except queue.Empty:
                        continue
                    if item is None:
                        break
                    in_rate, chunk = item
                    if chunk:
                        segments.append((in_rate, chunk))
                        got_s += (len(chunk) // 2) / float(in_rate)
            finally:
                self.radio.unsubscribe_audio(q)

        out_parts = []
        resampler = None
        cur_rate = None
        for in_rate, chunk in segments:
            if not chunk:
                continue
            if abs(float(in_rate) - float(rate)) < 1e-3:
                out_parts.append(chunk)
            else:
                if resampler is None or cur_rate != in_rate:
                    resampler = StreamResampler(in_rate, rate)
                    cur_rate = in_rate
                samples = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768.0
                resampled = resampler.process(samples)
                out_parts.append(np.clip(np.rint(resampled * 32767.0), -32768, 32767).astype("<i2").tobytes())

        pcm = b"".join(out_parts)
        max_bytes = int(round(seconds * rate)) * 2
        if len(pcm) > max_bytes:
            pcm = pcm[:max_bytes] if source == "live" else pcm[-max_bytes:]

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return buf.getvalue()

    # ------------------------------------------------------------------ recording
    def recording_path_for(self, path=None, directory=None, name=None, formats=(".wav",), ext=".wav"):
        if path:
            path = os.path.expanduser(path)
            root, fext = os.path.splitext(path)
            if fext.lower() not in formats:
                if fext:
                    raise ApiError("bad_request", "only %s recordings are supported" % "/".join(formats))
                path = root + formats[0]
        else:
            directory = os.path.expanduser(directory or self.record_dir)
            st = self.radio.tune
            now = time.gmtime()
            src = self.radio.source
            fields = {
                "date": time.strftime("%Y%m%d", now),
                "time": time.strftime("%H%M%SZ", now),
                "freq_khz": "%.3f" % (st.freq_hz / 1000.0),
                "mode": st.mode,
                "source": src.label() if src else "none",
                "server": src.label() if src else "none",
            }
            template = name or "sdr_{date}T{time}_{freq_khz}kHz_{mode}"
            try:
                parts = list(string.Formatter().parse(template))
                if len(template) > 200 or any(
                    field is not None and (field not in fields or spec or conversion)
                    for _, field, spec, conversion in parts
                ):
                    raise ValueError("use simple recording fields without format specifications")
                base = template.format(**fields)
            except (KeyError, IndexError, ValueError) as e:
                raise ApiError("bad_request", "bad name template (fields: %s): %s"
                               % (", ".join(sorted(fields)), e))
            base = _safe(os.path.splitext(base)[0] if base.lower().endswith(ext) else base)
            path = os.path.join(directory, base + ext)
        root, fext = os.path.splitext(path)
        n = 1
        while os.path.exists(path):
            path = "%s_%d%s" % (root, n, fext)
            n += 1
        return path

    @command
    def start_recording(self, path=None, directory=None, name=None, max_seconds=None,
                        formats=(".wav",)):
        """The API allows WAV only; the GUI passes formats to also allow .m4a/.mp4."""
        if max_seconds is not None and (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ApiError("bad_request", "max_seconds must be a number > 0")
        if self.radio.recording_path() is not None:
            raise ApiError("conflict", "already recording to %s" % self.radio.recording_path(), 409)
        path = self.recording_path_for(path, directory, name, formats)
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            if not self.radio.start_recording(path):
                raise RuntimeError("recording output could not be opened")
        except (OSError, RuntimeError, ValueError) as e:
            raise ApiError("io_error", "cannot record to %s: %s" % (path, e), 500)
        with self._lock:
            self._rec_max = float(max_seconds) if max_seconds else None
            self._rec_deadline = self._clock() + self._rec_max if self._rec_max else None
        return self.recording_info()

    @command
    def stop_recording(self, reason="requested"):
        with self._lock:
            self._rec_deadline = self._rec_max = None
        info = self.radio.stop_recording()
        if info is not None:
            info["reason"] = reason
            log.info("recording stopped (%s): %s, %.1f s", reason, info["path"], info["seconds"])
        return info

    def recording_info(self):
        path = self.radio.recording_path()
        if path is None:
            return {"active": False}
        d = {
            "active": True,
            "path": path,
            "seconds": round(self.radio.recording_seconds() or 0.0, 1),
            "gap_seconds": round(self.radio.gap_seconds, 1),
            "waiting_for_audio": not self.radio.connected,
        }
        if self._rec_deadline is not None:
            d["max_seconds"] = self._rec_max
            d["remaining_s"] = max(0, round(self._rec_deadline - self._clock()))
        return d

    # ------------------------------------------------------------------ status
    def source_info(self):
        src = self.radio.source
        if src is None:
            return None
        return {
            "kind": src.kind,
            "device": src.device,
            "label": src.label(),
            "sample_rate": src.sample_rate,
            "gain": src.gain,
            "agc": src.agc,
            "antenna": src.antenna,
            "ppm": src.ppm,
            "direct_sampling": src.direct_sampling,
            "audio_channel": src.audio_channel,
        }

    def status(self):
        r = self.radio
        audio = self.audio_info()
        return {
            "app_version": __version__,
            "state": r.state,
            "connected": r.connected,
            "source": self.source_info(),
            "sample_rate": round(r.sample_rate, 1) if r.sample_rate else None,
            "last_error": r.last_error,
            "tune": self.tune_info(),
            "s_meter_dbm": None if r.rssi is None or not r.connected else round(r.rssi, 1),
            "s_meter": None if r.rssi is None or not r.connected else s_units(r.rssi),
            "recording": self.recording_info(),
            "audio_output": audio["output"],
            "audio": audio,
            "dsp": None,
            "data": self.data_info(),
            "flamp": self.flamp_info(),
        }

    # ------------------------------------------------------------------ timers
    def _tick_loop(self):
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:
                log.exception("service tick failed")

    @command
    def tick(self):
        """Enforce recording max length."""
        now = self._clock()
        hit = False
        with self._lock:
            if self._rec_deadline is not None and now >= self._rec_deadline:
                hit = True
        if hit:
            info = self.stop_recording(reason="max_seconds")
            self._status("Recording reached its maximum length%s"
                         % (": %s" % os.path.basename(info["path"]) if info else ""))

    def _status(self, text, level="info"):
        (log.warning if level == "error" else log.info)(text)
        self._emit("status", (text, level))

    # ------------------------------------------------------------------ lifecycle
    def shutdown(self):
        with self._shutdown_lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            if self._ticker is not None:
                self._ticker.join()
            try:
                self._commands.call(self._shutdown)
            finally:
                self._commands.close()

    def _shutdown(self):
        try:
            self.stop_data()
            self._flamp.close()
            self.stop_recording(reason="shutdown")
        finally:
            self.radio.shutdown()


def default_record_dir():
    return os.path.join(os.path.expanduser("~"), "Music", "SDRClient")
