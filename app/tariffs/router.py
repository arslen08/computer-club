from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import bindparam, column, select, table, text
from sqlalchemy.dialects.postgresql import ENUM, JSONB
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError

from app.auth.dependencies import get_current_account, require_employee
from app.club.schemas import ComputerClass, Page, PageParams, RecordId
from app.club.service import get_row, list_page
from app.core.dependencies import DatabaseConnection


DurationMinutes = Annotated[int, Query(ge=60, le=720, multiple_of=30)]

router = APIRouter(prefix="/tariffs", tags=["tariffs"])
tariff_versions = table(
    "tariffs", column("tariff_id"), column("name"),
    column("computer_class", ENUM("standard", "premium", name="computer_class_enum", create_type=False)),
    column("min_duration_minutes"), column("max_duration_minutes"), column("price_per_hour"), column("is_active"),
)


class TariffTerms(BaseModel):
    name: str
    min_duration_minutes: int
    max_duration_minutes: int | None = None
    price_per_hour: Decimal


class TariffInput(TariffTerms):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    min_duration_minutes: Annotated[int, Field(gt=0, le=2147483647)]
    max_duration_minutes: Annotated[int, Field(gt=0, le=2147483647)] | None = None
    price_per_hour: Annotated[Decimal, Field(gt=0, max_digits=8, decimal_places=2)]


class Tariff(TariffTerms):
    tariff_id: int
    computer_class: ComputerClass


class TariffVersion(Tariff):
    is_active: bool


class TariffFilters(PageParams):
    computer_class: ComputerClass | None = None
    is_active: bool | None = None
    sort_by: Literal["tariff_id", "computer_class", "min_duration_minutes", "price_per_hour"] = "tariff_id"


class TariffQuote(BaseModel):
    tariff_id: int
    computer_class: ComputerClass
    duration_minutes: int
    price_per_hour: Decimal
    total_price: Decimal


@router.get("", dependencies=[Depends(require_employee)], response_model=Page[TariffVersion])
def list_versions(filters: Annotated[TariffFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.computer_class is not None:
        conditions.append(tariff_versions.c.computer_class == filters.computer_class)
    if filters.is_active is not None:
        conditions.append(tariff_versions.c.is_active == filters.is_active)
    return list_page(connection, tariff_versions, "tariff_id", filters, *conditions)


@router.get("/versions/{tariff_id}", dependencies=[Depends(require_employee)], response_model=TariffVersion)
def get_version(tariff_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(tariff_versions).where(tariff_versions.c.tariff_id == tariff_id))


@router.get("/quote", dependencies=[Depends(get_current_account)])
def quote_tariff(
    computer_class: ComputerClass,
    duration_minutes: DurationMinutes,
    connection: DatabaseConnection,
) -> TariffQuote:
    quote = connection.execute(
        text("""
            SELECT * FROM find_applicable_tariff(
                CAST(:computer_class AS computer_class_enum), :duration_minutes
            )
        """),
        {"computer_class": computer_class, "duration_minutes": duration_minutes},
    ).mappings().one_or_none()
    if quote is None:
        raise HTTPException(status_code=404, detail="No active tariff for this class and duration")
    return TariffQuote(
        **quote, computer_class=computer_class, duration_minutes=duration_minutes
    )


@router.get("/{computer_class}", dependencies=[Depends(get_current_account)])
def list_tariffs(computer_class: ComputerClass, connection: DatabaseConnection) -> list[Tariff]:
    rows = connection.execute(
        text("""
            SELECT tariff_id, name, computer_class, min_duration_minutes,
                   max_duration_minutes, price_per_hour
            FROM tariffs
            WHERE computer_class = CAST(:computer_class AS computer_class_enum) AND is_active
            ORDER BY min_duration_minutes
        """),
        {"computer_class": computer_class},
    ).mappings()
    return [Tariff.model_validate(row) for row in rows]


@router.put("/{computer_class}", dependencies=[Depends(require_employee)])
def replace_tariffs(
    computer_class: ComputerClass,
    tariffs: Annotated[list[TariffInput], Body(min_length=1)],
    connection: DatabaseConnection,
) -> list[Tariff]:
    try:
        rows = connection.execute(
            text("""
                SELECT * FROM replace_tariff_schedule(
                    CAST(:computer_class AS computer_class_enum), :tariffs
                )
                ORDER BY min_duration_minutes
            """).bindparams(bindparam("tariffs", type_=JSONB)),
            {"computer_class": computer_class, "tariffs": [t.model_dump(mode="json") for t in tariffs]},
        ).mappings()
        schedule = [Tariff.model_validate(row) for row in rows]
        connection.commit()
    except DBAPIError as error:
        connection.rollback()
        state = error.orig.sqlstate
        if state in {"40001", "40P01"}:
            raise HTTPException(status_code=409, detail="Concurrent tariff update. Retry the request.") from error
        if state == "23P01":
            raise HTTPException(status_code=422, detail="Tariff duration ranges overlap") from error
        if state in {"22003", "22023", "23502", "23514"}:
            raise HTTPException(status_code=422, detail=error.orig.diag.message_primary) from error
        raise
    return schedule
