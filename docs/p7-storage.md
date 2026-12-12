# Практика 7: состояние, хранение и запуск (7.3–7.5)

## Проверка с настоящей СУБД

Из корня репозитория (PowerShell; `curl.exe` — настоящий curl, не псевдоним Invoke-WebRequest):

```powershell
docker compose up --build -d
docker compose ps
$appId = docker compose ps -q app
docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' $appId
curl.exe -i http://127.0.0.1:8000/live
curl.exe -i http://127.0.0.1:8000/ready
docker compose stop db
curl.exe -i http://127.0.0.1:8000/ready
curl.exe -i http://127.0.0.1:8000/live
docker compose start db
docker compose exec -T db pg_isready -U qeu -d qeu
curl.exe -i http://127.0.0.1:8000/ready
curl.exe -i http://127.0.0.1:8000/live
docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' (docker compose ps -q app)
```

Если API или БД ещё запускаются, повторить соответствующую проверку после готовности. Ожидается: до остановки 200/200, при остановленной БД readiness 503 и liveness 200, после восстановления снова 200/200. ID, StartedAt и RestartCount приложения должны остаться прежними. Это план проверки, а не заранее полученный результат. Фактические ответы фиксируются после запуска на реальной СУБД. Readiness проверяет наличие соединения и доступность обеих обязательных таблиц; не гарантирует завершение каждой Job. При сбое хранения во время выполнения Job отдельная долговечная очередь/восстановление не реализованы в P7.

## Миграции и перенос

SQLite используется в режиме совместимости и как источник демонстрационных данных. PostgreSQL хранит те же поля Jobs и ключи идемпотентности; схема создаётся отдельным модулем `task_service.postgres_migrations`, который применяет SQL-миграции из `migrations/postgresql` и записывает их версии. Операции сохранения выполняются транзакционно. Для конкурентных запросов с одинаковым ключом используется транзакционная advisory lock. При сбое транзакция откатывается. Импорт требует пустой целевой БД и копирует исходные записи с исходными ID и ключами без изменения SQLite. Реальные документы и секреты для этой демонстрации не нужны.

В свежем демонстрационном запуске (без созданных Job в целевой БД):

```powershell
$jobId = .\.venv\Scripts\python.exe -m scripts.p7_seed_sqlite --db p7-demo.sqlite3
$jobId
docker compose cp p7-demo.sqlite3 app:/tmp/p7-demo.sqlite3
docker compose exec -T app python -m task_service.transfer_sqlite --source /tmp/p7-demo.sqlite3
curl.exe -i "http://127.0.0.1:8000/jobs/$jobId"
docker compose exec -T db psql -U qeu -d qeu -c "SELECT version FROM schema_migrations;"
```

Ожидается `Transferred jobs=1, idempotency_keys=1` и HTTP 200 с тем же ID, `status=done` и `result={"value":40}`. Не удалять существующие данные для прохождения проверки; если целевая база не пуста, использовать отдельный Compose-проект с новым volume. Скрипт не перезаписывает существующий исходный файл; для повтора можно указать новое имя и скорректировать команду копирования.

## Проверки и остановка

```powershell
docker compose exec -T app sh -c 'QEU_TEST_POSTGRES_DSN="$QEU_DATABASE_URL" python -m coverage run -m unittest discover -s tests -v'
docker compose exec -T app python -m coverage report
docker compose exec -T app python -m task_service.export_openapi --check
docker compose down
```

Тесты PostgreSQL проверяют повторное применение миграций, readiness, сохранение успешной и неуспешной Job, идемпотентность, конкурентные запросы и перенос с SQLite. Проверка остановки и восстановления настоящей БД и проверка чистого клона выполняются отдельно. Для чистого клона после слияния в main повторить команды README в отдельном каталоге с отдельным Compose project name (например `docker compose -p qeu-p7-clean up --build -d`, добавляя `-p qeu-p7-clean` ко всем последующим командам); предварительно остановить исходный Compose-проект, чтобы освободить порт. Никаких токенов в конфигурации запуска нет; доступ к приватному репозиторию для самого клонирования остаётся обычным доступом GitHub.
