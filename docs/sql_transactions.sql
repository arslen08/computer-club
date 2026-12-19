\set ON_ERROR_STOP on
\pset pager off

SELECT u.user_id AS client_actor, c.client_id AS demo_client
FROM users AS u JOIN clients AS c USING (user_id)
WHERE u.username = 'demo-client-00001'
\gset

SELECT clock_timestamp() + INTERVAL '10 days' AS demo_start
\gset

SELECT computer_id AS demo_computer
FROM get_available_computers(:'demo_start'::TIMESTAMPTZ,
    :'demo_start'::TIMESTAMPTZ + INTERVAL '2 hours', 'standard')
ORDER BY computer_id LIMIT 1
\gset

BEGIN;
SELECT booking_id AS demo_booking
FROM create_booking(:client_actor, :demo_client, :demo_computer, :'demo_start'::TIMESTAMPTZ, 120, 'card')
\gset
COMMIT;

\echo Payment committed
SELECT booking_id, status, paid_amount, refunded_amount, net_amount
FROM v_booking_details WHERE booking_id=:demo_booking;

BEGIN;
SELECT booking_id, status FROM cancel_booking(:client_actor, :demo_booking);
SELECT booking_id, status, paid_amount, refunded_amount, net_amount
FROM v_booking_details WHERE booking_id=:demo_booking;
ROLLBACK;

\echo Cancellation rolled back
SELECT booking_id, status, paid_amount, refunded_amount, net_amount
FROM v_booking_details WHERE booking_id=:demo_booking;

BEGIN;
SELECT booking_id, status FROM cancel_booking(:client_actor, :demo_booking);
COMMIT;

\echo Cancellation committed
SELECT booking_id, status, paid_amount, refunded_amount, net_amount
FROM v_booking_details WHERE booking_id=:demo_booking;
SELECT operation_type, amount, payment_method, created_at
FROM payments WHERE booking_id=:demo_booking ORDER BY created_at, payment_id;

SELECT table_name, action, user_id, old_data, new_data, created_at
FROM audit_log
WHERE (table_name='bookings' AND record_id=:demo_booking)
   OR (table_name='payments' AND record_id IN
       (SELECT payment_id FROM payments WHERE booking_id=:demo_booking))
ORDER BY audit_id;
