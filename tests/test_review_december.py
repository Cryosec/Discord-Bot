"""Regression tests for the December 2026 review: timers, target checks, limits, DB outages."""
import asyncio
import importlib
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import timers
from cogs import events, moderation_slash
from conftest import FakeDbError
from test_automod_cog import env  # noqa: F401 - fixture
from test_events import _cog as _events_cog
from test_slash import _ctx, _member, _mod_cog, _timer_cog
import automod_rules as ar

users_slash = importlib.import_module("cogs.users-slash")
END = "Dec-01-2026 10:00:00"
MOD, ADMIN = object(), object()


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    """/mute and /tempban sleep until the end of the timer."""
    monkeypatch.setattr(moderation_slash.asyncio, "sleep", AsyncMock())


def _http(cls=discord.DiscordServerError, status=503):
    return cls(MagicMock(status=status), "x")


def _row(uid="7", ban=0, mute=0):
    return {"user_id": uid, "ban": ban, "mute": mute,
            "endBan": END if ban else None, "endMute": END if mute else None}


# --- Durations ---

@pytest.mark.parametrize("text, expected", [
    ("1h30m", timedelta(hours=1, minutes=30)),
    ("1d 2h", timedelta(days=1, hours=2)),
    ("2days", timedelta(days=2)),
    ("1 week", timedelta(weeks=1)),
    ("90 Minutes", timedelta(minutes=90)),
])
def test_valid_durations(text, expected):
    assert moderation_slash.parse_duration(text)[0] == expected


@pytest.mark.parametrize("text", ["1.5h", "1mo", "1h30", "soon", "", "0m", "h", "-5m",
                                  "99999999999999w", "99999d"])
def test_ambiguous_durations_are_refused(text):
    assert moderation_slash.parse_duration(text) is None


# --- Timers ---

def test_indefinite_mute_ends_the_timed_mute(monkeypatch):
    cog, ctx, _ = _timer_cog(monkeypatch, _row(mute=1))
    asyncio.run(cog.mute.callback(cog, ctx, _member(), "a"))
    cog.database.delTimer.assert_called_once_with("7")


def test_mute_timer_is_kept_when_the_role_removal_fails(monkeypatch):
    """The hourly check must be able to try again."""
    cog, ctx, _ = _timer_cog(monkeypatch)
    member = _member()
    member.remove_roles.side_effect = _http()
    asyncio.run(cog.mute.callback(cog, ctx, member, "1h"))
    cog.database.delTimer.assert_not_called()


def test_tempban_timer_is_kept_when_the_unban_fails(monkeypatch):
    cog, ctx, _ = _timer_cog(monkeypatch)
    ctx.guild.fetch_member = AsyncMock(side_effect=_http(discord.NotFound, 404))
    ctx.guild.unban.side_effect = _http()
    asyncio.run(cog.tempban_user.callback(cog, ctx, _member(), "1d", "x"))
    cog.database.delTimer.assert_not_called()


def test_failed_tempban_leaves_no_timer_and_is_answered(monkeypatch):
    cog, ctx, sleep = _timer_cog(monkeypatch)
    ctx.guild.fetch_member = AsyncMock(side_effect=_http(discord.NotFound, 404))
    ctx.guild.ban.side_effect = _http(discord.Forbidden, 403)
    asyncio.run(cog.tempban_user.callback(cog, ctx, _member(), "1d", "x"))
    cog.database.delTimer.assert_called_once_with("7")
    sleep.assert_not_awaited()
    ctx.guild.get_channel.return_value.send.assert_not_awaited()  # no "issued" log
    assert "failed" in ctx.respond.await_args.args[0]


def test_failed_timed_mute_leaves_no_timer(monkeypatch):
    cog, ctx, sleep = _timer_cog(monkeypatch)
    member = _member()
    member.add_roles.side_effect = _http(discord.Forbidden, 403)
    asyncio.run(cog.mute.callback(cog, ctx, member, "1h"))
    cog.database.delTimer.assert_called_once_with("7")
    sleep.assert_not_awaited()


def test_manual_unban_ends_the_tempban_timer():
    """Else the old end would cancel a later permanent ban."""
    cog, *_ = _events_cog()
    cog.database.getTimers.return_value = [_row(ban=1, mute=1)]
    asyncio.run(cog.on_member_unban(MagicMock(), MagicMock(id=7)))
    cog.database.endTimerBan.assert_called_once_with("7")
    cog.database.delTimer.assert_not_called()


def test_ban_makes_a_tempban_permanent():
    cog, ctx = _target_env()
    cog.database.getTimers.return_value = [_row(ban=1)]
    asyncio.run(cog.ban_user.callback(cog, ctx, _target(), "spam"))
    ctx.guild.ban.assert_awaited_once()
    cog.database.delTimer.assert_called_once_with("7")


def test_a_date_out_of_range_does_not_stop_the_jac_prune():
    database = AsyncMock()
    database.getJac.return_value = [{"user_id": "1", "date": "Dec-31-9999 00:00:00"},
                                    {"user_id": "2", "date": "Jan-01-2026 00:00:00"}]
    asyncio.run(timers.check_jac_timers(database, datetime(2026, 12, 29)))
    database.delJac.assert_called_once_with("2")


def test_rejoin_gives_the_mute_role_back():
    cog, *_ = _events_cog()
    future = (datetime.now() + timedelta(days=30)).strftime(timers.TIME_FORMAT)
    cog.database.getTimers.return_value = [{**_row(mute=1), "endMute": future}]
    member = _member()
    asyncio.run(cog.add_new_member(member))
    member.add_roles.assert_awaited_once()


def test_join_without_a_mute_adds_no_role():
    cog, *_ = _events_cog()
    cog.database.getTimers.return_value = [_row(uid="8", mute=1), _row(ban=1)]
    member = _member()
    asyncio.run(cog.add_new_member(member))
    member.add_roles.assert_not_awaited()


# --- Targets of the moderation commands ---

def _target(uid=7, roles=()):
    member = _member(uid)
    member.roles = list(roles)
    member.timeout_for = AsyncMock()
    return member


def _target_env():
    cog = _mod_cog()
    cog.bot.user.id = 500
    ctx = _ctx()
    ctx.author.id = 1
    ctx.guild.owner_id = 2
    ctx.guild.get_role.side_effect = {moderation_slash.config.MOD_ID: MOD}.get
    ctx.guild.ban = AsyncMock()
    ctx.guild.kick = AsyncMock()
    ctx.guild.get_channel.return_value.send = AsyncMock()
    return cog, ctx


def _call(cog, ctx, command, member):
    args = {"mute": ("1h",), "ban_user": ("x",), "tempban_user": ("1h", "x"),
            "kick_user": ("x",), "timeout": (10, "x")}[command]
    ctx.guild.fetch_member = AsyncMock(return_value=member)
    asyncio.run(getattr(cog, command).callback(cog, ctx, member, *args))


def _nothing_done(cog, ctx, member):
    ctx.guild.ban.assert_not_awaited()
    ctx.guild.kick.assert_not_awaited()
    member.add_roles.assert_not_awaited()
    member.timeout_for.assert_not_awaited()
    cog.database.addTimerBan.assert_not_called()
    cog.database.addTimerMute.assert_not_called()
    ctx.respond.assert_awaited_once()


COMMANDS = ["mute", "ban_user", "tempban_user", "kick_user", "timeout"]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("uid", [1, 2, 500], ids=["self", "owner", "bot"])
def test_protected_users_are_refused(command, uid):
    cog, ctx = _target_env()
    member = _target(uid)
    _call(cog, ctx, command, member)
    _nothing_done(cog, ctx, member)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("role", ["MOD_ID", "ADMIN_ID"])
def test_staff_is_refused(command, role, monkeypatch):
    monkeypatch.setattr(moderation_slash.config, "MOD_ID", 11, raising=False)
    monkeypatch.setattr(moderation_slash.config, "ADMIN_ID", 12, raising=False)
    cog, ctx = _target_env()
    ctx.guild.get_role.side_effect = {11: MOD, 12: ADMIN}.get
    member = _target(roles=[MOD if role == "MOD_ID" else ADMIN])
    _call(cog, ctx, command, member)
    _nothing_done(cog, ctx, member)


def test_ban_works_on_a_user_who_left():
    cog, ctx = _target_env()
    user = MagicMock(spec=discord.User, id=7)
    asyncio.run(cog.ban_user.callback(cog, ctx, user, "x"))
    ctx.guild.ban.assert_awaited_once()


@pytest.mark.parametrize("command", ["mute", "kick_user", "timeout"])
def test_member_commands_refuse_a_user_who_left(command):
    cog, ctx = _target_env()
    user = MagicMock(spec=discord.User, id=7)
    args = {"mute": ("a",), "kick_user": ("x",), "timeout": (10, "x")}[command]
    asyncio.run(getattr(cog, command).callback(cog, ctx, user, *args))
    ctx.respond.assert_awaited_once()
    assert "not in the server" in ctx.respond.await_args.args[0]


# --- Limits ---

def _option(command, name):
    return next(o for o in command.options if o.name == name)


def test_option_limits():
    cls = moderation_slash.ModerationSlash
    messages = _option(cls.delete_messages, "messages")
    minutes = _option(cls.timeout, "minutes")
    assert (messages.min_value, messages.max_value) == (1, 100)
    assert (minutes.min_value, minutes.max_value) == (1, 28 * 24 * 60)


def test_delete_logs_the_real_count():
    cog, ctx = _target_env()
    ctx.channel.purge = AsyncMock(return_value=[1, 2, 3])
    asyncio.run(cog.delete_messages.callback(cog, ctx, 50))
    embed = ctx.guild.get_channel.return_value.send.await_args.kwargs["embed"]
    assert embed.description.startswith("3 messages")


def test_status_fits_in_one_embed():
    cog, ctx = _target_env()
    cog.database.getWarnUserByID.return_value = {"warnings": 90, "kicks": 0, "bans": 0}
    cog.database.getWarnReasons.return_value = [{"id": i, "reason": "r" * 100} for i in range(90)]
    member = _target(roles=[MagicMock(mention=f"<@&{10**17 + i}>") for i in range(90)])
    member.premium_since = None
    cog.bot.fetch_user = AsyncMock(return_value=member)
    ctx.guild.fetch_member = AsyncMock(return_value=member)
    asyncio.run(cog.status.callback(cog, ctx, member))
    embed = ctx.respond.await_args.kwargs["embed"]
    assert len(embed.description) <= 4096
    assert all(len(f.value) <= 1024 for f in embed.fields)
    assert len(embed) <= 6000


@pytest.mark.parametrize("name", ["me", "russian_roulette"])
def test_daily_commands_have_a_cooldown(name):
    assert getattr(users_slash.UsersSlash, name)._buckets.valid


# --- Database outages and long texts ---

@pytest.mark.parametrize("rule", [ar.INVITE_BANLIST, ar.SCAM])
def test_automod_acts_when_the_database_is_down(env, rule):  # noqa: F811
    env.cog.database.addKillCount.side_effect = RuntimeError("db down")
    env.fire(rule)
    acted = env.guild.ban if rule == ar.INVITE_BANLIST else env.member.timeout_for
    acted.assert_awaited_once()


def test_automod_warning_is_logged_when_the_database_is_down(env):  # noqa: F811
    env.cog.database.addWarning.side_effect = RuntimeError("db down")
    env.fire(ar.BLACKLIST)
    env.log_chan.send.assert_awaited_once()


def test_ban_is_logged_when_the_database_is_down():
    cog, channel, guild, _ = _events_cog()
    guild.fetch_ban = AsyncMock(return_value=MagicMock(reason="spam"))

    async def no_entries():
        for entry in ():
            yield entry

    guild.audit_logs = lambda **kwargs: no_entries()
    cog.database.addBan.side_effect = RuntimeError("db down")
    asyncio.run(cog.on_member_ban(guild, MagicMock(id=7)))
    channel.send.assert_awaited_once()


def test_connections_do_not_use_the_driver_pool(real_db_module):
    """The mariadb pool loses a connection at each outage and never gets it back."""
    db = real_db_module.Database(MagicMock())
    db.getTimers()
    kwargs = real_db_module.mariadb.connect.call_args.kwargs
    assert not [k for k in kwargs if k.startswith("pool")]
    assert kwargs["connect_timeout"] and kwargs["read_timeout"] and kwargs["write_timeout"]


def test_long_reasons_are_stored_and_deleted_with_the_same_text(real_db_module):
    db = real_db_module.Database(MagicMock())
    cursor = real_db_module.mariadb.connect.return_value.cursor.return_value
    cursor.rowcount = 1
    reason = "x" * 400
    db.addBan("7", "tag", reason)
    stored = cursor.execute.call_args_list[1].args[1][1]
    db.delBan("7", reason)
    deleted = cursor.execute.call_args_list[2].args[1][1]
    assert len(stored) == 150
    assert stored == deleted


@pytest.fixture
def database(real_db_module):
    db = real_db_module.Database(MagicMock())
    db._execute_query = MagicMock(return_value=1)
    return db


def test_add_jac_replaces_the_expired_row_of_the_user(database):
    database.addJac("5", "https://discord.gg/abc", END, guild_id="1")
    assert "ON DUPLICATE KEY UPDATE" in database._execute_query.call_args.args[0]


def test_add_jac_with_a_long_link_still_stores_the_ad(database):
    database._execute_query.side_effect = [FakeDbError("Data too long", errno=1406), 1]
    database.addJac("5", "https://discord.gg/" + "a" * 30, END, guild_id="1234")
    params = database._execute_query.call_args.kwargs["params"]
    assert params == ("5", "Not available", END, "1234")


# --- Join-A-Clan escalation ---

def test_fifth_violation_is_a_ban_too():
    cog, *_ = _events_cog()
    cog.database.getWarnUsers.return_value = [{"user_id": "7"}]
    cog.database.getWarnCount.return_value = 5
    message = MagicMock()
    message.author = _member()
    message.channel.send = AsyncMock()
    message.guild.ban = AsyncMock()
    asyncio.run(events.issue_warn(cog, message, "w"))
    message.guild.ban.assert_awaited_once()


# --- Found by the review of these fixes ---

def test_ban_is_confirmed_when_the_database_is_down():
    cog, ctx = _target_env()
    cog.database.getTimers.side_effect = RuntimeError("db down")
    asyncio.run(cog.ban_user.callback(cog, ctx, _target(), "spam"))
    ctx.guild.ban.assert_awaited_once()
    assert "was banned" in ctx.respond.await_args.kwargs["embed"].title


def test_indefinite_mute_is_confirmed_when_the_database_is_down():
    cog, ctx = _target_env()
    cog.database.getTimers.side_effect = RuntimeError("db down")
    asyncio.run(cog.mute.callback(cog, ctx, _target(), "a"))
    ctx.respond.assert_awaited_once()
    ctx.guild.get_channel.return_value.send.assert_awaited_once()


@pytest.mark.parametrize("command, row", [("mute", _row(mute=1)), ("tempban_user", _row(ban=1))])
def test_a_failed_command_restores_the_earlier_timer(command, row):
    cog, ctx = _target_env()
    cog.database.getTimers.return_value = [row]
    member = _target()
    member.add_roles.side_effect = _http(discord.Forbidden, 403)
    ctx.guild.ban.side_effect = _http(discord.Forbidden, 403)
    _call(cog, ctx, command, member)
    add = cog.database.addTimerMute if command == "mute" else cog.database.addTimerBan
    assert add.call_args.args == ("7", END)
    cog.database.delTimer.assert_not_called()


# --- Calls to py-cord: a MagicMock accepts arguments that the library removed ---

def _library_calls():
    """(file:line, method, keywords) of every call whose name is a method of a Discord object."""
    import ast
    from pathlib import Path
    root = Path(events.__file__).resolve().parents[1]
    files = ["franky.py", "support.py", "timers.py"] + [
        f"{name.replace('.', '/')}.py" for name in __import__("bot_setup").INIT_EXTENSIONS]
    for file in files:
        for node in ast.walk(ast.parse((root / file).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                yield f"{file}:{node.lineno}", node.func.attr, {k.arg for k in node.keywords if k.arg}


OWNERS = [discord.Guild, discord.Member, discord.TextChannel, discord.Message, discord.Bot,
          discord.ApplicationContext, discord.InteractionResponse, discord.Webhook, discord.Embed]


def test_keywords_exist_in_the_installed_library():
    import inspect
    wrong = []
    for where, method, keywords in _library_calls():
        accepted = [inspect.signature(getattr(o, method)).parameters for o in OWNERS if callable(getattr(o, method, None))]
        if keywords and accepted and not any(
                keywords <= set(p) or any(x.kind == x.VAR_KEYWORD for x in p.values()) for p in accepted):
            wrong.append((where, method, sorted(keywords)))
    assert not wrong


def test_unexpected_tempban_error_leaves_no_timer(monkeypatch):
    cog, ctx, _ = _timer_cog(monkeypatch)
    ctx.guild.fetch_member = AsyncMock(side_effect=_http(discord.NotFound, 404))
    ctx.guild.ban.side_effect = TypeError("library change")
    asyncio.run(cog.tempban_user.callback(cog, ctx, _member(), "1d", "x"))
    cog.database.delTimer.assert_called_once_with("7")
