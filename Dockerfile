FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
COPY docs/Sample ./docs/Sample
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --upgrade "pip>=26.2" "setuptools>=83" \
    && pip install .
RUN useradd --create-home appuser && mkdir -p /data && chown appuser:appuser /data
USER appuser
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
