# SoapySDR Hardware Setup Guide (Goal 2)

SDR Desktop Client uses **SoapySDR** to talk to local consumer SDR hardware—including **RTL-SDR**, **HackRF One**, **Airspy (R2 / Mini / HF+)**, **SDRplay**, **LimeSDR**, and **PlutoSDR**—through one uniform driver layer.

Unlike a KiwiSDR (which demodulates on a remote server), SoapySDR streams raw broadband **IQ** samples over USB. SDR Desktop Client handles the rest locally using NumPy + SciPy:
- Digital down-conversion (DDC) with DC-spike avoidance
- **USB**, **LSB**, **AM**, **AMN**, **AMW**, and **FMN** demodulation + AGC
- Passband S-meter (RSSI)
- Real-time FFT **Waterfall**
- Full routing to **Data** (MFSK/Contestia/RSID), **FLAMP**, **Recording**, **Audio Output**, **rigctld**, and **HTTP API**

---

## 0. Standalone Release Builds (SoapySDR Bundled!)

If you download a prebuilt release archive (built via [sdrclient.spec](../sdrclient.spec) and `.github/workflows/build.yml`), **SoapySDR and the driver plugins for RTL-SDR, HackRF, Airspy, and Airspy HF+ are bundled inside the app** (`soapy-modules/`):

- **macOS (`SDR Desktop Client.app`)**: Plug in your RTL-SDR / HackRF / Airspy and run the app—no Homebrew or SoapySDR install required.
- **Windows (`SDR Desktop Client.exe`)**: No SoapySDR or PothosSDR install required. For RTL-SDR dongles, you still need to run **Zadig** once to install the **WinUSB** driver (see Windows section below).
- **Linux**: Just ensure USB permissions (`plugdev` / udev rules) and blacklist `dvb_usb_rtl28xxu` for RTL-SDR.

If you are **running from source** (`python run_sdrclient.py`), follow Section 1 below.

---

## 1. Installing SoapySDR & Device Drivers (From Source)

### macOS (Homebrew)

1. Install SoapySDR core + the driver modules for your hardware:

   ```bash
   brew install soapysdr

   # Install the plugin(s) for your hardware:
   brew install soapyrtlsdr      # RTL-SDR (RTL2832U / RTL-SDR Blog v3 & v4)
   brew install soapyhackrf      # HackRF One
   brew install soapyairspy      # Airspy R2 / Mini
   brew install soapyairspyhf    # Airspy HF+ / Discovery
   brew install soapysdrplay     # SDRplay (also requires SDRplay API installer)
   ```

2. Verify hardware detection from the terminal:

   ```bash
   SoapySDRUtil --info
   SoapySDRUtil --find
   ```

   With an RTL-SDR plugged in, `SoapySDRUtil --find` should print something like:

   ```text
   Found device 0
     driver = rtlsdr
     label = Generic RTL2832U OEM :: 00000001
     manufacturer = Realtek
     product = RTL2832UHIDIR
     serial = 00000001
   ```

3. **Python bindings & virtualenv note (Important on macOS!):**

   Homebrew installs the `SoapySDR` Python module into Homebrew's Python site-packages (e.g., `/opt/homebrew/lib/python3.14/site-packages`). If you run SDR Desktop Client inside a `pyenv` or `venv` environment that uses a different Python minor version, `import SoapySDR` will fail unless Python can find the matching compiled `_SoapySDR*.so` extension.

   **Quick test:**
   ```bash
   python -c "import SoapySDR; print(SoapySDR.getAPIVersion(), SoapySDR.Device.enumerate())"
   ```

   **Two clean ways to make Python + SoapySDR match on macOS:**
   - **Option A (Simplest — use Homebrew's matching Python for your venv):**
     ```bash
     /opt/homebrew/bin/python3.14 -m venv --system-site-packages .venv
     source .venv/bin/activate
     pip install -r requirements.txt
     ```
     Using `--system-site-packages` with Homebrew's Python lets the venv see Homebrew's `SoapySDR` bindings automatically while still keeping your pip packages isolated from system Python!
   - **Option B (Conda / Radioconda — works on macOS, Linux, and Windows):**
     ```bash
     conda create -n sdrclient -c conda-forge python=3.12 soapysdr soapysdr-module-rtlsdr soapysdr-module-hackrf soapysdr-module-airspy numpy scipy pyside6 python-sounddevice
     conda activate sdrclient
     ```

---

### Linux (Debian / Ubuntu / Raspberry Pi OS)

1. Install SoapySDR, Python bindings, and drivers:

   ```bash
   sudo apt update
   sudo apt install python3-soapysdr soapysdr-tools libportaudio2

   # Hardware driver modules (install what you own):
   sudo apt install soapysdr-module-rtlsdr      # RTL-SDR
   sudo apt install soapysdr-module-hackrf      # HackRF One
   sudo apt install soapysdr-module-airspy      # Airspy
   sudo apt install soapysdr-module-lms7        # LimeSDR
   ```

2. **RTL-SDR kernel module blacklist (Linux):**
   Linux often loads the TV tuner driver `dvb_usb_rtl28xxu`, which blocks SoapySDR from opening the dongle. Blacklist it once:

   ```bash
   echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf
   sudo modprobe -r dvb_usb_rtl28xxu
   ```

3. **USB permissions (udev rules):**
   Ensure your user has permission to open the USB device (usually installed by `rtl-sdr` / `hackrf` packages, or add yourself to `plugdev` and replug the dongle):

   ```bash
   sudo usermod -aG plugdev $USER
   ```

4. If using a `venv` on Linux, create it with `--system-site-packages` so it sees `python3-soapysdr`:

   ```bash
   python3 -m venv --system-site-packages .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

---

### Windows

1. **Recommended: Radioconda / conda-forge** (easiest way to get matching Python + SoapySDR + all drivers on Windows):
   - Install [Radioconda](https://github.com/ryanvolz/radioconda) or Miniforge.
   - Create an environment with `soapysdr`, `soapysdr-module-rtlsdr`, `soapysdr-module-hackrf`, `soapysdr-module-airspy`, `numpy`, `scipy`, `pyside6`, `python-sounddevice`.
2. **RTL-SDR USB Driver (Zadig):**
   - Download [Zadig](https://zadig.akeo.ie/).
   - Options → **List All Devices** → select **Bulk-In, Interface (Interface 0)** (your RTL2832U dongle).
   - Install **WinUSB** driver.
3. Verify in PowerShell / Conda Prompt:
   ```powershell
   SoapySDRUtil --find
   python -c "import SoapySDR; print(SoapySDR.Device.enumerate())"
   ```

---

## 2. Hardware-Specific Notes & Recommended Settings

### RTL-SDR (RTL-SDR Blog v3 / v4 / Generic RTL2832U)

- **Normal frequency range:** ~24 MHz – 1766 MHz (VHF/UHF, airband, NOAA weather, 2m/70cm ham).
- **HF reception (< 24 MHz, e.g. 40m/20m MFSK & FLAMP):**
  - **RTL-SDR Blog v4** has a built-in HF upconverter handled automatically by the updated `librtlsdr` driver (leave **Direct sampling** = `Off`).
  - **RTL-SDR Blog v3** uses **Direct Sampling (Q-branch)**: in the GUI set **Direct: Q (2, HF)**, or via API/CLI pass `--direct-sampling 2` (or device args `driver=rtlsdr,direct_samp=2`).
  - **Generic v2/blue dongles** need an external HF upconverter (e.g., Ham It Up).
- **Recommended sample rate:** `1.024 MS/s` or `2.048 MS/s` (or `240 kS/s` for lowest CPU usage on narrowband HF/VHF).
- **Gain:** Start with **AGC** enabled. In strong-signal urban environments, disable AGC and set manual gain between `15 dB` and `35 dB` to prevent overload/intermod.

### HackRF One

- **Frequency range:** 1 MHz – 6000 MHz (native HF through 6 GHz).
- **Recommended sample rate:** `2.048 MS/s` or `2.4 MS/s` (HackRF's minimum recommended rate is ~2 MS/s).
- **Device args:** `driver=hackrf`
- **Gain:** HackRF has no hardware AGC; uncheck **AGC** and start around `20–32 dB` (disable the RF preamp when connected to an outdoor HF antenna to avoid overloading the front end).

### Airspy R2 / Mini / HF+ Discovery

- **Airspy HF+ Discovery** is outstanding for HF digital modes (MFSK/FLAMP/WSJT-X):
  - **Device args:** `driver=airspyhf`
  - **Sample rate:** `Auto` (selects the device's native rate, e.g., `768 kS/s` or `192 kS/s`).
- **Airspy R2 / Mini** (24 MHz – 1800 MHz):
  - **Device args:** `driver=airspy`

### SDRplay (RSP1A / RSPdx / RSPduo)

- Requires the official SDRplay API service running in the background plus `SoapySDRPlay3`.
- **Device args:** `driver=sdrplay`

---

## 3. Using SoapySDR in SDR Desktop Client

### GUI

1. Open the **Listen** tab.
2. Set **Source** to **SoapySDR hardware (RTL-SDR, HackRF, Airspy…)**.
3. Click **Refresh** to populate connected devices, or type SoapySDR arguments directly (e.g., `driver=rtlsdr` or `driver=rtlsdr,serial=00000001`).
4. Choose **Sample rate**, **AGC / Gain**, **Direct sampling** (if using RTL-SDR v3 on HF), and **PPM** correction.
5. Click **Connect**.
6. Use the **Tuning** box, **Quick Tune** presets, or click/drag/scroll directly on the **Waterfall**:
   - **Click**: tune to that frequency
   - **Shift+Click** (in USB/LSB): place that signal right onto the **Data** decoder's sweetspot
   - **Scroll wheel** or **− / +**: zoom in/out
   - **Drag**: pan across the captured IQ bandwidth

### Headless & CLI

```bash
# Discover connected SoapySDR devices
python run_sdrclient.py ctl devices

# Connect RTL-SDR on 2m FM (146.520 MHz)
python run_sdrclient.py ctl connect soapysdr --device "driver=rtlsdr" --sample-rate 1024000 --wait 5
python run_sdrclient.py ctl tune --khz 146520 --mode FMN

# Connect RTL-SDR v3 on 40m HF (7074 kHz USB) using Q-branch direct sampling
python run_sdrclient.py ctl connect soapysdr --device "driver=rtlsdr" --direct-sampling 2 --sample-rate 1024000 --wait 5
python run_sdrclient.py ctl tune --khz 7074 --mode USB
python run_sdrclient.py ctl data-start --mode AUTO

# Adjust gain live without reconnecting
python run_sdrclient.py ctl gain --no-agc --gain 28
```

---

## 4. Troubleshooting

| Symptom | Cause & Fix |
| --- | --- |
| `SoapySDR Python bindings are not installed` | Your active Python cannot `import SoapySDR`. Check `which python` vs. where Homebrew/apt/conda installed SoapySDR (see Section 1). |
| `SoapySDRUtil --find` returns empty | Missing driver plugin (`soapyrtlsdr`, etc.), USB cable is charge-only, Linux `dvb_usb_rtl28xxu` not blacklisted, or Windows Zadig WinUSB driver not installed. |
| Strong spike right in the middle of the waterfall | Normal SDR LO DC offset. SDR Desktop Client automatically tunes the hardware LO 50 kHz away from your dial frequency so the DC spike stays out of your audio passband. |
| High CPU usage | Lower the SDR sample rate to `240 kS/s` or `1.024 MS/s`, or reduce the waterfall speed (e.g., `5/s`). |
| Signals slightly off frequency | Set the **PPM** correction field (e.g., `+2` to `+60` ppm on older crystal RTL-SDRs; TCXO dongles like RTL-SDR v3/v4 are usually within `±1 ppm`). |
