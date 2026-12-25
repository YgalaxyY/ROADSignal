<p align="center">
  <img src="assets/roadsignal-social-preview.png" width="720" alt="ROADSignal — мониторинг дорожных событий">
</p>

# ROADSignal

**Производственно ориентированная система мониторинга ДТП: браузерная карта → компьютерное зрение и DOM → SQLite → Telegram.**

[![CI](https://github.com/YgalaxyY/ROADSignal/actions/workflows/check.yml/badge.svg)](https://github.com/YgalaxyY/ROADSignal/actions/workflows/check.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB.svg)](https://www.python.org/)
[![Status](https://img.shields.io/badge/status-live--pilot-orange.svg)](#текущий-статус-и-ограничения)

ROADSignal наблюдает дорожные события на карте в управляемом Chrome, распознаёт значки ДТП, читает карточки, отслеживает жизненный цикл каждой отметки и доставляет получателям Telegram-карточки с местом, описанием, кнопкой карты и подтверждённым фото. Администратор управляет подписчиками, рассылкой, диагностикой и восстановлением монитора через бота.

> **English summary.** ROADSignal is a Python incident-monitoring pipeline for browser-based road maps. It combines Playwright-driven Chrome sessions, OpenCV marker detection, DOM card extraction, vector-layer signals, OSM-based geographic filtering, durable SQLite queues and a Telegram bot with subscription management, delivery receipts, photo edits and incident-removal updates. The project is a working live pilot with measured evidence; it is not yet a guaranteed safety-critical alerting service.

## Почему проект интересен

- **End-to-end наблюдение без ручного ввода.** Chrome/Playwright открывает карту, OpenCV находит значки, адаптер кликает по ним, проверяет тип карточки и стабильный `trfev`, а затем связывает повторные наблюдения того же события.
- **Не только скриншоты.** Используются сигналы векторного дорожного слоя, DOM-карточки, публичные ссылки, версия слоя, проекция камеры и контроль целостности охвата.
- **Географическая точность.** Контур города в GeoJSON, справочники улиц OpenStreetMap, оценка ориентира, фильтр границы и раздельная маркировка точной и приблизительной позиции.
- **Жизненный цикл события.** SQLite хранит `ACTIVE`/`REMOVED`, первое и последнее наблюдение, время карточки, очередь доставки и квитанции Telegram. Снятие отметки редактирует исходное сообщение, а не создаёт дубль.
- **Telegram как операционная панель.** Заявки подписчиков, одобрение администратором, история, статистика, пауза рассылки, диагностика окон карты, проверка доставки и инженерный Replay.
- **Устойчивость.** Супервизор перезапускает worker, различает сбои Telegram и источника, останавливается при CAPTCHA/HTTP 429, соблюдает `Retry-After`, автоматически проверяет восстановление по полному свежему кадру.
- **Проверяемость.** Оффлайн Replay, локальный симулятор карты, mock Bot API, unittest-регрессии и CI без обращения к внешним источникам.

## Архитектура

```mermaid
flowchart LR
    Map[Дорожная карта] --> Chrome[Chrome + Playwright]
    Chrome --> CV[OpenCV detector]
    Chrome --> DOM[DOM card reader]
    Chrome --> Vector[Vector layer signals]
    CV --> Core[Event core]
    DOM --> Core
    Vector --> Core
    OSM[OSM boundary + roads] --> Core
    Core --> SQLite[(SQLite<br/>history + delivery queue)]
    SQLite --> Bot[Telegram bot]
    Bot --> Users[Подписчики]
    Bot --> Admin[Администратор]
    Admin --> Bot
    Supervisor[Supervisor + recovery] --> Chrome
    Supervisor --> Bot
```

Основные компоненты:

| Каталог | Назначение |
|---|---|
| `traffic_parser/` | Браузерный адаптер, компьютерное зрение, чтение карточек, география, жизненный цикл событий и профили городов. |
| `traffic_bot/` | Telegram-бот, очередь доставки, подписчики, панель администратора, уведомления и городской супервизор. |
| `experiments/traffic_canvas/` | Локальный стенд, симулятор карты и Replay для оффлайн-проверки логики. |
| `deploy/` | Ubuntu VPS installer, systemd unit и перенос Windows-конфигурации. |
| `docs/` | Продуктовое видение, архитектура, требования, LIVE-отчёты, план проверок и журнал задач. |
| `OPERATIONS.md` | Полный операционный runbook: профили, запуск городов, пилоты, диагностика и эксплуатационные правила. |

## Измеренные результаты LIVE-пилота

Цифры относятся к указанным сборкам и сеансам; это не гарантия для будущих запусков.

| Проверка | Результат |
|---|---|
| Краснодар, 14 декабря 2026 | Зарегистрировано 128 событий, опубликовано 116, из них 110 с фото. Снятие отмечено у 4 опубликованных событий. |
| Новороссийск, 14 декабря 2026 | Опубликовано 6 событий, все с фото; снятие отмечено у всех 6. |
| Скорость внутреннего пути | Медиана от получения векторного сигнала до первого ответа Telegram — около **1,02 с** в измеренной выборке; 114 обычных отправок заняли менее 5 с от постановки в очередь до ответа Telegram. |
| Ночной прогон | 5 958 успешных циклов из 5 968 в первом запуске; полный городской кадр был доступен в 233 из 587 минут из-за CAPTCHA и остановок источника. |
| Локальная производительность | В Windows-сценарии из 12 циклов медиана обработки окна — 275 мс, p95 — 575 мс. |
| Честное ограничение | Цель 30 секунд от минуты карточки до Telegram пока не достигнута: основная задержка связана с доступностью свежего дорожного слоя и полнотой независимого эталона. |

Подробные доказательства: [дневной LIVE-отчёт](docs/LIVE_2026-12-14.md), [ночной отчёт](docs/NIGHT_2026-12-14.md), [анализ задержки](docs/LIVE_LATENCY_2026-12-11_12.md), [план проверок](docs/TEST_PLAN.md).

## Быстрый запуск на Windows

Требования: Python 3.12, установленный Google Chrome, Telegram-бот от BotFather. Команды выполняются из корня репозитория в PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

1. Впишите `TELEGRAM_BOT_TOKEN` в `.env`.
2. Получите свой числовой Telegram ID:

   ```powershell
   .\.venv\Scripts\python.exe -m traffic_bot --identify
   ```

   Отправьте `/start` боту, скопируйте ID из ответа, остановите процесс через `Ctrl+C` и впишите ID в `TELEGRAM_ADMIN_ID`.
3. Проверьте конфигурацию без сетевого запуска монитора:

   ```powershell
   .\start_city_live.cmd --check-config
   ```

4. Запустите Краснодар:

   ```powershell
   .\start_city_live.cmd
   ```

Для Новороссийска используется отдельный бот и `start_novorossiysk_live.cmd`. Полные правила первого запуска, паузы источника, секторов, фото и остановки описаны в [OPERATIONS.md](OPERATIONS.md). Установка на Ubuntu VPS — в [deploy/VPS.md](deploy/VPS.md).

## Проверка без внешних источников

CI выполняет компиляцию, lint критичных ошибок, импортные проверки и оффлайн-regression пакет. Локально можно повторить основную часть:

```powershell
.\.venv\Scripts\python.exe -m compileall -q traffic_bot traffic_parser experiments/traffic_canvas deploy
.\.venv\Scripts\python.exe -m unittest traffic_bot.test_alerts traffic_bot.test_fast_delivery traffic_bot.test_managed_runtime traffic_parser.test_city_profile traffic_parser.test_window_schedule
```

Полный набор команд находится в [.github/workflows/check.yml](.github/workflows/check.yml). Инструкции для участников — в [CONTRIBUTING.md](CONTRIBUTING.md).

## Скриншоты и демонстрационные материалы

Сейчас в репозитории намеренно нет реальных снимков Telegram-чатов и LIVE-карты: перед публикацией их нужно проверить на персональные данные, токены, идентификаторы чатов, имена, аватары и права на изображение карты. Список нужных кадров, требования к цензуре и готовые тексты для GitHub собраны в [docs/PUBLISHING.md](docs/PUBLISHING.md).

## Текущий статус и ограничения

- Проект является рабочим LIVE-пилотом, а не единственным источником критически важных дорожных уведомлений.
- Полнота обнаружения не доказана без независимого перечня всех ДТП за тот же интервал.
- Доступность и свежесть слоя источника ограничивают итоговую задержку. ROADSignal фиксирует эту неопределённость отдельно от скорости своей обработки.
- При CAPTCHA, HTTP 429 или ином явном ограничении монитор останавливает запросы. Проект не предназначен для обхода технических ограничений источника.
- Пользователь обязан самостоятельно проверить условия использования картографического сервиса, допустимую нагрузку и право на публикацию снимков карты.
- Токены, базы получателей, файлы сессий и реальная переписка не должны попадать в Git. См. [SECURITY.md](SECURITY.md).

## Документация

| Документ | Содержание |
|---|---|
| [PRODUCT_VISION.md](docs/PRODUCT_VISION.md) | Продуктовая концепция, роли и бизнес-правила. |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Компоненты и границы ответственности. |
| [REQUIREMENTS.md](docs/REQUIREMENTS.md) | Функциональные и нефункциональные требования. |
| [OPERATIONS.md](OPERATIONS.md) | Полный runbook запуска и эксплуатации. |
| [TEST_PLAN.md](docs/TEST_PLAN.md) | Приёмочные сценарии и методика измерений. |
| [PROJECT_STATE.md](docs/PROJECT_STATE.md) | Текущее внутреннее состояние разработки. |
| [PUBLISHING.md](docs/PUBLISHING.md) | Материалы для публичного GitHub-релиза. |
| [TELEGRAM_SETUP.md](docs/TELEGRAM_SETUP.md) | Оформление и настройка Telegram-бота. |

## Лицензия и атрибуция

Код распространяется по [Apache License 2.0](LICENSE). Данные улиц и границ OpenStreetMap используются по ODbL 1.0; источники указаны в [assets/krasnodar/SOURCES.md](assets/krasnodar/SOURCES.md) и [assets/novorossiysk/SOURCES.md](assets/novorossiysk/SOURCES.md). Названия продуктов и сервисов принадлежат их правообладателям.
