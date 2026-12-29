# The image holds the code. Everything specific to a server is in one volume,
# /config: config.py, .env, webui.env (optional), logs/, backups/.

# --- Frontend ---
FROM node:22-bookworm-slim AS frontend
WORKDIR /src
RUN npm install -g pnpm@9
COPY webui/frontend/package.json webui/frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY webui/frontend/ ./
RUN pnpm run build

# --- Python packages (the mariadb driver is compiled) ---
FROM python:3.11-slim-bookworm AS python
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libmariadb-dev
RUN python -m venv /opt/venv
COPY requirements.lock .
RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.lock

# --- Runtime ---
FROM python:3.11-slim-bookworm
# mariadb-client: mariadb-dump for the backup before a migration. tini: signals and zombies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmariadb3 mariadb-client tini \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=python /opt/venv /opt/venv
COPY . .
COPY --from=frontend /src/dist webui/frontend/dist
# The code looks for these files next to itself
RUN ln -s /config/.env .env \
    && ln -s /config/webui.env webui/backend/.env \
    && ln -s /config/logs logs \
    && chmod +x deploy/entrypoint.sh \
    && mkdir /config && chown 99:100 /config
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/config PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ARG VERSION=dev
ENV APP_VERSION=$VERSION
VOLUME /config
EXPOSE 5000
# nobody:users, the owner of the Unraid shares
USER 99:100
HEALTHCHECK --interval=60s --timeout=10s --start-period=90s CMD ["python", "deploy/healthcheck.py"]
ENTRYPOINT ["tini", "-g", "--", "deploy/entrypoint.sh"]
