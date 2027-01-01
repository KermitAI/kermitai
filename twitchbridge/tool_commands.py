"""Discord setup commands for broadcaster stream tools."""
import copy
import time
from datetime import datetime
import discord
from redbot.core import commands
from .errors import BridgeError
from .permissions import staff_only, discord_access
from .policy import template_text
from .response_tools import tool_name
from .ads import AD_DEFAULTS, ad_message


class ToolCommandsMixin:
    @commands.guild_only()
    @staff_only()
    @commands.group(name="twitchtodo", aliases=["todo"], invoke_without_command=True)
    async def twitchtodo(self, ctx):
        await self._todo_reply(ctx, "view", "")

    async def _todo_reply(self, ctx, action, text):
        if not await discord_access(self.bot, ctx.guild, ctx.author):
            await ctx.send("Only server owners, administrators and moderators can use the to-do list.")
            return
        try:
            lines = await self._todo_action(ctx.guild.id, action, text, await self._discord_level(ctx))
            for i in range(0, len(lines), 5):
                await ctx.send("\n".join(lines[i:i + 5]), allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchtodo.command(name="add")
    async def todo_add(self, ctx, *, text: str):
        await self._todo_reply(ctx, "add", text)

    @twitchtodo.command(name="view")
    async def todo_view(self, ctx):
        await self._todo_reply(ctx, "view", "")

    @twitchtodo.command(name="del", aliases=["delete"])
    async def todo_delete(self, ctx, number: int):
        await self._todo_reply(ctx, "del", str(number))

    @twitchtodo.command(name="permission")
    @staff_only()
    async def todo_permission(self, ctx, permission: str):
        if permission not in ("everyone", "moderator", "broadcaster"):
            await ctx.send("Choose everyone, moderator, or broadcaster.")
            return
        await self.config.guild(ctx.guild).todo_permission.set(permission)
        await ctx.send("To-do editing permission saved.")

    async def _named_setting(self, ctx, field, name, key, value):
        try:
            name = tool_name(name)
            def change(data):
                if name not in data:
                    raise ValueError("Name not found.")
                data[name][key] = value
            await self._edit_tools(ctx.guild, field, change)
            await ctx.send("Setting saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    async def _named_remove(self, ctx, field, name):
        await self._edit_tools(ctx.guild, field, lambda data: data.pop(name.lower(), None))
        await ctx.send("Entry removed.")

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchtimer", invoke_without_command=True)
    async def twitchtimer(self, ctx):
        await ctx.send_help()

    @twitchtimer.command(name="add")
    async def timer_add(self, ctx, name: str, seconds: int, *, message: str):
        try:
            name, message = tool_name(name), template_text(message)
            if not 10 <= seconds <= 86400:
                raise ValueError("Timer interval must be 10-86400 seconds.")
            def change(data):
                if name not in data and len(data) >= 50:
                    raise ValueError("A server can have 50 timers.")
                data[name] = {"seconds": seconds, "message": message, "enabled": True, "live_only": True}
            await self._edit_tools(ctx.guild, "timers", change)
            await ctx.send("Timer saved and enabled for live streams.")
        except ValueError as exc:
            await ctx.send(str(exc))

    async def _timer_edit(self, ctx, name, *, seconds=None, message=None):
        try:
            name = tool_name(name)
            if seconds is not None and not 10 <= seconds <= 86400:
                raise ValueError("Timer interval must be 10-86400 seconds.")
            if message is not None:
                message = template_text(message)
            def change(data):
                if name not in data:
                    raise ValueError("Timer not found. Use twitchtimer list to see existing timers.")
                if seconds is not None:
                    data[name]["seconds"] = seconds
                if message is not None:
                    data[name]["message"] = message
            await self._edit_tools(ctx.guild, "timers", change)
            await ctx.send(f"Timer `{name}` updated. Enabled and live-only settings were kept. Interval/mode changes restart this timer; message-only edits keep its countdown.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtimer.command(name="edit")
    async def timer_edit(self, ctx, name: str, seconds: int, *, message: str = None):
        """Edit an interval and optionally its message without resetting timer flags."""
        await self._timer_edit(ctx, name, seconds=seconds, message=message)

    @twitchtimer.command(name="interval", aliases=["time"])
    async def timer_interval(self, ctx, name: str, seconds: int):
        """Change only an existing timer's interval in seconds."""
        await self._timer_edit(ctx, name, seconds=seconds)

    @twitchtimer.command(name="message")
    async def timer_message(self, ctx, name: str, *, message: str):
        """Change only an existing timer's message."""
        await self._timer_edit(ctx, name, message=message)

    @twitchtimer.command(name="schedule")
    async def timer_schedule(self, ctx, name: str, seconds: int, aligned: bool, offset: int, min_messages: int, window: int):
        """Set repeat interval, stream-start alignment, and recent chat activity requirements."""
        try:
            name = tool_name(name)
            if not 10 <= seconds <= 86400 or not 0 <= offset <= 86400:
                raise ValueError("Use an interval of 10–86400 seconds and an offset of 0–86400 seconds.")
            if not 0 <= min_messages <= 10000 or not 10 <= window <= 86400:
                raise ValueError("Choose 0–10000 chat lines within 10–86400 seconds. Zero disables the activity requirement.")
            def change(data):
                if name not in data:
                    raise ValueError("Timer not found.")
                data[name].update(seconds=seconds, start_offset=offset if aligned else None,
                                  min_messages=min_messages, activity_window=window)
                if aligned:
                    data[name]["live_only"] = True
            await self._edit_tools(ctx.guild, "timers", change)
            await ctx.send("Timer schedule saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtimer.command(name="view")
    async def timer_view(self, ctx, name: str):
        try:
            name = tool_name(name)
            data = await self.config.guild(ctx.guild).timers()
            if name not in data:
                raise ValueError("Timer not found.")
            item = data[name]
            text = (f"{name}: {item['seconds']}s | enabled={item['enabled']} | live_only={item['live_only']} | per_stream={item.get('per_stream', False)}\n"
                    + item["message"])
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtimer.command(name="status")
    async def timer_status(self, ctx, name: str = ""):
        """Show current scheduling and the last delivery result for saved timers."""
        cfg = await self.config.guild(ctx.guild).all()
        timers = cfg.get("timers", {})
        if name:
            name = name.lower()
            if name not in timers:
                await ctx.send("Timer not found.")
                return
            timers = {name: timers[name]}
        info = self.stream_cache.get(ctx.guild.id, {})
        stream = info.get("stream") if info.get("broadcaster_id") == cfg["broadcaster_id"] and time.monotonic() - info.get("fetched", 0) < 60 else None
        if not timers:
            await ctx.send("No timers configured.")
            return
        for timer_name, timer in sorted(timers.items()):
            if not cfg["enabled"]:
                schedule = "Bridge disabled"
            elif not timer.get("enabled"):
                schedule = "Timer disabled"
            elif (timer.get("live_only", True) or timer.get("per_stream", False)) and not stream:
                schedule = "Waiting for a live stream/fresh stream information"
            elif timer.get("per_stream", False):
                attempted = timer_name in cfg.get("stream_timer_notices", {}).get(cfg["broadcaster_id"], {}).get(stream["id"], [])
                if attempted:
                    schedule = "Already attempted this stream"
                else:
                    try:
                        due = datetime.fromisoformat(stream["started_at"].replace("Z", "+00:00")).timestamp() + (timer["start_offset"] if timer.get("start_offset") is not None else timer["seconds"])
                        schedule = f"Due in {max(0, int(due - time.time()))}s from stream-start schedule"
                    except (KeyError, ValueError, TypeError):
                        schedule = "Waiting for stream start time"
            elif timer.get("start_offset") is not None:
                try:
                    first = datetime.fromisoformat(stream["started_at"].replace("Z", "+00:00")).timestamp() + timer["start_offset"]
                    elapsed = max(0, time.time() - first)
                    next_due = first + int(elapsed // timer["seconds"] + (elapsed % timer["seconds"] > 0)) * timer["seconds"]
                    schedule = f"Stream start + {timer['start_offset']}s, then every {timer['seconds']}s; next slot in {max(0, int(next_due-time.time()))}s"
                except (KeyError, ValueError, TypeError):
                    schedule = "Waiting for stream start time"
            else:
                session = stream["id"] if timer.get("live_only", True) else None
                due = self.timer_due.get((ctx.guild.id, cfg["broadcaster_id"], timer_name, session, timer["seconds"]))
                schedule = f"Due in {max(0, int(due - time.monotonic()))}s" if due is not None else "Waiting for scheduler to initialize"
            health = self.timer_health.get((ctx.guild.id, timer_name), {})
            sent = f"{max(0, int(time.time() - health['last_sent']))}s ago" if health.get("last_sent") else "Not recorded since cog load"
            text = f"{timer_name}: {timer['seconds']}s | per_stream={timer.get('per_stream', False)} | {schedule} | Last result: {health.get('status', 'Not attempted')} | Last sent: {sent}"
            if health.get("error"):
                text += " | Error: " + health["error"]
            await ctx.send(text[:1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

    @twitchtimer.command(name="perstream")
    async def timer_perstream(self, ctx, name: str, enabled: bool):
        """Run once at the saved offset from each stream's actual start time."""
        try:
            name = tool_name(name)
            def change(data):
                if name not in data:
                    raise ValueError("Timer not found. Create it with twitchtimer add first.")
                data[name]["per_stream"] = enabled
                if enabled:
                    data[name]["live_only"] = True
            await self._edit_tools(ctx.guild, "timers", change)
            await ctx.send("Per-stream mode enabled: fires once at the saved offset after each stream starts, then rearms next stream." if enabled
                           else "Per-stream mode disabled: this timer uses the normal repeating interval again.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtimer.command(name="enabled")
    async def timer_enabled(self, ctx, name: str, enabled: bool):
        await self._named_setting(ctx, "timers", name, "enabled", enabled)

    @twitchtimer.command(name="liveonly")
    async def timer_liveonly(self, ctx, name: str, enabled: bool):
        await self._named_setting(ctx, "timers", name, "live_only", enabled)

    @twitchtimer.command(name="remove")
    async def timer_remove(self, ctx, name: str):
        await self._named_remove(ctx, "timers", name)

    @twitchtimer.command(name="list")
    async def timer_list(self, ctx):
        data = await self.config.guild(ctx.guild).timers()
        for line in [f"{name}: {item['seconds']}s | enabled={item['enabled']} | live_only={item['live_only']} | per_stream={item.get('per_stream', False)}" for name, item in sorted(data.items())] or ["No timers configured."]:
            await ctx.send(line)

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchtrigger", invoke_without_command=True)
    async def twitchtrigger(self, ctx):
        await ctx.send_help()

    @twitchtrigger.command(name="add")
    async def trigger_add(self, ctx, name: str, word: str, *, message: str):
        try:
            name, message = tool_name(name), template_text(message)
            if not word.strip() or len(word) > 100:
                raise ValueError("Use a word/phrase of 1-100 characters; quote phrases containing spaces.")
            def change(data):
                if name not in data and len(data) >= 50:
                    raise ValueError("A server can have 50 triggers.")
                data[name] = {"word": word, "message": message, "enabled": True, "cooldown": 30}
            await self._edit_tools(ctx.guild, "chat_triggers", change)
            await ctx.send("Chat trigger saved with a 30-second cooldown.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtrigger.command(name="edit")
    async def trigger_edit(self, ctx, name: str, word: str, *, message: str):
        """Edit an existing trigger phrase and response."""
        try:
            name, message = tool_name(name), template_text(message)
            word = " ".join(word.split())
            if not word or len(word) > 100:
                raise ValueError("Use a trigger phrase of 1–100 characters.")
            def change(data):
                if name not in data:
                    raise ValueError("Trigger not found.")
                data[name].update(word=word, message=message)
            await self._edit_tools(ctx.guild, "chat_triggers", change)
            await ctx.send("Trigger saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchtrigger.command(name="enabled")
    async def trigger_enabled(self, ctx, name: str, enabled: bool):
        await self._named_setting(ctx, "chat_triggers", name, "enabled", enabled)

    @twitchtrigger.command(name="cooldown")
    async def trigger_cooldown(self, ctx, name: str, seconds: int):
        if not 0 <= seconds <= 86400:
            await ctx.send("Choose 0-86400 seconds.")
            return
        await self._named_setting(ctx, "chat_triggers", name, "cooldown", seconds)

    @twitchtrigger.command(name="remove")
    async def trigger_remove(self, ctx, name: str):
        await self._named_remove(ctx, "chat_triggers", name)

    @twitchtrigger.command(name="list")
    async def trigger_list(self, ctx):
        data = await self.config.guild(ctx.guild).chat_triggers()
        for name, item in sorted(data.items()):
            await ctx.send(f"{name}: {item['word']} | enabled={item['enabled']} | {item['cooldown']}s", allowed_mentions=discord.AllowedMentions.none())
        if not data:
            await ctx.send("No triggers configured.")

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchcounter", invoke_without_command=True)
    async def twitchcounter(self, ctx):
        await ctx.send_help()

    async def _counter_set(self, ctx, name, value):
        try:
            name = tool_name(name)
            if not 0 <= value <= 1000000000:
                raise ValueError("Choose 0-1000000000.")
            keys, game, bid = await self._counter_context(ctx.guild.id, {name})
            key = keys.get(name, name)
            async with self._tool_lock(ctx.guild.id):
                group = self.config.guild(ctx.guild)
                cfg = await group.all()
                if cfg["broadcaster_id"] != bid or (name in cfg.get("game_counters", [])) != bool(keys):
                    raise BridgeError("Counter settings changed; please try again.")
                counters = await group.response_counters()
                if key not in counters and len(counters) >= 1000:
                    raise ValueError("This server already has 1000 counters.")
                counters[key] = value
                await group.response_counters.set(counters)
            await ctx.send(f"Counter {name}{' for ' + game if game else ''} set to {value}.", allowed_mentions=discord.AllowedMentions.none())
        except (ValueError, BridgeError) as exc:
            await ctx.send(str(exc))

    @twitchcounter.command(name="set")
    async def counter_set(self, ctx, name: str, value: int):
        await self._counter_set(ctx, name, value)

    @twitchcounter.command(name="reset")
    async def counter_reset(self, ctx, name: str):
        await self._counter_set(ctx, name, 0)

    @twitchcounter.command(name="pergame")
    async def counter_pergame(self, ctx, name: str, enabled: bool):
        """Keep a separate total per Twitch game; existing global totals are preserved."""
        try:
            name = tool_name(name)
            async with self._tool_lock(ctx.guild.id):
                group = self.config.guild(ctx.guild)
                cfg = await group.all()
                names = set(cfg.get("game_counters", []))
                if enabled:
                    names.add(name)
                else:
                    names.discard(name)
                await group.game_counters.set(sorted(names))
            await ctx.send(f"Counter {name}: per-game tracking {'enabled' if enabled else 'disabled'}. Existing totals preserved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchcounter.command(name="trigger")
    async def counter_trigger(self, ctx, name: str):
        """Increment a named counter once using its configured game scope."""
        try:
            name = tool_name(name)
            value = await self._render_shared(ctx.guild.id, "{counter:" + name + "}", source=name)
            await ctx.send(f"{name}: {value}")
        except (ValueError, BridgeError) as exc:
            await ctx.send(str(exc))

    @twitchcounter.command(name="view")
    async def counter_view(self, ctx, name: str):
        try:
            name = tool_name(name)
            keys, game, bid = await self._counter_context(ctx.guild.id, {name})
            data = await self.config.guild(ctx.guild).response_counters()
            await ctx.send(f"{name}{' for ' + game if game else ''}: {data.get(keys.get(name, name), 0)}",
                           allowed_mentions=discord.AllowedMentions.none())
        except (ValueError, BridgeError) as exc:
            await ctx.send(str(exc))


    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchads", invoke_without_command=True)
    async def twitchads(self, ctx):
        await ctx.send_help()

    @twitchads.command(name="enabled")
    async def ads_enabled(self, ctx, enabled: bool):
        await self._edit_tools(ctx.guild, "ad_settings", lambda data: data.update(enabled=enabled))
        self.events_wakeup.set()
        await ctx.send("Ad warnings enabled." if enabled else "Ad warnings disabled.")

    @twitchads.command(name="offset")
    async def ads_offset(self, ctx, seconds: int = None):
        """Delay warning and completion messages, without changing Twitch's ad schedule."""
        if seconds is None:
            settings = await self.config.guild(ctx.guild).ad_settings()
            await ctx.send(f"Ad message offset: +{settings.get('offset', 0)} seconds.")
            return
        if not 0 <= seconds <= 300:
            await ctx.send("Choose 0-300 seconds. Positive values send ad messages later; 0 removes the offset.")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(offset=seconds))
        self.events_wakeup.set()
        await ctx.send(f"Ad warnings and completion messages now use a +{seconds}s offset for this broadcaster. Twitch's schedule was kept.")

    @twitchads.command(name="leads")
    async def ads_leads(self, ctx, *, seconds: str):
        try:
            leads = sorted({int(v) for v in seconds.replace(",", " ").split()}, reverse=True)
            if not leads or any(not 1 <= v <= 300 for v in leads):
                raise ValueError()
        except ValueError:
            await ctx.send("Provide lead times from 1-300 seconds, for example 300 60 10 1.")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda data: data.update(leads=leads))
        await ctx.send("Ad warning lead times saved. Very short warnings are best effort.")

    @twitchads.command(name="message")
    async def ads_message(self, ctx, *, message: str = None):
        if message is None:
            settings = await self.config.guild(ctx.guild).ad_settings()
            text = settings.get("message", AD_DEFAULTS["message"]) or "Default ad warning cleared; only leads with custom messages will post."
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            message = template_text(message)
            await self._edit_tools(ctx.guild, "ad_settings", lambda data: data.update(message=message))
            await ctx.send("Ad warning message saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchads.command(name="leadmessage")
    async def ads_lead_message(self, ctx, seconds: int, *, message: str = None):
        """Set/view an override for one warning lead; lead times are in seconds."""
        if not 1 <= seconds <= 300:
            await ctx.send("Choose a lead time from 1-300 seconds.")
            return
        if message is None:
            settings = await self.config.guild(ctx.guild).ad_settings()
            label = "custom" if str(seconds) in settings.get("lead_messages", {}) else "default fallback"
            text = f"{seconds}s ({label}): " + (ad_message(settings, seconds) or "No message; this lead will not post.")
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            message = template_text(message)
            def change(settings):
                settings.setdefault("lead_messages", {})[str(seconds)] = message
            await self._edit_tools(ctx.guild, "ad_settings", change)
            await ctx.send(f"Message saved for the {seconds}s lead. Configure twitchads leads to enable that warning time.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchads.command(name="clearleadmessage")
    async def ads_clear_lead_message(self, ctx, seconds: int):
        if not 1 <= seconds <= 300:
            await ctx.send("Choose a lead time from 1-300 seconds.")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.setdefault("lead_messages", {}).pop(str(seconds), None))
        await ctx.send(f"The {seconds}s lead now uses the default ad message, or stays silent if the default is cleared.")

    @twitchads.command(name="messages")
    async def ads_messages(self, ctx):
        settings = await self.config.guild(ctx.guild).ad_settings()
        lines = ["Default: " + (settings.get("message", AD_DEFAULTS["message"]) or "[cleared]"),
                 f"Ad-finished (enabled={settings.get('end_enabled', False)}): "
                 + (settings.get("end_message", AD_DEFAULTS["end_message"]) or "[cleared]")]
        leads = set(settings.get("leads", [300])) | {int(key) for key in settings.get("lead_messages", {})}
        for seconds in sorted(leads, reverse=True):
            custom = str(seconds) in settings.get("lead_messages", {})
            label = "custom" if custom else "default fallback"
            if seconds not in settings.get("leads", [300]):
                label += "; inactive lead"
            lines.append(f"{seconds}s ({label}): " + (ad_message(settings, seconds) or "[silent; no message]"))
        for line in lines:
            for offset in range(0, len(line), 1800):
                await ctx.send(line[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

    @twitchads.command(name="clearmessage")
    async def ads_clear_message(self, ctx):
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(message=""))
        await ctx.send("Default ad warning cleared. Only enabled leads with custom messages will post.")

    @twitchads.command(name="clearendmessage")
    async def ads_clear_end_message(self, ctx):
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(end_message="", end_enabled=False))
        self.events_wakeup.set()
        await ctx.send("Ad-finished message cleared and completion notifications disabled.")

    @twitchads.command(name="reset")
    async def ads_reset(self, ctx):
        """Reset this linked broadcaster's Paimon ad settings, not Twitch Ads Manager."""
        async with self.settings_lock:
            async with self._tool_lock(ctx.guild.id):
                group = self.config.guild(ctx.guild)
                await group.ad_settings.set(copy.deepcopy(AD_DEFAULTS))
                await group.ad_break.set({})
                await self._invalidate_tools_locked(group)
                self.ad_break_cache.pop(ctx.guild.id, None)
        self.events_wakeup.set()
        await ctx.send("Paimon TwitchAds settings reset for this server: advance and completion alerts disabled, lead 300s, default messages restored, chat mode and no custom lead messages. Twitch's ad schedule, authorization and duplicate/cooldown protection were kept.")

    @twitchads.command(name="endenabled")
    async def ads_end_enabled(self, ctx, enabled: bool):
        settings = await self.config.guild(ctx.guild).ad_settings()
        if enabled and not settings.get("end_message", AD_DEFAULTS["end_message"]):
            await ctx.send("Set an ad-finished message with twitchads endmessage before enabling it.")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(end_enabled=enabled))
        self.events_wakeup.set()
        await ctx.send("Ad-finished notifications enabled. Timing uses Twitch's actual ad-start event and duration." if enabled else "Ad-finished notifications disabled.")

    @twitchads.command(name="endmessage")
    async def ads_end_message(self, ctx, *, message: str = None):
        if message is None:
            settings = await self.config.guild(ctx.guild).ad_settings()
            text = settings.get("end_message", AD_DEFAULTS["end_message"]) or "Ad-finished message cleared."
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            message = template_text(message)
            await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(end_message=message))
            await ctx.send("Ad-finished message saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchads.command(name="endmode")
    async def ads_end_mode(self, ctx, mode: str):
        if mode not in ("chat", "announcement", "default"):
            await ctx.send("Choose chat, announcement, or default (same as ad warning mode).")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda settings: settings.update(end_mode=None if mode == "default" else mode))
        await ctx.send("Ad-finished message mode saved.")

    @twitchads.command(name="mode")
    async def ads_mode(self, ctx, mode: str):
        if mode not in ("chat", "announcement"):
            await ctx.send("Choose chat or announcement.")
            return
        await self._edit_tools(ctx.guild, "ad_settings", lambda data: data.update(mode=mode))
        await ctx.send("Ad warning mode saved.")

    @twitchads.command(name="snooze")
    async def ads_snooze(self, ctx):
        try:
            await ctx.send(await self._ad_action(ctx.guild.id, "snooze"))
        except BridgeError as exc:
            await ctx.send(str(exc))

    @twitchads.command(name="run")
    async def ads_run(self, ctx, seconds: int = 60):
        try:
            await ctx.send(await self._ad_action(ctx.guild.id, "run", seconds))
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchads.command(name="status")
    async def ads_status(self, ctx):
        try:
            schedule = await self._refresh_ads(ctx.guild.id)
            at = schedule.get("next_ad_at", 0)
            settings = await self.config.guild(ctx.guild).ad_settings()
            offset = settings.get("offset", 0)
            text = f"Next Twitch ad: <t:{at}:R>. Estimated viewer start: <t:{at + offset}:R>. Snoozes: {schedule.get('snooze_count', 0)}." if at else "Twitch reports no scheduled ad."
            await ctx.send(text + f" Message offset: +{offset}s.")
        except BridgeError as exc:
            await ctx.send(str(exc))

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchfirst", invoke_without_command=True)
    async def twitchfirst(self, ctx):
        await ctx.send_help()

    @twitchfirst.command(name="enabled")
    async def first_enabled(self, ctx, enabled: bool):
        await self._edit_tools(ctx.guild, "first_message", lambda data: data.update(enabled=enabled))
        await ctx.send("First-message greetings enabled." if enabled else "First-message greetings disabled.")

    @twitchfirst.command(name="mode")
    async def first_mode(self, ctx, mode: str):
        if mode not in ("ever", "stream"):
            await ctx.send("Choose ever or stream.")
            return
        await self._edit_tools(ctx.guild, "first_message", lambda data: data.update(mode=mode))
        await ctx.send("Greeting mode saved.")

    @twitchfirst.command(name="everyone")
    async def first_everyone(self, ctx, enabled: bool):
        await self._edit_tools(ctx.guild, "first_message", lambda data: data.update(everyone=enabled))
        await ctx.send("Default greeting audience saved; per-user greetings still apply.")

    @twitchfirst.command(name="message")
    async def first_message(self, ctx, *, message: str):
        try:
            message = template_text(message)
            await self._edit_tools(ctx.guild, "first_message", lambda data: data.update(message=message))
            await ctx.send("Default greeting saved.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchfirst.command(name="user")
    async def first_user(self, ctx, username: str, *, message: str):
        try:
            users = (await self.config.guild(ctx.guild).first_message()).get("users", {})
            uid = username[3:] if username.startswith("id:") else None
            identity = {"id": uid, "login": uid} if uid in users else await self._lookup_twitch(username)
            message = template_text(message)
            def change(data):
                data.setdefault("users", {})[identity["id"]] = message
                data.setdefault("user_names", {})[identity["id"]] = identity["login"]
            await self._edit_tools(ctx.guild, "first_message", change)
            await ctx.send("Per-user greeting saved.")
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchfirst.command(name="removeuser")
    async def first_removeuser(self, ctx, username: str):
        try:
            users = (await self.config.guild(ctx.guild).first_message()).get("users", {})
            uid = username[3:] if username.startswith("id:") else None
            identity = {"id": uid} if uid in users else await self._lookup_twitch(username)
            await self._edit_tools(ctx.guild, "first_message", lambda data: data.setdefault("users", {}).pop(identity["id"], None))
            await ctx.send("Per-user greeting removed.")
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @commands.guild_only()
    @staff_only()
    @commands.group(name="twitchstreak", invoke_without_command=True)
    async def twitchstreak(self, ctx):
        await ctx.send_help()

    @twitchstreak.command(name="enabled")
    @staff_only()
    async def streak_enabled(self, ctx, enabled: bool):
        await self._edit_tools(ctx.guild, "streak_settings", lambda data: data.update(enabled=enabled))
        await ctx.send("Stream streak tracking enabled." if enabled else "Stream streak tracking disabled.")

    @twitchstreak.command(name="attendance")
    @staff_only()
    async def streak_attendance(self, ctx, enabled: bool = None):
        """Toggle independent total attendance; use {attendance} in existing messages."""
        if enabled is not None:
            await self._edit_tools(ctx.guild, "streak_settings", lambda data: data.update(attendance_enabled=enabled))
        settings = await self.config.guild(ctx.guild).streak_settings()
        await ctx.send(f"Total attendance tracking: {settings.get('attendance_enabled', False)}. "
                       "Use {attendance} in existing messages. Streak settings and counts are unchanged; "
                       "attendance counts first chat messages per live stream from when enabled, without an extra greeting.")

    @twitchstreak.command(name="greeting")
    async def streak_greeting(self, ctx, enabled: bool):
        """Enable a separate first-message-per-stream streak greeting."""
        await self._edit_tools(ctx.guild, "streak_settings", lambda data: data.update(greeting_enabled=enabled))
        await ctx.send("Streak greetings enabled; streak tracking must also be enabled." if enabled else "Streak greetings disabled. Tracking settings were kept.")

    @twitchstreak.command(name="message")
    async def streak_message(self, ctx, *, message: str = None):
        """View the streak response template, or replace it with new text."""
        if message is None:
            settings = await self.config.guild(ctx.guild).streak_settings()
            text = settings.get("message", "Welcome back, {user}! Your stream streak is {streak}!")
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            message = template_text(message)
            await self._edit_tools(ctx.guild, "streak_settings", lambda data: data.update(message=message))
            await ctx.send("Streak response saved. It is used for streak greetings and !streak; new-viewer greetings were kept.")
        except ValueError as exc:
            await ctx.send(str(exc))

    @twitchstreak.command(name="status")
    async def streak_status(self, ctx):
        cfg = await self.config.guild(ctx.guild).all()
        settings = cfg.get("streak_settings", {})
        viewers = cfg.get("viewer_data", {}).get(cfg["broadcaster_id"], {})
        await ctx.send(f"Streak tracking: {settings.get('enabled', False)} | "
                       f"Total attendance tracking: {settings.get('attendance_enabled', False)} | "
                       f"Per-stream greetings: {settings.get('greeting_enabled', False)} | "
                       f"Break on missed stream: {settings.get('break_on_miss', True)} | "
                       f"Tracked viewers: {sum('streak' in data for data in viewers.values())} | "
                       "View the response with twitchstreak message. New-viewer greetings are configured separately with twitchfirst.",
                       allowed_mentions=discord.AllowedMentions.none())

    @twitchstreak.command(name="breakonmiss")
    @staff_only()
    async def streak_break(self, ctx, enabled: bool):
        await self._edit_tools(ctx.guild, "streak_settings", lambda data: data.update(break_on_miss=enabled))
        await ctx.send("Missed-stream streak policy saved.")

    async def _set_streak(self, ctx, username, value, add=False):
        try:
            identity = await self._lookup_twitch(username)
            if not 0 <= value <= 1000000000:
                raise ValueError("Choose 0-1000000000.")
            info = await self._stream_info(ctx.guild.id)
            if info["stream"]:
                await self._observe_stream(ctx.guild.id, info["stream"])
            async with self._tool_lock(ctx.guild.id):
                group = self.config.guild(ctx.guild)
                cfg = await group.all()
                bid = cfg["broadcaster_id"]
                viewers = await group.viewer_data()
                session = (await group.stream_session()).get(bid, {})
                data = viewers.setdefault(bid, {}).setdefault(identity["id"], {})
                data["streak"] = data.get("streak", 0) + value if add else value
                data["last_session"] = session.get("number", 0)
                await group.viewer_data.set(viewers)
                self.presence_seen = {k: v for k, v in self.presence_seen.items() if not (k[0] == ctx.guild.id and k[3] == identity["id"])}
            await ctx.send(f"{identity['login']} streak is now {data['streak']}.")
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchstreak.command(name="set")
    @staff_only()
    async def streak_set(self, ctx, username: str, value: int):
        await self._set_streak(ctx, username, value)

    @twitchstreak.command(name="add")
    @staff_only()
    async def streak_add(self, ctx, username: str, value: int):
        await self._set_streak(ctx, username, value, add=True)

    @twitchstreak.command(name="view")
    async def streak_view(self, ctx, username: str):
        try:
            identity = await self._lookup_twitch(username)
            cfg = await self.config.guild(ctx.guild).all()
            data = cfg.get("viewer_data", {}).get(cfg["broadcaster_id"], {}).get(identity["id"], {})
            suffix = f" Total streams attended: {data.get('attendance_total', 0)}." if cfg.get("streak_settings", {}).get("attendance_enabled", False) else ""
            await ctx.send(f"{identity['login']}: stream streak {data.get('streak', 0)}." + suffix)
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchstreak.command(name="reset")
    async def streak_reset(self, ctx, username: str):
        """Reset streak and first-message greeting history, preserving total attendance."""
        try:
            identity = await self._lookup_twitch(username)
            async with self._tool_lock(ctx.guild.id):
                group = self.config.guild(ctx.guild)
                cfg = await group.all()
                viewers = cfg.get("viewer_data", {})
                data = viewers.get(cfg["broadcaster_id"], {}).get(identity["id"], {})
                for key in ("streak", "last_session", "streak_greeted_stream", "greeted", "greeted_stream"):
                    data.pop(key, None)
                await group.viewer_data.set(viewers)
                self.presence_seen = {key: value for key, value in self.presence_seen.items()
                                      if not (key[0] == ctx.guild.id and key[3] == identity["id"])}
            await ctx.send("Viewer streak and greeting history reset.")
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchstreak.command(name="forget")
    @staff_only()
    async def streak_forget(self, ctx, username: str):
        try:
            identity = await self._lookup_twitch(username)
            await self._forget_tool_viewer(ctx.guild.id, identity["id"])
            await ctx.send("Streak and first-message data for that Twitch account were removed.")
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))
