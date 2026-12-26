"""Per-local-command output routing, independent from invocation platform."""
import re

import discord
from .errors import BridgeError
from .policy import resolve_custom_command


def parse_destination(value):
    value = value.strip().lower()
    if value in ("reply", "default"):
        return {"type": "reply"}
    if value == "twitch":
        return {"type": "twitch"}
    match = re.fullmatch(r"discord=(?:([0-9]{1,20})|<#([0-9]{1,20})>)", value)
    if match and int(match[1] or match[2]) > 0:
        return {"type": "discord", "channel": int(match[1] or match[2])}
    raise ValueError("Choose reply, twitch, or discord=<channel ID> (for example discord=123456789).")


def destination_label(record):
    dest = record.get("destination", {"type": "reply"})
    return "discord=" + str(dest["channel"]) if dest["type"] == "discord" else dest["type"]


class CommandDestinationsMixin:
    def _command_destination_channel(self, guild, ident):
        channel = guild.get_channel(ident) if guild else None
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
            raise BridgeError("Choose a Discord text channel in this linked server.")
        if guild.me is None:
            raise BridgeError("The delivery bot's server membership is unavailable.")
        permissions = channel.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.send_messages:
            raise BridgeError("The delivery bot needs View Channel and Send Messages in the destination channel.")
        return channel

    async def _discord_delivery_guild(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild is None or await self.bot.cog_disabled_in_guild(self, guild):
            raise BridgeError("Command delivery is unavailable in the linked Discord server.")
        personalbot = self.bot.get_cog("PersonalBot")
        resolve_guild = getattr(personalbot, "guild_for_delivery", None)
        delivery_guild = await resolve_guild(guild) if resolve_guild else guild
        if delivery_guild is None:
            raise BridgeError("The linked custom bot is currently unavailable.")
        return guild, delivery_guild

    async def _deliver_custom_command(self, guild_id, prepared, platform, source_channel=None):
        async with self._command_lock(guild_id):
            cfg = await self.config.guild_from_id(guild_id).all()
            if not cfg["enabled"] or cfg["broadcaster_id"] != prepared["broadcaster_id"]:
                raise BridgeError("The command's linked broadcaster changed or was disabled.")
            local = cfg.get("custom_commands", {})
            if prepared["scope"] == "global":
                if resolve_custom_command(local, prepared["requested_name"])[1] is not None:
                    raise BridgeError("A local command now overrides this global command.")
                records = await self._global_records()
            else:
                records = local
            canonical, record = resolve_custom_command(records, prepared["requested_name"])
            if canonical != prepared["canonical"] or record != prepared["record"]:
                raise BridgeError("Command settings changed before delivery; run the command again.")
            if prepared.get("cooldown_notice"):
                await self._send_twitch(guild_id, prepared["text"],
                                        expected_broadcaster=prepared["broadcaster_id"])
                return
            # Global definitions remain Twitch-only; channel-specific routing is local.
            dest = record.get("destination", {"type": "reply"}) if prepared["scope"] == "local" else {"type": "twitch"}
            target = dest["type"]
            if target == "reply":
                target = platform
                if target == "discord":
                    if source_channel is None:
                        raise BridgeError("The original Discord channel is unavailable.")
                    guild, delivery_guild = await self._discord_delivery_guild(guild_id)
                    if delivery_guild is not guild:
                        source_channel = delivery_guild.get_channel_or_thread(source_channel.id)
                        if source_channel is None:
                            raise BridgeError("The linked custom bot cannot access the original Discord channel.")
                    await source_channel.send(prepared["text"], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
                    return
            if target == "twitch":
                options = {}
                if prepared["scope"] == "local" and record.get("response_mode", "chat") == "announcement":
                    options["announcement"] = True
                await self._send_twitch(guild_id, prepared["text"],
                                        expected_broadcaster=prepared["broadcaster_id"], **options)
                return
            if target != "discord":
                raise BridgeError("The command destination is invalid.")
            _, delivery_guild = await self._discord_delivery_guild(guild_id)
            channel = self._command_destination_channel(delivery_guild, dest["channel"])
            try:
                await channel.send(prepared["text"], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            except discord.HTTPException:
                raise BridgeError("Discord could not accept the command response. Check destination permissions.") from None
