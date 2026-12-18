@echo off
rem Rain Basera: run locally on Windows. Double-click this file.
rem First run installs what it needs (about 1-2 minutes, needs internet).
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
if not exist ".venv\Scripts\python.exe" (
  echo Creating a private Python environment in .venv ...
  if exist .venv rmdir /s /q .venv
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
)
rem Install (or repair) the packages whenever any of them is missing.
".venv\Scripts\python.exe" -c "import moto, boto3, bs4, requests" 2>nul
if errorlevel 1 (
  echo Installing packages, about a minute. Please wait...
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r local\requirements.txt
  if errorlevel 1 goto :fail
  ".venv\Scripts\python.exe" -c "import moto, boto3, bs4, requests"
  if errorlevel 1 goto :fail
)
".venv\Scripts\python.exe" local\devserver.py --open %*
pause
exit /b 0
:fail
echo.
echo Setup failed. Check your internet connection, then double-click start.bat again.
echo If it still fails, send the red text above to your team.
pause
exit /b 1
