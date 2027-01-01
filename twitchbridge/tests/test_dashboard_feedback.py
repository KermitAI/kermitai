import asyncio
import copy
import time
import types
from datetime import datetime
from unittest.mock import AsyncMock, patch

import unittest
import test_commands as command_fixtures
import test_stream_tools as stream_fixtures
RUNTIME=stream_fixtures.RUNTIME
from test_bridge import policy


class AudienceFeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        command_fixtures.CommandTests.setUp(self)

    async def test_selected_roles_use_badges_and_follower_checks(self):
        record = self.cfg["custom_commands"]["hello"]
        record.update(permissions=["vip"], cooldown=0)
        self.assertIsNone(await self.cog._prepare_command(1,"hello","","twitch",0,"Viewer",badges=[]))
        self.assertIsNotNone(await self.cog._prepare_command(1,"hello","","twitch",0,"Viewer",badges=[{"set_id":"vip"}]))
        record["permissions"] = ["leadmod"]
        self.assertIsNone(await self.cog._prepare_command(1,"hello","","twitch",1,"Mod",badges=[{"set_id":"moderator"}]))
        self.assertIsNotNone(await self.cog._prepare_command(1,"hello","","twitch",1,"Lead",badges=[{"set_id":"lead_moderator"}]))
        record["permissions"] = ["subscriber"]
        self.assertIsNotNone(await self.cog._prepare_command(1,"hello","","twitch",0,"Founder",badges=[{"set_id":"founder"}]))
        record["permissions"] = ["follower"]
        self.cog._followage = AsyncMock(return_value="Not following this channel")
        self.assertIsNone(await self.cog._prepare_command(1,"hello","","twitch",0,"Viewer",twitch_id="42"))
        self.cog._followage.return_value = "1 month"
        self.assertIsNotNone(await self.cog._prepare_command(1,"hello","","twitch",0,"Viewer",twitch_id="42"))

    async def test_user_allowlist_checks_stable_ids_in_addition_to_roles(self):
        self.cfg["custom_commands"]["hello"].update(permissions=["everyone"],allowed_users=[{"id":"42","login":"oldname"}],cooldown=0)
        self.assertIsNone(await self.cog._prepare_command(1,"hello","","twitch",2,"Broadcaster",twitch_id="1"))
        self.assertIsNotNone(await self.cog._prepare_command(1,"hello","","twitch",0,"NewName",twitch_id="42"))


class TimerFeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stream_fixtures.StreamToolsTests.setUp(self)

    async def test_aligned_timer_repeats_from_stream_start_and_claim_survives_reload(self):
        self.cfg["timers"]={"care":{"seconds":120,"start_offset":60,"min_messages":0,"enabled":True,"live_only":True,"message":"Water"}}
        self.cfg["stream_timer_notices"]={}
        self.cog.tool_configs={1:self.cfg}
        started=datetime.fromisoformat(self.live["stream"]["started_at"].replace("Z","+00:00")).timestamp()
        with patch.object(RUNTIME['time'],'time',return_value=started+59):
            await self.cog._tick_tools()
        self.assertTrue(self.cog.tool_queue.empty())
        with patch.object(RUNTIME['time'],'time',return_value=started+60):
            await self.cog._tick_tools()
            self.assertEqual(self.cog.tool_queue.qsize(),1)
            self.cog.stream_timer_claimed.clear()
            await self.cog._tick_tools()
            self.assertEqual(self.cog.tool_queue.qsize(),1)
        with patch.object(RUNTIME['time'],'time',return_value=started+180):
            await self.cog._tick_tools()
        self.assertEqual(self.cog.tool_queue.qsize(),2)

    async def test_activity_threshold_uses_recent_chat_and_delays_timer(self):
        self.cfg["timers"]={"care":{"seconds":10,"min_messages":2,"activity_window":60,"enabled":True,"live_only":True,"message":"Water"}}
        self.cog.tool_configs={1:self.cfg}
        now=time.monotonic();key=(1,"stream","care","s1",10);self.cog.timer_due[key]=now-1
        self.cog.chat_line_history[(1,"stream","s1")]=[now-70,now-5]
        await self.cog._tick_tools();self.assertTrue(self.cog.tool_queue.empty())
        self.cog.chat_line_history[(1,"stream","s1")].append(now)
        await self.cog._tick_tools();self.assertEqual(self.cog.tool_queue.qsize(),1)

    async def test_trigger_edit_and_counter_trigger(self):
        ctx=types.SimpleNamespace(guild=self.guild,send=AsyncMock())
        self.cfg["chat_triggers"]={"love":{"word":"old","message":"old","enabled":False,"cooldown":90}}
        await self.cog.trigger_edit(ctx,"love","mod love",message="New {user}")
        self.assertEqual(self.cfg["chat_triggers"]["love"],{"word":"mod love","message":"New {user}","enabled":False,"cooldown":90})
        await self.cog.counter_trigger(ctx,"deaths")
        self.assertEqual(self.cfg["response_counters"]["deaths"],1)

    async def test_chat_worker_records_messages_for_activity_requirements(self):
        self.cog._record_presence=AsyncMock()
        self.cog._global_trigger_records=AsyncMock(return_value={})
        task=asyncio.create_task(self.cog._tool_chat_loop())
        await self.cog.tool_chat_queue.put((1,"stream",self.event))
        await asyncio.wait_for(self.cog.tool_chat_queue.join(),1)
        task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(len(self.cog.chat_line_history[(1,"stream","s1")]),1)


class EventFeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import test_events
        self.fixtures = test_events.EventTests
        self.fixtures.setUp(self)
        self.message=types.MethodType(self.fixtures.message,self)

    async def test_each_event_can_choose_its_own_delivery_mode(self):
        self.cfg["channel_events"].update(mode="chat",modes={"follow":"announcement"})
        self.fixtures.notify(self,"follow")
        await self.fixtures.drain(self)
        self.assertTrue(self.cog._send_twitch.call_args.kwargs["announcement"])
        self.fixtures.notify(self,"subscribe",message_id="other")
        await self.fixtures.drain(self)
        self.assertFalse(self.cog._send_twitch.call_args.kwargs["announcement"])
        ctx=types.SimpleNamespace(guild=self.guild,send=AsyncMock())
        await self.cog.event_type_mode(ctx,"follow","chat")
        self.assertEqual(self.cfg["channel_events"]["modes"]["follow"],"chat")
