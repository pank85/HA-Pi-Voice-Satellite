FROM node:24-bookworm-slim

ENV NODE_ENV=production
WORKDIR /app
COPY pi-agent/package.json pi-agent/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY pi-agent/runtime.mjs pi-agent/server.mjs pi-agent/models.mjs pi-agent/web-search.mjs ./
COPY pi-agent/prompts ./prompts
USER 10001:10001
ENV PI_SESSION_DIR=/data/sessions PI_WORKSPACE=/data PI_HOST=0.0.0.0 PI_PORT=8091
CMD ["node", "server.mjs"]
