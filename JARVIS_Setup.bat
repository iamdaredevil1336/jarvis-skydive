@echo off
setlocal
cd /d "%~dp0"
title JARVIS Mark LVIII - Setup

set "PY_CMD="
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
) else (
    where py >nul 2>&1
    if not errorlevel 1 (
        for %%V in (3.14 3.13 3.12 3.11) do (
            if not defined PY_CMD (
                py -%%V -c "import sys" >nul 2>&1
                if not errorlevel 1 set "PY_CMD=py -%%V"
            )
        )
    )
    if not defined PY_CMD (
        where python >nul 2>&1
        if not errorlevel 1 set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3.11 - 3.14 was not found on your PATH.
    echo Download Python from: https://www.python.org/downloads/
    echo Tick "Add python.exe to PATH" during installation, then run JARVIS_Setup.bat again.
    pause
    exit /b 1
)

echo Launching JARVIS Setup Wizard using: %PY_CMD%
%PY_CMD% jarvis_setup.py %*
if errorlevel 1 (
    echo.
    echo [JARVIS Setup] Exited with an error. Check details above.
    pause
    exit /b 1
)
exit /b 0
