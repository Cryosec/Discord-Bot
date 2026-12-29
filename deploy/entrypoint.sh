#!/bin/bash
# Start the container: migrations, web UI in the background, bot in the foreground.
# With arguments, run them instead: docker run ... python automod_rules.py --check
cd /app || exit 1

for file in config.py .env; do
    if [ ! -r "/config/$file" ]; then
        echo "ERROR: /config/$file is missing or not readable by user $(id -u):$(id -g)."
        exit 1
    fi
done
if ! mkdir -p /config/logs || [ ! -w /config/logs ]; then
    echo "ERROR: /config/logs is not writable by user $(id -u):$(id -g)."
    exit 1
fi

if [ $# -gt 0 ]; then
    exec "$@"
fi

echo "Lord Franklin, version ${APP_VERSION:-unknown}"

# The bot works also before a migration: moderation must not wait for it
if [ "${AUTO_MIGRATE:-1}" = 1 ]; then
    python migrate.py || echo "WARNING: migrations not applied, see above. The bot starts anyway."
fi

# The web UI restarts on its own (for example when Redis is not up yet) and
# never stops the bot. The container ends when the bot ends.
if [ "${WEBUI:-1}" = 1 ]; then
    while true; do
        gunicorn --bind 0.0.0.0:5000 webui.backend.app:app --worker-class gevent --workers "${WEB_WORKERS:-4}" --log-level info
        echo "WARNING: the web UI stopped, new start in 15 seconds."
        sleep 15
    done &
fi

exec python -u franky.py
