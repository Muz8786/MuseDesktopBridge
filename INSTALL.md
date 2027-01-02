# Installation Guide — Muse Desktop Bridge

> **⚠️ Security Notice: Localhost only (`127.0.0.1`). Never expose this server to the internet or untrusted networks. Anyone with access to it controls your PC.**

---

## Requirements
- **OS**: Windows 10 (1903+) or Windows 11 (required for Windows Graphics Capture API)
- **Browser**: Google Chrome
- **Python**: Python 3.10 or 3.11+ (with **Add python.exe to PATH** enabled)
- **Privileges**: Standard user account (no Administrator privileges required)

---

## Step-by-Step Setup

1. **Extract the Archive**
   Unzip `MuseDesktopBridge.zip` into a normal folder (for example, `C:\Tools\MuseDesktopBridge`).

2. **Install Dependencies**
   Open Command Prompt or PowerShell inside the extracted `MuseDesktopBridge` folder (or double-click `setup.bat`) and run:
   ```bat
   setup.bat
   ```
   This checks your Python version, creates an isolated `.venv`, installs packages from `requirements.txt`, and verifies every module imports cleanly.

3. **Launch Muse Desktop Bridge**
   Double-click `start.bat` (or run `start.bat` in Command Prompt):
   ```bat
   start.bat
   ```
   - The local server starts on `http://127.0.0.1:8765/`.
   - Google Chrome opens automatically once the server is ready.
   - To open the Phase 1 Muse diagnostic page instead, run:
     ```bat
     start.bat --diag
     ```

4. **Using Remote Control Safely**
   - The bridge always begins in **View Only** mode.
   - Click **Safe Control** (recommended—prompts before destructive Close/Delete/Terminal Enter actions) or **Full Control**, then confirm in the dialog.
   - Control automatically reverts to **View Only** after 60 seconds of inactivity.
   - When capturing the whole screen on a single monitor, the bridge window itself is masked out to prevent mirror-in-mirror recursion; move/resize Chrome aside from the desktop area you want to click (or use a second monitor).

5. **Stopping & Uninstalling**
   - **Emergency Stop**: Click **Stop** in the browser toolbar, or press **`Ctrl+Alt+Shift+Esc`** anywhere on Windows.
   - **Stop Server**: Press `Ctrl+C` in the server console window.
   - **Uninstall**: Close the server and delete the extracted `MuseDesktopBridge` folder (everything is self-contained inside it).

---

## Optional Security Setting (Terminal PIN)
To require a 6-digit console approval code whenever enabling control, run:
```bat
set MUSE_REQUIRE_APPROVAL_CODE=1
start.bat
```
