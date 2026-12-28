# SDR Desktop Client

A cross-platform (macOS, Linux, Windows) receive-only SDR and audio desktop client derived from [kiwisdr-remote-client](https://github.com/jeffreycentex/kiwisdr-remote-client), keeping **Automation** (HTTP/JSON API + Hamlib `rigctld`), **Data** (bundled GPL MFSK/Contestia/RSID decoder), and **FLAMP** file reception intact while replacing the remote KiwiSDR WebSocket transport with local input backends:

1. **Goal 1 — Local Audio Input (`audio`)**: Capture audio from a soundcard microphone, line-in, or virtual loopback device (e.g., audio playing from a browser/webpage) and feed it directly through the **Data** decoder, **FLAMP**, **Recording** (WAV/M4A), and **HTTP API**.
2. **Goal 2 — Consumer SDR Hardware (`soapysdr`)**: Connect directly to local SDR hardware (**RTL-SDR**, **HackRF**, **Airspy**, **SDRplay**, **LimeSDR**, **PlutoSDR**, etc.) via **SoapySDR**, with local IQ demodulation (**USB**, **LSB**, **AM**, **AMN**, **AMW**, **FMN**), S-meter, and real-time FFT **Waterfall**.
3. **Simulated IQ (`sim`)**: Hardware-free synthetic IQ generator for testing, demos, and CI without a dongle attached.

> **DSP Note:** The receiver DSP tab and audio/noise filters from KiwiSDR Remote are intentionally dropped in this client. For compatibility with existing automation clients, `POST /api/v1/dsp` returns `{"ok": true, "dsp": null}` and `capabilities.dsp` is `false`.

---

## Documentation Index

- **[docs/AUDIO_ROUTING.md](docs/AUDIO_ROUTING.md)** — Goal 1 setup: capturing microphone or webpage/browser audio on macOS (BlackHole), Windows (VB-Cable), and Linux (PipeWire/PulseAudio).
- **[docs/SOAPYSDR_SETUP.md](docs/SOAPYSDR_SETUP.md)** — Goal 2 setup: installing SoapySDR, device drivers (RTL-SDR, HackRF, Airspy, SDRplay), Python bindings, udev/Zadig drivers, and HF direct-sampling tips.
- **[docs/API.md](docs/API.md)** — Full `/api/v1` HTTP/JSON API, Hamlib `rigctld`, `ctl` CLI, and headless mode reference.
- **[AGENTS.md](AGENTS.md)** — Architecture, threading model, and contributor guide.

---

## Quick Start

### 1. Python Environment

Use a virtual environment (pyenv, venv, or conda) rather than macOS/Linux system Python:

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

### 2. Build the Native Digital Decoder (for Data & FLAMP)

The **Data** tab (MFSK16, MFSK32, MFSK64, Contestia 4-250, Auto/RSID) and **FLAMP** use the bundled C++17 `fldigi-core` modem engine:

```bash
python build_decoder.py
```

This builds `build/decoder/sdr-data-decoder` (or `.exe` on Windows).

### 3. Run the App

```bash
# Desktop GUI
python run_sdrclient.py

# Headless mode (no Qt required): HTTP API + rigctld
python run_sdrclient.py --headless --source audio --device "BlackHole 2ch"
python run_sdrclient.py --headless --source soapysdr --device "driver=rtlsdr" --freq-khz 146520 --mode FMN
python run_sdrclient.py --headless --source sim --freq-khz 7074 --mode USB

# CLI remote control (talks to a running GUI or headless instance)
python run_sdrclient.py ctl devices
python run_sdrclient.py ctl status
python run_sdrclient.py ctl connect audio --device "BlackHole 2ch" --wait 5
python run_sdrclient.py ctl connect soapysdr --device "driver=rtlsdr" --wait 5
python run_sdrclient.py ctl data-start --mode AUTO
python run_sdrclient.py ctl flamp-configure --dir ~/Downloads/flamp --auto-save
```

---

## GUI Overview

| Tab | Purpose |
| --- | --- |
| **Listen** | Select **Audio input**, **SoapySDR hardware**, or **Simulated IQ**; pick device, sample rate, gain/AGC, RTL-SDR direct sampling, tune frequency/mode/passband, Quick Tune presets, and real-time SDR FFT **Waterfall**. |
| **Audio** | Optional monitor / virtual-cable audio outputs (1 & 2) with gain sliders, plus **Record to file** (WAV, M4A, MP4). |
| **Automation** | Enable/configure Hamlib **rigctld** (default `127.0.0.1:4532`) and the **HTTP/JSON API** (default `127.0.0.1:7373/api/v1`). |
| **Data** | Live or audio-file digital mode decoding (`Auto (RSID)`, `MFSK16`, `MFSK32`, `MFSK64`, `Contestia 4-250`), sweetspot, squelch, and decoded text log. |
| **FLAMP** | Automatic or manual assembly and saving of FLAMP file transfers decoded via the Data tab. |
| **Log** | Live application log viewer and log export. |

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

Tests require no physical audio hardware or SDR dongle—`SoapySDR` and `sounddevice` are mocked in backend unit tests, and `SimulatedIqBackend` exercises the full IQ demodulator, waterfall, recording, API, `rigctld`, and offscreen Qt GUI pipeline.

---

## License & Attribution

Licensed under **GPL-3.0-or-later** (see [LICENSE](LICENSE)). Derived from `jeffreycentex/kiwisdr-remote-client`, with bundled `fldigi-core` modem sources (GPL).
