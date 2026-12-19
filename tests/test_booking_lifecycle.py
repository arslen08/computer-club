import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from queue import Queue

import pytest
from psycopg.types.json import Jsonb
from sqlalchemy import create_engine

from app.core.database import get_app_database_url
from test_booking_transactions import CREATE_BOOKING, counts, reject, seed_database, wait_for_lock


EXTEND_BOOKING = "SELECT * FROM extend_booking(%s, %s, %s, %s)"
MARK_NO_SHOW = "SELECT * FROM mark_booking_no_show(%s, %s)"


def insert_paid_booking(connection, ids, start, duration=120, computer_id=None, tariff_id=None):
    booking = connection.exec_driver_sql("""
        INSERT INTO bookings (client_id, computer_id, tariff_id, booking_type, start_time, end_time)
        VALUES (%s, %s, %s, 'online', %s, %s)
        RETURNING *
    """, (ids["client_a_id"], computer_id or ids["standard"], tariff_id or ids["tariff"],
          start, start + timedelta(minutes=duration))).mappings().one()
    connection.exec_driver_sql("""
        INSERT INTO payments (booking_id, operation_type, amount, payment_method)
        VALUES (%s, 'payment', %s, 'card')
    """, (booking["booking_id"], booking["total_price"]))
    return booking


def database_time():
    return datetime.now(timezone.utc)


@pytest.fixture
def lifecycle_database(test_database):
    engine, upgrade = test_database
    upgrade()
    return engine, seed_database(engine)


def test_extension_preserves_original_booking_and_uses_current_tariff(lifecycle_database):
    engine, ids = lifecycle_database
    with engine.begin() as connection:
        original = insert_paid_booking(connection, ids, database_time() - timedelta(minutes=30))
        replacement = connection.exec_driver_sql("""
            SELECT tariff_id FROM replace_tariff_schedule('standard', %s)
        """, (Jsonb([{
            "name": "New standard",
            "min_duration_minutes": 60,
            "max_duration_minutes": None,
            "price_per_hour": 120,
        }]),)).scalar_one()

    environment = {**os.environ, "POSTGRES_DB": engine.url.database}
    subprocess.run([sys.executable, "-m", "scripts.configure_app_role"], env=environment, check=True)
    app_engine = create_engine(get_app_database_url().set(database=engine.url.database))
    try:
        with app_engine.begin() as connection:
            reject(connection, EXTEND_BOOKING, "42501", (ids["client_a"], original["booking_id"], 60, "card"))
            extended = connection.exec_driver_sql(EXTEND_BOOKING, (
                ids["employee"], original["booking_id"], 60, "cash"
            )).mappings().one()
            assert extended["booking_id"] != original["booking_id"]
            assert extended["start_time"] == original["end_time"]
            assert extended["end_time"] - extended["start_time"] == timedelta(hours=1)
            assert extended["computer_id"] == original["computer_id"]
            assert extended["client_id"] == original["client_id"]
            assert extended["booking_type"] == "walk_in"
            assert extended["employee_id"] == ids["employee_id"]
            assert extended["tariff_id"] == replacement
            assert extended["total_price"] == Decimal("120")
            assert extended["status"] == "confirmed"
    finally:
        app_engine.dispose()

    with engine.connect() as connection:
        booking = connection.exec_driver_sql("SELECT * FROM bookings WHERE booking_id=%s", (original["booking_id"],)).mappings().one()
        assert dict(booking) == dict(original)
        assert counts(connection) == (2, 2, 4)
        assert connection.exec_driver_sql("""
            SELECT amount, payment_method FROM payments WHERE booking_id=%s
        """, (extended["booking_id"],)).one() == (Decimal("120"), "cash")
        assert connection.exec_driver_sql("""
            SELECT user_id, table_name, action FROM audit_log
            WHERE user_id IS NOT NULL ORDER BY audit_id
        """).all() == [
            (ids["employee"], "bookings", "INSERT"),
            (ids["employee"], "payments", "INSERT"),
        ]


def test_extension_rejects_unavailable_intervals_and_rolls_back(lifecycle_database):
    engine, ids = lifecycle_database
    now = database_time()
    with engine.begin() as connection:
        expired = insert_paid_booking(connection, ids, now - timedelta(hours=4), duration=60)
        active = insert_paid_booking(connection, ids, now - timedelta(minutes=30))
        future = insert_paid_booking(connection, ids, now + timedelta(hours=5), duration=60)
        original_counts = counts(connection)

        for booking in (expired, future):
            reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], booking["booking_id"], 60, "card"))
        reject(connection, EXTEND_BOOKING, "23503", (ids["employee"], 999999, 60, "card"))
        reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], active["booking_id"], 75, "card"))
        reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], active["booking_id"], 60, "invalid"))

        repair_id = connection.exec_driver_sql("""
            INSERT INTO maintenance (computer_id, employee_id, description)
            VALUES (%s, %s, 'Repair') RETURNING maintenance_id
        """, (ids["standard"], ids["employee_id"])).scalar_one()
        reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], active["booking_id"], 60, "card"))
        connection.exec_driver_sql("""
            UPDATE maintenance SET status='resolved', resolved_at=clock_timestamp() WHERE maintenance_id=%s
        """, (repair_id,))

        ban_id = connection.exec_driver_sql("""
            INSERT INTO client_bans (client_id, employee_id, reason, banned_at)
            VALUES (%s, %s, 'Ban', CURRENT_TIMESTAMP - INTERVAL '1 day') RETURNING ban_id
        """, (ids["client_a_id"], ids["employee_id"])).scalar_one()
        reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], active["booking_id"], 60, "card"))
        connection.exec_driver_sql("""
            UPDATE client_bans SET banned_until=CURRENT_TIMESTAMP-INTERVAL '1 hour' WHERE ban_id=%s
        """, (ban_id,))
        assert counts(connection) == original_counts

        connection.exec_driver_sql(CREATE_BOOKING, (
            ids["client_b"], ids["client_b_id"], ids["standard"], active["end_time"], 60, "card"
        ))
        occupied_counts = counts(connection)
        reject(connection, EXTEND_BOOKING, "23P01", (ids["employee"], active["booking_id"], 60, "card"))
        assert counts(connection) == occupied_counts
        assert connection.exec_driver_sql("SELECT status FROM bookings WHERE booking_id=%s", (active["booking_id"],)).scalar_one() == "confirmed"


def test_no_show_after_waiting_period_releases_interval_without_refund(lifecycle_database):
    engine, ids = lifecycle_database
    now = database_time()
    with engine.begin() as connection:
        missed = insert_paid_booking(connection, ids, now - timedelta(minutes=20))
        premium_tariff_id = connection.exec_driver_sql("""
            INSERT INTO tariffs (name, computer_class, min_duration_minutes, price_per_hour)
            VALUES ('Premium', 'premium', 60, 200) RETURNING tariff_id
        """).scalar_one()
        waiting = insert_paid_booking(connection, ids, now - timedelta(minutes=5),
                                      computer_id=ids["premium"], tariff_id=premium_tariff_id)
        reject(connection, MARK_NO_SHOW, "42501", (ids["client_a"], missed["booking_id"]))
        reject(connection, MARK_NO_SHOW, "23514", (ids["employee"], waiting["booking_id"]))
        reject(connection, "UPDATE bookings SET status='no_show' WHERE booking_id=%s", "23514", (waiting["booking_id"],))
        reject(connection, MARK_NO_SHOW, "23503", (ids["employee"], 999999))

    environment = {**os.environ, "POSTGRES_DB": engine.url.database}
    subprocess.run([sys.executable, "-m", "scripts.configure_app_role"], env=environment, check=True)
    app_engine = create_engine(get_app_database_url().set(database=engine.url.database))
    try:
        with app_engine.begin() as connection:
            result = connection.exec_driver_sql(MARK_NO_SHOW, (ids["employee"], missed["booking_id"])).mappings().one()
            assert result["status"] == "no_show"
            assert result["total_price"] == missed["total_price"]
            reject(connection, MARK_NO_SHOW, "23514", (ids["employee"], missed["booking_id"]))
            reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], missed["booking_id"], 60, "card"))
            reject(connection, "SELECT * FROM cancel_booking(%s,%s)", "23514", (ids["employee"], missed["booking_id"]))
    finally:
        app_engine.dispose()

    with engine.begin() as connection:
        assert connection.exec_driver_sql("""
            SELECT operation_type, amount FROM payments WHERE booking_id=%s
        """, (missed["booking_id"],)).all() == [("payment", missed["total_price"])]
        audit = connection.exec_driver_sql("""
            SELECT user_id, old_data->>'status', new_data->>'status'
            FROM audit_log WHERE table_name='bookings' AND record_id=%s AND action='UPDATE'
        """, (missed["booking_id"],)).one()
        assert audit == (ids["employee"], "confirmed", "no_show")
        connection.exec_driver_sql(CREATE_BOOKING, (
            ids["client_b"], ids["client_b_id"], ids["standard"], now + timedelta(minutes=5), 60, "card"
        ))
        connection.exec_driver_sql("UPDATE employees SET termination_date=CURRENT_DATE")
        reject(connection, MARK_NO_SHOW, "42501", (ids["employee"], waiting["booking_id"]))


@pytest.mark.parametrize("operation", ["extend", "no_show"])
def test_concurrent_lifecycle_operations_are_applied_once(lifecycle_database, operation):
    engine, ids = lifecycle_database
    with engine.begin() as connection:
        booking = insert_paid_booking(connection, ids, database_time() - timedelta(minutes=30))

    if operation == "extend":
        statement = EXTEND_BOOKING
        parameters = (ids["employee"], booking["booking_id"], 60, "card")
        error_code = "23P01"
        expected_counts = (2, 2, 4)
    else:
        statement = MARK_NO_SHOW
        parameters = (ids["employee"], booking["booking_id"])
        error_code = "23514"
        expected_counts = (1, 1, 3)

    backend = Queue()

    def compete():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, statement, error_code, parameters)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            first.exec_driver_sql(statement, parameters)
            result = executor.submit(compete)
            wait_for_lock(engine, backend.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert counts(connection) == expected_counts


def test_extension_waits_for_concurrent_no_show(lifecycle_database):
    engine, ids = lifecycle_database
    with engine.begin() as connection:
        booking = insert_paid_booking(connection, ids, database_time() - timedelta(minutes=30))

    backend = Queue()

    def attempt_extension():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, EXTEND_BOOKING, "23514", (ids["employee"], booking["booking_id"], 60, "card"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            first.exec_driver_sql(MARK_NO_SHOW, (ids["employee"], booking["booking_id"]))
            result = executor.submit(attempt_extension)
            wait_for_lock(engine, backend.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert counts(connection) == (1, 1, 3)
