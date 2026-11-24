@echo off
rem One-time setup on a new Windows PC. Works with no internet: everything comes from the offline\ folder.
rem 1. If Python 3.11 is not installed, run offline\python-3.11.9-amd64.exe first (tick "Add python.exe to PATH").
rem 2. Double-click this file. Then use start.bat.
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto install

set "PY="
where py >nul 2>nul && py -3.11 --version >nul 2>nul && set "PY=py -3.11"
if not defined PY (
  python --version 2>nul | findstr /b "Python 3.11" >nul && set "PY=python"
)
if not defined PY (
  echo Python 3.11 was not found.
  echo Run offline\python-3.11.9-amd64.exe, tick "Add python.exe to PATH", then run setup.bat again.
  pause
  exit /b 1
)
echo Creating .venv with %PY% ...
%PY% -m venv .venv || (echo Could not create .venv & pause & exit /b 1)

:install
echo Installing packages from offline\wheels (no internet needed) ...
".venv\Scripts\python.exe" -I -m pip install --no-index --find-links offline\wheels -r requirements.txt || (echo Install failed & pause & exit /b 1)
echo.
echo Setup complete. Run start.bat to open the Plate Reader.
pause
