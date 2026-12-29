# SDR Desktop Client

A cross-platform (macOS, Linux, Windows) receive-only SDR and audio desktop client derived from [kiwisdr-remote-client](https://github.com/jeffreycentex/kiwisdr-remote-client).

### Why This Exists
Receiving digital HF traffic (Shortwave Radiogram, NTS HF digital traffic nets, EmComm/prepper nets, FLAMP bulletins) normally requires juggling a shortwave radio or SDR app, virtual audio cables, **FLDigi**, and **FLAMP** separately—a steep barrier for newcomers. **SDR Desktop Client** puts the receiver, **Data** decoder (MFSK16/32/64, Contestia 4-250, Auto RSID), **FLAMP** file receiver, recording, and **Automation** (HTTP/JSON API + Hamlib `rigctld`) into one self-contained app:

1. **Local Audio Input (`audio`)**: Capture audio from a soundcard microphone, radio audio cable, or webpage/browser stream (e.g., WebSDR / online KiwiSDR) and decode it directly through **Data** and **FLAMP**.
2. **Local Consumer SDR Hardware (`soapysdr`)**: Plug in an **RTL-SDR**, **HackRF**, or **Airspy** directly via bundled **SoapySDR**, with local IQ demodulation (**USB**, **LSB**, **AM**, **AMN**, **AMW**, **FMN**, **WFM**), S-meter, and real-time FFT **Waterfall**—great both as an easy digital-net receiver and as a lightweight travel radio.
3. **Simulated IQ (`sim`)**: Hardware-free synthetic IQ generator for testing, demos, and CI without a dongle attached.

> **DSP Note:** The receiver DSP tab and audio/noise filters from KiwiSDR Remote are intentionally dropped in this client. For compatibility with existing automation clients, `POST /api/v1/dsp` returns `{"ok": true, "dsp": null}` and `capabilities.dsp` is `false`.

![SDR Desktop Client — Listen tab with SoapySDR and Waterfall](docs/images/main-window.png)

---

## Standalone Combined Builds (Recommended)

The prebuilt archives from **GitHub Actions / Releases** are self-contained bundles containing:
- **GUI app** (`SDR Desktop Client`) and **CLI/headless binary** (`sdrclient-cli`)
- **Native digital decoder** (`sdr-data-decoder` for MFSK16/32/64, Contestia 4-250, Auto/RSID, and FLAMP)
- **SoapySDR + built-in hardware drivers** for:
  - **RTL-SDR** (RTL2832U, RTL-SDR Blog v3 & v4)
  - **HackRF One**
  - **Airspy R2 / Mini**
  - **Airspy HF+ / Discovery**

You do **not** need to install Python, PySide6, or SoapySDR to use a standalone build. (Other SoapySDR-supported radios like **SDRplay**, **LimeSDR**, or **PlutoSDR** also work if you install their SoapySDR plugin module on your system.)

### What You Need to Do (Per OS)

#### macOS (`SDR-Desktop-Client-*-macos-arm64.zip`)
1. Unzip and move `SDR Desktop Client.app` to Applications (or run it in place).
   - If macOS Gatekeeper warns on an unsigned build: right-click → **Open**, or run `xattr -cr "SDR Desktop Client.app"` in Terminal.
2. **SDR hardware (RTL-SDR, HackRF, Airspy R2/Mini, Airspy HF+):** Plug in the radio, open the app, select **SoapySDR hardware** on the **Listen** tab, click **Refresh**, and click **Connect**. No drivers or Homebrew installs needed.
3. **Webpage / browser audio (Goal 1):** Install **BlackHole 2ch** and create a Multi-Output Device in Audio MIDI Setup so you can hear and decode simultaneously. Allow Microphone access when macOS prompts. See [docs/AUDIO_ROUTING.md](docs/AUDIO_ROUTING.md).

#### Windows (`SDR-Desktop-Client-*-windows-x64.zip`)
1. Unzip and run `SDR Desktop Client.exe` (use `sdrclient-cli.exe` for `--headless` or `ctl` commands).
2. **RTL-SDR (one-time USB driver step):** Windows installs a TV driver by default. Run **[Zadig](https://zadig.akeo.ie/)** once:
   - *Options → List All Devices* → select **Bulk-In, Interface (Interface 0)** (your RTL2832U dongle) → install **WinUSB**.
3. **Airspy R2 / Mini / Airspy HF+ / HackRF:** Normally plug-and-play on Windows 10/11 (if Windows does not bind WinUSB automatically, use Zadig to bind **WinUSB**).
4. **Webpage / browser audio (Goal 1):** Install **VB-Cable** (or enable Stereo Mix) and route browser audio to it. See [docs/AUDIO_ROUTING.md](docs/AUDIO_ROUTING.md).

#### Linux (`SDR-Desktop-Client-*-linux-x64.tar.gz`)
1. Extract and run `./"SDR Desktop Client"` (or `./sdrclient-cli`).
2. **RTL-SDR (one-time kernel/USB step):** Blacklist the DVB TV kernel module and ensure USB permissions:
   ```bash
   echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf
   sudo modprobe -r dvb_usb_rtl28xxu
   sudo usermod -aG plugdev $USER   # log out and back in if newly added
   ```
3. **Airspy / HackRF:** Ensure standard udev rules are installed (or run with USB device permissions).
4. **Webpage / browser audio (Goal 1):** PipeWire/PulseAudio `.monitor` sources are listed directly in the **Device** dropdown—no extra driver required.

### SDR Controls (Listen Tab)

When **SoapySDR hardware** is selected, the row below **Device** controls the SDR front end:

| Control | What it does | Recommended starting point |
| --- | --- | --- |
| **Sample rate** (`Auto (1.024 MS/s)`, `240 kS/s`, …) | How much RF spectrum (bandwidth) the SDR captures at once—this also sets the full waterfall width. | Leave on **Auto (1.024 MS/s)**. Lower to **240 kS/s** for minimum CPU use, or raise to **2.048 / 2.4 MS/s** for a wider waterfall. |
| **AGC** (checkbox) | Hardware Automatic Gain Control—lets the SDR adjust its own RF tuner gain automatically. | Leave **checked** to start. Uncheck if strong nearby transmitters overload the dongle and wash out weaker signals. |
| **Gain (`dB`)** | Manual RF tuner gain (active only when **AGC** is unchecked). | Start around **20–35 dB** on RTL-SDRs. Increase for weak signals; reduce if overload or ghost signals appear across the waterfall. |
| **Direct** (`Off` / `I (1)` / `Q (2, HF)`) | RTL-SDR-only mode that bypasses the VHF/UHF tuner chip and feeds the antenna directly into the RTL2832U ADC for HF (< 24 MHz). | Leave **Off** for VHF/UHF, **RTL-SDR Blog v4**, **Airspy**, and **HackRF**. Use **Direct: Q (2, HF)** for HF on **RTL-SDR Blog v3** and **Nooelec NESDR SMArt v5** (lowers tuning floor to 100 kHz). |
| **PPM** | Parts-per-million crystal frequency correction. | Leave at **0** on TCXO dongles (RTL-SDR Blog v3/v4, NESDR SMArt v5, Airspy). On cheaper crystal dongles, adjust until a known station lines up on its exact frequency. |

> **Live vs. Reconnect:** **Frequency**, **Mode**, **Bandwidth**, **AGC**, and **Gain (dB)** apply **live** while connected. Changing **Sample rate**, **Direct**, or **PPM** requires clicking **Disconnect** and **Connect** for the new setting to take effect.

*(In **Audio input** mode, this row switches to **Channel** (`Mix (L+R)` / `Left` / `Right`) and **Rate** (`Device default` / `48000 Hz` / …).)*

### Interesting Frequencies to Try (Starter Presets)

You can import a ready-made Quick Tune button set via **Presets → Import presets…** using [docs/starter_presets.txt](docs/starter_presets.txt), or tune manually:

| Frequency (kHz) | Mode | What's there | Notes |
| --- | --- | --- | --- |
| `5,000` / `10,000` / `15,000` | `AM` | **WWV / WWVH** (NIST time & frequency) | Great HF propagation check (`Direct: Q` on RTL-SDR v3 / NESDR SMArt v5) |
| `7,850` | `USB` | **CHU Canada** (time signal) | Continuous HF time signal |
| `11,175` / `8,992` | `USB` | **USAF HFGCS** (High Frequency Global Communications System) | EAM voice broadcasts & skyking messages |
| `9,265` / `15,770` | `AM` | **Shortwave Radiogram** (MFSK32/64 digital text & images) | Check <https://swradiogram.net> for current schedule; set Data tab to **Auto (RSID)** |
| `7,074` / `7,110` / `14,074` | `USB` | **40m / 20m HF Digital & Traffic** | Common HF digital/NBEMS/FLAMP regions |
| `88,000` – `108,000` | `WFM` | **Local FM Broadcast** (`200,000 Hz` passband) | `Direct: Off`; easy check on any RTL-SDR / Airspy / HackRF |
| `118,000` – `137,000` | `AM` | **Airband** (ATC / ATIS) | `Direct: Off` |
| `146,520` | `FMN` | **2m National Simplex Calling** (`12,000 Hz` passband) | `Direct: Off` |
| `162,400` – `162,550` | `FMN` | **NOAA Weather Radio (US)** (`12,000 Hz` passband) | 7 channels spaced 25 kHz apart; continuous 24/7 broadcast (`Direct: Off`) |

### First-Time SDR Tips
- **HF (< 24 MHz, e.g. WWV, HFGCS, Shortwave Radiogram, MFSK/FLAMP nets):** Set **Direct: Q (2, HF)** on **RTL-SDR Blog v3** or **Nooelec NESDR SMArt v5**. Leave Direct **Off** on **RTL-SDR Blog v4** (built-in upconverter), **Airspy HF+**, **HackRF**, or when using an external HF upconverter. Generic blue/black RTL2832U dongles lack internal direct-sampling wiring and need an external upconverter for HF.
- **Waterfall controls:** Click to tune, **Shift+Click** (in USB/LSB) to place a signal directly onto the **Data** decoder sweetspot, scroll wheel / `−` `+` to zoom, drag to pan.
- **Avoid feedback in Audio Input mode:** On the **Audio** tab, keep **Play to** unchecked when capturing from a microphone.

---

## Documentation Index

- **[docs/AUDIO_ROUTING.md](docs/AUDIO_ROUTING.md)** — Goal 1 setup: capturing microphone or webpage/browser audio on macOS (BlackHole), Windows (VB-Cable), and Linux (PipeWire/PulseAudio).
- **[docs/SOAPYSDR_SETUP.md](docs/SOAPYSDR_SETUP.md)** — Goal 2 setup: standalone builds vs. from-source SoapySDR setup, per-hardware tips (RTL-SDR, HackRF, Airspy, SDRplay), and troubleshooting.
- **[docs/API.md](docs/API.md)** — Full `/api/v1` HTTP/JSON API, Hamlib `rigctld`, `ctl` CLI, and headless mode reference.
- **[AGENTS.md](AGENTS.md)** — Architecture, threading model, and contributor guide.

---

## GUI Overview

| Tab | Purpose |
| --- | --- |
| **Listen** | Select **Audio input**, **SoapySDR hardware**, or **Simulated IQ**; pick device, sample rate, gain/AGC, RTL-SDR direct sampling, PPM, tune frequency/mode/passband, Quick Tune presets, and real-time SDR FFT **Waterfall**. |
| **Audio** | Optional monitor / virtual-cable audio outputs (1 & 2) with gain sliders, plus **Record to file** (WAV, M4A, MP4). |
| **Automation** | Enable/configure Hamlib **rigctld** (default `127.0.0.1:4532`) and the **HTTP/JSON API** (default `127.0.0.1:7373/api/v1`). |
| **Data** | Live or audio-file digital mode decoding (`Auto (RSID)`, `MFSK16`, `MFSK32`, `MFSK64`, `Contestia 4-250`), sweetspot, squelch, and decoded text log. |
| **FLAMP** | Automatic or manual assembly and saving of FLAMP file transfers decoded via the Data tab. |
| **Log** | Live application log viewer and log export. |

### Screenshots

<details>
<summary>View all tabs (Audio Input, Audio & Recording, Automation, Data, FLAMP, Log)</summary>

#### Listen — Audio Input Mode (Goal 1: Mic / Webpage Loopback)
![Listen tab in Audio Input mode](docs/images/listen-audio-input.png)

#### Audio Output & Recording
![Audio tab](docs/images/audio-tab.png)

#### Automation (Hamlib rigctld & HTTP/JSON API)
![Automation tab](docs/images/automation-tab.png)

#### Data Decoder (MFSK / Contestia / Auto RSID)
![Data tab](docs/images/data-tab.png)

#### FLAMP File Reception
![FLAMP tab](docs/images/flamp-tab.png)

#### Application Log
![Log tab](docs/images/log-tab.png)

</details>

---

## Running from Source (Developers)

### 1. Python Environment

Use a virtual environment (venv, pyenv, or conda) rather than system Python:

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

To use real SDR hardware when running from source, install SoapySDR and your driver plugin(s) (see [docs/SOAPYSDR_SETUP.md](docs/SOAPYSDR_SETUP.md)).

### 2. Build the Native Digital Decoder

```bash
python build_decoder.py
```

This builds `build/decoder/sdr-data-decoder` (or `.exe` on Windows).

### 3. Run

```bash
# Desktop GUI
python run_sdrclient.py

# Headless mode (no Qt required): HTTP API + rigctld
python run_sdrclient.py --headless --source audio --device "BlackHole 2ch"
python run_sdrclient.py --headless --source soapysdr --device "driver=rtlsdr" --freq-khz 146520 --mode FMN
python run_sdrclient.py --headless --source soapysdr --device "driver=airspyhf" --freq-khz 7074 --mode USB
python run_sdrclient.py --headless --source sim --freq-khz 7074 --mode USB

# CLI remote control (talks to a running GUI or headless instance)
python run_sdrclient.py ctl devices
python run_sdrclient.py ctl status
python run_sdrclient.py ctl connect audio --device "BlackHole 2ch" --wait 5
python run_sdrclient.py ctl connect soapysdr --device "driver=rtlsdr" --wait 5
python run_sdrclient.py ctl data-start --mode AUTO
python run_sdrclient.py ctl flamp-configure --dir ~/Downloads/flamp --auto-save
```

### 4. Run Tests

```bash
python -m unittest discover -s tests -v
```

Tests require no physical audio hardware or SDR dongle—`SoapySDR` and `sounddevice` are mocked in backend unit tests, and `SimulatedIqBackend` exercises the full IQ demodulator, waterfall, recording, API, `rigctld`, and offscreen Qt GUI pipeline.

---

## License & Attribution

Licensed under **GPL-3.0-or-later** (see [LICENSE](LICENSE)). Derived from `jeffreycentex/kiwisdr-remote-client`, with bundled `fldigi-core` modem sources (GPL) and SoapySDR/driver modules in standalone builds.
