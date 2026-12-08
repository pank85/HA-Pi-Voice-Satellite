FROM node:24-bookworm-slim AS pi-deps
WORKDIR /pi
COPY pi-agent/package.json pi-agent/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts

FROM node:24-bookworm-slim AS node-runtime

FROM python:3.12-slim-bookworm AS esphome-tool

RUN python -m venv /opt/esphome \
    && /opt/esphome/bin/pip install --no-cache-dir 'esphome==2026.11.2'

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/app/pi/node_modules/.bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin" \
    ESPHOME_BIN=/opt/esphome/bin/esphome

WORKDIR /app

# One image runs both the Python voice app and the Node Pi agent.
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=esphome-tool /opt/esphome /opt/esphome

COPY pyproject.toml README.md ./
COPY src ./src
COPY satellite.example.toml /app/satellite.example.toml
COPY deploy/satellite-entrypoint.py /app/satellite-entrypoint.py
COPY deploy/container-entrypoint.py /app/container-entrypoint.py
COPY deploy/firmware /app/firmware

COPY pi-agent/runtime.mjs pi-agent/server.mjs pi-agent/models.mjs pi-agent/web-search.mjs pi-agent/home-assistant.mjs /app/pi/
COPY pi-agent/prompts /app/pi/prompts
COPY skill /app/skills
COPY --from=pi-deps /pi/node_modules /app/pi/node_modules

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /config /piper-data /data /config/pi-agent \
    && chown -R appuser:appuser /app /config /piper-data /data

USER appuser

EXPOSE 8080 8093

ENTRYPOINT ["python", "/app/container-entrypoint.py"]
