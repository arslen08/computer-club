FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml ./
COPY app/ ./app/

RUN python -m pip install --no-cache-dir ".[dev]" \
    && useradd --create-home --uid 10001 club \
    && chown -R club:club /app

COPY --chown=club:club alembic.ini ./
COPY --chown=club:club db/ ./db/
COPY --chown=club:club scripts/ ./scripts/
COPY --chown=club:club tests/ ./tests/

USER club
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
