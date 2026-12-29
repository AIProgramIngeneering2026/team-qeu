# Qeu — сервис выполнения заданий

Учебный проект команды **qeu** по курсу «ИИ Программная инженерия 2026».

Сервис принимает задания (Job) через HTTP, выполняет их в фоне и сохраняет результат или ошибку.
Для завершённого задания `http.get` оператор может запросить рекомендацию и принять или отклонить её.
Решение хранится отдельно от задания.

[Быстрый запуск](#быстрый-запуск) · [Практики](#практики) · [Тесты](#тесты) · [Настройки](#настройки) · [OpenAPI](docs/api/openapi.yaml)

## Быстрый запуск

Понадобится Docker с Compose. В чистом клоне выполните из корня репозитория одну команду.
Для демонстрации не нужны файл `.env`, локальный Python и токены.

```sh
docker compose up --build -d
```

Compose запускает PostgreSQL 16, дожидается готовности базы, применяет миграции и запускает API.
Проверьте состояние контейнеров и сервиса.

```sh
docker compose ps
curl -i http://127.0.0.1:8000/live
curl -i http://127.0.0.1:8000/ready
```

В Windows PowerShell 5.1 используйте `curl.exe` вместо `curl`.
Дождитесь ответа `200 {"status":"ready"}` и откройте [Swagger UI](http://127.0.0.1:8000/docs).

### Демонстрация P8 с MockAgent

```sh
docker compose exec -T app python -m unittest tests.test_p8.DiagnosticDemo -v
```

Демонстрация использует FastAPI TestClient, локальный HTTP-сервис и временную SQLite.
Первый ответ содержит лишнее поле `decision`. Сервис отклоняет его и записывает `analysis_failed` с причиной `UNEXPECTED_FIELD`.
Затем в журнале появляются успешный анализ `analysis_completed` и решение оператора `decision_confirmed`.
У анализа и решения совпадают `job_id` и `proposal_id`, а `correlation_id` различаются.
В конце ожидается `OK`. Для проверки PostgreSQL запустите [полный набор тестов](#тесты).

### Остановка

```sh
docker compose down
```

Данные PostgreSQL сохраняются в томе `pgdata`. Ключ `-v` удаляет том вместе с данными.

## Практики

### Практика 3. Доменное ядро

[Модель Job](task_service/job.py) описывает состояние задания. Реестр и диспетчер выбирают обработчик операции.
Ядро работает независимо от HTTP. В модульных тестах используется `InMemoryJobRepository`.

[Архитектура](docs/architecture.md) · [Контракт инструментов](docs/tool-contract.md)

### Практика 4. HTTP API и SQLite

В Swagger UI отправьте `POST /jobs` с заголовком `Idempotency-Key: demo-1` и телом запроса

```json
{"operation":"calculator.add","params":{"a":15,"b":25}}
```

Сервис вернёт `202` и идентификатор задания. Подставьте его в `GET /jobs/{id}`.
После завершения ожидаются статус `done` и результат `{"value":40}`.
Повтор запроса с тем же ключом и телом вернёт `200` и прежнее задание.
Изменение тела при том же ключе приведёт к `409 IDEMPOTENCY_KEY_REUSED`.

Доступны `calculator.add`, `calculator.subtract`, `calculator.multiply`, `calculator.divide`,
`text.uppercase`, `text.lowercase` и внешняя операция `http.get` из практики 6.

#### Локальный запуск без Docker

В отдельном окружении Python 3.13 без переменной `QEU_DATABASE_URL` выполните

```sh
python -m pip install -r requirements.txt
python -m task_service.migrations --db jobs.sqlite3
python -m uvicorn task_service.api:app --host 127.0.0.1 --port 8000 --no-access-log
```

Команда миграции применяет недостающие версии [001 и 002](migrations/).
При изменении `QEU_DB` передайте тот же путь в `--db`. Освободите порт 8000 перед запуском.

### Практика 5. Тестирование и CI

[GitHub Actions](.github/workflows/ci.yml) запускает проверку `tests` для pull request и при отправке изменений в `main`.
Порог общего покрытия с учётом ветвлений составляет 90%. Для защиты `main` проверка `tests` должна быть обязательной.

[Стратегия тестирования](docs/testing.md) · [Команды проверки](#тесты)

### Практика 6. Внешний HTTP-сервис

Для `http.get` клиент передаёт относительный путь. Базовый адрес задаётся в `QEU_PROVIDER_URL`.

```json
{"operation":"http.get","params":{"resource":"items/42"}}
```

Провайдер должен вернуть HTTP 200 и объект JSON с непустой строкой `value`, например `{"value":"ready"}`.
При нарушении контракта, окончательной ошибке связи или исчерпании времени задание получает статус `failed` и код ошибки.
Тесты запускают локальный HTTP-сервис на свободном порту.

[Контракт и повторы](docs/tool-contract.md) · [Регрессионные проверки](docs/p6-regression.md)

### Практика 7. PostgreSQL и диагностика

| Проверка | База доступна и схема готова | База недоступна |
| --- | --- | --- |
| `GET /live` | `200 alive` | `200 alive` |
| `GET /ready` | `200 ready` | `503 not_ready` |

При каждой проверке готовности сервис открывает новое соединение и проверяет обязательные таблицы.
После восстановления БД перезапуск API не требуется.

Каждый запрос получает свой `X-Correlation-ID`. Фоновая обработка сохраняет идентификатор запроса создания.
Запрос состояния связывается с ним по `job_id`. В JSON-события не включаются документы, параметры запросов,
заголовки, ключи идемпотентности и URL. Стандартный журнал доступа Uvicorn отключён.

[События](docs/p7-events.md) · [Перенос SQLite → PostgreSQL](docs/p7-storage.md) · [Разбор отказа](docs/p7-diagnostics.md)

### Практика 8. Рекомендации агента и решения оператора

Анализ доступен для `http.get` в состоянии `done` или `failed`.
Внутренний `MockAgent` работает без внешней языковой модели. Сервис проверяет ответ агента перед сохранением.

| Действие | Запрос | Результат |
| --- | --- | --- |
| Запросить анализ | `POST /jobs/{job_id}/analysis` без тела | Новое предложение в статусе `pending` или уже сохранённое предложение |
| Прочитать предложение | `GET /jobs/{job_id}/proposal` | Рекомендация и текущее решение |
| Зафиксировать решение | `POST /proposals/{proposal_id}/decision` | Статус `accepted` или `rejected` и время решения в UTC |

Пример решения оператора

```json
{"choice":"accept","comment":"Сверю данные с журналом провайдера перед повторным запросом."}
```

Допустимы `accept` и `reject`. Комментарий обязателен и должен содержать от 1 до 500 символов, включая хотя бы один непробельный.
Точный повтор сохраняет время первого решения. Попытка изменить выбор или комментарий возвращает `409 DECISION_CONFLICT`.
Принятие рекомендации оставляет исходную Job без изменений и не повторяет HTTP-запрос к провайдеру.

[План изменений](docs/p8-plan.md) · [Контракт, журнал и обновление P7 → P8](docs/p8.md) · [Тесты P8](tests/test_p8.py)

## Тесты

Для полной проверки запустите контейнеры из раздела «Быстрый запуск» и дождитесь готовности API.

```sh
docker compose exec -T app sh -c 'export QEU_TEST_POSTGRES_DSN=$QEU_DATABASE_URL && python -m coverage run -m unittest discover -s tests -v'
docker compose exec -T app python -m coverage report --precision=2
docker compose exec -T app python -m task_service.export_openapi --check
```

Интеграционные тесты PostgreSQL используют отдельные временные схемы.
Без `QEU_TEST_POSTGRES_DSN` эти тесты пропускаются. Для локальных проверок без PostgreSQL выполните

```sh
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

Отдельные проверки запускаются по имени модуля.

```sh
python -m unittest tests.test_p6 -v
python -m unittest tests.test_p7_events -v
python -m unittest tests.test_p8 -v
```

После изменения API обновите [контракт OpenAPI](docs/api/openapi.yaml) из кода FastAPI и проверьте его.

```sh
python -m task_service.export_openapi
python -m task_service.export_openapi --check
```

## Настройки

Для Compose можно создать локальный `.env` по [примеру](.env.example). Демонстрационные значения рассчитаны на локальный запуск.
Не добавляйте в Git секреты и базы с пользовательскими данными.

| Переменная | Назначение |
| --- | --- |
| `QEU_PORT` | Порт API на хосте, по умолчанию `8000` |
| `QEU_PROVIDER_URL` | Адрес провайдера, по умолчанию `http://127.0.0.1:8081`. В контейнере этот адрес указывает на сам контейнер |
| `QEU_POSTGRES_PASSWORD` | Пароль PostgreSQL для Compose из символов, безопасных для URL |
| `QEU_DATABASE_URL` | Строка подключения к PostgreSQL. Compose задаёт её внутри контейнера приложения |
| `QEU_DB` | Путь к SQLite при локальном запуске, по умолчанию `jobs.sqlite3` |
| `QEU_TEST_POSTGRES_DSN` | Подключение для интеграционных тестов PostgreSQL |

Compose публикует API только на `127.0.0.1`. Порт БД остаётся внутри сети Compose.
Задания выполняются в фоновом режиме в процессе API. Для промышленного запуска нужны долговечная очередь, аутентификация и разграничение доступа.
