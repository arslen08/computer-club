# Основные SQL-сценарии

Схема и серверные функции создаются миграциями Alembic. API вызывает функции PostgreSQL через SQLAlchemy Core с параметризованными запросами. Критические операции выполняются в транзакциях с проверкой доступа на уровне БД.

## Восемь содержательных запросов

| № | Функция или представление | Назначение и использованные конструкции SQL |
| --- | --- | --- |
| Q1 | `get_available_computers(start_time, end_time, computer_class)` | Доступные активные ПК на полуоткрытом интервале. JOIN конфигураций, NOT EXISTS для открытых ремонтов и пересечений подтверждённых броней. |
| Q2 | `read_client_booking_history(actor_user_id, client_id)` | История клиента. JOIN, LEFT JOIN LATERAL, фильтрация, сортировка по дате начала и идентификатору. `v_booking_details` содержит одну строку на бронирование. |
| Q3 | `v_active_client_bans` | Действующие на момент запроса блокировки. JOIN клиентов и сотрудников, WHERE по началу и окончанию периода, бессрочная блокировка имеет NULL. |
| Q4 | `read_repeated_maintenance(actor_user_id, date_from, date_to, min_incidents)` | ПК с повторными ремонтами. JOIN, GROUP BY, COUNT, MAX, HAVING. |
| Q5 | `rank_clients_by_spending(actor_user_id, date_from, date_to)` | Чистая сумма оплат за вычетом возвратов. CTE, JOIN, SUM с FILTER, GROUP BY, оконная функция RANK. Клиенты с отрицательной суммой также участвуют в рейтинге. |
| Q6 | `read_booking_statistics(actor_user_id, date_from, date_to)` | Число бронирований и номинальная стоимость по историческому классу из версии тарифа, типу и статусу. JOIN, GROUP BY, COUNT, SUM. |
| Q7 | `read_daily_revenue(actor_user_id, date_from, date_to)` | Комплексный отчёт выручки. Серия дат, LEFT JOIN ежедневных агрегатов, CTE, LAG, SUM OVER, расчёт среднего чека и динамики. |
| Q8 | `read_computer_utilization(actor_user_id, date_from, date_to)` | Комплексный отчёт загрузки ПК и классов. CTE, пересечение интервалов с периодом, LEFT JOIN, агрегирование, RANK, JSONB-агрегаты. |

Q4–Q8 используют даты `[date_from, date_to)` в часовом поясе Europe/Moscow. В Q5 и Q7 финансовые операции попадают в период по собственному `created_at`, а в Q6 учитывается `start_time` бронирования. Q8 считает зарезервированные оплаченные часы в статусах confirmed и no_show, обрезая интервалы по границам отчётного периода. В результат входят компьютеры с нулевой загрузкой.

Q7 читает `mv_daily_revenue`, содержащую оплату, возвраты, чистую сумму и число оплат по московским суткам. Средний чек рассчитывается по сумме и количеству оплат. День без операций имеет нулевую выручку, деление на ноль возвращает NULL. Динамика первого дня выбранного периода равна NULL. Обновление `refresh_daily_revenue(actor_user_id)` выполняется конкурентно, а транзакционная advisory-блокировка сериализует обновляющих и позволяет им получить свежий снимок после ожидания предыдущей транзакции. Генератор бронирований использует ту же блокировку.

## Запуск запросов на демонстрационной базе

Выполните команды из корня репозитория после импорта справочных данных и генерации бронирований.

В WSL/Linux:

```bash
docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < docs/sql_reports.sql
```

В Windows PowerShell:

```powershell
docker compose cp docs/sql_reports.sql db:/tmp/sql_reports.sql
$dbUser = docker compose exec -T db printenv POSTGRES_USER
$dbName = docker compose exec -T db printenv POSTGRES_DB
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U $dbUser -d $dbName -f /tmp/sql_reports.sql
```

Скрипт [sql_reports.sql](sql_reports.sql) автоматически находит демонстрационного сотрудника и клиента по имени пользователя. Он последовательно выполняет Q1–Q8, обновляет материализованное финансовое представление перед Q7 и ограничивает объём вывода первых строк длинных списков. Запросы также доступны через REST API.

## Транзакционные функции

| Функция | Результат успешной операции |
| --- | --- |
| `create_booking(actor_user_id, client_id, computer_id, start_time, duration_minutes, payment_method)` | Бронирование и оплата с аудитом. Для немедленного очного посещения сотрудник передаёт NULL в качестве start_time. |
| `cancel_booking(actor_user_id, booking_id)` | Отмена до начала посещения и полный возврат исходным способом оплаты. |
| `cancel_booking_for_club(actor_user_id, booking_id)` | Внутренняя отмена по вине клуба до окончания посещения, вызываемая из серверных операций ремонта и блокировки. |
| `extend_booking(actor_user_id, booking_id, duration_minutes, payment_method)` | Отдельное смежное оплаченное бронирование того же клиента и ПК по действующему тарифу. Исходная запись сохраняется. Доступно сотруднику при текущем подтверждённом посещении. |
| `mark_booking_no_show(actor_user_id, booking_id)` | Изменение статуса на no_show после 15 минут ожидания без возврата. Доступно сотруднику. |
| `register_client(username, password_hash, full_name, email, phone)` | Регистрация аккаунта клиента и профиля в одной транзакции. API хеширует пароль Argon2id перед вызовом. |
| `report_maintenance(actor_user_id, computer_id, description)` | Регистрация открытого ремонта и отмена текущих и будущих подтверждённых бронирований ПК с возвратами. |
| `close_maintenance(actor_user_id, maintenance_id)` | Закрытие ремонта с сохранением его истории. |
| `ban_client(actor_user_id, client_id, reason, banned_until)` | Блокировка клиента и возврат оплаты предстоящих подтверждённых бронирований, начинающихся в период действия блокировки. |
| `lift_client_ban(actor_user_id, ban_id)` | Завершение действующей блокировки с сохранением записи. |
| `replace_tariff_schedule(computer_class, tariffs JSONB)` | Атомарная публикация полной тарифной сетки класса, сохранение прежних версий. |
| `attach_client_account(actor_user_id, client_id, username, password_hash, email)` | Создание аккаунта существующего гостя с сохранением истории посещений. |
| `create_employee(actor_user_id, username, password_hash, full_name, phone, position, hire_date, termination_date)` | Атомарное создание сотрудника и его аккаунта. |
| `delete_client(actor_user_id, client_id)`, `delete_employee(actor_user_id, employee_id)` | Удаление профиля и связанного аккаунта при отсутствии ссылок на данные. |

`read_bookings` принимает идентификатор инициатора и необязательные фильтры по идентификаторам бронирования, клиента и ПК, статусу, типу и границам времени начала. `read_booking_payments(actor_user_id, booking_id)` возвращает финансовые операции в хронологическом порядке. Клиент видит свои бронирования, сотрудник — все.

`find_applicable_tariff(computer_class, duration_minutes)` находит идентификатор действующего тарифа, ставку и итоговую цену. `calculate_booking_price(duration_minutes, price_per_hour)` вычисляет стоимость с округлением до копеек.

Серверные операции бронирования, отмены, продления и неявки возвращают строку bookings. В процессе выполнения они устанавливают автора аудита в локальном параметре транзакции `computer_club.actor_user_id`. Функции `SECURITY DEFINER` используют фиксированный `search_path`, проверяют активную учётную запись и предоставляются роли `club_app` выборочно.

## COMMIT и ROLLBACK

Скрипт [sql_transactions.sql](sql_transactions.sql) создаёт оплаченное бронирование стандартного ПК на 120 минут в будущем. Затем отменяет его в отдельной транзакции и выполняет ROLLBACK. После проверки восстанавливаемого состояния он повторяет отмену с COMMIT.

В WSL/Linux:

```bash
docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < docs/sql_transactions.sql
```

В Windows PowerShell:

```powershell
docker compose cp docs/sql_transactions.sql db:/tmp/sql_transactions.sql
$dbUser = docker compose exec -T db printenv POSTGRES_USER
$dbName = docker compose exec -T db printenv POSTGRES_DB
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U $dbUser -d $dbName -f /tmp/sql_transactions.sql
```

При исходной демонстрационной тарифной сетке ставка стандартного ПК на 120 минут равна 100 руб./час. Ожидаемые изменения строки `v_booking_details` показаны в таблице.

| Момент | Статус | Оплачено | Возвращено | Чистая сумма |
| --- | --- | ---: | ---: | ---: |
| Создание, COMMIT | confirmed | 200 | 0 | 200 |
| Отмена внутри транзакции | cancelled | 200 | 200 | 0 |
| После ROLLBACK | confirmed | 200 | 0 | 200 |
| Повторная отмена, COMMIT | cancelled | 200 | 200 | 0 |

В конечном состоянии сохраняются одна оплата, один возврат и четыре записи аудита, созданные успешными транзакциями. Записи аудита и возврат из отменённой транзакции откатываются вместе с изменением статуса. Скрипт оставляет демонстрационную отменённую бронь в БД. Выполняйте его на демонстрационном наборе.

## Конкурентное бронирование в двух подключениях

Откройте два терминала и в каждом подключитесь к PostgreSQL.

В WSL/Linux:

```bash
docker compose exec db sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

В Windows PowerShell:

```powershell
$dbUser = docker compose exec -T db printenv POSTGRES_USER
$dbName = docker compose exec -T db printenv POSTGRES_DB
docker compose exec db psql -X -U $dbUser -d $dbName
```

Возьмите стандартный активный компьютер PC-0001 из демонстрационного набора. Для чистого демонстрационного набора, сформированного с настройками генератора бронирований по умолчанию, интервал через 12 дней свободен.

В первом подключении найдите первого клиента и компьютер и создайте бронирование без немедленного COMMIT.

```sql
SELECT u.user_id AS actor, c.client_id AS client_id
FROM users u JOIN clients c USING (user_id)
WHERE u.username='demo-client-00001'
\gset
SELECT computer_id AS pc_id FROM computers WHERE inventory_number='PC-0001'
\gset
SELECT clock_timestamp() + INTERVAL '12 days' AS slot_start
\gset
\echo :slot_start
BEGIN;
SELECT booking_id, status, total_price
FROM create_booking(:actor, :client_id, :pc_id, :'slot_start'::TIMESTAMPTZ, 120, 'card');
```

Скопируйте выведенное значение slot_start. Во втором подключении задайте это значение командой psql `\set slot_start 'скопированная метка времени'` и запустите попытку бронирования от второго клиента.

```sql
SELECT u.user_id AS actor, c.client_id AS client_id
FROM users u JOIN clients c USING (user_id)
WHERE u.username='demo-client-00011'
\gset
SELECT computer_id AS pc_id FROM computers WHERE inventory_number='PC-0001'
\gset
BEGIN;
SET LOCAL statement_timeout = '60s';
SELECT booking_id, status, total_price
FROM create_booking(:actor, :client_id, :pc_id, :'slot_start'::TIMESTAMPTZ, 120, 'sbp');
```

Второе подключение ожидает завершения первого. В первом выполните COMMIT, затем во втором ROLLBACK после получения ошибки.

```sql
COMMIT;
```

Во втором подключении PostgreSQL вернёт SQLSTATE 23P01 (конфликт `ex_bookings_computer_period`). API преобразует его в HTTP 409. После ROLLBACK проверьте итог в первом подключении.

```sql
SELECT booking_id, client_id, status, paid_amount, refunded_amount
FROM v_booking_details
WHERE computer_id=:pc_id AND start_time=:'slot_start'::TIMESTAMPTZ;
```

Останется одно подтверждённое бронирование с одной оплатой. На новом свободном интервале можно повторить сценарий, завершив первую транзакцию ROLLBACK. В таком случае второе подключение успешно оформит бронирование и сможет выполнить COMMIT.

При READ COMMITTED независимые предварительные проверки свободного интервала могут увидеть одинаковое состояние и привести к конкурентной попытке записи. Серверная функция последовательно блокирует клиента и компьютер, а ограничение EXCLUDE независимо гарантирует отсутствие пересечений подтверждённых броней. Конфликт обнаруживается PostgreSQL и приводит к откату всей неуспешной операции вместе с её оплатой и аудитом.

## Автоматические проверки и производительность

Команды запуска тестов одинаковы для WSL/Linux и Windows PowerShell.

```text
docker compose run --rm migrate python -m pytest -v tests/test_booking_transactions.py tests/test_booking_lifecycle.py
docker compose run --rm migrate python -m pytest -v tests/test_financial_reports.py tests/test_operational_reports.py
docker compose run --rm migrate python -m pytest -v tests/test_financial_integration.py tests/test_club_operations.py tests/test_booking_data.py
```

В контрольном финансовом наборе оплаты 300, 500 и 200 дают 1 000 руб. общей оплаты, возврат 500 руб. уменьшает накопительную выручку до 500 руб., средний оплаченный чек равен 333,33 руб. Интеграционные тесты дополнительно покрывают первый день с отрицательной выручкой, пустые дни, одинаковые ранги, исключающую границу периода, согласование Q2/Q5/Q6/Q7 на сгенерированном наборе и две конкурирующие транзакции с исходами COMMIT и ROLLBACK.

Для исследования производительности на одинаковых данных и параметрах использованы `EXPLAIN (ANALYZE, BUFFERS)`, повторные измерения и анализ стоимости записи. См. [финансовые отчёты](financial_performance.md) и [доступность компьютеров](availability_performance.md). Скрипты бенчмарков самостоятельно создают и удаляют отдельные временные базы со 100 000 бронирований.
