from alembic import op


revision = "0011_booking_transactions_audit"
down_revision = "0010_financial_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION write_financial_audit()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            old_values JSONB;
            new_values JSONB;
            actor_id INTEGER;
        BEGIN
            actor_id := NULLIF(current_setting('computer_club.actor_user_id', true), '')::INTEGER;
            IF TG_OP <> 'INSERT' THEN
                old_values := to_jsonb(OLD);
            END IF;
            IF TG_OP <> 'DELETE' THEN
                new_values := to_jsonb(NEW);
            END IF;

            INSERT INTO public.audit_log (user_id, table_name, record_id, action, old_data, new_data)
            VALUES (actor_id, TG_TABLE_NAME,
                    (COALESCE(new_values, old_values) ->> TG_ARGV[0])::INTEGER,
                    TG_OP, old_values, new_values);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_bookings_audit
        AFTER INSERT OR UPDATE OR DELETE ON bookings
        FOR EACH ROW EXECUTE FUNCTION write_financial_audit('booking_id')
    """)
    op.execute("""
        CREATE TRIGGER trg_payments_audit
        AFTER INSERT OR UPDATE OR DELETE ON payments
        FOR EACH ROW EXECUTE FUNCTION write_financial_audit('payment_id')
    """)

    op.execute("""
        CREATE FUNCTION resolve_booking_actor(p_actor_user_id INTEGER)
        RETURNS TABLE (actor_role VARCHAR, actor_employee_id INTEGER)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            SELECT u.role INTO actor_role FROM public.users AS u
            WHERE u.user_id = p_actor_user_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Account does not exist' USING ERRCODE = '42501';
            END IF;

            IF actor_role = 'employee' THEN
                SELECT e.employee_id INTO actor_employee_id FROM public.employees AS e
                WHERE e.user_id = p_actor_user_id
                  AND e.hire_date <= CURRENT_DATE
                  AND (e.termination_date IS NULL OR e.termination_date > CURRENT_DATE)
                FOR SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Employee account is inactive' USING ERRCODE = '42501';
                END IF;
            END IF;
            RETURN NEXT;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION create_booking(
            p_actor_user_id INTEGER,
            p_client_id INTEGER,
            p_computer_id INTEGER,
            p_start_time TIMESTAMPTZ,
            p_duration_minutes INTEGER,
            p_payment_method TEXT
        )
        RETURNS public.bookings
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            actor_role VARCHAR;
            employee_id INTEGER;
            client_user_id INTEGER;
            computer public.computers%ROWTYPE;
            selected_tariff_id INTEGER;
            operation_time TIMESTAMPTZ;
            booking_start TIMESTAMPTZ;
            booking_type VARCHAR(10);
            booking public.bookings%ROWTYPE;
            previous_actor TEXT;
        BEGIN
            SELECT a.actor_role, a.actor_employee_id INTO actor_role, employee_id
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;

            IF p_duration_minutes IS NULL OR p_duration_minutes < 60
                OR p_duration_minutes > 720 OR mod(p_duration_minutes, 30) <> 0
            THEN
                RAISE EXCEPTION 'Booking duration must be 60 to 720 minutes in 30-minute steps'
                    USING ERRCODE = '23514';
            END IF;

            SELECT c.user_id INTO client_user_id FROM public.clients AS c
            WHERE c.client_id = p_client_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Client % does not exist', p_client_id USING ERRCODE = '23503';
            END IF;

            IF actor_role = 'client' THEN
                IF client_user_id IS DISTINCT FROM p_actor_user_id THEN
                    RAISE EXCEPTION 'Clients may only book for themselves' USING ERRCODE = '42501';
                END IF;
                booking_type := 'online';
            ELSE
                booking_type := 'walk_in';
            END IF;

            SELECT c.* INTO computer FROM public.computers AS c
            WHERE c.computer_id = p_computer_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Computer % does not exist', p_computer_id USING ERRCODE = '23503';
            END IF;
            IF NOT computer.is_active OR EXISTS (
                SELECT 1 FROM public.maintenance AS m
                WHERE m.computer_id = p_computer_id AND m.status = 'open'
            ) THEN
                RAISE EXCEPTION 'Computer is unavailable' USING ERRCODE = '23514';
            END IF;

            LOCK TABLE public.tariffs IN SHARE MODE;
            operation_time := clock_timestamp();

            IF EXISTS (
                SELECT 1 FROM public.client_bans AS b
                WHERE b.client_id = p_client_id AND b.banned_at <= operation_time
                  AND (b.banned_until IS NULL OR b.banned_until > operation_time)
            ) THEN
                RAISE EXCEPTION 'Client is currently banned' USING ERRCODE = '23514';
            END IF;

            IF p_start_time IS NULL AND actor_role = 'employee' THEN
                booking_start := operation_time;
            ELSE
                booking_start := p_start_time;
            END IF;
            IF booking_start IS NULL OR NOT isfinite(booking_start)
                OR booking_start < operation_time
            THEN
                RAISE EXCEPTION 'Booking start must be finite and not in the past'
                    USING ERRCODE = '23514';
            END IF;

            SELECT t.tariff_id INTO selected_tariff_id
            FROM public.find_applicable_tariff(computer.computer_class, p_duration_minutes) AS t;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'No active tariff for this class and duration'
                    USING ERRCODE = '23514';
            END IF;

            previous_actor := current_setting('computer_club.actor_user_id', true);
            PERFORM set_config('computer_club.actor_user_id', p_actor_user_id::TEXT, true);

            INSERT INTO public.bookings (client_id, computer_id, employee_id, tariff_id,
                                         booking_type, start_time, end_time)
            VALUES (p_client_id, p_computer_id, employee_id, selected_tariff_id, booking_type,
                    booking_start, booking_start + make_interval(mins => p_duration_minutes))
            RETURNING * INTO booking;

            INSERT INTO public.payments (booking_id, operation_type, amount, payment_method)
            VALUES (booking.booking_id, 'payment', booking.total_price, p_payment_method);

            PERFORM set_config('computer_club.actor_user_id', COALESCE(previous_actor, ''), true);
            RETURN booking;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION cancel_booking_internal(
            p_actor_user_id INTEGER,
            p_booking_id INTEGER,
            p_by_club BOOLEAN
        )
        RETURNS public.bookings
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            actor_role VARCHAR;
            actor_client_id INTEGER;
            booking public.bookings%ROWTYPE;
            payment public.payments%ROWTYPE;
            previous_actor TEXT;
        BEGIN
            SELECT a.actor_role INTO actor_role
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;

            IF p_by_club AND actor_role <> 'employee' THEN
                RAISE EXCEPTION 'Club cancellation requires an employee' USING ERRCODE = '42501';
            END IF;
            IF actor_role = 'client' THEN
                SELECT c.client_id INTO actor_client_id FROM public.clients AS c
                WHERE c.user_id = p_actor_user_id FOR SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Client profile does not exist' USING ERRCODE = '42501';
                END IF;
            END IF;

            SELECT b.* INTO booking FROM public.bookings AS b
            WHERE b.booking_id = p_booking_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Booking % does not exist', p_booking_id USING ERRCODE = '23503';
            END IF;
            IF actor_role = 'client' AND booking.client_id IS DISTINCT FROM actor_client_id THEN
                RAISE EXCEPTION 'Clients may only cancel their own bookings' USING ERRCODE = '42501';
            END IF;
            IF booking.status <> 'confirmed' THEN
                RAISE EXCEPTION 'Only a confirmed booking can be cancelled' USING ERRCODE = '23514';
            END IF;
            IF (NOT p_by_club AND booking.start_time <= clock_timestamp())
                OR (p_by_club AND booking.end_time <= clock_timestamp())
            THEN
                RAISE EXCEPTION 'Booking can no longer be cancelled' USING ERRCODE = '23514';
            END IF;

            SELECT p.* INTO payment FROM public.payments AS p
            WHERE p.booking_id = booking.booking_id AND p.operation_type = 'payment';
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Booking has no original payment' USING ERRCODE = '23514';
            END IF;

            previous_actor := current_setting('computer_club.actor_user_id', true);
            PERFORM set_config('computer_club.actor_user_id', p_actor_user_id::TEXT, true);

            UPDATE public.bookings AS b SET status = 'cancelled'
            WHERE b.booking_id = p_booking_id RETURNING b.* INTO booking;
            INSERT INTO public.payments (booking_id, operation_type, amount, payment_method)
            VALUES (booking.booking_id, 'refund', payment.amount, payment.payment_method);

            PERFORM set_config('computer_club.actor_user_id', COALESCE(previous_actor, ''), true);
            RETURN booking;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION cancel_booking(p_actor_user_id INTEGER, p_booking_id INTEGER)
        RETURNS public.bookings
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
            SELECT * FROM public.cancel_booking_internal(p_actor_user_id, p_booking_id, false)
        $$
    """)
    op.execute("""
        CREATE FUNCTION cancel_booking_for_club(p_actor_user_id INTEGER, p_booking_id INTEGER)
        RETURNS public.bookings
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
            SELECT * FROM public.cancel_booking_internal(p_actor_user_id, p_booking_id, true)
        $$
    """)

    op.execute("REVOKE ALL ON FUNCTION write_financial_audit() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION resolve_booking_actor(INTEGER) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION create_booking(INTEGER, INTEGER, INTEGER, TIMESTAMPTZ, INTEGER, TEXT) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION cancel_booking_internal(INTEGER, INTEGER, BOOLEAN) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION cancel_booking(INTEGER, INTEGER) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION cancel_booking_for_club(INTEGER, INTEGER) FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP FUNCTION cancel_booking_for_club(INTEGER, INTEGER)")
    op.execute("DROP FUNCTION cancel_booking(INTEGER, INTEGER)")
    op.execute("DROP FUNCTION cancel_booking_internal(INTEGER, INTEGER, BOOLEAN)")
    op.execute("DROP FUNCTION create_booking(INTEGER, INTEGER, INTEGER, TIMESTAMPTZ, INTEGER, TEXT)")
    op.execute("DROP FUNCTION resolve_booking_actor(INTEGER)")
    op.execute("DROP TRIGGER trg_payments_audit ON payments")
    op.execute("DROP TRIGGER trg_bookings_audit ON bookings")
    op.execute("DROP FUNCTION write_financial_audit()")
