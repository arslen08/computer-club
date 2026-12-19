from alembic import op


revision = "0019_availability_index"
down_revision = "0018_booking_history_index"
branch_labels = None
depends_on = None


AVAILABILITY = """
    CREATE OR REPLACE FUNCTION get_available_computers(
        p_start_time TIMESTAMPTZ, p_end_time TIMESTAMPTZ,
        p_computer_class public.computer_class_enum DEFAULT NULL
    )
    RETURNS TABLE (
        computer_id INTEGER, config_id INTEGER, inventory_number TEXT,
        computer_class public.computer_class_enum, cpu TEXT, gpu TEXT,
        ram_gb INTEGER, storage_gb INTEGER, monitor_hz INTEGER
    )
    LANGUAGE plpgsql
    STABLE
    SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp
    AS $$
    BEGIN
        IF p_start_time IS NULL OR p_end_time IS NULL OR NOT isfinite(p_start_time)
           OR NOT isfinite(p_end_time) OR p_start_time >= p_end_time
        THEN
            RAISE EXCEPTION 'end_time must be later than start_time and both times must be finite'
                USING ERRCODE = '22023';
        END IF;

        RETURN QUERY
        SELECT c.computer_id, c.config_id, c.inventory_number::TEXT, c.computer_class,
               cfg.cpu::TEXT, cfg.gpu::TEXT, cfg.ram_gb, cfg.storage_gb, cfg.monitor_hz
        FROM public.computers AS c
        JOIN public.computer_configs AS cfg ON cfg.config_id = c.config_id
        WHERE c.is_active
          AND (p_computer_class IS NULL OR c.computer_class = p_computer_class)
          AND NOT EXISTS (
              SELECT 1 FROM public.maintenance AS m
              WHERE m.computer_id = c.computer_id AND m.status = 'open'
          )
          AND NOT EXISTS (
              SELECT 1 FROM public.bookings AS b
              WHERE b.computer_id = c.computer_id AND b.status = 'confirmed'
                AND {overlap}
          );
    END;
    $$
"""


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_bookings_confirmed_computer_end ON public.bookings (computer_id, end_time)
        INCLUDE (start_time) WHERE status = 'confirmed'
    """)
    op.execute(AVAILABILITY.format(overlap="b.start_time < p_end_time AND b.end_time > p_start_time"))


def downgrade() -> None:
    op.execute(AVAILABILITY.format(
        overlap="tstzrange(b.start_time, b.end_time, '[)') && tstzrange(p_start_time, p_end_time, '[)')"
    ))
    op.execute("DROP INDEX public.ix_bookings_confirmed_computer_end")
