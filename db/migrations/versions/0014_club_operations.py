from alembic import op


revision = "0014_club_operations"
down_revision = "0013_booking_read_access"
branch_labels = None
depends_on = None


FUNCTIONS = (
    "require_club_employee(INTEGER)",
    "register_client(TEXT, TEXT, TEXT, TEXT, TEXT)",
    "report_maintenance(INTEGER, INTEGER, TEXT)",
    "close_maintenance(INTEGER, INTEGER)",
    "ban_client(INTEGER, INTEGER, TEXT, TIMESTAMPTZ)",
    "lift_client_ban(INTEGER, INTEGER)",
)


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION require_club_employee(p_actor_user_id INTEGER)
        RETURNS INTEGER
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            employee_key INTEGER;
        BEGIN
            SELECT a.actor_employee_id INTO employee_key
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;
            IF employee_key IS NULL THEN
                RAISE EXCEPTION 'Employee access required' USING ERRCODE = '42501';
            END IF;
            RETURN employee_key;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION register_client(
            p_username TEXT, p_password_hash TEXT, p_full_name TEXT, p_email TEXT, p_phone TEXT
        )
        RETURNS public.clients
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            account_id INTEGER;
            client public.clients%ROWTYPE;
        BEGIN
            IF p_password_hash IS NULL OR p_password_hash NOT LIKE '$argon2id$%' THEN
                RAISE EXCEPTION 'An Argon2id password hash is required' USING ERRCODE = '23514';
            END IF;

            INSERT INTO public.users (username, password_hash, role)
            VALUES (NULLIF(btrim(p_username), ''), p_password_hash, 'client')
            RETURNING user_id INTO account_id;

            INSERT INTO public.clients (user_id, full_name, email, phone)
            VALUES (account_id, NULLIF(btrim(p_full_name), ''),
                    NULLIF(btrim(p_email), ''), NULLIF(btrim(p_phone), ''))
            RETURNING * INTO client;
            RETURN client;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION report_maintenance(
            p_actor_user_id INTEGER, p_computer_id INTEGER, p_description TEXT
        )
        RETURNS public.maintenance
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            employee_key INTEGER := public.require_club_employee(p_actor_user_id);
            repair public.maintenance%ROWTYPE;
            booking RECORD;
        BEGIN
            PERFORM 1 FROM public.computers AS c WHERE c.computer_id = p_computer_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Computer % does not exist', p_computer_id USING ERRCODE = '23503';
            END IF;

            INSERT INTO public.maintenance (computer_id, employee_id, description, reported_at)
            VALUES (p_computer_id, employee_key, btrim(p_description), clock_timestamp())
            RETURNING * INTO repair;

            FOR booking IN
                SELECT b.booking_id, b.end_time FROM public.bookings AS b
                WHERE b.computer_id = p_computer_id AND b.status = 'confirmed'
                  AND b.end_time > repair.reported_at
                ORDER BY b.booking_id
                FOR UPDATE
            LOOP
                IF booking.end_time > clock_timestamp() THEN
                    PERFORM public.cancel_booking_for_club(p_actor_user_id, booking.booking_id);
                END IF;
            END LOOP;
            RETURN repair;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION close_maintenance(p_actor_user_id INTEGER, p_maintenance_id INTEGER)
        RETURNS public.maintenance
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            computer_key INTEGER;
            repair public.maintenance%ROWTYPE;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            SELECT m.computer_id INTO computer_key FROM public.maintenance AS m
            WHERE m.maintenance_id = p_maintenance_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Repair % does not exist', p_maintenance_id USING ERRCODE = '23503';
            END IF;

            PERFORM 1 FROM public.computers AS c WHERE c.computer_id = computer_key FOR UPDATE;
            UPDATE public.maintenance AS m
            SET status = 'resolved', resolved_at = GREATEST(clock_timestamp(), m.reported_at)
            WHERE m.maintenance_id = p_maintenance_id AND m.status = 'open'
            RETURNING m.* INTO repair;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Only an open repair can be closed' USING ERRCODE = '23514';
            END IF;
            RETURN repair;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION ban_client(
            p_actor_user_id INTEGER, p_client_id INTEGER, p_reason TEXT,
            p_banned_until TIMESTAMPTZ DEFAULT NULL
        )
        RETURNS public.client_bans
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            employee_key INTEGER := public.require_club_employee(p_actor_user_id);
            operation_time TIMESTAMPTZ;
            ban public.client_bans%ROWTYPE;
            booking RECORD;
        BEGIN
            PERFORM 1 FROM public.clients AS c WHERE c.client_id = p_client_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Client % does not exist', p_client_id USING ERRCODE = '23503';
            END IF;

            operation_time := clock_timestamp();
            IF p_banned_until IS NOT NULL
                AND (NOT isfinite(p_banned_until) OR p_banned_until <= operation_time)
            THEN
                RAISE EXCEPTION 'Ban end must be finite and after its start' USING ERRCODE = '23514';
            END IF;
            IF EXISTS (
                SELECT 1 FROM public.client_bans AS b
                WHERE b.client_id = p_client_id AND b.banned_at <= operation_time
                  AND (b.banned_until IS NULL OR b.banned_until > operation_time)
            ) THEN
                RAISE EXCEPTION 'Client is already banned' USING ERRCODE = '23514';
            END IF;

            INSERT INTO public.client_bans (client_id, employee_id, reason, banned_at, banned_until)
            VALUES (p_client_id, employee_key, btrim(p_reason), operation_time, p_banned_until)
            RETURNING * INTO ban;

            FOR booking IN
                SELECT b.booking_id, b.end_time FROM public.bookings AS b
                WHERE b.client_id = p_client_id AND b.status = 'confirmed'
                  AND b.start_time >= operation_time
                  AND (p_banned_until IS NULL OR b.start_time < p_banned_until)
                ORDER BY b.booking_id
                FOR UPDATE
            LOOP
                IF booking.end_time > clock_timestamp() THEN
                    PERFORM public.cancel_booking_for_club(p_actor_user_id, booking.booking_id);
                END IF;
            END LOOP;
            RETURN ban;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION lift_client_ban(p_actor_user_id INTEGER, p_ban_id INTEGER)
        RETURNS public.client_bans
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            client_key INTEGER;
            operation_time TIMESTAMPTZ;
            ban public.client_bans%ROWTYPE;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            SELECT b.client_id INTO client_key FROM public.client_bans AS b WHERE b.ban_id = p_ban_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Ban % does not exist', p_ban_id USING ERRCODE = '23503';
            END IF;

            PERFORM 1 FROM public.clients AS c WHERE c.client_id = client_key FOR UPDATE;
            operation_time := clock_timestamp();
            UPDATE public.client_bans AS b
            SET banned_until = GREATEST(operation_time, b.banned_at + INTERVAL '1 microsecond')
            WHERE b.ban_id = p_ban_id AND b.banned_at <= operation_time
              AND (b.banned_until IS NULL OR b.banned_until > operation_time)
            RETURNING b.* INTO ban;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Only an active ban can be lifted' USING ERRCODE = '23514';
            END IF;
            RETURN ban;
        END;
        $$
    """)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    for signature in reversed(FUNCTIONS):
        op.execute(f"DROP FUNCTION {signature}")
