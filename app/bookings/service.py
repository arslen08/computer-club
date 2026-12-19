from typing import NoReturn

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.elements import TextClause

from app.bookings.schemas import Booking, BookingFilters, BookingPage, Payment


SORT_COLUMNS = {
    "booking_id": "booking_id",
    "start_time": "start_time",
    "end_time": "end_time",
    "created_at": "created_at",
    "total_price": "total_price",
    "status": "status",
}
SORT_DIRECTIONS = {"asc": "ASC", "desc": "DESC"}


def raise_database_error(error: DBAPIError) -> NoReturn:
    state = getattr(error.orig, "sqlstate", None)
    if state == "42501":
        raise HTTPException(status_code=403, detail="Access denied") from error
    if state == "23503":
        raise HTTPException(status_code=404, detail="Requested resource not found") from error
    if state == "23P01":
        raise HTTPException(status_code=409, detail="Computer is already booked for this interval") from error
    if state in {"23001", "23505", "40001", "40P01", "55P03"}:
        raise HTTPException(status_code=409, detail="Conflicting operation. Retry the request.") from error
    if state in {"22001", "22003", "22007", "22008", "22023", "23502", "23514"}:
        diagnostic = getattr(error.orig, "diag", None)
        message = getattr(diagnostic, "message_primary", None)
        raise HTTPException(status_code=422, detail=message or "Invalid booking operation") from error
    raise error


def read_rows(connection: Connection, statement: TextClause, parameters: dict) -> list[RowMapping]:
    try:
        return list(connection.execute(statement, parameters).mappings())
    except DBAPIError as error:
        connection.rollback()
        raise_database_error(error)


def execute_booking_change(connection: Connection, statement: TextClause, parameters: dict) -> Booking:
    try:
        row = connection.execute(statement, parameters).mappings().one()
        booking = Booking.model_validate(row)
        connection.commit()
        return booking
    except DBAPIError as error:
        connection.rollback()
        raise_database_error(error)
    except Exception:
        connection.rollback()
        raise


def list_bookings(connection: Connection, actor_id: int, filters: BookingFilters) -> BookingPage:
    column = SORT_COLUMNS[filters.sort_by]
    direction = SORT_DIRECTIONS[filters.sort_order]
    rows = read_rows(
        connection,
        text(f"""
            WITH matching AS MATERIALIZED (
                SELECT * FROM read_bookings(
                    :actor_id, NULL, :client_id, :computer_id, :status,
                    :booking_type, :start_from, :start_to
                )
            ), page AS (
                SELECT * FROM matching
                ORDER BY {column} {direction}, booking_id {direction}
                LIMIT :limit OFFSET :offset
            )
            SELECT totals.total, page.*
            FROM (SELECT count(*) AS total FROM matching) AS totals
            LEFT JOIN page ON TRUE
            ORDER BY page.{column} {direction}, page.booking_id {direction}
        """),
        {"actor_id": actor_id, **filters.model_dump(exclude={"sort_by", "sort_order"})},
    )
    return BookingPage(
        items=[Booking.model_validate(row) for row in rows if row["booking_id"] is not None],
        total=rows[0]["total"],
        limit=filters.limit,
        offset=filters.offset,
    )


def get_booking(connection: Connection, actor_id: int, booking_id: int) -> Booking:
    rows = read_rows(
        connection,
        text("SELECT * FROM read_bookings(:actor_id, :booking_id)"),
        {"actor_id": actor_id, "booking_id": booking_id},
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Booking not found")
    return Booking.model_validate(rows[0])


def get_booking_payments(connection: Connection, actor_id: int, booking_id: int) -> list[Payment]:
    rows = read_rows(
        connection,
        text("SELECT * FROM read_booking_payments(:actor_id, :booking_id) ORDER BY created_at, payment_id"),
        {"actor_id": actor_id, "booking_id": booking_id},
    )
    return [Payment.model_validate(row) for row in rows]
