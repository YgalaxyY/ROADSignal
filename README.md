# Мониторинг ДТП в Краснодаре

Централизованный круглосуточный мониторинг новых отметок ДТП на Яндекс Картах в согласованной зоне Краснодара. Одно серверное ядро обрабатывает события. Один Telegram-бот доставляет уведомления получателям и предоставляет администратору функции управления. Способ получения актуальных отметок и условия использования исследуются.

Приоритет ROADSignal — основной парсер. Локальные источники доступны для проверки. Подключение LIVE-источника Яндекс Карт зависит от RES-001. Дальнейшая разработка Telegram отложена.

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

Локальный `captures/yandex-live.toml` использует светлый шаблон POC-004 из `captures/poc-004-detection/overview-template-1.png`. При восстановлении профиля из [примера](traffic_parser/yandex-live.example.toml) укажите `template = "poc-004-detection/overview-template-1.png"` относительно папки профиля. Таблица `[detector]` задаёт порог 0.70 и шесть масштабов для LIVE. При явной передаче `--threshold` или `--scale` CLI переопределяет соответствующее поле профиля. Для одной области оставьте `[grid]` отключённой и `refresh = "in_place"`. Селектор `ready` проверяет состояние приложения. Свежесть слоя проверяется отдельно.

После подтверждения доступа задайте в профиле разрешённый `min_interval_ms` и передайте основание в `$LiveBasis`. Перед запуском проверьте профиль офлайн командой `python -m traffic_parser --source live --live-profile captures/yandex-live.toml --check-config`. Ожидаются `network_used: false`, `threshold: 0.7` и шесть масштабов.

```powershell
.\.venv\Scripts\python.exe -m traffic_parser --source live --live-profile captures/yandex-live.toml `
  --confirm-live-access $LiveBasis --channel chrome --headed --theme light --width 1280 --height 720 `
  --cycles 2 --max-source-errors 1 --timeout-ms 6000 --card-timeout-ms 1800 --log-level WARNING `
  --state captures/yandex-pilot.db
```

Для первого прохода используйте отдельную новую SQLite. Первый цикл должен зарегистрировать выбранный `trfev`, второй обновить то же наблюдение без новой записи. Для приёмки LIVE отдельно нужна самостоятельно обнаруженная новая отметка между наблюдениями. При ограничении доступа процесс останавливается. Добавляйте `--diagnostics captures/yandex-pilot` только если условия пилота допускают сохранение кадров. Сетка из `[grid]` остаётся расчётной до проверки размаха карты. `--two-level` требует `detail_zoom` и калибровки и принимает детали только для того же `trfev`. [Офлайн-проверка независимого кадра](experiments/traffic_canvas/README.md#независимая-проверка-светлого-пресета-в-краснодаре)

Калибровка задаётся в `[[calibrations]]`. Для каждого вида указываются `center` в порядке широта, долгота, `zoom`, `size`, `viewport`, `dpr`, `box_origin`, `controls`, независимые `checks` и допустимый `max_error_m`. Строка точки имеет вид `[x, y, latitude, longitude]`, где `x` и `y` измеряются от левого верхнего угла снимка. Метод возвращает приблизительную точку только внутри опорной области при совпадении параметров кадра. Погрешность в записи отражает проверочные точки этого вида.
