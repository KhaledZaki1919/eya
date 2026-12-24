@echo off
rem Freefall Voice for Windows. Setup: src\freefall\pilot\README.md
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Run the setup in src\freefall\pilot\README.md first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m freefall.pilot
