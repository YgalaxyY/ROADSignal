# Мониторинг ДТП в Краснодаре

Централизованный круглосуточный мониторинг новых отметок ДТП на Яндекс Картах в согласованной зоне Краснодара. Одно серверное ядро обрабатывает события. Один Telegram-бот доставляет уведомления получателям и предоставляет администратору функции управления. Способ получения актуальных отметок и условия использования исследуются.

Получатели ROADSignal видят статус подписки и получают подтверждённые события из Яндекс Карт. Проверка доставки и инженерный Replay доступны администратору из диагностики. Подключение LIVE-источника зависит от RES-001.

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

Профиль и адаптер принимают HTTPS-хосты `yandex.ru` и `yandex.com` с путями `/maps/35/krasnodar/probki/` и `/maps/35/krasnodar/traffic/`. Селекторы слоя учитывают «Дорожные события» и «Road events», а парсер распознаёт карточки «ДТП» и «Accident». Названия и поля сохраняются в языке источника. [Английская справка Яндекс Карт](https://www.yandex.com/support/maps/en/concept/stoppers)

Playwright запускает Chrome без явной настройки прокси. На Windows диагностический NetLog подтвердил наследование пользовательского системного прокси. Штатный профиль использует прежний исходный URL. После HTTP 429 используйте локальную проверку `--check-config` до восстановления доступа. [Документация Chromium о прокси](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)

Диагностика доступности страницы через `--diagnostic-pilot` открывает один публичный вид. Она проверяет готовность интерфейса и геометрию области карты. Если страница готова и найден один выключенный переключатель дорожных событий, проверка один раз включает слой. Захват кадров, чтение карточек, SQLite и Telegram в этом режиме отключены. `--interval-ms 15000` задаёт локальную паузу между действиями. Для офлайн-проверки добавьте `--check-config`.

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --diagnostic-pilot --live-profile captures/yandex-live.toml --channel chrome --interval-ms 15000 --timeout-ms 10000
```

Для диагностики с чтением событий нужен подтверждённый способ их обработки. Задайте `min_interval_ms` из применимых условий и передайте основание в `$LiveBasis`. Техническая проверка и коммерческая эксплуатация оцениваются отдельно. [Условия публичной карты, п. 4.6](https://yandex.ru/legal/maps_termsofuse/ru/)

`min_interval_ms` применяется между циклами и действиями адаптера. К ним относятся навигация, перезагрузка, переключение слоя, открытие и закрытие карточки. Встроенные запросы страницы выполняет сам браузер. Если условия разрешения ограничивают этот трафик, его нужно оценить отдельно до пилота. HTTP 401, 403, 407, 429 и 451 останавливают сеанс, в том числе при ответе на фоновый запрос. Проверка страницы показывает хост, тип запроса и значение `Retry-After` при наличии. Остановка также действует для явной навигации CAPTCHA и видимого ограничения по `selectors.blocked`. Для ограничения на том же URL без известного селектора детектирование на реальной карте ещё не подтверждено.

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --diagnostic-pilot --live-profile captures/yandex-live.toml `
  --confirm-live-access $LiveBasis --channel chrome --headed --theme light --width 1280 --height 720 `
  --timeout-ms 6000 --card-timeout-ms 1800 --log-level WARNING
```

С подтверждёнными условиями `--diagnostic-pilot` выполняет два цикла одного вида, проверяет все кандидаты и останавливается при недоступном кадре или полной ошибке чтения. SQLite по умолчанию работает в памяти. В консоль выводятся признаки наличия полей и ссылки. `repeat_verified: true` означает, что хотя бы один ID, подтверждённый в первом цикле, повторно прочитан во втором. Только при разрешённом хранении добавляйте `--state captures/yandex-diagnostic.db` или `--diagnostics captures/yandex-diagnostic-images` с новыми путями. Для приёмки мониторинга нужна новая отметка, обнаруженная между наблюдениями. [Офлайн-проверка независимого кадра](experiments/traffic_canvas/README.md#независимая-проверка-светлого-пресета-в-краснодаре)

`--max-source-errors` ограничивает серию полностью неуспешных циклов. Цикл помечается `read_error`, если кадр есть и все кандидаты завершились ошибкой чтения. Остановка после серии таких циклов даёт `stop_reason: card_read_failed` и код 1. Прочитанная карточка среди ошибочных даёт `degraded`. Успешный пустой кадр сбрасывает счётчик отказов.

Калибровка задаётся в `[[calibrations]]`. Для каждого вида указываются `center` в порядке широта, долгота, `zoom`, `size`, `viewport`, `dpr`, `box_origin`, `controls`, независимые `checks` и допустимый `max_error_m`. Строка точки имеет вид `[x, y, latitude, longitude]`, где `x` и `y` измеряются от левого верхнего угла снимка. Оценка возможна внутри опорной области при совпадении параметров снимка с калибровкой и подтверждённой ориентации севером вверх. LIVE-адаптер пока сообщает `rotation: null`, поэтому такая геопривязка не применяется. Число `held_out_error_m` характеризует только контрольные точки. У вычисленной координаты точность в метрах остаётся неизвестной.

### Единый запуск LIVE и Telegram

После подтверждения условий автоматизированного доступа, хранения и рассылки заполните допустимый `min_interval_ms` в профиле. Согласованная предварительная [зона Краснодара и подъездов](traffic_parser/yandex-live.krasnodar-proposed.toml) вынесена в отдельный профиль. Для первой сквозной проверки используется один вид из `captures/yandex-live.toml` без сетки. Остановите прежнюю копию бота перед запуском.

На подготовленной рабочей копии `captures/telegram-live-owner-test.db` содержит только активный чат администратора. Для теста укажите эту базу и согласованное значение `TELEGRAM_LIVE_BOUNDS` в отдельном окне PowerShell.

```powershell
$env:TELEGRAM_DB_PATH = 'captures/telegram-live-owner-test.db'
$env:TELEGRAM_LIVE_BOUNDS = '38.76,44.96,39.16,45.19'
.\.venv\Scripts\python.exe -m traffic_bot --live-profile captures/yandex-live.toml --channel chrome --confirm-live-access $LiveBasis --cycles 2
```

`--check-config` проверяет профиль и настройки без сетевых запросов. `--cycles 2` ограничивает число наблюдений и сохраняет обработку всех кандидатов на кадре. Ожидаемый результат — отправка в тестовый чат при первом подтверждении и отсутствие повторной отправки того же ID. После второго цикла бот завершает наблюдение и продолжает опрос Telegram до `Ctrl+C`. В консоли видны состояние источника, свежесть, кандидаты, подтверждения, новые ID, дубликаты, доставки и ошибки. История LIVE сохраняется в базе с суффиксом `-live-parser.db` рядом с `TELEGRAM_DB_PATH`. Ссылка на карточку и время первого обнаружения сохраняются вместе с событием. Для штатной доставки нужна точка внутри согласованной зоны. `trfev` связывает ссылку с карточкой, а `ll` показывает центр камеры. Уведомление по одной ссылке требует отдельного подтверждения места отметки. Имя автора карточки не считывается.

### Политика первого запуска

Для первого запуска выбрана штатная отправка существующих подтверждённых отметок, затем только отметок с новыми `trfev`. Для альтернативного тихого запуска есть `--quiet-first-pass`. В этом режиме первый полный обход сохраняет ID как `ACTIVE`. Рассылка начинается со следующей новой отметки после успешных наблюдений всех областей текущей сетки. В SQLite сохраняется прогресс по областям, включая перезапуск во время первого обхода. При ошибке чтения или недоступном кадре область ждёт следующего успешного наблюдения.

Повторный `trfev` обновляет `last_seen_at`, данные карточки и статус `ACTIVE`. Получатель видит время из карточки и время первого обнаружения по Москве отдельными строками. Сообщения о проблемах источника и восстановлении чтения поступают в личный чат администратора. Одна серия ошибок даёт одно предупреждение. Остановка мониторинга отображается отдельно.

Обработка снятых отметок следует за сквозной проверкой действующей карты. Статус `REMOVED` и время снятия можно фиксировать после настраиваемого числа последовательных полных и доказанно свежих наблюдений той же области. Начальный порог — три. При `data_freshness = unverified` оснований для этого перехода пока нет.

## Локальный запуск Telegram-бота

1. В BotFather выполните `/newbot`. Задайте имя `ROADSignal` и свободное имя пользователя с окончанием `bot`. [BotFather](https://t.me/BotFather) · [Инструкция Telegram](https://core.telegram.org/bots/features#creating-a-new-bot)
2. В PowerShell из корня проекта подготовьте Python 3.12 и `.env`. Впишите полученный токен в `TELEGRAM_BOT_TOKEN` и сохраните файл. `.env` исключён из Git.

   ```powershell
   if (-not (Test-Path .venv\Scripts\python.exe)) { py -3.12 -m venv .venv }
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   notepad .env
   ```

3. Запустите `.\.venv\Scripts\python.exe -m traffic_bot --identify` и отправьте `/start` боту в личном чате. Скопируйте число из ответа, остановите процесс через `Ctrl+C` и впишите свой ID в `TELEGRAM_ADMIN_ID` в `.env`. Если ID уже известен, сразу впишите его в `.env`.
4. Запустите бот. При необходимости проверьте чтение настроек заранее через `--check-config`. Переменные окружения имеют приоритет над `.env`.

   ```powershell
   .\.venv\Scripts\python.exe -m traffic_bot
   ```

5. Отправьте `/start`. В панели **ROADSignal Control** откройте «Диагностика» → «Проверить доставку в моём чате». Бот отправит карточку «Проверка доставки» в личный чат администратора.
6. После `/start` получателя администратор увидит заявку с кнопками «Одобрить» и «Отклонить». Заявки доступны в разделе «Получатели» → «Запросы». В разделе «Получатели» также можно отключить или повторно включить подписку. `/add ID` поддерживается как резервная команда. `/remove ID` открывает подтверждение отключения. Подтверждённое отключение отменяет неотправленные сообщения этого чата.

В очередь рассылки попадают только подтверждённые LIVE-события. При обновлении старые ожидающие и неудавшиеся отправки демо, тестов и Replay отменяются. История отправленных сообщений сохраняется. Проверка доставки идёт напрямую в чат администратора, а инженерный Replay обрабатывает запись и показывает отчёт в диагностике. При недоступном мониторинге получатель видит «Мониторинг временно недоступен».

Панель показывает состояние источника, свежесть данных, очередь, статистику и сохранённую историю LIVE. Результаты Replay видны в диагностике. Статистика за день использует московское время. Старые отправки без даты входят в общий итог. `/pause` сохраняет очередь, `/resume` продолжает доставку, `/retry` повторяет отправки с ошибками. При запуске в режиме LIVE бот возобновляет ожидающие отправки, если рассылка включена. Если Telegram принял сообщение до сбоя и статус не успел сохраниться, повторная попытка может создать дубль. [Форматирование Telegram Bot API](https://core.telegram.org/bots/api#formatting-options)

Для обновления остановите прежний процесс через `Ctrl+C` и запустите из корня проекта `.\.venv\Scripts\python.exe -m traffic_bot`. Существующий `.env` используется при запуске, а SQLite дополняется автоматически. Токен и параметры подключения заново вводить не требуется.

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
