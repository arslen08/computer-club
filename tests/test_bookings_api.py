import os
import secrets
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.core.database import get_app_database_url
from app.core.security import hash_password
from app.main import app
from test_booking_lifecycle import insert_paid_booking
from test_booking_transactions import counts, reject, seed_database


@pytest.fixture
def bookings_api(test_database, monkeypatch):
    engine, upgrade = test_database
    upgrade()
    ids = seed_database(engine)
    password = secrets.token_urlsafe(24)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE users SET password_hash=%s", (hash_password(password),))

    environment = {**os.environ, "POSTGRES_DB": engine.url.database}
    subprocess.run([sys.executable, "-m", "scripts.configure_app_role"], env=environment, check=True)
    app_engine = create_engine(get_app_database_url().set(database=engine.url.database))
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_urlsafe(48))
    monkeypatch.setattr("app.main.create_database_engine", lambda: app_engine)

    with TestClient(app) as http:
        headers = {}
        for username in ("client_a", "client_b", "employee"):
            login = http.post("/auth/login", data={"username": username, "password": password})
            assert login.status_code == 200, login.status_code
            headers[username] = {"Authorization": f"Bearer {login.json()['access_token']}"}
        yield engine, app_engine, ids, http, headers


def future_start():
    return datetime.now(timezone.utc) + timedelta(days=2)


def booking_payload(ids, start, duration=120, method="card", computer="standard"):
    return {
        "computer_id": ids[computer],
        "start_time": start.isoformat() if start is not None else None,
        "duration_minutes": duration,
        "payment_method": method,
    }


def create_booking(http, headers, payload):
    response = http.post("/bookings", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_booking_api_permissions_creation_and_payment_history(bookings_api):
    engine, app_engine, ids, http, headers = bookings_api
    start = future_start()
    client_a = headers["client_a"]
    client_b = headers["client_b"]
    employee = headers["employee"]
    payload = booking_payload(ids, start)

    assert http.get("/bookings").status_code == 401
    assert http.get("/bookings", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert http.post("/bookings", json={**payload, "client_id": ids["client_b_id"]}, headers=client_a).status_code == 403
    assert http.post("/bookings", json={**payload, "actor_user_id": ids["employee"]}, headers=client_a).status_code == 422
    assert http.post("/bookings", json={**payload, "start_time": None}, headers=client_a).status_code == 422
    assert http.post("/bookings", json={**payload, "start_time": "2030-01-01T12:00:00"}, headers=client_a).status_code == 422
    assert http.post("/bookings", json={**payload, "duration_minutes": 75}, headers=client_a).status_code == 422
    assert http.post("/bookings", json={**payload, "payment_method": "unknown"}, headers=client_a).status_code == 422

    booking = create_booking(http, client_a, payload)
    booking_id = booking["booking_id"]
    assert booking["client_id"] == ids["client_a_id"]
    assert booking["employee_id"] is None
    assert booking["booking_type"] == "online"
    assert booking["tariff_id"] == ids["tariff"]
    assert Decimal(booking["total_price"]) == Decimal("200")
    assert booking["status"] == "confirmed"

    assert http.post("/bookings", json=payload, headers=client_b).status_code == 409
    assert http.post("/bookings", json={**payload, "computer_id": 999999}, headers=client_a).status_code == 404
    assert http.post("/bookings", json=booking_payload(ids, start, computer="inactive"), headers=client_a).status_code == 422
    assert http.post("/bookings", json=booking_payload(ids, start, computer="premium"), headers=client_a).status_code == 422

    assert http.get(f"/bookings/{booking_id}", headers=client_a).json() == booking
    assert http.get(f"/bookings/{booking_id}", headers=employee).json() == booking
    assert http.get(f"/bookings/{booking_id}", headers=client_b).status_code == 404
    assert http.get("/bookings/999999", headers=employee).status_code == 404
    assert http.get(f"/bookings/{booking_id}/payments", headers=client_b).status_code == 404
    assert http.get("/bookings/999999/payments", headers=employee).status_code == 404
    payment = http.get(f"/bookings/{booking_id}/payments", headers=client_a).json()
    assert len(payment) == 1
    assert payment[0]["operation_type"] == "payment" and Decimal(payment[0]["amount"]) == Decimal("200")

    with app_engine.connect() as connection:
        reject(connection, "SELECT * FROM bookings", "42501")
        reject(connection, "SELECT * FROM payments", "42501")
        assert connection.exec_driver_sql("SELECT count(*) FROM read_bookings(%s)", (ids["client_b"],)).scalar_one() == 0
        reject(connection, "SELECT * FROM read_booking_payments(%s,%s)", "23503", (ids["client_b"], booking_id))

    assert http.post(f"/bookings/{booking_id}/cancel", headers=client_b).status_code == 403
    response = http.post(f"/bookings/{booking_id}/cancel", headers=client_a)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert http.post(f"/bookings/{booking_id}/cancel", headers=client_a).status_code == 422
    history = http.get(f"/bookings/{booking_id}/payments", headers=employee).json()
    assert [(item["operation_type"], Decimal(item["amount"]), item["payment_method"]) for item in history] == [
        ("payment", Decimal("200"), "card"), ("refund", Decimal("200"), "card")
    ]
    with engine.connect() as connection:
        assert counts(connection) == (1, 2, 4)


def test_booking_filters_sorting_pagination_and_walk_in(bookings_api):
    engine, _, ids, http, headers = bookings_api
    base = future_start()
    client_a = headers["client_a"]
    client_b = headers["client_b"]
    employee = headers["employee"]

    first = create_booking(http, client_a, booking_payload(ids, base, 60))
    second = create_booking(http, client_a, booking_payload(ids, base + timedelta(hours=2), 90))
    third = create_booking(http, client_b, booking_payload(ids, base + timedelta(hours=5), 120))

    walk_in_payload = booking_payload(ids, None, 60, "cash")
    assert http.post("/bookings", json=walk_in_payload, headers=employee).status_code == 422
    walk_in = create_booking(http, employee, {**walk_in_payload, "client_id": ids["walk_in_id"]})
    assert walk_in["booking_type"] == "walk_in" and walk_in["employee_id"] == ids["employee_id"]
    assert walk_in["client_id"] == ids["walk_in_id"]

    assert http.post(f"/bookings/{third['booking_id']}/cancel", headers=employee).status_code == 200

    page = http.get("/bookings", params={"limit": 2, "offset": 0, "sort_by": "start_time", "sort_order": "asc"}, headers=employee).json()
    assert page["total"] == 4 and page["limit"] == 2 and page["offset"] == 0
    assert [item["booking_id"] for item in page["items"]] == [walk_in["booking_id"], first["booking_id"]]
    page = http.get("/bookings", params={"limit": 2, "offset": 2, "sort_order": "asc"}, headers=employee).json()
    assert [item["booking_id"] for item in page["items"]] == [second["booking_id"], third["booking_id"]]
    empty = http.get("/bookings", params={"offset": 100}, headers=employee).json()
    assert empty["items"] == [] and empty["total"] == 4

    page = http.get("/bookings", params={"sort_by": "total_price", "sort_order": "desc"}, headers=employee).json()
    assert [item["booking_id"] for item in page["items"]] == [third["booking_id"], second["booking_id"], walk_in["booking_id"], first["booking_id"]]
    own = http.get("/bookings", params={"sort_by": "booking_id", "sort_order": "asc"}, headers=client_a).json()
    assert own["total"] == 2 and [item["booking_id"] for item in own["items"]] == [first["booking_id"], second["booking_id"]]
    assert http.get("/bookings", params={"client_id": ids["client_b_id"]}, headers=client_a).json()["total"] == 0
    assert http.get("/bookings", params={"client_id": ids["client_b_id"], "status": "cancelled"}, headers=employee).json()["total"] == 1
    assert http.get("/bookings", params={"booking_type": "walk_in"}, headers=employee).json()["total"] == 1
    assert http.get("/bookings", params={"computer_id": ids["premium"]}, headers=employee).json()["total"] == 0

    window = http.get("/bookings", params={
        "start_from": base.isoformat(), "start_to": (base + timedelta(hours=5)).isoformat(),
        "sort_order": "asc",
    }, headers=employee).json()
    assert [item["booking_id"] for item in window["items"]] == [first["booking_id"], second["booking_id"]]

    for query in (
        {"limit": 101}, {"offset": -1}, {"sort_by": "invalid"}, {"sort_order": "invalid"},
        {"status": "active"}, {"start_from": "2030-01-01T12:00:00"},
        {"start_from": base.isoformat(), "start_to": base.isoformat()}, {"unknown": 1},
    ):
        assert http.get("/bookings", params=query, headers=employee).status_code == 422

    with engine.connect() as connection:
        assert counts(connection) == (4, 5, 10)


def test_booking_lifecycle_api_employee_only(bookings_api):
    engine, _, ids, http, headers = bookings_api
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        active = insert_paid_booking(connection, ids, now - timedelta(minutes=30))
        tariff = connection.exec_driver_sql("""
            INSERT INTO tariffs (name, computer_class, min_duration_minutes, price_per_hour)
            VALUES ('Premium', 'premium', 60, 200) RETURNING tariff_id
        """).scalar_one()
        missed = insert_paid_booking(connection, ids, now - timedelta(minutes=20), computer_id=ids["premium"], tariff_id=tariff)
    active_id = active["booking_id"]
    missed_id = missed["booking_id"]
    client_a = headers["client_a"]
    employee = headers["employee"]
    extend_payload = {"duration_minutes": 60, "payment_method": "sbp"}

    assert http.post(f"/bookings/{active_id}/extend", json=extend_payload, headers=client_a).status_code == 403
    assert http.post(f"/bookings/{missed_id}/no-show", headers=client_a).status_code == 403
    assert http.post("/bookings/999999/no-show", headers=employee).status_code == 404

    response = http.post(f"/bookings/{active_id}/extend", json=extend_payload, headers=employee)
    assert response.status_code == 201, response.text
    extended = response.json()
    assert extended["computer_id"] == active["computer_id"]
    assert datetime.fromisoformat(extended["start_time"]) == active["end_time"]
    assert Decimal(extended["total_price"]) == Decimal("100")
    assert http.post(f"/bookings/{active_id}/extend", json=extend_payload, headers=employee).status_code == 409
    assert http.post(f"/bookings/{extended['booking_id']}/no-show", headers=employee).status_code == 422

    response = http.post(f"/bookings/{missed_id}/no-show", headers=employee)
    assert response.status_code == 200 and response.json()["status"] == "no_show"
    assert http.post(f"/bookings/{missed_id}/no-show", headers=employee).status_code == 422
    history = http.get(f"/bookings/{missed_id}/payments", headers=client_a).json()
    assert len(history) == 1 and history[0]["operation_type"] == "payment"

    schema = http.get("/openapi.json").json()["paths"]
    assert {"/bookings", "/bookings/{booking_id}", "/bookings/{booking_id}/payments",
            "/bookings/{booking_id}/cancel", "/bookings/{booking_id}/extend", "/bookings/{booking_id}/no-show"} <= set(schema)


def test_api_rolls_back_when_deferred_financial_check_fails(bookings_api):
    engine, _, ids, http, headers = bookings_api
    with engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE FUNCTION reject_test_commit() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Test deferred payment failure' USING ERRCODE = '23514';
            END;
            $$
        """)
        connection.exec_driver_sql("""
            CREATE CONSTRAINT TRIGGER trg_test_reject_commit AFTER INSERT ON payments
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_test_commit()
        """)

    payload = booking_payload(ids, future_start())
    response = http.post("/bookings", json=payload, headers=headers["client_a"])
    assert response.status_code == 422
    with engine.begin() as connection:
        assert counts(connection) == (0, 0, 0)
        connection.exec_driver_sql("DROP TRIGGER trg_test_reject_commit ON payments")
        connection.exec_driver_sql("DROP FUNCTION reject_test_commit()")

    create_booking(http, headers["client_a"], payload)
    with engine.connect() as connection:
        assert counts(connection) == (1, 1, 2)
