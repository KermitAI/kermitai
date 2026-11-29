import asyncio
import copy
import types
import unittest
from unittest.mock import AsyncMock

from test_bridge import module
import test_aliases as state
import test_permissions as permissions
import test_stream_tools as fixtures


class GlobalTriggerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.data = {"triggers": {}}
        self.cog.config.global_triggers = state.ConfigValue(self.data, "triggers")
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())

    async def add(self, name="greeting", word="hello", message="Hi {user}!"):
        await self.cog.global_trigger_add(self.ctx, name, word, message=message)

    async def chat(self, text, gid=1, bid="stream"):
        event = dict(self.event, message={"text": text})
        self.cog.tool_chat_queue.put_nowait((gid, bid, event))
        task = asyncio.create_task(self.cog._tool_chat_loop())
        await asyncio.wait_for(self.cog.tool_chat_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_global_trigger_matches_phrases_and_uses_shared_context(self):
        await self.add(word="mod love")
        await self.chat("Please show MOD LOVE!")
        item = self.cog.tool_queue.get_nowait()[2]
        self.assertEqual(item["kind"], "global_trigger")
        self.assertEqual(item["user"], "Viewer")
        self.assertEqual(item["args"], "Please show MOD LOVE!")
        self.assertTrue(await self.cog._global_trigger_allowed(item))
        await self.chat("mod loves")
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_local_and_global_same_name_have_independent_cooldowns(self):
        await self.add()
        self.cfg["chat_triggers"]["greeting"] = {"word": "hello", "message": "Local", "enabled": True, "cooldown": 30}
        await self.chat("hello")
        self.assertEqual(self.cog.tool_queue.qsize(), 2)
        self.assertIn((1, "greeting"), self.cog.trigger_due)
        self.assertIn((1, "global:greeting"), self.cog.trigger_due)
        await self.chat("hello again")
        self.assertEqual(self.cog.tool_queue.qsize(), 2)

    async def test_cooldown_is_per_stream_and_global_applies_to_future_channels(self):
        await self.add()
        other = copy.deepcopy(self.cfg)
        other["broadcaster_id"] = "other"
        original = self.cog.config.guild_from_id
        self.cog.config.guild_from_id = lambda gid: state.ConfigGroup(other) if gid == 2 else original(gid)
        await self.chat("hello")
        await self.chat("hello", gid=2, bid="other")
        self.assertEqual(self.cog.tool_queue.qsize(), 2)

    async def test_commands_paused_routes_and_whole_word_nonmatches_do_not_trigger(self):
        await self.add()
        await self.chat("!hello")
        await self.chat("hellothere")
        await self.chat("hello", bid="wrong")
        self.cfg["enabled"] = False
        await self.chat("hello")
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_edit_disable_remove_invalidate_queued_trigger(self):
        await self.add()
        await self.chat("hello")
        item = self.cog.tool_queue.get_nowait()[2]
        await self.cog.global_trigger_message(self.ctx, "greeting", message="Updated")
        self.assertFalse(await self.cog._global_trigger_allowed(item))
        self.cog.trigger_due.clear()
        await self.chat("hello")
        item = self.cog.tool_queue.get_nowait()[2]
        await self.cog.global_trigger_enabled(self.ctx, "greeting", False)
        self.assertFalse(await self.cog._global_trigger_allowed(item))
        await self.cog.global_trigger_remove(self.ctx, "greeting")
        await self.add()
        self.assertFalse(await self.cog._global_trigger_allowed(item))

    async def test_edit_preserves_enabled_and_cooldown_and_does_not_touch_local(self):
        await self.add()
        await self.cog.global_trigger_enabled(self.ctx, "greeting", False)
        await self.cog.global_trigger_cooldown(self.ctx, "greeting", 60)
        await self.cog.global_trigger_edit(self.ctx, "greeting", "new phrase", message="New reply")
        record = self.data["triggers"]["greeting"]
        self.assertFalse(record["enabled"])
        self.assertEqual(record["cooldown"], 60)
        self.assertEqual(record["word"], "new phrase")
        self.assertEqual(self.cfg["chat_triggers"], {})

    async def test_invalid_settings_and_duplicate_add_preserve_record(self):
        await self.add()
        before = copy.deepcopy(self.data)
        await self.add(message="Overwrite")
        await self.cog.global_trigger_cooldown(self.ctx, "greeting", -1)
        await self.cog.global_trigger_message(self.ctx, "greeting", message="")
        self.assertEqual(self.data, before)

    async def test_every_management_command_is_owner_only(self):
        names = ["twitchglobaltrigger", "global_trigger_add", "global_trigger_edit", "global_trigger_message",
                 "global_trigger_enabled", "global_trigger_cooldown", "global_trigger_list", "global_trigger_view", "global_trigger_remove"]
        for name in names:
            checks = getattr(getattr(module.TwitchBridge, name), "__bridge_checks__", [])
            self.assertTrue(checks, name)
            for role in ("bot_owner", "guild_owner", "administrator", "moderator", "member"):
                self.assertEqual(all([await check(permissions.context(role)) for check in checks]), role == "bot_owner", (name, role))

    async def test_delivery_renders_variables_and_rechecks_global_revision(self):
        await self.add()
        await self.chat("hello")
        task = asyncio.create_task(self.cog._tool_send_loop())
        await asyncio.wait_for(self.cog.tool_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "Hi Viewer!")
        self.cog._send_twitch.reset_mock()
        self.cog.trigger_due.clear()
        await self.chat("hello")
        await self.cog.global_trigger_remove(self.ctx, "greeting")
        task = asyncio.create_task(self.cog._tool_send_loop())
        await asyncio.wait_for(self.cog.tool_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.cog._send_twitch.assert_not_awaited()
