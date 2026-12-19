import psycopg
from psycopg import sql

from app.core.database import APP_DB_USER, get_app_database_url, get_database_url


def configure_app_role() -> None:
    admin = get_database_url()
    application = get_app_database_url()
    if admin.username == APP_DB_USER or admin.password == application.password:
        raise RuntimeError("The application must use a separate login and password")

    with psycopg.connect(
        dbname=admin.database,
        user=admin.username,
        password=admin.password,
        host=admin.host,
        port=admin.port,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_DB_USER,))
            command = sql.SQL("ALTER ROLE") if cursor.fetchone() else sql.SQL("CREATE ROLE")
            cursor.execute(
                sql.SQL("{} {} WITH LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}").format(
                    command, sql.Identifier(APP_DB_USER), sql.Literal(application.password)
                )
            )
            cursor.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(admin.database), sql.Identifier(APP_DB_USER)
                )
            )
            cursor.execute("GRANT USAGE ON SCHEMA public TO club_app")
            cursor.execute("GRANT SELECT (user_id, username, password_hash, role) ON users TO club_app")
            cursor.execute("GRANT SELECT ON clients, employees, computer_configs, computers, maintenance, client_bans, tariffs TO club_app")
            cursor.execute("GRANT INSERT (full_name, email, phone), UPDATE (full_name, email, phone) ON clients TO club_app")
            cursor.execute("GRANT UPDATE (full_name, phone, position, hire_date, termination_date) ON employees TO club_app")
            cursor.execute("""
                GRANT INSERT (cpu, gpu, ram_gb, storage_gb, monitor_hz),
                      UPDATE (cpu, gpu, ram_gb, storage_gb, monitor_hz), DELETE ON computer_configs TO club_app
            """)
            cursor.execute("""
                GRANT INSERT (config_id, inventory_number, computer_class, is_active),
                      UPDATE (config_id, inventory_number, computer_class, is_active), DELETE ON computers TO club_app
            """)
            cursor.execute("GRANT EXECUTE ON FUNCTION replace_tariff_schedule(computer_class_enum, JSONB) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION create_booking(INTEGER, INTEGER, INTEGER, TIMESTAMPTZ, INTEGER, TEXT) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION cancel_booking(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION extend_booking(INTEGER, INTEGER, INTEGER, TEXT) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION mark_booking_no_show(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_bookings(INTEGER, INTEGER, INTEGER, INTEGER, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_booking_payments(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION register_client(TEXT, TEXT, TEXT, TEXT, TEXT) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION report_maintenance(INTEGER, INTEGER, TEXT) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION close_maintenance(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION ban_client(INTEGER, INTEGER, TEXT, TIMESTAMPTZ) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION lift_client_ban(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION attach_client_account(INTEGER, INTEGER, TEXT, TEXT, TEXT) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION create_employee(INTEGER, TEXT, TEXT, TEXT, TEXT, TEXT, DATE, DATE) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION delete_client(INTEGER, INTEGER), delete_employee(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_client_booking_history(INTEGER, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION rank_clients_by_spending(INTEGER, DATE, DATE) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_booking_statistics(INTEGER, DATE, DATE) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_daily_revenue(INTEGER, DATE, DATE) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION refresh_daily_revenue(INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION get_available_computers(TIMESTAMPTZ, TIMESTAMPTZ, computer_class_enum) TO club_app")
            cursor.execute("GRANT SELECT ON v_active_client_bans TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_repeated_maintenance(INTEGER, DATE, DATE, INTEGER) TO club_app")
            cursor.execute("GRANT EXECUTE ON FUNCTION read_computer_utilization(INTEGER, DATE, DATE) TO club_app")
    print("Application role club_app configured.")


if __name__ == "__main__":
    configure_app_role()
