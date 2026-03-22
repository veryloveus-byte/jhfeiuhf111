@echo off
setlocal
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"
set "BOT_TITLE=Shop Bot"

if not exist "%VENV_PY%" (
    echo Virtual environment not found. Running setup.bat...
    call "%~dp0setup.bat"
    if errorlevel 1 (
        echo Setup did not finish successfully.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    echo .env file not found.
    echo Run setup.bat first and fill in the settings.
    pause
    exit /b 1
)

echo Starting bot in a new window...
start "%BOT_TITLE%" powershell -NoExit -ExecutionPolicy Bypass -Command "Set-Location '%~dp0'; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; & '.\.venv\Scripts\python.exe' '.\main.py'"
if errorlevel 1 (
    echo Failed to launch bot window.
    pause
    exit /b 1
)

echo Bot window started.
exit /b 0
