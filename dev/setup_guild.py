"""Prepare the config of the test bot from the production config.py.

    python3 dev/setup_guild.py /path/to/production/config.py

Reads the token and the server ID of the TEST bot from dev/config/.env (created
at the first run, for you to fill in). Creates the roles and channels that
config.py names in the test server, and writes dev/config/config.py with their
IDs. Run it again at any time: roles and channels that exist are used again.

The production config.py is only read. The script stops if the test bot is a
member of the production server or if the two servers are the same.
"""
import ast
import json
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v10"
CONFIG = Path(__file__).resolve().parent / "config"
ENV_TEMPLATE = """# Test bot. Never put the production token here.
DISCORD_TOKEN=
DISCORD_GUILD_ID=

# Matches docker-compose.dev.yml
DB_HOST=db
DB_PORT=3306
DB_NAME=franklin
DB_USERNAME=franklin
DB_PASSWORD=dev
REDIS_HOST=redis

# Web UI, only with WEBUI=1: OAuth2 page of the test application.
# Redirect URL to add there: http://localhost:5080/api/auth/discord/callback
DISCORD_CLIENT_ID=
DISCORD_CLIENT_SECRET=
DISCORD_MOD_ID=
FLASK_ENV=development
FLASK_BASE_URL=http://localhost:5080
FLASK_SECRET_KEY={secret}
"""
ROLES = {"MOD_ID": "Moderator", "ADMIN_ID": "Admin", "BOT_ID": "Bots", "MUTE_ID": "Muted", "SURV_ID": "Survivor"}
CHANNELS = {"LOG_CHAN": "mod-log", "UCMD_CHAN": "bot-commands", "MCMD_CHAN": "mod-commands",
            "RULE_CHAN": "rules", "CLAN_CHAN": "join-a-clan", "GENERAL_CHAN": "general",
            "WAR_CHAN": "war", "HONEYPOT_CHAN": "honeypot"}
SNOWFLAKE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")


def stop(message):
    raise SystemExit(f"STOP: {message}")


def read_env(path):
    pairs = (line.split("=", 1) for line in path.read_text().splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {k.strip(): v.strip().strip("'\"") for k, v in pairs}


def discord(token, method, path, body=None):
    request = urllib.request.Request(
        API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (https://github.com/Cryosec/Discord-Bot, 1.0)"})
    for _ in range(5):
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as err:
            if err.code == 429:
                time.sleep(float(err.headers.get("Retry-After", 2)))
                continue
            stop(f"Discord answered {err.code} to {method} {path}: {err.read().decode(errors='replace')[:300]}")
    stop("Discord keeps limiting the requests, try again later.")


def constants(source):
    """Assignments of simple names in config.py: name -> (node, value or None)."""
    found = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                value = None
            found[node.targets[0].id] = (node, value)
    return found


def rewrite(source, new_values):
    """Replace the values of whole assignments. Every other ID in the text becomes 0."""
    lines = source.splitlines()
    names = constants(source)
    for name, value in new_values.items():
        if name not in names:
            lines.append(f"{name} = {value!r}")
            continue
        node = names[name][0]
        lines[node.lineno - 1] = f"{name} = {value!r}"
        for i in range(node.lineno, node.end_lineno):
            lines[i] = ""
    keep = {str(v) for v in new_values.values()}
    return SNOWFLAKE.sub(lambda m: m.group() if m.group() in keep else "0", "\n".join(lines)) + "\n"


def main(argv):
    if len(argv) != 1:
        raise SystemExit(__doc__)
    source = Path(argv[0]).read_text(encoding="utf-8")
    prod = constants(source)
    prod_guild = str(prod["GUILD"][1])

    CONFIG.mkdir(exist_ok=True)
    env_file = CONFIG / ".env"
    if not env_file.exists():
        env_file.write_text(ENV_TEMPLATE.format(secret=secrets.token_hex(32)))
        env_file.chmod(0o600)
    env = read_env(env_file)
    token, guild = env.get("DISCORD_TOKEN"), env.get("DISCORD_GUILD_ID")
    if not token or not guild:
        stop(f"write DISCORD_TOKEN and DISCORD_GUILD_ID of the TEST bot in {env_file}, then run this again.")
    if guild == prod_guild:
        stop("DISCORD_GUILD_ID is the production server.")

    guilds = {g["id"] for g in discord(token, "GET", "/users/@me/guilds")}
    app = discord(token, "GET", "/oauth2/applications/@me")
    if prod_guild in guilds:
        stop("this bot is a member of the production server: is this the production token?")
    if guild not in guilds:
        stop("the test bot is not in the test server. Invite it with this link:\n"
             f"https://discord.com/oauth2/authorize?client_id={app['id']}&scope=bot+applications.commands"
             f"&permissions=8&guild_id={guild}")

    owner = app.get("team", {}).get("owner_user_id") if app.get("team") else app["owner"]["id"]
    values = {"GUILD": int(guild), "CRYO_ID": int(owner), "GA_ACCESS": [], "GA_CHANNELS": [],
              "AUTOMOD_DRY_RUN": True}
    # Members of the production server: nobody in the test server
    values.update({name: 0 for name in prod if name.endswith("_ID") and name not in ROLES and name not in values})

    roles = {r["name"]: r["id"] for r in discord(token, "GET", f"/guilds/{guild}/roles")}
    for key, name in ROLES.items():
        if name not in roles:
            print(f"New role: {name}")
            roles[name] = discord(token, "POST", f"/guilds/{guild}/roles", {"name": name})["id"]
        values[key] = int(roles[name])
    channels = {c["name"]: c["id"] for c in discord(token, "GET", f"/guilds/{guild}/channels") if c["type"] == 0}
    for key, name in CHANNELS.items():
        if name not in channels:
            print(f"New channel: #{name}")
            channels[name] = discord(token, "POST", f"/guilds/{guild}/channels", {"name": name, "type": 0})["id"]
        values[key] = int(channels[name])

    text = rewrite(source, values)
    ast.parse(text)
    (CONFIG / "config.py").write_text(text, encoding="utf-8")
    if not env.get("DISCORD_MOD_ID"):
        env_file.write_text(re.sub(r"(?m)^DISCORD_MOD_ID=.*$", f"DISCORD_MOD_ID={values['MOD_ID']}", env_file.read_text()))
    print(f"Written: {CONFIG / 'config.py'}\nGive yourself the Moderator role, then start the bot:\n"
          "docker compose -f docker-compose.dev.yml up --build")


if __name__ == "__main__":
    main(sys.argv[1:])
