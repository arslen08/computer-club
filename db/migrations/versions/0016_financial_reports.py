from alembic import op


revision = "0016_financial_reports"
down_revision = "0015_club_accounts"
branch_labels = None
depends_on = None


FUNCTIONS = (
    "validate_report_period(DATE, DATE)",
    "read_client_booking_history(INTEGER, INTEGER)",
    "rank_clients_by_spending(INTEGER, DATE, DATE)",
    "read_booking_statistics(INTEGER, DATE, DATE)",
    "read_daily_revenue(INTEGER, DATE, DATE)",
    "refresh_daily_revenue(INTEGER)",
)


def upgrade() -> None:
    op.execute("""
        CREATE VIEW v_booking_details AS
        SELECT b.booking_id, b.client_id, c.full_name AS client_name,
               b.computer_id, pc.inventory_number, b.employee_id,
               b.tariff_id, t.name AS tariff_name, t.computer_class,
               t.price_per_hour, b.booking_type, b.start_time, b.end_time,
               b.total_price, b.status, b.created_at,
               p.payment_id, p.payment_method, p.created_at AS paid_at,
               COALESCE(p.amount, 0) AS paid_amount,
               r.payment_id AS refund_id, r.created_at AS refunded_at,
               COALESCE(r.amount, 0) AS refunded_amount,
               COALESCE(p.amount, 0) - COALESCE(r.amount, 0) AS net_amount
        FROM public.bookings AS b
        JOIN public.clients AS c ON c.client_id = b.client_id
        JOIN public.computers AS pc ON pc.computer_id = b.computer_id
        JOIN public.tariffs AS t ON t.tariff_id = b.tariff_id
        LEFT JOIN public.payments AS p
            ON p.booking_id = b.booking_id AND p.operation_type = 'payment'
        LEFT JOIN public.payments AS r
            ON r.booking_id = b.booking_id AND r.operation_type = 'refund'
    """)
    op.execute("""
        CREATE MATERIALIZED VIEW mv_daily_revenue AS
        SELECT (p.created_at AT TIME ZONE 'Europe/Moscow')::DATE AS revenue_date,
               COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'payment'), 0) AS paid_amount,
               COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'refund'), 0) AS refunded_amount,
               SUM(CASE WHEN p.operation_type = 'payment' THEN p.amount ELSE -p.amount END) AS net_amount,
               COUNT(*) FILTER (WHERE p.operation_type = 'payment') AS paid_booking_count
        FROM public.payments AS p
        GROUP BY (p.created_at AT TIME ZONE 'Europe/Moscow')::DATE
    """)
    op.execute("CREATE UNIQUE INDEX ux_mv_daily_revenue_date ON mv_daily_revenue (revenue_date)")
    op.execute("REVOKE ALL ON v_booking_details, mv_daily_revenue FROM PUBLIC")

    op.execute("""
        CREATE FUNCTION validate_report_period(p_date_from DATE, p_date_to DATE)
        RETURNS VOID
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            IF p_date_from IS NULL OR p_date_to IS NULL OR
               NOT isfinite(p_date_from) OR NOT isfinite(p_date_to) OR p_date_from >= p_date_to
            THEN
                RAISE EXCEPTION 'date_to must be later than date_from and both dates must be finite'
                    USING ERRCODE = '22023';
            END IF;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION read_client_booking_history(p_actor_user_id INTEGER, p_client_id INTEGER)
        RETURNS SETOF public.v_booking_details
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            IF NOT EXISTS (SELECT 1 FROM public.clients AS c WHERE c.client_id = p_client_id) THEN
                RAISE EXCEPTION 'Client not found' USING ERRCODE = '23503';
            END IF;

            RETURN QUERY
            SELECT d.* FROM public.v_booking_details AS d
            WHERE d.client_id = p_client_id
            ORDER BY d.start_time DESC, d.booking_id DESC;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION rank_clients_by_spending(
            p_actor_user_id INTEGER, p_date_from DATE, p_date_to DATE
        )
        RETURNS TABLE (
            client_id INTEGER, client_name TEXT, paid_amount NUMERIC, refunded_amount NUMERIC,
            net_amount NUMERIC, spending_rank BIGINT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            PERFORM public.validate_report_period(p_date_from, p_date_to);

            RETURN QUERY
            WITH client_totals AS (
                SELECT b.client_id,
                       COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'payment'), 0) AS paid,
                       COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'refund'), 0) AS refunded
                FROM public.payments AS p
                JOIN public.bookings AS b ON b.booking_id = p.booking_id
                WHERE p.created_at >= (p_date_from::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
                  AND p.created_at < (p_date_to::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
                GROUP BY b.client_id
            )
            SELECT c.client_id, c.full_name::TEXT, t.paid, t.refunded, t.paid - t.refunded,
                   RANK() OVER (ORDER BY t.paid - t.refunded DESC)
            FROM client_totals AS t
            JOIN public.clients AS c ON c.client_id = t.client_id
            ORDER BY t.paid - t.refunded DESC, c.client_id;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION read_booking_statistics(
            p_actor_user_id INTEGER, p_date_from DATE, p_date_to DATE
        )
        RETURNS TABLE (
            computer_class public.computer_class_enum, booking_type TEXT, status TEXT,
            booking_count BIGINT, total_price NUMERIC
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            PERFORM public.validate_report_period(p_date_from, p_date_to);

            RETURN QUERY
            SELECT t.computer_class, b.booking_type::TEXT, b.status::TEXT,
                   COUNT(*), SUM(b.total_price)
            FROM public.bookings AS b
            JOIN public.tariffs AS t ON t.tariff_id = b.tariff_id
            WHERE b.start_time >= (p_date_from::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
              AND b.start_time < (p_date_to::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
            GROUP BY t.computer_class, b.booking_type, b.status
            ORDER BY t.computer_class, b.booking_type, b.status;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION read_daily_revenue(
            p_actor_user_id INTEGER, p_date_from DATE, p_date_to DATE
        )
        RETURNS TABLE (
            revenue_date DATE, paid_amount NUMERIC, refunded_amount NUMERIC, net_amount NUMERIC,
            paid_booking_count BIGINT, average_paid_check NUMERIC, previous_net_amount NUMERIC,
            net_change NUMERIC, net_change_percent NUMERIC, cumulative_net_amount NUMERIC
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            PERFORM public.validate_report_period(p_date_from, p_date_to);

            RETURN QUERY
            WITH calendar AS (
                SELECT p_date_from + g.day_offset AS day
                FROM generate_series(0, p_date_to - p_date_from - 1) AS g(day_offset)
            ), daily AS (
                SELECT c.day, COALESCE(m.paid_amount, 0) AS paid,
                       COALESCE(m.refunded_amount, 0) AS refunded,
                       COALESCE(m.net_amount, 0) AS net,
                       COALESCE(m.paid_booking_count, 0) AS paid_count
                FROM calendar AS c
                LEFT JOIN public.mv_daily_revenue AS m ON m.revenue_date = c.day
            ), metrics AS (
                SELECT d.*,
                       ROUND(d.paid / NULLIF(d.paid_count, 0), 2) AS average_check
                FROM daily AS d
            ), dynamics AS (
                SELECT m.*, LAG(m.net) OVER (ORDER BY m.day) AS previous_net,
                       SUM(m.net) OVER (ORDER BY m.day ROWS UNBOUNDED PRECEDING) AS cumulative_net
                FROM metrics AS m
            )
            SELECT d.day, d.paid, d.refunded, d.net, d.paid_count, d.average_check,
                   d.previous_net, d.net - d.previous_net,
                   ROUND(100 * (d.net - d.previous_net) / NULLIF(ABS(d.previous_net), 0), 2),
                   d.cumulative_net
            FROM dynamics AS d
            ORDER BY d.day;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION refresh_daily_revenue(p_actor_user_id INTEGER)
        RETURNS VOID
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            PERFORM public.require_club_employee(p_actor_user_id);
            REFRESH MATERIALIZED VIEW CONCURRENTLY public.mv_daily_revenue;
        END;
        $$
    """)
    for function in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC")


def downgrade() -> None:
    for function in reversed(FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
    op.execute("DROP MATERIALIZED VIEW mv_daily_revenue")
    op.execute("DROP VIEW v_booking_details")
