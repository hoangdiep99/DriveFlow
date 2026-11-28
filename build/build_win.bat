@echo off
setlocal
cd /d "%~dp0\.."

set CRED_ARG=
if exist "credentials.json" (
  set CRED_ARG=--add-data "credentials.json;."
)

pyinstaller --noconfirm --onefile --windowed --name "DriveFlow" ^
  --icon "assets\icon.ico" ^
  --exclude-module PyQt5 ^
  --exclude-module PyQt6 ^
  --exclude-module PySide6 ^
  --exclude-module wx ^
  --exclude-module tkinter ^
  --exclude-module matplotlib ^
  --exclude-module numpy ^
  --exclude-module pandas ^
  --add-data "ui;ui" ^
  --add-data "assets;assets" ^
  %CRED_ARG% ^
  main.py
echo Build done: dist\DriveFlow.exe
