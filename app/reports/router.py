from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import column, table, text
from sqlalchemy.engine import RowMapping

from app.auth.dependencies import CurrentEmployee, get_current_account, require_employee
from app.bookings.service import read_rows
from app.club.schemas import Page, RecordId
from app.club.service import list_page, write_transaction
from app.core.dependencies import DatabaseConnection
from app.reports.schemas import (
    ActiveBanFilters, ActiveClientBan, AvailabilityPeriod, AvailableComputer, BookingDetails,
    BookingStatistics, ClientRanking, ComputerUtilizationReport, DailyRevenue, HistoryPageParams,
    RepeatedMaintenance, RepeatedMaintenancePeriod, ReportPeriod,
)


router = APIRouter(prefix="/reports", tags=["reports"])
availability_router = APIRouter(prefix="/computers", tags=["computers"])
active_bans = table("v_active_client_bans", *(column(name) for name in (
    "ban_id", "client_id", "employee_id", "reason", "banned_at", "banned_until",
    "client_name", "client_phone", "employee_name",
)))


@availability_router.get(
    "/available",
    dependencies=[Depends(get_current_account)],
    response_model=list[AvailableComputer],
    description=(
        "Активные компьютеры без открытого ремонта и подтверждённых бронирований, "
        "пересекающих интервал [start_time, end_time). При создании бронирования доступность проверяется снова."
    ),
)
def available_computers(
    period: Annotated[AvailabilityPeriod, Query()], connection: DatabaseConnection,
) -> list[RowMapping]:
    return read_rows(connection, text("""
        SELECT * FROM get_available_computers(:start_time, :end_time, CAST(:computer_class AS computer_class_enum))
        ORDER BY inventory_number, computer_id
    """), period.model_dump())


@router.get("/active-client-bans", dependencies=[Depends(require_employee)], response_model=Page[ActiveClientBan])
def active_client_bans(filters: Annotated[ActiveBanFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.client_id is not None:
        conditions.append(active_bans.c.client_id == filters.client_id)
    if filters.employee_id is not None:
        conditions.append(active_bans.c.employee_id == filters.employee_id)
    return list_page(connection, active_bans, "ban_id", filters, *conditions)


@router.get(
    "/repeated-maintenance",
    response_model=list[RepeatedMaintenance],
    description="Число неисправностей, зарегистрированных в период [date_from, date_to) по Москве.",
)
def repeated_maintenance(
    period: Annotated[RepeatedMaintenancePeriod, Query()], actor: CurrentEmployee, connection: DatabaseConnection,
) -> list[RowMapping]:
    return read_rows(connection, text("""
        SELECT * FROM read_repeated_maintenance(:actor_id, :date_from, :date_to, :min_incidents)
        ORDER BY incident_count DESC, computer_id
    """), {"actor_id": actor.user_id, **period.model_dump()})


@router.get(
    "/computer-utilization",
    response_model=ComputerUtilizationReport,
    description=(
        "Период [date_from, date_to) задан по Москве. Число броней и часы считаются по пересечению периода "
        "с оплаченными интервалами в статусах confirmed и no_show. Все компьютеры входят в отчёт, "
        "включая ПК с нулевой загрузкой. Рейтинг строится по сумме зарезервированного времени до округления. "
        "Сводка по классам использует класс тарифа на момент бронирования."
    ),
)
def computer_utilization(
    period: Annotated[ReportPeriod, Query()], actor: CurrentEmployee, connection: DatabaseConnection,
) -> ComputerUtilizationReport:
    rows = read_rows(connection, text("""
        SELECT * FROM read_computer_utilization(:actor_id, :date_from, :date_to)
    """), {"actor_id": actor.user_id, **period.model_dump()})
    return ComputerUtilizationReport(**period.model_dump(), **rows[0])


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
