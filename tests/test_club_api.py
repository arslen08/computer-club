from datetime import date, timedelta
from decimal import Decimal

from test_bookings_api import booking_payload, bookings_api, create_booking, future_start


PASSWORD = "club-test-password"


def login(http, username):
    response = http.post("/auth/login", data={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_registration_and_linking_a_walk_in_account(bookings_api):
    engine, _, ids, http, headers = bookings_api
    profile = {"full_name": "New client", "phone": "+10000000010", "email": "new@example.test"}
    payload = {**profile, "username": "new-client", "password": PASSWORD}
    assert http.post("/auth/register", json={**payload, "role": "employee"}).status_code == 422
    assert http.post("/auth/register", json={**payload, "email": "invalid"}).status_code == 422
    response = http.post("/auth/register", json=payload)
    assert response.status_code == 201, response.text
    registered = response.json()
    assert registered["user_id"] and "password_hash" not in registered
    account = http.get("/auth/me", headers=login(http, "new-client")).json()
    assert account["role"] == "client" and account["client_id"] == registered["client_id"]
    assert http.post("/auth/register", json={**payload, "username": "duplicate-phone"}).status_code == 409

    guest = ids["walk_in_id"]
    link = {"username": "guest-account", "email": "guest@example.test", "password": PASSWORD}
    assert http.post(f"/clients/{guest}/account", json=link, headers=headers["client_a"]).status_code == 403
    response = http.post(f"/clients/{guest}/account", json=link, headers=headers["employee"])
    assert response.status_code == 201, response.text
    assert response.json()["client_id"] == guest
    assert http.get("/auth/me", headers=login(http, "guest-account")).json()["client_id"] == guest
    assert http.post(f"/clients/{guest}/account", json=link, headers=headers["employee"]).status_code == 409

    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT user_id FROM users WHERE username='duplicate-phone'").first() is None


def test_client_directory_filters_pages_and_protects_booking_history(bookings_api):
    _, _, ids, http, headers = bookings_api
    staff = headers["employee"]
    assert http.get("/clients").status_code == 401
    assert http.get("/clients", headers=headers["client_a"]).status_code == 403
    created = []
    for name, phone in (("Walk%in", "+10000000011"), ("Walk%in", "+10000000012"), ("WalkXin", "+10000000013")):
        response = http.post("/clients", json={"full_name": name, "phone": phone}, headers=staff)
        assert response.status_code == 201, response.text
        created.append(response.json())
    params = {"name": "wAlK%", "has_account": False, "sort_by": "full_name", "sort_order": "desc", "limit": 1}
    page = http.get("/clients", params=params, headers=staff).json()
    assert page == {"items": [created[1]], "total": 2, "limit": 1, "offset": 0}
    assert http.get("/clients", params={**params, "offset": 1}, headers=staff).json()["items"] == [created[0]]
    assert http.get("/clients", params={**params, "offset": 2}, headers=staff).json()["total"] == 2
    assert http.get("/clients", params={"sort_by": "password_hash"}, headers=staff).status_code == 422

    guest_url = f"/clients/{created[0]['client_id']}"
    update = {"full_name": "Updated", "phone": "+10000000021", "email": "updated@example.test"}
    response = http.put(guest_url, json=update, headers=staff)
    assert response.status_code == 200, response.text
    assert http.get(guest_url, headers=staff).json() == response.json()
    assert http.get("/clients", params={"phone": update["phone"]}, headers=staff).json()["items"] == [response.json()]
    assert http.delete(guest_url, headers=staff).status_code == 204
    assert http.get(guest_url, headers=staff).status_code == 404
    assert http.delete(guest_url, headers=staff).status_code == 404

    create_booking(http, headers["client_a"], booking_payload(ids, future_start()))
    client_url = f"/clients/{ids['client_a_id']}"
    assert http.delete(client_url, headers=staff).status_code == 409
    assert http.get(client_url, headers=staff).status_code == 200


def test_employee_create_update_deactivate_and_delete(bookings_api):
    engine, _, _, http, headers = bookings_api
    staff = headers["employee"]
    hired = date.today() - timedelta(days=5)
    profile = {
        "full_name": "New employee", "phone": "+10000000014", "position": "Operator",
        "hire_date": hired.isoformat(),
    }
    payload = {**profile, "username": "new-employee", "password": PASSWORD}
    invalid = {**payload, "termination_date": (hired - timedelta(days=1)).isoformat()}
    assert http.post("/employees", json=payload, headers=headers["client_a"]).status_code == 403
    assert http.post("/employees", json=invalid, headers=staff).status_code == 422
    response = http.post("/employees", json=payload, headers=staff)
    assert response.status_code == 201, response.text
    employee = response.json()
    employee_url = f"/employees/{employee['employee_id']}"
    employee_headers = login(http, "new-employee")
    assert http.get(employee_url, headers=employee_headers).json() == employee

    inactive = {**profile, "position": "Senior operator", "termination_date": (hired + timedelta(days=1)).isoformat()}
    response = http.put(employee_url, json=inactive, headers=staff)
    assert response.status_code == 200, response.text
    inactive_page = http.get("/employees", params={"active": False, "name": "EMPLOYEE"}, headers=staff).json()
    assert inactive_page["items"] == [response.json()]
    assert http.get("/auth/me", headers=employee_headers).status_code == 401
    assert http.delete(employee_url, headers=staff).status_code == 204
    assert http.get(employee_url, headers=staff).status_code == 404
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT user_id FROM users WHERE username='new-employee'").first() is None


def test_equipment_crud_and_foreign_key_conflicts(bookings_api):
    _, _, _, http, headers = bookings_api
    staff = headers["employee"]
    specs = {"cpu": "Test Zen", "gpu": "Test GPU", "ram_gb": 16, "storage_gb": 512, "monitor_hz": 144}
    assert http.post("/computer-configs", json={**specs, "ram_gb": 0}, headers=staff).status_code == 422
    response = http.post("/computer-configs", json=specs, headers=staff)
    assert response.status_code == 201, response.text
    config_id = response.json()["config_id"]
    config_url = f"/computer-configs/{config_id}"
    changed = http.put(config_url, json={**specs, "ram_gb": 32}, headers=staff).json()
    assert changed["ram_gb"] == 32
    assert http.get(config_url, headers=staff).json() == changed
    assert http.get("/computer-configs", params={"cpu": "test ZEN"}, headers=staff).json()["items"] == [changed]

    payload = {"config_id": config_id, "inventory_number": "API-PC", "computer_class": "standard", "is_active": True}
    assert http.post("/computers", json={**payload, "config_id": 999999}, headers=staff).status_code == 404
    response = http.post("/computers", json=payload, headers=staff)
    assert response.status_code == 201, response.text
    computer_url = f"/computers/{response.json()['computer_id']}"
    assert http.post("/computers", json=payload, headers=staff).status_code == 409
    assert http.delete(config_url, headers=staff).status_code == 409
    changes = {**payload, "computer_class": "premium", "is_active": False}
    response = http.put(computer_url, json=changes, headers=staff)
    assert response.status_code == 200, response.text
    assert http.get(computer_url, headers=staff).json() == response.json()
    check = http.get("/computers", params={"config_id": config_id, "computer_class": "premium", "is_active": False}, headers=staff)
    assert check.json()["items"] == [response.json()]
    assert http.delete(computer_url, headers=staff).status_code == 204
    assert http.delete(config_url, headers=staff).status_code == 204


def test_maintenance_and_client_bans_use_the_same_refund_flow(bookings_api):
    _, _, ids, http, headers = bookings_api
    staff = headers["employee"]
    customer = headers["client_a"]
    payload = booking_payload(ids, future_start())
    initial = create_booking(http, customer, payload)

    repair = {"computer_id": ids["standard"], "description": "Display failure"}
    assert http.post("/maintenance", json=repair, headers=customer).status_code == 403
    response = http.post("/maintenance", json=repair, headers=staff)
    assert response.status_code == 201, response.text
    maintenance_url = f"/maintenance/{response.json()['maintenance_id']}"
    assert http.get("/maintenance", params={"computer_id": ids["standard"], "status": "open"}, headers=staff).json()["items"] == [response.json()]
    assert http.get(maintenance_url, headers=staff).json() == response.json()
    assert http.post("/maintenance", json=repair, headers=staff).status_code == 409
    assert http.post("/bookings", json=payload, headers=customer).status_code == 422
    assert http.post(f"{maintenance_url}/close", headers=staff).json()["status"] == "resolved"

    rebooked = create_booking(http, customer, payload)
    ban = {"client_id": ids["client_a_id"], "reason": "House rules"}
    assert http.post("/client-bans", json=ban, headers=customer).status_code == 403
    response = http.post("/client-bans", json=ban, headers=staff)
    assert response.status_code == 201, response.text
    ban_url = f"/client-bans/{response.json()['ban_id']}"
    assert http.get("/client-bans", params={"active": True}, headers=staff).json()["items"] == [response.json()]
    assert http.get(ban_url, headers=staff).json() == response.json()
    assert http.post("/bookings", json=payload, headers=customer).status_code == 422
    lifted = http.post(f"{ban_url}/lift", headers=staff)
    assert lifted.status_code == 200, lifted.text
    assert http.get("/client-bans", params={"active": False}, headers=staff).json()["items"] == [lifted.json()]
    create_booking(http, customer, payload)

    for booking in (initial, rebooked):
        booking_url = f"/bookings/{booking['booking_id']}"
        assert http.get(booking_url, headers=customer).json()["status"] == "cancelled"
        operations = http.get(f"{booking_url}/payments", headers=customer).json()
        assert [(row["operation_type"], Decimal(row["amount"])) for row in operations] == [
            ("payment", Decimal("200")), ("refund", Decimal("200")),
        ]


def test_tariff_publication_and_version_history(bookings_api):
    _, _, ids, http, headers = bookings_api
    staff = headers["employee"]
    client = headers["client_a"]
    assert http.get("/tariffs", headers=client).status_code == 403
    assert http.get("/tariffs/standard", headers=client).status_code == 200
    original = ids["tariff"]
    payload = [{"name": "Updated rate", "min_duration_minutes": 60, "price_per_hour": "125.00"}]
    response = http.put("/tariffs/standard", json=payload, headers=staff)
    assert response.status_code == 200, response.text
    current = response.json()[0]["tariff_id"]
    assert current != original
    version = http.get(f"/tariffs/versions/{original}", headers=staff).json()
    assert version["is_active"] is False and Decimal(version["price_per_hour"]) == Decimal("100")
    archived = http.get("/tariffs", params={"computer_class": "standard", "is_active": False}, headers=staff).json()
    assert archived["items"] == [version]
    quote = http.get("/tariffs/quote", params={"computer_class": "standard", "duration_minutes": 60}, headers=client).json()
    assert quote["tariff_id"] == current and Decimal(quote["total_price"]) == Decimal("125")
