BEGIN;

SET LOCAL search_path TO public;

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TYPE computer_class_enum AS ENUM (
    'standard',
    'premium'
);

CREATE TABLE users (
    user_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username varchar(50) NOT NULL UNIQUE,
    password_hash text NOT NULL,
    role varchar(10) NOT NULL
        CHECK (role IN ('client', 'employee')),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE clients (
    client_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id integer UNIQUE
        REFERENCES users(user_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    full_name varchar(100) NOT NULL,
    email varchar(254),
    phone varchar(20) NOT NULL UNIQUE,
    registration_date date NOT NULL DEFAULT CURRENT_DATE,

    CONSTRAINT ck_clients_account_email
        CHECK (user_id IS NULL OR email IS NOT NULL)
);

CREATE TABLE employees (
    employee_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id integer NOT NULL UNIQUE
        REFERENCES users(user_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    full_name varchar(100) NOT NULL,
    phone varchar(20) NOT NULL,
    position varchar(50) NOT NULL,
    hire_date date NOT NULL,
    termination_date date,

    CONSTRAINT ck_employees_dates
        CHECK (
            termination_date IS NULL
            OR termination_date >= hire_date
        )
);

CREATE TABLE computer_configs (
    config_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cpu varchar(100) NOT NULL,
    gpu varchar(100) NOT NULL,
    ram_gb integer NOT NULL,
    storage_gb integer NOT NULL,
    monitor_hz integer NOT NULL,

    CONSTRAINT ck_computer_configs_specs
        CHECK (
            ram_gb > 0
            AND storage_gb > 0
            AND monitor_hz > 0
        )
);

CREATE TABLE computers (
    computer_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    config_id integer NOT NULL
        REFERENCES computer_configs(config_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    inventory_number varchar(20) NOT NULL UNIQUE,
    computer_class computer_class_enum NOT NULL,
    is_active boolean NOT NULL DEFAULT true
);

CREATE TABLE tariffs (
    tariff_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name varchar(50) NOT NULL,
    computer_class computer_class_enum NOT NULL,
    min_duration_minutes integer NOT NULL,
    max_duration_minutes integer,
    price_per_hour numeric(8, 2) NOT NULL,
    is_active boolean NOT NULL DEFAULT true,

    CONSTRAINT ck_tariffs_name
        CHECK (btrim(name) <> ''),

    CONSTRAINT ck_tariffs_duration
        CHECK (
            min_duration_minutes > 0
            AND (
                max_duration_minutes IS NULL
                OR max_duration_minutes > min_duration_minutes
            )
        ),

    CONSTRAINT ck_tariffs_price
        CHECK (
            price_per_hour > 0
            AND price_per_hour <> 'NaN'::numeric
        ),

    CONSTRAINT ex_tariffs_class_duration
        EXCLUDE USING gist (
            computer_class WITH =,
            int4range(
                min_duration_minutes,
                max_duration_minutes,
                '[)'
            ) WITH &&
        )
        WHERE (is_active)
);

CREATE TABLE bookings (
    booking_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id integer NOT NULL
        REFERENCES clients(client_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    computer_id integer NOT NULL
        REFERENCES computers(computer_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    employee_id integer
        REFERENCES employees(employee_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    tariff_id integer NOT NULL
        REFERENCES tariffs(tariff_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    booking_type varchar(10) NOT NULL
        CHECK (booking_type IN ('online', 'walk_in')),
    start_time timestamptz NOT NULL,
    end_time timestamptz NOT NULL,
    total_price numeric(8, 2) NOT NULL,
    status varchar(15) NOT NULL DEFAULT 'confirmed'
        CHECK (status IN ('confirmed', 'cancelled', 'no_show')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT ck_bookings_employee
        CHECK (
            (booking_type = 'online' AND employee_id IS NULL)
            OR
            (booking_type = 'walk_in' AND employee_id IS NOT NULL)
        ),

    CONSTRAINT ck_bookings_interval
        CHECK (start_time < end_time),

    CONSTRAINT ck_bookings_price
        CHECK (
            total_price > 0
            AND total_price <> 'NaN'::numeric
        ),

    CONSTRAINT ex_bookings_computer_period
        EXCLUDE USING gist (
            computer_id WITH =,
            tstzrange(start_time, end_time, '[)') WITH &&
        )
        WHERE (status = 'confirmed')
);

CREATE TABLE payments (
    payment_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    booking_id integer NOT NULL
        REFERENCES bookings(booking_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    operation_type varchar(10) NOT NULL
        CHECK (operation_type IN ('payment', 'refund')),
    amount numeric(8, 2) NOT NULL
        CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    payment_method varchar(10) NOT NULL
        CHECK (payment_method IN ('cash', 'card', 'sbp')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT uq_payments_booking_operation
        UNIQUE (booking_id, operation_type)
);

CREATE TABLE maintenance (
    maintenance_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    computer_id integer NOT NULL
        REFERENCES computers(computer_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    employee_id integer NOT NULL
        REFERENCES employees(employee_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    description text NOT NULL,
    status varchar(10) NOT NULL DEFAULT 'open',
    reported_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at timestamptz,

    CONSTRAINT ck_maintenance_description
        CHECK (description ~ '[^[:space:]]'),

    CONSTRAINT ck_maintenance_status
        CHECK (
            (status = 'open' AND resolved_at IS NULL)
            OR
            (status = 'resolved' AND resolved_at IS NOT NULL)
        ),

    CONSTRAINT ck_maintenance_dates
        CHECK (
            isfinite(reported_at)
            AND (
                resolved_at IS NULL
                OR (
                    isfinite(resolved_at)
                    AND resolved_at >= reported_at
                )
            )
        )
);

CREATE TABLE client_bans (
    ban_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id integer NOT NULL
        REFERENCES clients(client_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    employee_id integer NOT NULL
        REFERENCES employees(employee_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    reason text NOT NULL,
    banned_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    banned_until timestamptz,

    CONSTRAINT ck_client_bans_reason
        CHECK (btrim(reason) <> ''),

    CONSTRAINT ck_client_bans_period
        CHECK (
            banned_until IS NULL
            OR banned_until > banned_at
        )
);

CREATE TABLE audit_log (
    audit_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id integer
        REFERENCES users(user_id)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    table_name varchar(50) NOT NULL,
    record_id integer NOT NULL,
    action varchar(10) NOT NULL
        CHECK (action IN ('INSERT', 'UPDATE', 'DELETE')),
    old_data jsonb,
    new_data jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT ck_audit_log_data
        CHECK (
            (
                action = 'INSERT'
                AND old_data IS NULL
                AND new_data IS NOT NULL
            )
            OR
            (
                action = 'UPDATE'
                AND old_data IS NOT NULL
                AND new_data IS NOT NULL
            )
            OR
            (
                action = 'DELETE'
                AND old_data IS NOT NULL
                AND new_data IS NULL
            )
        )
);

CREATE INDEX ix_bookings_client_history
    ON bookings(client_id);

CREATE INDEX ix_bookings_confirmed_computer_end
    ON bookings(computer_id, end_time)
    INCLUDE (start_time)
    WHERE status = 'confirmed';

CREATE INDEX ix_maintenance_computer_reported_at
    ON maintenance(computer_id, reported_at);

CREATE UNIQUE INDEX uq_maintenance_open_computer
    ON maintenance(computer_id)
    WHERE status = 'open';

COMMIT;