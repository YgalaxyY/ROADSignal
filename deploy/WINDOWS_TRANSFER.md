# Перенос ROADSignal на другой Windows-ПК

Нужны Git, Python 3.12 x64, установленный Google Chrome и доступ к приватному репозиторию. Git переносит код, три файла карты и зашифрованный снимок настроек и двух баз. Ключ передаётся отдельно, например через личное хранилище паролей. Его путь на исходном компьютере — `%USERPROFILE%\.roadsignal\windows-transfer.key`.

## На новом ПК

1. Если на исходном компьютере работает этот бот, остановите его командой `.\start_city_live.cmd --stop` и дождитесь завершения монитора. Если после снимка появились новые доставки или изменения подписок, обновите снимок по шагам ниже.
2. Скопируйте ключ в `%USERPROFILE%\.roadsignal\windows-transfer.key` на новом компьютере.
3. Откройте PowerShell и выполните команды. Если проект уже скачан, обновите `main` через `git pull --ff-only` из его папки. Восстановление рассчитано на папку без существующего `.env` и рабочих баз.

```powershell
git clone https://github.com/YgalaxyY/ROADSignal.git
Set-Location ROADSignal
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt cryptography
.\.venv\Scripts\python.exe deploy\windows_transfer.py restore
.\start_city_live.cmd --check-config
```

4. В PowerShell на новом ПК задайте действующее основание доступа и запустите монитор.

```powershell
$env:ROADSIGNAL_LIVE_BASIS = '<подтверждённое основание доступа>'
.\start_city_live.cmd
```

Состояние подписчиков и доставки соответствует моменту снимка. Сохранённая пауза источника переносится вместе с базой. Запуск с `--resume-live` применяется только после подтверждения штатного восстановления доступа.

## Обновление снимка перед переездом

Для окончательного переноса делайте снимок после штатной остановки исходного монитора. Это сохранит последние доставки и исключит изменения между копированием двух баз. Для резервного снимка без остановки скрипт использует SQLite Backup.

```powershell
.\.venv\Scripts\python.exe deploy\windows_transfer.py export
git add -- captures/windows-transfer.zip.enc
git commit -m "Обновить зашифрованный снимок ROADSignal"
git push origin main
```
