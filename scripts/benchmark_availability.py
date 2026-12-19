import argparse
import json
import secrets
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine

from app.core.database import get_database_url
from scripts.benchmark_financial_reports import AS_OF, REPEATS, WRITE, explain, upgrade
from scripts.generate_booking_data import generate_bookings
from scripts.generate_club_data import generate_bundle
from scripts.import_club_data import import_bundle


BASE_REVISION = "0018_booking_history_index"
OPTIMIZED_REVISION = "0019_availability_index"
BOOKINGS = 100_000
SEED = 42
MOSCOW = ZoneInfo("Europe/Moscow")
RANGE_CONDITION = "tstzrange(b.start_time, b.end_time, '[)') && tstzrange(p_start_time, p_end_time, '[)')"
ENDPOINT_CONDITIONS = "b.start_time < p_end_time AND b.end_time > p_start_time"
INDEXES = {
    "period_gist": (
        "ix_bookings_confirmed_period",
        "USING gist (tstzrange(start_time, end_time, '[)')) WHERE status = 'confirmed'",
    ),
    "end_time_btree": (
        "ix_bookings_confirmed_computer_end",
        "(computer_id, end_time) INCLUDE (start_time) WHERE status = 'confirmed'",
    ),
}
SORT = " ORDER BY inventory_number, computer_id"


def scenarios():
    for label, start, computer_class in (
        ("upcoming_all", datetime(2025, 6, 16, 19, tzinfo=MOSCOW), None),
        ("upcoming_premium", datetime(2025, 6, 16, 19, tzinfo=MOSCOW), "premium"),
        ("history_all", datetime(2025, 3, 15, 19, tzinfo=MOSCOW), None),
        ("free_after_horizon", datetime(2025, 6, 23, 9, tzinfo=MOSCOW), None),
    ):
        yield label, {"start": start, "end": start + timedelta(hours=2), "class": computer_class}


def availability_queries(connection):
    source = connection.exec_driver_sql("""
        SELECT prosrc FROM pg_proc
        WHERE oid = 'public.get_available_computers(timestamptz,timestamptz,public.computer_class_enum)'::regprocedure
    """).scalar_one()
    query = source.split("RETURN QUERY", 1)[1].split(";", 1)[0].strip()
    if RANGE_CONDITION not in query:
        raise RuntimeError("The baseline Q1 predicate changed")

    def bind(query):
        return (query.replace("p_start_time", "%(start)s::timestamptz")
                .replace("p_end_time", "%(end)s::timestamptz")
                .replace("p_computer_class", "%(class)s::public.computer_class_enum") + SORT)

    return {
        "baseline": bind(query),
        "period_gist": bind(query),
        "end_time_btree": bind(query.replace(RANGE_CONDITION, ENDPOINT_CONDITIONS)),
    }


def summarize(plans, measure, metric):
    middle = median(measure)
    representative = min(range(len(measure)), key=lambda index: abs(measure[index] - middle))
    return {
        "median_ms": middle,
        "times_ms": measure,
        "median_shared_hit_blocks": median(plan["Plan"].get("Shared Hit Blocks", 0) for plan in plans),
        "median_shared_read_blocks": median(plan["Plan"].get("Shared Read Blocks", 0) for plan in plans),
        "median_wal_bytes": median(plan["Plan"].get("WAL Bytes", 0) for plan in plans),
        "measured": metric,
        "representative_plan": plans[representative],
    }


def measure_reads(connection, query, expected):
    readings = {}
    for label, params in scenarios():
        if connection.exec_driver_sql(query, params).all() != expected[label]:
            raise RuntimeError(f"Q1 returned different rows for {label}")
        plans = explain(connection, query, params, repeats=REPEATS)["plans"]
        readings[label] = summarize(plans, [plan["Execution Time"] for plan in plans], "server execution")
    return readings


def availability_rows(connection):
    return {
        label: connection.exec_driver_sql("""
            SELECT * FROM public.get_available_computers(
                %(start)s::timestamptz, %(end)s::timestamptz, %(class)s::public.computer_class_enum
            )
        """ + SORT, params).all() for label, params in scenarios()
    }


def write_sample(engine, params, index_to_drop=None):
    with engine.connect() as connection:
        if index_to_drop is not None:
            connection.exec_driver_sql(f"DROP INDEX public.{index_to_drop}")
        started = perf_counter()
        plan = connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) " + WRITE, params).scalar_one()[0]
        connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
        elapsed = (perf_counter() - started) * 1000
        connection.rollback()
        return plan, elapsed


def paired_writes(engine, params, index_name):
    samples = {"without": [], "with": []}
    for group in samples:
        write_sample(engine, params, index_name if group == "without" else None)
    for repeat in range(REPEATS):
        order = ("without", "with") if repeat % 2 == 0 else ("with", "without")
        for group in order:
            sample = write_sample(engine, params, index_name if group == "without" else None)
            samples[group].append(sample)
    return {
        group: summarize([plan for plan, _ in rows], [elapsed for _, elapsed in rows], "insert and constraint checks")
        for group, rows in samples.items()
    }


def build_index(connection, variant):
    name, definition = INDEXES[variant]
    connection.exec_driver_sql(f"CREATE INDEX {name} ON public.bookings {definition}")
    return name


def benchmark(engine, database):
    with engine.connect() as connection:
        queries = availability_queries(connection)
        version = connection.exec_driver_sql("SHOW server_version").scalar_one()
        confirmed = connection.exec_driver_sql("SELECT count(*) FROM bookings WHERE status = 'confirmed'").scalar_one()
        count = connection.exec_driver_sql("SELECT count(*) FROM bookings").scalar_one()
        payment_count = connection.exec_driver_sql("SELECT count(*) FROM payments").scalar_one()
        write_params = tuple(connection.exec_driver_sql("""
            SELECT l.client_id, c.computer_id, t.tariff_id
            FROM public.clients AS l CROSS JOIN public.computers AS c JOIN public.tariffs AS t USING (computer_class)
            WHERE l.user_id IS NOT NULL AND c.is_active AND t.is_active AND t.min_duration_minutes <= 60
              AND (t.max_duration_minutes IS NULL OR t.max_duration_minutes > 60)
            ORDER BY l.client_id, c.computer_id, t.tariff_id LIMIT 1
        """).one())
        expected = availability_rows(connection)
        reads = {"baseline": measure_reads(connection, queries["baseline"], expected)}

    index_sizes = {}
    for variant in INDEXES:
        with engine.connect() as connection:
            name = build_index(connection, variant)
            index_sizes[variant] = connection.exec_driver_sql("SELECT pg_relation_size(%s::regclass)", (name,)).scalar_one()
            reads[variant] = measure_reads(connection, queries[variant], expected)
            connection.rollback()

    writes = {}
    for variant in INDEXES:
        with engine.begin() as connection:
            name = build_index(connection, variant)
        writes[variant] = paired_writes(engine, write_params, name)
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP INDEX public.{name}")
    with engine.connect() as connection:
        if connection.exec_driver_sql("SELECT count(*) FROM bookings").scalar_one() != count:
            raise RuntimeError("The write benchmark changed the booking dataset")
        if connection.exec_driver_sql("SELECT count(*) FROM payments").scalar_one() != payment_count:
            raise RuntimeError("The write benchmark changed the payment dataset")

    upgrade(database, OPTIMIZED_REVISION)
    with engine.connect() as connection:
        if availability_rows(connection) != expected:
            raise RuntimeError("The production migration changed Q1 results")

    return {
        "postgresql": version, "revision_verified": OPTIMIZED_REVISION,
        "seed": SEED, "as_of": AS_OF.isoformat(), "bookings": count,
        "confirmed": confirmed, "payments": payment_count, "repeats": REPEATS,
        "scenarios": {
            label: {"start": params["start"].isoformat(), "end": params["end"].isoformat(),
                    "computer_class": params["class"], "rows": len(expected[label])}
            for label, params in scenarios()
        },
        "index_bytes": index_sizes, "reads": reads, "writes": writes,
    }


def main():
    parser = argparse.ArgumentParser(description="Benchmark Q1 on 100000 generated bookings in a disposable database.")
    parser.add_argument("output", type=Path, help="New JSON file for the measurements and representative plans")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output must be a new file")
    url = get_database_url()
    database = "club_q1_" + uuid.uuid4().hex[:12]
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {database}")
    engine = create_engine(url.set(database=database))
    try:
        upgrade(database, BASE_REVISION)
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "base"
            generate_bundle(bundle, seed=SEED, as_of=AS_OF, clients=1000, employees=12, computers=48)
            import_bundle(bundle, engine.url, secrets.token_urlsafe(16))
        print(generate_bookings(engine.url, count=BOOKINGS, seed=SEED, as_of=AS_OF), flush=True)
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("VACUUM ANALYZE")
        report = benchmark(engine, database)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
            output.write("\n")
        for variant, measurements in report["reads"].items():
            print(variant, {name: data["median_ms"] for name, data in measurements.items()}, flush=True)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE {database}")
        admin.dispose()


if __name__ == "__main__":
    main()
