import asyncio
import copy
import types
import unittest
from unittest.mock import AsyncMock

import test_aliases as fixtures
from test_bridge import module, policy


class GlobalCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.AliasTests.setUp(self)
        self.global_data = {"commands": {}}
        self.cfg["response_counters"] = {}
        self.other = copy.deepcopy(self.cfg)
        self.other.update(broadcaster="other", broadcaster_id="456")
        self.groups = {1: fixtures.ConfigGroup(self.cfg), 2: fixtures.ConfigGroup(self.other)}
        self.cog.config = types.SimpleNamespace(
            guild=lambda guild: self.groups[guild.id], guild_from_id=lambda gid: self.groups[gid],
            global_commands=fixtures.ConfigValue(self.global_data, "commands"))

    async def add(self, name="rps", response="Global response"):
        await self.cog.global_add(self.ctx, name, response=response)

    async def test_global_command_works_on_multiple_streams_but_not_discord(self):
        await self.add()
        for guild in (1, 2):
            self.assertEqual(await self.cog._prepare_command(guild, "rps", "", "twitch", 0, "Viewer"), "Global response")
            self.assertIsNone(await self.cog._prepare_command(guild, "rps", "", "discord", 0, "Viewer"))
        self.assertEqual(self.global_data["commands"]["rps"]["platform"], "twitch")

    async def test_alias_shares_cooldown_per_stream_without_blocking_another(self):
        await self.add()
        await self.cog.global_alias_add(self.ctx, "rps", "gameplay")
        self.assertIsNotNone(await self.cog._prepare_command(1, "gameplay", "", "twitch", 0, "Viewer"))
        self.assertIsNone(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer"))
        self.assertIsNotNone(await self.cog._prepare_command(2, "rps", "", "twitch", 0, "Viewer"))

    async def test_custom_cooldown_templates_variables_preview_and_reset(self):
        await self.add("bonk", "Bonked {counter} times")
        await self.cog.global_alias_add(self.ctx, "bonk", "bop")
        template = '{choose "{user}, {command}: {remaining}/{cooldown_seconds} {cooldown_unit}; {target}; {counter}; {countup user}" "Wait {remaining}"}'
        await self.cog.global_cooldown_message(self.ctx, "bop", message=template)
        self.assertEqual(self.global_data["commands"]["bonk"]["cooldown_message"], template)
        self.cog._send_twitch = AsyncMock()
        await self.cog._prepare_command(1, "bop", "Alexx", "twitch", 0, "Viewer", with_route=True)
        counters = copy.deepcopy(self.cfg["response_counters"])
        from unittest.mock import patch
        variables = self.cog._extra_variables.__func__.__globals__
        with patch.object(variables['random'], 'choice', side_effect=lambda choices: choices[0]):
            reply = await self.cog._prepare_command(1, "bop", "Alexx", "twitch", 0, "Viewer", with_route=True)
            self.assertEqual(reply['text'], 'Viewer, !bop: 5/5 seconds; @Alexx; 1; 0')
            await self.cog.global_preview_cooldown(self.ctx, "bonk", args="Alexx")
            self.assertIn('!bonk: 5/5 seconds', self.ctx.send.call_args.args[0])
        self.assertEqual(self.cfg["response_counters"], counters)
        await self.cog.global_cooldown_message(self.ctx, "bonk")
        self.assertEqual(self.ctx.send.call_args.args[0], template)
        await self.cog.global_reset_cooldown_message(self.ctx, "bop")
        self.assertIsNone(self.global_data['commands']['bonk']['cooldown_message'])
        await self.cog.command_cooldown_message(self.ctx, "hello", message="Wait {remaining}, {user}!")
        await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer", with_route=True)
        notice = await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer", with_route=True)
        self.assertEqual(notice['text'], 'Wait 5, Viewer!')
        await self.cog.command_reset_cooldown_message(self.ctx, "hello")
        self.assertIsNone(self.cfg['custom_commands']['hello']['cooldown_message'])

    async def test_cooldown_template_fallback_and_owner_only_edit_guard(self):
        await self.cog.command_cooldown_message(self.ctx, "hello", message="x" * 501)
        await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer", with_route=True)
        notice = await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer", with_route=True)
        self.assertIn('Try again in 5 seconds', notice['text'])
        self.cfg['custom_commands']['hello']['permission'] = 'owner'
        self.ctx.author = types.SimpleNamespace(id=99)
        self.cog.bot.is_owner = AsyncMock(return_value=False)
        await self.cog.command_cooldown_message(self.ctx, "hello", message="changed")
        self.assertEqual(self.cfg['custom_commands']['hello']['cooldown_message'], 'x' * 501)

    async def test_cooldown_notice_for_local_and_global_aliases_preserves_deadline(self):
        await self.add("bonk", "Bonked {counter} times")
        await self.cog.global_alias_add(self.ctx, "bonk", "bop")
        self.cog._send_twitch = AsyncMock()
        for name, scope, canonical in [("hello", "local", "hello"), ("bop", "global", "bonk")]:
            await self.cog._prepare_command(1, name, "", "twitch", 0, "Viewer", with_route=True)
            deadlines = dict(self.cog.cooldowns)
            counters = copy.deepcopy(self.cfg["response_counters"])
            reply = await self.cog._prepare_command(1, name, "", "twitch", 0, "Other", with_route=True)
            self.assertTrue(reply["cooldown_notice"])
            self.assertEqual(reply["scope"], scope)
            self.assertEqual(reply["canonical"], canonical)
            self.assertIn("Try again in 5 seconds", reply["text"])
            self.assertEqual(self.cog.cooldowns, deadlines)
            self.assertEqual(self.cfg["response_counters"], counters)
            await self.cog._deliver_custom_command(1, reply, "twitch")
            self.cog._send_twitch.assert_awaited_with(1, reply["text"], expected_broadcaster="123")
        self.assertIsNone(await self.cog._prepare_command(1, "hello", "", "discord", 0, "Viewer", with_route=True))

    async def test_cooldown_notice_does_not_bypass_permissions_or_use_destination(self):
        record = self.cfg["custom_commands"]["hello"]
        record.update(permission="moderator", destination={"type": "discord", "channel": 123}, response_mode="announcement")
        self.cog._send_twitch = AsyncMock()
        await self.cog._prepare_command(1, "hello", "", "twitch", 1, "Mod", with_route=True)
        self.assertIsNone(await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer", with_route=True))
        reply = await self.cog._prepare_command(1, "hello", "", "twitch", 1, "Mod", with_route=True)
        await self.cog._deliver_custom_command(1, reply, "twitch")
        self.cog._send_twitch.assert_awaited_once_with(1, reply["text"], expected_broadcaster="123")
        self.cfg["broadcaster_id"] = "changed"
        with self.assertRaises(module.BridgeError):
            await self.cog._deliver_custom_command(1, reply, "twitch")

    async def test_local_command_or_alias_shadows_global_without_permission_bypass(self):
        await self.add("hello")
        self.cfg["custom_commands"]["hello"]["permission"] = "moderator"
        self.assertIsNone(await self.cog._prepare_command(1, "hello", "", "twitch", 0, "Viewer"))
        self.cfg["custom_commands"]["hello"]["platform"] = "discord"
        self.assertIsNone(await self.cog._prepare_command(1, "hello", "", "twitch", 2, "Owner"))
        await self.add("hi")
        await self.cog.alias_add(self.ctx, "hello", "hi")
        self.assertIsNone(await self.cog._prepare_command(1, "hi", "", "twitch", 2, "Owner"))

    async def test_global_responses_use_current_stream_variables_and_separate_counters(self):
        await self.add(response="{channel}: {counter}")
        await self.cog.global_cooldown(self.ctx, "rps", 0)
        self.assertEqual(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer"), "streamer: 1")
        self.assertEqual(await self.cog._prepare_command(2, "rps", "", "twitch", 0, "Viewer"), "other: 1")
        self.assertEqual(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer"), "streamer: 2")

    async def test_permission_change_and_invalid_settings(self):
        await self.add()
        await self.cog.global_permission(self.ctx, "rps", "moderator")
        self.assertIsNone(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer"))
        self.assertIsNotNone(await self.cog._prepare_command(1, "rps", "", "twitch", 1, "Mod"))
        await self.cog.global_permission(self.ctx, "rps", "invalid")
        await self.cog.global_cooldown(self.ctx, "rps", -1)
        self.assertEqual(self.global_data["commands"]["rps"]["permission"], "moderator")
        self.assertEqual(self.global_data["commands"]["rps"]["cooldown"], 5)

    async def test_edits_via_alias_and_removal_preserve_other_records(self):
        await self.add()
        await self.cog.global_alias_add(self.ctx, "rps", "play")
        await self.cog.global_edit(self.ctx, "play", response="Updated")
        self.assertEqual(self.global_data["commands"]["rps"]["response"], "Updated")
        await self.cog.global_alias_remove(self.ctx, "rps")
        self.assertIn("rps", self.global_data["commands"])
        await self.cog.global_remove(self.ctx, "play")
        self.assertIn("rps", self.global_data["commands"])
        self.cog.cooldowns[(1, "global:rps")] = 100
        self.cog.cooldowns[(2, "global:rps")] = 100
        await self.cog.global_remove(self.ctx, "rps")
        self.assertEqual(self.global_data["commands"], {})
        self.assertEqual(self.cog.cooldowns, {})
        self.assertIn("hello", self.cfg["custom_commands"])

    async def test_global_import_copies_settings_and_leaves_local_unchanged(self):
        self.cfg["custom_commands"]["hello"].update(aliases=["hi"], permission="moderator")
        before = copy.deepcopy(self.cfg["custom_commands"])
        await self.cog.global_import(self.ctx, "hi")
        record = self.global_data["commands"]["hello"]
        self.assertEqual(record["permission"], "moderator")
        self.assertEqual(record["aliases"], ["hi"])
        self.assertEqual(record["platform"], "twitch")
        self.assertEqual(self.cfg["custom_commands"], before)

    async def test_import_conflict_is_atomic(self):
        await self.add("hi")
        self.cfg["custom_commands"]["hello"]["aliases"] = ["hi"]
        await self.cog.global_import(self.ctx, "hello")
        self.assertNotIn("hello", self.global_data["commands"])

    async def test_public_list_merges_globals_and_filters_local_shadows(self):
        await self.add("hello")
        await self.add("rps")
        await self.add("private")
        await self.cog.global_permission(self.ctx, "private", "moderator")
        self.cfg["custom_commands"]["hello"]["permission"] = "moderator"
        self.cog._send_twitch = AsyncMock()
        await self.cog._public_command_list(1, "123")
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "Commands: !rps")

    async def test_duplicate_reserved_and_global_alias_names_are_rejected(self):
        await self.add()
        await self.add(response="Should not replace")
        await self.add("so")
        await self.cog.global_alias_add(self.ctx, "rps", "play")
        await self.add("play")
        await self.cog.global_alias_add(self.ctx, "rps", "so")
        self.assertEqual(set(self.global_data["commands"]), {"rps"})
        self.assertEqual(self.global_data["commands"]["rps"]["response"], "Global response")
        self.assertEqual(self.global_data["commands"]["rps"]["aliases"], ["play"])

    async def test_concurrent_alias_claims_have_one_owner(self):
        await self.add("first")
        await self.add("second")
        await asyncio.gather(self.cog.global_alias_add(self.ctx, "first", "shared"),
                             self.cog.global_alias_add(self.ctx, "second", "shared"))
        self.assertEqual(sum("shared" in record.get("aliases", []) for record in self.global_data["commands"].values()), 1)

    async def test_global_state_remains_available_to_fresh_cog(self):
        await self.add()
        fresh = module.TwitchBridge.__new__(module.TwitchBridge)
        fresh.config = self.cog.config
        fresh.command_locks, fresh.cooldowns = {}, {}
        self.assertEqual(await fresh._prepare_command(2, "rps", "", "twitch", 0, "Viewer"), "Global response")

    async def test_paused_and_stale_routes_do_not_execute_globals(self):
        await self.add()
        self.assertIsNone(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer", broadcaster_id="other"))
        self.cfg["enabled"] = False
        self.assertIsNone(await self.cog._prepare_command(1, "rps", "", "twitch", 0, "Viewer"))
