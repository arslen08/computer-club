from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy import asc, desc, func, select, true
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql import Executable
from sqlalchemy.sql.selectable import TableClause

from app.club.schemas import PageParams


@contextmanager
def write_transaction(connection: Connection, *, deleting: bool = False) -> Iterator[None]:
    try:
        yield
        connection.commit()
    except DBAPIError as error:
        connection.rollback()
        state = getattr(error.orig, "sqlstate", None)
        if state == "42501":
            raise HTTPException(403, "Access denied") from error
        if state == "23001" or (deleting and state == "23503"):
            raise HTTPException(409, "Record is referenced by other records") from error
        if state == "23503":
            raise HTTPException(404, "Referenced record not found") from error
        if state in {"23505", "40001", "40P01", "55P03"}:
            raise HTTPException(409, "Conflicting operation") from error
        if state in {"22001", "22003", "22007", "22008", "22023", "23502", "23514"}:
            message = getattr(getattr(error.orig, "diag", None), "message_primary", None)
            raise HTTPException(422, message or "Invalid data") from error
        raise
    except Exception:
        connection.rollback()
        raise


def get_row(connection: Connection, statement: Executable, parameters: dict | None = None) -> RowMapping:
    row = connection.execute(statement, parameters).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Record not found")
    return row


def change_row(
    connection: Connection,
    statement: Executable,
    parameters: dict | None = None,
    *,
    deleting: bool = False,
) -> RowMapping:
    with write_transaction(connection, deleting=deleting):
        return get_row(connection, statement, parameters)


def list_page(connection: Connection, relation: TableClause, key: str, filters: PageParams, *conditions) -> dict:
    order = asc if filters.sort_order == "asc" else desc
    matches = select(relation).where(*conditions).cte("matching")
    page = (
        select(matches)
        .order_by(order(matches.c[filters.sort_by]), order(matches.c[key]))
        .limit(filters.limit)
        .offset(filters.offset)
        .cte("page")
    )
    totals = select(func.count().label("total")).select_from(matches).subquery()
    statement = (
        select(totals.c.total, *page.c)
        .select_from(totals.outerjoin(page, true()))
        .order_by(order(page.c[filters.sort_by]), order(page.c[key]))
    )
    rows = connection.execute(statement).mappings().all()
    return {
        "items": [row for row in rows if row[key] is not None],
        "total": rows[0]["total"],
        "limit": filters.limit,
        "offset": filters.offset,
    }
