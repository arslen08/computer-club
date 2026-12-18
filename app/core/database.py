import os

from sqlalchemy import URL, create_engine
from sqlalchemy.engine import Engine

from app.core.config import load_environment, require_environment_variable


APP_DB_USER = "club_app"


def _database_url(username: str, password: str) -> URL:
    return URL.create(
        drivername="postgresql+psycopg",
        username=username,
        password=password,
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "55432")),
        database=os.getenv("POSTGRES_DB", "computer_club"),
    )


def get_database_url() -> URL:
    """Connection for Alembic and database administration."""
    load_environment()
    return _database_url(
        os.getenv("POSTGRES_USER", "club_owner"),
        require_environment_variable("POSTGRES_PASSWORD"),
    )


def get_app_database_url() -> URL:
    """Connection using the application's limited PostgreSQL role."""
    load_environment()
    return _database_url(APP_DB_USER, require_environment_variable("APP_DB_PASSWORD"))


def create_database_engine() -> Engine:
    return create_engine(
        get_app_database_url(), pool_pre_ping=True, connect_args={"connect_timeout": 5}
    )
