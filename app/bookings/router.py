from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, status
from sqlalchemy import text

from app.auth.dependencies import CurrentAccount, CurrentEmployee
from app.bookings import service
from app.bookings.schemas import Booking, BookingCreate, BookingExtend, BookingFilters, BookingPage, Payment
from app.core.dependencies import DatabaseConnection


router = APIRouter(prefix="/bookings", tags=["bookings"])
BookingId = Annotated[int, Path(gt=0, le=2_147_483_647)]


@router.post("", response_model=Booking, status_code=status.HTTP_201_CREATED)
def create_booking(payload: BookingCreate, account: CurrentAccount, connection: DatabaseConnection) -> Booking:
    if account.role == "client":
        if payload.client_id is not None and payload.client_id != account.client_id:
            raise HTTPException(status_code=403, detail="Clients may only book for themselves")
        if payload.start_time is None:
            raise HTTPException(status_code=422, detail="start_time is required for online bookings")
        client_id = account.client_id
    else:
        if payload.client_id is None:
            raise HTTPException(status_code=422, detail="client_id is required for employee bookings")
        client_id = payload.client_id

    return service.execute_booking_change(
        connection,
        text("""
            SELECT * FROM create_booking(
                :actor_id, :client_id, :computer_id, :start_time,
                :duration_minutes, :payment_method
            )
        """),
        {"actor_id": account.user_id, **payload.model_dump(), "client_id": client_id},
    )


@router.get("", response_model=BookingPage)
def list_bookings(filters: Annotated[BookingFilters, Query()], account: CurrentAccount, connection: DatabaseConnection) -> BookingPage:
    return service.list_bookings(connection, account.user_id, filters)


@router.get("/{booking_id}", response_model=Booking)
def get_booking(booking_id: BookingId, account: CurrentAccount, connection: DatabaseConnection) -> Booking:
    return service.get_booking(connection, account.user_id, booking_id)


@router.get("/{booking_id}/payments", response_model=list[Payment])
def get_booking_payments(booking_id: BookingId, account: CurrentAccount, connection: DatabaseConnection) -> list[Payment]:
    return service.get_booking_payments(connection, account.user_id, booking_id)


@router.post("/{booking_id}/cancel", response_model=Booking)
def cancel_booking(booking_id: BookingId, account: CurrentAccount, connection: DatabaseConnection) -> Booking:
    return service.execute_booking_change(
        connection,
        text("SELECT * FROM cancel_booking(:actor_id, :booking_id)"),
        {"actor_id": account.user_id, "booking_id": booking_id},
    )


@router.post("/{booking_id}/extend", response_model=Booking, status_code=status.HTTP_201_CREATED)
def extend_booking(booking_id: BookingId, payload: BookingExtend, account: CurrentEmployee, connection: DatabaseConnection) -> Booking:
    return service.execute_booking_change(
        connection,
        text("SELECT * FROM extend_booking(:actor_id, :booking_id, :duration_minutes, :payment_method)"),
        {"actor_id": account.user_id, "booking_id": booking_id, **payload.model_dump()},
    )


@router.post("/{booking_id}/no-show", response_model=Booking)
def mark_booking_no_show(booking_id: BookingId, account: CurrentEmployee, connection: DatabaseConnection) -> Booking:
    return service.execute_booking_change(
        connection,
        text("SELECT * FROM mark_booking_no_show(:actor_id, :booking_id)"),
        {"actor_id": account.user_id, "booking_id": booking_id},
    )
