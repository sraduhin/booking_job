# booking_job
Пет фо фан

## Запуск (Docker Compose)

```bash
cp .env.example .env
docker compose up --build
```

API: http://localhost:8000/docs  
Postgres снаружи: `localhost:25432`  
Redis снаружи: `localhost:26379`

При старте `api` сам прогоняет миграции и при необходимости сиды.  
`worker` (`python -m app.worker`) стартует после того, как API отвечает, и помечает просроченные брони.

Полный сброс данных:

```bash
docker compose down && rm -rf ../.db_data/bookings/postgres && docker compose up --build
```

## Debug (pydevd_pycharm)

1. В PyCharm: **Run → Edit Configurations → + → Python Debug Server**
   - IDE host name: `localhost`
   - Port: `5678` (как `DEBUG_PORT`)
2. Path mappings: контейнер `/app` → локальный корень репозитория
3. Версия пакета `pydevd-pycharm` должна совпадать с версией PyCharm (`Help → About`)
4. Запусти Debug Server в IDE, затем:

```bash
DEBUG=true docker compose up api
```

При `DEBUG=true` приложение при старте подключается к IDE через `DEBUG_HOST` (`host.docker.internal` из контейнера).

Заголовки: `X-User-Id`, для создания брони ещё `Idempotency-Key` (INT).

Авторизацию осознанно не делаю. Была пробная попытка перейти на JWT Bearer, но много что за этим тянется:
 - ручной seed сломал sequence. Плюс менее наглядный механизм самого seed.
 - задача совсем не про auth

## Redis-кэш availability

`GET /events/{id}/availability` кэширует число свободных мест в Redis (TTL по умолчанию 10 с).

Гарантии свежести:
- TTL записи — сколько секунд значение живет в Redis после **SET**, может быть меньше. TTL стартует в момент записи. GET может прочитать БД, задержаться, а затем записать уже устаревшее число со свежим TTL 10 с; например, бронь успела истечь без отдельной инвалидации. Поэтому возраст данных в ответе может быть больше 10 секунд, хотя в Redis ключ проживёт не дольше TTL.
- после `POST /bookings`, `POST /bookings/{id}/cancel` и прохода `worker` кэш инвалидируется сразу после коммита в PostgreSQL (инкремент generation + удаление значения).
- GET может отдать устаревшее значение, однако создание брони **всегда** считает занятость в PostgreSQL внутри транзакции с `FOR UPDATE` по мероприятию - устаревший кэш не даёт забронировать лишнее.
- Если Redis недоступен или ошибка при get/set/invalidate - читаем/пишем БД как обычно; операции с бронями не падают.

Защита от записи «поверх» инвалидации через generation:
- перед чтением БД GET снимает текущий generation; `set_cached_availability` пишет только если generation не сменился.
- проверка generation и сам SET не атомарны: между ними может пройти инвалидация, и устаревшее значение всё же физически попадёт в Redis (с уже старым generation в payload).
- от выдачи такой записи защищает повторная сверка generation в `get_cached_availability`: при несовпадении с актуальным generation ключ считается miss, клиент читает БД заново.

## Фоновый процесс

Срок — это `created_at` в PostgreSQL плюс `BOOKING_TTL_MINUTES`.
`worker` раз в `EXPIRY_INTERVAL_SECONDS` (по умолчанию 30 с) батчами ставит `expired = true`. Подтвержденные и отмененные строки воркер не трогает.
Пачка работает с `FOR UPDATE SKIP LOCKED`: строка, которую в этот момент держит confirm или cancel, пропускается до следующего прохода.

## Тесты

Нужны Postgres и Redis из compose (`localhost:25432`, `localhost:26379`). Тесты сами создают БД `booking_test`, накатывают миграции и используют Redis DB `15`.

```bash
docker compose up -d db redis
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```
