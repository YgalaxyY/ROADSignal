# ROADSignal на VPS

## Требования

Установщик рассчитан на Ubuntu 24.04 LTS x86_64 с systemd и доступом по SSH с `sudo`. На старте разумно выделить 2 vCPU, 4 ГБ RAM и 25 ГБ SSD. Это рекомендация для одного Chromium и одного монитора. Фактическое потребление и охват проверяем на целевой машине. Нужен исходящий HTTPS к Яндекс Картам, Telegram и репозиториям пакетов. Бот получает обновления через polling. Открывать веб-порт для бота не требуется. [Установка браузеров Playwright](https://playwright.dev/python/docs/browsers)

## Сборка без исходников

Собирайте на доверенной Ubuntu 24.04 x86_64 с CPython 3.12. На Windows для этого подойдёт собственная виртуальная машина с Ubuntu или установленная Ubuntu 24.04 в WSL. Доступ к приватному репозиторию нужен на машине сборки. На целевой VPS уходит только бинарный установщик, а настройки и рабочие данные переносите отдельно.

В корне чистой рабочей копии нужного коммита выполните:

```bash
set -e
test -z "$(git status --porcelain --untracked-files=no)"
sudo apt-get update
sudo apt-get install -y python3-dev python3-venv build-essential libgl1 libglib2.0-0t64
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt nuitka

build_dir=$(mktemp -d)
PYTHONPATH="$PWD" .venv/bin/python -m nuitka --mode=module \
  --follow-import-to=traffic_bot,traffic_parser,experiments,deploy.prepare_live \
  --output-dir="$build_dir" deploy/roadsignal_runtime.py

.venv/bin/python deploy/build_vps.py --compiled-runtime \
  "$build_dir/roadsignal_runtime.cpython-312-x86_64-linux-gnu.so"
bash captures/roadsignal-vps-binary.run --list
sha256sum captures/roadsignal-vps-binary.run
```

В списке должны быть `roadsignal_runtime.cpython-312-x86_64-linux-gnu.so`, городской профиль, три ресурса карты, списки зависимостей, unit systemd и пустой шаблон настроек. Установщик исключает Python-исходники ROADSignal, рабочие настройки, базы, зашифрованный снимок и ключ. Администратор VPS сохраняет возможность анализировать бинарник и читать данные службы. [Сборка модулей Nuitka](https://nuitka.net/user-documentation/use-cases.html#extension-module-compilation)

Проверьте, что скомпилированный модуль загружается вне рабочей копии. Эта команда выводит справку и завершается до подключения к Telegram и Яндекс Картам.

```bash
python_build="$PWD/.venv/bin/python"
(cd "$build_dir" && env -u PYTHONPATH "$python_build" -c \
  'from roadsignal_runtime import run; raise SystemExit(run())' --help)
```

Загрузите файл по SSH на VPS. Сверьте результат `sha256sum` с машиной сборки.

```bash
scp captures/roadsignal-vps-binary.run ubuntu@VPS_HOST:~/
```

## Установка и перенос данных

На VPS выполните:

```bash
sha256sum roadsignal-vps-binary.run
sudo bash roadsignal-vps-binary.run
sudoedit /etc/roadsignal/roadsignal.env
```

Заполните `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ADMIN_ID`. При штатном городском запуске служба сама указывает внутреннюю метку ROADSignal. Заданные установщиком границы и путь `/var/lib/roadsignal/state.db` подходят для городского профиля. При новой установке без переноса данных служба создаст базу и добавит администратора. Для доставки администратор должен открыть личный чат бота и нажать «Старт».

При переносе действующей установки остановите бота на Windows и дождитесь завершения его процессов. Для городского монитора используйте `.\start_city_live.cmd --stop`, для запуска только Telegram — `Ctrl+C` в окне бота. Оригиналы баз оставьте как резервную копию.

Из PowerShell в корне проекта сделайте копии через SQLite Backup и передайте их в закрытый каталог на VPS. SQLite включит данные из WAL в копию.

```powershell
$Vps = 'ubuntu@VPS_HOST'
$env:ROADSIGNAL_TRANSFER_STAGE = Join-Path $env:LOCALAPPDATA ("ROADSignal-transfer-" + [guid]::NewGuid())
@'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

stage = Path(os.environ["ROADSIGNAL_TRANSFER_STAGE"])
stage.mkdir()
for name in ("telegram-live-owner-test.db", "telegram-live-owner-test-live-parser.db"):
    source = (Path("captures") / name).resolve()
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(stage / name)) as copy:
            original.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError(f"Ошибка проверки SQLite: {name}")
'@ | .\.venv\Scripts\python.exe -
if ($LASTEXITCODE -ne 0) { throw 'Копирование баз остановлено' }

ssh $Vps 'install -d -m 0700 "$HOME/roadsignal-transfer"'
if ($LASTEXITCODE -ne 0) { throw 'Не удалось подготовить каталог на VPS' }
scp (Join-Path $env:ROADSIGNAL_TRANSFER_STAGE 'telegram-live-owner-test.db') `
    (Join-Path $env:ROADSIGNAL_TRANSFER_STAGE 'telegram-live-owner-test-live-parser.db') `
    "${Vps}:roadsignal-transfer/"
```

На VPS установите оба файла до первого запуска службы. При переносе поверх существующей установки сначала остановите службу и сохраните её текущую пару баз отдельно.

```bash
sudo install -o roadsignal -g roadsignal -m 0600 \
  ~/roadsignal-transfer/telegram-live-owner-test.db /var/lib/roadsignal/state.db
sudo install -o roadsignal -g roadsignal -m 0600 \
  ~/roadsignal-transfer/telegram-live-owner-test-live-parser.db /var/lib/roadsignal/state-live-parser.db
```

`TELEGRAM_ADMIN_ID` должен совпадать с активной записью владельца в перенесённой базе. Перенос сохраняет подписки, историю доставки и паузу источника, если она была записана. Пока VPS работает с текущим токеном, оставьте экземпляр Windows остановленным.

## Запуск и проверка

```bash
sudo systemctl enable --now roadsignal
sudo systemctl status roadsignal --no-pager
sudo journalctl -u roadsignal -f
```

`enable --now` запускает службу и включает её после перезагрузки. В журнале дождитесь готового дорожного слоя и успешного городского цикла. Проверьте доставку нового реального ДТП. После обычного сбоя процесса systemd повторяет запуск через 30 с. Окно допускает пять стартов за 120 с, поэтому длительный сетевой сбой сам по себе не исчерпывает число штатных повторов. [Параметры systemd](https://www.freedesktop.org/software/systemd/man/255/systemd.unit.html#StartLimitIntervalSec=interval)

При HTTP 429, CAPTCHA или другом явном ограничении дождитесь подтверждённого штатного восстановления. После этого остановите службу и создайте временное переопределение через `sudo systemctl edit --runtime roadsignal`. В `[Service]` добавьте пустой `ExecStart=` и копию текущего `ExecStart` с флагом `--resume-live`. После успешного чтения удалите это переопределение и выполните `sudo systemctl daemon-reload`.

## Установщик с Python-исходниками

На Windows соберите один файл из корня проекта.

```powershell
.\.venv\Scripts\python.exe deploy\build_vps.py
```

Этот вариант создаёт `captures/roadsignal-vps.run` с Python-исходниками. На доверенном VPS выполните `sudo bash roadsignal-vps.run` и настройте службу по шагам выше.

## Управление и обновление

```bash
sudo systemctl start roadsignal
sudo systemctl stop roadsignal
sudo journalctl -u roadsignal -n 50 --no-pager
sudo systemctl show roadsignal -p MemoryCurrent -p MemoryPeak -p CPUUsageNSec
sudo du -sh /opt/roadsignal /var/lib/roadsignal
```

Для обновления остановите службу, сделайте копию пары SQLite и запустите новый `.run`. Установщик сохраняет настройки, состояние и предыдущую версию в `/opt/roadsignal/releases/`. Если нужен откат, при остановленной службе переключите `/opt/roadsignal/current` на предыдущий каталог выпуска, установите его `deploy/roadsignal.service` в `/etc/systemd/system/roadsignal.service`, выполните `sudo systemctl daemon-reload` и запустите службу. Если обновление изменило SQLite несовместимо с прежним кодом, восстановите обе базы из копии. [Управление службой systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)
