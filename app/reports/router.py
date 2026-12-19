from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from app.auth.dependencies import CurrentEmployee
from app.bookings.service import read_rows
from app.club.schemas import Page, RecordId
from app.club.service import write_transaction
from app.core.dependencies import DatabaseConnection
from app.reports.schemas import (
    BookingDetails, BookingStatistics, ClientRanking, DailyRevenue,
    HistoryPageParams, ReportPeriod,
)


router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/client-history/{client_id}", response_model=Page[BookingDetails])
def client_history(
    client_id: RecordId, pagination: Annotated[HistoryPageParams, Query()],
    actor: CurrentEmployee, connection: DatabaseConnection,
) -> dict:
    rows = read_rows(connection, text("""
        WITH matching AS MATERIALIZED (
            SELECT * FROM read_client_booking_history(:actor_id, :client_id)
        ), page AS (
            SELECT * FROM matching
            ORDER BY start_time DESC, booking_id DESC
            LIMIT :limit OFFSET :offset
        )
        SELECT totals.total, page.*
        FROM (SELECT count(*) AS total FROM matching) AS totals
        LEFT JOIN page ON TRUE
        ORDER BY page.start_time DESC, page.booking_id DESC
    """), {"actor_id": actor.user_id, "client_id": client_id, **pagination.model_dump()})
    return {
        "items": [row for row in rows if row["booking_id"] is not None],
        "total": rows[0]["total"],
        **pagination.model_dump(),
    }


@router.get("/client-ranking", response_model=list[ClientRanking])
def client_ranking(
    period: Annotated[ReportPeriod, Query()], actor: CurrentEmployee, connection: DatabaseConnection,
) -> list[RowMapping]:
    return read_rows(connection, text("""
        SELECT * FROM rank_clients_by_spending(:actor_id, :date_from, :date_to)
        ORDER BY spending_rank, client_id
    """), {"actor_id": actor.user_id, **period.model_dump()})


@router.get("/booking-statistics", response_model=list[BookingStatistics])
def booking_statistics(
    period: Annotated[ReportPeriod, Query()], actor: CurrentEmployee, connection: DatabaseConnection,
) -> list[RowMapping]:
    return read_rows(connection, text("""
        SELECT * FROM read_booking_statistics(:actor_id, :date_from, :date_to)
        ORDER BY computer_class, booking_type, status
    """), {"actor_id": actor.user_id, **period.model_dump()})


@router.get("/daily-revenue", response_model=list[DailyRevenue])
def daily_revenue(
    period: Annotated[ReportPeriod, Query()], actor: CurrentEmployee, connection: DatabaseConnection,
) -> list[RowMapping]:
    return read_rows(connection, text("""
        SELECT * FROM read_daily_revenue(:actor_id, :date_from, :date_to)
        ORDER BY revenue_date
    """), {"actor_id": actor.user_id, **period.model_dump()})


@router.post("/daily-revenue/refresh", status_code=204)
def refresh_daily_revenue(actor: CurrentEmployee, connection: DatabaseConnection) -> None:
    with write_transaction(connection):
        connection.execute(text("SELECT refresh_daily_revenue(:actor_id)"), {"actor_id": actor.user_id})
