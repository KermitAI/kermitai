import asyncio
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

from test_bridge import module
import test_stream_tools as fixtures


class AdDuplicateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.StreamToolsTests.setUp(self)
        self.cfg["ad_settings"].update(enabled=True, leads=[300, 10, 1])

    async def test_receipts_survive_schedule_switching_and_normalize_timestamp_types(self):
        self.assertTrue(await self.cog._reserve_ad_notice(1, 100, 1))
        self.assertTrue(await self.cog._reserve_ad_notice(1, 400, 1))
        self.assertFalse(await self.cog._reserve_ad_notice(1, 100.0, 1))
        self.assertTrue(await self.cog._reserve_ad_notice(1, 100, 10))
        for at in range(20):
            await self.cog._reserve_ad_notice(1, at + 1000, 1)
        self.assertLessEqual(len(self.cfg["ad_notices"]["history"]), 16)

    async def test_legacy_receipt_migrates_without_allowing_a_duplicate(self):
        self.cfg["ad_notices"] = {"at": "stream:100", "leads": [1]}
        self.assertFalse(await self.cog._reserve_ad_notice(1, 100.0, 1))
        self.assertTrue(await self.cog._reserve_ad_notice(1, 400, 1))
        self.assertFalse(await self.cog._reserve_ad_notice(1, 100, 1))

    def test_late_larger_lead_is_superseded_by_the_one_second_warning(self):
        self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": 1001, "fetched": time.monotonic()}
        self.cog._enqueue_tool(1, "stream", "ad", "ads", "Soon", ad_at=1001, lead=10, revision=0)
        item = self.cog.tool_queue.get_nowait()[2]
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000.5):
            self.assertFalse(self.cog._tool_guard_allowed(self.cfg, item))
            item["lead"] = 1
            self.assertTrue(self.cog._tool_guard_allowed(self.cfg, item))

    async def test_identical_final_text_has_short_persistent_dedup_window(self):
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            self.assertTrue(await self.cog._reserve_final_ad_text(1, "stream", "Ads in one second!"))
        fresh = module.TwitchBridge.__new__(module.TwitchBridge)
        fresh.config = self.cog.config
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1002):
            self.assertFalse(await fresh._reserve_final_ad_text(1, "stream", "Ads in one second!"))
            self.assertTrue(await fresh._reserve_final_ad_text(1, "stream", "Different warning"))
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1008):
            self.assertTrue(await fresh._reserve_final_ad_text(1, "stream", "Different warning"))

    async def test_real_send_guard_suppresses_duplicate_one_second_warning_after_schedule_shift(self):
        self.cog._send_twitch = types.MethodType(module.TwitchBridge._send_twitch, self.cog)
        self.cog.send_lock = asyncio.Lock()
        self.cog.last_send = 0
        self.cfg["broadcaster_auth"] = {"client_id": "client"}
        self.cog._token = AsyncMock(return_value=("client", {"user_id": "bot", "access_token": "token", "scopes": ["user:write:chat"]}))
        self.cog._request = AsyncMock(return_value=(200, {"data": [{"is_sent": True, "message_id": "one"}]}))
        def payload(at):
            self.cog.ad_cache[1] = {"broadcaster_id": "stream", "next_ad_at": at, "fetched": time.monotonic()}
            self.cog._enqueue_tool(1, "stream", "ad", "ads", "Ads in one second!", ad_at=at, lead=1, revision=0)
            return self.cog.tool_queue.get_nowait()[2]
        with patch.object(module.asyncio, "sleep", AsyncMock()):
            with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000.5):
                await self.cog._send_twitch(1, "Ads in one second!", expected_broadcaster="stream", automation_guard=payload(1001))
            with patch.object(fixtures.RUNTIME["time"], "time", return_value=1002.5):
                with self.assertRaisesRegex(module.BridgeError, "Duplicate final ad warning"):
                    await self.cog._send_twitch(1, "Ads in one second!", expected_broadcaster="stream", automation_guard=payload(1003))
        self.cog._request.assert_awaited_once()

    async def test_history_updates_keep_recent_final_receipt(self):
        with patch.object(fixtures.RUNTIME["time"], "time", return_value=1000):
            self.assertTrue(await self.cog._reserve_final_ad_text(1, "stream", "Final"))
            await self.cog._reserve_ad_notice(1, 1001, 1)
            await self.cog._reserve_ad_notice(1, 1003, 1)
            self.assertFalse(await self.cog._reserve_final_ad_text(1, "stream", "Final"))
