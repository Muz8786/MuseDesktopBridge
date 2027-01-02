# Verification & Benchmark Results

All results below were **measured directly** on this host system (`Windows-10-10.0.26300-SP0`, 4 CPUs, `1920x1080` display at `120 DPI / 125% scaling`, Python `3.11.3`). No numbers are fabricated or extrapolated.

---

## 1. Automated Test Suite (`pytest`)
Executed command:
```bat
pytest -v -p no:cacheprovider tests/
```
Result: **23 passed** (0 failed, 0 skipped).

| Test File | Scope & Verification Type | Result |
| :--- | :--- | :--- |
| `tests/test_agent_type.py` | Unit + FastAPI mock integration: clipboard paste preference & restoration, paced per-character `KEYEVENTF_UNICODE` `SendInput` fallback, UIA readback `verified` match/mismatch single-retry behavior | **4/4 PASSED** |
| `tests/test_coordinate_mapper.py` | Unit tests: browser zoom/DPR, aspect-ratio letterboxing, margin rejection, DPI offsets, negative secondary monitor coords, out-of-range bounds | **4/4 PASSED** |
| `tests/test_dirty_rects.py` | Unit tests: static frame skip (`0` rects), localized typing diff patch (`< 5%`), full-scroll keyframe promotion, adaptive quality boost, snapshot keyframe, Z-order-aware bridge mirror masking & behind-layer compositing | **4/4 PASSED** |
| `tests/test_notepad_type_e2e.py` | Live Windows 11 Notepad + Win32 `Text` E2E: short & 132-char long sentence `Agent Command` `type` exact match (`verified: true`), clipboard preservation, `open_app("notepad")` -> immediate `type`, and 22ms `KEYEVENTF_UNICODE` fallback on Win32 `Text` | **3/3 PASSED** |
| `tests/test_security.py` | Unit tests: localhost-only binding enforcement, WS Origin allowlist, explicit human approval gate, target boundary clamping, sensitive OS shortcut blocking, emergency stop, `safe_control` terminal Enter / Close / Delete confirmation guard, text redaction in `ActionLog`, 60s idle auto view-only | **5/5 PASSED** |
| `tests/test_server_integration.py` | FastAPI + WebSocket integration (`MockInputBackend`): 401 auth rejection, 4403 malicious Origin rejection, binary `MDBF` frames, view-only rejection, authorized click/text/key, auto-release on WS disconnect, `ActionLog`, destructive `uia_act` guard, self-target rejection | **1/1 PASSED** |
| `tests/test_capture_and_chrome.py` | Live Windows + Headless Google Chrome CDP E2E: occluded (`HWND_BOTTOM`) WGC & PrintWindow capture; Chrome CDP driving all 6 probes on `diagnostics.html` (`isTrusted=true`); Chrome auto-starting whole-screen mirror on `index.html`, enabling `Safe Control`, `Full Control`, Agent Command sequential batch & stop-on-error | **2/2 PASSED** |

*(Note: `MockInputBackend` was used during WebSocket/Chrome E2E tests to avoid hijacking the active desktop cursor during automated test execution.)*

---

## 2. Empirical Hardware & Latency Benchmarks (`tests/benchmark_performance.py`)
Measured after adding dirty-rectangle diffing, adaptive quality/FPS, heavy-motion 75% keyframe scaling, and local cursor overlay (cursor excluded from WGC capture frames). Each capture test ran a 3.0s loop on an animated `960x640` region (`measured_fps = frames_received / total_elapsed_including_stop`, which includes `~0.5s` `stop()` teardown).

### Capture & Dirty-Rect Encoding Performance
| Scenario | Backend | Target FPS | Frames | Measured FPS | First Frame (ms) | Avg Capture (ms) | Avg JPEG Encode (ms) | Avg Frame Size (KB) | Process CPU % | Process RSS Start -> End (MB) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `960x640` Window | **WGC** (`windows-capture`) | 30 | 76 | 21.47 | 107.72 | **4.41** | **0.20** | **2.94** | 20.7% | 69.65 -> 92.11 |
| `960x640` Window | **WGC** (`windows-capture`) | 60 | 152 | 43.31 | 90.52 | **3.57** | **0.15** | **2.79** | 34.7% | 92.11 -> 94.37 |
| `960x640` Window | **PrintWindow** (`PW_RENDERFULLCONTENT`) | 30 | 88 | 29.18 | 58.86 | **20.73** | **0.16** | **2.91** | 25.9% | 94.37 -> 96.91 |
| `1920x1080` Desktop | **WGC** (`windows-capture`) | 30 | 78 | 22.19 | 112.79 | **9.86** | **0.21** | **4.01** | 40.3% | 94.99 -> 107.73 |
| `1920x1080` Desktop | **MSS** (`mss`) | 30 | 59 | 19.23 | 147.84 | **36.47** | **0.52** | **4.53** | 56.6% | 107.73 -> 122.62 |

**Measured Improvement vs. Pre-Dirty-Rect Baseline**:
- `1920x1080` WGC Desktop average frame payload dropped from **126.71 KB** to **4.01 KB** (**31.6× bandwidth reduction**) during localized screen updates.
- `1920x1080` WGC average JPEG encode time dropped from **4.21 ms** to **0.21 ms** (**20× faster**).

### WebSocket, Input, and Accuracy Measurements
- **WebSocket Ping RTT**: `0.49 ms` average (`0.71 ms` max over 20 pings)
- **Frame Delivery Latency (capture publish -> WS client receive)**: `0.87 ms` average (over 25 binary frames)
- **Input Dispatch ACK Latency (`SecurityManager` + `CoordinateMapper` + `MockInputBackend`)**: `1.06 ms` average (`2.62 ms` max over 30 clicks)
- **Input Validation Success Rate**: `30/30 (100%)`
- **Coordinate Translation Max Error**: `0 px` (verified across boundary and interior sample points; `SetCursorPos` pixel accuracy verified at `Delta: (0, 0)` under 125% Windows DPI scaling)

---

## 3. Hardware Video Encoder Inspection
- Inspected GPU hardware via `Win32_VideoController`: **Intel(R) UHD Graphics** (`DriverVersion 31.0.101.5186`); no NVIDIA NVENC or AMD AMF hardware; `ffmpeg` and `av`/`aiortc` are not installed.
- Therefore, **dirty-rectangle JPEG patch streaming + local cursor overlay + adaptive FPS/quality + heavy-motion 75% keyframe scaling** was implemented with zero extra dependencies rather than adding a heavy H.264/FFmpeg dependency stack.
