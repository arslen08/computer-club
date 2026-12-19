from alembic import op


revision = "0017_operational_reports"
down_revision = "0016_financial_reports"
branch_labels = None
depends_on = None


FUNCTIONS = (
    "get_available_computers(TIMESTAMPTZ, TIMESTAMPTZ, computer_class_enum)",
    "read_repeated_maintenance(INTEGER, DATE, DATE, INTEGER)",
    "read_computer_utilization(INTEGER, DATE, DATE)",
)


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION get_available_computers(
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
                    AND tstzrange(b.start_time, b.end_time, '[)') && tstzrange(p_start_time, p_end_time, '[)')
              );
        END;
        $$
    """)
    op.execute("""
        CREATE VIEW v_active_client_bans AS
        SELECT b.ban_id, b.client_id, b.employee_id, b.reason, b.banned_at, b.banned_until,
               c.full_name AS client_name, c.phone AS client_phone, e.full_name AS employee_name
        FROM public.client_bans AS b
        JOIN public.clients AS c ON c.client_id = b.client_id
        JOIN public.employees AS e ON e.employee_id = b.employee_id
        WHERE b.banned_at <= statement_timestamp()
          AND (b.banned_until IS NULL OR b.banned_until > statement_timestamp())
    """)
    op.execute("""
        CREATE FUNCTION read_repeated_maintenance(
            p_actor_user_id INTEGER, p_date_from DATE, p_date_to DATE, p_min_incidents INTEGER DEFAULT 2
        )
        RETURNS TABLE (
            computer_id INTEGER, inventory_number TEXT, computer_class public.computer_class_enum,
            incident_count BIGINT, last_reported_at TIMESTAMPTZ
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            PERFORM public.validate_report_period(p_date_from, p_date_to);
            IF p_min_incidents IS NULL OR p_min_incidents < 2 THEN
                RAISE EXCEPTION 'min_incidents must be at least 2' USING ERRCODE = '22023';
            END IF;

            RETURN QUERY
            SELECT c.computer_id, c.inventory_number::TEXT, c.computer_class,
                   COUNT(*), MAX(m.reported_at)
            FROM public.maintenance AS m
            JOIN public.computers AS c ON c.computer_id = m.computer_id
            WHERE m.reported_at >= (p_date_from::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
              AND m.reported_at < (p_date_to::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
            GROUP BY c.computer_id
            HAVING COUNT(*) >= p_min_incidents;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION read_computer_utilization(p_actor_user_id INTEGER, p_date_from DATE, p_date_to DATE)
        RETURNS TABLE (computers JSONB, by_class JSONB)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        DECLARE
            period_start TIMESTAMPTZ;
            period_end TIMESTAMPTZ;
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            PERFORM public.validate_report_period(p_date_from, p_date_to);
            period_start := p_date_from::TIMESTAMP AT TIME ZONE 'Europe/Moscow';
            period_end := p_date_to::TIMESTAMP AT TIME ZONE 'Europe/Moscow';

            RETURN QUERY
            WITH reservations AS (
                SELECT b.booking_id, b.computer_id, t.computer_class,
                       EXTRACT(EPOCH FROM LEAST(b.end_time, period_end)
                           - GREATEST(b.start_time, period_start)) AS reserved_seconds
                FROM public.bookings AS b
                JOIN public.tariffs AS t ON t.tariff_id = b.tariff_id
                WHERE b.status IN ('confirmed', 'no_show')
                  AND tstzrange(b.start_time, b.end_time, '[)') && tstzrange(period_start, period_end, '[)')
            ), computer_totals AS (
                SELECT c.computer_id, c.inventory_number, c.computer_class, c.is_active,
                       COUNT(r.booking_id) AS booking_count, COALESCE(SUM(r.reserved_seconds), 0) AS reserved_seconds
                FROM public.computers AS c
                LEFT JOIN reservations AS r ON r.computer_id = c.computer_id
                GROUP BY c.computer_id
            ), ranked AS (
                SELECT c.computer_id, c.inventory_number, c.computer_class, c.is_active, c.booking_count,
                       ROUND(c.reserved_seconds / 3600, 2)::TEXT AS reserved_hours,
                       RANK() OVER (ORDER BY c.reserved_seconds DESC) AS demand_rank
                FROM computer_totals AS c
            ), class_totals AS (
                SELECT pc_class.computer_class, COUNT(r.booking_id) AS booking_count,
                       ROUND(COALESCE(SUM(r.reserved_seconds), 0) / 3600, 2)::TEXT AS reserved_hours
                FROM unnest(enum_range(NULL::public.computer_class_enum)) AS pc_class(computer_class)
                LEFT JOIN reservations AS r ON r.computer_class = pc_class.computer_class
                GROUP BY pc_class.computer_class
            )
            SELECT COALESCE((SELECT jsonb_agg(r ORDER BY r.demand_rank, r.computer_id) FROM ranked AS r), '[]'::JSONB),
                   (SELECT jsonb_agg(c ORDER BY c.computer_class) FROM class_totals AS c);
        END;
        $$
    """)
    op.execute("REVOKE ALL ON v_active_client_bans FROM PUBLIC")
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    for signature in reversed(FUNCTIONS):
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP VIEW v_active_client_bans")
