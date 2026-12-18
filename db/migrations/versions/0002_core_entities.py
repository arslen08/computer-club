"""Create the shared entities referenced by bookings and audit records."""

from alembic import op

revision = "0002_core_entities"
down_revision = "0001_btree_gist"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE users (
            user_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role VARCHAR(10) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_users_role CHECK (role IN ('client', 'employee'))
        )
    """)

    op.execute("""
        CREATE TABLE clients (
            client_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id INTEGER UNIQUE,
            full_name VARCHAR(100) NOT NULL,
            email VARCHAR(254),
            phone VARCHAR(20) NOT NULL UNIQUE,
            registration_date DATE NOT NULL DEFAULT CURRENT_DATE,
            CONSTRAINT fk_clients_user FOREIGN KEY (user_id)
                REFERENCES users (user_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_clients_account_email CHECK (user_id IS NULL OR email IS NOT NULL)
        )
    """)

    op.execute("""
        CREATE TABLE employees (
            employee_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id INTEGER NOT NULL UNIQUE,
            full_name VARCHAR(100) NOT NULL,
            phone VARCHAR(20) NOT NULL,
            position VARCHAR(50) NOT NULL,
            hire_date DATE NOT NULL,
            termination_date DATE,
            CONSTRAINT fk_employees_user FOREIGN KEY (user_id)
                REFERENCES users (user_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_employees_dates CHECK (
                termination_date IS NULL OR termination_date >= hire_date
            )
        )
    """)

    op.execute("""
        CREATE TABLE computer_configs (
            config_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cpu VARCHAR(100) NOT NULL,
            gpu VARCHAR(100) NOT NULL,
            ram_gb INTEGER NOT NULL,
            storage_gb INTEGER NOT NULL,
            monitor_hz INTEGER NOT NULL,
            CONSTRAINT ck_computer_configs_specs CHECK (
                ram_gb > 0 AND storage_gb > 0 AND monitor_hz > 0
            )
        )
    """)

    op.execute("""
        CREATE TABLE computers (
            computer_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            config_id INTEGER NOT NULL,
            inventory_number VARCHAR(20) NOT NULL UNIQUE,
            computer_class VARCHAR(10) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            CONSTRAINT fk_computers_config FOREIGN KEY (config_id)
                REFERENCES computer_configs (config_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_computers_class CHECK (computer_class IN ('standard', 'premium'))
        )
    """)


def downgrade() -> None:
    op.drop_table("computers")
    op.drop_table("computer_configs")
    op.drop_table("employees")
    op.drop_table("clients")
    op.drop_table("users")
