# Мониторинг ДТП в Краснодаре

Централизованный круглосуточный мониторинг новых отметок ДТП на Яндекс Картах в согласованной зоне Краснодара. Одно серверное ядро обрабатывает события. Один Telegram-бот доставляет уведомления получателям и предоставляет администратору функции управления. Способ получения актуальных отметок и условия использования исследуются.

Получатели ROADSignal видят статус подписки и получают подтверждённые события из Яндекс Карт. Проверка доставки и инженерный Replay доступны администратору из диагностики. Подключение LIVE-источника зависит от RES-001.

Текущий этап — только LIVE на действующих Яндекс Картах. Первый запуск готовится на компьютере владельца с Windows. Развёртывание на Ubuntu VPS отложено. [Состояние проекта](docs/PROJECT_STATE.md#режим-работы) · [AgentForge Lite](docs/DEVELOPMENT.md)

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

Активный сценарий описан в [разделе LIVE-пилота](#первый-разрешённый-live-пилот). Команды ниже сохранены для истории локальной фазы. Для `--channel chrome` нужен установленный Chrome. [Браузеры Playwright](https://playwright.dev/python/docs/browsers)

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

Профиль и адаптер принимают HTTPS-хосты `yandex.ru` и `yandex.com` с путями `/maps/35/krasnodar/probki/` и `/maps/35/krasnodar/traffic/`. Селекторы слоя учитывают «Дорожные события», «Road events» и «Traffic alerts». Парсер распознаёт карточки «ДТП» и «Accident». Названия и поля сохраняются в языке источника. [Английская справка Яндекс Карт](https://www.yandex.com/support/maps/en/concept/stoppers)

Playwright запускает Chrome без явной настройки прокси. На Windows диагностический NetLog подтвердил наследование пользовательского системного прокси. Штатный профиль использует прежний исходный URL. [Документация Chromium о прокси](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)

После HTTP 429 остановите запросы к Яндекс Картам до штатного восстановления. Зафиксируйте шаг отказа и условие следующего LIVE-запуска. [Условия возобновления](docs/PROJECT_STATE.md#штатное-возобновление-браузерного-пилота)

**Этап 1. Проверка страницы.** После подтверждения штатного повтора и допустимости автоматизированного открытия `--check-page` открывает один публичный вид. Проверка фиксирует HTTP-ответ, готовность интерфейса и состояние дорожного слоя. Если найден один выключенный переключатель, проверка один раз включает слой. Кадры, карточки, SQLite, Telegram и `LiveBasis` в этом режиме не используются. Пауза 15 000 мс задаётся локально.

```powershell
.\start_pilot.cmd --check-page
```

**Этап 2. Чтение событий и LIVE.** Успешная проверка страницы подтверждает доступность в одном сеансе. Перед чтением карточек проверьте допустимость обработки, задайте `min_interval_ms` по применимым условиям и передайте основание в `$LiveBasis`. Для сквозной доставки отдельно нужны допустимость хранения и отправки, подтверждённая география событий и тестовая база с единственным получателем-владельцем. [Условия публичной карты, п. 4.6](https://yandex.ru/legal/maps_termsofuse/ru/)

`min_interval_ms` применяется между циклами и действиями адаптера. К ним относятся навигация, перезагрузка, переключение слоя, открытие и закрытие карточки. Встроенные запросы страницы выполняет сам браузер. Если условия разрешения ограничивают этот трафик, его нужно оценить отдельно до пилота. HTTP 407, 429 и 451 останавливают сеанс, в том числе при фоновом ответе. Существенными также считаются 401 и 403 основного документа и ресурсов доменов источника. У 401 и 403 стороннего ресурса отдельная запись в сетевой диагностике. Страница может остаться непригодной, если этот ресурс нужен дорожному слою.

Контекст блокирует дальнейшие запросы при ограничении. В управляемой вкладке каждый шаг навигации проверяется до отправки, включая переход после HTTP 302. Также обнаруживаются явные переходы CAPTCHA и видимое ограничение по `selectors.blocked`. JSON проверки страницы содержит HTTP-статусы основного документа по порядку, ошибки фоновых ресурсов, `Retry-After` при наличии и тип остановки. Журнал содержит хосты, известные пути карты и безопасные коды ошибок. Параметры URL, cookies и полные заголовки в него не попадают. [Перехват запросов в Playwright](https://playwright.dev/python/docs/api/class-browsercontext#browser-context-route)

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --diagnostic-pilot --live-profile captures/yandex-live.toml `
  --confirm-live-access $LiveBasis --channel chrome --headed --theme light --width 1280 --height 720 `
  --timeout-ms 6000 --card-timeout-ms 1800 --log-level WARNING
```

С подтверждёнными условиями `--diagnostic-pilot` выполняет два цикла одного вида, проверяет все кандидаты и останавливается при недоступном кадре или полной ошибке чтения. SQLite по умолчанию работает в памяти. В консоль выводятся признаки наличия полей и ссылки. `repeat_verified: true` означает, что хотя бы один ID, подтверждённый в первом цикле, повторно прочитан во втором. Только при разрешённом хранении добавляйте `--state captures/yandex-diagnostic.db` или `--diagnostics captures/yandex-diagnostic-images` с новыми путями. Для приёмки мониторинга нужна новая отметка, обнаруженная между наблюдениями. [Офлайн-проверка независимого кадра](experiments/traffic_canvas/README.md#независимая-проверка-светлого-пресета-в-краснодаре)

`--max-source-errors` ограничивает серию полностью неуспешных циклов. Цикл помечается `read_error`, если кадр есть и все кандидаты завершились ошибкой чтения. Остановка после серии таких циклов даёт `stop_reason: card_read_failed` и код 1. Прочитанная карточка среди ошибочных даёт `degraded`. Успешный пустой кадр сбрасывает счётчик отказов.

Калибровка задаётся в `[[calibrations]]`. Для каждого вида указываются `center` в порядке широта, долгота, `zoom`, `size`, `viewport`, `dpr`, `box_origin`, `controls`, независимые `checks` и допустимый `max_error_m`. Строка точки имеет вид `[x, y, latitude, longitude]`, где `x` и `y` измеряются от левого верхнего угла снимка. Оценка возможна внутри опорной области при совпадении параметров снимка с калибровкой и подтверждённой ориентации севером вверх. LIVE-адаптер пока сообщает `rotation: null`, поэтому такая геопривязка не применяется. Число `held_out_error_m` характеризует только контрольные точки. У вычисленной координаты точность в метрах остаётся неизвестной.

### Автономное наблюдение одного окна

После подтверждения [условий возобновления](docs/PROJECT_STATE.md#штатное-возобновление-браузерного-пилота), включая допустимость непрерывного чтения и хранения, подготовьте `captures/yandex-live.toml` по [профилю-примеру](traffic_parser/yandex-live.example.toml). Установите допустимый `min_interval_ms`, укажите шаблон, оставьте `[grid]` отключённой и `refresh = "in_place"`. Передайте основание в `$LiveBasis`.

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --live-profile captures/yandex-live.toml `
  --confirm-live-access $LiveBasis --channel chrome --headed --continuous --format text `
  --state captures/yandex-one-window.db --timeout-ms 6000 --card-timeout-ms 1800
```

Процесс открывает собственную вкладку Chrome, сканирует один вид с интервалом из профиля и сохраняет прочитанные ID в SQLite. В терминале появляются сведения о каждом новом для этой базы ДТП, включая доступное место и ссылку на карточку. Повтор того же ID обновляет историю. Telegram для этого запуска не требуется. `Ctrl+C` завершает наблюдение. При явном ограничении доступа действуют [условия остановки](docs/PROJECT_STATE.md#штатное-возобновление-браузерного-пилота).

ROADSignal считывает поля видимой карточки вместе с её ссылкой. Подтверждённая запись сохраняется, если карточка закрылась или карта сместилась после чтения. В `map_observation` записываются положение значка в исходной области карты, центр камеры и масштаб. Улица берётся из поля карточки, когда оно есть. Экранная точка и центр камеры не считаются координатами ДТП. Ссылка на карточку может перестать показывать отметку после её исчезновения.

Если условия LIVE допускают чтение карточки места, включите `lookup_marker_location = true` в профиле. После сохранения ДТП без координат ROADSignal вызывает «Что здесь?» по исходной точке значка и сверяет координаты в карточке места с точкой из URL. Карты могут показать улицу, объект или район. Это приблизительное место ДТП. Адрес из самой карточки ДТП имеет приоритет.

Для уточнения на крупном масштабе задайте `detail_zoom` выше обзорного `camera.zoom`. Например, в наблюдении Ростовского шоссе на `z=17.76` отдельно видны проезжая часть и примыкание Солнечной улицы. Адаптер принимает уточнённую точку только после повторного чтения того же `trfev` на крупном масштабе. Если отметка исчезла или рядом открылось другое ДТП, остаётся исходный приблизительный ориентир. После уточнения программа возвращается к обзорному виду.

### Единый запуск LIVE и Telegram

После подтверждения условий автоматизированного доступа, хранения и рассылки заполните допустимый `min_interval_ms` в профиле. Согласованная предварительная [зона Краснодара и подъездов](traffic_parser/yandex-live.krasnodar-proposed.toml) вынесена в отдельный профиль. Для первой сквозной проверки используется один вид из `captures/yandex-live.toml` без сетки. Остановите прежнюю копию бота перед запуском.

На Windows из CMD в корне проекта запустите `start_pilot.cmd --check-config`. Проверка читает профиль и открывает `captures/telegram-live-owner-test.db` только для чтения. В базе должен быть ровно один активный получатель, совпадающий с администратором. Командный файл задаёт зону `38.76,44.96,39.16,45.19` и запускает два цикла одного видимого окна Chrome в режиме `--single-event-pilot`.

После штатного восстановления доступа, заполнения `min_interval_ms` и установки `ROADSIGNAL_LIVE_BASIS` в окружении текущего CMD запустите:

```cmd
start_pilot.cmd
```

Из подготовленной среды Ubuntu с отдельной тестовой SQLite, настройками Telegram и `ROADSIGNAL_LIVE_BASIS` из окружения запустите тот же пилот с установленным Chromium. Добавьте `--check-config` для предварительной проверки без сети.

```bash
.venv/bin/python -m traffic_bot --single-event-pilot --live-profile captures/yandex-live.toml
```

Пилот учитывает первую пригодную для доставки отметку, прочитанную в первом цикле. Копии этой карточки и ранее накопленная очередь не отправляются. Режим заканчивается автоматически, опрос Telegram не запускается. Код `0` означает одну доставку владельцу и повтор того же ID во втором цикле. Код `1` означает, что цепочка не подтверждена, например если выбранная отметка исчезла к повторному чтению. Код `2` сообщает об ошибке конфигурации.

В `captures/telegram-live-owner-test.log` и двух ротируемых копиях по 1 МиБ доступны результаты циклов и причины остановки. Строка `LIVE пилот` показывает факт выбора события, число доставок и повтор того же ID. История хранится в `captures/telegram-live-owner-test-live-parser.db`. При отдельном запуске только с `--owner-only` бот продолжает опрос Telegram, а обычная доставка работает по правилам очереди.

### Непрерывный запуск на Windows

После первого сквозного пилота и подтверждения условий непрерывного наблюдения `start_pilot.cmd --continuous` запускает Chrome и бот с теми же локальными профилем, зоной и тестовой SQLite владельца. Проверка команды без сети — `start_pilot.cmd --continuous --check-config`. Для остановки используйте `Ctrl+C`.

При HTTP 429, CAPTCHA или другом явном ограничении монитор закрывает сеанс и сохраняет причину в SQLite. Следующий запуск с этой базой оставляет карту остановленной. После подтверждения штатного восстановления добавьте `--resume-live` к разовому запуску пилота или к команде `start_pilot.cmd --continuous`. Основание доступа и допустимый интервал задаются по условиям выбранного режима. [Условия возобновления](docs/PROJECT_STATE.md#штатное-возобновление-браузерного-пилота)

### Доставка по ссылке из проверенного окна

Для отправки подходит подтверждённое ДТП с координатами внутри `TELEGRAM_LIVE_BOUNDS`. Если координат нет, нужна ссылка с совпадающим `trfev` и подтверждённое окно, целиком лежащее в этой зоне. Ссылка сохраняет `ll` как центр камеры. В тексте сообщения координаты события появятся только при наличии данных о самой отметке.

При наличии ссылки на событие и координат Telegram-карточка получает две кнопки. Одна открывает отметку на карте. Другая открывает сохранённую точку на крупном масштабе, даже если отметка уже исчезла. Для приблизительных координат кнопка подписана «Приблизительная точка».

Для одного фиксированного вида в профиле можно заполнить [`verified_window`](traffic_parser/yandex-live.example.toml). `bounds` в порядке `west,south,east,north` должны независимо подтверждать внешний охват всей снимаемой области, с запасом на неизвестный поворот. Сверьте фактическую страницу, центр и масштаб, `viewport`, `capture_box_css` и DPR. Код сравнивает их с параметрами проверенного вида перед использованием границ окна. Для рабочей конфигурации независимое подтверждение окна ещё требуется.

Пока географических данных недостаточно, уведомление ждёт в SQLite. На следующих циклах очередь сверяется с последним наблюдением того же ID. Уже отправленные уведомления остаются дедуплицированными.

### Снимок карты в уведомлении

Для согласованного пилота в чате владельца задайте `attach_map_preview = true` и `detail_zoom` выше `camera.zoom` в рабочем LIVE-профиле. Если карточка ДТП не содержит координат, для поиска точки можно включить `lookup_marker_location` при доступном действии «Что здесь?».

ROADSignal сначала сохраняет карточку, затем приближает место и открывает значок повторно. Снимок области карты сохраняется в SQLite после подтверждения того же `trfev`. На кадре кольцом выделен значок ДТП. Бот отправляет одним сообщением фото с подписью и доступными кнопками карты. Если подходящего снимка нет, приходит текстовое уведомление.

### Политика первого запуска

Для первого запуска выбрана штатная отправка существующих подтверждённых отметок, затем только отметок с новыми `trfev`. Для альтернативного тихого запуска есть `--quiet-first-pass`. В этом режиме первый полный обход сохраняет ID как `ACTIVE`. Рассылка начинается со следующей новой отметки после успешных наблюдений всех областей текущей сетки. В SQLite сохраняется прогресс по областям, включая перезапуск во время первого обхода. При ошибке чтения или недоступном кадре область ждёт следующего успешного наблюдения.

Повторный `trfev` обновляет `last_seen_at`, данные карточки и статус `ACTIVE`. Получатель видит время из карточки и время первого обнаружения по Москве отдельными строками. Сообщения о проблемах источника и восстановлении чтения поступают в личный чат администратора. Одна серия ошибок даёт одно предупреждение. Остановка мониторинга отображается отдельно.

Обработка снятых отметок следует за сквозной проверкой действующей карты. Статус `REMOVED` и время снятия можно фиксировать после настраиваемого числа последовательных полных и доказанно свежих наблюдений той же области. Начальный порог — три. При `data_freshness = unverified` оснований для этого перехода пока нет.

## Пилот дополнительных источников

Из корня проекта в CMD запустите чтение [региональных источников](publication-sources.toml) с существующим токеном и `TELEGRAM_ADMIN_ID` из `.env`. Для одного прохода добавьте `--publication-once`, для проверки конфигурации без сети — `--check-config`. Остановка при запуске в открытом окне — `Ctrl+C`.

```cmd
.venv\Scripts\python.exe -m traffic_bot --publication-config publication-sources.toml
```

Уведомления идут исключительно владельцу из отдельной SQLite `captures/telegram-publications-owner-test.db`. Журнал — `captures/telegram-publications-owner-test.log`. Активное чтение RSS использует 15-минутный интервал. Для отправки подходят публикации не старше 24 часов, в которых ДТП прямо локализовано в Краснодаре. Сообщение содержит название фактического источника, время публикации и кнопку на оригинал. Повторы одной публикации отсеиваются в SQLite. Разные ссылки на одно происшествие остаются отдельными, если принадлежность к одному событию не установлена. Этот режим работает отдельно от Яндекс Карт.

Для включения Telegram-канала администратор канала добавляет существующего бота и согласует обработку публикаций. После этого укажите его точный числовой `chat_id`, основание в `use_basis` и включите запись в TOML. Polling принимает `channel_post` только из настроенных каналов. При запуске одних RSS бот может отправлять сообщения без polling. [Получение публикаций ботом](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get)

В первом рабочем проходе прочитано 10 записей «Югополиса» и 100 записей «Живой Кубани». Пригодных уведомлений о свежих ДТП Краснодара в этих ответах не было. Остальные записи в TOML — кандидаты. У KrasnodarMedia лента вернула неполный XML, правила отдельно оговаривают коммерческое использование. Для «Кубань 24» и `93.ru` пригодная лента пока не подтверждена. Каналы ждут подключения бота. [Условия «Югополиса»](https://www.yugopolis.ru/about/) · [Условия «Живой Кубани»](https://www.livekuban.ru/) · [Правила KrasnodarMedia](https://krasnodarmedia.su/rules/)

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

История Replay хранится рядом с базой `TELEGRAM_DB_PATH`. При настройке по умолчанию это `telegram-demo-parser.db` и `telegram-demo.db`. Для этого токена запускайте одну копию бота. Производственный фильтр использует согласованную зону `TELEGRAM_LIVE_BOUNDS` и [географические данные события](#доставка-по-ссылке-из-проверенного-окна). Известная точка за границами зоны отменяет отправку.

### Автоматизированные проверки

Команды относятся к завершённой локальной фазе. Telegram-запросы в этом наборе перехватывает mock Bot API.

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

В непрерывном режиме локальный сбой запуска Chromium завершает процесс с кодом `1`, и применяется `Restart=on-failure`. При явном ограничении источника останавливается монитор карты, а бот остаётся доступен для диагностики. После такого ограничения запускать монитор снова следует только после [подтверждения штатного режима](docs/PROJECT_STATE.md#штатное-возобновление-браузерного-пилота).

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
