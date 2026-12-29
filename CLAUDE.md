# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

"Lord Franklin" — a **single-guild** Discord moderation/community bot (py-cord) for OperatorDrewski's server, plus an optional web admin dashboard for moderators. The bot is a live production service that performs destructive actions (bans, kicks, message deletion, timeouts), so treat changes accordingly (see Testing & rollout).

> ⚠️ **CRITICAL — `cogs/` is live-editing production.** The running bot watches `cogs/` with **cogwatch** and hot-reloads on save. Any edit you write to a file under `cogs/` is applied to the **production bot immediately**, with no build, restart, or deploy step and no confirmation. There is no staging boundary between the working tree and prod for cog code. Do not edit files in `cogs/` as scratch/experimentation, do not save partial or intermediate states, and never leave a cog in a broken state — a syntax error or exception at import time takes that cog (and its moderation coverage) offline the moment you save. Make changes only when they are complete and correct, or work on a copy outside `cogs/` first.

## Big picture: two processes, one database

There are two independently-running programs that **share a MariaDB database but do not talk to each other**:

1. **The Discord bot** — `franky.py` + `cogs/` (py-cord). DB access goes through the `AsyncDatabase` facade in [cogs/database.py](cogs/database.py).
2. **The web UI** — `webui/backend/app.py` (Flask REST API) + `webui/frontend/` (React SPA). The backend is a *second, independent client* of the same MariaDB, with its own connection logic in `get_db_connection()`.

Consequence: **DB write logic is duplicated.** A schema change or new table usually needs mirroring in both [cogs/database.py](cogs/database.py) and [webui/backend/app.py](webui/backend/app.py). The web UI has no live channel to the running bot — it only reads/writes the shared tables.

## Running & building

The bot requires a `.env` (secrets: `DISCORD_TOKEN`, `DB_USERNAME/PASSWORD/HOST/PORT/NAME`) and a `config.py` — **both are gitignored** and must exist before the bot starts.

- **Run the bot:** `python -u franky.py`
- **Run the web backend:** `gunicorn --bind 0.0.0.0:5000 webui.backend.app:app --worker-class gevent --workers 4` (needs its own `.env` in `webui/backend/`, plus a Redis server for sessions)
- **Frontend dev server:** `cd webui/frontend && npm run dev`
- **Frontend build:** `cd webui/frontend && npm run build` (Vite → `dist/`, which Flask serves in production)
- **Frontend lint:** `cd webui/frontend && npm run lint`
- **Docker (both processes in one container):** the root [Dockerfile](Dockerfile) builds the frontend, then its `CMD` runs gunicorn in the background and the bot in the foreground. Deployment is via the unRAID template `lord-franklin-bot.xml`.

- **Tests:** `python -m pytest -q tests` in a venv with `requirements-dev.txt` (py-cord, pytz, pytest, plus Flask, Flask-Session, redis, requests, python-dotenv for `tests/test_webui_auth.py`). `tests/conftest.py` stubs `config.py` and `cogs.database` (no DB or Discord connection needed). There is no linter config beyond inline `# pylint: disable=...` headers.
- **AutoMod rules:** `python automod_rules.py --check` validates `config.py` and prints the rules without API calls. Without flags it creates/updates the rules (alert only). `--enforce <rule…|all>` / `--alert-only <rule…>` add/remove the block action, `--disable` turns all bot rules off (rollback).

## Bot architecture

`franky.py` is the entry point: it loads the cogs listed in `bot_setup.INIT_EXTENSIONS` with the intents of `bot_setup.build_intents()`, sets the `!`/mention prefix and owner, then runs two `@tasks.loop` background jobs — `check_timers` (every 60 min, logic in [timers.py](timers.py): expires temp mutes/bans and prunes JAC entries older than 14 days) and `war_channel` (every 15 min). On `on_ready` it starts the **cogwatch** hot-reloader watching `cogs/` and registers the persistent `Survivor` button view.

**No privileged intents.** Discord denied `members`, `message_content` and `presences`; all three are off. Consequences:
- `message.content`, `embeds`, `attachments` are empty, except in DMs, in messages that mention the bot, and in interactions. Prefix commands work only as `@bot cmd`. Never write a filter that reads message content: use an AutoMod rule.
- No member cache: use `guild.fetch_member` (handle `discord.NotFound`), never `guild.get_member`/`payload.member`.
- No `on_member_join/remove/update`: joins come from the system join message (`support.is_member_join`), kicks and timeouts from `on_raw_audit_log_entry` (needs the bot's View Audit Log permission).

Cogs live in `cogs/`, each exporting `setup(bot)`:

- [cogs/automod.py](cogs/automod.py) — acts on the Discord AutoMod rules created by [automod_rules.py](automod_rules.py) (`on_auto_moderation_action_execution`; the payload has no content, only rule, user, channel, matched keyword). Rule → action: `invite-banlist` → ban; `invites`/`scam`/`everyone-spam` → 1-day timeout + Ban/Cancel review embed; `blacklist` → warn + DB. Acts only on the alert action event and dedups per user, so one message gives one action. With `config.AUTOMOD_DRY_RUN` not exactly `False` (also when missing) it only posts "AutoMod dry run" embeds.
- [cogs/events.py](cogs/events.py) — event logging. `on_message` handles the join system message and the Join-A-Clan 14-day dedup (per author only: the invite link is unreadable). `on_member_ban` and `on_raw_audit_log_entry` (kick, timeout, AutoMod timeout) post log embeds with **persistent buttons** (Unban, Undo timeout). The bot's own review timeouts (`support.is_review_timeout`) get no timeout log: their review embed is enough.
- [cogs/jac.py](cogs/jac.py) — Join-A-Clan ads. `/jac post` and the pinned persistent "Post your clan" button (`JacPostView`, registered in the cog's `on_ready`; posted with the owner command `@bot jacsetup`) open a `DesignerModal` (name, invite, platforms, description). `validate` refuses non-invites, links in name/description, banlisted/scam text (substring) and blacklisted words (whole word), expired invites, invites to this server, and a second ad within 14 days per author, per invite code (case-insensitive) or per server (`jac.guild_id`, from `fetch_invite`; rows without it fall back to the code check). Submissions run one at a time under a lock. Valid ads become an embed in `config.CLAN_CHAN`. `/jac info` is the mods' lookup.
- [cogs/moderation_slash.py](cogs/moderation_slash.py) — moderation slash commands (`/mute`, `/ban`, …), registered with `guild_ids=[config.GUILD]`, hidden from users without `MOD_PERMISSIONS` (Manage Messages) and checked with `has_any_role`. `refusal()` protects staff, the owner, the bot and the caller from the ban, tempban, kick, mute and timeout commands. `parse_duration` refuses a text that is not fully valid. A timer row is ended only after the Discord action succeeded, so `check_timers` can try again. Kick and ban DB rows and log embeds come from the event handlers, not from the commands (`/ban` puts the mod's name in the audit reason).
- [cogs/users.py](cogs/users.py) / [cogs/users-slash.py](cogs/users-slash.py) — public info commands (`roles`, `twitch`, `faq`, `me`, `rr`). The prefix versions in `users.py` work only as `@bot cmd`.
- [cogs/admin.py](cogs/admin.py) — owner-only (`@commands.is_owner()`) hidden commands: load/unload/reload extensions, `reconf` (hot-reload `config.py` and `support.py`), etc.
- [cogs/database.py](cogs/database.py) — `Database`: sync MariaDB wrapper (`DB_CONFIG`, `_execute_query`) with **one connection per call and no driver pool**: the mariadb pool loses a connection at each server outage and never replaces it. Texts longer than `TEXT_MAX` are cut in the same way on insert and on delete. Bot code uses `AsyncDatabase(bot)`, which runs each call in a worker thread and must be awaited. Both are stateless, so the code builds them in several places (module-level in `franky.py`, per cog); the concurrency limit is one semaphore of `MAX_CONNECTIONS` slots on the bot (`bot.db_limiter`), shared by all facades and kept across cog reloads. A new `Database` method needs its async twin (a test checks this).
- [cogs/honeypot.py](cogs/honeypot.py) — bans (or mutes) whoever posts in `config.HONEYPOT_CHAN`.
- `giveaway.py`, `poll.py`, `modalpoll.py` — present but **disabled** (commented out in `bot_setup.INIT_EXTENSIONS`).

[support.py](support.py) holds shared helpers: `press()`, the shared flow of the persistent log buttons, the persistent `Survivor` role-button view, and `get_logger()` (rotating file logs under `logs/`).

**Persistent log buttons.** Unban/Undo (`events.py`), scam Ban/Cancel (`automod.py`) and honeypot Ban/Release (`honeypot.py`) have fixed custom_ids (`lf:*`) and keep their state in the embed fields `User ID`, `Reason` and `Timeout until` (py-cord 2.8.1 has no DynamicItem). Each cog registers its views in `on_ready` and in `__init__` when `bot.is_ready()`. `support.press` does: mod-only check, per-message lock, re-fetch of the message (no components = already handled), relevance check (an old button never undoes a newer ban or timeout), then Discord action → close the message → DB step. Do not rename the custom_ids or the state fields: old embeds would stop working. The Unban `Reason` field must stay the exact text `addBan` stored, because `delBan` matches on it.

[config.py](config.py) is **gitignored** and single-guild specific: it hardcodes all guild/role/channel IDs, embed colors, and the filter lists (`BLACKLIST`, `SCAMURLS`, `SCAMTEXT`, `NSFW`, `INVITE_WHITELIST`, `INVITE_BANLIST`) plus command help strings. The filter lists are read only by `automod_rules.py`: after a change, run it again. AutoMod settings: `AUTOMOD_DRY_RUN` (bool, default dry run) and optional `AUTOMOD_ALERT_CHAN` (defaults to `LOG_CHAN`). Porting the bot to another server means rewriting this file. `!reconf` reloads it without restarting.

## Data model

MariaDB tables (no ORM, no migration framework): `jac`, `timers`, `warn_user`, `warn_reasons`, `new_users`, `kill_board`. The schema is defined implicitly by the SQL in [cogs/database.py](cogs/database.py); the original `CREATE TABLE` statements and the one-time migration from the legacy Python `shelve` persistence live in [scripts/shelve2maria.py](scripts/shelve2maria.py). The `scripts/*.db` files are the old shelve dumps.

Schema changes since then are plain SQL files in [migrations/](migrations), run by hand on the DB (idempotent, additive). Bot code must keep working before the migration runs: `jac.guild_id` ([2026-10-29_jac_guild_id.sql](migrations/2026-10-29_jac_guild_id.sql)) is read with `SELECT *` and written with a fallback on "Unknown column". `jac.link` ([2026-12-29_jac_link.sql](migrations/2026-12-29_jac_link.sql)) falls back to "Not available" when the link does not fit.

## Web UI

- **Backend** ([webui/backend/app.py](webui/backend/app.py)) — Flask. Discord **OAuth2** login (`/api/auth/discord/*`); authorization checks that the logged-in user holds a mod role in the guild via the bot token, at login and again every 15 min (`ensure_mod`, used by `mod_required` and `/api/auth/status`). Transient Discord errors keep a session for at most 60 min after the last good check. A confirmed role loss writes the Redis key `revoked:<user_id>` (75 min TTL), which denies every session of that user until a new mod login. A logout writes `revoked-sid:<sid>`, because a concurrent request can write the old session back. Request bodies are checked by `input_error`. The frontend calls the API through `apiFetch` (`src/api.js`), which logs out on 401, and polls the status every 5 min. Server-side sessions in **Redis**. A CRUD REST API under `/api/*` (jac, timers, warnings/kicks/bans "infractions", stats, new-users) operates directly on MariaDB. Serves the built SPA from the frontend `dist/`.
- **Frontend** (`webui/frontend/src/`) — React 19 + Vite + Tailwind. Components map to API resources (`InfractionManagement`, `JacManagement`, `TimerManagement`, `NewUsersManagement`); auth state via `AuthProvider`/`AuthContext`.

## Conventions & gotchas

- **py-cord, not discord.py.** The Docker build explicitly uninstalls `discord.py` and installs `py-cord`. Do not introduce discord.py-only APIs.
- **Timestamps are US/Central.** All persisted dates and timer comparisons use `tz_TX = pytz.timezone("US/Central")` with the format `"%b-%d-%Y %H:%M:%S"` (the community is US-based). Only `on_ready`'s console print uses Europe/Rome. Match the Central-time convention when touching timers or dates.
- **Cogs hot-reload on save via cogwatch — this means saving a file in `cogs/` edits production live** (see the critical warning at the top). The owner can also `!reload <cog>` or `!reconf`. **`timers.py`, `support.py`, `franky.py`, `bot_setup.py` and `cogs/database.py` are not hot-reloaded**: a change that touches them and a cog must be deployed with the container stopped, not copied file by file.
- Legacy/dead files to ignore: `database.old`, `webui/backend/oldapp.py`, `old_Dockerfile`, `scripts/*.db`.
- **git ownership:** on this unRAID host git may reject the repo with "dubious ownership"; fix once with `git config --global --add safe.directory /mnt/user/appdata/discord-bot/v4`.

## Testing & rollout

This is a live single-guild production bot with irreversible moderation actions, and there is **no test guild**: the first contact with real Discord is production. Before deploying a change:

- Add or update a pytest test for every handler or command you touch (mock bot/guild/channel; build real py-cord payload objects such as `discord.raw_models.RawAuditLogEntryEvent(data)` or `discord.AutoModActionExecutionEvent(state, data)` so attribute-name errors show up). The suite must pass.
- Roll out new automated actions in dry run first (`AUTOMOD_DRY_RUN = True`, AutoMod rules alert-only), then enforce one rule at a time.
- Manually exercise the affected path end-to-end (e.g. for a moderation change, run the command and confirm the DB row + log embed + button flow all behave).
- When a change touches the DB layer, verify **both** clients — the bot (`cogs/database.py`) and the web API (`webui/backend/app.py`) — still agree on the schema.
