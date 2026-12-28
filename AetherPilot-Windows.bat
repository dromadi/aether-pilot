@echo off
setlocal
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo [Aether Pilot] Python 3.10+ is required. Please install Python from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\aether-installed" (
    echo [Aether Pilot] First-time setup: creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        pause
        exit /b 1
    )
    echo [Aether Pilot] Installing dependencies...
    ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -q .
    if errorlevel 1 (
        pause
        exit /b 1
    )
    type nul > ".venv\aether-installed"
)

start "" ".venv\Scripts\pythonw.exe" -m aether_pilot
