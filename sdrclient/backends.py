# SPDX-License-Identifier: GPL-3.0-or-later
"""Pluggable receiver input backends:
  - AudioInputBackend  (Goal 1: soundcard microphone / virtual loopback / webpage audio)
  - SoapySdrBackend    (Goal 2: RTL-SDR, HackRF, Airspy, SDRplay, etc. via SoapySDR)
  - SimulatedIqBackend (Hardware-free synthetic IQ source for testing & CI)
"""

import logging
import math
import os
from pathlib import Path
import queue
import sys
import time

import numpy as np

from .demod import IqDemodulator
from .sinks import (HAVE_SOUNDDEVICE, list_input_devices, resolve_input_device,
                    sounddevice_error)
from .state import DEFAULT_MAX_FREQ_HZ, MIN_FREQ_HZ, SourceSpec

log = logging.getLogger(__name__)

try:
    import sounddevice as sd
except Exception:
    sd = None


def _configure_soapy_paths():
    """Configure SOAPY_SDR_PLUGIN_PATH (and DLL/sys.path) for bundled or Homebrew SoapySDR."""
    plugin_dirs = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(sys._MEIPASS)
        bundled_mods = meipass / "soapy-modules"
        if bundled_mods.is_dir():
            plugin_dirs.append(str(bundled_mods))
        if hasattr(os, "add_dll_directory"):
            for d in (meipass, bundled_mods):
                if d.is_dir():
                    try:
                        os.add_dll_directory(str(d))
                    except OSError:
                        pass
    elif sys.platform == "darwin":
        # Running from source on macOS: if Homebrew installed SoapySDR for the
        # same Python major.minor, make it discoverable even inside a pyenv/venv.
        py_ver = "python%d.%d" % sys.version_info[:2]
        for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
            sp = prefix / "lib" / py_ver / "site-packages"
            if (sp / "SoapySDR.py").is_file() and str(sp) not in sys.path:
                sys.path.append(str(sp))
            soapy_lib = prefix / "lib" / "SoapySDR"
            if soapy_lib.is_dir():
                for mod_dir in sorted(soapy_lib.glob("modules*")):
                    if mod_dir.is_dir():
                        plugin_dirs.append(str(mod_dir))

    if plugin_dirs:
        existing = os.environ.get("SOAPY_SDR_PLUGIN_PATH", "")
        parts = [p for p in existing.split(os.pathsep) if p] if existing else []
        for d in reversed(plugin_dirs):
            if d not in parts:
                parts.insert(0, d)
        os.environ["SOAPY_SDR_PLUGIN_PATH"] = os.pathsep.join(parts)
    return plugin_dirs


_BUNDLED_SOAPY_DIRS = _configure_soapy_paths()

try:
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX
    HAVE_SOAPYSDR = True
    _SOAPY_ERROR = None
except Exception as e:
    SoapySDR = None
    SOAPY_SDR_CF32 = None
    SOAPY_SDR_RX = None
    HAVE_SOAPYSDR = False
    _SOAPY_ERROR = str(e)


def have_soapysdr():
    return HAVE_SOAPYSDR


def soapysdr_error():
    return _SOAPY_ERROR


def soapy_plugin_paths():
    """Return active SoapySDR module search paths (for diagnostics/API)."""
    if HAVE_SOAPYSDR and SoapySDR is not None:
        try:
            return list(SoapySDR.listSearchPaths())
        except Exception:
            pass
    return list(_BUNDLED_SOAPY_DIRS)


def list_soapysdr_modules():
    """Return short names of loaded SoapySDR driver modules (e.g. ['airspy', 'airspyhf', 'hackrf', 'rtlsdr'])."""
    if not HAVE_SOAPYSDR or SoapySDR is None:
        return []
    names = []
    try:
        for mod in SoapySDR.listModules():
            base = Path(mod).stem
            if base.startswith("lib"):
                base = base[3:]
            if base.endswith("Support"):
                base = base[:-7]
            if base and base not in names:
                names.append(base)
    except Exception:
        pass
    return sorted(names, key=str.lower)


def parse_soapy_args(text):
    """Parse 'driver=rtlsdr,serial=0001' (or GUI label 'Name [driver=rtlsdr]') into a dict."""
    if isinstance(text, dict):
        return {str(k): str(v) for k, v in text.items()}
    s = str(text or "").strip()
    # If the user edited a combo-box display string like "Generic RTL2832U [driver=rtlsdr]"
    if "[" in s and s.endswith("]"):
        inside = s[s.rfind("[") + 1:-1].strip()
        if "=" in inside:
            s = inside
    args = {}
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            args[k.strip()] = v.strip()
        else:
            args["driver"] = part
    return args


def format_soapy_args(d):
    return ",".join("%s=%s" % (k, v) for k, v in sorted(d.items()) if v not in (None, ""))


def list_soapysdr_devices():
    """Return a list of dicts describing discovered SoapySDR receivers."""
    if not HAVE_SOAPYSDR:
        return []
    out = []
    try:
        results = SoapySDR.Device.enumerate()
    except Exception as e:
        log.warning("SoapySDR.Device.enumerate() failed: %s", e)
        return out
    for item in results:
        d = {str(k): str(item[k]) for k in item.keys()}
        driver = d.get("driver", "unknown")
        # Skip audio-only or dummy drivers if any, but keep real SDRs
        label = d.get("label") or d.get("product") or driver
        serial = d.get("serial")
        if serial and serial not in label:
            label = "%s (serial %s)" % (label, serial)
        # Keep stable identifying keys for opening
        open_args = {"driver": driver}
        for k in ("serial", "index", "device", "addr", "remote"):
            if k in d and d[k]:
                open_args[k] = d[k]
        out.append({
            "args": format_soapy_args(open_args),
            "label": label,
            "driver": driver,
            "info": d,
        })
    return out


def list_all_sources():
    """Return available audio input devices and SoapySDR devices for GUI/API."""
    audio = [{"key": k, "label": lbl} for k, lbl in list_input_devices()]
    sdr = list_soapysdr_devices()
    return {
        "audio_available": HAVE_SOUNDDEVICE,
        "audio_error": sounddevice_error(),
        "audio_inputs": audio,
        "soapysdr_available": HAVE_SOAPYSDR,
        "soapysdr_error": _SOAPY_ERROR,
        "sdr_devices": sdr,
    }


# ---------------------------------------------------------------------------
# Goal 1: Local Audio Input Backend
# ---------------------------------------------------------------------------

class AudioInputBackend:
    """Captures mono PCM from a local PortAudio input device (mic or loopback)."""

    supports_tuning = False
    supports_waterfall = False

    def __init__(self, spec: SourceSpec, callbacks):
        self.spec = spec
        self.cb = callbacks

    def run(self, stop):
        if not HAVE_SOUNDDEVICE or sd is None:
            raise RuntimeError("PortAudio / sounddevice is not available: %s" % sounddevice_error())

        resolved = resolve_input_device(self.spec.device)
        if resolved is None:
            raise RuntimeError("Audio input device not found: %r" % (self.spec.device or "default"))
        pa_idx, pulse_source, dev_info = resolved

        max_ch = max(1, int(dev_info.get("max_input_channels", 1)))
        want_ch = 2 if (max_ch >= 2 and self.spec.audio_channel in ("mix", "left", "right")) else 1
        rate = int(self.spec.sample_rate) if self.spec.sample_rate and self.spec.sample_rate > 0 else int(
            round(dev_info.get("default_samplerate") or 48000))
        if rate <= 0:
            rate = 48000
        blocksize = max(256, int(round(rate * 0.04)))  # ~40 ms blocks

        q = queue.Queue(maxsize=64)
        overruns = [0]

        def _audio_cb(indata, frames, time_info, status):
            if status:
                overruns[0] += 1
            if stop.is_set():
                return
            try:
                q.put_nowait(indata.copy())
            except queue.Full:
                overruns[0] += 1

        old_pulse = os.environ.get("PULSE_SOURCE")
        if pulse_source:
            os.environ["PULSE_SOURCE"] = pulse_source
        try:
            stream = sd.InputStream(
                device=pa_idx,
                channels=want_ch,
                samplerate=rate,
                blocksize=blocksize,
                dtype="float32",
                callback=_audio_cb,
            )
            with stream:
                actual_rate = float(stream.samplerate)
                self.cb.on_ready(
                    sample_rate=actual_rate,
                    freq_limits=(MIN_FREQ_HZ, DEFAULT_MAX_FREQ_HZ),
                    info="Audio input: %s (%.0f Hz, %d ch)" % (dev_info["name"], actual_rate, want_ch),
                )
                ch_mode = self.spec.audio_channel
                while not stop.is_set():
                    try:
                        block = q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if block.ndim == 2 and block.shape[1] >= 2:
                        if ch_mode == "left":
                            mono = block[:, 0]
                        elif ch_mode == "right":
                            mono = block[:, 1]
                        else:
                            mono = 0.5 * (block[:, 0] + block[:, 1])
                    else:
                        mono = block.reshape(-1)
                    rms = float(np.sqrt(np.mean(mono * mono) + 1e-12))
                    # Map 0 dBFS audio to ~-10 dBm so the S-meter reflects input level
                    level_db = 20.0 * math.log10(rms) - 10.0
                    pcm = np.clip(np.rint(mono * 32767.0), -32768, 32767).astype(np.int16)
                    self.cb.on_audio(pcm, level_db)
        finally:
            if pulse_source:
                if old_pulse is None:
                    os.environ.pop("PULSE_SOURCE", None)
                else:
                    os.environ["PULSE_SOURCE"] = old_pulse


# ---------------------------------------------------------------------------
# Goal 2: SoapySDR Hardware Backend
# ---------------------------------------------------------------------------

def _pick_sample_rate(sdr, channel, requested):
    """Pick a supported sample rate close to `requested` (or ~1.024 MS/s default)."""
    target = float(requested) if requested and requested > 0 else 1_024_000.0
    try:
        ranges = sdr.getSampleRateRange(SOAPY_SDR_RX, channel)
    except Exception:
        ranges = []
    if not ranges:
        try:
            rates = sdr.listSampleRates(SOAPY_SDR_RX, channel)
        except Exception:
            rates = []
        if rates:
            return float(min(rates, key=lambda r: abs(r - target)))
        return target
    # If target falls inside any continuous range, use it directly
    for r in ranges:
        if r.minimum() <= target <= r.maximum():
            return target
    # Otherwise pick the nearest boundary across all ranges
    candidates = []
    for r in ranges:
        candidates.extend((r.minimum(), r.maximum()))
    return float(min(candidates, key=lambda x: abs(x - target)))


def _freq_limits(sdr, channel):
    try:
        ranges = sdr.getFrequencyRange(SOAPY_SDR_RX, channel)
        if ranges:
            lo = min(r.minimum() for r in ranges)
            hi = max(r.maximum() for r in ranges)
            return max(MIN_FREQ_HZ, int(lo)), max(MIN_FREQ_HZ + 1000, int(hi))
    except Exception:
        pass
    return MIN_FREQ_HZ, DEFAULT_MAX_FREQ_HZ


class SoapySdrBackend:
    """Streams IQ from any SoapySDR device and demodulates it locally."""

    supports_tuning = True
    supports_waterfall = True

    def __init__(self, spec: SourceSpec, callbacks):
        self.spec = spec
        self.cb = callbacks

    def _choose_lo(self, tuned_hz, sample_rate, lo_min, lo_max):
        # Keep a small DC-avoidance offset when bandwidth allows
        dc_offset = 50_000.0 if sample_rate >= 200_000 else 0.0
        center = float(tuned_hz) - dc_offset
        if center < lo_min:
            center = float(tuned_hz) + dc_offset
        center = max(float(lo_min), min(float(lo_max), center))
        return center

    @staticmethod
    def _make_device(args):
        """Call SoapySDR.Device() using a formatted string arg and unwrap tuple if returned."""
        arg_str = format_soapy_args(args) if isinstance(args, dict) else str(args or "")
        dev = SoapySDR.Device(arg_str)
        if isinstance(dev, (tuple, list)):
            if not dev:
                raise RuntimeError("SoapySDR::Device::make() returned empty device list")
            dev = dev[0]
        return dev

    @classmethod
    def _open_device(cls, args):
        """Open a SoapySDR device with smart fallback & diagnostics on 'no match'."""
        try:
            return cls._make_device(args)
        except RuntimeError as first_err:
            if "no match" not in str(first_err).lower():
                raise
            want_driver = args.get("driver", "")
            want_serial = args.get("serial", "").strip()
            try:
                found = [
                    {str(k): str(item[k]) for k in item.keys()}
                    for item in SoapySDR.Device.enumerate()
                ]
            except Exception:
                found = []
            log.warning("SoapySDR.Device(%r) failed (%s); enumerated=%r", args, first_err, found)
            # Match by driver + stripped serial (some RTL-SDR EEPROMs have trailing spaces)
            matches = [
                d for d in found
                if (not want_driver or d.get("driver") == want_driver)
                and (not want_serial or d.get("serial", "").strip() == want_serial)
            ]
            if not matches and want_driver:
                driver_matches = [d for d in found if d.get("driver") == want_driver]
                if len(driver_matches) == 1:
                    matches = driver_matches
            if matches:
                cand = matches[0]
                if cand.get("available", "").lower() in ("no", "false", "0"):
                    raise RuntimeError(
                        "SDR '%s' was detected but is unavailable (another app may be using it, "
                        "or on Windows install WinUSB via Zadig, or on Linux check udev/blacklist)."
                        % cand.get("label", want_driver)
                    ) from first_err
                # Retry with exact enumerated kwargs, then driver-only fallback
                try:
                    return cls._make_device(cand)
                except RuntimeError:
                    if want_driver:
                        return cls._make_device({"driver": want_driver})
                    raise
            raise RuntimeError(
                "%s (requested %r; loaded modules: %s; detected devices: %d)"
                % (first_err, format_soapy_args(args), ", ".join(list_soapysdr_modules()) or "none", len(found))
            ) from first_err

    def run(self, stop):
        if not HAVE_SOAPYSDR or SoapySDR is None:
            raise RuntimeError(
                "SoapySDR Python bindings are not installed (%s). "
                "See docs/SOAPYSDR_SETUP.md for installation instructions." % _SOAPY_ERROR
            )

        args = parse_soapy_args(self.spec.device)
        ch = int(self.spec.channel or 0)
        sdr = self._open_device(args)
        rx_stream = None
        try:
            if self.spec.direct_sampling in (1, 2):
                try:
                    sdr.writeSetting("direct_samp", str(self.spec.direct_sampling))
                except Exception as e:
                    log.warning("writeSetting('direct_samp', %s) failed: %s", self.spec.direct_sampling, e)

            lo_min, lo_max = _freq_limits(sdr, ch)
            if self.spec.direct_sampling in (1, 2):
                # SoapyRTLSDR's getFrequencyRange() still reports 24 MHz even in
                # direct-sampling mode; lower the floor to 100 kHz for HF tuning.
                lo_min = min(lo_min, 100_000)
            iq_rate = _pick_sample_rate(sdr, ch, self.spec.sample_rate)
            sdr.setSampleRate(SOAPY_SDR_RX, ch, iq_rate)
            iq_rate = float(sdr.getSampleRate(SOAPY_SDR_RX, ch))

            if self.spec.antenna:
                try:
                    sdr.setAntenna(SOAPY_SDR_RX, ch, self.spec.antenna)
                except Exception as e:
                    log.warning("setAntenna(%r) failed: %s", self.spec.antenna, e)

            if self.spec.ppm:
                try:
                    sdr.setFrequencyCorrection(SOAPY_SDR_RX, ch, float(self.spec.ppm))
                except Exception as e:
                    log.warning("setFrequencyCorrection failed: %s", e)

            self._apply_gain(sdr, ch, self.spec.gain, self.spec.agc)

            tune = self.cb.get_tune()
            tuned_hz = max(lo_min, min(lo_max, tune.freq_hz))
            center_hz = self._choose_lo(tuned_hz, iq_rate, lo_min, lo_max)
            sdr.setFrequency(SOAPY_SDR_RX, ch, center_hz)
            center_hz = float(sdr.getFrequency(SOAPY_SDR_RX, ch))

            demod = IqDemodulator(
                iq_rate=iq_rate,
                mode=tune.mode,
                passband=tune.passband,
                offset_hz=tuned_hz - center_hz,
            )

            rx_stream = sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32, [ch])
            sdr.activateStream(rx_stream)

            # ~30-40 ms of IQ per read
            block_len = max(4096, min(65536, int(round(iq_rate * 0.035))))
            buf = np.empty(block_len, dtype=np.complex64)

            driver_name = sdr.getDriverKey()
            hw_name = sdr.getHardwareKey()
            self.cb.on_ready(
                sample_rate=demod.audio_rate,
                freq_limits=(lo_min, lo_max),
                info="SoapySDR %s/%s (IQ %.1f kS/s -> audio %.0f Hz)"
                     % (driver_name, hw_name, iq_rate / 1e3, demod.audio_rate),
            )

            last_tune = tune
            while not stop.is_set():
                # Apply pending tune changes
                cur_tune = self.cb.get_tune()
                if cur_tune != last_tune:
                    last_tune = cur_tune
                    want_hz = max(lo_min, min(lo_max, cur_tune.freq_hz))
                    offset = want_hz - center_hz
                    # Retune hardware LO only when outside ±35% of IQ bandwidth
                    if abs(offset) > 0.35 * iq_rate:
                        center_hz = self._choose_lo(want_hz, iq_rate, lo_min, lo_max)
                        sdr.setFrequency(SOAPY_SDR_RX, ch, center_hz)
                        center_hz = float(sdr.getFrequency(SOAPY_SDR_RX, ch))
                        offset = want_hz - center_hz
                    old_rate = demod.audio_rate
                    demod.configure(mode=cur_tune.mode, passband=cur_tune.passband, offset_hz=offset)
                    if abs(demod.audio_rate - old_rate) >= 1e-3:
                        self.cb.on_rate_changed(demod.audio_rate)

                # Apply pending gain changes
                pending_gain = self.cb.pop_pending_gain()
                if pending_gain is not None:
                    g_val, g_agc = pending_gain
                    self._apply_gain(sdr, ch, g_val, g_agc)

                sr = sdr.readStream(rx_stream, [buf], len(buf), timeoutUs=100_000)
                if sr.ret <= 0:
                    continue
                iq = buf[:sr.ret]
                self.cb.on_iq(center_hz, iq_rate, iq)
                pcm, rssi = demod.process(iq)
                if len(pcm):
                    self.cb.on_audio(pcm, rssi)
        finally:
            if rx_stream is not None:
                try:
                    sdr.deactivateStream(rx_stream)
                except Exception:
                    pass
                try:
                    sdr.closeStream(rx_stream)
                except Exception:
                    pass

    @staticmethod
    def _apply_gain(sdr, ch, gain, agc):
        try:
            if sdr.hasGainMode(SOAPY_SDR_RX, ch):
                sdr.setGainMode(SOAPY_SDR_RX, ch, bool(agc))
        except Exception as e:
            log.debug("setGainMode failed: %s", e)
        if not agc and gain is not None:
            try:
                sdr.setGain(SOAPY_SDR_RX, ch, float(gain))
            except Exception as e:
                log.warning("setGain(%s) failed: %s", gain, e)


# ---------------------------------------------------------------------------
# Hardware-free Simulated IQ Backend (for tests, demos, and CI)
# ---------------------------------------------------------------------------

class SimulatedIqBackend:
    """Generates synthetic broadband IQ with a clean test signal & noise floor.

    Lets you exercise the full IQ demodulator, waterfall, Data/FLAMP, recording,
    rigctld, and HTTP API without any physical SDR hardware attached.
    """

    supports_tuning = True
    supports_waterfall = True

    def __init__(self, spec: SourceSpec, callbacks, signal_generator=None):
        self.spec = spec
        self.cb = callbacks
        self._signal_generator = signal_generator

    def run(self, stop):
        iq_rate = float(self.spec.sample_rate) if self.spec.sample_rate and self.spec.sample_rate > 0 else 240_000.0
        block_len = max(2048, int(round(iq_rate * 0.04)))  # 40 ms blocks
        block_dt = block_len / iq_rate

        tune = self.cb.get_tune()
        center_hz = float(tune.freq_hz) - 25_000.0
        demod = IqDemodulator(
            iq_rate=iq_rate,
            mode=tune.mode,
            passband=tune.passband,
            offset_hz=tune.freq_hz - center_hz,
        )
        self.cb.on_ready(
            sample_rate=demod.audio_rate,
            freq_limits=(MIN_FREQ_HZ, DEFAULT_MAX_FREQ_HZ),
            info="Simulated IQ (%.1f kS/s -> audio %.0f Hz)" % (iq_rate / 1e3, demod.audio_rate),
        )

        rng = np.random.default_rng(42)
        sample_index = 0
        last_tune = tune
        next_t = time.monotonic()

        while not stop.is_set():
            cur_tune = self.cb.get_tune()
            if cur_tune != last_tune:
                last_tune = cur_tune
                offset = cur_tune.freq_hz - center_hz
                if abs(offset) > 0.35 * iq_rate:
                    center_hz = float(cur_tune.freq_hz) - 25_000.0
                    offset = cur_tune.freq_hz - center_hz
                demod.configure(mode=cur_tune.mode, passband=cur_tune.passband, offset_hz=offset)

            t = (sample_index + np.arange(block_len, dtype=np.float64)) / iq_rate
            sample_index += block_len

            if self._signal_generator is not None:
                iq = self._signal_generator(t, center_hz, iq_rate, cur_tune)
            else:
                # Realistic noise floor + a 1500 Hz USB tone at the tuned frequency
                noise = (rng.normal(0.0, 0.002, block_len) + 1j * rng.normal(0.0, 0.002, block_len))
                tone_offset = (cur_tune.freq_hz - center_hz) + 1500.0
                iq = (noise + 0.05 * np.exp(1j * 2.0 * math.pi * tone_offset * t)).astype(np.complex64)

            self.cb.on_iq(center_hz, iq_rate, iq)
            pcm, rssi = demod.process(iq)
            if len(pcm):
                self.cb.on_audio(pcm, rssi)

            next_t += block_dt
            sleep_s = next_t - time.monotonic()
            if sleep_s > 0:
                stop.wait(sleep_s)
            elif sleep_s < -0.5:
                next_t = time.monotonic()
