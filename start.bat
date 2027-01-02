@echo off
setlocal
cd /d "%~dp0"

set PYEXE=python
if exist ".venv\Scripts\python.exe" (
    set PYEXE=".venv\Scripts\python.exe"
)

echo Starting Muse Desktop Bridge...
echo Press Ctrl+C in this window to stop safely.
%PYEXE% -m backend.server --open-browser %*
if errorlevel 1 (
    echo.
    echo [ERROR] Server exited with an error. If dependencies are missing, run setup.bat first.
    pause
)
