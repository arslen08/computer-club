from datetime import date
from decimal import Decimal
from typing import Annotated, Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app.bookings.schemas import Booking, BookingStatus, BookingType, PaymentMethod
from app.club.schemas import ComputerClass, InputModel


class HistoryPageParams(InputModel):
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0


class ReportPeriod(InputModel):
    date_from: date
    date_to: date

    @model_validator(mode="after")
    def validate_period(self) -> Self:
        if self.date_to <= self.date_from:
            raise ValueError("date_to must be later than date_from")
        return self


class BookingDetails(Booking):
    client_name: str
    inventory_number: str
    tariff_name: str
    computer_class: ComputerClass
    price_per_hour: Decimal
    payment_id: int | None
    payment_method: PaymentMethod | None
    paid_at: AwareDatetime | None
    paid_amount: Decimal
    refund_id: int | None
    refunded_at: AwareDatetime | None
    refunded_amount: Decimal
    net_amount: Decimal


class ClientRanking(BaseModel):
    client_id: int
    client_name: str
    paid_amount: Decimal
    refunded_amount: Decimal
    net_amount: Decimal
    spending_rank: int


class BookingStatistics(BaseModel):
    computer_class: ComputerClass
    booking_type: BookingType
    status: BookingStatus
    booking_count: int
    total_price: Decimal


class DailyRevenue(BaseModel):
    revenue_date: date
    paid_amount: Decimal
    refunded_amount: Decimal
    net_amount: Decimal
    paid_booking_count: int
    average_paid_check: Decimal | None
    previous_net_amount: Decimal | None
    net_change: Decimal | None
    net_change_percent: Decimal | None
    cumulative_net_amount: Decimal
