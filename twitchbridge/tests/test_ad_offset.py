import asyncio
from datetime import datetime, timezone
import types
import unittest
from unittest.mock import AsyncMock, patch

from test_bridge import module
import test_stream_tools as fixtures


class AdOffsetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.cog._init_channel_events()
        self.cfg["ad_settings"].update(enabled=True, leads=[1], offset=15, end_enabled=False)
        self.cfg["channel_events"] = {"enabled": False}
        self.cog.tool_configs = {1: self.cfg}
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())
        self.start_event = {"broadcaster_user_id": "stream", "duration_seconds": 90,
            "started_at": datetime.fromtimestamp(1000, timezone.utc).isoformat()}

    async def test_delayed_one_second_warning_survives_actual_schedule_rollover(self):
        self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": 1000, "duration": 90, "fetched": fixtures.time.monotonic()}
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=980):
            await self.cog._tick_tools()
            self.assertEqual(self.cog.tool_queue.qsize(), 0)
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            await self.cog._record_ad_break(1, "stream", self.start_event)
        self.cog.ad_cache[1]["next_ad_at"] = 1600
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1014.5):
            await self.cog._tick_tools()
            self.assertEqual(self.cog.tool_queue.qsize(), 1)
            self.cog._refresh_ads = AsyncMock(return_value={"next_ad_at": 1600})
            task = asyncio.create_task(self.cog._tool_send_loop())
            await asyncio.wait_for(self.cog.tool_queue.join(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertIn("Ads start in 1 seconds", self.cog._send_twitch.call_args.args[1])
        self.assertEqual(self.cfg["ad_notices"]["at"], "stream:1000")

    async def test_no_confirmed_start_prevents_old_schedule_warning_after_a_possible_snooze(self):
        self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": 1000, "duration": 90, "fetched": fixtures.time.monotonic()}
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=980):
            await self.cog._tick_tools()
        self.cog.ad_cache[1]["next_ad_at"] = 1300
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1014.5):
            await self.cog._tick_tools()
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_completion_is_delayed_by_same_offset(self):
        self.cfg["ad_settings"]["end_enabled"] = True
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            await self.cog._record_ad_break(1, "stream", self.start_event)
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            self.assertEqual(self.cog.tool_queue.qsize(), 0)
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1105):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            item = self.cog.tool_queue.get_nowait()[2]
            self.assertEqual(item["break_end"], 1105)
            self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))

    async def test_offset_setup_status_and_invalid_values(self):
        await self.cog.ads_offset(self.ctx, 15)
        self.assertEqual(self.cfg["ad_settings"]["offset"], 15)
        await self.cog.ads_offset(self.ctx)
        self.assertIn("+15", self.ctx.send.call_args.args[0])
        for value in (-1, 301):
            await self.cog.ads_offset(self.ctx, value)
            self.assertEqual(self.cfg["ad_settings"]["offset"], 15)
        await self.cog.ads_offset(self.ctx, 0)
        self.assertEqual(self.cfg["ad_settings"]["offset"], 0)
        self.cog._request.assert_not_awaited()

    async def test_warning_guard_and_remaining_seconds_use_adjusted_deadline(self):
        self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": 1000, "fetched": fixtures.time.monotonic()}
        self.cog._enqueue_tool(1, "stream", "ad", "ads", "Soon", ad_at=1000, lead=1, ad_offset=15, revision=0)
        item = self.cog.tool_queue.get_nowait()[2]
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1014.5):
            self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1015):
            self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))

    def test_offset_warnings_enable_ad_start_tracking_without_completion_messages(self):
        track = module.ChannelEventsMixin._event_token.__globals__["ad_break_tracking"]
        self.assertTrue(track(self.cfg))
        self.cfg["ad_settings"]["offset"] = 0
        self.assertFalse(track(self.cfg))
