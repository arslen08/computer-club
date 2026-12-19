import argparse
import json
import os
import secrets
import subprocess
import sys
import uuid
from datetime import date
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import create_engine

from app.core.database import get_database_url
from scripts.generate_booking_data import generate_bookings
from scripts.generate_club_data import generate_bundle
from scripts.import_club_data import import_bundle


BASE_REVISION = "0017_operational_reports"
OPTIMIZED_REVISION = "0018_booking_history_index"
AS_OF = date(2025, 6, 15)
REPEATS = 7
Q2 = """
SELECT d.* FROM public.v_booking_details AS d
WHERE d.client_id = %s
ORDER BY d.start_time DESC, d.booking_id DESC
"""
LIVE_DAILY = """
    SELECT (p.created_at AT TIME ZONE 'Europe/Moscow')::DATE AS revenue_date,
           COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'payment'), 0) AS paid_amount,
           COALESCE(SUM(p.amount) FILTER (WHERE p.operation_type = 'refund'), 0) AS refunded_amount,
           SUM(CASE WHEN p.operation_type = 'payment' THEN p.amount ELSE -p.amount END) AS net_amount,
           COUNT(*) FILTER (WHERE p.operation_type = 'payment') AS paid_booking_count
    FROM public.payments AS p
    WHERE p.created_at >= (p_date_from::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
      AND p.created_at < (p_date_to::TIMESTAMP AT TIME ZONE 'Europe/Moscow')
    GROUP BY (p.created_at AT TIME ZONE 'Europe/Moscow')::DATE
"""
WRITE = """
WITH inserted AS (
    INSERT INTO bookings (client_id, computer_id, tariff_id, booking_type, start_time, end_time)
    SELECT %s, %s, %s, 'online',
           TIMESTAMPTZ '2040-01-01 00:00:00+00' + g * INTERVAL '2 hours',
           TIMESTAMPTZ '2040-01-01 00:00:00+00' + g * INTERVAL '2 hours' + INTERVAL '1 hour'
    FROM generate_series(1, 1000) AS g
    RETURNING booking_id, total_price
)
INSERT INTO payments (booking_id, operation_type, amount, payment_method)
SELECT booking_id, 'payment', total_price, 'card' FROM inserted
"""


def upgrade(database, revision):
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", revision],
                   env={**os.environ, "POSTGRES_DB": database}, check=True)


def explain(connection, query, params=(), repeats=REPEATS):
    for _ in range(2):
        connection.exec_driver_sql(query, params).all()
    plans = [
        connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params).scalar_one()[0]
        for _ in range(repeats)
    ]
    return {"median_ms": median(plan["Execution Time"] for plan in plans), "plans": plans}


def write_sample(engine, params, *, remove_index=False):
    with engine.connect() as connection:
        if remove_index:
            connection.exec_driver_sql("DROP INDEX ix_bookings_client_history")
        started = perf_counter()
        plan = connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) " + WRITE, params
        ).scalar_one()[0]
        connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
        elapsed = (perf_counter() - started) * 1000
        connection.rollback()
        return {"elapsed_ms": elapsed, "plan": plan}


def write_summary(samples):
    return {"median_ms": median(row["elapsed_ms"] for row in samples), "samples": samples}


def writes(engine, params):
    return write_summary([write_sample(engine, params) for _ in range(5)])


def paired_writes(engine, params):
    without_index, with_index = [], []
    for remove_index in (True, False):
        write_sample(engine, params, remove_index=remove_index)
    for index in range(REPEATS):
        for remove_index in ((True, False) if index % 2 == 0 else (False, True)):
            sample = write_sample(engine, params, remove_index=remove_index)
            (without_index if remove_index else with_index).append(sample)
    return write_summary(without_index), write_summary(with_index)


def revenue_queries(connection):
    definition = connection.exec_driver_sql("""
        SELECT pg_get_functiondef('read_daily_revenue(integer,date,date)'::REGPROCEDURE)
    """).scalar_one()
    cached = definition.split("RETURN QUERY", 1)[1].split(";", 1)[0]
    live = cached.replace("public.mv_daily_revenue AS m", f"({LIVE_DAILY}) AS m")
    return tuple(query.replace("p_date_from", "DATE '2024-07-01'").replace("p_date_to", "DATE '2025-06-15'")
                 for query in (live, cached))


def benchmark(engine, database):
    with engine.connect() as connection:
        client = connection.exec_driver_sql("""
            SELECT client_id FROM bookings GROUP BY client_id
            ORDER BY count(*) DESC, client_id LIMIT 1
        """).scalar_one()
        write_params = connection.exec_driver_sql("""
            SELECT %s, c.computer_id, t.tariff_id FROM computers c
            JOIN tariffs t USING (computer_class)
            WHERE c.is_active AND t.is_active AND t.min_duration_minutes <= 60
              AND (t.max_duration_minutes IS NULL OR t.max_duration_minutes > 60)
            ORDER BY c.computer_id, t.tariff_id LIMIT 1
        """, (client,)).one()
        live, cached = revenue_queries(connection)
        q2_result = connection.exec_driver_sql(Q2, (client,)).all()
        q7_result = connection.exec_driver_sql(live).all()
        assert q7_result == connection.exec_driver_sql(cached).all()
        before = explain(connection, Q2, (client,))
        q7_live = explain(connection, live)
        q7_cached = explain(connection, cached)
        counts = connection.exec_driver_sql("SELECT (SELECT count(*) FROM bookings), (SELECT count(*) FROM payments)").one()
        version = connection.exec_driver_sql("SHOW server_version").scalar_one()
    with engine.connect() as connection:
        connection.exec_driver_sql("CREATE INDEX ix_bookings_client_history ON bookings (client_id)")
        assert q2_result == connection.exec_driver_sql(Q2, (client,)).all()
        index_only = explain(connection, Q2, (client,))
        connection.rollback()
    write_before = writes(engine, tuple(write_params))
    upgrade(database, OPTIMIZED_REVISION)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql("VACUUM ANALYZE")
    with engine.connect() as connection:
        assert q2_result == connection.exec_driver_sql(Q2, (client,)).all()
        assert q7_result == connection.exec_driver_sql(cached).all()
        after = explain(connection, Q2, (client,))
        size = connection.exec_driver_sql("SELECT pg_relation_size('ix_bookings_client_history')").scalar_one()
    with engine.connect() as connection:
        connection.exec_driver_sql("DROP INDEX ix_bookings_client_history")
        assert q2_result == connection.exec_driver_sql(Q2, (client,)).all()
        joins_only = explain(connection, Q2, (client,))
        connection.exec_driver_sql("""
            CREATE INDEX ix_bookings_client_history ON bookings (client_id, start_time DESC, booking_id DESC)
        """)
        assert q2_result == connection.exec_driver_sql(Q2, (client,)).all()
        composite = explain(connection, Q2, (client,))
        composite_size = connection.exec_driver_sql("SELECT pg_relation_size('ix_bookings_client_history')").scalar_one()
        connection.rollback()
    with engine.connect() as connection:
        started = perf_counter()
        connection.exec_driver_sql("REFRESH MATERIALIZED VIEW CONCURRENTLY public.mv_daily_revenue")
        connection.commit()
        refresh_ms = (perf_counter() - started) * 1000
    write_after = writes(engine, tuple(write_params))
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql("VACUUM ANALYZE")
    write_paired_without, write_paired_with = paired_writes(engine, tuple(write_params))
    with engine.connect() as connection:
        assert counts == connection.exec_driver_sql("SELECT (SELECT count(*) FROM bookings), (SELECT count(*) FROM payments)").one()
        assert connection.exec_driver_sql("SELECT to_regclass('ix_bookings_client_history')").scalar_one() is not None
    return {
        "postgresql": version, "seed": 42, "as_of": AS_OF.isoformat(),
        "bookings": counts[0], "payments": counts[1], "client_id": client, "q2_rows": len(q2_result),
        "q7_period": ["2024-07-01", "2025-06-15"], "q7_rows": len(q7_result),
        "q2_before": before, "q2_after": after, "q7_live": q7_live, "q7_materialized": q7_cached,
        "q2_index_only": index_only, "q2_joins_only": joins_only, "q2_composite": composite,
        "write_before": write_before, "write_after": write_after,
        "write_paired_without": write_paired_without, "write_paired_with": write_paired_with,
        "index_bytes": size, "composite_index_bytes": composite_size, "refresh_ms": refresh_ms,
    }


def main():
    parser = argparse.ArgumentParser(description="Benchmark Q2 and Q7 in a disposable 100000-booking database.")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output must be a new file")
    url = get_database_url()
    database = "club_bench_" + uuid.uuid4().hex[:12]
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {database}")
    engine = create_engine(url.set(database=database))
    try:
        upgrade(database, BASE_REVISION)
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "base"
            generate_bundle(bundle, seed=42, as_of=AS_OF, clients=1000, employees=12, computers=48)
            import_bundle(bundle, engine.url, secrets.token_urlsafe(16))
        print(generate_bookings(engine.url, count=100000, seed=42, as_of=AS_OF), flush=True)
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("VACUUM ANALYZE")
        results = benchmark(engine, database)
        args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
        for name in ("q2_before", "q2_index_only", "q2_joins_only", "q2_composite", "q2_after",
                     "q7_live", "q7_materialized", "write_before", "write_after",
                     "write_paired_without", "write_paired_with"):
            print(f"{name}: {results[name]['median_ms']:.3f} ms", flush=True)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE {database}")
        admin.dispose()


if __name__ == "__main__":
    main()
