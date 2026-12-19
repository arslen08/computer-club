import csv
from datetime import date
from decimal import Decimal

import pytest
from psycopg.types.json import Jsonb

from app.core.security import verify_password
from scripts.club_csv import CSV_MODELS, ImportDataError, read_bundle
from scripts.generate_club_data import generate_bundle
from scripts.import_club_data import import_bundle


AS_OF = date(2025, 6, 15)
PASSWORD = "sample-import-password"


def generate(directory, *, clients=105, employees=5, computers=24):
    return generate_bundle(directory, seed=25, as_of=AS_OF, clients=clients, employees=employees, computers=computers)


def update_cell(path, field, value, **lookup):
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        columns = reader.fieldnames
        rows = list(reader)
    row = next(item for item in rows if all(item[key] == expected for key, expected in lookup.items()))
    row[field] = value
    with path.open("w", encoding="utf-8", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def test_generator_is_reproducible_and_produces_varied_history(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    totals = generate(first)
    assert generate(second) == totals
    assert totals["clients"] == 105 and totals["computers"] == 24 and totals["tariffs"] == 6
    for name in CSV_MODELS:
        assert (first / f"{name}.csv").read_bytes() == (second / f"{name}.csv").read_bytes()
    with pytest.raises(FileExistsError):
        generate(first)

    data = read_bundle(first)
    assert any(row.value.username is None for row in data.clients)
    assert any(row.value.username is not None for row in data.clients)
    assert any(row.value.termination_date is not None for row in data.employees)
    assert any(not row.value.is_active for row in data.computers)
    assert {row.value.status for row in data.maintenance} == {"open", "resolved"}
    assert any(row.value.banned_until is None for row in data.client_bans)
    assert any(row.value.banned_until and row.value.banned_until.date() < AS_OF for row in data.client_bans)


@pytest.mark.parametrize(("filename", "field", "value", "expected"), [
    ("computers", "config_key", "missing", r"computers\.csv:2: unknown config_key"),
    ("computer_configs", "ram_gb", "0", r"computer_configs\.csv:2: ram_gb"),
    ("employees", "username", "demo-client-00001", r"employees\.csv:2: duplicate username"),
    ("maintenance", "resolved_at", "", r"maintenance\.csv:2:.*resolved_at"),
])
def test_csv_validation_reports_file_and_row(tmp_path, filename, field, value, expected):
    directory = tmp_path / "data"
    generate(directory)
    update_cell(directory / f"{filename}.csv", field, value)
    with pytest.raises(ImportDataError, match=expected):
        read_bundle(directory)


def test_import_matches_csv_and_keeps_account_hashes_out_of_the_bundle(test_database, tmp_path):
    engine, upgrade = test_database
    upgrade()
    directory = tmp_path / "data"
    expected = generate(directory, clients=30, employees=4, computers=12)
    data = read_bundle(directory)
    with pytest.raises(ImportDataError, match="CLUB_DATA_PASSWORD"):
        import_bundle(directory, engine.url, None)

    totals = import_bundle(directory, engine.url, PASSWORD)
    assert totals == {"users": 7, **expected}
    with engine.connect() as connection:
        for table, count in totals.items():
            assert connection.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == count
        users = connection.exec_driver_sql("""
            SELECT username, role, password_hash FROM users WHERE username IN ('demo-client-00001', 'demo-employee-001')
            ORDER BY username
        """).all()
        assert [(user.username, user.role) for user in users] == [("demo-client-00001", "client"), ("demo-employee-001", "employee")]
        assert users[0].password_hash != users[1].password_hash
        assert all(verify_password(PASSWORD, user.password_hash) for user in users)
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM users AS u JOIN clients AS c USING (user_id)
            WHERE (u.created_at AT TIME ZONE 'UTC')::date = c.registration_date
        """).scalar_one() == 3
        assert connection.exec_driver_sql("""
            SELECT t.total_price FROM find_applicable_tariff('standard', 180) AS t
        """).scalar_one() == Decimal("270.00")
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM maintenance AS m
            JOIN computers AS c USING (computer_id)
            JOIN employees AS e USING (employee_id)
            JOIN users AS u USING (user_id)
            WHERE c.inventory_number = 'PC-0011' AND u.username LIKE %s AND m.status = 'open'
        """, ("demo-employee-%",)).scalar_one() == 1
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM client_bans AS b JOIN clients AS c USING (client_id)
            WHERE c.phone = %s
        """, (data.client_bans[0].value.client_phone,)).scalar_one() == 1
    for name in CSV_MODELS:
        contents = (directory / f"{name}.csv").read_text(encoding="utf-8")
        assert PASSWORD not in contents and "$argon2id$" not in contents

    with pytest.raises(ImportDataError, match="duplicate key"):
        import_bundle(directory, engine.url, PASSWORD)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM clients").scalar_one() == expected["clients"]


def test_invalid_last_tariff_grid_rolls_back_rows_and_existing_tariff_changes(test_database, tmp_path):
    engine, upgrade = test_database
    upgrade()
    directory = tmp_path / "data"
    generate(directory, clients=3, employees=2, computers=4)
    update_cell(directory / "tariffs.csv", "min_duration_minutes", "61",
                computer_class="premium", min_duration_minutes="60")
    with engine.begin() as connection:
        original_tariff = connection.exec_driver_sql("SELECT tariff_id FROM replace_tariff_schedule('standard', %s)", (Jsonb([
            {"name": "Existing", "min_duration_minutes": 60, "max_duration_minutes": None, "price_per_hour": "120.00"},
        ]),)).scalar_one()

    with pytest.raises(ImportDataError, match=r"tariffs\.csv \(premium\):.*cover every minute"):
        import_bundle(directory, engine.url, PASSWORD)

    with engine.connect() as connection:
        for table in ("users", "clients", "employees", "computer_configs", "computers", "maintenance", "client_bans"):
            assert connection.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0
        assert connection.exec_driver_sql("SELECT tariff_id, is_active FROM tariffs").all() == [(original_tariff, True)]
