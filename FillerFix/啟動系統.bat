
@echo off
setlocal

cd /d "%~dp0"

set "PYTHONIOENCODING=utf-8"
set "HF_HUB_DISABLE_SYMLINKS_WARNING=1"

echo Starting FillerFix...

if not exist ".venv\Scripts\python.exe" (
    echo ERROR: Python virtual environment not found.
    pause
    exit /b 1
)

start "" "http://127.0.0.1:8000"

".venv\Scripts\python.exe" -m fillerfix serve --port 8000

pause
