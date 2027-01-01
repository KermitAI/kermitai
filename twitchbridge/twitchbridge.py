"""Owner-managed Twitch chat, shared commands and announcements."""
import asyncio
import contextlib
import copy
import math
import time
from collections import OrderedDict

import aiohttp
import discord
from redbot.core import Config, commands

from .policy import (RecentMessages, log_line, login_name, reconnect_url, command_name,
                     chat_text, template_text, render_response, PUBLIC_COMMAND_LIST, public_command_pages, parse_command, twitch_level, command_allowed, resolve_custom_command)
from .response_tools import DEFAULT_COOLDOWN_MESSAGE
from .errors import BridgeError
from .permissions import staff_only
from .community import CommunityMixin, ROLE_SCOPES, DEFAULT_SHOUTOUT
from .scopes import BOT_SCOPES, BROADCASTER_SCOPES
from .events import ChannelEventsMixin, EVENT_DEFAULTS
from .stream_tools import StreamToolsMixin, FIRST_DEFAULTS, STREAK_DEFAULTS
from .ads import AD_DEFAULTS, warning_deadline
from .channel_edit import ChannelEditMixin, CHANNEL_COMMANDS
from .global_commands import GlobalCommandsMixin
from .command_destinations import CommandDestinationsMixin, parse_destination, destination_label
from .global_triggers import GlobalTriggersMixin
from .auto_shoutouts import AutoShoutoutsMixin, AUTOSO_DEFAULTS, AUTOSO_COMMANDS
from .quotes import QuotesMixin, QUOTE_DEFAULTS
from .personal_tools import PersonalToolsMixin, OWNER_GREETING, COUNTDOWN_DEFAULTS

BASE = "https://api.twitch.tv/helix/"
AUTH = "https://id.twitch.tv/oauth2/"
SOCKET = "wss://eventsub.wss.twitch.tv/ws"
SCOPES = " ".join(sorted(BOT_SCOPES))


class TwitchBridge(CommandDestinationsMixin, AutoShoutoutsMixin, GlobalTriggersMixin, PersonalToolsMixin, QuotesMixin, GlobalCommandsMixin, ChannelEditMixin, StreamToolsMixin, ChannelEventsMixin, CommunityMixin, commands.Cog):
    """Connect Twitch broadcasters to Discord servers (bot owner only)."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=981376420016, force_registration=True)
        self.config.register_global(bot_auth={}, global_commands={}, global_triggers={}, owner_twitch={}, owner_greeting=copy.deepcopy(OWNER_GREETING))
        self.config.register_guild(broadcaster="", broadcaster_id="", broadcaster_auth={},
                                   chatlog=None, enabled=False, custom_commands={},
                                   announcements=None, command_prefix="!", announcement_color="primary",
                                   member_links={}, role_mappings={}, role_auth={}, roles_enabled=False,
                                   managed_roles={}, shoutout_message=DEFAULT_SHOUTOUT, shoutout_cooldown=60,
                                   link_panel={}, link_panel_label="Link Twitch account",
                                   link_panel_text="Link your Twitch account to receive your server roles.",
                                   channel_events=copy.deepcopy(EVENT_DEFAULTS), automation_revision=0,
                                   autoso_settings=copy.deepcopy(AUTOSO_DEFAULTS), auto_shoutouts={}, stream_timer_notices={}, countdown_settings=copy.deepcopy(COUNTDOWN_DEFAULTS), quote_settings=copy.deepcopy(QUOTE_DEFAULTS), timers={}, chat_triggers={}, response_counters={}, game_counters=[], todo_items=[], todo_permission="moderator",
                                   ad_settings=copy.deepcopy(AD_DEFAULTS), ad_notices={}, ad_break={}, ad_warning_pause_until=0,
                                   first_message=copy.deepcopy(FIRST_DEFAULTS), streak_settings=copy.deepcopy(STREAK_DEFAULTS),
                                   stream_session={}, viewer_data={})
        self._init_personal_tools()
        self.http = None
        self.runner = None
        self.sender = None
        self.auth_tasks = {}
        self.token_lock = asyncio.Lock()
        self.settings_lock = asyncio.Lock()
        self.restart_lock = asyncio.Lock()
        self.queue = asyncio.Queue(maxsize=2000)
        self.seen = RecentMessages()
        self.status = "Not connected"
        self.delivery_status = "No messages delivered yet"
        self.dropped = 0
        self.closing = False
        self.command_queue = asyncio.Queue(maxsize=100)
        self.command_worker = None
        self.command_status = "No commands sent yet"
        self.command_dropped = 0
        self.command_locks = {}
        self.cooldowns = OrderedDict()
        self.send_lock = asyncio.Lock()
        self.last_send = 0.0
        self.pending_links = {}
        self.link_attempts = {}
        self.role_worker = None
        self.role_status = {}
        self.shoutout_cooldowns = {}
        self.link_views = {}
        self.link_modals = set()
        self.member_auth_tasks = {}
        self.pending_device_links = {}
        self.link_generation = {}
        self.role_wakeup = asyncio.Event()
        self._init_channel_events()
        self._init_stream_tools()

    async def cog_load(self):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        await self._restore_link_panels()
        self.sender = asyncio.create_task(self._deliver())
        self.command_worker = asyncio.create_task(self._command_loop())
        self.runner = asyncio.create_task(self._run())
        self.role_worker = asyncio.create_task(self._role_loop())
        self.event_sender = asyncio.create_task(self._event_sender_loop())
        self.event_supervisor = asyncio.create_task(self._event_supervisor_loop())
        self.tool_sender = asyncio.create_task(self._tool_send_loop())
        self.tool_chat_worker = asyncio.create_task(self._tool_chat_loop())
        self.tool_monitor = asyncio.create_task(self._tool_monitor_loop())
        self.tool_ticker = asyncio.create_task(self._tool_tick_loop())

    async def cog_unload(self):
        self.closing = True
        for view in self.link_views.values():
            view.stop()
        for modal in list(self.link_modals):
            modal.stop()
        tasks = [self.runner, self.sender, self.command_worker, self.role_worker, self.event_sender, self.event_supervisor, self.tool_sender, self.tool_chat_worker, self.tool_monitor, self.tool_ticker,
                 *self.event_tasks.values(), *self.auth_tasks.values(), *self.member_auth_tasks.values(),
                 *(item["task"] for item in self.pending_countdowns.values())]
        for task in tasks:
            if task:
                task.cancel()
        await asyncio.gather(*(t for t in tasks if t), return_exceptions=True)
        if self.http:
            await self.http.close()

    async def red_delete_data_for_user(self, *, requester, user_id):
        for guild_id in await self.config.all_guilds():
            cfg = await self.config.guild_from_id(guild_id).all()
            link = cfg.get("member_links", {}).get(str(user_id))
            if link and (cfg.get("viewer_data") or cfg.get("first_message", {}).get("users")):
                await self._forget_tool_viewer(guild_id, link["twitch_id"])
            await self._unlink_member(guild_id, user_id)
            async with self.settings_lock:
                group = self.config.guild_from_id(guild_id)
                managed = await group.managed_roles()
                managed.pop(str(user_id), None)
                await group.managed_roles.set(managed)
        self.link_attempts = {k: v for k, v in self.link_attempts.items() if k[1] != user_id}
        self.link_generation = {k: v for k, v in self.link_generation.items() if k[1] != user_id}
        for modal in list(getattr(self, "link_modals", set())):
            if modal.user_id == user_id:
                modal.stop()
                self.link_modals.discard(modal)

    async def _request(self, method, url, **kwargs):
        try:
            async with self.http.request(method, url, **kwargs) as response:
                if response.status == 204 or response.content_length == 0:
                    return response.status, {}
                data = await response.json(content_type=None)
                return response.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise BridgeError("Twitch could not be reached. Retrying may help.") from None

    async def _client_id(self):
        tokens = await self.bot.get_shared_api_tokens("twitchbridge")
        client_id = tokens.get("client_id", "").strip()
        if not client_id:
            raise BridgeError("Configure the Twitch application client ID first; see the cog README.")
        return client_id

    async def _token(self):
        async with self.token_lock:
            auth = await self.config.bot_auth()
            client_id = await self._client_id()
            if not auth or auth.get("client_id") != client_id:
                raise BridgeError("Authorize the bot account with twitchset authbot.")
            if auth["expires_at"] < time.time() + 120:
                code, data = await self._request("POST", AUTH + "token", data={
                    "client_id": client_id, "grant_type": "refresh_token",
                    "refresh_token": auth["refresh_token"],
                })
                if code != 200:
                    raise BridgeError("Bot authorization expired or was revoked; run twitchset authbot.")
                auth.update(access_token=data["access_token"],
                            refresh_token=data["refresh_token"],
                            expires_at=time.time() + data["expires_in"], validated_at=0)
                # Save rotated refresh tokens before another refresh can occur.
                await self.config.bot_auth.set(auth)
            if time.time() - auth.get("validated_at", 0) >= 3600:
                code, data = await self._request("GET", AUTH + "validate", headers={
                    "Authorization": "OAuth " + auth["access_token"],
                })
                if (code != 200 or data.get("client_id") != client_id
                        or data.get("user_id") != auth["user_id"]
                        or "user:read:chat" not in data.get("scopes", [])):
                    raise BridgeError("Bot authorization is invalid; run twitchset authbot.")
                auth["scopes"] = data.get("scopes", [])
                auth["validated_at"] = time.time()
                await self.config.bot_auth.set(auth)
            return client_id, auth

    async def _restart(self):
        async with self.restart_lock:
            if self.runner:
                self.runner.cancel()
                await asyncio.gather(self.runner, return_exceptions=True)
            if not self.closing:
                self.runner = asyncio.create_task(self._run())

    async def _authorize(self, user, guild_id=None, expected=None, purpose="base"):
        """Approval link and completion messages only go to the initiating owner."""
        try:
            client_id = await self._client_id()
            requested_scopes = SCOPES if guild_id is None else " ".join(sorted(BROADCASTER_SCOPES))
            if purpose == "roles":
                cfg = await self.config.guild_from_id(guild_id).all()
                if not cfg["broadcaster_id"]:
                    raise BridgeError("Verify this server's broadcaster with twitchset authorize first.")
                requested_scopes = " ".join(sorted(BROADCASTER_SCOPES))
            code, device = await self._request("POST", AUTH + "device", data={
                "client_id": client_id, "scopes": requested_scopes,
            })
            if code != 200:
                raise BridgeError("Device authorization failed. Check the public Twitch application client ID.")
            await user.send(
                f"Authorize **{expected or 'the bot account'}** on Twitch. "
                f"Check the signed-in account before approving.\n{device['verification_uri']}\n"
                f"Code: `{device['user_code']}`. This expires shortly. Do not share this link."
            )
            interval = max(1, device["interval"])
            deadline = time.monotonic() + device["expires_in"]
            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                code, data = await self._request("POST", AUTH + "token", data={
                    "client_id": client_id, "device_code": device["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code", "scopes": requested_scopes,
                })
                if code == 200:
                    break
                message = data.get("message", data.get("error", ""))
                if message == "authorization_pending":
                    continue
                if message == "slow_down":
                    interval += 5
                    continue
                raise BridgeError("Twitch authorization was denied or expired. Start again when ready.")
            else:
                raise BridgeError("Twitch approval expired; start authorization again.")
            token_data = data
            code, identity = await self._request("GET", AUTH + "validate", headers={
                "Authorization": "OAuth " + token_data["access_token"],
            })
            if (code != 200 or identity.get("client_id") != client_id
                    or not set(requested_scopes.split()).issubset(identity.get("scopes", []))):
                raise BridgeError("Twitch could not verify this authorization.")
            if expected and identity.get("login", "").lower() != expected:
                raise BridgeError("The approved Twitch account did not match the configured broadcaster. Nothing was linked.")
            auth = {"client_id": client_id, "user_id": identity["user_id"],
                    "login": identity["login"], "access_token": token_data["access_token"],
                    "refresh_token": token_data["refresh_token"],
                    "expires_at": time.time() + token_data["expires_in"],
                    "validated_at": time.time(), "scopes": identity.get("scopes", [])}
            async with self.settings_lock:
                if guild_id is None:
                    async with self.token_lock:
                        await self.config.bot_auth.set(auth)
                else:
                    group = self.config.guild_from_id(guild_id)
                    settings = await group.all()
                    if settings["broadcaster"] != expected:
                        raise BridgeError("Server settings changed during approval; authorize again.")
                    for other_id, other in (await self.config.all_guilds()).items():
                        if other_id != guild_id and other["broadcaster_id"] == identity["user_id"]:
                            raise BridgeError("This broadcaster is already linked to another server.")
                    if purpose == "roles":
                        if settings["broadcaster_id"] != identity["user_id"]:
                            raise BridgeError("Broadcaster changed during role approval. Authorize again.")
                        await group.role_auth.set(auth)
                    else:
                        await group.broadcaster_id.set(identity["user_id"])
                        await group.broadcaster_auth.set({"client_id": client_id, "login": identity["login"]})
                        # One broadcaster approval covers all existing role mappings
                        # and the deferred redemption integration.
                        await group.role_auth.set(auth)
            await self._restart()
            if getattr(self, "events_wakeup", None) is not None:
                self.events_wakeup.set()
            await user.send(f"Twitch account `{identity['login']}` verified. Run `twitchset status` in the server.")
        except (BridgeError, discord.HTTPException) as exc:
            with contextlib.suppress(discord.HTTPException):
                await user.send(str(exc) if isinstance(exc, BridgeError) else "Enable DMs and retry authorization.")
        except (KeyError, TypeError):
            with contextlib.suppress(discord.HTTPException):
                await user.send("Twitch returned an unexpected authorization response; retry later.")

    async def _run(self):
        await self.bot.wait_until_red_ready()
        delay = 2
        while not self.closing:
            try:
                settings = await self.config.all_guilds()
                client_id = await self._client_id()
                routes = {str(gid): cfg for gid, cfg in settings.items()
                          if cfg["enabled"] and cfg["broadcaster_id"]
                          and cfg["broadcaster_auth"].get("client_id") == client_id
                          and self.bot.get_guild(gid) is not None}
                if not routes:
                    self.status = "Waiting for an authorized broadcaster and enabled setting"
                    return
                client_id, auth = await self._token()
                self.status = "Connecting"
                await self._listen(routes, client_id, auth)
                delay = 2
            except asyncio.CancelledError:
                raise
            except BridgeError as exc:
                self.status = str(exc)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
                self.status = "Connection interrupted; retrying"
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def _listen(self, routes, client_id, auth):
        ws = None
        replacement = None
        try:
            ws = await self.http.ws_connect(SOCKET, autoping=True)
            welcome = await ws.receive_json(timeout=15)
            session = welcome["payload"]["session"]
            if welcome["metadata"]["message_type"] != "session_welcome":
                raise BridgeError("Twitch did not send a welcome message.")
            timeout = session.get("keepalive_timeout_seconds") or 10
            for cfg in routes.values():
                code, _ = await self._request("POST", BASE + "eventsub/subscriptions", headers={
                    "Client-Id": client_id, "Authorization": "Bearer " + auth["access_token"],
                }, json={"type": "channel.chat.message", "version": "1", "condition": {
                    "broadcaster_user_id": cfg["broadcaster_id"], "user_id": auth["user_id"],
                }, "transport": {"method": "websocket", "session_id": session["id"]}})
                if code != 202:
                    raise BridgeError(f"Twitch refused a chat subscription (HTTP {code}); check bot authorization.")
            self.status = f"Connected to {len(routes)} Twitch channel(s)"
            while True:
                message = await ws.receive_json(timeout=timeout + 5)
                kind = message["metadata"]["message_type"]
                if kind == "session_reconnect":
                    url = reconnect_url(message["payload"]["session"]["reconnect_url"])
                    # Keep the old connection alive until Twitch welcomes its replacement.
                    replacement = await self.http.ws_connect(url, autoping=True)
                    welcome = await replacement.receive_json(timeout=15)
                    if welcome["metadata"]["message_type"] != "session_welcome":
                        raise BridgeError("Twitch reconnect failed.")
                    timeout = welcome["payload"]["session"].get("keepalive_timeout_seconds") or timeout
                    await ws.close()
                    ws, replacement = replacement, None
                    # Subscriptions transfer; do not create duplicates on a handoff.
                elif kind == "revocation":
                    raise BridgeError("A Twitch subscription was revoked; check authorization.")
                elif kind == "notification":
                    self._notification(message, routes, auth["user_id"])
                # Validate at least hourly, including on quiet channels.
                await self._token()
        finally:
            if replacement is not None:
                await replacement.close()
            if ws is not None:
                await ws.close()

    def _notification(self, message, routes, bot_id):
        payload = message["payload"]
        subscription = payload.get("subscription", {})
        if subscription.get("type") != "channel.chat.message":
            return
        event = payload["event"]
        condition = subscription.get("condition", {})
        if (condition.get("user_id") != bot_id
                or condition.get("broadcaster_user_id") != event.get("broadcaster_user_id")):
            return
        if not self.seen.accept(event.get("message_id")):
            return
        for gid, cfg in routes.items():
            if cfg["broadcaster_id"] != event.get("broadcaster_user_id"):
                continue
            parsed = parse_command(event.get("message", {}).get("text", ""), cfg.get("command_prefix", "!"))
            log_event = event
            if parsed and parsed[0] == "link":
                log_event = dict(event, message={"text": "[account verification code hidden]"})
            if cfg.get("chatlog"):
                item = (int(gid), cfg["broadcaster_id"], cfg["chatlog"],
                        log_line(log_event, message["metadata"].get("message_timestamp", "")))
                try:
                    self.queue.put_nowait(item)
                except asyncio.QueueFull:
                    self.dropped += 1
            # Log bot messages, but never execute them as commands. Shared-chat
            # messages originating in another channel must not trigger commands.
            if event.get("chatter_user_id") == bot_id and (not parsed or parsed[0] != "link"):
                continue
            if event.get("source_broadcaster_user_id") not in (None, "", cfg["broadcaster_id"]):
                continue
            if getattr(self, "tool_chat_queue", None) is not None and event.get("chatter_user_id") != bot_id:
                try:
                    self.tool_chat_queue.put_nowait((int(gid), cfg["broadcaster_id"], event))
                except asyncio.QueueFull:
                    self.tool_dropped += 1
            parsed = parse_command(event.get("message", {}).get("text", ""), cfg.get("command_prefix", "!"))
            if parsed:
                try:
                    self.command_queue.put_nowait((int(gid), cfg["broadcaster_id"], event))
                except asyncio.QueueFull:
                    self.command_dropped += 1

    async def _deliver(self):
        while True:
            guild_id, broadcaster_id, channel_id, content = await self.queue.get()
            try:
                # Recheck settings so queued logs cannot leak into a stale destination.
                cfg = await self.config.guild_from_id(guild_id).all()
                if not cfg["enabled"] or cfg["chatlog"] != channel_id or cfg["broadcaster_id"] != broadcaster_id:
                    continue
                guild = self.bot.get_guild(guild_id)
                channel = guild.get_channel(channel_id) if guild else None
                if not isinstance(channel, discord.TextChannel):
                    self.dropped += 1
                    self.delivery_status = "Log channel unavailable"
                    continue
                await channel.send(content, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
                self.delivery_status = "Last message delivered successfully"
            except discord.HTTPException:
                self.dropped += 1
                self.delivery_status = "Discord delivery failed; check channel permissions"
            finally:
                self.queue.task_done()

    @commands.is_owner()
    @commands.guild_only()
    @commands.group(name="twitchset", invoke_without_command=True)
    async def twitchset(self, ctx):
        """Owner-only Twitch setup. Authorization links arrive by DM."""
        await ctx.send_help()

    @twitchset.command(name="ownergreeting")
    async def owner_greeting_enabled(self, ctx, enabled: bool = None):
        settings = {**OWNER_GREETING, **await self.config.owner_greeting()}
        if enabled is not None:
            if enabled and not (await self.config.owner_twitch()).get("user_id"):
                await ctx.send("Configure twitchset owneraccount first.")
                return
            settings["enabled"] = enabled
            await self.config.owner_greeting.set(settings)
        await ctx.send(f"Personal owner greeting enabled: {settings['enabled']}. Triggers on your first message per live stream.")

    @twitchset.command(name="ownergreetingmessage")
    async def owner_greeting_message(self, ctx, *, message: str = None):
        settings = {**OWNER_GREETING, **await self.config.owner_greeting()}
        if message is None:
            for offset in range(0, len(settings["message"]), 1800):
                await ctx.send(settings["message"][offset:offset + 1800], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        try:
            settings["message"] = template_text(message)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self.config.owner_greeting.set(settings)
        await ctx.send("Personal owner greeting message saved for all linked streams.")

    @twitchset.command(name="owneraccount")
    @commands.is_owner()
    async def owner_account(self, ctx, username: str = None):
        """Set/show the single global Twitch account allowed to use owner commands."""
        if username is None:
            owner = await self.config.owner_twitch()
            text = (f"Owner Twitch account: @{owner['login']} (ID {owner['user_id']})."
                    if owner else "No owner Twitch account configured. Owner-only Twitch commands are blocked.")
            await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            identity = await self._lookup_twitch(username)
            if not str(identity.get("id", "")).isdigit():
                raise BridgeError("Twitch did not return a valid account ID.")
            async with self.settings_lock:
                await self.config.owner_twitch.set({"user_id": str(identity["id"]), "login": identity["login"]})
            await ctx.send(f"Owner Twitch account set to @{identity['login']} (ID {identity['id']}) across all linked streams.",
                           allowed_mentions=discord.AllowedMentions.none())
        except (BridgeError, ValueError) as exc:
            await ctx.send(str(exc))

    @twitchset.command(name="clearowneraccount")
    @commands.is_owner()
    async def clear_owner_account(self, ctx):
        async with self.settings_lock:
            await self.config.owner_twitch.set({})
        await ctx.send("Owner Twitch account cleared. Owner-only Twitch commands are now blocked.")

    @twitchset.command(name="link")
    async def link(self, ctx, broadcaster: str):
        """Select a broadcaster; ownership must still be authorized."""
        try:
            broadcaster = login_name(broadcaster)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        async with self.settings_lock:
            task = self.auth_tasks.get(ctx.guild.id)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            group = self.config.guild(ctx.guild)
            await self._invalidate_events_locked(group)
            await self._invalidate_tools_locked(group)
            await self._cleanup_roles_locked(ctx.guild, all_roles=True)
            await group.roles_enabled.set(False)
            await group.role_auth.set({})
            self.pending_links = {k: v for k, v in self.pending_links.items() if k[0] != ctx.guild.id}
            await group.broadcaster.set(broadcaster)
            await group.ad_warning_pause_until.set(0)
            self.ad_cache.pop(ctx.guild.id, None)
            self.ad_pause_until.pop(ctx.guild.id, None)
            await group.broadcaster_id.set("")
            await group.broadcaster_auth.set({})
            await group.enabled.set(False)
        await self._restart()
        await ctx.send(f"Broadcaster `{broadcaster}` selected. Run `{ctx.clean_prefix}twitchset authorize` to verify ownership.")

    async def _start_auth(self, ctx, key, expected=None, purpose="base"):
        task = self.auth_tasks.get(key)
        if task and not task.done():
            await ctx.send("Authorization is already pending; check your DMs.")
            return
        try:
            await self._client_id()
            await ctx.author.send("Starting Twitch authorization. The next message contains a private approval link.")
        except BridgeError as exc:
            await ctx.send(str(exc))
            return
        except discord.HTTPException:
            await ctx.send("Enable DMs from me, then retry. No approval link was posted here.")
            return
        self.auth_tasks[key] = asyncio.create_task(self._authorize(ctx.author, key, expected, purpose=purpose))
        await ctx.send("Check your DMs for the Twitch approval link.")

    @twitchset.command(name="authbot")
    async def authbot(self, ctx):
        """Authorize the dedicated Twitch bot account through a private link."""
        await self._start_auth(ctx, None)

    @twitchset.command(name="authorize")
    async def authorize(self, ctx):
        """Prove ownership of the selected broadcaster account."""
        expected = await self.config.guild(ctx.guild).broadcaster()
        if not expected:
            await ctx.send("Select a broadcaster with twitchset link first.")
            return
        await self._start_auth(ctx, ctx.guild.id, expected)

    @twitchset.command(name="chatlog")
    async def chatlog(self, ctx, channel: discord.TextChannel):
        """Choose this server's destination for Twitch chat logs."""
        if channel.guild.id != ctx.guild.id:
            await ctx.send("Choose a text channel in this server.")
            return
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.view_channel or not perms.send_messages:
            await ctx.send("I need View Channel and Send Messages in that channel.")
            return
        await self.config.guild(ctx.guild).chatlog.set(channel.id)
        await self._restart()
        await ctx.send("Twitch chat-log channel saved.")

    @twitchset.command(name="enabled")
    async def enabled(self, ctx, enabled: bool):
        """Start or pause chat logging and custom commands for this server."""
        cfg = await self.config.guild(ctx.guild).all()
        if enabled and not cfg["broadcaster_id"]:
            await ctx.send("Authorize the broadcaster first.")
            return
        async with self.settings_lock:
            await self._invalidate_events_locked(self.config.guild(ctx.guild))
            await self._invalidate_tools_locked(self.config.guild(ctx.guild))
            await self.config.guild(ctx.guild).enabled.set(enabled)
        await self._restart()
        await ctx.send("Twitch integration enabled." if enabled else "Twitch integration paused.")

    @twitchset.command(name="disconnect")
    async def disconnect(self, ctx):
        """Remove this server's Twitch mapping and log destination."""
        task = self.auth_tasks.get(ctx.guild.id)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.settings_lock:
            await self._cleanup_roles_locked(ctx.guild, all_roles=True)
            group = self.config.guild(ctx.guild)
            await self._invalidate_events_locked(group)
            await self._invalidate_tools_locked(group)
            await group.roles_enabled.set(False)
            await group.role_auth.set({})
            self.pending_links = {k: v for k, v in self.pending_links.items() if k[0] != ctx.guild.id}
            await group.enabled.set(False)
            await group.broadcaster.set("")
            await group.broadcaster_id.set("")
            await group.broadcaster_auth.set({})
            await group.chatlog.set(None)
        await self._restart()
        await ctx.send("This server's Twitch connection was removed. Custom commands and existing Discord logs remain.")

    @twitchset.command(name="forgetbot")
    async def forgetbot(self, ctx):
        """Forget the bot token globally, stopping logging for every server."""
        task = self.auth_tasks.get(None)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.token_lock:
            await self.config.bot_auth.set({})
        await self._restart()
        await ctx.send("Bot authorization forgotten for all servers. You may also revoke the app in Twitch Connections.")

    @twitchset.command(name="status")
    async def connection_status(self, ctx):
        """Show connection and delivery health without displaying credentials."""
        cfg = await self.config.guild(ctx.guild).all()
        auth = await self.config.bot_auth()
        await ctx.send(
            f"Broadcaster: {cfg['broadcaster'] or 'not selected'} | Verified: {bool(cfg['broadcaster_id'])}\n"
            f"Bot account: {auth.get('login', 'not authorized')} | Enabled: {cfg['enabled']}\n"
            f"Chat-log channel: {cfg['chatlog'] or 'not configured'}\n"
            f"Connection: {self.status}\nDelivery: {self.delivery_status}\n"
            f"Queued logs: {self.queue.qsize()} | Dropped logs: {self.dropped}\n"
            f"Commands: {self.command_status} | Queue: {self.command_queue.qsize()} | Dropped: {self.command_dropped}\n"
            f"Chat writing authorized: {'user:write:chat' in auth.get('scopes', [])}\n"
            f"Announcements authorized: {'moderator:manage:announcements' in auth.get('scopes', [])}\n"
            f"Stream tools: {self.tool_status.get(ctx.guild.id, 'No recent automation')} | Queued: {self.tool_queue.qsize()} | Dropped: {self.tool_dropped}",
            allowed_mentions=discord.AllowedMentions.none(),
        )


    def _command_lock(self, guild_id):
        return self.command_locks.setdefault(guild_id, asyncio.Lock())

    async def _command_audience_allowed(self, guild_id, record, level, twitch_id, badges):
        allowed_users = record.get("allowed_users", [])
        if allowed_users and str(twitch_id) not in {entry["id"] for entry in allowed_users}:
            return False
        selected = record.get("permissions")
        if not selected:
            return True
        roles = {badge.get("set_id") for badge in badges or []}
        if level >= 2:
            roles.add("broadcaster")
        if level >= 1:
            roles.add("moderator")
        if "lead_moderator" in roles:
            roles.add("leadmod")
        if "founder" in roles:
            roles.add("subscriber")
        if "everyone" in selected or roles.intersection(selected):
            return True
        if "follower" in selected and twitch_id:
            try:
                return await self._followage(guild_id, twitch_id) != "Not following this channel"
            except (BridgeError, ValueError):
                return False
        return False

    async def _prepare_command(self, guild_id, name, args, platform, level, user, broadcaster_id=None, twitch_id=None, twitch_login=None, discord_owner=False, with_route=False, badges=None):
        async with self._command_lock(guild_id):
            cfg = await self.config.guild_from_id(guild_id).all()
            if not cfg["enabled"] or (broadcaster_id is not None and cfg["broadcaster_id"] != broadcaster_id):
                return None
            requested_name = name
            name, record = resolve_custom_command(cfg.get("custom_commands", {}), name)
            scope = "local"
            if record is None and platform == "twitch":
                name, record = resolve_custom_command(await self._global_records(), requested_name)
                scope = "global"
            is_owner = False
            if record and record.get("permission") == "owner":
                if platform == "twitch":
                    owner = await self.config.owner_twitch()
                    is_owner = bool(twitch_id and owner.get("user_id") and str(twitch_id) == str(owner["user_id"]))
                elif platform == "discord":
                    is_owner = discord_owner
            permission_record = record
            if record and platform == "twitch" and record.get("permissions") and record.get("permission") != "owner":
                permission_record = dict(record, permission="everyone")
            if not record or not command_allowed(permission_record, platform, level, is_owner=is_owner):
                return None
            if platform == "twitch" and not await self._command_audience_allowed(guild_id, record, level, twitch_id, badges):
                return None
            key = (guild_id, "global:" + name if scope == "global" else name)
            now = time.monotonic()
            if now < self.cooldowns.get(key, 0):
                if platform == "twitch" and with_route:
                    remaining = max(1, math.ceil(self.cooldowns[key] - now))
                    prefix = cfg.get("command_prefix", "!")
                    try:
                        text = await self._render_cooldown_message(guild_id, record, name, requested_name,
                            args, user, remaining, prefix, twitch_id, twitch_login)
                    except (BridgeError, ValueError):
                        unit = "second" if remaining == 1 else "seconds"
                        text = f"{prefix}{requested_name} is on cooldown. Try again in {remaining} {unit}."
                    return {"text": text, "canonical": name, "requested_name": requested_name,
                            "scope": scope, "record": copy.deepcopy(record),
                            "broadcaster_id": cfg["broadcaster_id"], "cooldown_notice": True}
                return None
            text = await self._render_shared(guild_id, record["response"], user=user, args=args, source=name, twitch_id=twitch_id, login=twitch_login)
            self.cooldowns[key] = now + record.get("cooldown", 5)
            # Discard only expired entries; active cooldowns must not be evicted.
            for old in list(self.cooldowns):
                if self.cooldowns[old] <= now:
                    self.cooldowns.pop(old, None)
            if with_route:
                return {"text": text, "canonical": name, "requested_name": requested_name, "scope": scope,
                        "record": copy.deepcopy(record), "broadcaster_id": cfg["broadcaster_id"]}
            return text

    async def _send_twitch(self, guild_id, text, expected_broadcaster=None, *, announcement=False, event_guard=None, automation_guard=None, countdown_guard=None):
        text = chat_text(text)
        # Stay below the normal 20 messages/30 sec chat limit across all channels.
        async with self.send_lock:
            await asyncio.sleep(max(0, self.last_send + 2.1 - time.monotonic()))
            cfg = await self.config.guild_from_id(guild_id).all()
            if not cfg["enabled"] or not cfg["broadcaster_id"]:
                raise BridgeError("The Twitch connection is paused or not configured.")
            if expected_broadcaster is not None and cfg["broadcaster_id"] != expected_broadcaster:
                raise BridgeError("The broadcaster changed before this message could be sent.")
            if event_guard is not None:
                if not self._event_delivery_allowed(cfg, *event_guard):
                    raise BridgeError("This queued event was paused, reconfigured, or expired before delivery.")
                guild = self.bot.get_guild(guild_id)
                if guild is None or await self.bot.cog_disabled_in_guild(self, guild):
                    raise BridgeError("Channel events are disabled in this Discord server.")
            if automation_guard is not None and not self._tool_guard_allowed(cfg, automation_guard):
                raise BridgeError("This queued automation was paused, changed or expired.")
            client_id, auth = await self._token()
            if automation_guard is not None:
                cfg = await self.config.guild_from_id(guild_id).all()
                if not self._tool_guard_allowed(cfg, automation_guard):
                    raise BridgeError("This automation changed before delivery.")
            if event_guard is not None:
                # Token refresh can yield while an owner reconfigures this channel.
                cfg = await self.config.guild_from_id(guild_id).all()
                if cfg["broadcaster_id"] != expected_broadcaster or not self._event_delivery_allowed(cfg, *event_guard):
                    raise BridgeError("This event's settings changed before it could be sent.")
            if automation_guard is not None and automation_guard.get("kind") == "owner_greeting":
                if not await self._owner_greeting_allowed(automation_guard):
                    raise BridgeError("Owner greeting settings changed before delivery.")
            if automation_guard is not None and automation_guard.get("kind") == "global_trigger":
                if not await self._global_trigger_allowed(automation_guard):
                    raise BridgeError("This global trigger changed before delivery.")
            if countdown_guard is not None:
                cfg = await self.config.guild_from_id(guild_id).all()
                if not cfg["enabled"] or cfg["broadcaster_id"] != expected_broadcaster:
                    raise BridgeError("The countdown destination changed before delivery.")
                key = (guild_id, countdown_guard["id"])
                if (self.pending_countdowns.get(key) is not countdown_guard
                        or not cfg.get("countdown_settings", {}).get("enabled", True)):
                    raise BridgeError("Countdown was cancelled or disabled before delivery.")
            if cfg["broadcaster_auth"].get("client_id") != client_id:
                raise BridgeError("Authorize the broadcaster for this application first.")
            if (automation_guard is not None and automation_guard.get("kind") == "ad"
                    and (automation_guard["lead"] == 1 or warning_deadline(automation_guard) - time.time() <= 1)):
                if not await self._reserve_final_ad_text(guild_id, cfg["broadcaster_id"], text):
                    raise BridgeError("Duplicate final ad warning suppressed.")
                if not self._tool_guard_allowed(cfg, automation_guard):
                    raise BridgeError("This ad warning expired before delivery.")
            if announcement:
                if "moderator:manage:announcements" not in auth.get("scopes", []):
                    raise BridgeError("Announcements need approval. Run twitchset authbot again as Paimon's Twitch account.")
                self.last_send = time.monotonic()
                code, _ = await self._request("POST", BASE + "chat/announcements", headers={
                    "Client-Id": client_id, "Authorization": "Bearer " + auth["access_token"],
                }, params={"broadcaster_id": cfg["broadcaster_id"], "moderator_id": auth["user_id"]},
                    json={"message": text, "color": cfg.get("announcement_color", "primary")})
                if code == 403:
                    raise BridgeError("Paimon must be a moderator in the linked Twitch channel to send announcements.")
                if code != 204:
                    raise BridgeError(f"Twitch did not accept the announcement (HTTP {code}). Check announcement authorization and moderator status.")
                self.command_status = "Last Twitch announcement sent successfully"
                return None
            if "user:write:chat" not in auth.get("scopes", []):
                raise BridgeError("Chat writing needs approval. Run twitchset authbot again as Paimon's Twitch account.")
            self.last_send = time.monotonic()
            code, data = await self._request("POST", BASE + "chat/messages", headers={
                "Client-Id": client_id, "Authorization": "Bearer " + auth["access_token"],
            }, json={"broadcaster_id": cfg["broadcaster_id"], "sender_id": auth["user_id"], "message": text})
            # Do not retry sends automatically: a timed-out request may have succeeded.
            if code != 200:
                raise BridgeError(f"Twitch did not accept the chat request (HTTP {code}).")
            results = data.get("data", [])
            if not results or not results[0].get("is_sent"):
                raise BridgeError("Twitch dropped the message. Check moderation, duplicate text and chat restrictions.")
            self.command_status = "Last Twitch message sent successfully"
            return results[0].get("message_id")

    async def _public_command_list(self, guild_id, broadcaster_id):
        async with self._command_lock(guild_id):
            cfg = await self.config.guild_from_id(guild_id).all()
            if not cfg["enabled"] or cfg["broadcaster_id"] != broadcaster_id:
                return
            key = (guild_id, "twitchcommands")
            now = time.monotonic()
            if now < self.cooldowns.get(key, 0):
                return
            self.cooldowns[key] = now + 30
            pages = public_command_pages(cfg, await self._global_records())
        for page in pages:
            await self._send_twitch(guild_id, page, expected_broadcaster=broadcaster_id)

    async def _command_loop(self):
        while True:
            guild_id, broadcaster_id, event = await self.command_queue.get()
            try:
                cfg = await self.config.guild_from_id(guild_id).all()
                parsed = parse_command(event.get("message", {}).get("text", ""), cfg.get("command_prefix", "!"))
                if not parsed:
                    continue
                if parsed[0] in PUBLIC_COMMAND_LIST:
                    await self._public_command_list(guild_id, broadcaster_id)
                    continue
                if parsed[0] == "add":
                    parts = parsed[1].split(maxsplit=1)
                    if parts and parts[0].lower() == "so":
                        parsed = ("addso", parts[1] if len(parts) > 1 else "")
                if parsed[0] in AUTOSO_COMMANDS:
                    try:
                        await self._autoso_twitch(guild_id, broadcaster_id, event, *parsed)
                    except (BridgeError, ValueError) as exc:
                        await self._send_twitch(guild_id, str(exc), expected_broadcaster=broadcaster_id)
                    continue
                if parsed[0] == "timer":
                    try:
                        text = await self._countdown_command(guild_id, broadcaster_id, event, parsed[1])
                    except (BridgeError, ValueError) as exc:
                        text = str(exc)
                    await self._send_twitch(guild_id, text, expected_broadcaster=broadcaster_id)
                    continue
                if parsed[0] == "quote":
                    try:
                        if not parsed[1].strip():
                            text = "Use " + cfg.get("command_prefix", "!") + "quote <text>."
                        else:
                            text = await self._post_quote(guild_id, broadcaster_id, event, parsed[1])
                    except (BridgeError, ValueError) as exc:
                        text = str(exc)
                    await self._send_twitch(guild_id, text, expected_broadcaster=broadcaster_id)
                    continue
                if parsed[0] == "link":
                    await self._complete_member_link(guild_id, broadcaster_id, event, parsed[1].strip())
                    continue
                if parsed[0] in ("so", "shoutout"):
                    if twitch_level(event) >= 1:
                        # Recheck the queued route before resolving/sending a shoutout.
                        if cfg["broadcaster_id"] == broadcaster_id and cfg["enabled"]:
                            await self._shoutout(guild_id, parsed[1].strip(), expected_broadcaster=broadcaster_id)
                    continue
                if parsed[0] in CHANNEL_COMMANDS:
                    try:
                        text = await self._channel_action(guild_id, parsed[0], parsed[1], twitch_level(event), expected=broadcaster_id)
                    except (BridgeError, ValueError) as exc:
                        text = str(exc)
                    await self._send_twitch(guild_id, text[:500], expected_broadcaster=broadcaster_id)
                    continue
                if parsed[0] in ("todo", "ads", "streak"):
                    try:
                        await self._tool_twitch_command(guild_id, broadcaster_id, event, *parsed)
                    except (BridgeError, ValueError) as exc:
                        self.command_status = str(exc)
                        await self._send_twitch(guild_id, str(exc), expected_broadcaster=broadcaster_id)
                    continue
                await self._record_presence(guild_id, broadcaster_id, event)
                text = await self._prepare_command(guild_id, *parsed, "twitch", twitch_level(event),
                                                   event.get("chatter_user_name", "viewer"), broadcaster_id, event.get("chatter_user_id"), event.get("chatter_user_login"), with_route=True, badges=event.get("badges", []))
                if text:
                    await self._deliver_custom_command(guild_id, text, "twitch")
            except (BridgeError, ValueError, discord.HTTPException) as exc:
                self.command_status = str(exc)
            finally:
                self.command_queue.task_done()

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not message.guild:
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return
        if not await self.bot.message_eligible_as_command(message):
            return
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return  # Never shadow a registered Discord command.
        prefixes = await self.bot.get_valid_prefixes(message.guild)
        prefix = next((p for p in sorted(prefixes, key=len, reverse=True) if message.content.startswith(p)), None)
        parsed = parse_command(message.content, prefix)
        if not parsed:
            return
        if parsed[0] == "todo":
            parts = parsed[1].split(maxsplit=1)
            await self._todo_reply(ctx, parts[0].lower() if parts else "view", parts[1] if len(parts) > 1 else "")
            return
        level = await self._discord_level(ctx)
        try:
            cfg = await self.config.guild(message.guild).all()
            linked = cfg.get("member_links", {}).get(str(message.author.id), {})
            text = await self._prepare_command(message.guild.id, *parsed, "discord", level, message.author.display_name,
                                               twitch_id=linked.get("twitch_id"), twitch_login=linked.get("login"),
                                               discord_owner=await self.bot.is_owner(message.author), with_route=True)
            if text:
                await self._deliver_custom_command(message.guild.id, text, "discord", source_channel=message.channel)
        except (BridgeError, ValueError, discord.HTTPException) as exc:
            self.command_status = str(exc) if isinstance(exc, (BridgeError, ValueError)) else "Discord command reply failed"

    @staff_only()
    @commands.guild_only()
    @commands.group(name="twitchcommand", invoke_without_command=True)
    async def twitchcommand(self, ctx):
        """Manage this server's standalone shared commands (server staff)."""
        await ctx.send_help()

    @twitchcommand.command(name="add")
    async def command_add(self, ctx, name: str, *, response: str):
        """Add a Twitch command; default permission everyone, cooldown 5 seconds."""
        try:
            name, response = command_name(name), template_text(response)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        async with self._command_lock(ctx.guild.id):
            async with self.config.guild(ctx.guild).custom_commands() as records:
                if resolve_custom_command(records, name)[0] is not None:
                    await ctx.send("That name is already a command or alias. Use twitchcommand edit to change its response.")
                    return
                if len(records) >= 250:
                    await ctx.send("This server already has 250 custom commands.")
                    return
                records[name] = {"response": response, "platform": "twitch", "permission": "everyone", "cooldown": 5}
        await ctx.send(f"Command `{name}` added for Twitch. Use twitchcommand platform to enable it in Discord too.")

    async def _may_manage_custom(self, ctx, record, *, setting_owner=False):
        if record.get("permission") != "owner" and not setting_owner:
            return True
        if await self.bot.is_owner(ctx.author):
            return True
        await ctx.send("Only the bot owner can assign, modify, remove or preview owner-only commands.")
        return False

    async def _edit_command(self, ctx, name, field, value):
        try:
            name = command_name(name)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        async with self._command_lock(ctx.guild.id):
            async with self.config.guild(ctx.guild).custom_commands() as records:
                name, record = resolve_custom_command(records, name)
                if record is None:
                    await ctx.send("Command not found.")
                    return
                if not await self._may_manage_custom(ctx, record, setting_owner=field == "permission" and value == "owner"):
                    return
                if field == "platform" and value in ("discord", "both"):
                    conflicts = [candidate for candidate in [name, *record.get("aliases", [])]
                                 if self.bot.get_command(candidate)]
                    if conflicts:
                        await ctx.send("Cannot enable this command in Discord: registered Discord commands already use "
                                       + ", ".join(f"`{candidate}`" for candidate in conflicts)
                                       + ". The current platform setting was kept. Use Twitch-only or remove conflicting aliases.")
                        return
                record[field] = value
                if field == "permission":
                    record.pop("permissions", None)
        await ctx.send(f"Command `{name}` updated.")

    @twitchcommand.command(name="edit")
    async def command_edit(self, ctx, name: str, *, response: str):
        """Replace a command's response."""
        try:
            response = template_text(response)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self._edit_command(ctx, name, "response", response)

    async def _preview_custom_command(self, ctx, name, args, *, global_scope=False):
        cfg = await self.config.guild(ctx.guild).all()
        records = await self._global_records() if global_scope else cfg.get("custom_commands", {})
        requested = name.lower().lstrip("!")
        canonical, record = resolve_custom_command(records, requested)
        if record is None:
            await ctx.send("Global command not found." if global_scope else "Local custom command not found. Use twitchglobal preview for global commands.")
            return
        if not await self._may_manage_custom(ctx, record):
            return
        author = getattr(ctx, "author", None)
        linked = cfg.get("member_links", {}).get(str(getattr(author, "id", "")), {})
        try:
            text = await self._render_shared(ctx.guild.id, record["response"],
                user=getattr(author, "display_name", "ExampleViewer"), args=args, source=canonical,
                twitch_id=linked.get("twitch_id"), login=linked.get("login"), preview=True)
        except (BridgeError, ValueError) as exc:
            await ctx.send("Preview failed: " + str(exc), allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return
        label = "global" if global_scope else "local"
        if global_scope and resolve_custom_command(cfg.get("custom_commands", {}), requested)[1] is not None:
            label += "; overridden here by a local command"
        await ctx.send(f"Preview ({label}, {canonical}; destination={destination_label(record) if not global_scope else 'twitch'}; mode={record.get('response_mode', 'chat') if not global_scope else 'chat'}): {text}",
                       allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

    @twitchcommand.command(name="preview")
    async def command_preview(self, ctx, name: str, *, args: str = ""):
        """Preview a local command here without sending to Twitch or saving counters."""
        await self._preview_custom_command(ctx, name, args)

    @twitchcommand.command(name="destination")
    async def command_destination(self, ctx, name: str, destination: str = None):
        """Set/show reply, twitch or discord=<channel ID>; invocation platform is separate."""
        if destination is None:
            records = await self.config.guild(ctx.guild).custom_commands()
            canonical, record = resolve_custom_command(records, name.lower().lstrip("!"))
            if record is None:
                await ctx.send("Local custom command not found.")
                return
            await ctx.send(f"{canonical}: destination={destination_label(record)}", allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            dest = parse_destination(destination)
            if dest["type"] == "discord":
                self._command_destination_channel(ctx.guild, dest["channel"])
        except (ValueError, BridgeError) as exc:
            await ctx.send(str(exc))
            return
        await self._edit_command(ctx, name, "destination", dest)

    @twitchcommand.command(name="mode")
    async def command_mode(self, ctx, name: str, mode: str = None):
        """Set/show the Twitch response type: chat or announcement."""
        if mode is None:
            records = await self.config.guild(ctx.guild).custom_commands()
            canonical, record = resolve_custom_command(records, name.lower().lstrip("!"))
            if record is None:
                await ctx.send("Local custom command not found.")
                return
            await ctx.send(f"{canonical}: mode={record.get('response_mode', 'chat')}",
                           allowed_mentions=discord.AllowedMentions.none())
            return
        mode = mode.lower()
        if mode not in ("chat", "announcement"):
            await ctx.send("Choose chat or announcement.")
            return
        await self._edit_command(ctx, name, "response_mode", mode)

    @twitchcommand.command(name="platform")
    async def command_platform(self, ctx, name: str, platform: str):
        """Choose twitch, discord, or both."""
        platform = platform.lower()
        if platform not in ("twitch", "discord", "both"):
            await ctx.send("Choose twitch, discord, or both.")
            return
        await self._edit_command(ctx, name, "platform", platform)

    async def _set_command_audience(self, ctx, name, permissions, *, global_scope=False):
        selected = list(dict.fromkeys(permissions.lower().replace(",", " ").split()))
        supported = {"broadcaster", "leadmod", "moderator", "vip", "subscriber", "follower", "everyone"}
        if not selected or set(selected) - supported:
            await ctx.send("Select broadcaster, leadmod, moderator, vip, subscriber, follower, or everyone.")
            return
        if global_scope:
            await self._global_setting(ctx, name, "permissions", selected)
        else:
            await self._edit_command(ctx, name, "permissions", selected)

    async def _set_command_users(self, ctx, name, users, *, global_scope=False):
        try:
            names = list(dict.fromkeys(users.replace(",", " ").split()))
            if len(names) > 25:
                raise ValueError("Choose up to 25 Twitch users.")
            identities = []
            for username in names:
                identity = await self._lookup_twitch(username.lstrip("@"))
                identities.append({"id": str(identity["id"]), "login": identity["login"]})
            if global_scope:
                await self._global_setting(ctx, name, "allowed_users", identities)
            else:
                await self._edit_command(ctx, name, "allowed_users", identities)
        except (ValueError, BridgeError) as exc:
            await ctx.send(str(exc))

    @twitchcommand.command(name="audience")
    async def command_audience(self, ctx, name: str, *, permissions: str):
        """Choose the Twitch roles allowed to run a command."""
        await self._set_command_audience(ctx, name, permissions)

    @twitchcommand.command(name="users")
    async def command_users(self, ctx, name: str, *, users: str = ""):
        """Restrict a command to specified Twitch accounts; blank clears the restriction."""
        await self._set_command_users(ctx, name, users)

    @twitchcommand.command(name="permission")
    async def command_permission(self, ctx, name: str, permission: str):
        """Choose everyone, moderator, broadcaster, or owner."""
        permission = permission.lower()
        if permission not in ("everyone", "moderator", "broadcaster", "owner"):
            await ctx.send("Choose everyone, moderator, broadcaster, or owner.")
            return
        await self._edit_command(ctx, name, "permission", permission)

    async def _cooldown_template_setting(self, ctx, name, message=None, *, global_scope=False, reset=False):
        try:
            name = command_name(name)
            records = await self._global_records() if global_scope else await self.config.guild(ctx.guild).custom_commands()
            canonical, record = resolve_custom_command(records, name)
            if record is None:
                await ctx.send("Command not found.")
                return
            if not global_scope and not await self._may_manage_custom(ctx, record):
                return
            if message is None and not reset:
                template = record.get("cooldown_message") or DEFAULT_COOLDOWN_MESSAGE
                for offset in range(0, len(template), 1700):
                    await ctx.send(template[offset:offset + 1700],
                        allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
                return
            value = None if reset else template_text(message)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        if global_scope:
            await self._global_setting(ctx, canonical, "cooldown_message", value)
        else:
            await self._edit_command(ctx, canonical, "cooldown_message", value)

    async def _preview_cooldown_template(self, ctx, name, args, *, global_scope=False):
        records = await self._global_records() if global_scope else await self.config.guild(ctx.guild).custom_commands()
        canonical, record = resolve_custom_command(records, name.lower().lstrip("!"))
        if record is None:
            await ctx.send("Command not found.")
            return
        if not global_scope and not await self._may_manage_custom(ctx, record):
            return
        cfg = await self.config.guild(ctx.guild).all()
        author = getattr(ctx, "author", None)
        linked = cfg.get("member_links", {}).get(str(getattr(author, "id", "")), {})
        try:
            text = await self._render_cooldown_message(ctx.guild.id, record, canonical, name.lower().lstrip("!"),
                args, getattr(author, "display_name", "ExampleViewer"), record.get("cooldown", 5),
                cfg.get("command_prefix", "!"), linked.get("twitch_id"), linked.get("login"))
            await ctx.send("Cooldown preview: " + text, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except (BridgeError, ValueError) as exc:
            await ctx.send("Preview failed: " + str(exc))

    @twitchcommand.command(name="cooldownmessage")
    async def command_cooldown_message(self, ctx, name: str, *, message: str = None):
        """Set or view the command's cooldown response template."""
        await self._cooldown_template_setting(ctx, name, message)

    @twitchcommand.command(name="resetcooldownmessage")
    async def command_reset_cooldown_message(self, ctx, name: str):
        """Restore the default cooldown response."""
        await self._cooldown_template_setting(ctx, name, reset=True)

    @twitchcommand.command(name="previewcooldown")
    async def command_preview_cooldown(self, ctx, name: str, *, args: str = ""):
        """Preview a cooldown response without changing counters or sending to Twitch."""
        await self._preview_cooldown_template(ctx, name, args)

    @twitchcommand.command(name="cooldown")
    async def command_cooldown(self, ctx, name: str, seconds: int):
        """Set a server-wide command cooldown of 0-86400 seconds."""
        if not 0 <= seconds <= 86400:
            await ctx.send("Choose 0-86400 seconds.")
            return
        await self._edit_command(ctx, name, "cooldown", seconds)

    @twitchcommand.command(name="remove", aliases=["delete"])
    async def command_remove(self, ctx, name: str):
        """Delete a command and its aliases, or remove only the named alias."""
        name = name.lower().lstrip("!")
        async with self._command_lock(ctx.guild.id):
            async with self.config.guild(ctx.guild).custom_commands() as records:
                canonical, record = resolve_custom_command(records, name)
                if record is None:
                    reply = "Command not found."
                elif not await self._may_manage_custom(ctx, record):
                    return
                elif name != canonical:
                    record["aliases"].remove(name)
                    reply = f"Alias `{name}` removed. The original command remains."
                else:
                    records.pop(canonical)
                    self.cooldowns.pop((ctx.guild.id, canonical), None)
                    reply = "Command and its aliases removed."
        await ctx.send(reply)

    async def _send_command_lines(self, ctx, lines):
        page = ""
        for line in lines:
            if page and len(page) + len(line) + 1 > 1800:
                await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())
                page = ""
            page += ("\n" if page else "") + line
        if page:
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

    @twitchcommand.command(name="list")
    async def command_list(self, ctx):
        """List names, aliases, platforms, permissions and cooldowns."""
        records = await self.config.guild(ctx.guild).custom_commands()
        lines = []
        for name, record in sorted(records.items()):
            aliases = ", ".join(record.get("aliases", [])) or "none"
            lines.append(f"{name}: {record['platform']} | {record['permission']} | {record['cooldown']}s | aliases: {aliases} | destination: {destination_label(record)} | mode: {record.get('response_mode', 'chat')}")
        await self._send_command_lines(ctx, lines or ["No custom commands configured."])

    @twitchcommand.group(name="alias", invoke_without_command=True)
    @staff_only()
    @commands.guild_only()
    async def command_alias(self, ctx):
        """Manage alternate names for custom commands."""
        await ctx.send_help()

    @command_alias.command(name="add")
    @staff_only()
    @commands.guild_only()
    async def alias_add(self, ctx, name: str, alias: str):
        """Add an alias: twitchcommand alias add <existing-command> <alias>."""
        try:
            name, alias = command_name(name), command_name(alias)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        async with self._command_lock(ctx.guild.id):
            async with self.config.guild(ctx.guild).custom_commands() as records:
                canonical, record = resolve_custom_command(records, name)
                if record is None:
                    await ctx.send("Command not found. Create it with twitchcommand add first.")
                    return
                if not await self._may_manage_custom(ctx, record):
                    return
                if record.get("platform", "twitch") in ("discord", "both") and self.bot.get_command(alias):
                    await ctx.send("That alias belongs to a registered Discord command. Choose another alias or set this command to Twitch-only first.")
                    return
                if resolve_custom_command(records, alias)[0] is not None:
                    await ctx.send("That name is already a command or alias.")
                    return
                aliases = record.setdefault("aliases", [])
                if len(aliases) >= 10:
                    await ctx.send("A command can have up to 10 aliases.")
                    return
                aliases.append(alias)
        await ctx.send(f"Alias `{alias}` added for `{canonical}`.")

    @command_alias.command(name="remove", aliases=["delete"])
    @staff_only()
    @commands.guild_only()
    async def alias_remove(self, ctx, alias: str):
        """Remove an alternate name while preserving the original command."""
        alias = alias.lower().lstrip("!")
        async with self._command_lock(ctx.guild.id):
            async with self.config.guild(ctx.guild).custom_commands() as records:
                canonical, record = resolve_custom_command(records, alias)
                if record is None:
                    reply = "Alias not found."
                elif not await self._may_manage_custom(ctx, record):
                    return
                elif canonical == alias:
                    reply = "That is the original command name. Use twitchcommand remove to delete the command."
                else:
                    record["aliases"].remove(alias)
                    reply = f"Alias `{alias}` removed."
        await ctx.send(reply)

    @command_alias.command(name="list")
    @staff_only()
    @commands.guild_only()
    async def alias_list(self, ctx, name: str = ""):
        """List aliases for one command, or for all commands in this server."""
        records = await self.config.guild(ctx.guild).custom_commands()
        if name:
            canonical, record = resolve_custom_command(records, name.lower().lstrip("!"))
            if record is None:
                await ctx.send("Command not found.")
                return
            records = {canonical: record}
        lines = [f"{canonical}: {', '.join(record.get('aliases', [])) or 'no aliases'}"
                 for canonical, record in sorted(records.items())]
        await self._send_command_lines(ctx, lines or ["No custom commands configured."])

    @twitchset.command(name="announcements")
    async def announcement_channel(self, ctx, channel: discord.TextChannel):
        """Select this server's Discord announcement destination."""
        if channel.guild.id != ctx.guild.id:
            await ctx.send("Choose a text channel in this server.")
            return
        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.view_channel or not permissions.send_messages:
            await ctx.send("I need View Channel and Send Messages there.")
            return
        await self.config.guild(ctx.guild).announcements.set(channel.id)
        await ctx.send("Discord announcement channel saved.")

    @twitchset.command(name="prefix")
    async def twitch_prefix(self, ctx, prefix: str):
        """Choose a Twitch trigger prefix (1-5 punctuation characters)."""
        if not 1 <= len(prefix) <= 5 or any(c.isalnum() or not 33 <= ord(c) <= 126 for c in prefix):
            await ctx.send("Use 1-5 punctuation characters, such as !.")
            return
        await self.config.guild(ctx.guild).command_prefix.set(prefix)
        await self._restart()
        await ctx.send("Twitch command prefix updated.")

    @staff_only()
    @commands.guild_only()
    @commands.command(name="twitchannounce")
    async def twitchannounce(self, ctx, destination: str, *, message: str):
        """Send a Twitch announcement banner and/or Discord message (owner only)."""
        destination = destination.lower()
        if destination not in ("twitch", "discord", "both"):
            await ctx.send("Choose twitch, discord, or both.")
            return
        try:
            message = chat_text(message)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        cfg = await self.config.guild(ctx.guild).all()
        results = []
        if destination in ("twitch", "both"):
            try:
                await self._send_twitch(ctx.guild.id, message, announcement=True)
                results.append("Twitch: sent")
            except BridgeError as exc:
                results.append(f"Twitch: {exc}")
        if destination in ("discord", "both"):
            channel = ctx.guild.get_channel(cfg.get("announcements")) if cfg.get("announcements") else None
            if not isinstance(channel, discord.TextChannel):
                results.append("Discord: configure twitchset announcements first")
            else:
                try:
                    await channel.send(message, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
                    results.append("Discord: sent")
                except discord.HTTPException:
                    results.append("Discord: delivery failed; check channel permissions")
        await ctx.send("\n".join(results), allowed_mentions=discord.AllowedMentions.none())


    @twitchset.command(name="announcementcolor")
    async def announcement_color(self, ctx, color: str):
        """Choose primary, blue, green, orange, or purple for Twitch banners."""
        color = color.lower()
        if color not in ("primary", "blue", "green", "orange", "purple"):
            await ctx.send("Choose primary, blue, green, orange, or purple.")
            return
        await self.config.guild(ctx.guild).announcement_color.set(color)
        await ctx.send(f"Twitch announcement color set to {color}.")


    @twitchset.command(name="shoutoutmessage")
    async def shoutout_message(self, ctx, *, message: str):
        """Set follow-message text with {user}, {url}, and optionally {channel}."""
        try:
            message = template_text(message)
            if "{url}" not in message and "{targeturl}" not in message:
                raise ValueError("Include {url} or {targeturl} so the shoutout contains the Twitch link.")
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await self.config.guild(ctx.guild).shoutout_message.set(message)
        await ctx.send("Shoutout message saved.")

    @twitchset.command(name="shoutoutcooldown")
    async def shoutout_cooldown(self, ctx, seconds: int):
        """Set the shared shoutout cooldown (0-86400 seconds)."""
        if not 0 <= seconds <= 86400:
            await ctx.send("Choose 0-86400 seconds.")
            return
        await self.config.guild(ctx.guild).shoutout_cooldown.set(seconds)
        await ctx.send("Shoutout cooldown saved.")
