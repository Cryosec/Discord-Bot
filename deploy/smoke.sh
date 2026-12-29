#!/bin/bash
# Check an image against a throwaway MariaDB and Redis, without Discord:
#   deploy/smoke.sh lord-franklin:test
set -euo pipefail
image=$1
id="lf-smoke-$$"
config=$(mktemp -d)
cleanup() {
    docker rm -f "$id-db" "$id-redis" "$id-app" >/dev/null 2>&1 || true
    docker network rm "$id" >/dev/null 2>&1 || true
    docker run --rm --user 0 --entrypoint rm -v "$config:/config" "$image" -rf /config/logs /config/backups || true
    rm -rf "$config"
}
trap cleanup EXIT

# Any name of config.py gives the same number: enough to import every cog
cat > "$config/config.py" <<'PY'
def __getattr__(name):
    if name.startswith("__"):
        raise AttributeError(name)
    return 1000
PY
cat > "$config/.env" <<ENV
DISCORD_TOKEN=x
DISCORD_CLIENT_ID=1
DISCORD_CLIENT_SECRET=x
DISCORD_GUILD_ID=1
DISCORD_MOD_ID=1
FLASK_SECRET_KEY=smoke
FLASK_BASE_URL=http://localhost
REDIS_HOST=$id-redis
DB_HOST=$id-db
DB_PORT=3306
DB_NAME=franklin
DB_USERNAME=franklin
DB_PASSWORD=smoke
ENV
chmod 777 "$config"; chmod 644 "$config"/.env "$config"/config.py

docker network create "$id" >/dev/null
docker run -d --name "$id-db" --network "$id" -e MARIADB_ROOT_PASSWORD=smoke -e MARIADB_DATABASE=franklin \
    -e MARIADB_USER=franklin -e MARIADB_PASSWORD=smoke mariadb:11 >/dev/null
docker run -d --name "$id-redis" --network "$id" redis:7 >/dev/null
run() { docker run --rm -i --network "$id" -v "$config:/config" "$image" "$@"; }

echo "== The image holds no secrets"
docker run --rm --entrypoint sh "$image" -c \
    'test "$(id -u)" = 99 && ! ls /app/config.py 2>/dev/null && ! find /app -name ".env*" -type f | grep .'

echo "== Migrations: applied once, with a backup"
run python migrate.py
run python migrate.py | grep "up to date"
test "$(ls "$config/backups" | wc -l)" = 1

echo "== Every cog loads and the database answers"
run python - <<'PY'
import asyncio
import bot_setup
from discord.ext import commands
import cogs.database as db

async def main():
    bot = commands.Bot(command_prefix="!", help_command=None, intents=bot_setup.build_intents())
    for extension in bot_setup.INIT_EXTENSIONS:
        bot.load_extension(extension)
    data = db.AsyncDatabase(bot)
    await data.addTimerBan("1", "Dec-01-2026 10:00:00")
    assert len(await data.getTimers()) == 1
    print(f"{len(bot.cogs)} cogs loaded")

asyncio.run(main())
PY

echo "== The web UI answers"
docker run -d --name "$id-app" --network "$id" -v "$config:/config" "$image" \
    gunicorn --bind 0.0.0.0:5000 webui.backend.app:app --worker-class gevent --workers 1 >/dev/null
for _ in $(seq 20); do
    docker exec "$id-app" python deploy/healthcheck.py >/dev/null && break
    sleep 1
done
docker exec "$id-app" python deploy/healthcheck.py
docker exec "$id-app" python -c "
import urllib.request as u
assert b'<div id=\"root\">' in u.urlopen('http://127.0.0.1:5000/').read()"
echo "OK"
