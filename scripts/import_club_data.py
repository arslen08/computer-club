import argparse
import os
from collections.abc import Iterable
from datetime import datetime, time, timezone
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from sqlalchemy import URL

from app.core.database import get_database_url
from app.core.security import hash_password
from scripts.club_csv import CSV_MODELS, ClubData, ImportDataError, read_bundle


def copy_rows(cursor: psycopg.Cursor, table: str, columns: tuple[str, ...], rows: Iterable[tuple], *, source: str) -> None:
    statement = sql.SQL("COPY public.{} ({}) FROM STDIN").format(
        sql.Identifier(table), sql.SQL(", ").join(sql.Identifier(name) for name in columns)
    )
    try:
        with cursor.copy(statement) as batch:
            for row in rows:
                batch.write_row(row)
    except psycopg.Error as error:
        raise ImportDataError(f"{source}: {error.diag.message_primary or 'COPY failed'}") from error


def import_people(cursor: psycopg.Cursor, data: ClubData, accounts: list[tuple]) -> tuple[dict, dict]:
    copy_rows(cursor, "users", ("username", "password_hash", "role", "created_at"), accounts,
              source="clients.csv / employees.csv")
    user_ids = dict(cursor.execute("""
        SELECT username, user_id FROM public.users WHERE username = ANY(%s)
    """, ([account[0] for account in accounts],)).fetchall())
    clients = [record.value for record in data.clients]
    employees = [record.value for record in data.employees]
    copy_rows(cursor, "clients", ("user_id", "full_name", "email", "phone", "registration_date"), (
        (user_ids.get(row.username), row.full_name, row.email, row.phone, row.registration_date)
        for row in clients
    ), source="clients.csv")
    copy_rows(cursor, "employees", ("user_id", "full_name", "phone", "position", "hire_date", "termination_date"), (
        (user_ids[row.username], row.full_name, row.phone, row.position, row.hire_date, row.termination_date)
        for row in employees
    ), source="employees.csv")
    client_ids = dict(cursor.execute("""
        SELECT phone, client_id FROM public.clients WHERE phone = ANY(%s)
    """, ([row.phone for row in clients],)).fetchall())
    employee_ids = dict(cursor.execute("""
        SELECT u.username, e.employee_id FROM public.employees AS e
        JOIN public.users AS u ON u.user_id = e.user_id WHERE u.username = ANY(%s)
    """, ([row.username for row in employees],)).fetchall())
    return client_ids, employee_ids


def import_equipment(cursor: psycopg.Cursor, data: ClubData) -> dict:
    config_ids = {}
    for record in data.computer_configs:
        row = record.value
        try:
            result = cursor.execute("""
                INSERT INTO public.computer_configs (cpu, gpu, ram_gb, storage_gb, monitor_hz)
                VALUES (%s, %s, %s, %s, %s) RETURNING config_id
            """, (row.cpu, row.gpu, row.ram_gb, row.storage_gb, row.monitor_hz)).fetchone()
        except psycopg.Error as error:
            raise ImportDataError(f"computer_configs.csv:{record.line}: {error.diag.message_primary}") from error
        config_ids[row.config_key] = result[0]
    computers = [record.value for record in data.computers]
    copy_rows(cursor, "computers", ("config_id", "inventory_number", "computer_class", "is_active"), (
        (config_ids[row.config_key], row.inventory_number, row.computer_class, row.is_active)
        for row in computers
    ), source="computers.csv")
    return dict(cursor.execute("""
        SELECT inventory_number, computer_id FROM public.computers WHERE inventory_number = ANY(%s)
    """, ([row.inventory_number for row in computers],)).fetchall())


def import_tariffs(cursor: psycopg.Cursor, data: ClubData) -> None:
    for computer_class in ("standard", "premium"):
        rows = [
            record.value.model_dump(mode="json", exclude={"computer_class"})
            for record in data.tariffs if record.value.computer_class == computer_class
        ]
        if not rows:
            continue
        try:
            cursor.execute("""
                SELECT count(*) FROM public.replace_tariff_schedule(%s::public.computer_class_enum, %s)
            """, (computer_class, Jsonb(rows)))
        except psycopg.Error as error:
            raise ImportDataError(f"tariffs.csv ({computer_class}): {error.diag.message_primary}") from error


def import_history(
    cursor: psycopg.Cursor, data: ClubData, client_ids: dict, employee_ids: dict, computer_ids: dict,
) -> None:
    copy_rows(cursor, "maintenance", ("computer_id", "employee_id", "description", "status", "reported_at", "resolved_at"), (
        (computer_ids[row.inventory_number], employee_ids[row.employee_username], row.description,
         row.status, row.reported_at, row.resolved_at)
        for row in (record.value for record in data.maintenance)
    ), source="maintenance.csv")
    copy_rows(cursor, "client_bans", ("client_id", "employee_id", "reason", "banned_at", "banned_until"), (
        (client_ids[row.client_phone], employee_ids[row.employee_username], row.reason, row.banned_at, row.banned_until)
        for row in (record.value for record in data.client_bans)
    ), source="client_bans.csv")


def import_bundle(directory: Path, database: URL, password: str | None) -> dict[str, int]:
    data = read_bundle(directory)
    accounts_to_create = [
        (record.value.username, "client", record.value.registration_date)
        for record in data.clients if record.value.username is not None
    ] + [(record.value.username, "employee", record.value.hire_date) for record in data.employees]
    if accounts_to_create and (password is None or len(password) < 8):
        raise ImportDataError("Set CLUB_DATA_PASSWORD to at least 8 characters to create demo accounts")
    accounts = [
        (username, hash_password(password), role, datetime.combine(created, time.min, tzinfo=timezone.utc))
        for username, role, created in accounts_to_create
    ]

    try:
        with psycopg.connect(
            dbname=database.database, user=database.username, password=database.password,
            host=database.host, port=database.port,
        ) as connection, connection.cursor() as cursor:
            client_ids, employee_ids = import_people(cursor, data, accounts)
            computer_ids = import_equipment(cursor, data)
            import_tariffs(cursor, data)
            import_history(cursor, data, client_ids, employee_ids, computer_ids)
    except psycopg.Error as error:
        raise ImportDataError(error.diag.message_primary or "Database connection or transaction failed") from error

    return {"users": len(accounts), **{name: len(getattr(data, name)) for name in CSV_MODELS}}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import all seven club CSV files in a single PostgreSQL transaction.",
        epilog=(
            "Generate a template with python -m scripts.generate_club_data. References use keys within the bundle. "
            "Existing username, phone or inventory collisions roll back the import. Each nonempty tariff grid "
            "is published for its class. Set CLUB_DATA_PASSWORD for demo accounts and use the migration database role."
        ),
    )
    parser.add_argument("directory", type=Path, help="Directory containing the seven UTF-8 CSV files")
    args = parser.parse_args()
    try:
        database = get_database_url()
        counts = import_bundle(args.directory, database, os.getenv("CLUB_DATA_PASSWORD"))
    except (ImportDataError, RuntimeError) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print(f"Import committed ({', '.join(f'{name}={count}' for name, count in counts.items())})")


if __name__ == "__main__":
    main()
