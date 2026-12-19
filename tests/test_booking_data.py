from datetime import date

import pytest

from scripts.club_csv import ImportDataError
from scripts.generate_booking_data import generate_bookings
from scripts.generate_club_data import generate_bundle
from scripts.import_club_data import import_bundle


AS_OF = date(2025, 6, 15)


@pytest.fixture
def booking_data_database(test_database, tmp_path):
    engine, upgrade = test_database
    upgrade()
    directory = tmp_path / "club-data"
    generate_bundle(directory, seed=25, as_of=AS_OF, clients=105, employees=5, computers=24)
    import_bundle(directory, engine.url, "sample-import-password")
    return engine


def count_history(connection):
    return connection.exec_driver_sql("""
        SELECT (SELECT count(*) FROM bookings), (SELECT count(*) FROM payments),
               (SELECT count(*) FROM audit_log WHERE table_name IN ('bookings', 'payments'))
    """).one()


def verify_bookings(connection):
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM bookings AS b JOIN tariffs AS t USING (tariff_id)
        JOIN computers AS c USING (computer_id)
        WHERE t.computer_class <> c.computer_class OR NOT t.is_active OR
              EXTRACT(EPOCH FROM b.end_time - b.start_time) / 60 NOT BETWEEN 60 AND 720 OR
              MOD(EXTRACT(EPOCH FROM b.end_time - b.start_time) / 60, 30) <> 0 OR
              b.total_price <> calculate_booking_price(EXTRACT(EPOCH FROM b.end_time - b.start_time) / 60,
                                                       t.price_per_hour)
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*)
        FROM bookings AS b
        LEFT JOIN payments AS p ON p.booking_id = b.booking_id AND p.operation_type = 'payment'
        LEFT JOIN payments AS r ON r.booking_id = b.booking_id AND r.operation_type = 'refund'
        WHERE p.payment_id IS NULL OR p.amount <> b.total_price OR p.created_at <> b.created_at OR
              (b.status = 'cancelled' AND (
                  r.payment_id IS NULL OR r.amount <> p.amount OR r.payment_method <> p.payment_method OR
                  r.created_at < p.created_at OR r.created_at >= b.start_time
              )) OR (b.status <> 'cancelled' AND r.payment_id IS NOT NULL)
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM bookings AS b JOIN clients AS c USING (client_id)
        LEFT JOIN employees AS e USING (employee_id)
        LEFT JOIN users AS u ON u.user_id = COALESCE(e.user_id, c.user_id)
        WHERE b.created_at > b.start_time OR
              c.registration_date > (b.created_at AT TIME ZONE 'Europe/Moscow')::DATE OR
              (b.booking_type = 'online' AND (c.user_id IS NULL OR u.created_at > b.created_at)) OR
              (b.booking_type = 'walk_in' AND (
                  e.employee_id IS NULL OR u.created_at > b.created_at OR
                  e.hire_date > (b.created_at AT TIME ZONE 'Europe/Moscow')::DATE OR
                  e.termination_date <= (b.created_at AT TIME ZONE 'Europe/Moscow')::DATE
              )) OR (b.status = 'no_show' AND b.start_time + INTERVAL '15 minutes' > clock_timestamp())
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM bookings AS b
        WHERE EXISTS (
            SELECT 1 FROM maintenance AS m WHERE m.computer_id = b.computer_id
            AND tstzrange(m.reported_at, m.resolved_at, '[)') && tstzrange(b.created_at, b.end_time, '[)')
        ) OR EXISTS (
            SELECT 1 FROM client_bans AS c WHERE c.client_id = b.client_id
            AND tstzrange(c.banned_at, c.banned_until, '[)') && tstzrange(b.created_at, b.end_time, '[)')
        )
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM (
            SELECT start_time, LAG(end_time) OVER (PARTITION BY computer_id ORDER BY start_time) AS previous_end
            FROM bookings
        ) AS intervals WHERE previous_end > start_time
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM (
            SELECT start_time, LAG(end_time) OVER (PARTITION BY client_id ORDER BY start_time) AS previous_end
            FROM bookings
        ) AS intervals WHERE previous_end > start_time
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM bookings AS b JOIN clients AS c USING (client_id)
        LEFT JOIN employees AS e USING (employee_id)
        LEFT JOIN audit_log AS a ON a.table_name='bookings' AND a.record_id=b.booking_id AND a.action='INSERT'
        WHERE a.audit_id IS NULL OR a.user_id IS DISTINCT FROM COALESCE(e.user_id, c.user_id)
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT count(*) FROM payments AS p JOIN bookings AS b USING (booking_id)
        JOIN audit_log AS a ON a.table_name='payments' AND a.record_id=p.payment_id AND a.action='INSERT'
        LEFT JOIN audit_log AS event ON event.table_name='bookings' AND event.record_id=b.booking_id
            AND event.action=CASE WHEN p.operation_type='payment' THEN 'INSERT' ELSE 'UPDATE' END
        WHERE event.audit_id IS NULL OR a.user_id IS DISTINCT FROM event.user_id
    """).scalar_one() == 0
    assert connection.exec_driver_sql("""
        SELECT
            (SELECT SUM(net_amount) FROM mv_daily_revenue) =
            (SELECT SUM(CASE WHEN operation_type = 'payment' THEN amount ELSE -amount END) FROM payments)
    """).scalar_one()


def verify_generated_reports(connection):
    employee = connection.exec_driver_sql("""
        SELECT user_id FROM employees
        WHERE hire_date <= CURRENT_DATE AND (termination_date IS NULL OR termination_date > CURRENT_DATE)
        ORDER BY employee_id LIMIT 1
    """).scalar_one()
    parameters = (employee, date(2024, 1, 1), date(2026, 1, 1))
    paid, refunded, paid_count = connection.exec_driver_sql("""
        SELECT sum(amount) FILTER (WHERE operation_type='payment'),
               sum(amount) FILTER (WHERE operation_type='refund'),
               count(*) FILTER (WHERE operation_type='payment')
        FROM payments
    """).one()
    booking_count, booking_price = connection.exec_driver_sql("""
        SELECT count(*), sum(total_price) FROM bookings
    """).one()
    assert connection.exec_driver_sql("""
        SELECT count(*), count(DISTINCT h.booking_id), sum(h.total_price),
               sum(h.paid_amount), sum(h.refunded_amount), sum(h.net_amount)
        FROM clients AS c CROSS JOIN LATERAL read_client_booking_history(%s, c.client_id) AS h
    """, (employee,)).one() == (booking_count, booking_count, booking_price, paid, refunded, paid-refunded)
    assert connection.exec_driver_sql("""
        SELECT sum(paid_amount), sum(refunded_amount), sum(net_amount)
        FROM rank_clients_by_spending(%s, %s, %s)
    """, parameters).one() == (paid, refunded, paid-refunded)
    assert connection.exec_driver_sql("""
        SELECT sum(booking_count), sum(total_price) FROM read_booking_statistics(%s, %s, %s)
    """, parameters).one() == (booking_count, booking_price)
    assert connection.exec_driver_sql("""
        SELECT sum(paid_amount), sum(refunded_amount), sum(net_amount), sum(paid_booking_count),
               (array_agg(cumulative_net_amount ORDER BY revenue_date DESC))[1]
        FROM read_daily_revenue(%s, %s, %s)
    """, parameters).one() == (paid, refunded, paid-refunded, paid_count, paid-refunded)


def test_generate_booking_history_from_b08_and_append(booking_data_database):
    engine = booking_data_database
    counts = generate_bookings(engine.url, count=1000, seed=42, as_of=AS_OF, days=180, batch_size=37)
    assert counts["bookings"] == 1000
    assert counts["confirmed"] + counts["cancelled"] + counts["no_show"] == 1000
    assert min(counts["confirmed"], counts["cancelled"], counts["no_show"]) > 0
    assert counts["refunds"] == counts["cancelled"]
    assert counts["payments"] == 1000 + counts["refunds"]
    with engine.connect() as connection:
        assert count_history(connection) == (
            1000, counts["payments"], 2000 + 2 * counts["cancelled"] + counts["no_show"],
        )
        assert dict(connection.exec_driver_sql("SELECT status, count(*) FROM bookings GROUP BY status").all()) == {
            status: counts[status] for status in ("confirmed", "cancelled", "no_show")
        }
        assert set(connection.exec_driver_sql("SELECT DISTINCT booking_type FROM bookings").scalars()) == {"online", "walk_in"}
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM bookings WHERE start_time >= '2025-06-16 00:00:00+03'
        """).scalar_one() > 0
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM bookings WHERE (start_time AT TIME ZONE 'Europe/Moscow')::DATE >
                                               (created_at AT TIME ZONE 'Europe/Moscow')::DATE
        """).scalar_one() > 0
        assert connection.exec_driver_sql("""
            SELECT count(*) FROM payments AS r JOIN payments AS p USING (booking_id)
            WHERE r.operation_type='refund' AND p.operation_type='payment'
              AND (r.created_at AT TIME ZONE 'Europe/Moscow')::DATE > (p.created_at AT TIME ZONE 'Europe/Moscow')::DATE
        """).scalar_one() > 0
        verify_bookings(connection)

    extra = generate_bookings(engine.url, count=100, seed=42, as_of=AS_OF, days=180, batch_size=11)
    with engine.connect() as connection:
        assert count_history(connection)[:2] == (1100, counts["payments"] + extra["payments"])
        verify_bookings(connection)
        verify_generated_reports(connection)


def test_generator_capacity_and_transaction_rollback(booking_data_database):
    engine = booking_data_database
    with pytest.raises(ImportDataError, match="Only .* bookings fit"):
        generate_bookings(engine.url, count=10000, seed=42, as_of=AS_OF, days=1, future_days=0)
    with engine.begin() as connection:
        assert count_history(connection) == (0, 0, 0)
        connection.exec_driver_sql("""
            CREATE FUNCTION reject_generated_refund() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.operation_type = 'refund' THEN
                    RAISE EXCEPTION 'Test refund failure';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        connection.exec_driver_sql("""
            CREATE TRIGGER trg_test_reject_generated_refund BEFORE INSERT ON payments
            FOR EACH ROW EXECUTE FUNCTION reject_generated_refund()
        """)

    with pytest.raises(ImportDataError, match="Test refund failure"):
        generate_bookings(engine.url, count=100, seed=42, as_of=AS_OF, days=180, batch_size=10)
    with engine.connect() as connection:
        assert count_history(connection) == (0, 0, 0)
        assert connection.exec_driver_sql("SELECT count(*) FROM mv_daily_revenue").scalar_one() == 0
