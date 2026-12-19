from datetime import datetime, timedelta, timezone
from decimal import Decimal

from test_bookings_api import bookings_api
from test_booking_transactions import reject, seed_database


def insert_history_booking(
    connection, ids, client_id, start, duration, paid_at, *, computer_id=None, tariff_id=None,
    walk_in=False, refunded_at=None, no_show=False,
):
    booking = connection.exec_driver_sql("""
        INSERT INTO bookings (
            client_id, computer_id, tariff_id, employee_id, booking_type, start_time, end_time, created_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING booking_id, total_price
    """, (
        client_id, computer_id or ids["standard"], tariff_id or ids["tariff"],
        ids["employee_id"] if walk_in else None, "walk_in" if walk_in else "online",
        start, start + timedelta(minutes=duration), paid_at,
    )).one()
    connection.exec_driver_sql("""
        INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
        VALUES (%s, 'payment', %s, 'card', %s)
    """, (booking.booking_id, booking.total_price, paid_at))
    if refunded_at is not None:
        connection.exec_driver_sql("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking.booking_id,))
        connection.exec_driver_sql("""
            INSERT INTO payments (booking_id, operation_type, amount, payment_method, created_at)
            VALUES (%s, 'refund', %s, 'card', %s)
        """, (booking.booking_id, booking.total_price, refunded_at))
    elif no_show:
        connection.exec_driver_sql("UPDATE bookings SET status='no_show' WHERE booking_id=%s", (booking.booking_id,))
    return booking.booking_id


def seed_report_history(engine, ids):
    day = datetime(2025, 1, 1, 21, tzinfo=timezone.utc)
    start = day + timedelta(days=5)
    with engine.begin() as connection:
        premium_tariff = connection.exec_driver_sql("""
            INSERT INTO tariffs (name, computer_class, min_duration_minutes, price_per_hour)
            VALUES ('Premium history', 'premium', 60, 200) RETURNING tariff_id
        """).scalar_one()
        first = insert_history_booking(connection, ids, ids["client_a_id"], start, 180, day)
        cancelled = insert_history_booking(
            connection, ids, ids["client_a_id"], start + timedelta(hours=4), 300,
            day + timedelta(hours=3), refunded_at=day + timedelta(days=2, hours=1),
        )
        walk_in = insert_history_booking(
            connection, ids, ids["walk_in_id"], day + timedelta(hours=23), 60,
            day + timedelta(hours=23), computer_id=ids["premium"], tariff_id=premium_tariff,
            walk_in=True, no_show=True,
        )
        for index, client_id in enumerate((ids["client_a_id"], ids["client_b_id"])):
            insert_history_booking(connection, ids, client_id, start + timedelta(days=1, hours=index),
                                   60, day + timedelta(days=3))
        connection.exec_driver_sql("UPDATE tariffs SET is_active=false WHERE tariff_id=%s", (ids["tariff"],))
        connection.exec_driver_sql("UPDATE computers SET computer_class='premium' WHERE computer_id=%s", (ids["standard"],))
    return first, cancelled, walk_in


def test_report_queries_and_refresh(bookings_api):
    engine, app_engine, ids, http, headers = bookings_api
    first, cancelled, walk_in = seed_report_history(engine, ids)
    actor = headers["employee"]
    period = {"date_from": "2025-01-02", "date_to": "2025-01-05"}
    history_url = f"/reports/client-history/{ids['client_a_id']}"

    response = http.get(history_url, params={"limit": 2, "offset": 1}, headers=actor)
    assert response.status_code == 200, response.text
    history = response.json()
    assert history["total"] == 3 and [b["booking_id"] for b in history["items"]] == [cancelled, first]
    detail = history["items"][0]
    assert detail["computer_class"] == "standard" and detail["inventory_number"] == "standard"
    assert detail["tariff_id"] == ids["tariff"] and detail["tariff_name"] == "Standard"
    assert Decimal(detail["total_price"]) == Decimal("500")
    assert Decimal(detail["paid_amount"]) == Decimal("500")
    assert Decimal(detail["refunded_amount"]) == Decimal("500") and Decimal(detail["net_amount"]) == 0
    assert detail["payment_id"] is not None and detail["refund_id"] is not None
    assert detail["paid_at"] is not None and detail["refunded_at"] is not None
    assert http.get(history_url, params={"offset": 99}, headers=actor).json()["total"] == 3
    assert http.get("/reports/client-history/999999", headers=actor).status_code == 404
    assert http.get(f"/reports/client-history/{ids['client_b_id']}", headers=actor).json()["total"] == 1

    response = http.get("/reports/client-ranking", params=period, headers=actor)
    assert response.status_code == 200, response.text
    ranking = response.json()
    assert [(row["client_id"], row["spending_rank"], Decimal(row["net_amount"])) for row in ranking] == [
        (ids["client_a_id"], 1, Decimal("300")), (ids["walk_in_id"], 2, Decimal("200")),
    ]
    assert Decimal(ranking[0]["paid_amount"]) == 800 and Decimal(ranking[0]["refunded_amount"]) == 500
    ties = http.get("/reports/client-ranking", params={
        "date_from": "2025-01-05", "date_to": "2025-01-06",
    }, headers=actor).json()
    assert [(row["client_id"], row["spending_rank"]) for row in ties] == [
        (ids["client_a_id"], 1), (ids["client_b_id"], 1),
    ]
    refund_only = http.get("/reports/client-ranking", params={
        "date_from": "2025-01-04", "date_to": "2025-01-05",
    }, headers=actor).json()
    assert len(refund_only) == 1 and Decimal(refund_only[0]["net_amount"]) == -500

    response = http.get("/reports/booking-statistics", params={
        "date_from": "2025-01-02", "date_to": "2025-01-09",
    }, headers=actor)
    assert response.status_code == 200, response.text
    assert {(row["computer_class"], row["booking_type"], row["status"]):
            (row["booking_count"], Decimal(row["total_price"])) for row in response.json()} == {
        ("standard", "online", "confirmed"): (3, Decimal("500")),
        ("standard", "online", "cancelled"): (1, Decimal("500")),
        ("premium", "walk_in", "no_show"): (1, Decimal("200")),
    }

    response = http.get("/reports/daily-revenue", params=period, headers=actor)
    assert response.status_code == 200, response.text
    assert all(Decimal(row["paid_amount"]) == 0 for row in response.json())
    assert http.post("/reports/daily-revenue/refresh", headers=actor).status_code == 204
    response = http.get("/reports/daily-revenue", params=period, headers=actor)
    assert response.status_code == 200, response.text
    daily = response.json()
    assert [row["revenue_date"] for row in daily] == ["2025-01-02", "2025-01-03", "2025-01-04"]
    assert [Decimal(row["paid_amount"]) for row in daily] == [1000, 0, 0]
    assert [Decimal(row["refunded_amount"]) for row in daily] == [0, 0, 500]
    assert [Decimal(row["net_amount"]) for row in daily] == [1000, 0, -500]
    assert [row["paid_booking_count"] for row in daily] == [3, 0, 0]
    assert Decimal(daily[0]["average_paid_check"]) == Decimal("333.33")
    assert daily[0]["previous_net_amount"] is None and daily[0]["net_change"] is None
    assert daily[1]["average_paid_check"] is None and Decimal(daily[1]["net_change_percent"]) == -100
    assert Decimal(daily[2]["net_change"]) == -500 and daily[2]["net_change_percent"] is None
    assert [Decimal(row["cumulative_net_amount"]) for row in daily] == [1000, 1000, 500]
    assert http.post("/reports/daily-revenue/refresh", headers=actor).status_code == 204
    assert http.get("/reports/daily-revenue", params=period, headers=actor).json() == daily

    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM v_booking_details").scalar_one() == 5
        assert connection.exec_driver_sql("SELECT count(*) FROM payments").scalar_one() == 6
        assert connection.exec_driver_sql("SELECT SUM(net_amount) FROM mv_daily_revenue").scalar_one() == 700
    with app_engine.connect() as connection:
        reject(connection, "SELECT * FROM v_booking_details", "42501")
        reject(connection, "SELECT * FROM mv_daily_revenue", "42501")
        reject(connection, "REFRESH MATERIALIZED VIEW mv_daily_revenue", "42501")
        reject(connection, "SELECT * FROM bookings", "42501")
        reject(connection, "SELECT * FROM payments", "42501")
        reject(connection, "SELECT * FROM read_client_booking_history(%s,%s)", "42501",
               (ids["client_a"], ids["client_a_id"]))
        for function in ("rank_clients_by_spending", "read_booking_statistics", "read_daily_revenue"):
            reject(connection, f"SELECT * FROM {function}(%s, DATE '2025-01-02', DATE '2025-01-05')",
                   "42501", (ids["client_a"],))
            reject(connection, f"SELECT * FROM {function}(%s, DATE '2025-01-02', DATE '2025-01-02')",
                   "22023", (ids["employee"],))
        reject(connection, "SELECT refresh_daily_revenue(%s)", "42501", (ids["client_a"],))


def test_report_api_access_and_empty_period(bookings_api):
    _, _, ids, http, headers = bookings_api
    period = {"date_from": "2025-01-02", "date_to": "2025-01-04"}
    actor = headers["employee"]
    history_url = f"/reports/client-history/{ids['client_a_id']}"
    assert http.get(history_url, headers=actor).json() == {"items": [], "total": 0, "limit": 20, "offset": 0}
    assert http.get(history_url, params={"limit": 0}, headers=actor).status_code == 422
    assert http.get(history_url).status_code == 401
    assert http.get(history_url, headers=headers["client_a"]).status_code == 403

    for path in ("/reports/client-ranking", "/reports/booking-statistics", "/reports/daily-revenue"):
        assert http.get(path, params=period).status_code == 401
        assert http.get(path, params=period, headers=headers["client_a"]).status_code == 403
        for invalid in ({}, {"date_from": "invalid", "date_to": "2025-01-04"},
                        {"date_from": "2025-01-04", "date_to": "2025-01-04"},
                        {"date_from": "2025-01-05", "date_to": "2025-01-04"},
                        {**period, "actor_id": ids["employee"]}):
            assert http.get(path, params=invalid, headers=actor).status_code == 422
        response = http.get(path, params=period, headers=actor)
        assert response.status_code == 200, response.text
        if path == "/reports/daily-revenue":
            assert len(response.json()) == 2
            assert all(Decimal(row["net_amount"]) == 0 for row in response.json())
        else:
            assert response.json() == []

    assert http.post("/reports/daily-revenue/refresh").status_code == 401
    assert http.post("/reports/daily-revenue/refresh", headers=headers["client_a"]).status_code == 403
    assert http.post("/reports/daily-revenue/refresh", headers=actor).status_code == 204


def test_financial_report_migration_populates_existing_history(test_database):
    engine, upgrade = test_database
    upgrade("0015_club_accounts")
    ids = seed_database(engine)
    seed_report_history(engine, ids)
    upgrade("0017_operational_reports")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT to_regclass('ix_bookings_client_history')").scalar_one() is None
        history = connection.exec_driver_sql("SELECT * FROM v_booking_details ORDER BY booking_id").all()
        revenue = connection.exec_driver_sql("SELECT * FROM mv_daily_revenue ORDER BY revenue_date").all()

    upgrade()
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT to_regclass('ix_bookings_client_history')").scalar_one() is not None
        assert connection.exec_driver_sql("SELECT * FROM v_booking_details ORDER BY booking_id").all() == history
        assert connection.exec_driver_sql("SELECT * FROM mv_daily_revenue ORDER BY revenue_date").all() == revenue
        assert connection.exec_driver_sql("SELECT count(*) FROM bookings").scalar_one() == 5
        assert connection.exec_driver_sql("SELECT count(*) FROM payments").scalar_one() == 6
        assert connection.exec_driver_sql("SELECT SUM(net_amount) FROM mv_daily_revenue").scalar_one() == 700
