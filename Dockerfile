FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY satellite.example.toml /app/satellite.example.toml
COPY deploy/satellite-entrypoint.py /app/satellite-entrypoint.py
COPY deploy/container-entrypoint.py /app/container-entrypoint.py

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /config \
    && chown -R appuser:appuser /app /config

USER appuser

EXPOSE 8080

ENTRYPOINT ["python", "/app/container-entrypoint.py"]
