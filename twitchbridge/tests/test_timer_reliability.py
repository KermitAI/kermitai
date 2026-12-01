import asyncio
import copy
import types
import unittest
from unittest.mock import AsyncMock

import test_stream_tools as fixtures


class TimerReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.cfg["timers"] = {
            "uptime": {"seconds": 3000, "message": "Live for {uptime}", "enabled": True, "live_only": True},
            "other": {"seconds": 600, "message": "Another timer", "enabled": True, "live_only": True}}
        self.cog.tool_configs = {1: self.cfg}
        self.ctx = types.SimpleNamespace(guild=self.guild, send=AsyncMock())

    async def test_ad_warning_edits_do_not_restart_fifty_minute_timer(self):
        await self.cog._tick_tools()
        before = dict(self.cog.timer_due)
        self.assertEqual(len(before), 2)
        await self.cog.ads_message(self.ctx, message="Edited ad warning")
        await self.cog.ads_lead_message(self.ctx, 60, message="New warning")
        self.cog.tool_configs = {1: copy.deepcopy(self.cfg)}
        await self.cog._tick_tools()
        self.assertEqual(self.cog.timer_due, before)
        for key in list(self.cog.timer_due):
            if key[2] == "uptime":
                self.cog.timer_due[key] = 0
        await self.cog._tick_tools()
        item = self.cog.tool_queue.get_nowait()[2]
        self.assertEqual(item["name"], "uptime")

    async def test_message_edit_keeps_deadline_but_interval_change_resets_only_that_timer(self):
        await self.cog._tick_tools()
        before = dict(self.cog.timer_due)
        await self.cog.timer_message(self.ctx, "uptime", message="Updated timer text")
        self.assertEqual(self.cog.timer_due, before)
        await self.cog.timer_interval(self.ctx, "uptime", 1800)
        self.assertTrue(all(key[2] != "uptime" for key in self.cog.timer_due))
        self.assertEqual({k: v for k, v in self.cog.timer_due.items()}, {k: v for k, v in before.items() if k[2] == "other"})
        self.cog.tool_configs = {1: copy.deepcopy(self.cfg)}
        await self.cog._tick_tools()
        self.assertTrue(any(key[2] == "uptime" and key[-1] == 1800 for key in self.cog.timer_due))

    async def test_queued_timer_survives_unrelated_ad_edits_and_still_sends(self):
        await self.cog._tick_tools()
        for key in list(self.cog.timer_due):
            if key[2] == "uptime":
                self.cog.timer_due[key] = 0
        await self.cog._tick_tools()
        await self.cog.ads_message(self.ctx, message="Changed after queueing")
        self.cog._stream_values = AsyncMock(return_value={"uptime": "50m"})
        task = asyncio.create_task(self.cog._tool_send_loop())
        await asyncio.wait_for(self.cog.tool_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.cog._send_twitch.call_args.args[1], "Live for 50m")
        self.assertEqual(self.cog.timer_health[(1, "uptime")]["status"], "Sent")
        await self.cog.timer_status(self.ctx, "uptime")
        self.assertIn("Last result: Sent", self.ctx.send.call_args.args[0])

    async def test_actual_timer_change_still_invalidates_queued_old_message(self):
        await self.cog._tick_tools()
        for key in list(self.cog.timer_due):
            if key[2] == "uptime":
                self.cog.timer_due[key] = 0
        await self.cog._tick_tools()
        item = self.cog.tool_queue.get_nowait()[2]
        self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))
        await self.cog.timer_message(self.ctx, "uptime", message="Changed timer")
        self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))

    async def test_timer_status_reports_failure_and_waiting_for_live(self):
        await self.cog._tick_tools()
        for key in list(self.cog.timer_due):
            if key[2] == "other":
                self.cog.timer_due[key] = 0
        await self.cog._tick_tools()
        from test_bridge import module
        self.cog._send_twitch = AsyncMock(side_effect=module.BridgeError("Twitch unavailable"))
        task = asyncio.create_task(self.cog._tool_send_loop())
        await asyncio.wait_for(self.cog.tool_queue.join(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.cog.timer_status(self.ctx, "other")
        self.assertIn("Twitch unavailable", self.ctx.send.call_args.args[0])
        self.live["stream"] = None
        await self.cog.timer_status(self.ctx, "uptime")
        self.assertIn("Waiting for a live stream", self.ctx.send.call_args.args[0])
