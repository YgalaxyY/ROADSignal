# ROADSignal на VPS

## Требования

Установщик рассчитан на Ubuntu 24.04 LTS x86_64 с systemd и доступом по SSH с `sudo`. На старте разумно выделить 2 vCPU, 4 ГБ RAM и 25 ГБ SSD. Это рекомендация для одного Chromium и одного монитора. Фактическое потребление и охват проверяем на целевой машине. Нужен исходящий HTTPS к Яндекс Картам, Telegram и репозиториям пакетов. Бот получает обновления через polling. Открывать веб-порт для бота не требуется. [Установка браузеров Playwright](https://playwright.dev/python/docs/browsers)

## Установка и запуск

На Windows соберите один файл из корня проекта.

```powershell
.\.venv\Scripts\python.exe deploy\build_vps.py
```

Получится `captures/roadsignal-vps.run`. Загрузите этот файл на VPS и выполните:

```bash
sudo bash roadsignal-vps.run
sudoedit /etc/roadsignal/roadsignal.env
```

Заполните `TELEGRAM_BOT_TOKEN` токеном из BotFather, `TELEGRAM_ADMIN_ID` числовым ID администратора и `ROADSIGNAL_LIVE_BASIS` действующим основанием для выбранного режима чтения. Файл окружения создаётся с правами `0600`. Границы Краснодара и путь к SQLite уже заданы. При первом запуске служба создаст новую SQLite и добавит администратора. Администратор сначала открывает личный чат бота и нажимает «Старт», чтобы Telegram разрешил отправку в этот чат.

При переносе с Windows остановите старый процесс и дождитесь завершения Chrome. Один токен использует один процесс polling. Для сохранения подписчиков, истории и защиты от дублей перенесите согласованную пару закрытых SQLite из прежней установки в `/var/lib/roadsignal/state.db` и `/var/lib/roadsignal/state-live-parser.db`. Перед первым запуском с этой копией задайте владельца `roadsignal:roadsignal` и права `0600` на оба файла. `TELEGRAM_ADMIN_ID` должен соответствовать активному администратору в перенесённой базе. Оригиналы оставьте как резервную копию. Сборка содержит код и данные карты. Токен, рабочие базы, журналы и профили Chrome передаются отдельно только при необходимости.

```bash
sudo systemctl enable --now roadsignal
sudo systemctl status roadsignal --no-pager
sudo journalctl -u roadsignal -f
```

`enable --now` запускает парсер и включает автозапуск после перезагрузки. В журнале дождитесь готового слоя и успешного городского цикла. Проверьте нового получателя и уведомление о реальной отметке до передачи заказчику. Если сеть VPS получает 429, CAPTCHA или другое явное ограничение, монитор сохраняет паузу в SQLite. После подтверждения штатного восстановления остановите службу, создайте временное переопределение через `sudo systemctl edit --runtime roadsignal` и укажите в `[Service]` пустой `ExecStart=` и копию штатного `ExecStart` с добавленным `--resume-live`. Запустите службу и проверьте в журнале, что пауза снята после успешного чтения. Удалите это временное переопределение и обновите конфигурацию systemd командой `sudo systemctl daemon-reload`.

## Управление и обновление

```bash
sudo systemctl start roadsignal
sudo systemctl stop roadsignal
sudo journalctl -u roadsignal -n 50 --no-pager
sudo systemctl show roadsignal -p MemoryCurrent -p MemoryPeak -p CPUUsageNSec
sudo du -sh /opt/roadsignal /var/lib/roadsignal
```

Для обновления остановите службу, сделайте копию пары SQLite и запустите новый `.run`. Установщик сохраняет настройки, состояние и предыдущую версию в `/opt/roadsignal/releases/`. Если нужен откат, при остановленной службе переключите `/opt/roadsignal/current` на предыдущий каталог выпуска, установите его `deploy/roadsignal.service` в `/etc/systemd/system/roadsignal.service`, выполните `sudo systemctl daemon-reload` и запустите службу. Если обновление изменило SQLite несовместимо с прежним кодом, восстановите обе базы из копии. [Управление службой systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)
