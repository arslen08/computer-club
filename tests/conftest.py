import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from app.core.database import get_database_url


@pytest.fixture
def test_database():
    url = get_database_url()
    database_name = "club_test_" + uuid.uuid4().hex[:12]
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {database_name}")

    engine = create_engine(url.set(database=database_name))
    environment = {**os.environ, "POSTGRES_DB": database_name}

    def upgrade(revision="head", *, succeeds=True):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", revision],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            capture_output=True,
            text=True,
        )
        assert (result.returncode == 0) == succeeds, result.stderr
        return result

    try:
        yield engine, upgrade
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE {database_name}")
        admin.dispose()
