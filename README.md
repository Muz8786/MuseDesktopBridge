# Muse Desktop Bridge


A lightweight, low-latency **Windows-to-Chrome desktop bridge** built with Python, FastAPI, WebSockets, Windows Graphics Capture (WGC), OpenCV dirty-rectangle diffing, Windows UI Automation (UIA), and Win32 `SendInput`.

It streams your Windows desktop (or an individual application window) into Google Chrome over binary WebSockets and translates explicitly authorized pointer, keyboard, and UIA element actions back into desktop interactions—while keeping the user strictly in control on `127.0.0.1`.

![Muse Desktop Bridge Demo](docs/demo.gif)

---

## Architecture

```text
Windows Desktop / Window
   └─► Windows Graphics Capture (WGC) / PrintWindow / MSS
         └─► Z-Order Anti-Recursion Mask (hides bridge window from desktop capture)
               └─► OpenCV 1/4-Res Dirty-Rect Diff + Adaptive JPEG Encoder
                     └─► Binary WebSocket ("MDBF" header + patches, no Base64)
                           └─► Chrome Canvas (Persistent offscreen patch buffer + local cursor)
                                 └─► Authorized Input / UIA Element Actions
                                       └─► SecurityManager + CoordinateMapper (125% DPI aware)
                                             └─► UIA Invoke / ValuePattern OR Win32 SendInput
```

---

## Key Features

### Performance & Streaming
- **Windows Graphics Capture (WGC)**: Hardware-composited capture with automatic crash recovery (`WGC -> PrintWindow -> MSS`).
- **Dirty-Rectangle Diff Streaming**: Compares 1/4-res area-averaged frames and transmits only changed patches (`126.7 KB` -> `4.0 KB` average frame size on 1080p localized updates; `0 bytes` when static).
- **Adaptive FPS & Quality**: Boosts JPEG quality on small text updates (`88–92`), throttles static screens, and scales heavy-motion keyframes to `75%` before browser upscaling.
- **Local Cursor Overlay**: Excludes OS cursor from frame diffs (`cursor_capture=False`) and renders the pointer locally in Chrome.
- **Anti-Recursion Mirror Mask**: Excludes visible pixels of the `Muse Desktop Bridge` window during whole-desktop capture while preserving foreground windows stacked above it (`GW_HWNDPREV`). *(Note: Win32 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` returns `ERROR_ACCESS_DENIED (5)` when called cross-process on Chrome, so Z-order masking is used instead—see [LIMITATIONS.md](LIMITATIONS.md).)*

### Safety & Security
- **Localhost Only**: Strictly binds to `127.0.0.1` (`localhost` / `::1`) and blocks non-localhost `Host` headers (DNS rebinding protection) and cross-origin WebSockets.
- **View-Only by Default**: Capture always begins in `View Only`; enabling `Safe Control` or `Full Control` requires explicit user confirmation.
- **Safe Control Guards**: Prompts for confirmation before destructive UIA actions (`Close`, `Delete`, `Don't Save`), `Delete`, or `Enter` inside terminals, and blocks sensitive shortcuts (`Alt+F4`, `Win+R`, `Ctrl+Alt+Del`).
- **60s Idle Auto View-Only & Hardware Kill Switch**: Reverts automatically to `View Only` after 60s of inactivity, releases all keys/buttons on disconnect, and supports global `Ctrl+Alt+Shift+Esc` (`RegisterHotKey`, zero keylogging).
- **In-Memory Action Log & Clipboard Sync**: Records timestamped actions with typed text redacted (`<redacted:N chars>`); host clipboard access is blocked in `View Only`.

### Agent Accuracy & Agent Command Mode (v2.2.0)
- **Agent Command Panel (`Full Control` / `Safe Control`)**: Paste one or more JSON commands (one per line) directly in the browser UI and click **Run** (or press `Ctrl+Enter`) to execute sequentially via localhost REST APIs (`/api/uia/act` and `/api/agent/command`), stopping on the first error and printing each JSON result below.
- **Reliable Text Typing & UIA Readback Verification**: `type` commands prefer atomic `CF_UNICODETEXT` clipboard paste (`Ctrl+V` with automatic previous clipboard restoration) for GUI apps and fall back to per-character `KEYEVENTF_UNICODE` `SendInput` (`3ms` key hold + `22ms` inter-character pacing) for terminals/fallback retries; `open_app` waits `500ms` and focuses editable UIA controls (`Document`/`Edit`); after typing, UIA text readback returns `"verified": true/false` and retries once on mismatch.
- **Supported Agent Commands**:
  ```json
  {"action":"open_app","name":"notepad"}
  {"action":"uia_act","name":"Text editor"}
  {"action":"type","text":"hello"}
  {"action":"key","key":"Enter"}
  {"action":"click","x":0.5,"y":0.5}
  {"action":"scroll","x":0.5,"y":0.5,"delta_y":-120}
  {"action":"wait","ms":500}
  ```
- **Click-by-UIA-Element (`POST /api/uia/act`)**: Locates controls by `name` or `automation_id`, supports `wait_ms`, invokes via UIA `InvokePattern` or DPI-exact screen center click, verifies screen change, and retries once if unchanged.
- **Phase 1 Muse Compatibility Probe (`frontend/diagnostics.html`)**: Standalone/served diagnostic page testing DOM buttons, text inputs, scrollable regions, pure `<canvas>` coordinate hits, and `isTrusted` signals.

---

## Project Structure

```text
MuseDesktopBridge/
├── backend/
│   ├── server.py             # FastAPI + Binary WebSocket server & security middleware
│   ├── capture.py            # WGC / PrintWindow / MSS + dirty-rect & adaptive encoder
│   ├── window_manager.py     # Per-Monitor v2 DPI awareness, Z-order mask, UIPI check
│   ├── coordinate_mapper.py  # Normalized <-> physical pixel mapping
│   ├── input_controller.py   # Win32 SendInput + key release tracking + MockInputBackend
│   ├── security.py           # Token/origin auth, presets, action log, idle timeout
│   └── uia_bridge.py         # Windows UI Automation inspection, wait & invoke
├── frontend/
│   ├── index.html            # Minimal whole-screen remote control UI
│   ├── diagnostics.html      # Standalone/served Muse compatibility probe
│   ├── style.css             # Dark minimal theme
│   └── app.js                # Dirty-patch decoder, pointer/key handler, log drawer
├── tests/                    # Automated unit, integration, Chrome CDP & benchmark suites
├── docs/
│   └── demo.gif              # Sanitized live demo capture
├── SECURITY.md               # Security architecture & threat model
├── COMPATIBILITY.md          # Muse, recursion & focus investigation notes
├── RESULTS.md                # Measured test & benchmark results
├── LIMITATIONS.md            # OS, UIPI, WDA & browser boundaries
├── requirements.txt
├── setup.bat
├── start.bat
└── LICENSE                   # MIT License
```

---

## Quick Start (Windows 10/11, Python 3.10+)

1. **Install dependencies** (creates `.venv` and verifies modules):
   ```bat
   setup.bat
   ```
2. **Start the bridge & open Google Chrome**:
   ```bat
   start.bat
   ```
   - Open `start.bat --diag` (or `frontend/diagnostics.html` directly) for Phase 1 Muse compatibility testing.
   - Optional extra security: set `set MUSE_REQUIRE_APPROVAL_CODE=1` before `start.bat` to require a 6-digit terminal PIN before enabling control.
3. **Stop safely**:
   Click **Stop** in the toolbar, press **`Ctrl+Alt+Shift+Esc`** anywhere on your laptop, or press `Ctrl+C` in the server console.

---

## Running Automated Tests

All automated tests use `MockInputBackend` for input dispatch so they do not hijack your live cursor:

```bat
set PYTHONPATH=.
pytest -v -B -p no:cacheprovider tests/
```

See [RESULTS.md](RESULTS.md) for measured hardware benchmarks and test output, and [SECURITY.md](SECURITY.md) before modifying any network or input behavior.

---

## License

Released under the [MIT License](LICENSE).
