from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, TimeoutError

from app.auth.router import router as auth_router
from app.bookings.router import router as booking_router
from app.club.directory import router as directory_router
from app.club.operations import router as operations_router
from app.core.database import create_database_engine
from app.core.dependencies import get_engine
from app.reports.router import availability_router, router as reports_router
from app.tariffs.router import router as tariff_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = create_database_engine()
    app.state.engine = engine
    try:
        yield
    finally:
        engine.dispose()


app = FastAPI(title="Computer Club", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(tariff_router)
app.include_router(booking_router)
app.include_router(availability_router)
app.include_router(directory_router)
app.include_router(operations_router)
app.include_router(reports_router)


@app.exception_handler(OperationalError)
@app.exception_handler(TimeoutError)
async def database_unavailable(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


@app.get("/health", tags=["system"])
def health(engine: Annotated[Engine, Depends(get_engine)]) -> dict[str, str]:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    return {"status": "ok"}
