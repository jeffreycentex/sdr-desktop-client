# Audio Routing Guide (Goal 1: Microphone & Webpage Audio)

SDR Desktop Client's **Audio input** backend captures mono PCM from any PortAudio input device and feeds it straight into **Data** (MFSK16/32/64, Contestia 4-250, Auto RSID), **FLAMP**, **Recording**, and the **HTTP API** (`/api/v1/audio/clip`, `/api/v1/audio/stream`).

This guide covers:
1. Capturing from a **microphone or line-in** (e.g., radio audio cable)
2. Capturing **audio playing from a webpage/browser** (e.g., WebSDR, online KiwiSDR, YouTube/broadcast streams) on macOS, Windows, and Linux
3. Avoiding audio feedback loops

---

## Quick Checklist

1. On the **Listen** tab, set **Source** to **Audio input (mic / webpage loopback)**.
2. Choose your input device in **Device** (click **Refresh** if you just plugged in a USB interface or installed a virtual loopback driver).
3. Leave **Channel** on `Mix (L+R)` unless your radio interface puts RX audio on only the Left or Right channel.
4. Click **Connect**. The **Signal** meter will move with the incoming audio level.
5. Switch to **Data**, choose a mode (e.g., `Auto (RSID)` or `MFSK32`), and click **Start decoding**.
6. Switch to **FLAMP**, verify your receive folder and **Automatically save completed files**, and incoming FLAMP blocks will assemble automatically.

> **Important (Feedback Prevention):** On the **Audio** tab, keep **Play to** **unchecked** when capturing from a microphone—otherwise the app will play the microphone back out through your speakers and create a feedback loop.

---

## macOS: Capturing Webpage / Browser Audio (BlackHole)

macOS does not expose system/browser output as a recording device natively. The standard, free, open-source solution is **BlackHole 2ch**.

### Step 1: Install BlackHole 2ch

Using Homebrew:

```bash
brew install blackhole-2ch
```

Or download the installer from <https://existential.audio/blackhole/>. Restart your browser (or log out/in) if the device does not appear immediately.

### Step 2: Create a Multi-Output Device (Hear AND Decode Simultaneously)

If you set macOS output directly to `BlackHole 2ch`, SDR Desktop Client will receive the webpage audio, but you won't hear it on your speakers/headphones. To do **both**:

1. Open **Audio MIDI Setup** (Spotlight → `Audio MIDI Setup`).
2. Click **`+`** at the bottom-left → **Create Multi-Output Device**.
3. Check **both**:
   - Your speakers or headphones (e.g., *MacBook Pro Speakers* or *External Headphones*)
   - **BlackHole 2ch**
4. Set **Master Device** to your speakers/headphones and enable **Drift Correction** on **BlackHole 2ch**.
5. Open **System Settings → Sound → Output** and select your new **Multi-Output Device** (or select it only while decoding).

### Step 3: Select BlackHole in SDR Desktop Client

1. On the **Listen** tab:
   - **Source**: `Audio input (mic / webpage loopback)`
   - **Device**: `BlackHole 2ch  [Core Audio]`
2. Click **Connect**.
3. Play audio in your browser (e.g., a WebSDR or online net recording). You should see the **Signal** meter respond immediately.

### macOS Microphone Permission Note

macOS treats *all* CoreAudio inputs (including BlackHole and USB soundcards) as "Microphone" access. The first time you run Python/SDR Desktop Client, macOS will prompt: *"Terminal (or Python) would like to access the microphone."* Click **Allow**.

If the Signal meter stays completely silent (`-127 dBm`) even though audio is playing:
- Open **System Settings → Privacy & Security → Microphone** and ensure your terminal app (Terminal / iTerm2 / VS Code) or Python is enabled.

---

## Windows: Capturing Webpage / Browser Audio

You have two solid options on Windows:

### Option A: VB-Cable (Recommended)

1. Install **VB-Cable** from <https://vb-audio.com/Cable/> and reboot.
2. In Windows **Sound Settings → App volume and device preferences** (or **Volume Mixer**), route your browser's output to **CABLE Input (VB-Audio Virtual Cable)**.
3. *(Optional, to hear it too)*: Open **Sound Control Panel → Recording → CABLE Output → Properties → Listen** and check **Listen to this device** → select your speakers/headphones.
4. In SDR Desktop Client (**Listen** tab):
   - **Source**: `Audio input (mic / webpage loopback)`
   - **Device**: `CABLE Output (VB-Audio Virtual Cable)  [Windows WASAPI]` (or MME/DirectSound)
5. Click **Connect**.

### Option B: Stereo Mix (Built-in on many Realtek soundcards)

1. Open **Sound Control Panel → Recording**, right-click empty space → **Show Disabled Devices**.
2. Enable **Stereo Mix**.
3. Select **Stereo Mix** as the input device in SDR Desktop Client.

---

## Linux: Capturing Webpage / Browser Audio (PipeWire / PulseAudio)

On Linux with PipeWire (`pipewire-pulse`) or PulseAudio, every output sink automatically has a `.monitor` source!

1. List available sources:
   ```bash
   pactl list short sources
   ```
   Look for an entry ending in `.monitor` (e.g., `alsa_output.pci-0000_00_1f.3.analog-stereo.monitor`).
2. In SDR Desktop Client (**Listen** tab), select:
   - `PulseAudio/PipeWire source: <your-sink>.monitor`
3. Click **Connect**.

### Dedicated Virtual Sink (Isolate Browser Audio from System Sounds)

If you don't want desktop notification sounds interrupting FLAMP decoding:

```bash
pactl load-module module-null-sink sink_name=WebAudio sink_properties=device.description=WebAudio
```

1. Open `pavucontrol` → **Playback** tab → move your browser tab to **WebAudio**.
2. In SDR Desktop Client, select `PulseAudio/PipeWire source: WebAudio.monitor`.

---

## Using Audio Input via Headless Mode or CLI

```bash
# List all discovered audio inputs (and SoapySDR devices)
python run_sdrclient.py ctl devices

# Start headless directly on BlackHole 2ch
python run_sdrclient.py --headless --source audio --device "BlackHole 2ch"

# Or connect a running instance over the API
python run_sdrclient.py ctl connect audio --device "BlackHole 2ch" --audio-channel mix --wait 5
python run_sdrclient.py ctl data-start --mode AUTO
python run_sdrclient.py ctl flamp-configure --dir ~/Downloads/flamp --auto-save
```
