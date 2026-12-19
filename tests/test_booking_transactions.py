import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from queue import Queue

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.core.database import get_app_database_url


CREATE_BOOKING = "SELECT * FROM create_booking(%s, %s, %s, %s, %s, %s)"
CANCEL_BOOKING = "SELECT * FROM cancel_booking(%s, %s)"
INSERT_PAYMENT = """
    INSERT INTO payments (booking_id, operation_type, amount, payment_method)
    VALUES (%s, %s, %s, %s)
"""


def reject(connection, statement, state, parameters=None):
    with pytest.raises(DBAPIError) as error, connection.begin_nested():
        connection.exec_driver_sql(statement, parameters)
    assert error.value.orig.sqlstate == state


def seed_database(engine):
    ids = {}
    with engine.begin() as connection:
        for name, role in (("client_a", "client"), ("client_b", "client"), ("employee", "employee")):
            ids[name] = connection.exec_driver_sql("""
                INSERT INTO users (username, password_hash, role)
                VALUES (%s, 'fixture', %s) RETURNING user_id
            """, (name, role)).scalar_one()
        for index, name in enumerate(("client_a", "client_b"), 1):
            ids[name + "_id"] = connection.exec_driver_sql("""
                INSERT INTO clients (user_id, full_name, email, phone)
                VALUES (%s, %s, %s, %s) RETURNING client_id
            """, (ids[name], name, f"{name}@example.test", f"+1000000000{index}")).scalar_one()
        ids["walk_in_id"] = connection.exec_driver_sql("""
            INSERT INTO clients (full_name, phone)
            VALUES ('Walk in', '+10000000003') RETURNING client_id
        """).scalar_one()
        ids["employee_id"] = connection.exec_driver_sql("""
            INSERT INTO employees (user_id, full_name, phone, position, hire_date)
            VALUES (%s, 'Employee', '+10000000004', 'operator', CURRENT_DATE - 1)
            RETURNING employee_id
        """, (ids["employee"],)).scalar_one()
        config_id = connection.exec_driver_sql("""
            INSERT INTO computer_configs (cpu, gpu, ram_gb, storage_gb, monitor_hz)
            VALUES ('CPU', 'GPU', 16, 512, 144) RETURNING config_id
        """).scalar_one()
        for name, computer_class, active in (("standard", "standard", True), ("premium", "premium", True), ("inactive", "standard", False)):
            ids[name] = connection.exec_driver_sql("""
                INSERT INTO computers (config_id, inventory_number, computer_class, is_active)
                VALUES (%s, %s, %s, %s) RETURNING computer_id
            """, (config_id, name, computer_class, active)).scalar_one()
        ids["tariff"] = connection.exec_driver_sql("""
            INSERT INTO tariffs (name, computer_class, min_duration_minutes, price_per_hour)
            VALUES ('Standard', 'standard', 60, 100) RETURNING tariff_id
        """).scalar_one()
    return ids


def future_start():
    return datetime.now(timezone.utc) + timedelta(days=2)


def booking_parameters(ids, start, duration=120, method="card", actor="client_a", computer="standard"):
    return ids[actor], ids[actor + "_id"], ids[computer], start, duration, method


def counts(connection):
    return connection.exec_driver_sql("""
        SELECT (SELECT count(*) FROM bookings), (SELECT count(*) FROM payments),
               (SELECT count(*) FROM audit_log)
    """).one()


def wait_for_lock(engine, pid):
    deadline = time.monotonic() + 5
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while time.monotonic() < deadline:
            if observer.exec_driver_sql(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s", (pid,)
            ).scalar() == "Lock":
                return
            time.sleep(0.05)
    pytest.fail("The competing transaction did not wait for the lock")


def test_create_cancel_and_audit_using_application_role(test_database):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    environment = {**os.environ, "POSTGRES_DB": engine.url.database}
    subprocess.run([sys.executable, "-m", "scripts.configure_app_role"], env=environment, check=True)
    app_engine = create_engine(get_app_database_url().set(database=engine.url.database))
    try:
        start = future_start()
        with app_engine.begin() as connection:
            result = connection.exec_driver_sql(CREATE_BOOKING, booking_parameters(ids, start)).mappings().one()
            booking_id = result["booking_id"]
            assert result["status"] == "confirmed"
            assert result["booking_type"] == "online"
            assert result["employee_id"] is None
            assert result["tariff_id"] == ids["tariff"]
            assert result["total_price"] == Decimal("200")
            assert result["end_time"] - result["start_time"] == timedelta(hours=2)
            reject(connection, "SELECT * FROM payments", "42501")
            reject(connection, "SELECT * FROM cancel_booking_for_club(%s,%s)", "42501", (ids["employee"], booking_id))

        with engine.connect() as connection:
            assert counts(connection) == (1, 1, 2)
            assert connection.exec_driver_sql(
                "SELECT operation_type, amount, payment_method FROM payments WHERE booking_id=%s", (booking_id,)
            ).one() == ("payment", Decimal("200"), "card")

        with app_engine.begin() as connection:
            reject(connection, CANCEL_BOOKING, "42501", (ids["client_b"], booking_id))
            result = connection.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], booking_id)).mappings().one()
            assert result["status"] == "cancelled"
            assert result["total_price"] == Decimal("200")
            reject(connection, CANCEL_BOOKING, "23514", (ids["client_a"], booking_id))

        with engine.connect() as connection:
            assert counts(connection) == (1, 2, 4)
            assert connection.exec_driver_sql("""
                SELECT operation_type, amount, payment_method FROM payments
                WHERE booking_id=%s ORDER BY payment_id
            """, (booking_id,)).all() == [("payment", Decimal("200"), "card"), ("refund", Decimal("200"), "card")]
            audit = connection.exec_driver_sql("""
                SELECT user_id, table_name, action, old_data, new_data
                FROM audit_log ORDER BY audit_id
            """).mappings().all()
            assert [(r["user_id"], r["table_name"], r["action"]) for r in audit] == [
                (ids["client_a"], "bookings", "INSERT"),
                (ids["client_a"], "payments", "INSERT"),
                (ids["client_a"], "bookings", "UPDATE"),
                (ids["client_a"], "payments", "INSERT"),
            ]
            assert audit[2]["old_data"]["status"] == "confirmed"
            assert audit[2]["new_data"]["status"] == "cancelled"
            assert audit[3]["new_data"]["operation_type"] == "refund"
    finally:
        app_engine.dispose()


def test_availability_authorization_and_creation_rollback(test_database):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    start = future_start()
    with engine.begin() as connection:
        reject(connection, CREATE_BOOKING, "42501", (ids["client_a"], ids["client_b_id"], ids["standard"], start, 120, "card"))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start, duration=75))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start - timedelta(days=3)))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start, computer="inactive"))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start, computer="premium"))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start, method="invalid"))
        assert counts(connection) == (0, 0, 0)

        connection.exec_driver_sql("""
            INSERT INTO maintenance (computer_id, employee_id, description)
            VALUES (%s, %s, 'Repair')
        """, (ids["standard"], ids["employee_id"]))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start))
        connection.exec_driver_sql("UPDATE maintenance SET status='resolved', resolved_at=clock_timestamp()")

        connection.exec_driver_sql("""
            INSERT INTO client_bans (client_id, employee_id, reason)
            VALUES (%s, %s, 'Active ban')
        """, (ids["client_a_id"], ids["employee_id"]))
        reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start))
        connection.exec_driver_sql("""
            INSERT INTO client_bans (client_id, employee_id, reason, banned_at, banned_until)
            VALUES (%s, %s, 'Expired ban', CURRENT_TIMESTAMP-INTERVAL '2 days', CURRENT_TIMESTAMP-INTERVAL '1 day')
        """, (ids["walk_in_id"], ids["employee_id"]))
        booking = connection.exec_driver_sql(CREATE_BOOKING, (
            ids["employee"], ids["walk_in_id"], ids["standard"], None, 60, "cash"
        )).mappings().one()
        assert booking["employee_id"] == ids["employee_id"] and booking["booking_type"] == "walk_in"
        reject(connection, CANCEL_BOOKING, "23514", (ids["employee"], booking["booking_id"]))
        assert connection.exec_driver_sql(
            "SELECT status FROM cancel_booking_for_club(%s,%s)", (ids["employee"], booking["booking_id"])
        ).scalar_one() == "cancelled"
        connection.exec_driver_sql("UPDATE employees SET termination_date=CURRENT_DATE WHERE employee_id=%s", (ids["employee_id"],))
        reject(connection, CREATE_BOOKING, "42501", (
            ids["employee"], ids["walk_in_id"], ids["standard"], start, 60, "cash"
        ))


def test_financial_invariants_and_cancellation_rollback(test_database):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    start = future_start()
    with pytest.raises(DBAPIError) as error, engine.begin() as connection:
        connection.exec_driver_sql("""
            INSERT INTO bookings (client_id, computer_id, tariff_id, booking_type, start_time, end_time)
            VALUES (%s, %s, %s, 'online', %s, %s)
        """, (ids["client_a_id"], ids["standard"], ids["tariff"], start, start + timedelta(hours=2)))
    assert error.value.orig.sqlstate == "23514"
    with engine.connect() as connection:
        assert counts(connection) == (0, 0, 0)

    with engine.begin() as connection:
        booking_id = connection.exec_driver_sql(CREATE_BOOKING, booking_parameters(ids, start)).mappings().one()["booking_id"]
        reject(connection, "UPDATE bookings SET end_time=end_time+INTERVAL '30 minutes' WHERE booking_id=%s", "23514", (booking_id,))
        reject(connection, INSERT_PAYMENT, "23514", (booking_id, "refund", 200, "card"))
        reject(connection, INSERT_PAYMENT, "23505", (booking_id, "payment", 200, "card"))
        reject(connection, "UPDATE payments SET amount=1 WHERE booking_id=%s", "23514", (booking_id,))
        reject(connection, "DELETE FROM payments WHERE booking_id=%s", "23514", (booking_id,))

    with pytest.raises(DBAPIError) as error, engine.begin() as connection:
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
    assert error.value.orig.sqlstate == "23514"

    with engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE FUNCTION reject_test_refund() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.operation_type = 'refund' THEN
                    RAISE EXCEPTION 'Test refund failure' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        connection.exec_driver_sql("""
            CREATE TRIGGER trg_test_reject_refund BEFORE INSERT ON payments
            FOR EACH ROW EXECUTE FUNCTION reject_test_refund()
        """)
        reject(connection, CANCEL_BOOKING, "23514", (ids["client_a"], booking_id))
        assert counts(connection) == (1, 1, 2)
        assert connection.exec_driver_sql("SELECT status FROM bookings WHERE booking_id=%s", (booking_id,)).scalar_one() == "confirmed"
        connection.exec_driver_sql("DROP TRIGGER trg_test_reject_refund ON payments")
        connection.exec_driver_sql("DROP FUNCTION reject_test_refund()")
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
        reject(connection, INSERT_PAYMENT, "23514", (booking_id, "refund", 100, "card"))
        reject(connection, INSERT_PAYMENT, "23514", (booking_id, "refund", 200, "cash"))
        connection.exec_driver_sql(INSERT_PAYMENT, (booking_id, "refund", 200, "card"))
        reject(connection, "UPDATE bookings SET status='confirmed' WHERE booking_id=%s", "23514", (booking_id,))


def test_concurrent_booking_and_cancellation(test_database):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    start = future_start()
    backend = Queue()

    def compete_booking():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, CREATE_BOOKING, "23P01", booking_parameters(ids, start, actor="client_b"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            booking_id = first.exec_driver_sql(CREATE_BOOKING, booking_parameters(ids, start)).mappings().one()["booking_id"]
            result = executor.submit(compete_booking)
            wait_for_lock(engine, backend.get(timeout=5))
        result.result(timeout=12)

    def compete_cancellation():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, CANCEL_BOOKING, "23514", (ids["client_a"], booking_id))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            first.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], booking_id))
            result = executor.submit(compete_cancellation)
            wait_for_lock(engine, backend.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert counts(connection) == (1, 2, 4)


@pytest.mark.parametrize("operation", ["repair", "ban"])
def test_booking_waits_for_concurrent_operational_change(test_database, operation):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    start = future_start()
    backend = Queue()

    def attempt_booking():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, CREATE_BOOKING, "23514", booking_parameters(ids, start))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            if operation == "repair":
                first.exec_driver_sql("SELECT computer_id FROM computers WHERE computer_id=%s FOR UPDATE", (ids["standard"],))
                first.exec_driver_sql("INSERT INTO maintenance (computer_id,employee_id,description) VALUES (%s,%s,'Repair')", (ids["standard"], ids["employee_id"]))
            else:
                first.exec_driver_sql("SELECT client_id FROM clients WHERE client_id=%s FOR UPDATE", (ids["client_a_id"],))
                first.exec_driver_sql("INSERT INTO client_bans (client_id,employee_id,reason) VALUES (%s,%s,'Ban')", (ids["client_a_id"], ids["employee_id"]))
            result = executor.submit(attempt_booking)
            wait_for_lock(engine, backend.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert counts(connection) == (0, 0, 0)
