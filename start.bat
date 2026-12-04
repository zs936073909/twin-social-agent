@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" -m twin run %*
) else (
    "%~dp0.venv\Scripts\python.exe" -m twin run %*
)
