# Stage "base": runtime dependencies only.
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Stage "test": used by Jenkins (docker build --target test). Adds pytest and the tests.
# Run it on a network with a Postgres container, e.g.:
#   docker run --rm --network <net> -e DB_HOST=<postgres-container> event-app-test
FROM base AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY app.py .
COPY templates/ templates/
COPY tests/ tests/
CMD ["python", "-m", "pytest", "-v", "tests"]

# Final stage (the default): the production image. Tests are not included.
FROM base AS runtime
COPY app.py .
COPY templates/ templates/

RUN useradd --create-home appuser
USER appuser

EXPOSE 5000

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", "--access-logfile", "-", "app:app"]
