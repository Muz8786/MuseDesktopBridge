# Security Policy & Architecture

> **⚠️ WARNING: Localhost only. Never expose to the internet. Anyone with access to this server controls your PC.**

## Threat Model & Core Protections

Muse Desktop Bridge is strictly designed as a **single-machine localhost bridge** (`127.0.0.1`). It does not provide remote internet tunneling, multi-tenant auth, or public TLS termination.

### Implemented Controls
1. **Localhost-Only Binding & DNS Rebinding Defense**:
   - Server startup refuses any host other than `127.0.0.1`, `localhost`, or `::1`.
   - HTTP middleware rejects requests with non-localhost `Host` headers (`403`).
   - `/api/session/bootstrap` checks `Sec-Fetch-Site` (`same-origin` / `none`) and client IP.
2. **Session Token & WebSocket Origin Validation**:
   - Every startup generates a fresh 256-bit cryptographic `session_token` (`secrets.token_urlsafe(32)`).
   - API endpoints require `X-Bridge-Token`; WebSocket `/ws/bridge` requires both a valid `?token=` and an exact `Origin` matching `http://127.0.0.1:<port>` or `http://localhost:<port>`.
3. **Browser Hardening Headers**:
   - All HTTP responses include `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and a strict `Content-Security-Policy` restricting connections to localhost WebSockets.
4. **View-Only by Default & Explicit Human Approval**:
   - Capture starts in `View Only`. Enabling `Safe Control` or `Full Control` requires explicit confirmation in the browser modal (`human_confirmed=true`).
   - Optional out-of-band 6-digit terminal approval PIN mode can be enforced via `MUSE_REQUIRE_APPROVAL_CODE=1`.
5. **Safe Control Destructive-Action Guards**:
   - Blocks sensitive OS shortcuts (`Alt+F4`, `Win+R`, `Win+L`, `Ctrl+Alt+Delete`, `Alt+Tab`, `Ctrl+Shift+Esc`) unless `Full Control` is explicitly chosen.
   - Requires confirmation before UIA actions targeting destructive labels (`Close`, `Close Tab`, `Exit`, `Delete`, `Don't Save`) or pressing `Enter` inside terminal processes (`cmd.exe`, `powershell.exe`, `WindowsTerminal.exe`).
6. **60-Second Idle Auto View-Only & Hardware Kill Switch**:
   - Control automatically reverts to `View Only` and releases all held keys/mouse buttons after 60 seconds without input.
   - Pressing `Ctrl+Alt+Shift+Esc` anywhere on Windows triggers `RegisterHotKey` emergency stop immediately (zero keylogging; no other keys are intercepted).
   - WebSocket disconnection automatically calls `release_all()` and revokes control.
7. **Clipboard, Agent Command & Privacy Boundaries**:
   - Host clipboard read/write (`GET/POST /api/clipboard`) and Agent Command execution (`POST /api/agent/command`, `POST /api/uia/act`) are blocked (`403`) in `View Only` mode.
   - `open_app` inside `/api/agent/command` never uses `shell=True` or arbitrary paths; it enforces a strict built-in allowlist (`notepad`, `calculator`/`calc`, `paint`/`mspaint`, `explorer`).
   - In-memory `ActionLog` redacts typed text (`<redacted:N chars>`) and never writes screenshots or keystrokes to disk.
   - Respects Windows UIPI (refuses to inject input into Administrator/elevated processes) and cannot bypass UAC/secure desktops.
8. **Anti-Recursion Guards**:
   - Rejects targeting the `Muse Desktop Bridge` window itself, masks visible bridge pixels during whole-desktop capture (`mask_bridge_windows`), and blocks self-clicks inside the masked mirror bounds.

## Reporting Security Issues
Do not open public issues with active exploit payloads targeting external services. Test strictly against isolated local environments.
