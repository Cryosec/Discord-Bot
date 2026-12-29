# pylint: disable=F0401, W0702, W0703, W0105, W0613, W1201
# pyright: reportMissingImports=false, reportMissingModuleSource=false
import pytz
from datetime import datetime, timedelta
import re, asyncio
import discord
from discord.commands import slash_command, Option
from discord.ext import commands
import config
import cogs.database as db
import support
import timers


#Setup module logging
log = support.get_logger(__name__)

# Hide the commands from users without this permission. Server admins can
# change it in Server Settings > Integrations. The real check is has_any_role.
MOD_PERMISSIONS = discord.Permissions(manage_messages=True)

DURATION_UNITS = {
    "w": ("weeks", timedelta(weeks=1)),
    "d": ("days", timedelta(days=1)),
    "h": ("hours", timedelta(hours=1)),
    "m": ("minutes", timedelta(minutes=1)),
    "s": ("seconds", timedelta(seconds=1)),
}
_DURATION_PART = re.compile(
    r"\s*(\d{1,9})\s*(w|weeks?|d|days?|h|hours?|m|minutes?|s|seconds?)(?=[\s\d]|$)", re.IGNORECASE)
MAX_DURATION = timedelta(days=3650)

AUDIT_REASON_MAX = 512  # Discord refuses a longer audit log reason
TIMEOUT_MAX_MINUTES = 28 * 24 * 60  # Discord limit of a timeout


def parse_duration(duration: str):
    """Parse a duration like "1w2d3h4m5s" or "2 days". Returns (timedelta, text), None if invalid.

    The whole text must be valid: "1.5h" or "1h30" is refused, not guessed.
    """
    text = duration.strip()
    delta = timedelta(0)
    dur = []
    pos = 0
    while pos < len(text):
        part = _DURATION_PART.match(text, pos)
        if part is None:
            return None
        name, unit = DURATION_UNITS[part.group(2)[0].lower()]
        delta += unit * int(part.group(1))
        dur.append(f"{int(part.group(1))} {name}")
        pos = part.end()
        if delta > MAX_DURATION:
            return None
    if not delta:
        return None
    return delta, " ".join(dur)


class ModerationSlash(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.database = db.AsyncDatabase(self.bot)

    async def end_timer(self, user_id: str, kind: str, end: str = None) -> bool:
        """End the "mute" or "ban" timer of a user (see timers.end_timer)."""
        return await timers.end_timer(self.database, user_id, kind, end)

    async def drop_timer(self, user_id: str, kind: str):
        """End a timer that a permanent action replaced. The action is done: a DB error must not hide it."""
        try:
            await self.end_timer(user_id, kind)
        except Exception:
            log.exception("The old %s timer of %s may still run: check /timers", kind, user_id)

    async def undo_timer(self, user_id: str, kind: str, end: str, previous):
        """After a failed command: put the earlier timer back, or end the new one."""
        if previous is None:
            await self.end_timer(user_id, kind, end)
        elif kind == "mute":
            await self.database.addTimerMute(user_id, previous['endMute'])
        else:
            await self.database.addTimerBan(user_id, previous['endBan'])

    def refusal(self, ctx, member, action, needs_member=True):
        """Why `member` cannot be the target of a moderation command, None if it can.

        Discord checks the role of the bot, not the role of the mod who runs the
        command, so the staff is protected here. The Member option gives a User,
        without roles, when the target is not in the server.
        """
        if member.id == ctx.author.id:
            return f"You cannot {action} yourself."
        if member.id == self.bot.user.id:
            return f"I cannot {action} myself."
        if member.id == ctx.guild.owner_id:
            return f"You cannot {action} the owner of the server."
        roles = getattr(member, "roles", None)
        if roles is None:
            return f"This user is not in the server: I cannot {action} them." if needs_member else None
        if ctx.guild.get_role(config.MOD_ID) in roles or ctx.guild.get_role(config.ADMIN_ID) in roles:
            return f"You cannot {action} a moderator or an administrator through me."
        return None

    # /mute Command
    @slash_command(guild_ids=[config.GUILD], name="mute", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def mute(
        self,
        ctx,
        member: Option(discord.Member, "Member to mute", required=True, default=None),
        duration: Option(str, "Duration of mute", required=False, default="a"),
    ):
        """Mute a selected member for an amount of time."""
        channel = ctx.guild.get_channel(config.LOG_CHAN)
        role = ctx.guild.get_role(config.MUTE_ID)

        refused = self.refusal(ctx, member, "mute")
        if refused:
            await ctx.respond(refused, ephemeral=True)
            return

        # "a" (the default) is an indefinite mute. "2days" is a duration.
        if duration.strip().lower() == "a":

            await ctx.defer()
            await member.add_roles(role)
            # The end of an earlier timed mute must not end this one
            await self.drop_timer(str(member.id), "mute")
            log.info("Muting %s indefinitely", member)
            await ctx.respond(
                embed=discord.Embed(
                    title=f"User {member} has been muted indefinitely",
                    colour=config.YELLOW,
                )
            )

            embed = discord.Embed(
               title="Muting issued!",
               description="No duration specified. Muting indefinitely.",
               colour=config.YELLOW,
            )
            embed.add_field(name="User:", value=f"{member.mention}")
            embed.add_field(name="Issued by:", value=f"{ctx.author.mention}")
            embed.add_field(name="End:", value="Indefinitely")
            embed.set_footer(text=config.FOOTER)

            # Log timeout in log channel
            await channel.send(content=None, embed=embed)

        else:
            tz_TX = pytz.timezone("US/Central")
            parsed = parse_duration(duration)

            if parsed is None:
                await ctx.respond("**ERROR**: `duration` format is incorrect.")
                return

            delta, dur = parsed
            end_string = (datetime.now(tz_TX) + delta).strftime("%b-%d-%Y %H:%M:%S")

            await ctx.defer()
            previous = await timers.find_timer(self.database, str(member.id), "mute")
            await self.database.addTimerMute(str(member.id), end_string)

            try:
                await member.add_roles(role)
            except discord.HTTPException as err:
                log.error("Unable to mute %s: %s", member, err)
                await self.undo_timer(str(member.id), "mute", end_string, previous)
                await ctx.respond(f"The mute failed: {err}")
                return

            log.info("Timer started - User %s has been muted for %s" % (member, dur))

            await ctx.respond(
                embed=discord.Embed(
                    title=f"User {member} has been muted for {dur}",
                    colour=config.YELLOW,
                )
            )

            embed = discord.Embed(
                title="Muting issued!",
                description=f"A duration of `{dur}` was specified.",
                colour=config.YELLOW,
            )
            embed.add_field(name="User:", value=f"{member.mention}")
            embed.add_field(name="Issued by:", value=f"{ctx.author.mention}")
            embed.add_field(name="End:", value=end_string)
            embed.set_footer(text=config.FOOTER)

            await channel.send(content=None, embed=embed)

            await asyncio.sleep(int(delta.total_seconds()))
            # A newer /mute, an /unmute or check_timers can have ended this timer
            if not await timers.find_timer(self.database, str(member.id), "mute", end_string):
                return
            try:
                await member.remove_roles(role)
            except discord.HTTPException as err:
                # The timer stays: check_timers tries again
                log.error("Unable to unmute %s: %s", member, err)
                return
            await self.end_timer(str(member.id), "mute", end_string)
            log.info("Timer ended - User %s has been unmuted", member)

            embed = discord.Embed(
                title="Timed mute complete",
                description=f"User {member.mention} has been unmuted automatically.",
                colour=config.YELLOW,
            )
            embed.set_footer(text=config.FOOTER)

            await channel.send(content=None, embed=embed)

    # /unmute Command
    @slash_command(guild_ids=[config.GUILD], name="unmute", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def unmute(
        self,
        ctx,
        member: Option(discord.Member, "Member to unmute", required=True, default=None),
    ):
        """Unmute selected member."""
        if member is not None:
            role = ctx.guild.get_role(config.MUTE_ID)
            if getattr(member, "roles", None) is not None:  # a User: not in the server
                await member.remove_roles(role)
            log.info("User %s was unmuted", member)

            await self.end_timer(str(member.id), "mute")

            await ctx.respond(
                embed=discord.Embed(
                    title=f"User {member} was unmuted.", colour=config.GREEN
                )
            )

    # /ban Command
    @slash_command(guild_ids=[config.GUILD], name="ban", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def ban_user(
        self,
        ctx,
        member: Option(discord.Member, "Member to ban", required=True),
        reason: Option(str, "Reason for ban", required=False, default=None),
    ):
        """Ban selected member from the server and delete all messages."""
        if member is None:
            await ctx.respond(
                "No member found with ID, might not be in the server anymore."
            )
            return

        # A user who left the server can be banned too
        refused = self.refusal(ctx, member, "ban", needs_member=False)
        if refused:
            await ctx.respond(refused, ephemeral=True)
        else:

            # Record ban and log embed: done in events.py inside on_member_ban.
            # The audit reason names the mod, as the audit author is the bot.
            by = f" (by {ctx.author})"
            audit_reason = support.clip(reason or 'No reason given', AUDIT_REASON_MAX - len(by)) + by
            await ctx.defer()
            await ctx.guild.ban(member, reason=audit_reason)
            # A running tempban becomes permanent
            await self.drop_timer(str(member.id), "ban")
            log.info("User %s was banned", member)
            await ctx.respond(
                embed=discord.Embed(
                    title=f"User {member} was banned from the Server.",
                    colour=config.RED,
                )
            )

    # /tempban Command
    @slash_command(guild_ids=[config.GUILD], name="tempban", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def tempban_user(
        self,
        ctx,
        member: Option(discord.User, "Member to ban", required=True),
        duration: Option(str, "Duration of ban", required=True, default=None),
        reason=Option(str, "Reason for ban", required=False, default="Unspecified"),
    ):
        """Temporarily ban selected member from the server without deleting messages."""
        channel = ctx.guild.get_channel(config.LOG_CHAN)
        # No member cache without GUILD_MEMBERS: ask the API. A user that is
        # not in the server has no roles to check.
        try:
            mem = await ctx.guild.fetch_member(member.id)
        except discord.NotFound:
            mem = None

        refused = self.refusal(ctx, mem or member, "ban", needs_member=False)
        if refused:
            await ctx.respond(refused, ephemeral = True)
        else:
            if duration is None:
                await ctx.respond("**ERROR**: Command format is incorrect.", ephemeral = True)
                return
            else:
                tz_TX = pytz.timezone("US/Central")
                parsed = parse_duration(duration)

                if parsed is None:
                    await ctx.respond("**ERROR**: `duration` format is incorrect.", ephemeral = True)
                    return

                delta, dur = parsed
                end_string = (datetime.now(tz_TX) + delta).strftime("%b-%d-%Y %H:%M:%S")

                await ctx.defer()
                previous = await timers.find_timer(self.database, str(member.id), "ban")
                await self.database.addTimerBan(str(member.id), end_string)

                embed = discord.Embed(
                    title="Temp Ban issued!",
                    description=f"A duration of `{dur}` was specified.",
                    colour=config.YELLOW,
                )
                embed.add_field(name="User:", value=f"{member.mention}")
                embed.add_field(name="Issued by:", value=f"{ctx.author.mention}")
                embed.add_field(name="End:", value=end_string)
                embed.set_footer(text=config.FOOTER)

                # Users with closed DMs must be banned all the same
                try:
                    await member.send(
                        f"You have ben temporarily banned from Drewski's Operators server. The ban lasts {dur}."
                    )
                except discord.HTTPException as err:
                    log.info("Unable to send the tempban notice to %s: %s", member.id, err)

                try:
                    await ctx.guild.ban(member, reason=support.clip(reason, AUDIT_REASON_MAX), delete_message_days=0)
                except discord.HTTPException as err:
                    log.error("Unable to tempban %s: %s", member, err)
                    await self.undo_timer(str(member.id), "ban", end_string, previous)
                    await ctx.respond(f"The ban failed: {err}")
                    return

                await channel.send(content=None, embed=embed)

                log.info(
                    "Timer started - User %s has been temporarily banned for %s" % (member, dur)
                )

                await ctx.respond(
                    embed=discord.Embed(
                        title=f"User {member} has ben temporarily banned for {dur}",
                        colour=config.RED,
                    )
                )

                await asyncio.sleep(int(delta.total_seconds()))
                # A newer /tempban or check_timers can have ended this timer
                if not await timers.find_timer(self.database, str(member.id), "ban", end_string):
                    return
                try:
                    await ctx.guild.unban(member, reason="Temp ban concluded")
                except discord.NotFound:
                    log.info("User %s is not banned any more", member)
                except discord.HTTPException as err:
                    # The timer stays: check_timers tries again
                    log.error("Unable to unban %s: %s", member, err)
                    return
                await self.end_timer(str(member.id), "ban", end_string)

                embed = discord.Embed(
                    title="Timed ban complete",
                    description=f"User {member.mention} has been unbanned automatically.",
                    colour=config.YELLOW,
                )
                embed.set_footer(text=config.FOOTER)

                await channel.send(content=None, embed=embed)

                log.info("Timer ended - User %s has been unbanned.", member)


    # /kick Command
    @slash_command(guild_ids=[config.GUILD], name="kick", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def kick_user(
        self,
        ctx,
        member: Option(discord.Member, "Member to kick", required=True),
        reason=Option(str, "Reason for kick", required=False, default="Unspecified"),
    ):
        """Kick selected member from the server."""
        refused = self.refusal(ctx, member, "kick")
        if refused:
            await ctx.respond(refused, ephemeral = True)
        else:

            # Record kick
            # done in events.py at on_member_remove

            await ctx.guild.kick(member, reason=support.clip(reason, AUDIT_REASON_MAX))

            log.info("User %s has been kicked.", member)

            await ctx.respond(
                embed=discord.Embed(
                    title=f"User {member} was kicked from the server", colour=config.RED
                )
            )

            # channel = ctx.guild.get_channel(config.LOG_CHAN)
            # await channel.send(content=None, embed=embed)

    # /status Command
    @slash_command(guild_ids=[config.GUILD], name="status", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def status(
        self, ctx, user: Option(discord.User, "User to lookup", required=True)
    ):
        """Show the status summary of the selected user."""
        if user is not None:

            await ctx.defer()
            user = await self.bot.fetch_user(user.id)
            # No member cache without GUILD_MEMBERS: ask the API.
            try:
                member = await ctx.guild.fetch_member(user.id)
            except discord.NotFound:
                member = None

            if member is not None:

                # Is nitro boosting
                if member.premium_since is not None:
                    boosting = member.premium_since.strftime("%b-%d-%Y")
                else:
                    boosting = "Not boosting"

                # Roles
                roles = member.roles
                role_mentions = [role.mention for role in roles]
                role_list = ", ".join(role_mentions)

                warn_reasons = await self.database.getWarnReasons(str(member.id))
                warn_user = await self.database.getWarnUserByID(str(member.id))

                if warn_user:
                    embed = discord.Embed(
                        title=f"Status of user {member}",
                        # 6000 characters is the limit of the whole embed
                        description=support.clip("\n".join(
                            "{}: {}".format(i, k['reason'])
                            for i, k in enumerate(warn_reasons)
                        ), 4000),
                        colour=config.GREEN,
                    )
                    embed.add_field(name="Warnings:", value=warn_user['warnings'])
                    embed.add_field(name="Kicks:", value=warn_user['kicks'])
                    embed.add_field(name="Bans:", value=warn_user['bans'])
                    embed.add_field(
                        name="Joined:",
                        value=member.joined_at.strftime("%b-%d-%Y %H:%M:%S"),
                    )
                    embed.add_field(
                        name="Created:",
                        value=member.created_at.strftime("%b-%d-%Y %H:%M:%S"),
                    )
                    embed.add_field(name="Boosting since", value=boosting, inline=False)
                    embed.add_field(name="Roles", value=support.clip(role_list, 1024), inline=False)
                    embed.set_footer(text=config.FOOTER)
                else:
                    embed = discord.Embed(
                        title=f"Status of user {member}",
                        description="No warnings issued.",
                        colour=config.GREEN,
                    )
                    embed.add_field(name="Warnings:", value="0")
                    embed.add_field(name="Kicks:", value="0")
                    embed.add_field(name="Bans:", value="0")
                    embed.add_field(
                        name="Joined:",
                        value=member.joined_at.strftime("%b-%d-%Y %H:%M:%S"),
                    )
                    embed.add_field(
                        name="Created:",
                        value=member.created_at.strftime("%b-%d-%Y %H:%M:%S"),
                    )
                    embed.add_field(name="Boosting since", value=boosting, inline=False)
                    embed.add_field(name="Roles", value=support.clip(role_list, 1024), inline=False)

                    embed.set_footer(text=config.FOOTER)

                await ctx.respond(content=None, embed=embed)

            else:
                warn_reasons = await self.database.getWarnReasons(str(user.id))
                warn_user = await self.database.getWarnUserByID(str(user.id))
                if warn_user:
                    embed = discord.Embed(
                        title=f"Status of user {user}",
                        description=support.clip("**User is no longer in the server**\n"
                        + "\n".join(
                            "{}: {}".format(i, k['reason'])
                            for i, k in enumerate(warn_reasons)
                        ), 4000),
                        colour=config.GREEN,
                    )
                    embed.add_field(name="Warnings:", value=warn_user['warnings'])
                    embed.add_field(name="Kicks:", value=warn_user['kicks'])
                    embed.add_field(name="Bans:", value=warn_user['bans'])
                    embed.add_field(name="Joined:", value="N/A")
                    embed.set_footer(text=config.FOOTER)

                    await ctx.respond(content=None, embed=embed)
                else:
                    embed = discord.Embed(
                        title=f"Status of user {user}",
                        description="**User is not part of the server.**",
                        colour=config.GREEN,
                    )
                    embed.add_field(name="Warnings:", value="0")
                    embed.add_field(name="Kicks:", value="0")
                    embed.add_field(name="Bans:", value="0")
                    embed.add_field(name="Joined:", value="N/A")
                    embed.set_footer(text=config.FOOTER)

                    await ctx.respond(content=None, embed=embed)

        else:
            await ctx.respond("Something went wrong")

    # /warn Command
    @slash_command(guild_ids=[config.GUILD], name="warn", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def warn(
        self,
        ctx,
        member: Option(discord.Member, "Member to warn", required=True),
        reason=Option(str, "Reason of warn", required=False, default="Unspecified"),
    ):
        """Warn the selected user."""
        print(f"INFO: Warning {member}...")
        try:
            await self.database.addWarning(str(member.id), str(member.name), reason)
            warn_users = await self.database.getWarnUserByID(str(member.id))
            channel = ctx.guild.get_channel(config.LOG_CHAN)
            embed = discord.Embed(
                title="Warning issued!",
                description=f"Reason: {reason}",
                colour=config.YELLOW,
            )
            embed.add_field(name="User:", value=f"{member}")
            embed.add_field(name="Issued by:", value=f"{ctx.author}")
            embed.add_field(name="Total Warnings:", value=warn_users['warnings'])
            embed.set_footer(text=config.FOOTER)

            await channel.send(content=None, embed=embed)
            await ctx.respond(embed=discord.Embed(title=f"{member} has been warned"))
            print("INFO: Done.")
        except Exception:
            log.exception("Warn command failed for %s", member)
            await ctx.respond("The warning failed, see the bot logs.", ephemeral=True)

    # /unwarn command
    @slash_command(guild_ids=[config.GUILD], name="unwarn", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def unwarn(
        self,
        ctx,
        member: Option(
            discord.Member, "Member for which to remove the last warning", required=True
        ),
    ):
        """Remove the last warn from a user's warnings list.

        warn_reasons has no column for the kind of infraction: the newest reason
        of the user is removed, and the warnings counter goes down by one.
        """
        if member is not None:

            warn_user = await self.database.getWarnUserByID(str(member.id))
            if not warn_user or not warn_user['warnings']:
                await ctx.respond(
                    embed=discord.Embed(title=f"{member} has no warnings to remove."),
                    ephemeral=True
                )
                return

            await self.database.delWarning(str(member.id))

            # Reply to command
            await ctx.respond(
                embed=discord.Embed(title=f"{member} last warning has been removed."),
                ephemeral=True
            )

            # Log the event in the log channel
            log_channel = ctx.guild.get_channel(config.LOG_CHAN)
            await log_channel.send(
                embed=discord.Embed(
                    title=f"Last warning removed from user {member}",
                    colour=config.GREEN,
                )
            )

            # This goes in the container logs
            log.info("Last warning for user %s removed.", member)
        else:
            await ctx.respond(
                embed=discord.Embed(
                    title="User is not part of the server", colour=config.YELLOW
                )
            )
    # /unjac command
    @slash_command(guild_ids=[config.GUILD], name="unjac", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def unjac(
        self,
        ctx,
        member: Option(discord.Member, "Member for which to remove the last JAC entry"),
    ):
        """Remove the JAC entry for the selected user."""
        if member is not None:
            await self.database.delJac(str(member.id))
            await ctx.respond(
                embed=discord.Embed(
                    title=f"JAC entry removed for user {member}", colour=config.GREEN
                )
            )
        else:
            await ctx.respond(
                embed=discord.Embed(
                    title="User is not part of the server", colour=config.YELLOW
                )
            )

    # /timers Command
    @slash_command(guild_ids=[config.GUILD], name="timers", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def show_timers(self, ctx, group: str = None):
        """Show a list of currently active timers."""
        if group is None:
            t = await self.database.getTimers()

            timers = []
            for elem in t:

                # A mention needs no API call
                mention = f"<@{elem['user_id']}>"
                ban = str(elem['ban'])
                mute = str(elem['mute'])
                endBan = str(elem['endBan'])
                endMute = str(elem['endMute'])


                timers.append(
                    mention
                    + "```\nBan: "
                    + ban
                    + "\nMute: "
                    + mute
                    + "\nendBan: "
                    + endBan
                    + "\nendMute: "
                    + endMute
                    + "```"
                )

            if not timers:
                await ctx.respond(
                    embed=discord.Embed(
                        title="There are no timers left.", colour=config.YELLOW
                    )
                )
            else:

                # The description of an embed holds at most 4096 characters
                lines = ["{}: {}".format(*k) for k in enumerate(timers)]
                description = ""
                for i, line in enumerate(lines):
                    if len(description) + len(line) + 30 > 4096:
                        description += f"...and {len(lines) - i} more"
                        break
                    description += line + "\n"

                embed = discord.Embed(
                    title="Timers",
                    description=description.rstrip("\n"),
                    colour=config.GREEN,
                )
                embed.set_footer(text=config.FOOTER)

                await ctx.respond(embed=embed)

    # /delete Command
    @slash_command(guild_ids=[config.GUILD], name="delete", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def delete_messages(
        self, ctx, messages: Option(int, "Number of messages to delete", required=True, min_value=1, max_value=100)
    ):
        """Deleted the specified amount of messages from the current channel."""
        await ctx.respond("Deleting", ephemeral=True)
        deleted = await ctx.channel.purge(limit=messages)

        channel = ctx.guild.get_channel(config.LOG_CHAN)

        embed = discord.Embed(
            title="Bulk Message Deletion",
            description=f"{len(deleted)} messages were deleted \
                                from {ctx.channel.name} by {ctx.author.name}#{ctx.author.discriminator}",
            colour=config.ORANGE,
        )
        embed.set_footer(text=config.FOOTER)

        await channel.send(content=None, embed=embed)

    # /slow Command
    @slash_command(guild_ids=[config.GUILD], name="slow", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def slowmode(
        self,
        ctx,
        channel: Option(
            discord.TextChannel, "Channel in which to set the slowmode", required=True
        ),
        seconds: Option(
            int,
            "Number of seconds for the slowmode. 0 to remove",
            required=True,
            default=0,
        ),
    ):
        """Specify a slowmode for the selected channel."""
        try:
            await channel.edit(slowmode_delay=seconds)

            if seconds == 0:
                await ctx.respond(
                    embed=discord.Embed(
                        title=f"Slowmode disabled for {channel}", colour=config.GREEN
                    )
                )
            else:
                await ctx.respond(
                    embed=discord.Embed(
                        title=f"Slowmode for {channel} set to {seconds} seconds",
                        colour=config.YELLOW,
                    )
                )
        except:
            print(f"Error setting slowmode for channel {channel}")

    # /timeout command
    @slash_command(guild_ids=[config.GUILD], name="timeout", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def timeout(
        self,
        ctx,
        member: Option(discord.Member, "Member to timeout", required=True),
        minutes: Option(
            int, "Duration in minutes for the timeout", required=True, default=10,
            min_value=1, max_value=TIMEOUT_MAX_MINUTES
        ),
        reason: Option(str, "Reason for the timeout", required=False, default=None),
    ):
        """Set a timeout for a given user."""
        refused = self.refusal(ctx, member, "time out")
        if refused:
            await ctx.respond(refused, ephemeral=True)
            return
        duration = timedelta(minutes=minutes)
        await member.timeout_for(duration, reason=reason)
        await ctx.respond(f"Member {member} timed out for {minutes} minutes.")

    # /kc
    @slash_command(guild_ids=[config.GUILD], name="kc", default_member_permissions=MOD_PERMISSIONS)
    @commands.has_any_role(config.MOD_ID, config.ADMIN_ID)
    async def killcount(
        self,
        ctx,
        member: Option(discord.Member, "Counter for Member, defaults to all", required=False)
    ):
        """Get total kill count or specific count for a member"""
        if not member:
            counter = await self.database.getKillCount("*")
            await ctx.respond(f"Total kill counter is {counter}.")
        else:
            counter = await self.database.getKillCount(str(member.id))
            await ctx.respond(f"Kill count for member {member} is {counter}.")



def setup(bot):
    bot.add_cog(ModerationSlash(bot))
