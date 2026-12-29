# Development and deployment

    branch → test bot on the dev machine → push (CI) → merge into main → image on GHCR → update the container

The code lives in the image. A server keeps only `/config`:

| File | Content |
| --- | --- |
| `config.py` | IDs, texts and filter lists of the Discord server |
| `.env` | Tokens, database, Redis and web UI settings |
| `webui.env` | Optional: other settings for the web UI. Without it the web UI reads `.env` |
| `logs/`, `backups/` | Written by the container |

## Daily work

1. Make a branch and change the code. Add a test for each fix.
2. Try it with the test bot: `docker compose -f docker-compose.dev.yml up --build`. A saved cog is reloaded in the running test bot. `timers.py`, `support.py`, `franky.py`, `bot_setup.py` and `cogs/database.py` need `docker compose -f docker-compose.dev.yml restart bot`.
3. Push. CI runs the tests, builds the web UI and the image, and checks the image against a real MariaDB and Redis.
4. Merge into `main`. CI publishes `ghcr.io/cryosec/lord-franklin:latest` and `:sha-<commit>`.
5. Update the container on the server. At the start it backs up the database and applies the new files of `migrations/`.

**Rollback:** set the tag of the container to the earlier `sha-<commit>` and start it again. Migrations are additive, so the earlier code works with the newer schema. To restore data too, use the newest file in `backups/`.

**Migrations:** name the file `YYYY-MM-DD_what.sql`. It must be additive and idempotent, and the code must work also before it runs: if the backup or a migration fails, the bot starts anyway and the log says why.

## Test bot, first time

1. In the Discord developer portal, copy the token of the test application.
2. Run `python3 dev/setup_guild.py <production config.py>`. It creates `dev/config/.env`: write the token and the ID of the test server there.
3. Run it again. It prints the invite link if the bot is not in the test server yet. Then it creates the roles and channels and writes `dev/config/config.py`, with no ID of the production server in it.
4. Give yourself the Moderator role in the test server and start the stack.

The web UI is off by default. Turn it on with `WEBUI=1` after you filled in the OAuth2 values in `dev/config/.env`; it answers on `http://localhost:5080`.

## First move of a server to the image

Until now the server mounted a copy of the repository on `/app`. That mount would hide the code of the image, so it must go.

1. After the first merge, make the package public: GitHub → Packages → `lord-franklin` → Package settings → Change visibility. The image holds no secrets.
2. Write down the current settings of the container (repository, paths, port, network, extra parameters) and stop it. Back up the database and the old folder. Do not delete the old folder.
3. Make a new folder, for example `/mnt/user/appdata/lord-franklin`:

       old=/mnt/user/appdata/<old folder>; new=/mnt/user/appdata/lord-franklin
       mkdir -p $new/logs
       cp $old/config.py $old/.env $new/
       cp $old/webui/backend/.env $new/webui.env
       chown -R 99:100 $new && chmod 600 $new/.env $new/webui.env

4. Add `AUTOMOD_DRY_RUN = True` to the new `config.py`.
5. Edit the container: repository `ghcr.io/cryosec/lord-franklin:latest`, remove the path `/app`, add the path `/config` → the new folder. Keep the port (container port 5000) and the network. Remove a custom command, if any.
6. Start it and read the log: the backup, three migrations, then "Logged in as".
7. Create the AutoMod rules, alert only: `docker exec <container> python automod_rules.py --check`, then the same without `--check`. The bot needs the Manage Server and View Audit Log permissions.
8. In the server, send `@bot jacsetup` as the owner to post the Join-A-Clan button.
9. Watch the AutoMod alerts for some days. Then set `AUTOMOD_DRY_RUN = False`, send `@bot reconf`, and enforce one rule at a time with `automod_rules.py --enforce <rule>`.

**Way back:** stop the container and put back the settings of step 2. The migrations do not break the earlier code.
