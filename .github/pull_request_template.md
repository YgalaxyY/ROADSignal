## Summary

-
-

## Test plan

- [ ] `python -m compileall -q traffic_bot traffic_parser experiments/traffic_canvas deploy`
- [ ] Оффлайн-unittest из `CONTRIBUTING.md` или релевантный поднабор
- [ ] Проверка конфигурации без сети, если затронут запуск
- [ ] LIVE-проверка выполнена отдельно и её границы указаны ниже

## Safety checklist

- [ ] В diff нет токенов, SQLite, session-файлов, реальной переписки и логов с секретами
- [ ] Изменение не обходит CAPTCHA, HTTP 429, Retry-After или условия источника
- [ ] Миграции базы и порядок отката описаны, если затронуто хранение
- [ ] Обновлены `OPERATIONS.md`, `docs/TASKS.md` или другой ответственный документ

## Evidence boundaries

Укажите, что именно доказано локально, что проверено на действующей карте, а что остаётся открытым.
