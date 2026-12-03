FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY satellite.example.toml /app/satellite.example.toml
COPY deploy/satellite-entrypoint.py /app/satellite-entrypoint.py

RUN pip install --no-cache-dir . \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /config \
    && chown -R appuser:appuser /app /config

USER appuser

EXPOSE 8080

ENTRYPOINT ["hermes-voice-satellite"]
