import asyncio
from datetime import datetime, timezone
import types
import unittest
from unittest.mock import AsyncMock, patch

import test_stream_tools as fixtures


class AdEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.cog._init_channel_events()
        self.cfg["ad_settings"].update(end_enabled=True, end_message="Welcome back! {ad_duration_minutes} minutes done.")
        self.cfg["channel_events"] = {"enabled": False}
        self.event = {"broadcaster_user_id": "stream", "duration_seconds": 90,
                      "started_at": datetime.fromtimestamp(1000, timezone.utc).isoformat()}
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())

    async def record(self):
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            await self.cog._record_ad_break(1, "stream", self.event)

    async def test_finish_timing_from_actual_start_and_single_delivery_across_reload(self):
        await self.record()
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1089):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            self.assertEqual(self.cog.tool_queue.qsize(), 0)
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            self.assertEqual(self.cog.tool_queue.qsize(), 1)
            self.cog.ad_break_cache.clear()
            await self.cog._record_ad_break(1, "stream", self.event)
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            self.assertEqual(self.cog.tool_queue.qsize(), 1)
            task = asyncio.create_task(self.cog._tool_send_loop())
            await asyncio.wait_for(self.cog.tool_queue.join(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "Welcome back! 1.5 minutes done.")
        self.assertFalse(self.cog._send_twitch.call_args.kwargs["announcement"])

    async def test_end_message_announcement_mode_and_zero_remaining_time(self):
        self.cfg["ad_settings"].update(end_mode="announcement", end_message="{ad_seconds}|{ad_minutes}|{ad_time}|{ad_duration_time}")
        await self.record()
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            task = asyncio.create_task(self.cog._tool_send_loop())
            await asyncio.wait_for(self.cog.tool_queue.join(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "0|0|0s|1m 30s")
        self.assertTrue(self.cog._send_twitch.call_args.kwargs["announcement"])

    async def test_disabled_offline_and_stale_notifications_are_skipped(self):
        await self.record()
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, None)
            self.cfg["ad_settings"]["end_enabled"] = False
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
        self.cfg["ad_settings"]["end_enabled"] = True
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1151):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_newer_break_supersedes_old_queued_completion(self):
        await self.record()
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
            item = self.cog.tool_queue.get_nowait()[2]
            self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))
            new = dict(self.event, started_at=datetime.fromtimestamp(1090, timezone.utc).isoformat())
            await self.cog._record_ad_break(1, "stream", new)
            self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))

    async def test_actual_event_pipeline_records_break_without_channel_alerts(self):
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            self.cog.event_queue.put_nowait((1, "stream", 0, "adbreak", fixtures.time.monotonic(), self.event))
            task = asyncio.create_task(self.cog._event_sender_loop())
            await asyncio.wait_for(self.cog.event_queue.join(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cfg["ad_break"]["end"], 1090)
        self.cog._send_twitch.assert_not_awaited()

    async def test_event_supervisor_tracks_ads_independent_of_warning_and_event_flags(self):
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
        self.assertEqual(seen, [("adbreak",)])

    async def test_previous_stream_break_does_not_notify_in_a_new_stream(self):
        await self.record()
        self.live["stream"] = dict(self.live["stream"], id="new-stream")
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1090):
            await self.cog._tick_ad_end(1, self.cfg, self.live["stream"])
        self.assertEqual(self.cog.tool_queue.qsize(), 0)

    async def test_settings_and_message_view(self):
        await self.cog.ads_end_message(self.ctx, message="Ads done, welcome back!")
        await self.cog.ads_end_message(self.ctx)
        self.assertEqual(self.ctx.send.call_args.args[0], "Ads done, welcome back!")
        await self.cog.ads_end_mode(self.ctx, "announcement")
        self.assertEqual(self.cfg["ad_settings"]["end_mode"], "announcement")
        await self.cog.ads_end_mode(self.ctx, "default")
        self.assertIsNone(self.cfg["ad_settings"]["end_mode"])
        await self.cog.ads_end_enabled(self.ctx, False)
        self.assertFalse(self.cfg["ad_settings"]["end_enabled"])
        self.assertTrue(self.cog.events_wakeup.is_set())
