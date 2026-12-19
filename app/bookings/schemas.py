from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


EntityId = Annotated[int, Field(gt=0, le=2_147_483_647)]
DurationMinutes = Annotated[int, Field(ge=60, le=720, multiple_of=30)]
BookingStatus = Literal["confirmed", "cancelled", "no_show"]
BookingType = Literal["online", "walk_in"]
PaymentMethod = Literal["cash", "card", "sbp"]
BookingSort = Literal["booking_id", "start_time", "end_time", "created_at", "total_price", "status"]


class BookingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: EntityId | None = None
    computer_id: EntityId
    start_time: AwareDatetime | None = None
    duration_minutes: DurationMinutes
    payment_method: PaymentMethod


class BookingExtend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    duration_minutes: DurationMinutes
    payment_method: PaymentMethod


class Booking(BaseModel):
    booking_id: int
    client_id: int
    computer_id: int
    employee_id: int | None
    tariff_id: int
    booking_type: BookingType
    start_time: AwareDatetime
    end_time: AwareDatetime
    total_price: Decimal
    status: BookingStatus
    created_at: AwareDatetime


class BookingFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: EntityId | None = None
    computer_id: EntityId | None = None
    status: BookingStatus | None = None
    booking_type: BookingType | None = None
    start_from: AwareDatetime | None = None
    start_to: AwareDatetime | None = None
    sort_by: BookingSort = "start_time"
    sort_order: Literal["asc", "desc"] = "desc"
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0

    @model_validator(mode="after")
    def validate_date_range(self) -> Self:
        if self.start_from is not None and self.start_to is not None and self.start_from >= self.start_to:
            raise ValueError("start_to must be later than start_from")
        return self


class BookingPage(BaseModel):
    items: list[Booking]
    total: int
    limit: int
    offset: int


class Payment(BaseModel):
    payment_id: int
    booking_id: int
    operation_type: Literal["payment", "refund"]
    amount: Decimal
    payment_method: PaymentMethod
    created_at: AwareDatetime
