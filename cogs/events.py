# pylint: disable=F0401, W0702, W0703, W0105, W0613
# pyright: reportMissingImports=false, reportMissingModuleSource=false
from datetime import datetime
import pytz
import discord
from discord.ext import commands
import config
import support
import timers
import cogs.database as db


#Setup module logging
log = support.get_logger(__name__)

tz_TX = pytz.timezone("US/Central")
TIME_FORMAT = "%b-%d-%Y %H:%M:%S"
NO_BAN_REASON = "Ban: No reason Specified"  # what addBan stores without a reason

# Stored in jac.link: without MESSAGE_CONTENT the bot cannot read the invite
JAC_NO_LINK = "Not available"


#def log(message):
#   """Log to console a message with added timestamp."""
#    now = datetime.now(timezone.utc)
#    print(f"{now} UTC - " + message)


UNBAN_ID = "lf:unban"
UNTIMEOUT_ID = "lf:untimeout"


class UnbanView(discord.ui.View):
    """Persistent Unban button of the ban log embed. State: "User ID" and "Reason" fields."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Unban", custom_id=UNBAN_ID, style=discord.ButtonStyle.red)
    async def unban(self, button, interaction):
        await support.press(self.cog, interaction, self.act(interaction), log)

    def act(self, interaction):
        """Unban if the ban of the embed is still the current one."""
        cog = self.cog

        async def run(message):
            fields = support.embed_fields(message.embeds[0])
            user = discord.Object(id=int(fields["User ID"]))
            reason = fields["Reason"]
            guild = interaction.guild
            try:
                entry = await guild.fetch_ban(user)
            except discord.NotFound as err:
                raise support.Refused("The user is not banned any more: nothing done.") from err
            if (entry.reason or NO_BAN_REASON) != reason:
                raise support.Refused("A newer ban replaced this one: nothing done.")
            try:
                await guild.unban(user)
            except discord.NotFound as err:
                raise support.Refused("The user is not banned any more: nothing done.") from err

            embed = discord.Embed(
                title="User ban - canceled",
                description=f"User <@{user.id}> was unbanned by {interaction.user}",
                colour=config.GREEN,
            )
            embed.set_author(name=cog.bot.user.name, icon_url=cog.bot.user.display_avatar.url)
            embed.add_field(name="Ban reason", value=reason, inline=False)
            embed.add_field(name="Timestamp", value=datetime.now(tz_TX).strftime(TIME_FORMAT))
            embed.add_field(name="User ID", value=str(user.id))
            # delBan gets exactly the text addBan stored (the embed's Reason)
            return support.Closing(
                embed, "Unbanned.", lambda: cog.database.delBan(str(user.id), reason))

        return run


class UntimeoutView(discord.ui.View):
    """Persistent Undo button of the timeout log embed. State: "User ID", "Timeout until"."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Undo", custom_id=UNTIMEOUT_ID, style=discord.ButtonStyle.red)
    async def untimeout(self, button, interaction):
        await support.press(self.cog, interaction, self.act(interaction), log)

    def act(self, interaction):
        """Remove the timeout if it is still the one of the embed."""
        cog = self.cog

        async def run(message):
            fields = support.embed_fields(message.embeds[0])
            user_id = int(fields["User ID"])
            member = await support.timeout_member(
                interaction.guild, user_id, fields.get("Timeout until"))
            await member.remove_timeout(reason="Timeout removed")

            embed = discord.Embed(
                title="User timeout - removed",
                description=f"Timeout of <@{user_id}> was removed by {interaction.user}",
                colour=config.GREEN,
            )
            embed.set_author(name=cog.bot.user.name, icon_url=cog.bot.user.display_avatar.url)
            embed.add_field(name="Timestamp", value=datetime.now(tz_TX).strftime(TIME_FORMAT))
            embed.add_field(name="User ID", value=str(user_id))
            return support.Closing(embed, "Timeout removed.")

        return run


class Events(commands.Cog):

    database = None

    def __init__(self, bot):
        """Initialize Events cog."""
        self.bot = bot
        self.database = db.AsyncDatabase(self.bot)
        self.review_locks = {}  # log message ID -> asyncio.Lock, see support.press
        # Loaded or reloaded (cogwatch) while the bot runs: on_ready does not fire again
        if bot.is_ready():
            self.register_views()

    def register_views(self):
        """Register the persistent buttons: they work after a restart or a reload."""
        self.bot.add_view(UnbanView(self))
        self.bot.add_view(UntimeoutView(self))

    @commands.Cog.listener()
    async def on_ready(self):
        """Register the persistent buttons after a restart."""
        self.register_views()


    # Member join. Without the GUILD_MEMBERS intent there is no on_member_join:
    # on_message calls this for the system join message (author = new member).
    async def add_new_member(self, member):
        """Add new members to the database for monitoring."""
        try:
            await self.database.addNewUser(str(member.id))
            log.info("New user %s added to monitoring list.", member)
        except Exception as e:
            log.error("Error adding new user %s to DB: %s", member, e)

        # Discord removes the roles of a user who leaves: a timed mute goes on
        try:
            row = await timers.find_timer(self.database, str(member.id), "mute")
            now = datetime.now(tz_TX).replace(tzinfo=None)
            if row and datetime.strptime(row['endMute'], TIME_FORMAT) > now:
                await member.add_roles(member.guild.get_role(config.MUTE_ID), reason="Muted before leaving")
                log.info("User %s rejoined during a timed mute: role added again", member)
        except Exception:
            log.exception("Mute check of new member %s failed", member)

    @commands.Cog.listener()
    async def on_member_unban(self, guild, user):
        """End the tempban timer: else its old end would cancel a later ban."""
        await timers.end_timer(self.database, str(user.id), "ban")


    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        """Manage logging of member ban.

        Keyword arguments:
        self    -- self reference of the bot
        guild   -- Discord Guild ID
        user    -- Banned user ID
        """

        now = datetime.now(tz_TX)
        dt = now.strftime(TIME_FORMAT)

        ban_entry = await guild.fetch_ban(user)

        # Add ban log to DB. The Unban button needs the same reason text for delBan:
        # it is stored in the embed.
        reason = ban_entry.reason or NO_BAN_REASON
        try:
            await self.database.addBan(str(user.id), str(user), reason)
        except Exception:
            # The log embed and its Unban button must appear all the same
            log.exception("Ban of %s not stored", user.id)

        author = None

        # Read audit logs: the newest ban entry can be about another user
        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
            if entry.target.id == user.id:
                author = entry.user
                break

        # Create embed to log the banning
        embed = discord.Embed(
            title="User Ban",
            description=f"User {user.name}#{user.discriminator} was banned from the Server by {author}.",
            colour=config.RED,
        )
        embed.set_author(name=self.bot.user.name, icon_url=self.bot.user.display_avatar.url)
        embed.add_field(name="Reason", value=reason, inline=False)
        embed.add_field(name="Timestamp", value=dt)
        embed.add_field(name="User ID", value=str(user.id))

        channel = guild.get_channel(config.LOG_CHAN)

        # The persistent Unban button (UnbanView) does the follow-up
        await channel.send(embed=embed, view=UnbanView(self))

    async def _get_user(self, user_id):
        """Get a user from the cache, or from the API if not cached."""
        if user_id is None:
            return None
        return self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)

    # Without the GUILD_MEMBERS intent there is no on_member_remove or
    # on_member_update. The audit log (GUILD_MODERATION intent) tells us about
    # kicks and timeouts. The raw event fires also if the user is not cached.
    @commands.Cog.listener()
    async def on_raw_audit_log_entry(self, payload):
        """Log kicks and timeouts from the audit log.

        Keyword arguments:
        self    -- self reference of the bot
        payload -- RawAuditLogEntryEvent
        """
        if payload.action_type == discord.AuditLogAction.kick:
            await self.log_kick(payload)
        elif payload.action_type == discord.AuditLogAction.member_update:
            change = support.timeout_change(payload.changes)
            if change == "added":
                await self.log_timeout(payload)
            elif change == "removed":
                await self.log_timeout_removed(payload)
        elif payload.action_type == discord.AuditLogAction.auto_moderation_user_communication_disabled:
            # AutoMod TIMEOUT action: not a member_update entry
            rule = (payload.extra or {}).get("auto_moderation_rule_name", "unknown")
            await self.log_timeout(payload, author="AutoMod", reason=f"AutoMod rule: {rule}")

    async def log_kick(self, payload):
        """Manage logging of member kick."""
        now = datetime.now(tz_TX)
        dt = now.strftime(TIME_FORMAT)

        guild = self.bot.get_guild(payload.guild_id)
        member = await self._get_user(payload.target_id)
        author = await self._get_user(payload.user_id)
        reason = payload.reason or "Kick: No reason specified"

        embed = discord.Embed(
            title="User Kick",
            description=f"User {member.name}#{member.discriminator} was kicked from the server by {author}.",
            colour=config.RED,
        )
        embed.set_author(
            name=self.bot.user.name, icon_url=self.bot.user.display_avatar.url
        )
        embed.add_field(name="Reason", value=reason)
        embed.add_field(name="Timestamp", value=dt)

        channel = guild.get_channel(config.LOG_CHAN)

        await channel.send(content=None, embed=embed)

        await self.database.addKick(str(member.id), str(member.name), reason)

    async def log_timeout(self, payload, author=None, reason=None):
        """Log a timeout, with a button to undo it."""
        # The bot's own review timeouts have a review embed already.
        # /timeout, /rr and AutoMod's TIMEOUT action have the bot as author too:
        # only the review reasons are skipped.
        if (payload.user_id == self.bot.user.id
                and support.is_review_timeout(payload.reason)):
            return
        guild = self.bot.get_guild(payload.guild_id)
        user = await self._get_user(payload.target_id)
        if author is None:
            author = await self._get_user(payload.user_id)

        # The persistent Undo button (UntimeoutView) does the follow-up. The end of
        # the timeout is in the embed: the button must not undo a newer timeout.
        until = None
        for change in getattr(payload, "changes", None) or []:
            if change.get("key") == "communication_disabled_until":
                until = change.get("new_value")

        channel = guild.get_channel(config.LOG_CHAN)
        await channel.send(
            embed=support.timeout_embed(
                self.bot, user, author, reason or payload.reason, until=until
            ),
            view=UntimeoutView(self),
        )

    async def log_timeout_removed(self, payload):
        """Log the removal of a timeout."""
        now = datetime.now(tz_TX)
        dt = now.strftime(TIME_FORMAT)
        guild = self.bot.get_guild(payload.guild_id)
        user = await self._get_user(payload.target_id)

        embed = discord.Embed(
            title="User timeout removed",
            description = f"User {user.name}#{user.discriminator} timeout has been removed.",
            colour = config.YELLOW,
        )
        embed.set_author(
            name = self.bot.user.name, icon_url = self.bot.user.display_avatar.url
        )
        embed.add_field(name="Timestamp", value = dt)

        channel = guild.get_channel(config.LOG_CHAN)
        await channel.send(embed=embed)


    @commands.Cog.listener()
    async def on_message(self, message):
        """Perform various checks on each message posted in the Guild.

        Keyword arguments:
        self    -- self reference of the bot
        message -- message to scan
        """
        # Ignore the bot messages
        if message.author == self.bot.user:
            return

        # System join message: track the new member, no filters to run
        if support.is_member_join(message):
            await self.add_new_member(message.author)
            return

        # Ignore DMs
        if isinstance(message.channel, discord.channel.DMChannel):
            await message.reply(
                "This bot doesn't manage direct messages because the author is a lazy fuck."
            )
            return

        # The honeypot cog manages its channel alone. The other filters must not
        # act on a message that is already deleted, or on a banned author.
        if message.channel.id == getattr(config, "HONEYPOT_CHAN", 0):
            return

        # Content filters (invites, scam, spam, blacklist) are Discord AutoMod
        # rules now: see automod_rules.py and cogs/automod.py.

        # Check for Join-A-Clan stuff
        await check_jac(self, message)


def setup(bot):
    """Add cog to the bot."""
    bot.add_cog(Events(bot))

async def check_jac(self, message):
    """Check posts inside the Join-A-Clan channel to find duplicates within the time limit.

    Keyword arguments:
    self    -- self reference of the bot
    message -- message to check

    If a message in the config.CLAN_CHAN channel is sent from the same user within the
    span of 14 days, intercept the message and warn the user for violating the rules of
    the channel. Without the MESSAGE_CONTENT intent the invite link is not readable, so
    the check is per author only.
    """
    if int(message.channel.id) == config.CLAN_CHAN:
        # A webhook author is a User without roles
        if message.webhook_id is not None:
            return

        role = message.guild.get_role(config.MOD_ID)
        botrole = message.guild.get_role(config.BOT_ID)

        # Don't do anything if moderator sent message
        if role in message.author.roles:
            return
        # Don't do anything if bot (self) is talking
        if botrole in message.author.roles:
            return
        # Save entries in JAC db, check if existence

        if await self.database.getJacByID(str(message.author.id)):

            # DB logging happens within function
            await issue_warn(
                self,
                message,
                f"**WARNING:** {message.author.mention}, you have already posted in the last 14 days.",
            )
            await message.delete()
            # Add to kill counter
            await self.database.addKillCount(str(message.author.id))

        else:
            # Get timestamp
            now = datetime.now(tz_TX)
            date = now.strftime(TIME_FORMAT)

            # Add entry because wasn't there before
            await self.database.addJac(str(message.author.id), JAC_NO_LINK, date)


async def issue_warn(self, message, warning):
    """Issue a warning to the specified user and create relative embed for JAC violations.

    Keyword arguments:
    self    -- self reference of the bot
    message -- message that was scanned
    warning -- warning message"""
    # Notify and warn user
    await message.channel.send(warning)
    reason = f"User violated 14-day wait period in {message.channel}"

    # if the author is in the warnings database,
    # increase the relative warnings counter

    if await self.database.getWarnUserByID(str(message.author.id)) is not None:

        await self.database.addWarning(str(message.author.id), str(message.author.name), reason)

        # Check if multiple 14-days violation warnings
        count = await self.database.getWarnCount(str(message.author.id), reason)

        # If second violation, kick from the server
        # and notify user in DMs
        if count == 2 or count == 3:
            reason = "Kick: Multiple violations of 14-day rule in JAC"

            # No addKick here: the kick audit log entry stores it (log_kick)
            try:
                await message.author.send(
                    "You have been kicked from Drewski's Operators server for violating the 14-day wait period for clan ads multiple times."
                )
            except:
                print("Error sending message to user for warning.")
            await message.guild.kick(message.author, reason=reason)
        elif count >= 4:
            reason = "Ban: Multiple kicks for violation of 14-day rule in JAC"
            #await self.database.addBan(str(message.author.id), str(message.author.name), reason)
            try:
                await message.author.send(
                    "You have been banned from Drewski's Operators server for violating the 14-day wait period for clan ads multiple times."
                )
            except:
                print("Error sending message to user for warning.")
            await message.guild.ban(message.author, reason=reason)
            return

    else:
        await self.database.addWarning(str(message.author.id), str(message.author), reason)

    # Generate log embed
    embed = discord.Embed(
        title="Warning issued!", description=f"Reason: {reason}", colour=config.YELLOW
    )
    embed.add_field(name="User:", value=f"{message.author}")
    embed.add_field(name="Issued by:", value=f"{self.bot.user.mention}")
    embed.add_field(name="Message:", value="{Clan Advertisment}", inline=False)
    embed.set_footer(text=config.FOOTER)

    channel = message.guild.get_channel(config.LOG_CHAN)
    await channel.send(content=None, embed=embed)
