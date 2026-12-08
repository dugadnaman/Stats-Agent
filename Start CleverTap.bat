@echo off
cd /d "%~dp0"
where py >nul 2>&1
if not errorlevel 1 (
  py -3 run_local.py
  exit /b
)
where python >nul 2>&1
if not errorlevel 1 (
  python run_local.py
  exit /b
)
echo Install Python 3.10 or newer from https://www.python.org/downloads/ and enable Add Python to PATH.
pause
exit /b 1
