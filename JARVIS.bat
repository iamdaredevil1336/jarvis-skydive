@echo off
setlocal
cd /d "%~dp0"
title JARVIS Mark LVIII

set "PY_CMD="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import PyQt6, sounddevice, google.genai" >nul 2>&1
    if not errorlevel 1 set "PY_CMD=.venv\Scripts\python.exe"
)

if not defined PY_CMD (
    where py >nul 2>&1
    if not errorlevel 1 (
        for %%V in (3.14 3.13 3.12 3.11) do (
            if not defined PY_CMD (
                py -%%V -c "import PyQt6, sounddevice, google.genai" >nul 2>&1
                if not errorlevel 1 set "PY_CMD=py -%%V"
            )
        )
    )
)

if not defined PY_CMD (
    where python >nul 2>&1
    if not errorlevel 1 (
        python -c "import PyQt6, sounddevice, google.genai" >nul 2>&1
        if not errorlevel 1 set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo [ERROR] JARVIS dependencies were not found for Python on this PC.
    echo Double-click JARVIS_Setup.bat first to install required packages and save your Gemini API key.
    pause
    exit /b 1
)

echo Launching JARVIS Mark LVIII using: %PY_CMD%
%PY_CMD% main.py %*
if errorlevel 1 (
    echo.
    echo [JARVIS] Exited with code %errorlevel%.
    pause
    exit /b 1
)
exit /b 0
