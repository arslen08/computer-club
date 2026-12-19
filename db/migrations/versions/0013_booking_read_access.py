from alembic import op


revision = "0013_booking_read_access"
down_revision = "0012_booking_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION read_bookings(
            p_actor_user_id INTEGER,
            p_booking_id INTEGER DEFAULT NULL,
            p_client_id INTEGER DEFAULT NULL,
            p_computer_id INTEGER DEFAULT NULL,
            p_status TEXT DEFAULT NULL,
            p_booking_type TEXT DEFAULT NULL,
            p_start_from TIMESTAMPTZ DEFAULT NULL,
            p_start_to TIMESTAMPTZ DEFAULT NULL
        )
        RETURNS SETOF public.bookings
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            actor_role VARCHAR;
            actor_client_id INTEGER;
        BEGIN
            SELECT a.actor_role INTO actor_role
            FROM public.resolve_booking_actor(p_actor_user_id) AS a;

            IF actor_role = 'client' THEN
                SELECT c.client_id INTO actor_client_id
                FROM public.clients AS c WHERE c.user_id = p_actor_user_id
                FOR SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Client profile does not exist' USING ERRCODE = '42501';
                END IF;
            END IF;

            RETURN QUERY
            SELECT b.* FROM public.bookings AS b
            WHERE (actor_role = 'employee' OR b.client_id = actor_client_id)
              AND (p_booking_id IS NULL OR b.booking_id = p_booking_id)
              AND (p_client_id IS NULL OR b.client_id = p_client_id)
              AND (p_computer_id IS NULL OR b.computer_id = p_computer_id)
              AND (p_status IS NULL OR b.status = p_status)
              AND (p_booking_type IS NULL OR b.booking_type = p_booking_type)
              AND (p_start_from IS NULL OR b.start_time >= p_start_from)
              AND (p_start_to IS NULL OR b.start_time < p_start_to);
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION read_booking_payments(p_actor_user_id INTEGER, p_booking_id INTEGER)
        RETURNS SETOF public.payments
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            IF p_booking_id IS NULL OR NOT EXISTS (
                SELECT 1 FROM public.read_bookings(p_actor_user_id, p_booking_id)
            ) THEN
                RAISE EXCEPTION 'Booking not found' USING ERRCODE = '23503';
            END IF;

            RETURN QUERY
            SELECT p.* FROM public.payments AS p
            WHERE p.booking_id = p_booking_id
            ORDER BY p.created_at, p.payment_id;
        END;
        $$
    """)

    op.execute("REVOKE ALL ON FUNCTION read_bookings(INTEGER, INTEGER, INTEGER, INTEGER, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION read_booking_payments(INTEGER, INTEGER) FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP FUNCTION read_booking_payments(INTEGER, INTEGER)")
    op.execute("DROP FUNCTION read_bookings(INTEGER, INTEGER, INTEGER, INTEGER, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ)")
