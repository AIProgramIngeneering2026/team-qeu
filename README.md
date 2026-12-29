# Qeu — Сервис выполнения заданий

Команда `Qeu`, проект курса «ИИ Программная инженерия 2026».

## Практика 4: HTTP API + SQLite

Проверено на Python 3.11+. Запуск из **корня** репозитория.

```bash
python -m pip install -r requirements.txt
python -m task_service.migrations --db jobs.sqlite3
python -m uvicorn task_service.api:app --host 127.0.0.1 --port 8000 --no-access-log
```

Сервер: http://127.0.0.1:8000/docs (Swagger UI). Таблицы создаются исключительно версионированными SQL-миграциями (`migrations/001_initial.sql`), а не при старте API. По умолчанию путь БД — `jobs.sqlite3`; его можно заменить переменной среды `QEU_DB`. Не добавляйте SQLite-файл с реальными данными в Git.

### Пример API

`POST /jobs`, заголовок `Idempotency-Key: demo-1`, JSON:

```json
{"operation":"calculator.add","params":{"a":15,"b":25}}
```

Новая задача: `202`. После обработки `GET /jobs/{id}` возвращает `status: done`, `result: {"value":40}`. Повтор с тем же ключом и запросом возвращает `200` и прежний Job; тот же ключ с другим JSON возвращает `409` (`IDEMPOTENCY_KEY_REUSED`). Поддерживаются `calculator.add`, `calculator.subtract`, `calculator.multiply`, `calculator.divide`, `text.uppercase` и `text.lowercase`.

### Тесты (одна команда)

```bash
python -m unittest discover -s tests -v
```

Тесты включают P3, API, ошибки 400/404/409, повторную отправку ключа, сохранение после перезапуска, атомарное обновление результата и применение миграций к пустой базе.

### Машиночитаемый контракт

`docs/api/openapi.yaml` генерируется непосредственно из обработчиков FastAPI, чтобы код и контракт не расходились:

```bash
python -m task_service.export_openapi
python -m task_service.export_openapi --check
```

Прототип запускает задачи после HTTP-ответа как фоновую задачу процесса. Это учебная реализация: для производственного окружения требуется отдельная долговечная очередь и аутентификация/разделение владельцев Jobs.

## Практика 3: доменное ядро

`task_service/job.py`, `registry.py`, `dispatcher.py`, `service.py`, `tools.py`, `repository.py` — независимое от HTTP доменное ядро. `InMemoryJobRepository` сохранён для модульных тестов P3. `SQLiteJobRepository` реализует постоянное хранение P4.

## Практика 5: тестирование и CI

Стратегия: [docs/testing.md](docs/testing.md). Для воспроизводимого тестового окружения (Python 3.13):

```bash
python -m pip install -r requirements-dev.txt
python -m coverage erase
python -m coverage run -m unittest discover -s tests -v
python -m coverage report
python -m task_service.export_openapi --check
```

Порог покрытия строк и ветвей — 90% (`.coveragerc`). GitHub Actions запускает те же проверки при каждом Pull Request и при push в `main`. В правилах защиты `main` проверка `tests` должна быть обязательной для слияния.

## Практика 6: внешняя интеграция

Операция `http.get` выполняет безопасный (без побочных эффектов по договорённости с поставщиком) GET к настроенному сервису. Базовый URL задаётся переменной среды `QEU_PROVIDER_URL` (по умолчанию `http://127.0.0.1:8081`). Клиент передаёт только относительный `resource`, например:

```json
{"operation":"http.get","params":{"resource":"items/42"}}
```

Контракт зависимости: HTTP 200, `Content-Type: application/json` (параметр charset допустим), JSON-объект с непустой строкой `value`. При корректном ответе `{"value":"ready"}` Job завершается в `done` с таким же `result`. При нарушении контракта, окончательном сбое связи или исчерпании бюджета — `failed` с кодом ошибки, без результата. См. [контракт и политика повторов](docs/tool-contract.md#6-httptool-и-граница-внешнего-провайдера) и [регрессия P6](docs/p6-regression.md).

После установки `requirements-dev.txt` все проверки P6 запускаются одной командой из корня:

```bash
python -m unittest tests.test_p6 -v
```

Fake HTTP-сервис стартует на свободном локальном порту автоматически; нет внешних запросов и учётных данных. Общая команда тестов P5 выше включает P6; существующая обязательная проверка `tests` в CI остаётся без изменения имени и порога покрытия.

## Практика 7: структурированные события

JSON-события сервиса содержат только диагностические метаданные. Каждый HTTP-запрос получает новый `X-Correlation-ID`; фоновые события сохраняют ID запроса создания, а запрос чтения получает собственный ID и тот же `job_id`. Не записываем параметры, документы, заголовки, ключи идемпотентности и URL. Стандартный access log Uvicorn отключается (`--no-access-log`), так как может содержать пользовательский URL. Подробнее: [события и проверки](docs/p7-events.md).

```bash
python -m unittest tests.test_p7_events -v
```

## Практика 7: PostgreSQL и запуск в Docker

Для учебного запуска из чистого клона требуется Docker с Compose. В корне репозитория:

```bash
docker compose up --build -d
```

Compose запускает PostgreSQL 16, ожидает готовности БД, применяет версионированные миграции и запускает API с отключённым access log. API доступен только на `127.0.0.1:8000`; порт БД не публикуется. Пример конфигурации — `.env.example`; демонстрационные значения предназначены только для локального запуска, реальные секреты не добавляются в Git. Параметры `QEU_POSTGRES_PASSWORD` (URL-safe), `QEU_PORT`, `QEU_PROVIDER_URL` можно задать через локальный `.env`. Внешний провайдер не нужен для операций калькулятора, текста и тестов с fake. По умолчанию локальный SQLite-режим сохраняется; `QEU_DATABASE_URL` выбирает PostgreSQL, а явный путь БД при создании приложения имеет приоритет.

```bash
docker compose ps
curl -i http://127.0.0.1:8000/live
curl -i http://127.0.0.1:8000/ready
docker compose exec -T app sh -c 'QEU_TEST_POSTGRES_DSN="$QEU_DATABASE_URL" python -m coverage run -m unittest discover -s tests -v'
docker compose exec -T app python -m coverage report
docker compose exec -T app python -m task_service.export_openapi --check
docker compose down
```

`/live` возвращает 200 независимо от БД; `/ready` возвращает 200, когда обязательные таблицы доступны, и 503 при ошибке соединения или схемы. Каждый readiness-пробник открывает новое соединение. Остановка Compose сохраняет данные в volume. Не используйте `down -v` для реальных данных.

Порядок проверки отключения БД и переноса демонстрационной записи: [docs/p7-storage.md](docs/p7-storage.md). PostgreSQL-интеграционные тесты запускаются при заданном `QEU_TEST_POSTGRES_DSN` и используют отдельные временные схемы; без этой переменной они пропускаются. Полная проверка покрытия выполняется с PostgreSQL, а не с пропущенными тестами.

## Практика 8. Совет по завершённой Job

В чистом клоне из корня проекта выполните команды ниже. После запуска дождитесь HTTP 200 от `/ready`.
Демонстрация использует TestClient, локальный HTTP fake и временную SQLite. Полный прогон дополнительно проверяет PostgreSQL в изолированных схемах.

```bash
docker compose up --build -d
curl -i http://127.0.0.1:8000/ready
docker compose exec -T app python -m unittest tests.test_p8.DiagnosticDemo -v
docker compose exec -T app sh -c 'export QEU_TEST_POSTGRES_DSN=$QEU_DATABASE_URL && python -m coverage run -m unittest discover -s tests -v'
docker compose exec -T app python -m coverage report --precision=2
docker compose exec -T app python -m task_service.export_openapi --check
docker compose down
```

[План](docs/p8-plan.md) · [Контракт, журнал и проверка обновления P7 → P8](docs/p8.md).
При запуске вне Compose примените миграции 001 и 002 штатной командой для своей БД.
