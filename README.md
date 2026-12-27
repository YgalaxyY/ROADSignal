<div align="center">

<img src="assets/roadsignal-bot-avatar.png" alt="ROADSignal" width="96">

# ROADSignal

**Раннее обнаружение ДТП на Яндекс Картах с доставкой в Telegram**<br>
Браузерный мониторинг · компьютерное зрение · жизненный цикл событий · операционная диагностика

[![CI](https://github.com/YgalaxyY/ROADSignal/actions/workflows/check.yml/badge.svg)](https://github.com/YgalaxyY/ROADSignal/actions/workflows/check.yml)
[![Release](https://img.shields.io/github/v/release/YgalaxyY/ROADSignal?sort=semver)](https://github.com/YgalaxyY/ROADSignal/releases)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB.svg)](https://www.python.org/)
[![Status](https://img.shields.io/badge/status-live--pilot-orange.svg)](docs/PROJECT_STATE.md)

[Демонстрация](#демонстрация) ·
[Подтверждённые результаты](#что-уже-подтверждено) ·
[Быстрый старт](#быстрый-старт) ·
[Честные ограничения](#честные-ограничения) ·
[English summary](#english-summary)

<img src="assets/roadsignal-social-preview.png" alt="ROADSignal — мониторинг дорожных событий" width="100%">

</div>

## Что делает проект

ROADSignal наблюдает за публичной картой Краснодара, находит новые отметки ДТП, читает доступные поля карточки, уточняет приблизительное место и отправляет одно событие активным получателям Telegram. Когда отметка подтверждённо исчезает, исходное сообщение обновляется, а не превращается в дубль.

Проект интересен не только парсингом карты. Это сквозной конвейер наблюдения и эксплуатации:

1. **Получение данных.** Playwright управляет установленным Chrome, следит за готовностью дорожного слоя, CAPTCHA, HTTP-ограничениями и свежестью кадра.
2. **Обнаружение и чтение.** OpenCV и DOM-сигналы выделяют кандидатов, открывают карточку, извлекают тип, описание, время и стабильный `trfev` при его наличии.
3. **Событийное ядро.** SQLite различает новые, повторные, уточнённые и снятые события, сохраняет задания доставки и квитанции Telegram.
4. **Доставка.** Один бот обслуживает получателей и администратора, отправляет текст и фото в одно сообщение, уважает паузу, `RetryAfter` и отдельные отказы чатов.
5. **Управление.** ROADSignal Control показывает состояние источника, свежесть слоёв, окон мониторинга, очередь, статистику и историю LIVE.

## Демонстрация

> Изображения ниже — **синтетические макеты интерфейса** с вымышленными данными. Они нужны для безопасной презентации и не являются скриншотами реального чата, панели или карты. Реальные кадры публикуются только после цензуры и проверки прав. Каталог и правила: [docs/screenshots/README.md](docs/screenshots/README.md).

<table>
  <tr>
    <td width="33%"><img src="docs/screenshots/demo-telegram-alert.svg" alt="Синтетический макет Telegram-уведомления о новом ДТП"></td>
    <td width="33%"><img src="docs/screenshots/demo-telegram-removal.svg" alt="Синтетический макет обновления при снятии отметки"></td>
    <td width="33%"><img src="docs/screenshots/demo-admin-control.svg" alt="Синтетический макет панели администратора ROADSignal Control"></td>
  </tr>
  <tr>
    <td align="center"><sub>Новое событие: текст, место, кнопка карты и время этапов</sub></td>
    <td align="center"><sub>Снятие: исходная карточка обновлена без дубля</sub></td>
    <td align="center"><sub>Операционный обзор: источник, очередь, окна и события</sub></td>
  </tr>
</table>

<img src="docs/screenshots/demo-live-map.svg" alt="Синтетический макет LIVE-карты и карточки источника" width="100%">

**Сценарий презентации на 3–5 минут:** [docs/DEMO.md](docs/DEMO.md). Он показывает, что рассказать, в каком порядке и какие утверждения нельзя делать без новых измерений.

## Что уже подтверждено

| Результат | Факт | Материалы |
|---|---|---|
| Сквозной LIVE-пилот | Подтверждена цепочка от реальной отметки до Telegram-сообщения с ориентиром, приблизительной точкой и фото. Повторное чтение того же ID не создало новую отправку. | [PROJECT_STATE](docs/PROJECT_STATE.md) · [POC-007](docs/TASKS.md#poc-007) |
| Обновление при снятии | После нескольких полных свежих наблюдений исходное сообщение было отредактировано; в SQLite осталась одна отправка. | [PROJECT_STATE](docs/PROJECT_STATE.md) · [POC-004](docs/TASKS.md#poc-004) |
| Городской мониторинг | Краснодар обслуживается несколькими видами и зумами; есть диагностика окон, полноты кадров и очередей. | [дневной LIVE-отчёт](docs/LIVE_2026-12-14.md) · [ночной отчёт](docs/NIGHT_2026-12-14.md) |
| Восстановление | После неполной загрузки запада и востока монитор самостоятельно восстановил оба окна и получил полные кадры. | [PROJECT_STATE](docs/PROJECT_STATE.md) |
| Воспроизводимость | Оффлайн-проверки покрывают Telegram-сценарии, жизненный цикл события, восстановление карты, перенос Windows и профили городов. | [план проверок](docs/TEST_PLAN.md) · [CI](.github/workflows/check.yml) |

### Важная честная метрика

Цель — **30 секунд от времени в карточке до первого сообщения Telegram**. До вечерних изменений 14 декабря она не была достигнута ни в одной из 118 измеримых публикаций. Проект поэтому следует представлять как **production-oriented live pilot**, а не как завершённый production-ready сервис. Подробности: [дневной отчёт](docs/LIVE_2026-12-14.md#итоги-дня) и [анализ задержки](docs/LIVE_LATENCY_2026-12-11_12.md).

## Как устроен конвейер

```mermaid
flowchart LR
    Y["Яндекс Карты"] --> B["Playwright + Chrome"]
    B --> V["OpenCV / DOM / векторные сигналы"]
    V --> N["Нормализация, геофильтр, свежесть"]
    N --> S[("SQLite: события, задания, квитанции")]
    S --> Q["Очередь доставки"]
    Q --> T["Telegram Bot API"]
    T --> U["Получатель"]
    A["Администратор"] --> T
    T --> C["ROADSignal Control"]
    C --> B
    C --> Q
```

- **Новизна по ID.** Повтор `trfev` после перезапуска не создаёт новую обычную отправку.
- **Уточнение в том же сообщении.** Ранняя карточка может получить более точный ориентир и фото без дубля.
- **Снятие отметки.** Переход в `REMOVED` требует последовательных полных свежих наблюдений; сбой слоя не считается доказательством исчезновения.
- **Изоляция ошибок.** Отказ одного чата не останавливает доставку другим получателям и сбор карты.
- **Эксплуатационные паузы.** CAPTCHA, HTTP 429 и явные ограничения источника останавливают запросы парсера до разрешённого восстановления.

## Быстрый старт

### 1. Установка

Требуется Python 3.12. На Windows из корня проекта:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

На Linux/macOS:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

Заполните `.env` своими значениями. Файл исключён из Git:

```dotenv
TELEGRAM_BOT_TOKEN=
TELEGRAM_ADMIN_ID=
TELEGRAM_DB_PATH=telegram-demo.db
TELEGRAM_LIVE_BOUNDS=
```

### 2. Локальная проверка без публикации секретов

```powershell
.\.venv\Scripts\python.exe -m compileall traffic_bot traffic_parser deploy experiments
.\.venv\Scripts\python.exe -m unittest traffic_bot.test_alerts traffic_parser.test_city_profile
.\.venv\Scripts\python.exe -m traffic_bot --check-config
```

### 3. Запуск Telegram-бота

```powershell
.\.venv\Scripts\python.exe -m traffic_bot
```

Первичное получение `TELEGRAM_ADMIN_ID`, подключение получателей, панель администратора и диагностика описаны в [OPERATIONS.md](OPERATIONS.md#локальный-запуск-telegram-бота). LIVE-запуск требует действующего доступа к карте, профиля `captures/yandex-live.toml`, зоны мониторинга и соблюдения правил остановки при CAPTCHA или HTTP 429. Полный порядок: [OPERATIONS.md](OPERATIONS.md).

## Карта репозитория

| Путь | Назначение |
|---|---|
| `traffic_bot/` | Telegram-бот, роли, панель администратора, очередь и доставка уведомлений |
| `traffic_parser/` | Браузерный адаптер, обнаружение отметок, чтение карточек, географические профили |
| `deploy/` | VPS-сборка, systemd, перенос Windows-состояния и сопровождающие проверки |
| `docs/` | Продуктовое видение, требования, исследование, LIVE-отчёты, состояние и план проверок |
| `docs/screenshots/` | Безопасные синтетические макеты и место для будущих реальных цензурированных кадров |
| `assets/` | Бренд-графика, контуры и дорожные данные с указанием источников |
| `experiments/` | Исследовательские стенды и ручные протоколы, не являющиеся production API |
| `.github/` | CI, Dependabot, шаблоны Issues и Pull Request |

## Документация

| Тема | Документ |
|---|---|
| Продукт и границы MVP | [PRODUCT_VISION.md](docs/PRODUCT_VISION.md) · [SCOPE.md](docs/SCOPE.md) |
| Архитектура и отказы | [ARCHITECTURE.md](docs/ARCHITECTURE.md) · [RISKS.md](docs/RISKS.md) |
| Требования и приёмка | [REQUIREMENTS.md](docs/REQUIREMENTS.md) · [TEST_PLAN.md](docs/TEST_PLAN.md) |
| Текущее состояние | [PROJECT_STATE.md](docs/PROJECT_STATE.md) · [TASKS.md](docs/TASKS.md) |
| Эксплуатация | [OPERATIONS.md](OPERATIONS.md) · [deploy/VPS.md](deploy/VPS.md) |
| Telegram-оформление | [TELEGRAM_SETUP.md](docs/TELEGRAM_SETUP.md) |
| Презентация | [DEMO.md](docs/DEMO.md) · [PUBLISHING.md](docs/PUBLISHING.md) |
| Публикация и безопасность | [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) |

## Честные ограничения

- Проект не заявляет полный охват всех ДТП: полнота должна проверяться независимыми наблюдениями за тот же интервал.
- Целевые 30 секунд остаются незакрытым инженерным критерием.
- Источник зависит от поведения публичной карты; CAPTCHA, HTTP 429 и изменения интерфейса могут приостанавливать сбор.
- Сведения из карточки могут быть неполными: система обязана честно помечать приблизительное место и неизвестные поля.
- Синтетические макеты в README не подтверждают работоспособность сами по себе; доказательства находятся в LIVE-отчётах и журналах.
- Реальные скриншоты переписки и карты требуют цензуры персональных данных и проверки прав на публикацию.

## English summary

ROADSignal is a Python 3.12 live pilot for detecting road-accident markers on Yandex Maps and delivering structured Telegram alerts. It combines Playwright-driven browser automation, OpenCV/DOM/vector-signal detection, SQLite-backed event lifecycle tracking, photo enrichment, delivery receipts, pause/retry handling and an administrative Telegram control panel. The project already demonstrates an end-to-end LIVE path and update-on-removal behavior, but it is **not yet production-ready**: the 30-second target and independently measured completeness remain open. The interface images in this README are clearly labeled synthetic mockups rather than real chat or map screenshots.

## Участие, безопасность и лицензия

- Правила разработки и проверки: [CONTRIBUTING.md](CONTRIBUTING.md)
- Приватное сообщение об уязвимости: [SECURITY.md](SECURITY.md)
- Лицензия: [Apache License 2.0](LICENSE); уведомления: [NOTICE](NOTICE)
- Атрибуция географических данных: [assets/krasnodar/SOURCES.md](assets/krasnodar/SOURCES.md), [assets/novorossiysk/SOURCES.md](assets/novorossiysk/SOURCES.md)

---

<div align="center">
<sub>ROADSignal — инженерная витрина живого пилота: измеримые результаты, явные границы и безопасная демонстрация.</sub>
</div>
