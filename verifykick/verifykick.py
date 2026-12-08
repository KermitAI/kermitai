import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord.ext import tasks
from redbot.core import Config, commands

from .policy import format_duration, is_due, parse_duration, waiting_seconds, required_role_ids, can_instant_kick

log = logging.getLogger("red.verifykick")


class VerifyKick(commands.Cog):
    """Remove members who have not obtained the required role in time."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=827419620501, force_registration=True)
        self.config.register_guild(enabled=False, role_id=None, role_ids=None, days=7, time_seconds=None,
                                   channel_id=None, enabled_at=None,
                                   instant_channel_id=None, instant_role_ids=[],
                                   dm_enabled=False, dm_message="")
        self._locks = {}
        self._instant_locks = {}
        self.check_members.start()

    def cog_unload(self):
        self.check_members.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id):
        pass  # No per-user data is stored.

    def _lock(self, guild):
        return self._locks.setdefault(guild.id, asyncio.Lock())

    def _instant_lock(self, guild):
        return self._instant_locks.setdefault(guild.id, asyncio.Lock())

    async def _send_removal_dm(self, member, settings):
        """Notify only after a successful kick; DM failures never stop moderation."""
        if not settings.get("dm_enabled") or not settings.get("dm_message"):
            return
        try:
            await member.send(settings["dm_message"], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Removal DM could not be delivered in guild %s to member %s",
                        member.guild.id, member.id)

    @commands.Cog.listener()
    async def on_message(self, message):
        guild = message.guild
        if (guild is None or message.webhook_id is not None
                or message.author.id == self.bot.user.id):
            return
        # Separate lock: an ongoing timed scan must not delay message enforcement.
        async with self._instant_lock(guild):
            settings = await self.config.guild(guild).all()
            role_ids = settings["instant_role_ids"]
            if (message.channel.id != settings["instant_channel_id"] or not role_ids
                    or any(guild.get_role(rid) is None for rid in role_ids)
                    or await self.bot.cog_disabled_in_guild(self, guild)):
                return
            try:
                member = await guild.fetch_member(message.author.id)
                if (any(guild.get_role(rid) is None for rid in role_ids)
                        or not can_instant_kick(member, role_ids)):
                    return
                await member.kick(reason=(
                    f"VerifyKick: posted in restricted channel {message.channel.id} "
                    "without an exempt role"))
            except discord.NotFound:
                return
            except discord.HTTPException:
                log.warning("Instant kick failed in guild %s for member %s",
                            guild.id, message.author.id, exc_info=True)
                return
            await self._send_removal_dm(member, settings)
            channel = guild.get_channel(settings["channel_id"]) if settings["channel_id"] else None
            if channel is not None:
                try:
                    await channel.send(
                        f"{discord.utils.escape_markdown(str(member))} (ID: {member.id}) "
                        f"was kicked for posting in <#{message.channel.id}> "
                        "without any exempt role.",
                        allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    log.warning("Instant kick succeeded but notification failed in guild %s",
                                guild.id, exc_info=True)

    @tasks.loop(seconds=30)
    async def check_members(self):
        for guild in self.bot.guilds:
            try:
                async with self._lock(guild):
                    await self._check_guild(guild)
            except Exception:
                log.exception("VerifyKick check failed for guild %s", guild.id)

    @check_members.before_loop
    async def before_check(self):
        await self.bot.wait_until_red_ready()

    async def _check_guild(self, guild):
        settings = await self.config.guild(guild).all()
        if (not settings["enabled"] or guild.unavailable
                or await self.bot.cog_disabled_in_guild(self, guild)):
            return
        role_ids = required_role_ids(settings)
        roles = [guild.get_role(rid) for rid in role_ids]
        if not roles or any(role is None for role in roles) or not settings["enabled_at"]:
            return  # A deleted role must never cause mass kicks.
        if not guild.chunked:
            await guild.chunk(cache=True)
        start = datetime.fromtimestamp(settings["enabled_at"], timezone.utc)
        for cached in list(guild.members):
            if not is_due(cached, role_ids, waiting_seconds(settings), start, discord.utils.utcnow()):
                continue
            if await self.bot.cog_disabled_in_guild(self, guild):
                return
            try:
                # Refresh roles and membership immediately before the destructive action.
                member = await guild.fetch_member(cached.id)
                if any(guild.get_role(rid) is None for rid in role_ids):
                    return
                if not is_due(member, role_ids, waiting_seconds(settings), start, discord.utils.utcnow()):
                    continue
                await member.kick(reason=(f"VerifyKick: missing all {len(role_ids)} accepted verification roles "
                                          f"after {format_duration(waiting_seconds(settings))}"))
            except discord.NotFound:
                continue
            except discord.HTTPException:
                log.warning("Could not kick member %s in guild %s", cached.id, guild.id,
                            exc_info=True)
                continue
            await self._send_removal_dm(member, settings)
            channel = guild.get_channel(settings["channel_id"]) if settings["channel_id"] else None
            if channel is not None:
                try:
                    await channel.send(
                        f"{discord.utils.escape_markdown(str(member))} (ID: {member.id}) "
                        f"was kicked for having none of the accepted verification roles after "
                        f"{format_duration(waiting_seconds(settings))}.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    log.warning("Kick succeeded but notification failed in guild %s", guild.id,
                                exc_info=True)

    @commands.group(name="verifykickset", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def verifykickset(self, ctx):
        """Configure automatic kicks for members missing a required role."""
        await ctx.send_help()

    @verifykickset.group(name="dm", invoke_without_command=True)
    async def dm(self, ctx):
        """Configure optional removal DMs for timed and instant kicks."""
        settings = await self.config.guild(ctx.guild).all()
        await ctx.send(
            f"Removal DMs: {'On' if settings['dm_enabled'] else 'Off'}\n"
            f"Message: {settings['dm_message'] or 'Not set'}",
            allowed_mentions=discord.AllowedMentions.none())

    @dm.command(name="message")
    async def dm_message(self, ctx, *, message: str):
        """Set the exact custom message sent after removal (up to 1800 characters)."""
        message = message.strip()
        if not message or len(message) > 1800:
            await ctx.send("Set a message between 1 and 1800 characters.")
            return
        await self.config.guild(ctx.guild).dm_message.set(message)
        await ctx.send("Removal DM message saved. Use verifykickset dm toggle true to enable DMs.")

    @dm.command(name="toggle")
    async def dm_toggle(self, ctx, enabled: bool):
        """Turn removal DMs on or off using true or false."""
        if enabled and not await self.config.guild(ctx.guild).dm_message():
            await ctx.send("Set a custom message first with verifykickset dm message.")
            return
        await self.config.guild(ctx.guild).dm_enabled.set(enabled)
        await ctx.send("Removal DMs enabled." if enabled else "Removal DMs disabled.")

    @verifykickset.group(name="instant", invoke_without_command=True)
    async def instant(self, ctx):
        """Configure the independent instant channel kick rule."""
        await ctx.send_help()

    @instant.command(name="roles")
    async def instant_roles(self, ctx, *roles: discord.Role):
        """Replace exempt roles; ANY listed role prevents an instant kick."""
        if not roles or any(role.is_default() for role in roles):
            await ctx.send("Specify one or more exempt roles other than @everyone.")
            return
        async with self._instant_lock(ctx.guild):
            async with self.config.guild(ctx.guild).all() as settings:
                settings["instant_role_ids"] = list(dict.fromkeys(role.id for role in roles))
                settings["instant_channel_id"] = None
        await ctx.send("Instant exempt roles saved. Set instant channel to activate the rule.")

    @instant.command(name="channel")
    @commands.bot_has_permissions(kick_members=True)
    async def instant_channel(self, ctx, channel: discord.TextChannel):
        """Activate instant kicks in this channel, independently of timed kicks."""
        if not self.bot.intents.guild_messages or not channel.permissions_for(ctx.guild.me).view_channel:
            await ctx.send("I need the guild message intent and View Channel in that channel.")
            return
        async with self._instant_lock(ctx.guild):
            settings = await self.config.guild(ctx.guild).all()
            role_ids = settings["instant_role_ids"]
            if not role_ids or any(ctx.guild.get_role(rid) is None for rid in role_ids):
                await ctx.send("Set valid exempt roles first with verifykickset instant roles.")
                return
            await self.config.guild(ctx.guild).instant_channel_id.set(channel.id)
        await ctx.send("Instant channel kicks activated. Anyone posting there without an exempt "
                       "role will be kicked immediately, subject to permissions and hierarchy.")

    @instant.command(name="disable")
    async def instant_disable(self, ctx):
        """Disable instant channel kicks without changing timed kicks."""
        async with self._instant_lock(ctx.guild):
            await self.config.guild(ctx.guild).instant_channel_id.set(None)
        await ctx.send("Instant channel kicks disabled.")

    @verifykickset.command(name="roles", aliases=["role"])
    async def set_roles(self, ctx, *roles: discord.Role):
        """Replace accepted roles. Having ANY listed role prevents a kick."""
        if not roles:
            await ctx.send("Provide one or more roles, e.g. verifykickset roles @Member @Verified.")
            return
        if any(role.is_default() or role.managed for role in roles):
            await ctx.send("Choose assignable roles other than @everyone.")
            return
        async with self._lock(ctx.guild):
            async with self.config.guild(ctx.guild).all() as settings:
                settings["role_ids"] = list(dict.fromkeys(role.id for role in roles))
                settings["role_id"] = None
                settings["enabled"] = False
        await ctx.send("Accepted roles saved (any one is sufficient). "
                       "Run verifykickset enable when ready.")

    @verifykickset.command(name="time")
    async def set_time(self, ctx, duration: str):
        """Set the waiting period, e.g. 3m, 1h, or 5d; disables enforcement."""
        try:
            seconds = parse_duration(duration)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self._save_time(ctx, seconds)

    @verifykickset.command(name="days")
    async def set_days(self, ctx, days: int):
        """Legacy shortcut for setting a waiting period in days (1–365)."""
        try:
            seconds = parse_duration(f"{days}d")
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self._save_time(ctx, seconds)

    async def _save_time(self, ctx, seconds):
        async with self._lock(ctx.guild):
            async with self.config.guild(ctx.guild).all() as settings:
                settings["time_seconds"] = seconds
                settings["enabled"] = False
        await ctx.send(f"Waiting period saved: {format_duration(seconds)}. "
                       "Run verifykickset enable when ready.")

    @verifykickset.command(name="channel")
    async def set_channel(self, ctx, channel: discord.TextChannel = None):
        """Set the kick notification channel, or omit it to turn notifications off."""
        if channel is not None:
            permissions = channel.permissions_for(ctx.guild.me)
            if not permissions.view_channel or not permissions.send_messages:
                await ctx.send("I need View Channel and Send Messages in that channel.")
                return
        async with self._lock(ctx.guild):
            await self.config.guild(ctx.guild).channel_id.set(channel.id if channel else None)
        await ctx.send("Notification channel saved." if channel else "Kick notifications disabled.")

    @verifykickset.command(name="enable")
    @commands.bot_has_permissions(kick_members=True)
    async def enable(self, ctx):
        """Enable automatic kicks, giving existing members a full grace period."""
        if not self.bot.intents.members:
            await ctx.send("Enable the Server Members Intent for this bot first, then restart it.")
            return
        async with self._lock(ctx.guild):
            async with self.config.guild(ctx.guild).all() as settings:
                role_ids = required_role_ids(settings)
                if not role_ids or any(ctx.guild.get_role(rid) is None for rid in role_ids):
                    await ctx.send("Set valid accepted roles first with verifykickset roles.")
                    return
                if settings["enabled"]:
                    await ctx.send("VerifyKick is already enabled; the countdown is unchanged.")
                    return
                settings["enabled"] = True
                settings["enabled_at"] = discord.utils.utcnow().timestamp()
        await ctx.send("Automatic kicks enabled. Existing members receive a full waiting period. "
                       "New members' waiting periods start when they join. Checks run every 30 seconds.")

    @verifykickset.command(name="disable")
    async def disable(self, ctx):
        """Stop timed kicks. Use instant disable to stop channel kicks."""
        async with self._lock(ctx.guild):
            await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("Timed kicks disabled. Instant channel kicks are configured separately.")

    @verifykickset.command(name="settings")
    async def show_settings(self, ctx):
        """Show the current configuration."""
        settings = await self.config.guild(ctx.guild).all()
        role_ids = required_role_ids(settings)
        role_labels = [ctx.guild.get_role(rid).mention if ctx.guild.get_role(rid)
                       else f"Deleted role ({rid})" for rid in role_ids]
        channel = ctx.guild.get_channel(settings["channel_id"]) if settings["channel_id"] else None
        await ctx.send(
            f"Enabled: {settings['enabled']}\nAccepted roles (any one): "
            f"{', '.join(role_labels) if role_labels else 'Not set'}\n"
            f"Waiting period: {format_duration(waiting_seconds(settings))}\n"
            f"Notifications: {channel.mention if channel else 'Off or channel deleted'}\n"
            f"Removal DMs: {'On' if settings['dm_enabled'] else 'Off'}\n"
            "Checks: every 30 seconds\n"
            f"Instant channel: {settings['instant_channel_id'] or 'Off'}\n"
            f"Instant exempt roles (any one): {', '.join(str(rid) for rid in settings['instant_role_ids']) or 'Not set'}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @verifykickset.command(name="preview")
    async def preview(self, ctx):
        """Count members currently due for a kick without kicking anyone."""
        settings = await self.config.guild(ctx.guild).all()
        role_ids = required_role_ids(settings)
        if (not settings["enabled"] or not role_ids
                or any(ctx.guild.get_role(rid) is None for rid in role_ids)):
            await ctx.send("Configure and enable VerifyKick first. No members were kicked.")
            return
        if not ctx.guild.chunked:
            await ctx.guild.chunk(cache=True)
        start = datetime.fromtimestamp(settings["enabled_at"], timezone.utc)
        now = discord.utils.utcnow()
        count = sum(is_due(m, role_ids, waiting_seconds(settings), start, now)
                    for m in ctx.guild.members)
        await ctx.send(f"{count} member(s) currently meet the kick criteria. "
                       "This preview did not kick anyone. Automatic checks continue if enabled.")
