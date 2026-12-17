@echo off
title Video Download Workbench (Douyin / Bilibili)
cd /d "%~dp0"

set "PY=%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python not found. Please install Python 3.9 or newer.
        pause
        exit /b 1
    )
    set "PY=python"
)

echo Starting Video Download Workbench...
echo Browser will open at http://127.0.0.1:8790
echo Close this window to stop the service.
echo.
"%PY%" server.py
if errorlevel 1 (
    echo.
    echo [ERROR] Service exited unexpectedly.
    pause
)
