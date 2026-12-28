@echo off
setlocal
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo [Aether Pilot] Python 3.10+ is required. Please install Python from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\pythonw.exe" (
    echo [Aether Pilot] First-time setup: creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        pause
        exit /b 1
    )
    echo [Aether Pilot] Installing dependencies...
    ".venv\Scripts\pip.exe" install -q --upgrade pip
    ".venv\Scripts\pip.exe" install -q .
    if errorlevel 1 (
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" -m aether_pilot
