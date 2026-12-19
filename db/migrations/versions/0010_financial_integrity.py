from alembic import op


revision = "0010_financial_integrity"
down_revision = "0009_tariff_schedule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE bookings, payments IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE FUNCTION assert_booking_financial_state(p_booking_id INTEGER)
        RETURNS VOID
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            booking public.bookings%ROWTYPE;
            payment public.payments%ROWTYPE;
            refund public.payments%ROWTYPE;
        BEGIN
            SELECT b.* INTO booking FROM public.bookings AS b
            WHERE b.booking_id = p_booking_id;
            IF NOT FOUND THEN
                RETURN;
            END IF;

            SELECT p.* INTO payment FROM public.payments AS p
            WHERE p.booking_id = p_booking_id AND p.operation_type = 'payment';
            IF NOT FOUND OR payment.amount IS DISTINCT FROM booking.total_price THEN
                RAISE EXCEPTION 'Booking % must have a payment equal to its total price', p_booking_id
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_booking_payment_required';
            END IF;

            SELECT p.* INTO refund FROM public.payments AS p
            WHERE p.booking_id = p_booking_id AND p.operation_type = 'refund';

            IF booking.status = 'cancelled' THEN
                IF NOT FOUND OR refund.amount IS DISTINCT FROM payment.amount
                    OR refund.payment_method IS DISTINCT FROM payment.payment_method
                THEN
                    RAISE EXCEPTION 'Cancelled booking % must have a full refund', p_booking_id
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_booking_refund_required';
                END IF;
            ELSIF FOUND THEN
                RAISE EXCEPTION 'Only cancelled bookings may have a refund'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_booking_refund_status';
            END IF;
        END;
        $$
    """)
    op.execute("""
        DO $$
        BEGIN
            PERFORM public.assert_booking_financial_state(b.booking_id)
            FROM public.bookings AS b;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION guard_booking_update()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            IF NEW.booking_id IS DISTINCT FROM OLD.booking_id THEN
                RAISE EXCEPTION 'Booking identifier is immutable'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.status IS DISTINCT FROM OLD.status
                AND NOT (OLD.status = 'confirmed' AND NEW.status IN ('cancelled', 'no_show'))
            THEN
                RAISE EXCEPTION 'Invalid booking status transition'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_booking_status_transition';
            END IF;

            IF ROW(NEW.client_id, NEW.computer_id, NEW.employee_id, NEW.booking_type,
                   NEW.start_time, NEW.end_time, NEW.tariff_id, NEW.total_price, NEW.created_at)
               IS DISTINCT FROM
               ROW(OLD.client_id, OLD.computer_id, OLD.employee_id, OLD.booking_type,
                   OLD.start_time, OLD.end_time, OLD.tariff_id, OLD.total_price, OLD.created_at)
               AND EXISTS (
                   SELECT 1 FROM public.payments AS p
                   WHERE p.booking_id = OLD.booking_id AND p.operation_type = 'payment'
               )
            THEN
                RAISE EXCEPTION 'Paid booking terms are immutable; cancel and create a new booking'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_paid_booking_terms';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_bookings_financial_guard
        BEFORE UPDATE ON bookings
        FOR EACH ROW EXECUTE FUNCTION guard_booking_update()
    """)

    op.execute("""
        CREATE FUNCTION validate_payment_operation()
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
                END IF;
            ELSIF NEW.operation_type = 'refund' THEN
                SELECT p.* INTO original_payment FROM public.payments AS p
                WHERE p.booking_id = NEW.booking_id AND p.operation_type = 'payment';
                IF NOT FOUND OR booking.status <> 'cancelled'
                    OR NEW.amount IS DISTINCT FROM original_payment.amount
                    OR NEW.payment_method IS DISTINCT FROM original_payment.payment_method
                THEN
                    RAISE EXCEPTION 'Refund must match the original payment of a cancelled booking'
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_refund_original_payment';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_payments_validate_operation
        BEFORE INSERT OR UPDATE OR DELETE ON payments
        FOR EACH ROW EXECUTE FUNCTION validate_payment_operation()
    """)

    op.execute("""
        CREATE FUNCTION check_booking_financial_state()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.assert_booking_financial_state(NEW.booking_id);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_bookings_financial_state
        AFTER INSERT OR UPDATE ON bookings
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION check_booking_financial_state()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_payments_financial_state
        AFTER INSERT ON payments
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION check_booking_financial_state()
    """)

    op.execute("REVOKE ALL ON FUNCTION assert_booking_financial_state(INTEGER) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION guard_booking_update() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION validate_payment_operation() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION check_booking_financial_state() FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_payments_financial_state ON payments")
    op.execute("DROP TRIGGER trg_bookings_financial_state ON bookings")
    op.execute("DROP FUNCTION check_booking_financial_state()")
    op.execute("DROP TRIGGER trg_payments_validate_operation ON payments")
    op.execute("DROP FUNCTION validate_payment_operation()")
    op.execute("DROP TRIGGER trg_bookings_financial_guard ON bookings")
    op.execute("DROP FUNCTION guard_booking_update()")
    op.execute("DROP FUNCTION assert_booking_financial_state(INTEGER)")
