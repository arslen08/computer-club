"""Create client bans and enforce account/profile role consistency."""

from alembic import op

revision = "0005_client_bans_profiles"
down_revision = "0004_audit_actor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE client_bans (
            ban_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            client_id INTEGER NOT NULL,
            employee_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            banned_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            banned_until TIMESTAMPTZ,
            CONSTRAINT fk_client_bans_client FOREIGN KEY (client_id)
                REFERENCES clients (client_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_client_bans_employee FOREIGN KEY (employee_id)
                REFERENCES employees (employee_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_client_bans_reason CHECK (btrim(reason) <> ''),
            CONSTRAINT ck_client_bans_period CHECK (
                banned_until IS NULL OR banned_until > banned_at
            )
        )
    """)

    op.execute("LOCK TABLE users, clients, employees IN SHARE ROW EXCLUSIVE MODE")

    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM clients AS c
                JOIN users AS u ON u.user_id = c.user_id
                WHERE u.role <> 'client'
            ) OR EXISTS (
                SELECT 1 FROM employees AS e
                JOIN users AS u ON u.user_id = e.user_id
                WHERE u.role <> 'employee'
            ) THEN
                RAISE EXCEPTION 'Existing profile has an incompatible account role'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION validate_profile_role()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            account_role VARCHAR(10);
        BEGIN
            IF NEW.user_id IS NULL THEN
                RETURN NEW;
            END IF;

            SELECT role INTO account_role
            FROM users WHERE user_id = NEW.user_id;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'User % does not exist', NEW.user_id
                    USING ERRCODE = '23503';
            END IF;

            IF account_role <> TG_ARGV[0] THEN
                RAISE EXCEPTION 'Role % is incompatible with % profile', account_role, TG_ARGV[0]
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE TRIGGER trg_clients_profile_role
        BEFORE INSERT OR UPDATE OF user_id ON clients
        FOR EACH ROW EXECUTE FUNCTION validate_profile_role('client')
    """)

    op.execute("""
        CREATE TRIGGER trg_employees_profile_role
        BEFORE INSERT OR UPDATE OF user_id ON employees
        FOR EACH ROW EXECUTE FUNCTION validate_profile_role('employee')
    """)

    op.execute("""
        CREATE FUNCTION prevent_account_role_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.role IS DISTINCT FROM OLD.role THEN
                RAISE EXCEPTION 'Account role cannot be changed after creation'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE TRIGGER trg_users_immutable_role
        BEFORE UPDATE OF role ON users
        FOR EACH ROW EXECUTE FUNCTION prevent_account_role_change()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_users_immutable_role ON users")
    op.execute("DROP FUNCTION prevent_account_role_change()")
    op.execute("DROP TRIGGER trg_employees_profile_role ON employees")
    op.execute("DROP TRIGGER trg_clients_profile_role ON clients")
    op.execute("DROP FUNCTION validate_profile_role()")
    op.drop_table("client_bans")
