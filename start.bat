@echo off
rem Starts the Plate Reader on this PC only (http://127.0.0.1:8000) and opens it in the browser.
rem No internet connection is used. Close this window to stop it.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Not set up yet: run setup.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -I lpr_web.py --open %*
