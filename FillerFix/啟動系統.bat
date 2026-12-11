@echo off
setlocal

cd /d "%~dp0"

set "PYTHONIOENCODING=utf-8"
set "HF_HUB_DISABLE_SYMLINKS_WARNING=1"

if not exist ".venv\Scripts\python.exe" (
    echo ERROR: Python virtual environment not found: "%~dp0.venv"
    pause
    exit /b 1
)

rem The launcher checks whether FillerFix is already running, starts the server,
rem polls http://127.0.0.1:8000 until the FillerFix page answers, and only then
rem opens the browser. Startup failures and timeouts are explained in this window.
".venv\Scripts\python.exe" -m fillerfix launch --port 8000
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
