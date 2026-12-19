from alembic import op


revision = "0015_club_accounts"
down_revision = "0014_club_operations"
branch_labels = None
depends_on = None


FUNCTIONS = (
    "attach_client_account(INTEGER, INTEGER, TEXT, TEXT, TEXT)",
    "create_employee(INTEGER, TEXT, TEXT, TEXT, TEXT, TEXT, DATE, DATE)",
    "delete_client(INTEGER, INTEGER)",
    "delete_employee(INTEGER, INTEGER)",
)


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION attach_client_account(
            p_actor_user_id INTEGER, p_client_id INTEGER, p_username TEXT,
            p_password_hash TEXT, p_email TEXT
        )
        RETURNS public.clients
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            profile public.clients%ROWTYPE;
            account_id INTEGER;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            SELECT c.* INTO profile FROM public.clients AS c WHERE c.client_id = p_client_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Client % does not exist', p_client_id USING ERRCODE = '23503';
            END IF;
            IF profile.user_id IS NOT NULL THEN
                RAISE EXCEPTION 'Client already has an account' USING ERRCODE = '23505';
            END IF;
            IF p_password_hash IS NULL OR p_password_hash NOT LIKE '$argon2id$%' THEN
                RAISE EXCEPTION 'An Argon2id password hash is required' USING ERRCODE = '23514';
            END IF;

            INSERT INTO public.users (username, password_hash, role)
            VALUES (NULLIF(btrim(p_username), ''), p_password_hash, 'client')
            RETURNING user_id INTO account_id;

            UPDATE public.clients AS c SET user_id = account_id, email = NULLIF(btrim(p_email), '')
            WHERE c.client_id = p_client_id RETURNING c.* INTO profile;
            RETURN profile;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION create_employee(
            p_actor_user_id INTEGER, p_username TEXT, p_password_hash TEXT, p_full_name TEXT,
            p_phone TEXT, p_position TEXT, p_hire_date DATE, p_termination_date DATE
        )
        RETURNS public.employees
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            profile public.employees%ROWTYPE;
            account_id INTEGER;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            IF p_password_hash IS NULL OR p_password_hash NOT LIKE '$argon2id$%' THEN
                RAISE EXCEPTION 'An Argon2id password hash is required' USING ERRCODE = '23514';
            END IF;

            INSERT INTO public.users (username, password_hash, role)
            VALUES (NULLIF(btrim(p_username), ''), p_password_hash, 'employee')
            RETURNING user_id INTO account_id;

            INSERT INTO public.employees (user_id, full_name, phone, position, hire_date, termination_date)
            VALUES (account_id, NULLIF(btrim(p_full_name), ''), NULLIF(btrim(p_phone), ''),
                    NULLIF(btrim(p_position), ''), p_hire_date, p_termination_date)
            RETURNING * INTO profile;
            RETURN profile;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION delete_client(p_actor_user_id INTEGER, p_client_id INTEGER)
        RETURNS INTEGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            account_id INTEGER;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            DELETE FROM public.clients AS c WHERE c.client_id = p_client_id RETURNING c.user_id INTO account_id;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;
            DELETE FROM public.users AS u WHERE u.user_id = account_id;
            RETURN p_client_id;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION delete_employee(p_actor_user_id INTEGER, p_employee_id INTEGER)
        RETURNS INTEGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            account_id INTEGER;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            DELETE FROM public.employees AS e WHERE e.employee_id = p_employee_id RETURNING e.user_id INTO account_id;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;
            DELETE FROM public.users AS u WHERE u.user_id = account_id;
            RETURN p_employee_id;
        END;
        $$
    """)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    for signature in reversed(FUNCTIONS):
        op.execute(f"DROP FUNCTION {signature}")
