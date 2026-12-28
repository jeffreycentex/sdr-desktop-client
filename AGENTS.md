# AGENTS.md

Guidance for contributors and coding agents working on **SDR Desktop Client**.

## Project Heritage & Scope
- Derived as a subtraction and backend replacement from `jeffreycentex/kiwisdr-remote-client` (GPL-3.0-or-later). Preserve GPL headers and attribution.
- **First priority**: Keep **Automation** (`/api/v1`, `rigctld`, `ctl`, `--headless`), **Data** (`digital.py`, `rsid.py`, `native/`, `third_party/fldigi-core/`), and **FLAMP** (`flamp.py`) intact and reliable.
- **Goal 1**: Local audio input (`AudioInputBackend` via `sounddevice.InputStream`) for microphones, line-in, and webpage/browser loopback audio feeding Data, FLAMP, Recording, and API.
- **Goal 2**: Local consumer SDR hardware (`SoapySdrBackend` via `SoapySDR` + `IqDemodulator` in `demod.py` + local FFT `WaterfallController` in `waterfall.py`).
- **DSP**: Intentionally omitted. `SdrService.dsp_info()` and `api_set_dsp()` return `None`; `POST /api/v1/dsp` returns `{"ok": true, "dsp": null}` and `capabilities.dsp` is `false`.

## Layout
- `sdrclient/state.py`: `TuneState`, `SourceSpec`, mode aliases, passband rules. Frequencies are in **Hz**.
- `sdrclient/demod.py`: `IqDemodulator` (NumPy + SciPy). Stateful multi-stage complex decimator, Weaver/complex-bandpass USB/LSB, envelope AM/AMN/AMW, quadrature FMN, AGC, and passband RSSI.
- `sdrclient/backends.py`: `AudioInputBackend`, `SoapySdrBackend`, `SimulatedIqBackend`, and device discovery (`list_all_sources`, `list_soapysdr_devices`).
- `sdrclient/radio.py`: `RadioController`. Owns one worker thread running the active backend and fans out mono int16 PCM to sinks (`SoundCardSink`, `BufferedFileSink`, `DataDecoderSink`), rolling audio ring, live HTTP stream subscribers, and `WaterfallController`.
- `sdrclient/waterfall.py`: Qt-free local IQ FFT waterfall controller (`WaterfallController`, `WaterfallAxis`, `Viewport`).
- `sdrclient/waterfall_view.py`: Qt waterfall panel on Listen.
- `sdrclient/service.py`: `SdrService` (**Qt-free**). Single entry point for connect, disconnect, tune, gain, recording, Data, FLAMP, and audio clips.
- `sdrclient/commands.py`: Bounded synchronous command queue (`@command`) serializing service mutations.
- `sdrclient/api.py`: Stdlib `ThreadingHTTPServer` implementing `/api/v1`.
- `sdrclient/ctl.py`: Stdlib-only CLI and `ApiClient`.
- `sdrclient/rigctld.py`: Hamlib NET rigctl (model 2) server.
- `sdrclient/headless.py`: `--headless` entry point (must never import PySide6).
- `sdrclient/digital.py`, `rsid.py`, `audiofile.py`, `flamp.py`: Bundled GPL modem bridge and FLAMP file assembler.
- `sdrclient/sinks.py`: `SoundCardSink`, `WavSink`, `M4aSink`, input/output device enumeration.
- `sdrclient/gui.py`: PySide6 main window (`Listen`, `Audio`, `Automation`, `Data`, `FLAMP`, `Log` tabs; no `DSP` tab).
- `native/` & `third_party/fldigi-core/` & `build_decoder.py`: C++17 native digital decoder (`build/decoder/sdr-data-decoder`).

## Threading & Locking Rules
- All GUI/API/rigctld mutations go through `SdrService` (`@command`).
- Never call `radio.connect()` or `radio.disconnect()` while holding `SdrService._lock`, and never take `SdrService._lock` inside `_on_radio_event`.
- In `AudioInputBackend`, the PortAudio callback only enqueues into a bounded `queue.Queue`; all processing and sink writes happen on the backend worker thread.
- In `SoapySdrBackend`, hardware retuning only occurs when the target frequency moves outside `±35%` of the current IQ bandwidth; smaller retunes shift in software via `IqDemodulator.configure(offset_hz=...)`.

## Run & Test
```bash
python build_decoder.py
python run_sdrclient.py
python run_sdrclient.py --headless --source sim
python -m unittest discover -s tests -v
```
- All tests run without physical SDR or audio hardware.
- Keep `docs/API.md`, `docs/AUDIO_ROUTING.md`, and `docs/SOAPYSDR_SETUP.md` in step with code changes.
