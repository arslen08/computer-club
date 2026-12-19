import argparse
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from random import Random
from zoneinfo import ZoneInfo

import psycopg
from sqlalchemy import URL

from app.core.database import get_database_url
from scripts.club_csv import ImportDataError
from scripts.import_club_data import copy_rows


CLUB_TIMEZONE = ZoneInfo("Europe/Moscow")
OPEN_END = datetime.max.replace(tzinfo=timezone.utc)
DURATION_WEIGHTS = {60: 22, 90: 15, 120: 25, 180: 18, 240: 10, 300: 5, 360: 4}
PAYMENT_METHODS = ("card", "sbp", "cash")


@dataclass(frozen=True, slots=True)
class Client:
    client_id: int
    user_id: int | None
    registration_date: date
    account_created_at: datetime | None


@dataclass(frozen=True, slots=True)
class Employee:
    employee_id: int
    user_id: int
    hire_date: date
    termination_date: date | None
    account_created_at: datetime

    def available_at(self, moment: datetime) -> bool:
        day = moment.astimezone(CLUB_TIMEZONE).date()
        return (
            self.hire_date <= day and self.account_created_at <= moment
            and (self.termination_date is None or day < self.termination_date)
        )


@dataclass(frozen=True, slots=True)
class BookingPlan:
    client_id: int
    computer_id: int
    employee_id: int | None
    tariff_id: int
    booking_type: str
    start_time: datetime
    end_time: datetime
    created_at: datetime
    actor_id: int
    payment_method: str
    status: str
    status_actor_id: int | None
    refunded_at: datetime | None


class Intervals:
    def __init__(self, intervals=()):
        self.ranges = []
        for start, end in sorted(intervals):
            if self.ranges and start <= self.ranges[-1][1]:
                self.ranges[-1] = (self.ranges[-1][0], max(end, self.ranges[-1][1]))
            else:
                self.ranges.append((start, end))

    def overlaps(self, start: datetime, end: datetime) -> bool:
        index = bisect_left(self.ranges, (start,))
        return (
            (index > 0 and self.ranges[index - 1][1] > start)
            or (index < len(self.ranges) and self.ranges[index][0] < end)
        )

    def add(self, start: datetime, end: datetime) -> None:
        self.ranges.insert(bisect_left(self.ranges, (start,)), (start, end))


def read_intervals(cursor, statement: str) -> dict[int, Intervals]:
    grouped = defaultdict(list)
    for key, start, end in cursor.execute(statement):
        if end is None or end > start:
            grouped[key].append((start, end or OPEN_END))
    return defaultdict(Intervals, {key: Intervals(rows) for key, rows in grouped.items()})


def choose_client(rng, clients, bans, occupied, created_at, start, end, online):
    day = created_at.astimezone(CLUB_TIMEZONE).date()

    def eligible(client):
        return (
            client.registration_date <= day
            and (not online or client.account_created_at <= created_at)
            and not bans[client.client_id].overlaps(created_at, end)
            and not occupied[client.client_id].overlaps(start, end)
        )

    if not clients:
        return None
    for _ in range(12):
        client = rng.choice(clients)
        if eligible(client):
            return client
    matches = [client for client in clients if eligible(client)]
    return rng.choice(matches) if matches else None


def plan_bookings(cursor, *, count: int, seed: int, as_of: date, days: int, future_days: int, now: datetime):
    rng = Random(seed)
    reference = min(datetime.combine(as_of, time(12), tzinfo=CLUB_TIMEZONE), now)
    clients = [
        Client(*row) for row in cursor.execute("""
            SELECT c.client_id, c.user_id, c.registration_date, u.created_at
            FROM public.clients AS c LEFT JOIN public.users AS u ON u.user_id = c.user_id
            ORDER BY c.client_id
        """)
    ]
    online_clients = [client for client in clients if client.account_created_at is not None]
    employees = [
        Employee(*row) for row in cursor.execute("""
            SELECT e.employee_id, e.user_id, e.hire_date, e.termination_date, u.created_at
            FROM public.employees AS e JOIN public.users AS u ON u.user_id = e.user_id
            ORDER BY e.employee_id
        """)
    ]
    computers = cursor.execute("""
        SELECT computer_id, computer_class::TEXT
        FROM public.computers WHERE is_active ORDER BY computer_id
    """).fetchall()
    tariffs = defaultdict(list)
    for computer_class, minutes, tariff_id in cursor.execute("""
        SELECT t.computer_class::TEXT, d.minutes, t.tariff_id
        FROM public.tariffs AS t
        CROSS JOIN generate_series(60, 720, 30) AS d(minutes)
        WHERE t.is_active AND d.minutes >= t.min_duration_minutes
          AND (t.max_duration_minutes IS NULL OR d.minutes < t.max_duration_minutes)
        ORDER BY t.computer_class, d.minutes
    """):
        tariffs[computer_class].append((minutes, tariff_id))
    computers = [(key, computer_class) for key, computer_class in computers if tariffs[computer_class]]
    if not clients or not employees or not computers:
        raise ImportDataError("Import clients, employees, active computers and tariffs with B08 before generating bookings")

    computer_busy = read_intervals(cursor, """
        SELECT computer_id, start_time, end_time FROM public.bookings
        UNION ALL
        SELECT computer_id, reported_at, resolved_at FROM public.maintenance
    """)
    repairs = read_intervals(cursor, "SELECT computer_id, reported_at, resolved_at FROM public.maintenance")
    client_busy = read_intervals(cursor, "SELECT client_id, start_time, end_time FROM public.bookings")
    bans = read_intervals(cursor, "SELECT client_id, banned_at, banned_until FROM public.client_bans")

    computer_days = [
        (as_of + timedelta(days=offset), computer_id, computer_class)
        for offset in range(-days, future_days + 1)
        if offset != 0
        for computer_id, computer_class in computers
    ]
    rng.shuffle(computer_days)
    plans = []
    for day, computer_id, computer_class in computer_days:
        future = day > as_of
        start = datetime.combine(day, time(9), tzinfo=CLUB_TIMEZONE) + timedelta(minutes=30 * rng.randrange(3))
        closing = datetime.combine(day + timedelta(days=1), time.min, tzinfo=CLUB_TIMEZONE)
        while start + timedelta(hours=1) <= closing:
            options = [(minutes, tariff_id) for minutes, tariff_id in tariffs[computer_class]
                       if start + timedelta(minutes=minutes) <= closing]
            if not options:
                break
            minutes, tariff_id = rng.choices(options, weights=[DURATION_WEIGHTS.get(m, 1) for m, _ in options])[0]
            end = start + timedelta(minutes=minutes)
            if computer_busy[computer_id].overlaps(start, end):
                start += timedelta(minutes=30)
                continue

            online = bool(online_clients) and rng.random() < 0.55
            status = "confirmed" if future else rng.choices(
                ("confirmed", "cancelled", "no_show"), weights=(80, 12, 8),
            )[0]
            if online:
                lead = rng.choice((30, 60, 120, 360, 1440, 2880, 4320))
            else:
                lead = rng.choice((0, 0, 0, 30, 60, 120))
                if status == "cancelled":
                    lead = max(lead, 30)
            created_at = min(start - timedelta(minutes=lead), reference)
            if repairs[computer_id].overlaps(created_at, end):
                start += timedelta(minutes=30)
                continue

            client = choose_client(rng, online_clients if online else clients, bans, client_busy,
                                   created_at, start, end, online)
            if client is None:
                start += timedelta(minutes=30)
                continue
            staff = [employee for employee in employees if employee.available_at(created_at)]
            if not online and not staff:
                start += timedelta(minutes=30)
                continue
            employee = None if online else rng.choice(staff)
            actor_id = client.user_id if online else employee.user_id
            status_actor_id = None
            refunded_at = None
            if status == "cancelled":
                available_minutes = int((start - created_at).total_seconds() // 60)
                refunded_at = created_at + timedelta(minutes=rng.randrange(available_minutes))
                staff_at_refund = [person for person in employees if person.available_at(refunded_at)]
                status_actor_id = rng.choice(staff_at_refund).user_id if staff_at_refund else actor_id
            elif status == "no_show":
                staff_at_no_show = [person for person in employees if person.available_at(start + timedelta(minutes=15))]
                if not staff_at_no_show:
                    start += timedelta(minutes=30)
                    continue
                status_actor_id = rng.choice(staff_at_no_show).user_id

            plans.append(BookingPlan(
                client.client_id, computer_id, employee.employee_id if employee else None,
                tariff_id, "online" if online else "walk_in", start, end, created_at, actor_id,
                rng.choices(PAYMENT_METHODS, weights=(65, 35, 0) if online else (45, 25, 30))[0],
                status, status_actor_id, refunded_at,
            ))
            client_busy[client.client_id].add(start, end)
            if len(plans) == count:
                return plans
            start = end + timedelta(minutes=30 * rng.choice((0, 0, 0, 1, 2)))
    raise ImportDataError(
        f"Only {len(plans)} of {count} bookings fit the selected period and existing data. "
        "Increase --days or import more computers and clients."
    )


def batches(rows, batch_size):
    for offset in range(0, len(rows), batch_size):
        yield rows[offset:offset + batch_size]


def set_actor(cursor, actor_id: int) -> None:
    cursor.execute("SELECT set_config('computer_club.actor_user_id', %s, true)", (str(actor_id),))


def insert_bookings(cursor, plans: list[BookingPlan], batch_size: int) -> list[tuple]:
    columns = (
        "client_id", "computer_id", "employee_id", "tariff_id", "booking_type",
        "start_time", "end_time", "created_at",
    )
    saved = []
    for actor_id, group in groupby(sorted(plans, key=lambda plan: plan.actor_id), key=lambda plan: plan.actor_id):
        set_actor(cursor, actor_id)
        for batch in batches(list(group), batch_size):
            rows = cursor.execute("""
                INSERT INTO public.bookings (
                    client_id, computer_id, employee_id, tariff_id, booking_type, start_time, end_time, created_at
                )
                SELECT * FROM unnest(
                    %s::INTEGER[], %s::INTEGER[], %s::INTEGER[], %s::INTEGER[],
                    %s::TEXT[], %s::TIMESTAMPTZ[], %s::TIMESTAMPTZ[], %s::TIMESTAMPTZ[]
                )
                RETURNING booking_id, computer_id, start_time, total_price
            """, tuple([getattr(plan, column) for plan in batch] for column in columns)).fetchall()
            plans_by_slot = {(plan.computer_id, plan.start_time): plan for plan in batch}
            records = [(booking_id, price, plans_by_slot[computer_id, start]) for booking_id, computer_id, start, price in rows]
            copy_rows(cursor, "payments", ("booking_id", "operation_type", "amount", "payment_method", "created_at"), (
                (booking_id, "payment", price, plan.payment_method, plan.created_at)
                for booking_id, price, plan in records
            ), source="generated payments")
            saved.extend(records)
    return saved


def update_statuses(cursor, saved: list[tuple], batch_size: int) -> None:
    changes = [record for record in saved if record[2].status_actor_id is not None]

    def group_key(record):
        return record[2].status_actor_id, record[2].status

    for (actor_id, status), group in groupby(sorted(changes, key=group_key), key=group_key):
        set_actor(cursor, actor_id)
        for batch in batches(list(group), batch_size):
            cursor.execute("UPDATE public.bookings SET status = %s WHERE booking_id = ANY(%s)",
                           (status, [record[0] for record in batch]))
            if status == "cancelled":
                copy_rows(cursor, "payments", ("booking_id", "operation_type", "amount", "payment_method", "created_at"), (
                    (booking_id, "refund", price, plan.payment_method, plan.refunded_at)
                    for booking_id, price, plan in batch
                ), source="generated refunds")


def generate_bookings(
    database: URL, *, count: int = 1000, seed: int = 42, as_of: date | None = None,
    days: int = 730, future_days: int = 7, batch_size: int = 1000,
) -> dict[str, int]:
    if min(count, days, batch_size) < 1 or future_days < 0:
        raise ValueError("count, days and batch-size must be positive; future-days must be nonnegative")
    try:
        with psycopg.connect(
            dbname=database.database, user=database.username, password=database.password,
            host=database.host, port=database.port,
        ) as connection, connection.cursor() as cursor:
            now = cursor.execute("SELECT clock_timestamp()").fetchone()[0]
            as_of = as_of or now.astimezone(CLUB_TIMEZONE).date()
            if as_of > now.astimezone(CLUB_TIMEZONE).date():
                raise ValueError("as-of cannot be later than the current date")
            cursor.execute("""
                LOCK TABLE public.users, public.clients, public.employees, public.computers, public.tariffs,
                           public.maintenance, public.client_bans, public.bookings, public.payments
                IN SHARE ROW EXCLUSIVE MODE NOWAIT
            """)
            plans = plan_bookings(cursor, count=count, seed=seed, as_of=as_of, days=days,
                                  future_days=future_days, now=now)
            saved = insert_bookings(cursor, plans, batch_size)
            update_statuses(cursor, saved, batch_size)
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SELECT pg_advisory_xact_lock('public.mv_daily_revenue'::regclass::oid::bigint)")
            cursor.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY public.mv_daily_revenue")
    except psycopg.Error as error:
        raise ImportDataError(error.diag.message_primary or "Database connection or transaction failed") from error

    cancelled = sum(plan.status == "cancelled" for plan in plans)
    no_show = sum(plan.status == "no_show" for plan in plans)
    return {
        "bookings": count, "confirmed": count - cancelled - no_show, "cancelled": cancelled,
        "no_show": no_show, "payments": count + cancelled, "refunds": cancelled,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate paid bookings, refunds and no-shows for club data already imported with B08.",
        epilog="Uses the migration database role. All batches and the revenue refresh commit in one transaction.",
    )
    parser.add_argument("--count", type=int, default=1000, help="Number of new bookings (default: 1000)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--as-of", type=date.fromisoformat, help="Reference date YYYY-MM-DD (default: current Moscow date)")
    parser.add_argument("--days", type=int, default=730, help="Historical days before as-of (default: 730)")
    parser.add_argument("--future-days", type=int, default=7, help="Days after as-of (default: 7)")
    parser.add_argument("--batch-size", type=int, default=1000)
    args = parser.parse_args()
    try:
        counts = generate_bookings(get_database_url(), **vars(args))
    except (ValueError, ImportDataError, RuntimeError, OverflowError) as error:
        parser.exit(1, f"Generation failed: {error}\n")
    print(f"Generation committed ({', '.join(f'{name}={value}' for name, value in counts.items())})")


if __name__ == "__main__":
    main()
