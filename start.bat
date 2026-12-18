@echo off
rem Rain Basera: run locally on Windows. Double-click this file.
rem First run installs what it needs (about 1 minute).
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/
  echo Tick "Add python.exe to PATH" during install, then double-click start.bat again.
  pause
  exit /b 1
)
if not exist .venv (
  echo First run: setting up, about a minute...
  %PY% -m venv .venv || goto :fail
  .venv\Scripts\python -m pip install -q --upgrade pip
  .venv\Scripts\python -m pip install -q -r local\requirements.txt || goto :fail
)
.venv\Scripts\python local\devserver.py --open %*
pause
exit /b 0
:fail
echo Setup failed. Delete the .venv folder and try again, or send the message above to your team.
pause
exit /b 1
