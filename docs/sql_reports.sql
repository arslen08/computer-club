\set ON_ERROR_STOP on
\pset pager off

SELECT u.user_id AS employee_actor
FROM users AS u JOIN employees AS e USING (user_id)
WHERE u.username = 'demo-employee-001'
  AND e.hire_date <= CURRENT_DATE
  AND (e.termination_date IS NULL OR e.termination_date > CURRENT_DATE)
\gset

SELECT c.client_id AS demo_client
FROM clients AS c JOIN users AS u USING (user_id)
WHERE u.username = 'demo-client-00001'
\gset

WITH reference AS (SELECT clock_timestamp() AS moment)
SELECT
    (moment AT TIME ZONE 'Europe/Moscow')::DATE - 30 AS date_from,
    (moment AT TIME ZONE 'Europe/Moscow')::DATE + 8 AS date_to,
    (moment AT TIME ZONE 'Europe/Moscow')::DATE - 150 AS maintenance_from,
    moment + INTERVAL '10 days' AS search_start,
    moment + INTERVAL '10 days 2 hours' AS search_end
FROM reference
\gset

\echo Q1
SELECT computer_id, inventory_number, computer_class, cpu, gpu
FROM get_available_computers(:'search_start'::TIMESTAMPTZ, :'search_end'::TIMESTAMPTZ, NULL)
ORDER BY inventory_number;

\echo Q2
SELECT booking_id, start_time, end_time, inventory_number, tariff_name,
       status, total_price, paid_amount, refunded_amount, net_amount
FROM read_client_booking_history(:employee_actor, :demo_client)
ORDER BY start_time DESC, booking_id DESC
LIMIT 20;

\echo Q3
SELECT ban_id, client_id, client_name, reason, banned_at, banned_until
FROM v_active_client_bans
ORDER BY banned_at DESC, ban_id DESC;

\echo Q4
SELECT * FROM read_repeated_maintenance(:employee_actor, :'maintenance_from'::DATE, :'date_to'::DATE, 2)
ORDER BY incident_count DESC, computer_id;

\echo Q5
SELECT * FROM rank_clients_by_spending(:employee_actor, :'date_from'::DATE, :'date_to'::DATE)
ORDER BY spending_rank, client_id LIMIT 10;

\echo Q6
SELECT * FROM read_booking_statistics(:employee_actor, :'date_from'::DATE, :'date_to'::DATE);

\echo Q7
SELECT refresh_daily_revenue(:employee_actor);
SELECT * FROM read_daily_revenue(:employee_actor, :'date_from'::DATE, :'date_to'::DATE)
ORDER BY revenue_date;

\echo Q8
WITH report AS (
    SELECT * FROM read_computer_utilization(:employee_actor, :'date_from'::DATE, :'date_to'::DATE)
)
SELECT jsonb_pretty(by_class) AS classes,
       (SELECT jsonb_agg(item ORDER BY position)
        FROM (SELECT item, position
              FROM jsonb_array_elements(computers) WITH ORDINALITY AS ranked(item, position)
              ORDER BY position LIMIT 5) AS top_computers) AS top_five
FROM report;
