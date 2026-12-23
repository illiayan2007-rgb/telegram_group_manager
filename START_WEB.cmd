@echo off
setlocal
cd /d "%~dp0"
title Telegram Group Manager - Web Panel
set PYTHONUTF8=1

echo Starting Telegram Group Manager Web Panel...
echo Open in browser: http://127.0.0.1:8080
echo.

if exist ".venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0main.py"
    goto :end
)
if exist "venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" "%~dp0main.py"
    goto :end
)
where py >nul 2>nul
if %errorlevel%==0 (
    py "%~dp0main.py"
    goto :end
)
where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0main.py"
    goto :end
)

echo ERROR: Python was not found.

:end
echo.
echo Program stopped.
pause
