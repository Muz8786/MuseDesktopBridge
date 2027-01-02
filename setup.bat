@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================================
echo   Muse Desktop Bridge - Windows Setup
echo ============================================================

python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.10+ is required and was not found on PATH.
    echo         Download Python 3.11+ from https://www.python.org/downloads/
    echo         and check "Add python.exe to PATH" during installation.
    exit /b 1
)

for /f "tokens=2 delims= " %%v in ('python --version 2^>^&1') do set PYVER=%%v
echo [INFO] Detected Python %PYVER%

if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Creating virtual environment in .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        exit /b 1
    )
)

echo [INFO] Installing dependencies from requirements.txt ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    exit /b 1
)

echo [INFO] Verifying core modules ...
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, websockets, cv2, numpy, mss, windows_capture, win32gui, comtypes, psutil; print('All required modules imported successfully.')"
if errorlevel 1 (
    echo [ERROR] Verification failed.
    exit /b 1
)

echo [SUCCESS] Setup complete. Run start.bat to launch Muse Desktop Bridge.
exit /b 0
