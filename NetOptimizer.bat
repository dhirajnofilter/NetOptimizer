@echo off
setlocal EnableExtensions EnableDelayedExpansion
title NetOptimizer
cd /d "%~dp0"

rem ---------------------------------------------------------------- find Python 3.9+
set "PY="
set "CHECK=import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "%CHECK%" >nul 2>&1
    if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
        if not defined PY if exist "%%~D\python.exe" (
            "%%~D\python.exe" -c "%CHECK%" >nul 2>&1
            if not errorlevel 1 set "PY="%%~D\python.exe""
        )
    )
)
if not defined PY (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY (
            echo %%P | findstr /i "WindowsApps" >nul
            if errorlevel 1 (
                "%%P" -c "%CHECK%" >nul 2>&1
                if not errorlevel 1 set "PY="%%P""
            )
        )
    )
)

if not defined PY (
    echo.
    echo  NetOptimizer needs Python 3.9 or newer, and it was not found.
    echo.
    where winget >nul 2>&1
    if not errorlevel 1 (
        choice /c YN /m " Install Python 3.12 now with winget"
        if !errorlevel! equ 1 (
            winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
            echo.
            echo  Finished. Close this window and run NetOptimizer.bat again.
            pause
            exit /b 0
        )
    )
    echo  Get it from https://www.python.org/downloads/ - tick "Add python.exe to PATH" in the installer.
    pause
    exit /b 1
)

rem ---------------------------------------------------------------- run
%PY% "%~dp0netopt.py" %*
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo.
    echo  NetOptimizer exited with code %RC%.
    pause
)
exit /b %RC%
