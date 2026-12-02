# Мониторинг ДТП в Краснодаре

Централизованный круглосуточный мониторинг новых отметок ДТП на Яндекс Картах в согласованной зоне Краснодара. Одно серверное ядро обрабатывает события. Один Telegram-бот доставляет уведомления получателям и предоставляет администратору функции управления. Способ получения актуальных отметок и условия использования исследуются.

Клиентская демонстрация ROADSignal доставляет через Telegram вымышленные примеры с двумя точками Краснодара. Подключение LIVE-источника Яндекс Карт зависит от RES-001.

| Документ | Назначение |
|---|---|
| [Видение продукта](docs/PRODUCT_VISION.md) | Концепция, бизнес-цели, компоненты и сценарии |
| [Состояние](docs/PROJECT_STATE.md) | Ход работ, проверка этапов и открытые зависимости |
| [Паспорт](docs/PROJECT_BRIEF.md) | Потребность заказчика, сценарии и доказательства договорённостей |
| [Требования](docs/REQUIREMENTS.md) и [объём](docs/SCOPE.md) | Проект требований, варианты MVP и границы |
| [Дорожная карта](docs/ROADMAP.md) и [задачи](docs/TASKS.md) | Этапы, приёмка и карточки ближайших задач |
| [Исследование](docs/RESEARCH.md) | Первичные источники, результаты и уверенность |
| [RES-001](docs/research/FEASIBILITY_REPORT.md) и [матрица источников](docs/research/SOURCE_COMPARISON.md) | Итог исследования, доказательства, ограничения и инструкция доступа к DataLens |
| [Варианты архитектуры](docs/ARCHITECTURE.md) | Ядро, Telegram-доставка и варианты администрирования |
| [Риски](docs/RISKS.md) и [решения](docs/DECISIONS.md) | Что может изменить план, почему зафиксированы решения |
| [План проверок](docs/TEST_PLAN.md) | Сценарии исследования и будущей приёмки |
| [Инструкции для участников](AGENTS.md) | Правила работы с задачами, документами и данными |

## ROADSignal

Из корня проекта в PowerShell. Для `--channel chrome` нужен установленный Chrome. [Браузеры Playwright](https://playwright.dev/python/docs/browsers)

```powershell
python -m pip install -r requirements-parser.txt
python -m traffic_parser --check-config
python -m traffic_parser --channel chrome --cycles 12 --diagnostics captures/parser-run
python -m traffic_parser --source replay --interval-ms 0
python -m traffic_parser --plan city
python -m traffic_parser --channel chrome --pilot --zoom 15 --cycles 2
python -m traffic_parser --channel chrome --pilot --zoom 15 --resume
```

Для одиночного наблюдения укажите `--cycles 1`, для непрерывного локального режима `--continuous --interval-ms 250`. `--headed` показывает окно, `--theme dark` выбирает тёмную тему и соответствующий шаблон. `--two-level` включает локальную проверку повторного поиска после приближения. Replay с собственным `capture-v1` указывается через `--source replay --manifest путь`. `--check-config` проверяет локальные файлы и параметры, в том числе целостность кадров Replay, без запуска браузера. [Подробности и тесты](experiments/traffic_canvas/README.md#запуск-парсера-одной-области)

### Первый разрешённый LIVE-пилот

Локальный `captures/yandex-live.toml` использует светлый шаблон POC-004 из `captures/poc-004-detection/overview-template-1.png`. При восстановлении профиля из [примера](traffic_parser/yandex-live.example.toml) укажите `template = "poc-004-detection/overview-template-1.png"` относительно папки профиля. Таблица `[detector]` задаёт порог 0.70 и шесть масштабов для LIVE. При явной передаче `--threshold` или `--scale` CLI переопределяет соответствующее поле профиля. Для одной области оставьте `[grid]` отключённой и `refresh = "in_place"`. В журнале `application_ready` описывает готовность приложения, `frame_available` — пригодный кадр, `status` — итог обработки. `observed_at` относится ко времени захвата. Для обоих режимов обновления LIVE поле `data_freshness` имеет значение `unverified`.

После подтверждения доступа задайте в профиле разрешённый `min_interval_ms` и передайте основание в `$LiveBasis`. Перед запуском проверьте профиль офлайн командой `python -m traffic_parser --source live --live-profile captures/yandex-live.toml --check-config`. Ожидаются `network_used: false`, `threshold: 0.7` и шесть масштабов.

`min_interval_ms` применяется между циклами и действиями адаптера. К ним относятся навигация, перезагрузка, переключение слоя, открытие и закрытие карточки. Встроенные запросы страницы выполняет сам браузер. Если условия разрешения ограничивают этот трафик, его нужно оценить отдельно до пилота. HTTP 401, 403, 407, 429 и 451 останавливают сеанс, в том числе при ответе на фоновый запрос. Остановка также действует для явной навигации CAPTCHA и видимого ограничения по `selectors.blocked`. Для ограничения на том же URL без известного селектора детектирование на реальной карте ещё не подтверждено.

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --diagnostic-pilot --live-profile captures/yandex-live.toml `
  --confirm-live-access $LiveBasis --channel chrome --headed --theme light --width 1280 --height 720 `
  --timeout-ms 6000 --card-timeout-ms 1800 --log-level WARNING
```

`--diagnostic-pilot` выполняет два цикла одного вида, проверяет по одному кандидату с наибольшей оценкой и останавливается при недоступном кадре или ошибке чтения. SQLite по умолчанию работает в памяти. В консоль выводятся признаки прочитанных полей и ссылки. `repeat_verified: true` означает, что одна отметка подтверждена дважды с тем же `trfev`. Только при разрешённом хранении добавляйте `--state captures/yandex-diagnostic.db` или `--diagnostics captures/yandex-diagnostic-images` с новыми путями. Для приёмки мониторинга нужна новая отметка, обнаруженная между наблюдениями. [Офлайн-проверка независимого кадра](experiments/traffic_canvas/README.md#независимая-проверка-светлого-пресета-в-краснодаре)

`--max-source-errors` ограничивает серию полностью неуспешных циклов. Цикл помечается `read_error`, если кадр есть и все кандидаты завершились ошибкой чтения. Остановка после серии таких циклов даёт `stop_reason: card_read_failed` и код 1. Прочитанная карточка среди ошибочных даёт `degraded`. Успешный пустой кадр сбрасывает счётчик отказов.

Калибровка задаётся в `[[calibrations]]`. Для каждого вида указываются `center` в порядке широта, долгота, `zoom`, `size`, `viewport`, `dpr`, `box_origin`, `controls`, независимые `checks` и допустимый `max_error_m`. Строка точки имеет вид `[x, y, latitude, longitude]`, где `x` и `y` измеряются от левого верхнего угла снимка. Оценка возможна внутри опорной области при совпадении параметров снимка с калибровкой и подтверждённой ориентации севером вверх. LIVE-адаптер пока сообщает `rotation: null`, поэтому такая геопривязка не применяется. Число `held_out_error_m` характеризует только контрольные точки. У вычисленной координаты точность в метрах остаётся неизвестной.

### Единый запуск LIVE и Telegram

После подтверждения условий автоматизированного доступа, хранения и рассылки заполните допустимый `min_interval_ms` в профиле. Черновик [зоны Краснодара и подъездов](traffic_parser/yandex-live.krasnodar-proposed.toml) вынесен в отдельный профиль. Для первой сквозной проверки используется один вид из `captures/yandex-live.toml` с выключенной сеткой. Остановите прежнюю копию бота перед запуском.

На подготовленной рабочей копии `captures/telegram-live-owner-test.db` содержит только чат администратора. Для теста укажите эту базу и согласованное значение `TELEGRAM_LIVE_BOUNDS` в отдельном окне PowerShell. Значение ниже соответствует черновику зоны.

```powershell
$env:TELEGRAM_DB_PATH = 'captures/telegram-live-owner-test.db'
$env:TELEGRAM_LIVE_BOUNDS = '38.76,44.96,39.16,45.19'
.\.venv\Scripts\python.exe -m traffic_bot --live-profile captures/yandex-live.toml --channel chrome --confirm-live-access $LiveBasis --cycles 2
```

`--check-config` проверяет профиль и настройки без сетевых запросов. `--cycles 2` ограничивает число наблюдений и сохраняет обработку всех кандидатов на кадре. Ожидаемый результат — отправка в тестовый чат при первом подтверждении и отсутствие повторной отправки того же ID. После второго цикла бот завершает наблюдение и продолжает опрос Telegram до `Ctrl+C`. В консоли видны состояние источника, свежесть, кандидаты, подтверждения, новые ID, дубликаты, доставки и ошибки. История LIVE сохраняется в базе с суффиксом `-live-parser.db` рядом с `TELEGRAM_DB_PATH`. Ссылка на карточку и время первого обнаружения сохраняются вместе с событием. Для штатной доставки нужна точка внутри согласованной зоны. `trfev` связывает ссылку с карточкой, а `ll` показывает центр камеры. Уведомление по одной ссылке требует отдельного подтверждения места отметки. Имя автора карточки не считывается.

### Политика первого запуска

По умолчанию первый проход сохраняет и ставит в очередь все подтверждённые отметки с ранее неизвестным `trfev`. Для тихого запуска добавьте `--quiet-first-pass`. В этом режиме первый полный обход сохраняет ID как `ACTIVE`. Рассылка начинается со следующей новой отметки после успешных наблюдений всех областей текущей сетки. В SQLite сохраняется прогресс по областям, включая перезапуск во время первого обхода. При ошибке чтения или недоступном кадре область ждёт следующего успешного наблюдения.

Повторный `trfev` обновляет `last_seen_at`, данные карточки и статус `ACTIVE`. Время `first_seen_at` доступно в SQLite. Получатель видит время, указанное в карточке, и кнопку карты. Сообщения о сбоях источника поступают в личный чат администратора. Одна серия ошибок даёт одно сообщение о чтении, при остановке мониторинга администратор получает итоговое сообщение.

Обработка снятых отметок следует за сквозной проверкой действующей карты. Статус `REMOVED` и время снятия можно фиксировать после настраиваемого числа последовательных полных и доказанно свежих наблюдений той же области. Начальный порог — три. При `data_freshness = unverified` оснований для этого перехода пока нет.

## Локальный запуск Telegram-демо

1. В BotFather выполните `/newbot`. Задайте имя `ROADSignal` и свободное имя пользователя с окончанием `bot`. [BotFather](https://t.me/BotFather) · [Инструкция Telegram](https://core.telegram.org/bots/features#creating-a-new-bot)
2. В PowerShell из корня проекта подготовьте Python 3.12 и `.env`. Впишите полученный токен в `TELEGRAM_BOT_TOKEN` и сохраните файл. `.env` исключён из Git.

   ```powershell
   if (-not (Test-Path .venv\Scripts\python.exe)) { py -3.12 -m venv .venv }
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   notepad .env
   ```

3. Запустите `.\.venv\Scripts\python.exe -m traffic_bot --identify` и отправьте `/start` боту в личном чате. Скопируйте число из ответа, остановите процесс через `Ctrl+C` и впишите свой ID в `TELEGRAM_ADMIN_ID` в `.env`. Если ID уже известен, сразу впишите его в `.env`.
4. Запустите бот и обработчик Replay одной командой. При необходимости проверьте чтение настроек заранее через `--check-config`. Переменные окружения имеют приоритет над `.env`.

   ```powershell
   .\.venv\Scripts\python.exe -m traffic_bot
   ```

5. Отправьте `/start` и проверьте меню. Добавьте собственный чат командой `/add ВАШ_ID`, отправьте `/test` и откройте кнопку «Открыть на карте». Это демонстрационная точка в Краснодаре.
6. Передайте заказчику ссылку на бота. После его `/start` попросите сообщить число из ответа и выполните `/add ID`. Он сможет получать уведомления. Удаление из рассылки через `/remove ID` отзывает доступ и отменяет его неотправленные сообщения.

`/demo` отправляет два вымышленных примера с пометкой **ДЕМО** активным получателям. Оба примера ставятся в очередь один раз на базу. `/test` можно повторять для проверки доставки. `/replay` отдельно запускает инженерную запись и показывает отчёт только администратору. При перезапуске ожидающие и неудавшиеся инженерные отправки старой версии отменяются. История отправленных сообщений сохраняется.

`/status` показывает очередь и результаты Replay. `/pause` сохраняет очередь, `/resume` продолжает доставку, `/retry` повторяет отправки с ошибками. При запуске бот возобновляет ожидающие клиентские отправки, если рассылка включена. Если Telegram принял сообщение до сбоя и статус не успел сохраниться, повторная попытка может создать дубль.

История Replay хранится рядом с базой `TELEGRAM_DB_PATH`. При настройке по умолчанию это `telegram-demo-parser.db` и `telegram-demo.db`. Для этого токена запускайте одну копию бота. Для производственной доставки требуется согласованная прямоугольная зона `TELEGRAM_LIVE_BOUNDS` в порядке `west,south,east,north`. Фильтр отменяет отправку при пустой зоне, неизвестных координатах события или точке за границами. Подключение LIVE-источника по-прежнему проверяется отдельно.

Для полного регресса с установленным Chrome выполните команды ниже. Telegram-запросы в тестах перехватывает mock Bot API.

```powershell
$env:PARSER_TEST_CHANNEL = 'chrome'
.\.venv\Scripts\python.exe -m unittest traffic_bot.test_bot traffic_parser.test_parser traffic_parser.test_yandex experiments.traffic_canvas.test_stand experiments.traffic_canvas.test_core experiments.traffic_canvas.test_capture
```

## Запуск на Ubuntu VPS

Из корня проекта в PowerShell подготовьте копию файлов Git и утверждённого шаблона. Подставьте адрес VPS в `$Vps`. Команда выводит имя отдельной папки для переноса. Действующий `.env`, рабочие базы и диагностические кадры остаются в исходной рабочей копии.

```powershell
$Vps = 'ubuntu@YOUR_SERVER_IP'
$stageName = 'roadsignal-' + [Guid]::NewGuid().ToString('N')
$stagePath = Join-Path ([IO.Path]::GetTempPath()) $stageName
git checkout-index --all ('--prefix=' + $stagePath.Replace('\', '/') + '/')
if ($LASTEXITCODE -ne 0) { throw 'Не удалось подготовить файлы Git.' }
$assetPath = Join-Path $stagePath 'captures/poc-004-detection'
New-Item -ItemType Directory -Path $assetPath -Force | Out-Null
Copy-Item -LiteralPath 'captures/poc-004-detection/overview-template-1.png' -Destination $assetPath -ErrorAction Stop
scp -r $stagePath "${Vps}:~/"
if ($LASTEXITCODE -ne 0) { throw 'Не удалось перенести файлы на VPS.' }
Write-Output $stageName
```

На Ubuntu 24.04 подставьте выведенное имя в `upload_dir`. Остановите локальную копию бота перед серверным запуском с тем же токеном.

```bash
upload_dir="$HOME/ИМЯ_ПАПКИ_ИЗ_POWERSHELL"
sudo install -d -m 0755 /opt/roadsignal
sudo cp -a "$upload_dir/." /opt/roadsignal/
sudo apt-get update
sudo apt-get install -y python3-venv libgl1 libglib2.0-0t64
id -u roadsignal >/dev/null 2>&1 || sudo useradd --system --user-group --shell /usr/sbin/nologin roadsignal
cd /opt/roadsignal
sudo python3 -m venv .venv
sudo .venv/bin/python -m pip install -r requirements.txt
sudo install -d -m 0700 /etc/roadsignal
sudo touch /etc/roadsignal/roadsignal.env
sudo chmod 0600 /etc/roadsignal/roadsignal.env
sudoedit /etc/roadsignal/roadsignal.env
```

В `roadsignal.env` задайте `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_ID` и `TELEGRAM_DB_PATH=/var/lib/roadsignal/state.db`. Базовая служба запускает Telegram-демо. Для LIVE используется настройка ниже.

```bash
sudo install -m 0644 deploy/roadsignal.service /etc/systemd/system/roadsignal.service
sudo systemd-analyze verify /etc/systemd/system/roadsignal.service
sudo systemctl daemon-reload
sudo systemctl enable --now roadsignal
sudo journalctl -u roadsignal -n 30 --no-pager
```

При падении systemd перезапускает бот. После повторных неудачных запусков исправьте причину, затем выполните `sudo systemctl reset-failed roadsignal` и `sudo systemctl restart roadsignal`. Для обновления остановите службу, сделайте резервную копию `/var/lib/roadsignal`, замените код и обновите зависимости в `.venv`. Настройки в `/etc/roadsignal` и файлы состояния в `/var/lib/roadsignal` хранятся отдельно от кода.

### Включение LIVE в systemd

После подтверждённого пилота подготовьте рабочий файл `traffic_parser/yandex-live.krasnodar.toml` на основе черновика. Внесите согласованные границы и `min_interval_ms`. В `/etc/roadsignal/roadsignal.env` запишите те же границы в `TELEGRAM_LIVE_BOUNDS` и действующее основание в `ROADSIGNAL_LIVE_BASIS`.

```bash
cd /opt/roadsignal
sudo cp -n traffic_parser/yandex-live.krasnodar-proposed.toml traffic_parser/yandex-live.krasnodar.toml
sudoedit /opt/roadsignal/traffic_parser/yandex-live.krasnodar.toml
sudoedit /etc/roadsignal/roadsignal.env
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/roadsignal/chromium .venv/bin/python -m playwright install --with-deps chromium
sudo install -d -m 0755 /etc/systemd/system/roadsignal.service.d
sudoedit /etc/systemd/system/roadsignal.service.d/live.conf
```

Содержимое `live.conf`. Для тихого запуска добавьте `--quiet-first-pass` в конец `ExecStart`.

```ini
[Service]
Environment=PLAYWRIGHT_BROWSERS_PATH=/opt/roadsignal/chromium
RestartPreventExitStatus=2
CPUAccounting=yes
MemoryAccounting=yes
KillMode=mixed
ExecStart=
ExecStart=/opt/roadsignal/.venv/bin/python -m traffic_bot --live-profile traffic_parser/yandex-live.krasnodar.toml --confirm-live-access ${ROADSIGNAL_LIVE_BASIS}
```

```bash
sudo systemd-analyze verify /etc/systemd/system/roadsignal.service
sudo systemctl daemon-reload
sudo systemctl enable roadsignal
sudo systemctl restart roadsignal
sudo journalctl -u roadsignal -n 50 --no-pager
sudo systemctl show roadsignal -p MemoryCurrent -p MemoryPeak -p CPUUsageNSec
sudo du -sh /opt/roadsignal /var/lib/roadsignal
```

Остановить службу можно командой `sudo systemctl stop roadsignal`. Для следующих запусков используйте `sudo systemctl start roadsignal`.

[Установка Chromium](https://playwright.dev/python/docs/browsers) · [Настройки запуска systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) · [Постоянный каталог состояния](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#StateDirectory=)
