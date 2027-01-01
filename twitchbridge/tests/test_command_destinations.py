import copy
import types
import unittest
from unittest.mock import AsyncMock

from test_bridge import module
import test_global_commands as fixtures
import test_quotes as quote_fixtures

D = module.CommandDestinationsMixin._deliver_custom_command.__globals__


class CommandDestinationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.GlobalCommandTests.setUp(self)
        self.guild = types.SimpleNamespace(id=1, me=object())
        self.dest = quote_fixtures.QuoteChannel(self.guild, ident=123)
        self.source = quote_fixtures.QuoteChannel(self.guild, ident=456)
        self.channels = {123: self.dest, 456: self.source}
        self.guild.get_channel = lambda ident: self.channels.get(ident)
        self.ctx.guild = self.guild
        self.cog.bot.get_guild = lambda gid: self.guild if gid == 1 else None
        self.cog.bot.get_cog = lambda name: None
        self.cog.bot.cog_disabled_in_guild = AsyncMock(return_value=False)
        self.cog._send_twitch = AsyncMock()
        self.cfg["custom_commands"]["hello"]["cooldown"] = 0

    async def prepare(self, platform="twitch", name="hello"):
        return await self.cog._prepare_command(1, name, "testing", platform, 0, "Viewer", with_route=True)

    async def test_twitch_invocation_routes_only_to_fixed_discord_channel(self):
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        prepared = await self.prepare()
        await self.cog._deliver_custom_command(1, prepared, "twitch")
        self.dest.send.assert_awaited_once()
        self.assertIn("Hello Viewer!", self.dest.send.call_args.args[0])
        self.assertIn("allowed_mentions", self.dest.send.call_args.kwargs)
        self.assertTrue(self.dest.send.call_args.kwargs["suppress_embeds"])
        self.cog._send_twitch.assert_not_awaited()
        self.source.send.assert_not_awaited()

    async def test_discord_invocation_can_route_to_twitch_or_fixed_channel(self):
        await self.cog.command_destination(self.ctx, "hello", "twitch")
        prepared = await self.prepare("discord")
        await self.cog._deliver_custom_command(1, prepared, "discord", source_channel=self.source)
        self.cog._send_twitch.assert_awaited_once_with(1, prepared["text"], expected_broadcaster="123")
        self.source.send.assert_not_awaited()
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        await self.cog._deliver_custom_command(1, await self.prepare("discord"), "discord", source_channel=self.source)
        self.dest.send.assert_awaited_once()
        self.source.send.assert_not_awaited()

    async def test_reply_restores_original_channel_and_legacy_default(self):
        await self.cog._deliver_custom_command(1, await self.prepare("discord"), "discord", source_channel=self.source)
        self.source.send.assert_awaited_once()
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        await self.cog.command_destination(self.ctx, "hello", "reply")
        await self.cog._deliver_custom_command(1, await self.prepare(), "twitch")
        self.cog._send_twitch.assert_awaited_once()
        self.dest.send.assert_not_awaited()

    async def test_alias_shares_destination_and_invocation_platform_still_applies(self):
        await self.cog.alias_add(self.ctx, "hello", "hi")
        await self.cog.command_destination(self.ctx, "hi", "discord=<#123>")
        await self.cog.command_platform(self.ctx, "hello", "twitch")
        self.assertIsNone(await self.prepare("discord", "hi"))
        await self.cog._deliver_custom_command(1, await self.prepare(name="hi"), "twitch")
        self.dest.send.assert_awaited_once()

    async def test_foreign_missing_or_inaccessible_channels_rejected_at_setup(self):
        foreign = quote_fixtures.QuoteChannel(types.SimpleNamespace(id=2), ident=999)
        self.channels[999] = foreign
        for value in ("discord=999", "discord=888", "discord=0", "discord=abc"):
            await self.cog.command_destination(self.ctx, "hello", value)
            self.assertNotIn("destination", self.cfg["custom_commands"]["hello"])
        self.dest.permissions.send_messages = False
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        self.assertNotIn("destination", self.cfg["custom_commands"]["hello"])

    async def test_destination_deleted_or_loses_permissions_never_falls_back(self):
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        prepared = await self.prepare()
        self.dest.permissions.send_messages = False
        with self.assertRaises(module.BridgeError):
            await self.cog._deliver_custom_command(1, prepared, "twitch")
        self.channels.pop(123)
        with self.assertRaises(module.BridgeError):
            await self.cog._deliver_custom_command(1, prepared, "twitch")
        self.cog._send_twitch.assert_not_awaited()
        self.source.send.assert_not_awaited()
        self.dest.send.assert_not_awaited()

    async def test_changed_definition_or_broadcaster_aborts_prepared_output(self):
        prepared = await self.prepare()
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        with self.assertRaises(module.BridgeError):
            await self.cog._deliver_custom_command(1, prepared, "twitch")
        prepared = await self.prepare()
        self.cfg["broadcaster_id"] = "changed"
        with self.assertRaises(module.BridgeError):
            await self.cog._deliver_custom_command(1, prepared, "twitch")
        self.cog._send_twitch.assert_not_awaited()
        self.dest.send.assert_not_awaited()

    async def test_preview_does_not_route_and_shows_destination(self):
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        await self.cog.command_preview(self.ctx, "hello", args="example")
        self.assertIn("destination=discord=123", self.ctx.send.call_args.args[0])
        self.cog._send_twitch.assert_not_awaited()
        self.dest.send.assert_not_awaited()

    async def test_global_import_discards_local_channel_destination(self):
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        await self.cog.global_import(self.ctx, "hello")
        self.assertNotIn("destination", self.global_data["commands"]["hello"])

    def test_destination_syntax(self):
        for value in ("reply", "default", "twitch", "discord=123", "discord=<#123>"):
            self.assertIn(D["parse_destination"](value)["type"], ("reply", "twitch", "discord"))
        for value in ("discord=", "discord=-1", "discord=<#123", "discord=123>", "both"):
            with self.assertRaises(ValueError):
                D["parse_destination"](value)

    async def test_announcement_mode_alias_and_reset(self):
        await self.cog.alias_add(self.ctx, "hello", "hi")
        await self.cog.command_mode(self.ctx, "hi", "announcement")
        prepared = await self.prepare(name="hi")
        await self.cog._deliver_custom_command(1, prepared, "twitch")
        self.cog._send_twitch.assert_awaited_once_with(1, prepared["text"], expected_broadcaster="123", announcement=True)
        await self.cog.command_mode(self.ctx, "hello", "chat")
        self.assertEqual(self.cfg["custom_commands"]["hello"]["response_mode"], "chat")

    async def test_mode_validation_status_and_preview(self):
        await self.cog.command_mode(self.ctx, "hello", "invalid")
        self.assertNotIn("response_mode", self.cfg["custom_commands"]["hello"])
        await self.cog.command_mode(self.ctx, "hello")
        self.assertIn("mode=chat", self.ctx.send.call_args.args[0])
        await self.cog.command_mode(self.ctx, "hello", "announcement")
        await self.cog.command_preview(self.ctx, "hello")
        self.assertIn("mode=announcement", self.ctx.send.call_args.args[0])
        self.cog._send_twitch.assert_not_awaited()

    async def test_announcement_mode_does_not_change_discord_output(self):
        await self.cog.command_mode(self.ctx, "hello", "announcement")
        await self.cog._deliver_custom_command(1, await self.prepare("discord"), "discord", source_channel=self.source)
        self.source.send.assert_awaited_once()
        await self.cog.command_destination(self.ctx, "hello", "discord=123")
        await self.cog._deliver_custom_command(1, await self.prepare(), "twitch")
        self.dest.send.assert_awaited_once()
        self.cog._send_twitch.assert_not_awaited()

    async def test_discord_invocation_can_send_twitch_announcement(self):
        await self.cog.command_mode(self.ctx, "hello", "announcement")
        await self.cog.command_destination(self.ctx, "hello", "twitch")
        prepared = await self.prepare("discord")
        await self.cog._deliver_custom_command(1, prepared, "discord", source_channel=self.source)
        self.cog._send_twitch.assert_awaited_once_with(1, prepared["text"], expected_broadcaster="123", announcement=True)
        self.source.send.assert_not_awaited()

    async def test_mode_edit_keeps_owner_protection(self):
        self.cfg["custom_commands"]["hello"]["permission"] = "owner"
        self.ctx.author = types.SimpleNamespace(id=42)
        self.cog.bot.is_owner = AsyncMock(return_value=False)
        await self.cog.command_mode(self.ctx, "hello", "announcement")
        self.assertNotIn("response_mode", self.cfg["custom_commands"]["hello"])

    async def test_global_import_discards_local_response_mode(self):
        await self.cog.command_mode(self.ctx, "hello", "announcement")
        await self.cog.global_import(self.ctx, "hello")
        self.assertNotIn("response_mode", self.global_data["commands"]["hello"])
