import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from queue import Queue

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from app.core.security import create_access_token
from app.main import app


def reject(connection, statement, state, parameters=None):
    with pytest.raises(DBAPIError) as error:
        with connection.begin_nested():
            connection.exec_driver_sql(statement, parameters)
    assert error.value.orig.sqlstate == state


def create_client_and_computer(connection):
    user_id = connection.exec_driver_sql("""
        INSERT INTO users (username, password_hash, role)
        VALUES ('tariff-test-client', 'fixture', 'client') RETURNING user_id
    """).scalar_one()
    client_id = connection.exec_driver_sql("""
        INSERT INTO clients (user_id, full_name, email, phone)
        VALUES (%s, 'Test client', 'test@example.test', '+10000000001')
        RETURNING client_id
    """, (user_id,)).scalar_one()
    config_id = connection.exec_driver_sql("""
        INSERT INTO computer_configs (cpu, gpu, ram_gb, storage_gb, monitor_hz)
        VALUES ('CPU', 'GPU', 16, 512, 144) RETURNING config_id
    """).scalar_one()
    computer_id = connection.exec_driver_sql("""
        INSERT INTO computers (config_id, inventory_number, computer_class)
        VALUES (%s, 'TEST-PC', 'standard') RETURNING computer_id
    """, (config_id,)).scalar_one()
    return client_id, computer_id


INSERT_TARIFF = """
    INSERT INTO tariffs (name, computer_class, min_duration_minutes,
                         max_duration_minutes, price_per_hour, is_active)
    VALUES (%s, %s, %s, %s, %s, %s) RETURNING tariff_id
"""

INSERT_BOOKING = """
    INSERT INTO bookings (client_id, computer_id, tariff_id, booking_type,
                          start_time, end_time)
    VALUES (%s, %s, %s, 'online', %s, %s)
    RETURNING booking_id, total_price
"""


def insert_tariff(connection, name, computer_class, minimum, maximum, price, active=True):
    return connection.exec_driver_sql(
        INSERT_TARIFF, (name, computer_class, minimum, maximum, price, active)
    ).scalar_one()


def test_tariff_applicability_price_and_history(test_database):
    engine, upgrade = test_database
    upgrade()
    with engine.begin() as connection:
        client_id, computer_id = create_client_and_computer(connection)
        basic_id = insert_tariff(connection, "Basic", "standard", 60, 180, 100)
        long_id = insert_tariff(connection, "Long", "standard", 180, None, 90)
        premium_id = insert_tariff(connection, "Premium", "premium", 60, None, 200)
        inactive_id = insert_tariff(connection, "Inactive", "standard", 60, 180, 80, False)

        reject(connection, INSERT_TARIFF, "23P01", ("Overlap", "standard", 120, 240, 110, True))
        reject(connection, INSERT_TARIFF, "23514", ("Invalid bounds", "premium", 60, 60, 100, False))
        reject(connection, INSERT_TARIFF, "23514", ("Invalid price", "premium", 60, None, 0, False))
        reject(connection, INSERT_TARIFF, "23514", ("NaN price", "premium", 60, None, "NaN", False))

        quote = connection.exec_driver_sql("SELECT * FROM find_applicable_tariff('standard', 180)").one()
        assert quote == (long_id, Decimal("90"), Decimal("270"))
        assert connection.exec_driver_sql(
            "SELECT tariff_id FROM find_applicable_tariff('standard', 1200)"
        ).scalar_one() == long_id
        assert connection.exec_driver_sql(
            "SELECT tariff_id FROM find_applicable_tariff('standard', 59)"
        ).first() is None
        assert connection.exec_driver_sql(
            "SELECT calculate_booking_price(90, 99.99)"
        ).scalar_one() == Decimal("149.99")

        interval = ("2030-01-01 14:00+00", "2030-01-01 16:00+00")
        booking_id, price = connection.exec_driver_sql(
            INSERT_BOOKING, (client_id, computer_id, basic_id, *interval)
        ).one()
        assert price == Decimal("200")

        for invalid_id in (premium_id, inactive_id, long_id):
            reject(connection, INSERT_BOOKING, "23514", (client_id, computer_id, invalid_id, *interval))
        reject(connection, INSERT_BOOKING, "23503", (client_id, computer_id, 999999, *interval))
        reject(connection, INSERT_BOOKING, "23514", (
            client_id, computer_id, basic_id, "2030-01-02 12:00+00", "2030-01-02 15:00+00"
        ))
        reject(connection, "UPDATE bookings SET total_price=1 WHERE booking_id=%s", "23514", (booking_id,))
        reject(connection, "UPDATE bookings SET tariff_id=%s WHERE booking_id=%s", "23514", (premium_id, booking_id))

        price = connection.exec_driver_sql("""
            UPDATE bookings SET tariff_id=%s, end_time='2030-01-01 17:00+00'
            WHERE booking_id=%s RETURNING total_price
        """, (long_id, booking_id)).scalar_one()
        assert price == Decimal("270")

        connection.exec_driver_sql("UPDATE tariffs SET is_active=false WHERE tariff_id=%s", (long_id,))
        new_id = insert_tariff(connection, "Long", "standard", 180, None, 110)
        connection.exec_driver_sql("INSERT INTO payments (booking_id, operation_type, amount, payment_method) VALUES (%s, 'payment', 270, 'card')", (booking_id,))
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
        connection.exec_driver_sql("INSERT INTO payments (booking_id, operation_type, amount, payment_method) VALUES (%s, 'refund', 270, 'card')", (booking_id,))
        assert connection.exec_driver_sql(
            "SELECT tariff_id, total_price FROM bookings WHERE booking_id=%s", (booking_id,)
        ).one() == (long_id, Decimal("270"))
        assert connection.exec_driver_sql(
            "SELECT price_per_hour FROM tariffs WHERE tariff_id=%s", (long_id,)
        ).scalar_one() == Decimal("90")
        assert connection.exec_driver_sql(
            "SELECT tariff_id FROM find_applicable_tariff('standard', 180)"
        ).scalar_one() == new_id
        reject(connection, "UPDATE tariffs SET price_per_hour=1 WHERE tariff_id=%s", "23514", (long_id,))
        restrict_state = "23001" if connection.dialect.server_version_info >= (18,) else "23503"
        reject(connection, "DELETE FROM tariffs WHERE tariff_id=%s", restrict_state, (long_id,))


def wait_for_lock(engine, pid):
    deadline = time.monotonic() + 5
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while time.monotonic() < deadline:
            waiting = observer.exec_driver_sql(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s", (pid,)
            ).scalar()
            if waiting == "Lock":
                return
            time.sleep(0.05)
    pytest.fail("The competing transaction did not wait for the first transaction")


@pytest.mark.parametrize("operation", ["insert", "activate"])
def test_concurrent_tariff_changes_cannot_overlap(test_database, operation):
    engine, upgrade = test_database
    upgrade()
    with engine.begin() as connection:
        inactive_id = insert_tariff(connection, "Inactive", "standard", 120, 240, 110, False)

    backend_pid = Queue()

    def compete():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            backend_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            if operation == "insert":
                reject(connection, INSERT_TARIFF, "23P01", ("Other", "standard", 120, 240, 110, True))
            else:
                reject(connection, "UPDATE tariffs SET is_active=true WHERE tariff_id=%s", "23P01", (inactive_id,))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            insert_tariff(first, "First", "standard", 60, 180, 100)
            result = executor.submit(compete)
            wait_for_lock(engine, backend_pid.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM tariffs WHERE is_active").scalar_one() == 1


def test_booking_cannot_use_concurrently_deactivated_tariff(test_database):
    engine, upgrade = test_database
    upgrade()
    with engine.begin() as connection:
        client_id, computer_id = create_client_and_computer(connection)
        tariff_id = insert_tariff(connection, "Basic", "standard", 60, 180, 100)

    backend_pid = Queue()

    def attempt_booking():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            backend_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            reject(connection, INSERT_BOOKING, "23514", (
                client_id, computer_id, tariff_id, "2030-01-01 14:00+00", "2030-01-01 16:00+00"
            ))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            first.exec_driver_sql("UPDATE tariffs SET is_active=false WHERE tariff_id=%s", (tariff_id,))
            result = executor.submit(attempt_booking)
            wait_for_lock(engine, backend_pid.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM bookings").scalar_one() == 0


def test_existing_booking_requires_known_historical_tariff(test_database):
    engine, upgrade = test_database
    upgrade("0005_client_bans_profiles")
    with engine.begin() as connection:
        client_id, computer_id = create_client_and_computer(connection)
        booking_id = connection.exec_driver_sql("""
            INSERT INTO bookings (client_id, computer_id, booking_type,
                                  start_time, end_time, total_price)
            VALUES (%s, %s, 'online', '2030-01-01 14:00+00',
                    '2030-01-01 16:00+00', 200)
            RETURNING booking_id
        """, (client_id, computer_id)).scalar_one()
        connection.exec_driver_sql("""
            INSERT INTO payments (booking_id, operation_type, amount, payment_method)
            VALUES (%s, 'payment', 200, 'card')
        """, (booking_id,))

    upgrade("0006_tariff_model")
    result = upgrade(succeeds=False)
    assert "Map existing bookings to their historical tariffs" in result.stderr

    with engine.begin() as connection:
        tariff_id = insert_tariff(connection, "Historical", "standard", 60, 180, 100, False)
        connection.exec_driver_sql("UPDATE bookings SET tariff_id=%s WHERE booking_id=%s", (tariff_id, booking_id))

    upgrade()
    with engine.begin() as connection:
        assert connection.exec_driver_sql(
            "SELECT tariff_id, total_price FROM bookings WHERE booking_id=%s", (booking_id,)
        ).one() == (tariff_id, Decimal("200"))
        assert connection.exec_driver_sql(
            "SELECT amount FROM payments WHERE booking_id=%s", (booking_id,)
        ).scalar_one() == Decimal("200")
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
        connection.exec_driver_sql("INSERT INTO payments (booking_id, operation_type, amount, payment_method) VALUES (%s, 'refund', 200, 'card')", (booking_id,))


def tariff_terms(name, minimum, maximum, hourly_price):
    return {
        "name": name,
        "min_duration_minutes": minimum,
        "max_duration_minutes": maximum,
        "price_per_hour": hourly_price,
    }


def test_tariff_schedule_api_and_rollback(test_database, monkeypatch):
    engine, upgrade = test_database
    upgrade()
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setattr("app.main.create_database_engine", lambda: engine)
    with engine.begin() as connection:
        client_id, computer_id = create_client_and_computer(connection)
        client_user = connection.exec_driver_sql(
            "SELECT user_id FROM clients WHERE client_id = %s", (client_id,)
        ).scalar_one()
        employee_user = connection.exec_driver_sql("""
            INSERT INTO users (username, password_hash, role)
            VALUES ('tariff-staff', 'fixture', 'employee') RETURNING user_id
        """).scalar_one()
        connection.exec_driver_sql("""
            INSERT INTO employees (user_id, full_name, phone, position, hire_date)
            VALUES (%s, 'Test employee', '+10000000000', 'Administrator', CURRENT_DATE)
        """, (employee_user,))

    employee_headers = {"Authorization": f"Bearer {create_access_token(employee_user)}"}
    client_headers = {"Authorization": f"Bearer {create_access_token(client_user)}"}
    short = tariff_terms("Short", 60, 180, 100)
    long = tariff_terms("Long", 180, None, 90)
    quote_url = "/tariffs/quote?computer_class=standard&duration_minutes="
    url = "/tariffs/standard"
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        assert client.get(quote_url + "180", headers=client_headers).status_code == 404
        assert client.put(url, json=[short, long], headers=client_headers).status_code == 403
        premium = [tariff_terms("Premium", 60, None, 200)]
        assert client.put("/tariffs/premium", json=premium, headers=employee_headers).status_code == 200
        response = client.put(url, json=[long, short], headers=employee_headers)
        assert response.status_code == 200, response.text
        schedule = response.json()
        assert [row["name"] for row in schedule] == ["Short", "Long"]
        assert client.put(url, json=[short, long], headers=employee_headers).json() == schedule

        for duration, index, price in [(60, 0, "100"), (150, 0, "250"), (180, 1, "270"), (720, 1, "1080")]:
            quote = client.get(quote_url + str(duration), headers=client_headers).json()
            assert quote["tariff_id"] == schedule[index]["tariff_id"]
            assert Decimal(quote["total_price"]) == Decimal(price)
        for duration in (30, 75, 750):
            assert client.get(quote_url + str(duration), headers=client_headers).status_code == 422

        for invalid_schedule in (
            [short, tariff_terms("Gap", 181, None, 90)],
            [short, tariff_terms("Overlap", 179, None, 90)],
            [short, short, long],
            [short, tariff_terms("Invalid range", 180, 90, 90)],
            [short, tariff_terms("Decreasing total", 180, None, 80)],
            [tariff_terms("Ends before 720", 60, 720, 100)],
            [tariff_terms("Excessive total", 60, None, 100000)],
        ):
            assert client.put(url, json=invalid_schedule, headers=employee_headers).status_code == 422
            assert client.get(url, headers=client_headers).json() == schedule

        old_tariff_id = schedule[1]["tariff_id"]
        with engine.begin() as connection:
            booking_id, price = connection.exec_driver_sql(INSERT_BOOKING, (
                client_id, computer_id, old_tariff_id, "2030-01-01 10:00+00", "2030-01-01 13:00+00"
            )).one()
            connection.exec_driver_sql("INSERT INTO payments (booking_id, operation_type, amount, payment_method) VALUES (%s, 'payment', %s, 'card')", (booking_id, price))

        response = client.put(
            url, json=[short, tariff_terms("Long", 180, None, 95)], headers=employee_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()[0]["tariff_id"] == schedule[0]["tariff_id"]
        assert response.json()[1]["tariff_id"] != old_tariff_id
        assert len(client.get("/tariffs/premium", headers=client_headers).json()) == 1

    with engine.connect() as connection:
        assert connection.exec_driver_sql("""
            SELECT b.tariff_id, b.total_price, t.is_active
            FROM bookings AS b JOIN tariffs AS t USING (tariff_id)
            WHERE b.booking_id = %s
        """, (booking_id,)).one() == (old_tariff_id, Decimal("270"), False)


def test_concurrent_tariff_schedule_replacements(test_database):
    engine, upgrade = test_database
    upgrade()
    replace = "SELECT * FROM replace_tariff_schedule('standard', %s)"
    backend_pid = Queue()

    def compete():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            backend_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            connection.exec_driver_sql(replace, (Jsonb([tariff_terms("Second", 60, None, 110)]),))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as first:
            first.exec_driver_sql(replace, (Jsonb([tariff_terms("First", 60, None, 100)]),))
            result = executor.submit(compete)
            wait_for_lock(engine, backend_pid.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert connection.exec_driver_sql("""
            SELECT name, is_active FROM tariffs ORDER BY tariff_id
        """).all() == [("First", False), ("Second", True)]
