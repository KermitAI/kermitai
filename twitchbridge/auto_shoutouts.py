"""Saved per-broadcaster automatic shoutouts, separate from viewer greetings."""
import re
import time

import discord
from redbot.core import commands
from .errors import BridgeError
from .permissions import staff_only
from .policy import template_text, twitch_level, twitch_target

AUTOSO_DEFAULTS = {"enabled": False, "raiders": True, "revision": 0,
    "message": "Go follow {target}! They were recently playing {targetgame}: {targeturl}"}
AUTOSO_COMMANDS = {"addso": "add", "removeso": "remove", "delso": "remove", "listso": "list",
                   "blacklistso": "blacklist", "unblacklistso": "unblacklist", "listblacklistso": "blacklistlist"}


def autoso_settings(cfg):
    return {**AUTOSO_DEFAULTS, **cfg.get("autoso_settings", {})}


def autoso_state(cfg, bid):
    return cfg.get("auto_shoutouts", {}).get(bid, {"users": {}, "blacklist": {}})


def list_pages(names, label):
    if not names:
        return [label + ": empty."]
    pages, page = [], label + ": "
    for name in sorted(names, key=str.casefold):
        token = "@" + name
        if len(page) + len(token) + 2 > 450:
            pages.append(page.rstrip(", "))
            page = label + ": "
        page += token + ", "
    pages.append(page.rstrip(", "))
    return pages


class AutoShoutoutsMixin:
    async def _edit_autoso(self, ctx, **updates):
        async with self._tool_lock(ctx.guild.id):
            group = self.config.guild(ctx.guild)
            cfg = await group.all()
            settings = autoso_settings(cfg)
            settings.update(updates)
            settings["revision"] += 1
            await group.autoso_settings.set(settings)
        self.events_wakeup.set()
        await ctx.send("Auto-shoutout settings saved.")

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchautoso", invoke_without_command=True)
    async def twitchautoso(self, ctx):
        await ctx.send_help()

    @twitchautoso.command(name="enabled")
    async def autoso_enabled(self, ctx, enabled: bool):
        await self._edit_autoso(ctx, enabled=enabled)

    @twitchautoso.command(name="raiders")
    async def autoso_raiders(self, ctx, enabled: bool):
        await self._edit_autoso(ctx, raiders=enabled)

    @twitchautoso.command(name="message")
    async def autoso_message(self, ctx, *, message: str = None):
        if message is None:
            text = autoso_settings(await self.config.guild(ctx.guild).all())["message"]
            for offset in range(0, len(text), 1800):
                await ctx.send(text[offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            message = template_text(message)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self._edit_autoso(ctx, message=message)

    @twitchautoso.command(name="status")
    async def autoso_status(self, ctx):
        cfg = await self.config.guild(ctx.guild).all()
        settings = autoso_settings(cfg)
        state = autoso_state(cfg, cfg["broadcaster_id"])
        await ctx.send(f"Auto shoutouts: {settings['enabled']} | Save raiders: {settings['raiders']} | "
            f"Saved: {len(state['users'])} | Blacklisted: {len(state['blacklist'])}. "
            "Use twitchautoso message to view the template.")

    async def _autoso_action(self, gid, bid, action, target=""):
        cfg = await self.config.guild_from_id(gid).all()
        if not bid or cfg["broadcaster_id"] != bid:
            raise BridgeError("No matching linked Twitch broadcaster.")
        if action in ("list", "blacklistlist"):
            state = autoso_state(cfg, bid)
            names = [v["login"] for v in state["users"].values()] if action == "list" else list(state["blacklist"].values())
            return list_pages(names, "Auto shoutouts" if action == "list" else "Shoutout blacklist")
        identity = await self._lookup_twitch(target)
        uid, login = str(identity["id"]), identity["login"]
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            if cfg["broadcaster_id"] != bid:
                raise BridgeError("The broadcaster changed before the list could be updated.")
            states = cfg.get("auto_shoutouts", {})
            state = states.setdefault(bid, {"users": {}, "blacklist": {}})
            users, blacklist = state["users"], state["blacklist"]
            if action == "add":
                if uid in blacklist:
                    raise ValueError("That account is blacklisted. Unblacklist it before adding it.")
                if uid not in users and len(users) >= 1000:
                    raise ValueError("The saved list can hold 1000 accounts.")
                record = users.setdefault(uid, {})
                record.update(login=login, display_name=identity["display_name"])
                reply = f"@{login} added to automatic shoutouts."
            elif action == "remove":
                if users.pop(uid, None) is None:
                    raise ValueError("That account is not on the saved list.")
                reply = f"@{login} removed. Future raids can add them again; blacklist to prevent that."
            elif action == "blacklist":
                if uid not in blacklist and len(blacklist) >= 1000:
                    raise ValueError("The blacklist can hold 1000 accounts.")
                blacklist[uid] = login
                users.pop(uid, None)
                reply = f"@{login} blacklisted and removed from automatic shoutouts."
            elif action == "unblacklist":
                if blacklist.pop(uid, None) is None:
                    raise ValueError("That account is not blacklisted.")
                reply = f"@{login} unblacklisted. Add them again or wait for a future raid."
            else:
                raise ValueError("Unknown shoutout list action.")
            await group.auto_shoutouts.set(states)
            settings = autoso_settings(cfg)
            settings["revision"] += 1
            await group.autoso_settings.set(settings)
        self.events_wakeup.set()
        return [reply]

    async def _autoso_bulk_action(self, gid, bid, action, targets):
        raw_targets = targets.replace(",", " ").split()
        if not raw_targets:
            raise ValueError("Provide one or more Twitch usernames.")
        if len(raw_targets) > 20:
            raise ValueError("Use at most 20 usernames per command. No accounts were changed.")
        if len(raw_targets) == 1:
            return await self._autoso_action(gid, bid, action, raw_targets[0])
        successes, failures, seen = [], [], set()
        for raw in raw_targets:
            try:
                login = twitch_target(raw)
                if login in seen:
                    continue
                seen.add(login)
                reply = await self._autoso_action(gid, bid, action, login)
                successes.append(reply[0].split()[0].lstrip("@"))
            except (BridgeError, ValueError) as exc:
                failures.append(f"{raw[:30]}: {exc}")
        labels = {"add": "Added", "remove": "Removed", "blacklist": "Blacklisted", "unblacklist": "Unblacklisted"}
        lines = list_pages(successes, labels[action]) if successes else []
        if failures:
            lines.append(f"Skipped/failed: {len(failures)}. Successful changes were kept.")
            lines.extend(line[:450] for line in failures)
        return lines

    async def _autoso_discord(self, ctx, action, target=""):
        cfg = await self.config.guild(ctx.guild).all()
        try:
            for line in await (self._autoso_action(ctx.guild.id, cfg["broadcaster_id"], action, target)
                               if action in ("list", "blacklistlist") else
                               self._autoso_bulk_action(ctx.guild.id, cfg["broadcaster_id"], action, target)):
                await ctx.send(line, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchautoso.command(name="add")
    async def autoso_add(self, ctx, *, username: str):
        await self._autoso_discord(ctx, "add", username)

    @twitchautoso.command(name="remove", aliases=["delete"])
    async def autoso_remove(self, ctx, *, username: str):
        await self._autoso_discord(ctx, "remove", username)

    @twitchautoso.command(name="blacklist")
    async def autoso_blacklist(self, ctx, *, username: str):
        await self._autoso_discord(ctx, "blacklist", username)

    @twitchautoso.command(name="unblacklist")
    async def autoso_unblacklist(self, ctx, *, username: str):
        await self._autoso_discord(ctx, "unblacklist", username)

    @twitchautoso.command(name="list")
    async def autoso_list(self, ctx):
        await self._autoso_discord(ctx, "list")

    @twitchautoso.command(name="blacklistlist")
    async def autoso_blacklistlist(self, ctx):
        await self._autoso_discord(ctx, "blacklistlist")

    async def _autoso_twitch(self, gid, bid, event, name, args):
        action = AUTOSO_COMMANDS[name]
        if action != "list" and twitch_level(event) < 1:
            raise BridgeError("Only moderators and the broadcaster can manage auto-shoutout accounts.")
        cfg = await self.config.guild_from_id(gid).all()
        if not cfg["enabled"] or cfg["broadcaster_id"] != bid:
            raise BridgeError("The Twitch connection is paused or changed.")
        if action in ("list", "blacklistlist"):
            cooldown = (gid, name)
            if time.monotonic() < self.cooldowns.get(cooldown, 0):
                return
            try:
                page = int(args.strip()) if args.strip() else 1
            except ValueError:
                raise ValueError("Use " + name + " [page number].") from None
            pages = await self._autoso_action(gid, bid, action)
            if not 1 <= page <= len(pages):
                raise ValueError(f"Choose a page from 1 to {len(pages)}.")
            self.cooldowns[cooldown] = time.monotonic() + 5
            text = pages[page - 1]
            if len(pages) > 1:
                text += f" | Page {page}/{len(pages)}; use {name} <page>."
            await self._send_twitch(gid, text, expected_broadcaster=bid)
            return
        for line in await self._autoso_bulk_action(gid, bid, action, args.strip()):
            await self._send_twitch(gid, line, expected_broadcaster=bid)

    async def _autoso_raid(self, gid, bid, event):
        if event.get("to_broadcaster_user_id") != bid:
            return
        uid, login = event.get("from_broadcaster_user_id"), event.get("from_broadcaster_user_login", "")
        if not uid or not re.fullmatch(r"[a-zA-Z0-9_]{1,25}", login):
            return
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            settings = autoso_settings(cfg)
            if not cfg["enabled"] or cfg["broadcaster_id"] != bid or not settings["enabled"] or not settings["raiders"]:
                return
            states = cfg.get("auto_shoutouts", {})
            state = states.setdefault(bid, {"users": {}, "blacklist": {}})
            if uid in state["blacklist"] or (uid not in state["users"] and len(state["users"]) >= 1000):
                return
            state["users"].setdefault(uid, {}).update(login=login, display_name=event.get("from_broadcaster_user_name", login))
            await group.auto_shoutouts.set(states)

    def _autoso_allowed(self, cfg, payload):
        settings = autoso_settings(cfg)
        state = autoso_state(cfg, payload["broadcaster_id"])
        uid = payload.get("twitch_id")
        return (settings["enabled"] and settings["revision"] == payload.get("autoso_revision")
                and uid in state["users"] and uid not in state["blacklist"])

    async def _record_autoso(self, gid, bid, event):
        cfg = await self.config.guild_from_id(gid).all()
        settings = autoso_settings(cfg)
        uid = event.get("chatter_user_id")
        state = autoso_state(cfg, bid)
        if (not cfg["enabled"] or cfg["broadcaster_id"] != bid or not settings["enabled"]
                or uid not in state["users"] or uid in state["blacklist"]):
            return
        info = await self._stream_info(gid)
        if info["broadcaster_id"] != bid or not info["stream"]:
            return
        session = info["stream"]["id"]
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            current = autoso_settings(cfg)
            if not cfg["enabled"] or cfg["broadcaster_id"] != bid or current != settings:
                return
            states = cfg.get("auto_shoutouts", {})
            state = states.get(bid, {"users": {}, "blacklist": {}})
            record = state["users"].get(uid)
            if record is None or uid in state["blacklist"] or record.get("last_stream") == session:
                return
            login = event.get("chatter_user_login", record["login"])
            identity = {"id": uid, "login": login, "display_name": event.get("chatter_user_name", record.get("display_name", login))}
            record.update(last_stream=session, login=login, display_name=identity["display_name"])
            await group.auto_shoutouts.set(states)
        self._enqueue_tool(gid, bid, "autoso", "autoshoutout", settings["message"], user=identity["display_name"],
            args=login, twitch_id=uid, login=login, target_identity=identity, session=session,
            revision=cfg.get("automation_revision", 0), autoso_revision=settings["revision"], priority=1)
