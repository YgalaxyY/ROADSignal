@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv\Scripts\python.exe. See README.md.
    exit /b 1
)
set "TELEGRAM_DB_PATH=captures/telegram-live-owner-test.db"
set "TELEGRAM_LIVE_BOUNDS=38.76,44.96,39.16,45.19"
set "MODE="
if /i "%~1"=="--check-config" set "MODE=--check-config"
if /i "%~1"=="--resume-live" set "MODE=--resume-live"
if not "%~1"=="" if not defined MODE goto usage
if not "%~2"=="" goto usage

".venv\Scripts\python.exe" -m traffic_bot --owner-only --quiet-first-pass --require-complete-live-alerts --live-profile traffic_parser/yandex-live.krasnodar.toml --channel chrome --headed %MODE%
exit /b %errorlevel%

:usage
echo Usage: start_city_live.cmd [--check-config ^| --resume-live]
exit /b 2
