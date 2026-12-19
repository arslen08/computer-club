from alembic import op


revision = "0012_booking_lifecycle"
down_revision = "0011_booking_transactions_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION validate_no_show_time()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.status = 'no_show' AND OLD.status IS DISTINCT FROM NEW.status
                AND clock_timestamp() < NEW.start_time + INTERVAL '15 minutes'
            THEN
                RAISE EXCEPTION 'The 15-minute waiting period has not elapsed'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_booking_no_show_time';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_bookings_no_show_time
        BEFORE UPDATE OF status ON bookings
        FOR EACH ROW EXECUTE FUNCTION validate_no_show_time()
    """)

    op.execute("""
        CREATE FUNCTION mark_booking_no_show(
            p_actor_user_id INTEGER,
            p_booking_id INTEGER
        )
        RETURNS public.bookings
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            actor_role VARCHAR;
            booking public.bookings%ROWTYPE;
            previous_actor TEXT;
        BEGIN
            SELECT a.actor_role INTO actor_role
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;
            IF actor_role <> 'employee' THEN
                RAISE EXCEPTION 'Only an employee may mark a booking as no-show'
                    USING ERRCODE = '42501';
            END IF;

            SELECT b.* INTO booking FROM public.bookings AS b
            WHERE b.booking_id = p_booking_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Booking % does not exist', p_booking_id USING ERRCODE = '23503';
            END IF;
            IF booking.status <> 'confirmed' THEN
                RAISE EXCEPTION 'Only a confirmed booking may be marked as no-show'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM public.assert_booking_financial_state(booking.booking_id);
            previous_actor := current_setting('computer_club.actor_user_id', true);
            PERFORM set_config('computer_club.actor_user_id', p_actor_user_id::TEXT, true);

            UPDATE public.bookings AS b SET status = 'no_show'
            WHERE b.booking_id = p_booking_id RETURNING b.* INTO booking;

            PERFORM set_config('computer_club.actor_user_id', COALESCE(previous_actor, ''), true);
            RETURN booking;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION extend_booking(
            p_actor_user_id INTEGER,
            p_booking_id INTEGER,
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
            booking public.bookings%ROWTYPE;
            extended_booking public.bookings%ROWTYPE;
            operation_time TIMESTAMPTZ;
        BEGIN
            SELECT a.actor_role INTO actor_role
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;
            IF actor_role <> 'employee' THEN
                RAISE EXCEPTION 'Only an employee may extend a booking'
                    USING ERRCODE = '42501';
            END IF;

            SELECT b.* INTO booking FROM public.bookings AS b
            WHERE b.booking_id = p_booking_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Booking % does not exist', p_booking_id USING ERRCODE = '23503';
            END IF;

            PERFORM 1 FROM public.clients AS c WHERE c.client_id = booking.client_id FOR UPDATE;
            PERFORM 1 FROM public.computers AS c WHERE c.computer_id = booking.computer_id FOR UPDATE;

            SELECT b.* INTO booking FROM public.bookings AS b
            WHERE b.booking_id = p_booking_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Booking % no longer exists', p_booking_id USING ERRCODE = '23503';
            END IF;

            operation_time := clock_timestamp();
            IF booking.status <> 'confirmed'
                OR operation_time < booking.start_time OR operation_time >= booking.end_time
            THEN
                RAISE EXCEPTION 'Only a current confirmed booking may be extended'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM public.assert_booking_financial_state(booking.booking_id);
            SELECT * INTO extended_booking FROM public.create_booking(
                p_actor_user_id, booking.client_id, booking.computer_id,
                booking.end_time, p_duration_minutes, p_payment_method
            );
            RETURN extended_booking;
        END;
        $$
    """)

    op.execute("REVOKE ALL ON FUNCTION validate_no_show_time() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION mark_booking_no_show(INTEGER, INTEGER) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION extend_booking(INTEGER, INTEGER, INTEGER, TEXT) FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP FUNCTION extend_booking(INTEGER, INTEGER, INTEGER, TEXT)")
    op.execute("DROP FUNCTION mark_booking_no_show(INTEGER, INTEGER)")
    op.execute("DROP TRIGGER trg_bookings_no_show_time ON bookings")
    op.execute("DROP FUNCTION validate_no_show_time()")
