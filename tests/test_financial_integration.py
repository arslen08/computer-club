from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from queue import Queue

import pytest

from test_booking_lifecycle import MARK_NO_SHOW, insert_paid_booking
from test_booking_transactions import (
    CANCEL_BOOKING, CREATE_BOOKING, INSERT_PAYMENT, booking_parameters,
    counts, future_start, reject, wait_for_lock,
)
from test_bookings_api import bookings_api
from test_club_operations import club_database
from test_financial_reports import insert_history_booking


REFRESH = "SELECT refresh_daily_revenue(%s)"


def test_waiting_booking_succeeds_after_first_transaction_rolls_back(club_database):
    engine, app_engine, ids = club_database
    start = future_start()
    backend = Queue()

    def compete():
        with app_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            return connection.exec_driver_sql(
                CREATE_BOOKING, booking_parameters(ids, start, actor="client_b", method="sbp"),
            ).mappings().one()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with app_engine.connect() as first:
            abandoned = first.exec_driver_sql(CREATE_BOOKING, booking_parameters(ids, start)).mappings().one()
            result = executor.submit(compete)
            wait_for_lock(engine, backend.get(timeout=5))
            with engine.connect() as observer:
                assert counts(observer) == (0, 0, 0)
            first.rollback()
        winner = result.result(timeout=12)

    assert winner["booking_id"] != abandoned["booking_id"]
    assert winner["client_id"] == ids["client_b_id"]
    with engine.connect() as connection:
        assert counts(connection) == (1, 1, 2)
        assert connection.exec_driver_sql("""
            SELECT booking_id, operation_type, amount, payment_method FROM payments
        """).one() == (winner["booking_id"], "payment", Decimal("200"), "sbp")
        assert connection.exec_driver_sql("SELECT DISTINCT user_id FROM audit_log").scalars().all() == [ids["client_b"]]


@pytest.mark.parametrize("commit_cancellation", [True, False], ids=["commit", "rollback"])
def test_waiting_booking_observes_cancellation_outcome(club_database, commit_cancellation):
    engine, app_engine, ids = club_database
    start = future_start()
    with app_engine.begin() as connection:
        original = connection.exec_driver_sql(
            CREATE_BOOKING, booking_parameters(ids, start),
        ).mappings().one()
    backend = Queue()
    parameters = booking_parameters(ids, start, actor="client_b", method="sbp")

    def compete():
        with app_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            if commit_cancellation:
                return connection.exec_driver_sql(CREATE_BOOKING, parameters).mappings().one()
            reject(connection, CREATE_BOOKING, "23P01", parameters)
            return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        with app_engine.connect() as first:
            first.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], original["booking_id"]))
            result = executor.submit(compete)
            wait_for_lock(engine, backend.get(timeout=5))
            with engine.connect() as observer:
                assert counts(observer) == (1, 1, 2)
            if commit_cancellation:
                first.commit()
            else:
                first.rollback()
        replacement = result.result(timeout=12)

    with engine.connect() as connection:
        rows = connection.exec_driver_sql("""
            SELECT booking_id, status, paid_amount, refunded_amount, net_amount
            FROM v_booking_details ORDER BY booking_id
        """).all()
        if commit_cancellation:
            assert counts(connection) == (2, 3, 6)
            assert replacement["client_id"] == ids["client_b_id"]
            assert rows == [
                (original["booking_id"], "cancelled", Decimal("200"), Decimal("200"), Decimal("0")),
                (replacement["booking_id"], "confirmed", Decimal("200"), Decimal("0"), Decimal("200")),
            ]
        else:
            assert replacement is None and counts(connection) == (1, 1, 2)
            assert rows == [(original["booking_id"], "confirmed", Decimal("200"), Decimal("0"), Decimal("200"))]


def revenue_totals(connection, employee, period):
    return connection.exec_driver_sql("""
        SELECT sum(paid_amount), sum(refunded_amount), sum(net_amount), sum(paid_booking_count)
        FROM read_daily_revenue(%s, %s, %s)
    """, (employee, *period)).one()


@pytest.mark.parametrize("commit_cancellation", [True, False], ids=["commit", "rollback"])
def test_concurrent_revenue_refresh_preserves_committed_snapshot(club_database, commit_cancellation):
    engine, app_engine, ids = club_database
    employee = ids["employee"]
    with app_engine.begin() as connection:
        original = connection.exec_driver_sql(
            CREATE_BOOKING, booking_parameters(ids, future_start()),
        ).mappings().one()
        day = connection.exec_driver_sql("SELECT (clock_timestamp() AT TIME ZONE 'Europe/Moscow')::DATE").scalar_one()
        connection.exec_driver_sql(REFRESH, (employee,))
    period = (day - timedelta(days=1), day + timedelta(days=2))
    before = (Decimal("200"), Decimal("0"), Decimal("200"), 1)
    after = (Decimal("200"), Decimal("200"), Decimal("0"), 1) if commit_cancellation else before
    backend = Queue()

    def refresh_again():
        with app_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            backend.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            connection.exec_driver_sql(REFRESH, (employee,))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with app_engine.connect() as first:
            assert revenue_totals(first, employee, period) == before
            first.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], original["booking_id"]))
            first.exec_driver_sql(REFRESH, (employee,))
            assert revenue_totals(first, employee, period) == (Decimal("200"), Decimal("200"), Decimal("0"), 1)

            with app_engine.begin() as reader:
                reader.exec_driver_sql("SET LOCAL statement_timeout='5s'")
                assert revenue_totals(reader, employee, period) == before
                assert reader.exec_driver_sql("""
                    SELECT status, refunded_amount FROM read_client_booking_history(%s, %s)
                """, (employee, ids["client_a_id"])).one() == ("confirmed", Decimal("0"))
                assert reader.exec_driver_sql("""
                    SELECT net_amount FROM rank_clients_by_spending(%s, %s, %s)
                """, (employee, *period)).scalar_one() == Decimal("200")

            result = executor.submit(refresh_again)
            wait_for_lock(engine, backend.get(timeout=5))
            if commit_cancellation:
                first.commit()
            else:
                first.rollback()
        result.result(timeout=12)

    with app_engine.begin() as reader:
        assert revenue_totals(reader, employee, period) == after
        assert reader.exec_driver_sql("""
            SELECT net_amount FROM rank_clients_by_spending(%s, %s, %s)
        """, (employee, *period)).scalar_one() == after[2]
    with engine.connect() as connection:
        assert counts(connection) == ((1, 2, 4) if commit_cancellation else (1, 1, 2))


def test_financial_operation_timestamps_follow_operations_not_transaction_start(club_database):
    engine, app_engine, ids = club_database
    with app_engine.begin() as older:
        older_start = older.exec_driver_sql("SELECT transaction_timestamp()").scalar_one()
        with app_engine.begin() as newer:
            payment_start = newer.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
            original = newer.exec_driver_sql(
                CREATE_BOOKING, booking_parameters(ids, future_start()),
            ).mappings().one()
        refund_start = older.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        assert older_start < payment_start <= refund_start
        older.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], original["booking_id"]))
        second_start = older.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        second = older.exec_driver_sql(
            CREATE_BOOKING, booking_parameters(ids, future_start() + timedelta(days=1), actor="client_b"),
        ).mappings().one()

    with engine.connect() as connection:
        timestamps = connection.exec_driver_sql("""
            SELECT p.created_at, r.created_at, b.created_at
            FROM bookings AS b
            JOIN payments AS p ON p.booking_id=b.booking_id AND p.operation_type='payment'
            JOIN payments AS r ON r.booking_id=b.booking_id AND r.operation_type='refund'
            WHERE b.booking_id=%s
        """, (original["booking_id"],)).one()
        paid_at, refunded_at, created_at = timestamps
        assert refunded_at >= refund_start >= paid_at
        assert paid_at == created_at and paid_at >= payment_start
        assert connection.exec_driver_sql("""
            SELECT b.created_at, p.created_at FROM bookings AS b JOIN payments AS p USING (booking_id)
            WHERE b.booking_id=%s
        """, (second["booking_id"],)).one() == (second["created_at"], second["created_at"])
        assert second["created_at"] >= second_start
        assert connection.exec_driver_sql("""
            SELECT min(created_at) FROM audit_log WHERE table_name='bookings' AND record_id=%s AND action='UPDATE'
        """, (original["booking_id"],)).scalar_one() >= refund_start


def test_financial_dml_and_terminal_state_guards(club_database):
    engine, app_engine, ids = club_database
    start = future_start()
    with engine.begin() as connection:
        booking_id = connection.exec_driver_sql("""
            INSERT INTO bookings (client_id, computer_id, tariff_id, booking_type, start_time, end_time)
            VALUES (%s, %s, %s, 'online', %s, %s) RETURNING booking_id
        """, (ids["client_a_id"], ids["standard"], ids["tariff"], start, start + timedelta(hours=2))).scalar_one()
        for amount in (Decimal("199.99"), Decimal("0"), Decimal("-200"), Decimal("NaN")):
            reject(connection, INSERT_PAYMENT, "23514", (booking_id, "payment", amount, "card"))
        reject(connection, INSERT_PAYMENT, "23514", (booking_id, "payment", 200, "invalid"))
        reject(connection, """
            INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
            SELECT booking_id, 'payment', total_price, 'card', created_at - INTERVAL '1 second'
            FROM bookings WHERE booking_id=%s
        """, "23514", (booking_id,))
        reject(connection, """
            INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
            VALUES (%s, 'payment', 200, 'card', 'infinity'::TIMESTAMPTZ)
        """, "23514", (booking_id,))
        assert counts(connection) == (1, 0, 1)
        connection.exec_driver_sql(INSERT_PAYMENT, (booking_id, "payment", 200, "card"))
        reject(connection, "UPDATE bookings SET total_price=1 WHERE booking_id=%s", "23514", (booking_id,))
        reject(connection, "UPDATE bookings SET client_id=%s WHERE booking_id=%s", "23514", (ids["client_b_id"], booking_id))
        reject(connection, "UPDATE bookings SET created_at=created_at - INTERVAL '1 day' WHERE booking_id=%s",
               "23514", (booking_id,))
        reject(connection, "DELETE FROM bookings WHERE booking_id=%s", "23001", (booking_id,))
        assert counts(connection) == (1, 1, 2)

    with engine.connect() as connection:
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
        reject(connection, """
            INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
            SELECT booking_id, 'refund', amount, payment_method, created_at - INTERVAL '1 second'
            FROM payments WHERE booking_id=%s AND operation_type='payment'
        """, "23514", (booking_id,))
        reject(connection, """
            INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
            VALUES (%s, 'refund', 200, 'card', 'infinity'::TIMESTAMPTZ)
        """, "23514", (booking_id,))
        connection.rollback()

    with app_engine.begin() as connection:
        for statement in (
            "INSERT INTO bookings (client_id) VALUES (1)",
            "UPDATE bookings SET status='cancelled'",
            "DELETE FROM bookings",
            "INSERT INTO payments (booking_id) VALUES (1)",
            "UPDATE payments SET amount=0",
            "DELETE FROM payments",
            "SELECT * FROM audit_log",
            "INSERT INTO audit_log (table_name) VALUES ('payments')",
            "UPDATE audit_log SET action='DELETE'",
            "DELETE FROM audit_log",
        ):
            reject(connection, statement, "42501")
        connection.exec_driver_sql(CANCEL_BOOKING, (ids["client_a"], booking_id))

    with engine.begin() as connection:
        reject(connection, INSERT_PAYMENT, "23505", (booking_id, "refund", 200, "card"))
        reject(connection, "UPDATE payments SET amount=1 WHERE booking_id=%s AND operation_type='refund'",
               "23514", (booking_id,))
        reject(connection, "DELETE FROM payments WHERE booking_id=%s AND operation_type='refund'",
               "23514", (booking_id,))
        reject(connection, "UPDATE bookings SET status='no_show' WHERE booking_id=%s", "23514", (booking_id,))
        assert counts(connection) == (1, 2, 4)
        missed = insert_paid_booking(connection, ids, datetime.now(timezone.utc) - timedelta(minutes=30))
        missed_id = missed["booking_id"]

    with app_engine.begin() as connection:
        connection.exec_driver_sql(MARK_NO_SHOW, (ids["employee"], missed_id))
    with engine.begin() as connection:
        reject(connection, INSERT_PAYMENT, "23514", (missed_id, "refund", 200, "card"))
        reject(connection, "UPDATE bookings SET status='cancelled' WHERE booking_id=%s", "23514", (missed_id,))
        assert counts(connection) == (2, 3, 7)
        assert connection.exec_driver_sql("""
            SELECT status, paid_amount, refunded_amount, net_amount FROM v_booking_details ORDER BY booking_id
        """).all() == [
            ("cancelled", Decimal("200"), Decimal("200"), Decimal("0")),
            ("no_show", Decimal("200"), Decimal("0"), Decimal("200")),
        ]


def test_financial_report_boundaries_rank_gaps_and_history_ties(bookings_api):
    engine, _, ids, http, headers = bookings_api
    day = datetime(2025, 2, 9, 21, tzinfo=timezone.utc)
    next_day = day + timedelta(days=1)
    shared_start = day + timedelta(days=2, hours=10)
    end = day + timedelta(days=3)
    with engine.begin() as connection:
        previous = insert_history_booking(
            connection, ids, ids["client_a_id"], shared_start, 300,
            day - timedelta(seconds=1), refunded_at=day,
        )
        replacement = insert_history_booking(
            connection, ids, ids["client_a_id"], shared_start, 180, next_day,
        )
        insert_history_booking(
            connection, ids, ids["client_b_id"], shared_start + timedelta(hours=3), 120, next_day,
        )
        insert_history_booking(
            connection, ids, ids["client_b_id"], shared_start + timedelta(hours=5), 60,
            next_day + timedelta(hours=1), refunded_at=next_day + timedelta(hours=2),
        )
        insert_history_booking(
            connection, ids, ids["walk_in_id"], shared_start + timedelta(hours=6), 120,
            next_day + timedelta(hours=3), walk_in=True,
        )
        insert_history_booking(connection, ids, ids["client_b_id"], end + timedelta(hours=4), 60, end)

    actor = headers["employee"]
    period = {"date_from": "2025-02-10", "date_to": "2025-02-13"}
    history_url = f"/reports/client-history/{ids['client_a_id']}"
    for offset, expected in enumerate((replacement, previous)):
        response = http.get(history_url, params={"limit": 1, "offset": offset}, headers=actor)
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 2 and response.json()["items"][0]["booking_id"] == expected

    response = http.get("/reports/client-ranking", params=period, headers=actor)
    assert response.status_code == 200, response.text
    assert [(row["client_id"], row["spending_rank"], Decimal(row["net_amount"])) for row in response.json()] == [
        (ids["client_b_id"], 1, Decimal("200")),
        (ids["walk_in_id"], 1, Decimal("200")),
        (ids["client_a_id"], 3, Decimal("-200")),
    ]
    response = http.get("/reports/booking-statistics", params=period, headers=actor)
    assert response.status_code == 200, response.text
    assert {(row["booking_type"], row["status"]): (row["booking_count"], Decimal(row["total_price"]))
            for row in response.json()} == {
        ("online", "confirmed"): (2, Decimal("500")),
        ("online", "cancelled"): (2, Decimal("600")),
        ("walk_in", "confirmed"): (1, Decimal("200")),
    }
    assert http.post("/reports/daily-revenue/refresh", headers=actor).status_code == 204
    response = http.get("/reports/daily-revenue", params=period, headers=actor)
    assert response.status_code == 200, response.text
    daily = response.json()
    assert [row["revenue_date"] for row in daily] == ["2025-02-10", "2025-02-11", "2025-02-12"]
    assert [Decimal(row["net_amount"]) for row in daily] == [-500, 700, 0]
    assert [Decimal(row["paid_amount"]) for row in daily] == [0, 800, 0]
    assert [Decimal(row["refunded_amount"]) for row in daily] == [500, 100, 0]
    assert [row["paid_booking_count"] for row in daily] == [0, 4, 0]
    assert daily[0]["average_paid_check"] is None and Decimal(daily[1]["average_paid_check"]) == 200
    assert Decimal(daily[1]["net_change"]) == 1200
    assert Decimal(daily[1]["net_change_percent"]) == 240
    assert Decimal(daily[2]["net_change_percent"]) == -100
    assert [Decimal(row["cumulative_net_amount"]) for row in daily] == [-500, 200, 200]
