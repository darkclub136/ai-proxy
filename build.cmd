@echo off
rem Builds "dist\AI API Bridge.exe". Do the setup in README.md first.
cd /d "%~dp0"
.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --name "AI API Bridge" ^
  --specpath build --add-data "%CD%\docs\cloudflare-tunnel.md;docs" launcher.py
