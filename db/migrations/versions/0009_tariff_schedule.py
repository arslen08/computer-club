from alembic import op


revision = "0009_tariff_schedule"
down_revision = "0008_maintenance_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION replace_tariff_schedule(
            p_computer_class public.computer_class_enum,
            p_tariffs JSONB
        )
        RETURNS SETOF public.tariffs
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            IF p_computer_class IS NULL OR jsonb_typeof(p_tariffs) IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION 'A computer class and an array of tariffs are required'
                    USING ERRCODE = '22023';
            END IF;

            LOCK TABLE public.tariffs IN SHARE ROW EXCLUSIVE MODE;

            UPDATE public.tariffs AS t SET is_active = FALSE
            WHERE t.computer_class = p_computer_class AND t.is_active
              AND NOT EXISTS (
                  SELECT 1
                  FROM jsonb_to_recordset(p_tariffs) AS r(
                      name TEXT, min_duration_minutes INTEGER, max_duration_minutes INTEGER,
                      price_per_hour NUMERIC(8,2)
                  )
                  WHERE ROW(r.name, r.min_duration_minutes, r.max_duration_minutes, r.price_per_hour)
                        IS NOT DISTINCT FROM
                        ROW(t.name, t.min_duration_minutes, t.max_duration_minutes, t.price_per_hour)
              );

            INSERT INTO public.tariffs (
                name, computer_class, min_duration_minutes, max_duration_minutes, price_per_hour
            )
            SELECT r.name, p_computer_class, r.min_duration_minutes, r.max_duration_minutes,
                   r.price_per_hour
            FROM jsonb_to_recordset(p_tariffs) AS r(
                name TEXT, min_duration_minutes INTEGER, max_duration_minutes INTEGER,
                price_per_hour NUMERIC(8,2)
            )
            WHERE NOT EXISTS (
                SELECT 1 FROM public.tariffs AS t
                WHERE t.computer_class = p_computer_class AND t.is_active
                  AND ROW(t.name, t.min_duration_minutes, t.max_duration_minutes, t.price_per_hour)
                      IS NOT DISTINCT FROM
                      ROW(r.name, r.min_duration_minutes, r.max_duration_minutes, r.price_per_hour)
            );

            IF (
                SELECT count(*) FROM public.tariffs AS t
                WHERE t.computer_class = p_computer_class AND t.is_active
            ) <> jsonb_array_length(p_tariffs) THEN
                RAISE EXCEPTION 'Duplicate tariffs in the schedule'
                    USING ERRCODE = '23P01', CONSTRAINT = 'ex_tariffs_class_duration';
            END IF;

            IF (
                SELECT int4range(60, 721) <@ range_agg(
                    int4range(t.min_duration_minutes, t.max_duration_minutes, '[)')
                )
                FROM public.tariffs AS t
                WHERE t.computer_class = p_computer_class AND t.is_active
            ) IS NOT TRUE THEN
                RAISE EXCEPTION 'The schedule must cover every minute from 60 through 720'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_tariff_schedule_coverage';
            END IF;

            IF EXISTS (
                SELECT 1
                FROM (
                    SELECT quote.total_price,
                           lag(quote.total_price) OVER (ORDER BY duration.minutes) AS previous_price
                    FROM generate_series(60, 720, 30) AS duration(minutes)
                    CROSS JOIN LATERAL public.find_applicable_tariff(
                        p_computer_class, duration.minutes
                    ) AS quote
                ) AS prices
                WHERE prices.total_price < prices.previous_price
                   OR prices.total_price > 999999.99
            ) THEN
                RAISE EXCEPTION 'Total prices must be nondecreasing and fit the booking price column'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_tariff_schedule_total_price';
            END IF;

            RETURN QUERY
            SELECT t.* FROM public.tariffs AS t
            WHERE t.computer_class = p_computer_class AND t.is_active;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION replace_tariff_schedule(computer_class_enum, JSONB) FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP FUNCTION replace_tariff_schedule(computer_class_enum, JSONB)")
