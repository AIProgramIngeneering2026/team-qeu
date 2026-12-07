# P6 — регрессия проверки содержимого

```gherkin
Функционал: Внешняя операция http.get
  Сценарий: HTTP 200 и JSON без обязательного поля value
    Дано fake-сервис возвращает статус 200 и Content-Type application/json
    И тело ответа {"unexpected":"ready"}
    Когда клиент создаёт Job http.get с resource items/42
    И запрашивает состояние Job
    Тогда Job имеет статус failed и код PROVIDER_BAD_RESPONSE
    И поле result отсутствует
    И fake получил ровно один запрос
```

Один и тот же тест проходит через POST /jobs, фоновый Dispatcher, HTTPTool, HTTPAdapter, реальный локальный HTTP fake, GET /jobs/{id} и проверку сохранённого объекта SQLite.

Команда (из корня):

```bash
python -m unittest tests.test_p6.ExternalIntegrationTests.test_regression_missing_value -v
```

## До исправления (RED)

Локальная версия адаптера уже проверяла статус, заголовок и синтаксис JSON, но не обязательное поле `value`. Вместо итоговой проверки содержимого использовалась строка:

```python
return ToolResult.success(data.get('value') if isinstance(data, dict) else data)
```

Фактический вывод прогона (сокращён traceback, Python 3.13.5, среда проверки ИИ):

```text
test_regression_missing_value (tests.test_p6.ExternalIntegrationTests.test_regression_missing_value) ... FAIL
AssertionError: 'failed' != 'done'
- failed
+ done
Ran 1 test in 0.060s
FAILED (failures=1)
```

Код завершения: 1. Ошибка: Job ошибочно получает статус `done`.

## После исправления (GREEN)

В `HTTPAdapter._decode` добавлена проверка, что JSON — объект, а `value` — непустая строка:

```python
if not isinstance(data, dict) or not isinstance(data.get('value'), str) or not data['value']:
    return ToolResult.failure('PROVIDER_BAD_RESPONSE', 'Expected a non-empty string value')
return ToolResult.success(data['value'])
```

Фактический вывод того же теста:

```text
test_regression_missing_value (tests.test_p6.ExternalIntegrationTests.test_regression_missing_value) ... ok

----------------------------------------------------------------------
Ran 1 test in 0.066s

OK
```

Код завершения: 0. Job сохраняется в `failed`, `error.code = PROVIDER_BAD_RESPONSE`, результат отсутствует; повторного вызова нет.

Версия RED проверялась локально и не включена в итоговый код. Для воспроизведения RED можно во временной копии заменить заключительные три строки `_decode` на одну строку из раздела RED, запустить указанный тест, затем восстановить исходник. Не отправлять дефектную версию в main.
