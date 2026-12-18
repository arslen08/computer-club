"""Require a tariff and enforce booking tariff applicability and price."""

from alembic import op

revision = "0007_booking_tariff_validation"
down_revision = "0006_tariff_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE bookings IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM bookings WHERE tariff_id IS NULL) THEN
                RAISE EXCEPTION 'Map existing bookings to their historical tariffs before continuing'
                    USING ERRCODE = '23502';
            END IF;

            IF EXISTS (
                SELECT 1 FROM bookings AS b
                JOIN tariffs AS t ON t.tariff_id = b.tariff_id
                WHERE NOT isfinite(b.start_time) OR NOT isfinite(b.end_time)
            ) THEN
                RAISE EXCEPTION 'Existing booking has a non-finite interval'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1 FROM bookings AS b
                JOIN tariffs AS t ON t.tariff_id = b.tariff_id
                CROSS JOIN LATERAL (
                    SELECT extract(epoch FROM b.end_time - b.start_time) / 60 AS minutes
                ) AS d
                WHERE d.minutes < t.min_duration_minutes
                   OR (t.max_duration_minutes IS NOT NULL AND d.minutes >= t.max_duration_minutes)
                   OR b.total_price <> public.calculate_booking_price(d.minutes, t.price_per_hour)
            ) THEN
                RAISE EXCEPTION 'Historical tariff mapping does not match the booking duration or price'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $$
    """)
    op.execute("ALTER TABLE bookings ALTER COLUMN tariff_id SET NOT NULL")

    op.execute("""
        CREATE FUNCTION validate_booking_tariff()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            selected_class public.computer_class_enum;
            selected_tariff public.tariffs%ROWTYPE;
            duration_minutes NUMERIC;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF ROW(NEW.computer_id, NEW.tariff_id, NEW.start_time, NEW.end_time)
                   IS NOT DISTINCT FROM
                   ROW(OLD.computer_id, OLD.tariff_id, OLD.start_time, OLD.end_time)
                THEN
                    IF NEW.total_price IS DISTINCT FROM OLD.total_price THEN
                        RAISE EXCEPTION 'Booking price can only change with its pricing parameters'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END IF;
            END IF;

            IF NEW.start_time IS NULL OR NEW.end_time IS NULL
                OR NOT isfinite(NEW.start_time) OR NOT isfinite(NEW.end_time)
                OR NEW.end_time <= NEW.start_time
            THEN
                RAISE EXCEPTION 'Booking must have a finite positive interval'
                    USING ERRCODE = '23514';
            END IF;
            duration_minutes := extract(epoch FROM NEW.end_time - NEW.start_time) / 60;

            -- Serialize pricing with class changes and tariff deactivation.
            SELECT c.computer_class INTO selected_class
            FROM public.computers AS c
            WHERE c.computer_id = NEW.computer_id
            FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Computer % does not exist', NEW.computer_id
                    USING ERRCODE = '23503';
            END IF;

            SELECT t.* INTO selected_tariff
            FROM public.tariffs AS t
            WHERE t.tariff_id = NEW.tariff_id
            FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Tariff % does not exist', NEW.tariff_id
                    USING ERRCODE = '23503';
            END IF;

            IF selected_class <> selected_tariff.computer_class
                OR NOT selected_tariff.is_active
                OR duration_minutes < selected_tariff.min_duration_minutes
                OR (
                    selected_tariff.max_duration_minutes IS NOT NULL
                    AND duration_minutes >= selected_tariff.max_duration_minutes
                )
            THEN
                RAISE EXCEPTION 'Tariff is not applicable to this computer and duration'
                    USING ERRCODE = '23514';
            END IF;

            NEW.total_price := public.calculate_booking_price(
                duration_minutes, selected_tariff.price_per_hour
            );
            RETURN NEW;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION validate_booking_tariff() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER trg_bookings_validate_tariff
        BEFORE INSERT OR UPDATE OF computer_id, tariff_id, start_time, end_time, total_price
        ON bookings
        FOR EACH ROW EXECUTE FUNCTION validate_booking_tariff()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_bookings_validate_tariff ON bookings")
    op.execute("DROP FUNCTION validate_booking_tariff()")
    op.execute("ALTER TABLE bookings ALTER COLUMN tariff_id DROP NOT NULL")
