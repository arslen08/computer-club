from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, column, func, or_, select, table, text
from sqlalchemy.engine import RowMapping

from app.auth.dependencies import CurrentEmployee, require_employee
from app.club.schemas import BanCreate, BanFilters, ClientBan, Maintenance, MaintenanceCreate, MaintenanceFilters, Page, RecordId
from app.club.service import change_row, get_row, list_page
from app.core.dependencies import DatabaseConnection


router = APIRouter(dependencies=[Depends(require_employee)])
maintenance = table("maintenance", *(column(name) for name in (
    "maintenance_id", "computer_id", "employee_id", "description", "status", "reported_at", "resolved_at"
)))
bans = table("client_bans", *(column(name) for name in (
    "ban_id", "client_id", "employee_id", "reason", "banned_at", "banned_until"
)))


@router.get("/maintenance", tags=["maintenance"], response_model=Page[Maintenance])
def list_maintenance(filters: Annotated[MaintenanceFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.computer_id is not None:
        conditions.append(maintenance.c.computer_id == filters.computer_id)
    if filters.employee_id is not None:
        conditions.append(maintenance.c.employee_id == filters.employee_id)
    if filters.status is not None:
        conditions.append(maintenance.c.status == filters.status)
    return list_page(connection, maintenance, "maintenance_id", filters, *conditions)


@router.post("/maintenance", tags=["maintenance"], response_model=Maintenance, status_code=201)
def report_maintenance(payload: MaintenanceCreate, actor: CurrentEmployee, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, text("SELECT * FROM report_maintenance(:actor_id, :computer_id, :description)"),
                      {"actor_id": actor.user_id, **payload.model_dump()})


@router.get("/maintenance/{maintenance_id}", tags=["maintenance"], response_model=Maintenance)
def get_maintenance(maintenance_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(maintenance).where(maintenance.c.maintenance_id == maintenance_id))


@router.post("/maintenance/{maintenance_id}/close", tags=["maintenance"], response_model=Maintenance)
def close_maintenance(maintenance_id: RecordId, actor: CurrentEmployee, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, text("SELECT * FROM close_maintenance(:actor_id, :maintenance_id)"),
                      {"actor_id": actor.user_id, "maintenance_id": maintenance_id})


@router.get("/client-bans", tags=["client bans"], response_model=Page[ClientBan])
def list_bans(filters: Annotated[BanFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.client_id is not None:
        conditions.append(bans.c.client_id == filters.client_id)
    if filters.employee_id is not None:
        conditions.append(bans.c.employee_id == filters.employee_id)
    if filters.active is not None:
        now = func.statement_timestamp()
        active = and_(bans.c.banned_at <= now, or_(bans.c.banned_until.is_(None), bans.c.banned_until > now))
        conditions.append(active if filters.active else ~active)
    return list_page(connection, bans, "ban_id", filters, *conditions)


@router.post("/client-bans", tags=["client bans"], response_model=ClientBan, status_code=201)
def ban_client(payload: BanCreate, actor: CurrentEmployee, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, text("SELECT * FROM ban_client(:actor_id, :client_id, :reason, :banned_until)"),
                      {"actor_id": actor.user_id, **payload.model_dump()})


@router.get("/client-bans/{ban_id}", tags=["client bans"], response_model=ClientBan)
def get_ban(ban_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(bans).where(bans.c.ban_id == ban_id))


@router.post("/client-bans/{ban_id}/lift", tags=["client bans"], response_model=ClientBan)
def lift_ban(ban_id: RecordId, actor: CurrentEmployee, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, text("SELECT * FROM lift_client_ban(:actor_id, :ban_id)"),
                      {"actor_id": actor.user_id, "ban_id": ban_id})
