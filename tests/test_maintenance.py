import pytest
from sqlalchemy.exc import DBAPIError


INSERT_MAINTENANCE = """
    INSERT INTO maintenance (computer_id, employee_id, description, status, reported_at, resolved_at)
    VALUES (%s, %s, %s, %s, %s, %s)
    RETURNING maintenance_id
"""


def test_maintenance_constraints_and_history(test_database):
    engine, upgrade = test_database
    upgrade()
    reported = "2030-01-01 10:00+00"
    resolved = "2030-01-01 11:00+00"
    with engine.begin() as connection:
        user_id = connection.exec_driver_sql("""
            INSERT INTO users (username, password_hash, role)
            VALUES ('repair-staff', 'fixture', 'employee') RETURNING user_id
        """).scalar_one()
        employee_id = connection.exec_driver_sql("""
            INSERT INTO employees (user_id, full_name, phone, position, hire_date)
            VALUES (%s, 'Test employee', '+10000000000', 'Technician', CURRENT_DATE)
            RETURNING employee_id
        """, (user_id,)).scalar_one()
        config_id = connection.exec_driver_sql("""
            INSERT INTO computer_configs (cpu, gpu, ram_gb, storage_gb, monitor_hz)
            VALUES ('CPU', 'GPU', 16, 512, 144) RETURNING config_id
        """).scalar_one()
        computer_id = connection.exec_driver_sql("""
            INSERT INTO computers (config_id, inventory_number, computer_class)
            VALUES (%s, 'REPAIR-PC', 'standard') RETURNING computer_id
        """, (config_id,)).scalar_one()

        repair_id = connection.exec_driver_sql(
            INSERT_MAINTENANCE, (computer_id, employee_id, "No display", "open", reported, None)
        ).scalar_one()
        for description, status, start, end, sqlstate in (
            ("No audio", "open", reported, None, "23505"),
            ("No audio", "open", reported, resolved, "23514"),
            ("No audio", "resolved", reported, None, "23514"),
            ("No audio", "resolved", resolved, reported, "23514"),
            ("No audio", "resolved", reported, "infinity", "23514"),
            ("No audio", "open", "-infinity", None, "23514"),
            ("No audio", "unknown", reported, None, "23514"),
            (" \t\n", "open", reported, None, "23514"),
        ):
            with pytest.raises(DBAPIError) as error, connection.begin_nested():
                connection.exec_driver_sql(
                    INSERT_MAINTENANCE, (computer_id, employee_id, description, status, start, end)
                )
            assert error.value.orig.sqlstate == sqlstate

        connection.exec_driver_sql("""
            UPDATE maintenance SET status = 'resolved', resolved_at = %s
            WHERE maintenance_id = %s
        """, (resolved, repair_id))
        connection.exec_driver_sql("""
            INSERT INTO maintenance (computer_id, employee_id, description, reported_at)
            VALUES (%s, %s, 'No audio', %s)
        """, (computer_id, employee_id, resolved))

    with engine.connect() as connection:
        assert connection.exec_driver_sql("""
            SELECT description, status FROM maintenance
            WHERE computer_id = %s ORDER BY reported_at
        """, (computer_id,)).all() == [("No display", "resolved"), ("No audio", "open")]
