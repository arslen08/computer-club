from alembic import op


revision = "0020_financial_consistency"
down_revision = "0019_availability_index"
branch_labels = None
depends_on = None


CREATE_BOOKING = """
CREATE OR REPLACE FUNCTION create_booking(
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
                                 booking_type, start_time, end_time{timestamp_column})
    VALUES (p_client_id, p_computer_id, employee_id, selected_tariff_id, booking_type,
            booking_start, booking_start + make_interval(mins => p_duration_minutes){timestamp_value})
    RETURNING * INTO booking;

    INSERT INTO public.payments (booking_id, operation_type, amount, payment_method{timestamp_column})
    VALUES (booking.booking_id, 'payment', booking.total_price, p_payment_method{timestamp_value});

    PERFORM set_config('computer_club.actor_user_id', COALESCE(previous_actor, ''), true);
    RETURN booking;
END;
$$
"""


CANCEL_BOOKING_INTERNAL = """
CREATE OR REPLACE FUNCTION cancel_booking_internal(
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
    previous_actor TEXT;{time_declaration}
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
{time_assignment}    IF (NOT p_by_club AND booking.start_time <= {cutoff})
        OR (p_by_club AND booking.end_time <= {cutoff})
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
    INSERT INTO public.payments (booking_id, operation_type, amount, payment_method{timestamp_column})
    VALUES (booking.booking_id, 'refund', payment.amount, payment.payment_method{timestamp_value});

    PERFORM set_config('computer_club.actor_user_id', COALESCE(previous_actor, ''), true);
    RETURN booking;
END;
$$
"""


VALIDATE_PAYMENT_OPERATION = """
CREATE OR REPLACE FUNCTION validate_payment_operation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    booking public.bookings%ROWTYPE;
    original_payment public.payments%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Payment and refund records are immutable'
            USING ERRCODE = '23514';
    END IF;

    SELECT b.* INTO booking FROM public.bookings AS b
    WHERE b.booking_id = NEW.booking_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Booking % does not exist', NEW.booking_id
            USING ERRCODE = '23503';
    END IF;

    IF NEW.operation_type = 'payment' THEN
        IF booking.status <> 'confirmed' OR NEW.amount IS DISTINCT FROM booking.total_price THEN
            RAISE EXCEPTION 'Payment must equal the total price of a confirmed booking'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_payment_booking_amount';
        END IF;{payment_time_validation}
    ELSIF NEW.operation_type = 'refund' THEN
        SELECT p.* INTO original_payment FROM public.payments AS p
        WHERE p.booking_id = NEW.booking_id AND p.operation_type = 'payment';
        IF NOT FOUND OR booking.status <> 'cancelled'
            OR NEW.amount IS DISTINCT FROM original_payment.amount
            OR NEW.payment_method IS DISTINCT FROM original_payment.payment_method
        THEN
            RAISE EXCEPTION 'Refund must match the original payment of a cancelled booking'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_refund_original_payment';
        END IF;{refund_time_validation}
    END IF;
    RETURN NEW;
END;
$$
"""


REFRESH_DAILY_REVENUE = """
CREATE OR REPLACE FUNCTION refresh_daily_revenue(p_actor_user_id INTEGER)
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM public.require_club_employee(p_actor_user_id);
{lock}    REFRESH MATERIALIZED VIEW CONCURRENTLY public.mv_daily_revenue;
END;
$$
"""


PAYMENT_TIME_VALIDATION = """
        IF NOT isfinite(NEW.created_at) OR NEW.created_at < booking.created_at THEN
            RAISE EXCEPTION 'Payment time must be finite and no earlier than booking creation'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_payment_created_at';
        END IF;"""


REFUND_TIME_VALIDATION = """
        IF NOT isfinite(NEW.created_at) OR NEW.created_at < original_payment.created_at THEN
            RAISE EXCEPTION 'Refund time must be finite and no earlier than the original payment'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_refund_created_at';
        END IF;"""


def upgrade() -> None:
    op.execute(CREATE_BOOKING.format(timestamp_column=", created_at", timestamp_value=", operation_time"))
    op.execute(CANCEL_BOOKING_INTERNAL.format(
        time_declaration="\n    operation_time TIMESTAMPTZ;",
        time_assignment="    operation_time := clock_timestamp();\n",
        cutoff="operation_time",
        timestamp_column=", created_at",
        timestamp_value=", operation_time",
    ))
    op.execute(VALIDATE_PAYMENT_OPERATION.format(
        payment_time_validation=PAYMENT_TIME_VALIDATION, refund_time_validation=REFUND_TIME_VALIDATION,
    ))
    op.execute(REFRESH_DAILY_REVENUE.format(
        lock="    PERFORM pg_advisory_xact_lock('public.mv_daily_revenue'::regclass::oid::bigint);\n",
    ))
    op.execute("ALTER TABLE public.bookings ALTER COLUMN created_at SET DEFAULT clock_timestamp()")
    op.execute("ALTER TABLE public.payments ALTER COLUMN created_at SET DEFAULT clock_timestamp()")
    op.execute("ALTER TABLE public.audit_log ALTER COLUMN created_at SET DEFAULT clock_timestamp()")


def downgrade() -> None:
    op.execute("ALTER TABLE public.audit_log ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP")
    op.execute("ALTER TABLE public.payments ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP")
    op.execute("ALTER TABLE public.bookings ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP")
    op.execute(REFRESH_DAILY_REVENUE.format(lock=""))
    op.execute(VALIDATE_PAYMENT_OPERATION.format(payment_time_validation="", refund_time_validation=""))
    op.execute(CANCEL_BOOKING_INTERNAL.format(
        time_declaration="", time_assignment="", cutoff="clock_timestamp()", timestamp_column="", timestamp_value="",
    ))
    op.execute(CREATE_BOOKING.format(timestamp_column="", timestamp_value=""))
