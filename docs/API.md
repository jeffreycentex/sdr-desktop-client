# HTTP/JSON API & Automation Reference (`/api/v1`)

SDR Desktop Client exposes two automation interfaces—both work in GUI mode (enable them on the **Automation** tab) and in `--headless` mode:

- **HTTP/JSON API**: default `http://127.0.0.1:7373/api/v1`
- **Hamlib `rigctld`** (NET rigctl, model 2): default `127.0.0.1:4532`

Every JSON response includes `"ok": true|false`. Errors return:

```json
{
  "ok": false,
  "error": {
    "code": "bad_request",
    "message": "human-readable explanation"
  }
}
```

## Security Model

- Binds to `127.0.0.1` by default. Binding to a non-loopback address requires an API token (`--api-token` or `$SDRCLIENT_API_TOKEN`).
- When a token is set, pass `Authorization: Bearer <token>` or `X-Api-Token: <token>`.
- `POST` requests must send `Content-Type: application/json`.
- `Host` header must match loopback (or the configured bind address).
- CORS (`OPTIONS`) is always rejected (`405`).
- For remote access across a network, use an encrypted tunnel (SSH port forward, WireGuard, Tailscale).

---

## Endpoints

### `GET /api/v1` — Server Info & Capabilities

Returns version, endpoints, supported sources, and capabilities. Note `capabilities.dsp` is `false`.

```json
{
  "ok": true,
  "api": "sdr-desktop-client",
  "api_version": 1,
  "app_version": "0.1.0",
  "capabilities": {
    "connect": true, "devices": true, "tune": true, "gain": true,
    "record": true, "data": true, "flamp": true,
    "dsp": false,
    "audio": true, "audio_clip": true, "audio_stream": true, "tx": false
  },
  "sources": ["audio", "soapysdr", "sim"],
  "data_modes": ["AUTO", "MFSK16", "MFSK32", "MFSK64", "CONTESTIA-4-250"]
}
```

### `GET /api/v1/devices` — Discover Audio Inputs & SoapySDR Devices

```json
{
  "ok": true,
  "audio_available": true,
  "audio_error": null,
  "audio_inputs": [
    {"key": "BlackHole 2ch|Core Audio", "label": "BlackHole 2ch  [Core Audio]"}
  ],
  "soapysdr_available": true,
  "soapysdr_error": null,
  "sdr_devices": [
    {"args": "driver=rtlsdr,serial=00000001", "label": "Generic RTL2832U (serial 00000001)", "driver": "rtlsdr"}
  ]
}
```

### `GET /api/v1/status` — Current Receiver, Data, FLAMP & Recording Status

Returns `state` (`idle`, `connecting`, `connected`, `failed`), `connected`, `source`, `sample_rate`, `tune`, `s_meter_dbm`, `s_meter`, `recording`, `audio`, `dsp` (`null`), `data`, and `flamp`.

### `POST /api/v1/connect` — Start an Input Source

Connect to local audio, SoapySDR hardware, or simulated IQ.

**Audio input example:**
```json
{
  "source": "audio",
  "device": "BlackHole 2ch",
  "audio_channel": "mix",
  "sample_rate": 48000,
  "wait": 5
}
```

**SoapySDR example:**
```json
{
  "source": "soapysdr",
  "device": "driver=rtlsdr",
  "sample_rate": 1024000,
  "agc": false,
  "gain": 28.0,
  "direct_sampling": 2,
  "ppm": 0.0,
  "wait": 5
}
```

**Simulated IQ example:**
```json
{
  "source": "sim",
  "wait": 3
}
```

Shorthand strings in `"source"` also work: `"audio:BlackHole 2ch"`, `"soapysdr:driver=rtlsdr"`, `"driver=hackrf"`, `"sim"`.

### `POST /api/v1/disconnect` — Stop the Active Source

Disconnects the input source and cleanly closes any active recording.

### `POST /api/v1/tune` — Set Frequency, Mode, or Passband

```json
{"freq_khz": 7074.0, "mode": "USB", "passband": 2800}
```

Accepts `freq_hz` or `freq_khz` (not both), `mode` (`USB`, `LSB`, `AM`, `AMN`, `AMW`, `FMN`, plus hamlib aliases like `PKTUSB`), and `passband` (Hz).

### `POST /api/v1/gain` — Live SDR Gain / AGC Control

```json
{"agc": false, "gain": 28.0}
```

### `POST /api/v1/dsp` — Dropped (Returns `null`)

DSP is omitted in SDR Desktop Client. Requests succeed with:

```json
{"ok": true, "dsp": null}
```

### `POST /api/v1/record/start` & `POST /api/v1/record/stop`

Start/stop a 16-bit WAV recording. Optional fields on start: `path`, `dir`, `name` (template fields `{date}`, `{time}`, `{freq_khz}`, `{mode}`, `{source}`), `max_seconds`.

### Data Decoder Endpoints

- **`POST /api/v1/data/start`**:
  ```json
  {
    "mode": "AUTO",
    "sweetspot_hz": 1500,
    "squelch": true,
    "threshold": 20,
    "log_dir": "~/Downloads/logs"
  }
  ```
  Modes: `AUTO`, `MFSK16`, `MFSK32`, `MFSK64`, `CONTESTIA-4-250`.
- **`POST /api/v1/data/stop`**: Stops decoding and flushes pending FLAMP state.
- **`POST /api/v1/data/squelch`**: `{"squelch": true, "threshold": 25}`.
- **`GET /api/v1/data/text?since=<seq>`**: Incremental decoded text polling.

### FLAMP Endpoints

- **`POST /api/v1/flamp/configure`**: `{"dir": "~/Downloads/flamp", "auto_save": true}`.
- **`POST /api/v1/flamp/clear`**: `{}` (clear all) or `{"id": "A1B2"}` (clear one transfer).

### Audio Output, Clip & Live Stream Endpoints

- **`POST /api/v1/audio`**: `{"mute": true|false}`.
- **`GET /api/v1/audio/clip?seconds=10&source=recent&rate=48000`**: Returns a `audio/wav` clip (`source`: `recent` or `live`; `rate`: `8000`, `16000`, `24000`, or `48000`).
- **`GET /api/v1/audio/stream?rate=48000`**: Streams continuous `audio/wav` PCM.

---

## `ctl` CLI Examples

```bash
python run_sdrclient.py ctl info
python run_sdrclient.py ctl devices
python run_sdrclient.py ctl connect audio --device "BlackHole 2ch" --wait 5
python run_sdrclient.py ctl connect soapysdr --device "driver=rtlsdr" --direct-sampling 2 --wait 5
python run_sdrclient.py ctl tune --khz 7074 --mode USB
python run_sdrclient.py ctl data-start --mode AUTO
python run_sdrclient.py ctl data-text --since 0
python run_sdrclient.py ctl flamp-configure --dir ~/Downloads/flamp --auto-save
python run_sdrclient.py ctl record-start --name "{date}_net" --max-seconds 1800
python run_sdrclient.py ctl audio-clip --seconds 5 --out clip.wav
python run_sdrclient.py ctl disconnect
```

## Python `ApiClient` Example

`sdrclient/ctl.py` uses the Python standard library only, so automation scripts can import or copy `ApiClient`:

```python
from sdrclient.ctl import ApiClient

cli = ApiClient("127.0.0.1", 7373)
print(cli.devices())
cli.connect("soapysdr", device="driver=rtlsdr", direct_sampling=2, wait=5)
cli.tune(freq_khz=7074.0, mode="USB")
cli.flamp_configure(dir="~/Downloads/flamp", auto_save=True)
cli.data_start(mode="AUTO", sweetspot_hz=1500)
```
