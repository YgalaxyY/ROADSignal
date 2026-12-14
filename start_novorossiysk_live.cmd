@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "ROADSIGNAL_CITY=novorossiysk"
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv\Scripts\python.exe. See README.md.
    exit /b 1
)
".venv\Scripts\python.exe" -m traffic_bot.city_live %*
exit /b %errorlevel%
