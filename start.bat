@echo off
rem Rain Basera: run locally on Windows. Double-click this file.
rem Needs only Python 3.10 or newer. Nothing else is installed.
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/
  echo Tick "Add python.exe to PATH" during install, then double-click start.bat again.
  pause
  exit /b 1
)
%PY% local\devserver.py --open %*
pause
