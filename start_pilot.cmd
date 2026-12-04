@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv\Scripts\python.exe. See README.md.
    exit /b 1
)
if /i "%~1"=="--check-page" goto check_page
set "TELEGRAM_DB_PATH=captures/telegram-live-owner-test.db"
set "TELEGRAM_LIVE_BOUNDS=38.76,44.96,39.16,45.19"
set "MONITOR=--single-event-pilot"
set "CHECK="
set "RESUME="
if /i "%~1"=="--continuous" (
    set "MONITOR=--owner-only"
    shift /1
)
if /i "%~1"=="--check-config" (
    set "CHECK=--check-config"
    shift /1
)
if /i "%~1"=="--resume-live" (
    set "RESUME=--resume-live"
    shift /1
)
if not "%~1"=="" (
    echo Usage: start_pilot.cmd [--continuous] [--check-config] [--resume-live]
    echo        start_pilot.cmd --check-page [--check-config]
    exit /b 2
)
".venv\Scripts\python.exe" -m traffic_bot %MONITOR% --live-profile captures/yandex-live.toml --channel chrome --headed %CHECK% %RESUME%
exit /b %errorlevel%

:check_page
set "CHECK="
if /i "%~2"=="--check-config" set "CHECK=--check-config"
if not "%~2"=="" if not defined CHECK exit /b 2
if not "%~3"=="" exit /b 2
".venv\Scripts\python.exe" -m traffic_parser --source live --check-page --live-profile captures/yandex-live.toml --channel chrome --headed --interval-ms 15000 --timeout-ms 10000 %CHECK%
exit /b %errorlevel%
