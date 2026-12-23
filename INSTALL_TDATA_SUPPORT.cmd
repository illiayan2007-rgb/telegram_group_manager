@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Telegram Manager - Install tdata support

echo ==================================================
echo Telegram Manager - tdata support installer
echo ==================================================
echo.
echo This installs opentele2 only into .tdata_venv.
echo main.py, manager.db, sessions and the source tdata are NOT changed.
echo.

if not exist "main.py" (
    echo ERROR: Put this file in the same folder as main.py.
    pause
    exit /b 1
)

if not exist "tdata_import_helper.py" (
    echo ERROR: tdata_import_helper.py is missing next to main.py.
    echo Copy the helper file into this folder and run the installer again.
    pause
    exit /b 1
)

set "PY311="

where py >nul 2>nul
if not errorlevel 1 (
    py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY311=py -3.11"
)

if not defined PY311 (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY311=python"
    )
)

if not defined PY311 (
    echo Python 3.11 was not found.
    echo Trying to install it through the Windows Python launcher...
    echo.
    py install 3.11
    if errorlevel 1 goto :python_error

    py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY311=py -3.11"
)

if not defined PY311 goto :python_error

echo Python selected:
%PY311% -c "import sys; print(sys.executable); print(sys.version)"
echo.

echo Removing only the old isolated .tdata_venv...
if exist ".tdata_venv" rmdir /s /q ".tdata_venv"
if exist ".tdata_venv" goto :venv_remove_error

echo Creating a fresh .tdata_venv...
%PY311% -m venv ".tdata_venv"
if errorlevel 1 goto :venv_error

set "TDPY=.tdata_venv\Scripts\python.exe"
if not exist "%TDPY%" goto :venv_error

echo Updating pip, setuptools and wheel...
"%TDPY%" -m pip install --upgrade pip setuptools wheel
if errorlevel 1 goto :install_error

echo.
echo Installing opentele2...
"%TDPY%" -m pip install --upgrade "opentele2>=1.2.1"
if errorlevel 1 goto :install_error

echo.
echo Verifying the tdata bridge...
"%TDPY%" -c "import opentele2; from opentele2.td import TDesktop; from opentele2.tl import TelegramClient; from opentele2.api import API, CreateNewSession, UseCurrentSession; print('OPENTELE2_OK')"
if errorlevel 1 goto :verify_error

echo.
echo ==================================================
echo SUCCESS: modern tdata support is installed.
echo ==================================================
echo.
echo Now close this window and run START_WEB.cmd.
echo In the panel open Accounts - Telegram Desktop tdata.
echo.
pause
exit /b 0

:python_error
echo.
echo ERROR: Python 3.11 could not be found or installed automatically.
echo Install Python 3.11 for the current Windows user, then run this file again.
pause
exit /b 1

:venv_remove_error
echo.
echo ERROR: .tdata_venv is still in use.
echo Close Telegram Manager and all Python windows, then run again.
pause
exit /b 1

:venv_error
echo.
echo ERROR: Failed to create .tdata_venv.
pause
exit /b 1

:install_error
echo.
echo ERROR: Failed to download or install opentele2.
echo Check the internet connection and send the last lines from this window.
pause
exit /b 1

:verify_error
echo.
echo ERROR: opentele2 was installed but its import check failed.
echo Send the last lines from this window.
pause
exit /b 1
