import asyncio
import copy
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

import test_stream_tools as fixtures

A = fixtures.RUNTIME
V = A["ad_values"]
M = A["ad_message"]


class AdMessagePolicyTests(unittest.TestCase):
    def test_minute_and_combined_formats(self):
        self.assertEqual(V(125, 90), {"ad_seconds": 125, "ad_duration": 90, "ad_minutes": 3,
            "ad_duration_minutes": "1.5", "ad_time": "2m 5s", "ad_duration_time": "1m 30s"})
        for seconds, minutes in [(300, 5), (299.2, 5), (61, 2), (60, 1), (1, 1)]:
            self.assertEqual(V(seconds, 180)["ad_minutes"], minutes)
        self.assertEqual(V(1, 180)["ad_duration_minutes"], "3")

    def test_legacy_settings_fall_back_to_default_and_overrides_are_per_lead(self):
        settings = {"message": "Default", "lead_messages": {"300": "Five minutes"}}
        self.assertEqual(M(settings, 300), "Five minutes")
        self.assertEqual(M(settings, 60), "Default")
        self.assertEqual(M({"message": "Old setting"}, 60), "Old setting")


class AdMessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())

    async def test_set_view_clear_override_preserves_other_leads_and_default(self):
        original = self.cfg["ad_settings"]["message"]
        await self.cog.ads_lead_message(self.ctx, 300, message="Ads in {ad_minutes} minutes!")
        await self.cog.ads_lead_message(self.ctx, 60, message="One-minute warning!")
        await self.cog.ads_lead_message(self.ctx, 300)
        self.assertIn("Ads in {ad_minutes} minutes!", self.ctx.send.call_args.args[0])
        await self.cog.ads_clear_lead_message(self.ctx, 300)
        self.assertEqual(self.cfg["ad_settings"]["lead_messages"], {"60": "One-minute warning!"})
        self.assertEqual(self.cfg["ad_settings"]["message"], original)
        await self.cog.ads_lead_message(self.ctx, 300)
        self.assertIn("default fallback", self.ctx.send.call_args.args[0])

    async def test_invalid_lead_or_template_does_not_modify_settings(self):
        before = copy.deepcopy(self.cfg["ad_settings"])
        await self.cog.ads_lead_message(self.ctx, 0, message="No")
        await self.cog.ads_lead_message(self.ctx, 301, message="No")
        await self.cog.ads_lead_message(self.ctx, 60, message="")
        await self.cog.ads_clear_lead_message(self.ctx, 301)
        self.assertEqual(self.cfg["ad_settings"], before)

    async def test_scheduler_selects_override_then_default_for_other_lead(self):
        self.cfg["ad_settings"].update(enabled=True, leads=[300, 60], message="Fallback", lead_messages={"300": "Five-minute message"})
        self.cog.tool_configs = {1: self.cfg}
        self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": time.time() + 250, "fetched": time.monotonic()}
        await self.cog._tick_tools()
        self.assertEqual(self.cog.tool_queue.get_nowait()[2]["template"], "Five-minute message")
        self.cog.ad_cache[1]["next_ad_at"] = time.time() + 50
        await self.cog._tick_tools()
        self.assertEqual(self.cog.tool_queue.get_nowait()[2]["template"], "Fallback")

    async def test_delivery_renders_all_ad_time_variables(self):
        self.cfg["ad_settings"]["enabled"] = True
        with patch.object(A["time"], "time", return_value=1000):
            self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": 1125, "duration": 90, "fetched": time.monotonic()}
            self.cog._refresh_ads = AsyncMock(return_value={"next_ad_at": 1125})
            self.cog._enqueue_tool(1, "stream", "ad", "ads",
                "{ad_seconds}|{ad_minutes}|{ad_time}|{ad_duration}|{ad_duration_minutes}|{ad_duration_time}",
                ad_at=1125, lead=300, revision=0)
            task = asyncio.create_task(self.cog._tool_send_loop())
            await asyncio.wait_for(self.cog.tool_queue.join(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "125|3|2m 5s|90|1.5|1m 30s")

    async def test_changing_default_keeps_overrides_and_can_view_all_messages(self):
        await self.cog.ads_lead_message(self.ctx, 60, message="Custom")
        await self.cog.ads_message(self.ctx, message="New default")
        self.assertEqual(self.cfg["ad_settings"]["lead_messages"]["60"], "Custom")
        await self.cog.ads_message(self.ctx)
        self.assertEqual(self.ctx.send.call_args.args[0], "New default")
        await self.cog.ads_messages(self.ctx)
        self.assertIn("inactive lead", " ".join(call.args[0] for call in self.ctx.send.call_args_list))
