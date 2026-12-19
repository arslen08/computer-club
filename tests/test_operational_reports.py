from datetime import datetime, timedelta, timezone
from decimal import Decimal

from test_booking_transactions import reject
from test_bookings_api import bookings_api
from test_financial_reports import insert_history_booking


PERIOD = {"date_from": "2025-01-02", "date_to": "2025-01-03"}
PERIOD_START = datetime(2025, 1, 1, 21, tzinfo=timezone.utc)
PERIOD_END = PERIOD_START + timedelta(days=1)


def test_available_computers_respect_intervals_repairs_and_class(bookings_api):
    engine, app_engine, ids, http, headers = bookings_api
    booked_start = PERIOD_START + timedelta(hours=5)
    long_booking_start = booked_start + timedelta(days=2)
    customer = ids["client_a_id"]
    with engine.begin() as connection:
        paid_at = booked_start - timedelta(days=1)
        insert_history_booking(connection, ids, customer, booked_start, 120, paid_at)
        insert_history_booking(connection, ids, customer, booked_start + timedelta(hours=2), 60,
                               paid_at, refunded_at=paid_at + timedelta(hours=1))
        insert_history_booking(connection, ids, customer, booked_start + timedelta(hours=3), 60,
                               paid_at, no_show=True)
        insert_history_booking(connection, ids, customer, long_booking_start, 1440, paid_at)
        repair_id = connection.exec_driver_sql("""
            INSERT INTO maintenance (computer_id, employee_id, description)
            VALUES (%s, %s, 'Display failure') RETURNING maintenance_id
        """, (ids["premium"], ids["employee_id"])).scalar_one()

    url = "/computers/available"

    def available(start, end, **filters):
        result = http.get(url, params={"start_time": start.isoformat(), "end_time": end.isoformat(), **filters},
                          headers=headers["client_a"])
        assert result.status_code == 200, result.text
        return result.json()

    assert http.get(url).status_code == 401
    assert http.get(url, params={"start_time": "2025-01-02T10:00", "end_time": booked_start.isoformat()},
                    headers=headers["client_a"]).status_code == 422
    assert available(booked_start, booked_start + timedelta(hours=1)) == []
    adjacent = available(booked_start - timedelta(hours=1), booked_start)
    assert [(row["computer_id"], row["cpu"], row["ram_gb"]) for row in adjacent] == [(ids["standard"], "CPU", 16)]
    for hours in (2, 3):
        assert available(booked_start + timedelta(hours=hours), booked_start + timedelta(hours=hours + 1)) == adjacent
    assert available(long_booking_start + timedelta(hours=20), long_booking_start + timedelta(hours=21)) == []
    assert available(long_booking_start + timedelta(days=1), long_booking_start + timedelta(days=1, hours=1)) == adjacent
    assert available(booked_start - timedelta(hours=1), booked_start, computer_class="premium") == []
    assert http.post(f"/maintenance/{repair_id}/close", headers=headers["employee"]).status_code == 200
    after_repair = available(booked_start, booked_start + timedelta(hours=1), computer_class="premium")
    assert [row["computer_id"] for row in after_repair] == [ids["premium"]]
    with app_engine.connect() as connection:
        reject(connection, "SELECT * FROM get_available_computers(%s, %s)", "22023", (booked_start, booked_start))


def test_active_bans_view_and_report_exclude_future_and_expired_rows(bookings_api):
    engine, app_engine, ids, http, headers = bookings_api
    now = datetime.now(timezone.utc)
    day = timedelta(days=1)
    with engine.begin() as connection:
        for client, reason, start, end in (
            (ids["walk_in_id"], "Permanent", now - day, None),
            (ids["client_a_id"], "Temporary", now - 2 * day, now + day),
            (ids["client_a_id"], "Expired", now - 3 * day, now - 2 * day),
            (ids["client_b_id"], "Scheduled", now + day, now + 2 * day),
        ):
            connection.exec_driver_sql("""
                INSERT INTO client_bans (client_id, employee_id, reason, banned_at, banned_until)
                VALUES (%s, %s, %s, %s, %s)
            """, (client, ids["employee_id"], reason, start, end))

    with app_engine.connect() as connection:
        assert connection.exec_driver_sql("""
            SELECT reason, client_name, employee_name FROM v_active_client_bans ORDER BY banned_at DESC
        """).all() == [("Permanent", "Walk in", "Employee"), ("Temporary", "client_a", "Employee")]

    url = "/reports/active-client-bans"
    assert http.get(url).status_code == 401
    assert http.get(url, headers=headers["client_a"]).status_code == 403
    first = http.get(url, params={"limit": 1}, headers=headers["employee"]).json()
    assert first["total"] == 2 and first["items"][0]["banned_until"] is None
    assert first["items"][0]["client_phone"] == "+10000000003"
    second = http.get(url, params={"client_id": ids["client_a_id"]}, headers=headers["employee"]).json()
    assert second["total"] == 1 and second["items"][0]["reason"] == "Temporary"
    assert http.get(url, params={"offset": 10}, headers=headers["employee"]).json()["total"] == 2


def test_repeated_maintenance_counts_reports_inside_local_day(bookings_api):
    engine, _, ids, http, headers = bookings_api
    last_incident = PERIOD_END - timedelta(minutes=1)
    with engine.begin() as connection:
        for computer, reported, status in (
            (ids["standard"], PERIOD_START - timedelta(seconds=1), "resolved"),
            (ids["standard"], PERIOD_START, "resolved"),
            (ids["standard"], last_incident, "open"),
            (ids["standard"], PERIOD_END, "resolved"),
            (ids["premium"], PERIOD_START, "resolved"),
        ):
            resolved = reported + timedelta(minutes=2) if status == "resolved" else None
            connection.exec_driver_sql("""
                INSERT INTO maintenance (computer_id, employee_id, description, status, reported_at, resolved_at)
                VALUES (%s, %s, 'Test incident', %s, %s, %s)
            """, (computer, ids["employee_id"], status, reported, resolved))

    url = "/reports/repeated-maintenance"
    assert http.get(url, params=PERIOD, headers=headers["client_a"]).status_code == 403
    response = http.get(url, params=PERIOD, headers=headers["employee"])
    assert response.status_code == 200, response.text
    incident, = response.json()
    assert (incident["computer_id"], incident["incident_count"]) == (ids["standard"], 2)
    assert datetime.fromisoformat(incident["last_reported_at"]) == last_incident
    assert http.get(url, params={**PERIOD, "min_incidents": 3}, headers=headers["employee"]).json() == []
    assert http.get(url, params={**PERIOD, "min_incidents": 1}, headers=headers["employee"]).status_code == 422


def test_computer_utilization_clips_intervals_and_keeps_zero_load_and_ties(bookings_api):
    engine, app_engine, ids, http, headers = bookings_api
    client = ids["client_a_id"]
    paid_at = PERIOD_START - timedelta(days=3)
    with engine.begin() as connection:
        premium_tariff = connection.exec_driver_sql("""
            INSERT INTO tariffs (name, computer_class, min_duration_minutes, price_per_hour)
            VALUES ('Premium', 'premium', 60, 200) RETURNING tariff_id
        """).scalar_one()
        insert_history_booking(connection, ids, client, PERIOD_START - timedelta(hours=3), 120, paid_at)
        insert_history_booking(connection, ids, client, PERIOD_START - timedelta(hours=1), 120, paid_at)
        insert_history_booking(connection, ids, client, PERIOD_START + timedelta(hours=3), 60, paid_at)
        insert_history_booking(connection, ids, client, PERIOD_START + timedelta(hours=6), 300,
                               paid_at, refunded_at=paid_at + timedelta(days=1))
        insert_history_booking(connection, ids, client, PERIOD_END, 60, paid_at)
        insert_history_booking(connection, ids, client, PERIOD_END - timedelta(hours=2), 180, paid_at,
                               computer_id=ids["premium"], tariff_id=premium_tariff, no_show=True)
        connection.exec_driver_sql("UPDATE computers SET computer_class='premium' WHERE computer_id=%s", (ids["standard"],))

    url = "/reports/computer-utilization"
    assert http.get(url, params=PERIOD).status_code == 401
    assert http.get(url, params=PERIOD, headers=headers["client_a"]).status_code == 403
    assert http.get(url, params={**PERIOD, "date_to": PERIOD["date_from"]}, headers=headers["employee"]).status_code == 422
    response = http.get(url, params=PERIOD, headers=headers["employee"])
    assert response.status_code == 200, response.text
    report = response.json()
    assert {name: report[name] for name in PERIOD} == PERIOD
    assert [
        (row["computer_id"], row["booking_count"], Decimal(row["reserved_hours"]), row["demand_rank"])
        for row in report["computers"]
    ] == [(ids["standard"], 2, Decimal("2"), 1), (ids["premium"], 1, Decimal("2"), 1),
          (ids["inactive"], 0, Decimal("0"), 3)]
    assert report["computers"][0]["computer_class"] == "premium"
    assert report["computers"][-1]["is_active"] is False
    assert [(row["computer_class"], row["booking_count"], Decimal(row["reserved_hours"])) for row in report["by_class"]] == [
        ("standard", 2, Decimal("2")), ("premium", 1, Decimal("2")),
    ]

    empty_period = http.get(url, params={"date_from": "2025-01-05", "date_to": "2025-01-06"},
                            headers=headers["employee"]).json()
    assert len(empty_period["computers"]) == 3
    assert all(row["booking_count"] == 0 for row in empty_period["computers"] + empty_period["by_class"])
    with app_engine.connect() as connection:
        reject(connection, "SELECT * FROM read_computer_utilization(%s, %s, %s)", "42501",
               (ids["client_a"], PERIOD["date_from"], PERIOD["date_to"]))
