# Участие в разработке ROADSignal

Спасибо за интерес к проекту. Основная документация ведётся на русском. Перед изменением прочитайте [AGENTS.md](AGENTS.md), [docs/PROJECT_STATE.md](docs/PROJECT_STATE.md) и карточку задачи в [docs/TASKS.md](docs/TASKS.md).

## Подготовка среды

Требуется Python 3.12. Для браузерных проверок нужен установленный Google Chrome или Chromium из Playwright.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

На Linux/macOS используйте соответствующий интерпретатор `python3.12` и путь `.venv/bin/python`.

## Локальная проверка

Быстрая проверка синтаксиса и критичных ошибок:

```bash
python -m compileall -q traffic_bot traffic_parser experiments/traffic_canvas deploy
python -m ruff check --select E9,F63,F7,F82 traffic_bot traffic_parser experiments/traffic_canvas deploy
```

Основной оффлайн-пакет CI без внешних источников:

```bash
python -m unittest \
  traffic_bot.test_watchdog \
  traffic_bot.test_map_recovery \
  traffic_bot.test_alerts \
  traffic_bot.test_fast_delivery \
  traffic_bot.test_view_report \
  traffic_bot.test_managed_runtime \
  deploy.test_windows_transfer \
  traffic_parser.test_detail_photo \
  traffic_parser.test_city_profile \
  traffic_parser.test_initial_coverage \
  traffic_parser.test_six_profiles \
  traffic_parser.test_window_schedule \
  traffic_parser.test_tile_timing \
  traffic_parser.test_sector_refine \
  traffic_bot.test_bot.TelegramBotTests.test_auto_map_recovery_has_no_manual_restart_even_on_old_buttons \
  traffic_bot.test_bot.TelegramBotTests.test_manual_map_recovery_requires_owner_confirmation_for_current_pause \
  traffic_bot.test_bot.TelegramBotTests.test_map_resume_reserves_one_worker_and_keeps_restriction \
  traffic_bot.test_bot.TelegramBotTests.test_map_pause_read_error_keeps_stop_watcher_and_does_not_restart_map \
  traffic_bot.test_bot.TelegramBotTests.test_admin_start_status_and_callback \
  traffic_bot.test_bot.NotificationTests.test_first_managed_city_launch_accepts_missing_database_for_check_config
```

Если изменяете запуск, дополнительно выполните проверку конфигурации по образцу из [.github/workflows/check.yml](.github/workflows/check.yml). LIVE-проверки на реальной карте проводятся только при штатном доступе и отдельно помечаются в описании изменения.

## Правила изменений

- Сначала воспроизведите проблему или добавьте падающий оффлайн-тест, затем исправляйте причину.
- Переиспользуйте существующие компоненты и стиль кода. Не добавляйте зависимости без необходимости.
- Не включайте в коммит `.env`, токены, SQLite, session-файлы, реальную переписку, HAR, логи с секретами и локальные артефакты.
- Не обходите CAPTCHA, HTTP 429, `Retry-After` и другие ограничения источника. Корректное поведение — остановить запросы и показать состояние оператору.
- Сохраняйте совместимость существующих баз SQLite или описывайте миграцию и откат.
- Для пользовательских текстов Telegram сохраняйте честную степень точности места и времени.
- Обновляйте документ, который отвечает за изменившийся факт: операционные инструкции в [OPERATIONS.md](OPERATIONS.md), статусы в [docs/TASKS.md](docs/TASKS.md), режим работы в [docs/PROJECT_STATE.md](docs/PROJECT_STATE.md).

## Pull request

В описании укажите:

1. краткий список изменений и причину;
2. какие проверки выполнены локально и какие — на LIVE;
3. границы доказательства и оставшиеся риски;
4. влияние на секреты, базы, миграции, частоту обращений к источнику и формат уведомлений.

Перед отправкой убедитесь, что CI зелёный, diff не содержит чужих незакоммиченных изменений, а сообщения коммитов не раскрывают чувствительные сведения.
