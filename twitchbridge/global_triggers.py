"""Bot-owner-managed word triggers applied across linked Twitch channels."""
import asyncio
import uuid

import discord
from redbot.core import commands
from .policy import template_text
from .response_tools import tool_name


class GlobalTriggersMixin:
    async def _global_trigger_records(self):
        return await self.config.global_triggers()

    async def _global_trigger_allowed(self, item):
        record = (await self._global_trigger_records()).get(item["name"], {})
        return bool(record.get("enabled") and record.get("revision") == item.get("global_revision"))

    async def _change_global_trigger(self, ctx, change):
        if not hasattr(self, "global_triggers_lock"):
            self.global_triggers_lock = asyncio.Lock()
        try:
            async with self.global_triggers_lock:
                async with self.config.global_triggers() as records:
                    reply = change(records)
            await ctx.send(reply)
        except ValueError as exc:
            await ctx.send(str(exc))

    @commands.is_owner()
    @commands.guild_only()
    @commands.group(name="twitchglobaltrigger", invoke_without_command=True)
    async def twitchglobaltrigger(self, ctx):
        """Manage word triggers for every linked stream; bot owner only."""
        await ctx.send_help()

    async def _save_global_trigger(self, ctx, name, word, message, *, create):
        try:
            name, message = tool_name(name), template_text(message)
            word = word.strip()
            if not word or len(word) > 100:
                raise ValueError("Use a word/phrase of 1-100 characters; quote phrases with spaces.")
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        def change(records):
            if create and name in records:
                raise ValueError("Global trigger already exists. Use twitchglobaltrigger edit.")
            if not create and name not in records:
                raise ValueError("Global trigger not found.")
            if create and len(records) >= 50:
                raise ValueError("The global library can hold 50 triggers.")
            record = records.get(name, {"enabled": True, "cooldown": 30})
            record.update(word=word, message=message, revision=uuid.uuid4().hex)
            records[name] = record
            return f"Global trigger `{name}` saved for all enabled linked streams."
        await self._change_global_trigger(ctx, change)

    @twitchglobaltrigger.command(name="add")
    @commands.is_owner()
    async def global_trigger_add(self, ctx, name: str, word: str, *, message: str):
        await self._save_global_trigger(ctx, name, word, message, create=True)

    @twitchglobaltrigger.command(name="edit")
    @commands.is_owner()
    async def global_trigger_edit(self, ctx, name: str, word: str, *, message: str):
        await self._save_global_trigger(ctx, name, word, message, create=False)

    async def _global_trigger_setting(self, ctx, name, field, value):
        try:
            name = tool_name(name)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        def change(records):
            if name not in records:
                raise ValueError("Global trigger not found.")
            records[name].update({field: value, "revision": uuid.uuid4().hex})
            return f"Global trigger `{name}` updated."
        await self._change_global_trigger(ctx, change)

    @twitchglobaltrigger.command(name="message")
    @commands.is_owner()
    async def global_trigger_message(self, ctx, name: str, *, message: str):
        try:
            message = template_text(message)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self._global_trigger_setting(ctx, name, "message", message)

    @twitchglobaltrigger.command(name="enabled")
    @commands.is_owner()
    async def global_trigger_enabled(self, ctx, name: str, enabled: bool):
        await self._global_trigger_setting(ctx, name, "enabled", enabled)

    @twitchglobaltrigger.command(name="cooldown")
    @commands.is_owner()
    async def global_trigger_cooldown(self, ctx, name: str, seconds: int):
        if not 0 <= seconds <= 86400:
            await ctx.send("Choose 0-86400 seconds.")
            return
        await self._global_trigger_setting(ctx, name, "cooldown", seconds)

    @twitchglobaltrigger.command(name="list")
    @commands.is_owner()
    async def global_trigger_list(self, ctx):
        records = await self._global_trigger_records()
        lines = [f"{name}: {record['word']} | enabled={record['enabled']} | {record['cooldown']}s"
                 for name, record in sorted(records.items())]
        await self._send_command_lines(ctx, lines or ["No global triggers configured."])

    @twitchglobaltrigger.command(name="view")
    @commands.is_owner()
    async def global_trigger_view(self, ctx, name: str):
        record = (await self._global_trigger_records()).get(name.lower())
        if record is None:
            await ctx.send("Global trigger not found.")
            return
        text = f"{name}: {record['word']} | enabled={record['enabled']} | {record['cooldown']}s\n" + record["message"]
        for offset in range(0, len(text), 1800):
            await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

    @twitchglobaltrigger.command(name="remove", aliases=["delete"])
    @commands.is_owner()
    async def global_trigger_remove(self, ctx, name: str):
        def change(records):
            if records.pop(name.lower(), None) is None:
                raise ValueError("Global trigger not found.")
            for key in list(self.trigger_due):
                if key[1] == "global:" + name.lower():
                    self.trigger_due.pop(key, None)
            return "Global trigger removed."
        await self._change_global_trigger(ctx, change)
