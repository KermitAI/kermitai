import asyncio
import copy
import time
import types
import unittest
from unittest.mock import AsyncMock

from test_bridge import module
import test_stream_tools as fixtures
import test_permissions as permission_tests

A = module.AutoShoutoutsMixin._autoso_action.__globals__


class AutoShoutoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.cog._init_channel_events()
        self.cfg.update(autoso_settings=copy.deepcopy(A["AUTOSO_DEFAULTS"]), auto_shoutouts={}, channel_events={"enabled": False})
        self.cfg["autoso_settings"]["enabled"] = True
        self.cog.cooldowns = {}
        self.cog._lookup_twitch = AsyncMock(return_value={"id": "viewer", "login": "viewer", "display_name": "Viewer"})
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())
        self.raid = {"to_broadcaster_user_id": "stream", "from_broadcaster_user_id": "viewer",
                     "from_broadcaster_user_login": "viewer", "from_broadcaster_user_name": "Viewer"}

    def state(self):
        return self.cfg["auto_shoutouts"]["stream"]

    async def drain_events(self):
        task = asyncio.create_task(self.cog._event_sender_loop())
        await asyncio.wait_for(self.cog.event_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_incoming_raid_is_saved_even_when_event_alert_messages_are_disabled(self):
        self.cog.event_queue.put_nowait((1, "stream", 0, "raid", time.monotonic(), self.raid))
        await self.drain_events()
        self.assertEqual(self.state()["users"]["viewer"]["login"], "viewer")
        self.cog._send_twitch.assert_not_awaited()

    async def test_blacklist_blocks_raids_manual_add_and_queued_shoutouts(self):
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        await self.cog._record_presence(1, "stream", self.event)
        item = self.cog.tool_queue.get_nowait()[2]
        self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))
        await self.cog._autoso_action(1, "stream", "blacklist", "viewer")
        self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))
        await self.cog._autoso_raid(1, "stream", self.raid)
        self.assertNotIn("viewer", self.state()["users"])
        with self.assertRaises(ValueError):
            await self.cog._autoso_action(1, "stream", "add", "viewer")
        await self.cog._autoso_action(1, "stream", "unblacklist", "viewer")
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        self.assertIn("viewer", self.state()["users"])

    async def test_saved_user_is_shouted_out_once_per_live_stream_independently(self):
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        await self.cog._record_presence(1, "stream", self.event)
        await self.cog._record_presence(1, "stream", self.event)
        self.assertEqual(self.cog.tool_queue.qsize(), 1)
        self.cog.tool_queue.get_nowait()
        self.cog.presence_seen.clear()
        await self.cog._record_presence(1, "stream", self.event)
        self.assertEqual(self.cog.tool_queue.qsize(), 0)
        self.live["stream"] = dict(self.live["stream"], id="s2")
        await self.cog._record_presence(1, "stream", self.event)
        self.assertEqual(self.cog.tool_queue.qsize(), 1)
        self.assertFalse(self.cfg["first_message"]["enabled"])

    async def test_custom_variables_render_target_and_url(self):
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        self.cfg["autoso_settings"]["message"] = "Go follow {target} at {targeturl}! {choose \"Amazing person!\"}"
        await self.cog._record_presence(1, "stream", self.event)
        task = asyncio.create_task(self.cog._tool_send_loop())
        await asyncio.wait_for(self.cog.tool_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "Go follow @viewer at https://twitch.tv/viewer! Amazing person!")

    async def test_twitch_management_requires_mod_or_lead_mod_and_list_is_public(self):
        with self.assertRaises(module.BridgeError):
            await self.cog._autoso_twitch(1, "stream", self.event, "addso", "viewer")
        for badge in ("moderator", "lead_moderator"):
            event = dict(self.event, badges=[{"set_id": badge}])
            await self.cog._autoso_twitch(1, "stream", event, "addso", "viewer")
        await self.cog._autoso_twitch(1, "stream", self.event, "listso", "")
        self.assertIn("@viewer", self.cog._send_twitch.call_args.args[1])

    async def test_offline_disabled_wrong_route_or_raid_capture_disabled_has_no_effect(self):
        await self.cog._autoso_raid(1, "stream", dict(self.raid, to_broadcaster_user_id="other"))
        self.assertEqual(self.cfg["auto_shoutouts"], {})
        self.cfg["autoso_settings"]["raiders"] = False
        await self.cog._autoso_raid(1, "stream", self.raid)
        self.assertEqual(self.cfg["auto_shoutouts"], {})
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        self.live["stream"] = None
        await self.cog._record_presence(1, "stream", self.event)
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_remove_and_message_changes_invalidate_queued_posts(self):
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        await self.cog._record_presence(1, "stream", self.event)
        item = self.cog.tool_queue.get_nowait()[2]
        await self.cog.autoso_message(self.ctx, message="New {target} message")
        self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))
        await self.cog._autoso_action(1, "stream", "remove", "viewer")
        self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))

    async def test_ids_survive_renames_and_names_update_on_chat(self):
        await self.cog._autoso_action(1, "stream", "add", "viewer")
        event = dict(self.event, chatter_user_login="newname", chatter_user_name="NewName")
        await self.cog._record_presence(1, "stream", event)
        self.assertEqual(self.state()["users"]["viewer"]["login"], "newname")

    async def test_supervisor_subscribes_to_raids_with_alerts_disabled(self):
        self.cog.closing = False
        self.cog.bot = types.SimpleNamespace(wait_until_red_ready=AsyncMock(), get_guild=lambda gid: self.guild,
            cog_disabled_in_guild=AsyncMock(return_value=False))
        seen = []
        async def listen(gid, bid, kinds, revision):
            seen.append(kinds)
            self.cog.closing = True
            self.cog.events_wakeup.set()
        self.cog._channel_event_loop = listen
        await asyncio.wait_for(self.cog._event_supervisor_loop(), 1)
        self.assertEqual(seen, [("raid",)])

    async def test_raid_token_allowed_when_autoso_is_only_event_consumer(self):
        self.cog._role_token = AsyncMock(return_value=("client", {"user_id": "stream"}))
        result = await self.cog._event_token(1, "stream")
        self.assertEqual(result[0], "client")

    async def test_setup_is_discord_staff_and_twitch_lists_are_bounded(self):
        checks = module.TwitchBridge.twitchautoso.__bridge_checks__
        for role in ("bot_owner", "guild_owner", "administrator", "red_admin", "moderator", "member"):
            self.assertEqual(all([await check(permission_tests.context(role)) for check in checks]), role != "member")
        pages = A["list_pages"](["username" + str(n) for n in range(1000)], "Auto shoutouts")
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page) <= 450 for page in pages))
