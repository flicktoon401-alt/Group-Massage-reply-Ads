"""Offline regression tests. No real credentials or outbound requests."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, API_ID="1", API_HASH="fake", SESSION_STRING="",
                SUPABASE_URL="https://example.invalid", SUPABASE_KEY="fake"):
    import bot


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = AsyncMock()
        self.client.is_connected = Mock(return_value=True)
        self.client.get_me.return_value = SimpleNamespace(id=1)
        self.enterContext(patch.object(bot, "client", self.client, create=True))
        self.enterContext(patch.object(bot, "telegram_ready", False))
        self.enterContext(patch.multiple(bot, next_send={}, group_senders={}, startup_ready_at=0, flood_until=0))

    async def test_ping_does_not_need_supabase(self):
        event = SimpleNamespace(raw_text="/ping", reply=AsyncMock())
        with patch.object(bot, "get_settings") as db:
            await bot.commands(event)
            db.assert_not_called()
        self.assertIn("Pong", event.reply.call_args.args[0])

    async def test_http_status(self):
        for ready, connected, method, code in [
            (False, True, "GET", 503), (True, True, "GET", 200),
            (True, True, "HEAD", 200), (True, False, "HEAD", 503),
        ]:
            bot.telegram_ready = ready
            self.client.is_connected.return_value = connected
            reader = asyncio.StreamReader()
            reader.feed_data(f"{method} / HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            writer = Mock(drain=AsyncMock())
            await bot.handle_http(reader, writer)
            response = b"".join(call.args[0] for call in writer.write.call_args_list)
            self.assertTrue(response.startswith(f"HTTP/1.1 {code} ".encode()))
            self.assertEqual(response.endswith(b"\r\n\r\n"), method == "HEAD")
            writer.close.assert_called_once()

    async def test_clean_disconnect_restarts_once_without_overlapping_tasks(self):
        running = set()
        started = []
        async def worker():
            name = asyncio.current_task().get_name()
            started.append(name)
            running.add(name)
            try:
                await asyncio.Event().wait()
            finally:
                running.remove(name)

        async def disconnected():
            await asyncio.sleep(0)
            self.assertTrue(bot.telegram_ready)
            self.assertEqual(running, {"sender", "maintenance", "heartbeat"})

        self.client.run_until_disconnected.side_effect = disconnected
        for name in ("sender_loop", "maintenance_loop", "check_telegram"):
            self.enterContext(patch.object(bot, name, worker))
        real_sleep = asyncio.sleep
        delays = []
        async def sleep(seconds):
            if seconds == 0:
                return await real_sleep(0)
            self.assertFalse(running)
            self.assertFalse(bot.telegram_ready)
            delays.append(seconds)
            if len(delays) == 2:
                raise asyncio.CancelledError

        with patch.object(asyncio, "sleep", sleep), self.assertLogs("userbot", level="WARNING") as logs:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(bot.supervise(), 2)
        self.assertFalse(any("ERROR" in s for s in logs.output), logs.output)
        self.assertEqual(delays, [5, 10])
        self.assertEqual(self.client.connect.await_count, 2)
        self.assertEqual(self.client.disconnect.await_count, 2)
        self.assertEqual(started.count("sender"), 2)

    async def test_stalled_telegram_times_out(self):
        async def stall(*args):
            await asyncio.Event().wait()
        self.client.side_effect = stall
        with patch.object(bot, "CHECK_TIMEOUT", .01), patch.object(asyncio, "sleep", AsyncMock()), self.assertLogs("userbot"):
            bot.telegram_ready = True
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(bot.check_telegram(), 1)
        self.assertEqual(self.client.await_count, 2)
        self.assertFalse(bot.telegram_ready)

    async def test_one_transient_ping_failure_recovers(self):
        self.client.side_effect = [TimeoutError, object()]
        bot.telegram_ready = True
        readiness = []
        async def sleep(seconds):
            readiness.append(bot.telegram_ready)
            if len(readiness) == 3:
                raise asyncio.CancelledError
        with patch.object(asyncio, "sleep", sleep), self.assertLogs("userbot", level="INFO"):
            with self.assertRaises(asyncio.CancelledError):
                await bot.check_telegram()
        self.assertEqual(readiness, [True, False, True])

    async def test_status_reports_supabase_failure(self):
        event = SimpleNamespace(raw_text="/status", reply=AsyncMock())
        response = bot.httpx.Response(503, text="unavailable",
                                      request=bot.httpx.Request("GET", bot.TABLE_URL))
        with patch.object(bot, "http", AsyncMock(), create=True), self.assertLogs("userbot"):
            bot.http.get.return_value = response
            await bot.commands(event)
            self.assertIn("Supabase error 503", event.reply.call_args.args[0])

    async def test_unauthorized_no_interactive_login(self):
        self.client.get_me.return_value = None
        with self.assertLogs("userbot"), self.assertRaises(bot.InvalidSession):
            await bot.supervise()
        self.client.disconnect.assert_awaited_once()
        self.client.start.assert_not_called()

    async def test_floodwait_respected(self):
        self.client.connect.side_effect = bot.FloodWaitError(request=None, capture=90)
        with patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError) as sleep, self.assertLogs("userbot"):
            with self.assertRaises(asyncio.CancelledError):
                await bot.supervise()
            sleep.assert_awaited_once_with(91)

    async def test_no_immediate_resend(self):
        self.client.get_entity.return_value = bot.Chat(21, "Test", None, 10, None, 1)
        self.client.send_message.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await bot.scheduled_post("@example", "test", {}, 120, bot.post_generation)
        self.assertGreater(bot.next_send["@example"] - bot.clock(), 115)
        self.client.send_message.assert_awaited_once()

    async def test_real_telethon_handler_registration(self):
        async def check():
            handlers = bot.client.list_event_handlers()
            self.assertEqual([pair[0] for pair in handlers], [bot.commands, bot.on_join, bot.auto_reply])
            self.assertTrue(handlers[2][1].incoming)
            self.assertTrue(handlers[0][1].outgoing)
            self.assertEqual(handlers[0][1].chats, "me")
            await bot.client.disconnect()
        with patch.object(bot, "supervise", check), patch.object(asyncio, "start_server", new=AsyncMock()):
            await bot.main()
        self.assertTrue(bot.http.is_closed)

class ReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import copy
        self.db = dict(reply_enabled=False, reply_text=None, reply_groups={},
                       enabled=True, message='ad', group_target='@ads')
        async def read():
            return copy.deepcopy(self.db)
        async def save(**fields):
            self.db.update(copy.deepcopy(fields))
        self.now = 1000.0
        self.waits = []
        async def advance(seconds):
            self.waits.append(seconds)
            self.now += seconds
        self.enterContext(patch.multiple(bot, clock=lambda: self.now, pause=advance,
                                        group_senders={}, startup_ready_at=0, pending_replies=set(),
                                        next_send={}, flood_until=0, post_generation=0, reply_generation=0))
        self.client = Mock()
        self.client.send_message = AsyncMock()
        self.client.get_entity = AsyncMock(return_value=bot.Channel(42, "Test", None, None, megagroup=True))
        self.key = -1000000000042
        self.enterContext(patch.object(bot, "client", self.client, create=True))
        self.enterContext(patch.multiple(bot, get_settings=read, update_settings=save, ME_ID=99,
                                        reply_config=None, reply_lock=asyncio.Lock(), group_locks={},
                                        reply_pause_until=0, reply_retry_after=0))

    async def command(self, text):
        event = SimpleNamespace(raw_text=text, reply=AsyncMock(), message=SimpleNamespace(entities=[]))
        await bot.commands(event)
        return event.reply.call_args.args[0]

    def event(self, user, mid, **kwargs):
        data = dict(chat_id=self.key, id=mid, sender_id=user, is_group=True, is_private=False,
                    out=False, get_sender=AsyncMock(return_value=bot.User(user)), reply=AsyncMock())
        data.update(kwargs)
        return SimpleNamespace(**data)

    async def setup_group(self, active=(1,2)):
        async def history(entity, limit):
            self.assertEqual(limit, 100)
            for uid in (*active, 99, 500):
                yield SimpleNamespace(id=0, sender=bot.User(uid, bot=uid==500), sender_id=uid, action=None)
        self.client.iter_messages = history
        self.assertIn("✅", await self.command("/addreplygroup @test"))
        self.assertIn("✅", await self.command("/setreply Hi **friend** 👋"))
        self.assertFalse(self.db["reply_enabled"])
        self.assertIn("✅", await self.command("/replyon"))

    def group(self):
        return self.db["reply_groups"][str(self.key)]

    async def test_round_with_new_user_and_reset(self):
        await self.setup_group()
        self.assertEqual(self.group()["target"], [1,2])
        for i, (user, sent) in enumerate([(1,1),(1,0),(3,1),(1,0),(2,1),(1,1),(2,1),(1,0),(3,1)], 1):
            event = self.event(user, i)
            await bot.auto_reply(event)
            self.assertEqual(event.reply.await_count, sent, i)
            if sent:
                event.reply.assert_awaited_once_with('Hi **friend** 👋', link_preview=False, parse_mode=None)
        self.assertEqual(self.group()["round"], 3)
        self.assertEqual(self.group()["target"], [1,2,3])
        self.assertEqual(self.group()["replied"], [])

    async def test_restart_and_replayed_event(self):
        await self.setup_group()
        await bot.auto_reply(self.event(1, 1))
        bot.reply_config = None
        same = self.event(1, 2)
        await bot.auto_reply(same)
        same.reply.assert_not_awaited()
        last = self.event(2, 3)
        await bot.auto_reply(last)
        bot.reply_config = None
        await bot.auto_reply(last)
        last.reply.assert_awaited_once()

    async def test_simultaneous_messages(self):
        await self.setup_group()
        first = self.event(1, 10)
        first.get_sender.side_effect = lambda: bot.User(1)
        async def slow(*args, **kw):
            await asyncio.sleep(.01)
        first.reply.side_effect = slow
        second = self.event(1, 11)
        await asyncio.gather(bot.auto_reply(first), bot.auto_reply(second))
        first.reply.assert_awaited_once()
        second.reply.assert_not_awaited()

    async def test_skips(self):
        await self.setup_group()
        for event in [self.event(99, 1), self.event(1, 2, out=True),
                      self.event(2, 3, chat_id=-77), self.event(4, 4, is_private=True),
                      self.event(5, 5, is_group=False), self.event(-555, 6),
                      self.event(6, 7, get_sender=AsyncMock(return_value=bot.User(6,bot=True)))]:
            await bot.auto_reply(event)
            event.reply.assert_not_awaited()
        self.assertEqual(self.group()["replied"], [])

    async def test_groups_are_independent_and_protected(self):
        await self.setup_group()
        self.client.get_entity.return_value = bot.Chat(5, "Second", None, 20, None, 1)
        self.assertIn("✅", await self.command("/addreplygroup -5"))
        a, b = self.event(1, 1), self.event(1, 2, chat_id=-5)
        await asyncio.gather(bot.auto_reply(a), bot.auto_reply(b))
        a.reply.assert_awaited_once()
        b.reply.assert_awaited_once()
        for g in self.db['reply_groups'].values():
            self.assertEqual(g['replied'], [1])
        self.assertEqual(bot.build_protected(self.db)[0], {42, 5})

    async def test_admin_controls_and_legacy_features(self):
        self.assertIn("Pehle", await self.command("/replyon"))
        await self.setup_group()
        await bot.auto_reply(self.event(1, 1))
        self.assertIn('1/2', await self.command('/replystatus'))
        await self.command('/replyoff')
        ignored = self.event(2, 2)
        await bot.auto_reply(ignored)
        ignored.reply.assert_not_awaited()
        self.assertEqual(self.group()['replied'], [1])
        self.assertIn('Round 2', await self.command('/replyreset 1'))
        await self.command('/replyon')
        await self.command('/removereplygroup 1')
        self.assertFalse(self.db['reply_enabled'])
        self.assertEqual(self.db['reply_groups'], {})
        self.assertEqual(self.db['message'], 'ad')
        self.assertTrue(self.db['enabled'])

    async def test_empty_history(self):
        await self.setup_group(active=())
        for i, uid in enumerate([1,1,2],1):
            await bot.auto_reply(self.event(uid,i))
        self.assertEqual(self.group()['target'], [1,2])
        self.assertEqual(self.group()['round'], 2)

    async def test_failed_send_does_not_count(self):
        await self.setup_group()
        first = self.event(1, 1)
        first.reply.side_effect = ConnectionError
        with self.assertLogs('userbot'):
            await bot.auto_reply(first)
        self.assertEqual(self.group()['replied'], [])
        again = self.event(1, 2)
        await bot.auto_reply(again)
        again.reply.assert_awaited_once()

    async def test_no_private_chat_or_broadcast_channel(self):
        for target in (bot.User(1), bot.Channel(90,'Channel',None,None,broadcast=True)):
            self.client.get_entity.return_value = target
            with self.assertRaises(ValueError):
                await bot.resolve_reply_group('@no')

    async def test_floodwait(self):
        await self.setup_group()
        event = self.event(1, 1)
        event.reply.side_effect = bot.FloodWaitError(request=None, capture=120)
        with self.assertLogs("userbot"):
            await bot.auto_reply(event)
        other = self.event(2, 2)
        await bot.auto_reply(other)
        other.reply.assert_not_awaited()
        self.assertEqual(self.group()['replied'], [])

    async def test_history_is_only_a_seed(self):
        async def history(entity, limit):
            yield SimpleNamespace(id=50, sender=bot.User(1), sender_id=1, action=None)
        self.client.iter_messages = history
        await self.command('/addreplygroup @test')
        await self.command('/setreply hello')
        await self.command('/replyon')
        old = self.event(1, 50)
        await bot.auto_reply(old)
        old.reply.assert_not_awaited()
        fresh = self.event(1, 51)
        await bot.auto_reply(fresh)
        fresh.reply.assert_awaited_once()

    async def test_stop_while_resolving_sender(self):
        await self.setup_group()
        async def stop():
            await self.command('/replyoff')
            return bot.User(1)
        event = self.event(1, 9)
        event.get_sender.side_effect = stop
        await bot.auto_reply(event)
        event.reply.assert_not_awaited()

    async def test_ad_then_reply_then_ad_same_group(self):
        await self.setup_group()
        await bot.scheduled_post('@ads', 'ad', {}, 30, bot.post_generation)
        self.now += 7
        reply = self.event(1, 1)
        await bot.auto_reply(reply)
        self.assertEqual(self.waits, [23])
        self.now += 10
        await bot.scheduled_post('@ads', 'ad', {}, 30, bot.post_generation)
        self.assertEqual(self.waits, [23, 20])
        self.assertEqual(self.client.send_message.await_count, 2)
        reply.reply.assert_awaited_once()

    async def test_concurrent_ad_and_reply(self):
        await self.setup_group()
        times = []
        async def send(*args, **kwargs):
            times.append(self.now)
            await asyncio.sleep(0)
        self.client.send_message.side_effect = send
        event = self.event(1, 1)
        event.reply.side_effect = send
        await asyncio.gather(bot.auto_reply(event),
                             bot.scheduled_post('@ads', 'ad', {}, 30, bot.post_generation))
        self.assertEqual(times, [1000, 1030])

    async def test_test_command_and_independent_groups(self):
        await self.setup_group()
        await bot.auto_reply(self.event(1, 1))
        other = bot.Chat(5, "Second", None, 20, None, 1)
        await bot.send_post(other, 'other', {})
        self.assertEqual(self.waits, [])
        with patch.object(bot, "GROUP_GAP", 0):
            await self.command('/test')
        self.assertEqual(self.waits, [30])

    async def test_custom_reply_interval_persists_and_does_not_delay_ads(self):
        await self.setup_group()
        self.assertIn("minimum 30", await self.command("/setreplyinterval 15"))
        self.assertIn("90 sec", await self.command("/setreplyinterval 90"))
        bot.reply_config = None
        self.assertIn("90 sec", await self.command("/replystatus"))
        await bot.auto_reply(self.event(1, 1))
        await bot.scheduled_post('@ads', 'ad', {}, 30, bot.post_generation)
        self.assertEqual(self.now, 1030)
        await bot.auto_reply(self.event(2, 2))
        self.assertEqual(self.now, 1090)
        self.assertEqual(self.group()["round"], 2)

    async def test_stop_during_wait_cancels_reply(self):
        await self.setup_group()
        await bot.auto_reply(self.event(1, 1))
        event = self.event(2, 2)
        async def stop(seconds):
            self.now += seconds
            await self.command('/replyoff')
        with patch.object(bot, "pause", stop):
            await bot.auto_reply(event)
        event.reply.assert_not_awaited()
        self.assertEqual(self.group()['replied'], [1])
        self.assertFalse(bot.pending_replies)

    async def test_stop_during_wait_cancels_ad(self):
        await self.setup_group()
        await bot.auto_reply(self.event(1, 1))
        async def stop(seconds):
            self.now += seconds
            await self.command('/off')
        with patch.object(bot, "pause", stop):
            await bot.scheduled_post('@ads', 'ad', {}, 30, bot.post_generation)
        self.client.send_message.assert_not_awaited()
        self.assertNotIn('@ads', bot.next_send)

    async def test_slow_mode_retries_and_counts_only_once(self):
        await self.setup_group()
        event = self.event(1, 1)
        event.reply.side_effect = [bot.SlowModeWaitError(request=None, capture=40), None]
        await bot.auto_reply(event)
        self.assertEqual(self.waits, [41])
        self.assertEqual(event.reply.await_count, 2)
        self.assertEqual(self.group()['replied'], [1])
        await bot.auto_reply(self.event(2, 2))
        self.assertEqual(self.waits, [41, 30])

    async def test_reply_after_two_replies_does_not_ignore_new_round(self):
        await self.setup_group()
        for mid, user in enumerate((1,2,1), 1):
            await bot.auto_reply(self.event(user,mid))
        self.assertEqual(self.waits, [30,30])

    async def test_custom_wait_does_not_hold_group_slot(self):
        await self.setup_group()
        await self.command('/setreplyinterval 120')
        await bot.auto_reply(self.event(1, 1))
        self.now += 30
        async def wait(seconds):
            if self.now == 1030:
                await asyncio.wait_for(bot.scheduled_post('@ads','ad',{},30,bot.post_generation),1)
                self.client.send_message.assert_awaited_once()
            self.now += seconds
        with patch.object(bot, "pause", wait):
            await bot.auto_reply(self.event(2, 2))
        self.assertEqual(self.now,1120)
        self.assertEqual(self.group()['round'], 2)

    async def test_scheduler_does_not_stall_second_group(self):
        await self.setup_group()
        self.db["group_target"] = "@one,@two"
        self.client.get_entity.side_effect = [
            bot.Channel(42, "Test", None, None, megagroup=True),
            bot.Chat(5, "Second", None, 20, None, 1)]
        await bot.auto_reply(self.event(1, 1))
        waiting = asyncio.Event()
        release = asyncio.Event()
        sent = asyncio.Event()

        async def hold(seconds):
            waiting.set()
            await release.wait()
            self.now += seconds

        async def record(*args, **kwargs):
            sent.set()

        self.client.send_message.side_effect = record
        with patch.multiple(bot, pause=hold, GROUP_GAP=0):
            task = asyncio.create_task(bot.sender_loop())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                await asyncio.wait_for(sent.wait(), 1)
                self.assertEqual(self.client.send_message.call_args.args[0].id, 5)
                sent.clear()
                release.set()
                await asyncio.wait_for(sent.wait(), 1)
                self.assertEqual(self.client.send_message.call_args.args[0].id, 42)
                self.assertEqual(self.now, 1030)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
