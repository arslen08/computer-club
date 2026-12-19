# Модель данных компьютерного клуба

Схема PostgreSQL в ревизии `0020_financial_consistency` содержит 10 предметных таблиц и журнал аудита. Служебная таблица `alembic_version` хранит состояние миграций. Диаграмма показывает физическую структуру таблиц и связи по внешним ключам. Пунктирные линии обозначают неидентифицирующие связи, поскольку первичные ключи зависимых таблиц не включают внешние ключи.

```mermaid
erDiagram
    USERS |o..o| CLIENTS : account
    USERS ||..o| EMPLOYEES : account
    USERS |o..o{ AUDIT_LOG : actor
    COMPUTER_CONFIGS ||..o{ COMPUTERS : configuration
    CLIENTS ||..o{ BOOKINGS : customer
    COMPUTERS ||..o{ BOOKINGS : reservation
    EMPLOYEES |o..o{ BOOKINGS : operator
    TARIFFS ||..o{ BOOKINGS : tariff_version
    BOOKINGS ||..|{ PAYMENTS : operations
    COMPUTERS ||..o{ MAINTENANCE : repair
    EMPLOYEES ||..o{ MAINTENANCE : operator
    CLIENTS ||..o{ CLIENT_BANS : restriction
    EMPLOYEES ||..o{ CLIENT_BANS : operator

    USERS {
        integer user_id PK
        varchar username UK
        text password_hash
        varchar role
        timestamptz created_at
    }
    CLIENTS {
        integer client_id PK
        integer user_id FK, UK "nullable"
        varchar full_name
        varchar email "nullable"
        varchar phone UK
        date registration_date
    }
    EMPLOYEES {
        integer employee_id PK
        integer user_id FK, UK
        varchar full_name
        varchar phone
        varchar position
        date hire_date
        date termination_date "nullable"
    }
    COMPUTER_CONFIGS {
        integer config_id PK
        varchar cpu
        varchar gpu
        integer ram_gb
        integer storage_gb
        integer monitor_hz
    }
    COMPUTERS {
        integer computer_id PK
        integer config_id FK
        varchar inventory_number UK
        computer_class_enum computer_class
        boolean is_active
    }
    TARIFFS {
        integer tariff_id PK
        varchar name
        computer_class_enum computer_class
        integer min_duration_minutes
        integer max_duration_minutes "nullable"
        numeric price_per_hour "8,2"
        boolean is_active
    }
    BOOKINGS {
        integer booking_id PK
        integer client_id FK
        integer computer_id FK
        integer employee_id FK "nullable"
        integer tariff_id FK
        varchar booking_type
        timestamptz start_time
        timestamptz end_time
        numeric total_price "8,2"
        varchar status
        timestamptz created_at
    }
    PAYMENTS {
        integer payment_id PK
        integer booking_id FK
        varchar operation_type
        numeric amount "8,2"
        varchar payment_method
        timestamptz created_at
    }
    MAINTENANCE {
        integer maintenance_id PK
        integer computer_id FK
        integer employee_id FK
        text description
        varchar status
        timestamptz reported_at
        timestamptz resolved_at "nullable"
    }
    CLIENT_BANS {
        integer ban_id PK
        integer client_id FK
        integer employee_id FK
        text reason
        timestamptz banned_at
        timestamptz banned_until "nullable"
    }
    AUDIT_LOG {
        integer audit_id PK
        integer user_id FK "nullable"
        varchar table_name
        integer record_id
        varchar action
        jsonb old_data "nullable"
        jsonb new_data "nullable"
        timestamptz created_at
    }
```

Один клиент может быть гостем без учётной записи. Сотрудник обязательно связан с одной учётной записью. Соответствие роли и профиля обеспечивает триггер. Сотрудник в бронировании указан только для очного посещения. У бронирования при COMMIT имеется ровно одна оплата. Для статуса `cancelled` дополнительно обязательна одна операция возврата, поэтому физическая связь платежей с бронированием ограничена составным `UNIQUE (booking_id, operation_type)` и отложенными триггерами.

Класс компьютера и класс тарифа принадлежат одному ENUM `computer_class_enum` со значениями `standard` и `premium`. Связь тарифа с компьютером определяется этим классом и длительностью посещения. В бронировании хранится идентификатор конкретной версии тарифа.

`audit_log.record_id` в сочетании с `table_name` идентифицирует аудируемую запись. Журнал содержит снимки полей в JSONB. Внешний ключ журнала относится к автору операции, если автор известен.

## Ключи и функциональные зависимости

Первичные ключи всех 11 таблиц — целочисленные идентификаторы `GENERATED ALWAYS AS IDENTITY`. Все остальные атрибуты соответствующей строки функционально зависят от первичного ключа. Дополнительные уникальные ключи приведены в таблице.

| Таблица | Уникальный ключ помимо PK | Функциональная зависимость |
| --- | --- | --- |
| `users` | `username` | `username → user_id, password_hash, role, created_at` |
| `clients` | `phone`, связанный ненулевой `user_id` | Каждый из этих ключей определяет единственный профиль клиента. |
| `employees` | `user_id` | `user_id → employee_id, full_name, phone, position, hire_date, termination_date` |
| `computers` | `inventory_number` | `inventory_number → computer_id, config_id, computer_class, is_active` |
| `payments` | `(booking_id, operation_type)` | Пара определяет идентификатор операции, её сумму, способ и время. |

Характеристики оборудования вынесены в `computer_configs`. Поэтому `computer_id → config_id`, а характеристики определяются уже `config_id` в отдельной таблице. Аналогично сведения о профиле клиента, ПК, тарифе и сотруднике получаются через соответствующие внешние ключи, без копирования их описательных атрибутов в бронирование.

Атрибуты предметных таблиц атомарны. Составной ключ финансовых операций имеет два компонента, а идентификатор и время конкретной операции определяются всей парой. Основные справочники и отношения предметной области приведены к третьей нормальной форме (3НФ) за счёт выделения сущностей и устранения транзитивных зависимостей описательных атрибутов. В финансовой части намеренно сохранены фактическая договорная стоимость `bookings.total_price` и реквизиты каждой финансовой операции. Стоимость вычислима из версии тарифа и длительности, а правило полного возврата означает зависимость `booking_id → amount, payment_method` для допустимых операций одного бронирования. Это контролируемая избыточность для фиксации условий сделки и самостоятельной регистрации каждого платежного события. Триггеры согласуют суммы с тарифом и оплатой и защищают их от изменения. JSONB-снимки в журнале относятся к аудиту, для которого сохранение исторического состояния важнее нормализации содержимого снимка.

## Целостность и связь с бизнес-правилами

| Механизм PostgreSQL | Назначение |
| --- | --- |
| `PRIMARY KEY`, `UNIQUE`, `NOT NULL` | Идентификация строк, уникальность логинов, телефонов клиентов, инвентарных номеров и связей с аккаунтом. |
| `FOREIGN KEY ... ON UPDATE RESTRICT ON DELETE RESTRICT` | Исторические связи и ключи защищены от удаления и изменения. Удаление незадействованных сущностей доступно по API. |
| `CHECK` | Допустимые роли, типы и статусы, положительные суммы, корректные интервалы и согласованность статуса ремонта с датой завершения. |
| `EXCLUDE USING GiST` для подтверждённых бронирований | Запрещает пересечение интервалов `[start_time, end_time)` на одном ПК, в том числе при конкурентных вставках. |
| `EXCLUDE USING GiST` для активных тарифов | Исключает пересечение диапазонов длительности внутри одного класса. |
| Частичный `UNIQUE` для открытых ремонтов | Для одного компьютера возможен максимум один открытый ремонт. |
| `trg_bookings_validate_tariff`, `trg_tariffs_immutable_terms` | Проверяют применимость тарифа, рассчитывают цену и сохраняют историю версий тарифов. |
| `trg_bookings_financial_guard`, `trg_payments_validate_operation` | Запрещают неразрешённые переходы статусов и изменение оплаченных условий или финансовых операций. Проверяют сумму, способ и хронологию возврата. |
| `trg_bookings_financial_state`, `trg_payments_financial_state` | Проверяют согласованность бронирования, оплаты и возврата при завершении транзакции. |
| `trg_bookings_no_show_time` | Допускает регистрацию неявки только после 15 минут ожидания. |
| `trg_bookings_audit`, `trg_payments_audit` | Пишут старое и новое состояние, автора, время и действие в той же транзакции. |

Раздельные таблицы конфигураций, компьютеров, тарифов и бронирований позволяют деактивировать ПК, менять его конфигурацию и публиковать новую тарифную сетку с сохранением ранее оформленных финансовых сделок.

## Представления

| Представление | Использование |
| --- | --- |
| `v_booking_details` | История Q2 на уровне одной строки на бронирование. |
| `v_active_client_bans` | Текущие блокировки клиентов Q3. |
| `mv_daily_revenue` | Материализованные ежедневные финансовые агрегаты для Q7. |

Для восстановления физической модели используются миграции Alembic. SQL исходных таблиц находится в `db/migrations/versions/`.
