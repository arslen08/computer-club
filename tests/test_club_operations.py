from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from queue import Queue

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.auth.registration import register_client
from app.core.database import get_app_database_url
from app.core.security import verify_password
from scripts.configure_app_role import configure_app_role
from test_booking_lifecycle import insert_paid_booking
from test_booking_transactions import CREATE_BOOKING, counts, reject, seed_database, wait_for_lock


REPORT = "SELECT * FROM report_maintenance(%s, %s, %s)"
CLOSE = "SELECT * FROM close_maintenance(%s, %s)"
BAN = "SELECT * FROM ban_client(%s, %s, %s, %s)"
LIFT = "SELECT * FROM lift_client_ban(%s, %s)"


@pytest.fixture
def club_database(test_database, monkeypatch):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    monkeypatch.setenv("POSTGRES_DB", engine.url.database)
    configure_app_role()
    app_engine = create_engine(get_app_database_url())
    try:
        yield engine, app_engine, ids
    finally:
        app_engine.dispose()


def create_walk_in(connection, ids, start):
    return connection.exec_driver_sql(
        CREATE_BOOKING, (ids["employee"], ids["walk_in_id"], ids["standard"], start, 60, "cash")
    ).mappings().one()


def booking_outcome(connection, booking_id):
    return connection.exec_driver_sql("""
        SELECT b.status, refund.amount, refund.payment_method
        FROM bookings AS b
        LEFT JOIN payments AS refund ON refund.booking_id = b.booking_id AND refund.operation_type = 'refund'
        WHERE b.booking_id = %s
    """, (booking_id,)).one()


def test_client_registration_persists_argon2id_and_rolls_back_duplicate_phone(club_database):
    engine, app_engine, _ = club_database
    client = {"full_name": "Test client", "email": "new@example.test", "phone": "+10000000010"}
    password = "registration-test-password"
    with app_engine.begin() as connection:
        profile = register_client(connection, username="new-client", password=password, **client)
        with pytest.raises(DBAPIError) as error, connection.begin_nested():
            register_client(connection, username="duplicate-phone", password=password, **client)
        assert error.value.orig.sqlstate == "23505"

        reject(connection, "SELECT register_client(%s, %s, %s, %s, %s)", "23514",
               ("plain-password", password, "Test", "other@example.test", "+10000000011"))

    with engine.connect() as connection:
        user = connection.exec_driver_sql("""
            SELECT u.username, u.role, u.password_hash
            FROM users AS u JOIN clients AS c USING (user_id) WHERE c.client_id = %s
        """, (profile["client_id"],)).one()
        assert (user.username, user.role) == ("new-client", "client")
        assert user.password_hash.startswith("$argon2id$") and verify_password(password, user.password_hash)
        assert connection.exec_driver_sql(
            "SELECT username FROM users WHERE username IN ('duplicate-phone', 'plain-password')"
        ).first() is None


def test_repair_refunds_current_and_future_bookings_and_keeps_history(club_database):
    engine, app_engine, ids = club_database
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with engine.begin() as connection:
        ended = insert_paid_booking(connection, ids, future - timedelta(days=2))
        current = insert_paid_booking(connection, ids, datetime.now(timezone.utc) - timedelta(minutes=10))
    with app_engine.begin() as connection:
        upcoming = create_walk_in(connection, ids, future)
        reject(connection, REPORT, "42501", (ids["client_a"], ids["standard"], "No display"))
        repair = connection.exec_driver_sql(
            REPORT, (ids["employee"], ids["standard"], "No display")
        ).mappings().one()
        assert repair["employee_id"] == ids["employee_id"] and repair["status"] == "open"
        reject(connection, REPORT, "23505", (ids["employee"], ids["standard"], "No audio"))
        reject(connection, CREATE_BOOKING, "23514", (
            ids["employee"], ids["walk_in_id"], ids["standard"], future, 60, "cash"
        ))

    with engine.connect() as connection:
        assert booking_outcome(connection, ended["booking_id"]) == ("confirmed", None, None)
        assert booking_outcome(connection, current["booking_id"]) == ("cancelled", Decimal("200"), "card")
        assert booking_outcome(connection, upcoming["booking_id"]) == ("cancelled", Decimal("100"), "cash")
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM audit_log
            WHERE table_name = 'payments' AND new_data->>'operation_type' = 'refund' AND user_id = %s
        """, (ids["employee"],)).scalar_one() == 2

    with app_engine.begin() as connection:
        closed = connection.exec_driver_sql(CLOSE, (ids["employee"], repair["maintenance_id"])).mappings().one()
        assert closed["status"] == "resolved" and closed["resolved_at"] >= repair["reported_at"]
        reject(connection, CLOSE, "23514", (ids["employee"], repair["maintenance_id"]))
        assert create_walk_in(connection, ids, future)["status"] == "confirmed"


def test_finite_ban_for_walk_in_refunds_only_future_bookings_in_its_period(club_database):
    engine, app_engine, ids = club_database
    future = datetime.now(timezone.utc) + timedelta(days=1)
    banned_until = future + timedelta(hours=5)
    actor = ids["employee"]
    client = ids["walk_in_id"]
    with app_engine.begin() as connection:
        current = create_walk_in(connection, ids, None)
        affected = create_walk_in(connection, ids, future)
        after = create_walk_in(connection, ids, banned_until)
        reject(connection, BAN, "23514", (actor, client, "Past ending", future - timedelta(days=2)))
        ban = connection.exec_driver_sql(BAN, (actor, client, "House rules", banned_until)).mappings().one()
        assert ban["banned_until"] == banned_until and ban["employee_id"] == ids["employee_id"]
        reject(connection, BAN, "23514", (actor, client, "Duplicate ban", None))
        reject(connection, CREATE_BOOKING, "23514", (actor, client, ids["standard"], future, 60, "cash"))
        reject(connection, LIFT, "42501", (ids["client_a"], ban["ban_id"]))

    with engine.connect() as connection:
        assert booking_outcome(connection, current["booking_id"]) == ("confirmed", None, None)
        assert booking_outcome(connection, affected["booking_id"]) == ("cancelled", Decimal("100"), "cash")
        assert booking_outcome(connection, after["booking_id"]) == ("confirmed", None, None)

    with app_engine.begin() as connection:
        lifted = connection.exec_driver_sql(LIFT, (actor, ban["ban_id"])).mappings().one()
        assert ban["banned_at"] < lifted["banned_until"] < banned_until
        reject(connection, LIFT, "23514", (actor, ban["ban_id"]))
        assert create_walk_in(connection, ids, future)["status"] == "confirmed"

    with engine.connect() as connection:
        assert booking_outcome(connection, affected["booking_id"]) == ("cancelled", Decimal("100"), "cash")


@pytest.mark.parametrize("operation", ["repair", "ban"])
def test_failed_second_refund_rolls_back_entire_operation(club_database, operation):
    engine, app_engine, ids = club_database
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with app_engine.begin() as connection:
        first = create_walk_in(connection, ids, future)
        second = create_walk_in(connection, ids, future + timedelta(hours=2))
    with engine.begin() as connection:
        original_counts = counts(connection)
        connection.exec_driver_sql("""
            CREATE FUNCTION refuse_refund() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.booking_id::TEXT = TG_ARGV[0] THEN
                    RAISE EXCEPTION 'Refund failed in test' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        connection.exec_driver_sql(f"""
            CREATE TRIGGER refuse_refund BEFORE INSERT ON payments FOR EACH ROW
            WHEN (NEW.operation_type = 'refund') EXECUTE FUNCTION refuse_refund('{second['booking_id']}')
        """)

    with app_engine.begin() as connection:
        with pytest.raises(DBAPIError, match="Refund failed in test") as error, connection.begin_nested():
            if operation == "repair":
                connection.exec_driver_sql(REPORT, (ids["employee"], ids["standard"], "Broken equipment"))
            else:
                connection.exec_driver_sql(BAN, (ids["employee"], ids["walk_in_id"], "House rules", None))
        assert error.value.orig.sqlstate == "23514"

    with engine.connect() as connection:
        assert counts(connection) == original_counts
        assert connection.exec_driver_sql("SELECT count(*) FROM maintenance").scalar_one() == 0
        assert connection.exec_driver_sql("SELECT count(*) FROM client_bans").scalar_one() == 0
        for booking in (first, second):
            assert booking_outcome(connection, booking["booking_id"]) == ("confirmed", None, None)


@pytest.mark.parametrize("operation", ["repair", "ban"])
def test_operation_waits_for_booking_and_refunds_it_after_commit(club_database, operation):
    engine, app_engine, ids = club_database
    backend_pid = Queue()

    def run_operation():
        with app_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            backend_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            if operation == "repair":
                connection.exec_driver_sql(REPORT, (ids["employee"], ids["standard"], "Broken equipment"))
            else:
                connection.exec_driver_sql(BAN, (ids["employee"], ids["walk_in_id"], "House rules", None))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with app_engine.begin() as connection:
            booking = create_walk_in(connection, ids, datetime.now(timezone.utc) + timedelta(days=1))
            result = executor.submit(run_operation)
            wait_for_lock(engine, backend_pid.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert booking_outcome(connection, booking["booking_id"]) == ("cancelled", Decimal("100"), "cash")


@pytest.mark.parametrize("first_operation", ["repair", "ban"])
def test_concurrent_repair_and_ban_refund_the_same_booking_once(club_database, first_operation):
    engine, app_engine, ids = club_database
    operations = {
        "repair": (REPORT, (ids["employee"], ids["standard"], "Broken mouse")),
        "ban": (BAN, (ids["employee"], ids["walk_in_id"], "House rules", None)),
    }
    second_operation = "ban" if first_operation == "repair" else "repair"
    with app_engine.begin() as connection:
        booking = create_walk_in(connection, ids, datetime.now(timezone.utc) + timedelta(days=1))
    backend_pid = Queue()

    def run_second():
        with app_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            backend_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            connection.exec_driver_sql(*operations[second_operation])

    with ThreadPoolExecutor(max_workers=1) as executor:
        with app_engine.begin() as connection:
            connection.exec_driver_sql(*operations[first_operation])
            result = executor.submit(run_second)
            wait_for_lock(engine, backend_pid.get(timeout=5))
        result.result(timeout=12)

    with engine.connect() as connection:
        assert booking_outcome(connection, booking["booking_id"]) == ("cancelled", Decimal("100"), "cash")
        assert counts(connection) == (1, 2, 4)
        assert connection.exec_driver_sql("SELECT count(*) FROM maintenance WHERE status = 'open'").scalar_one() == 1
        assert connection.exec_driver_sql("SELECT count(*) FROM v_active_client_bans").scalar_one() == 1
