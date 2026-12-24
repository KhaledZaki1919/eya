@echo off
rem Eya Voice for Windows. Setup: src\eya\pilot\README.md
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Run the setup in src\eya\pilot\README.md first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m eya.pilot
