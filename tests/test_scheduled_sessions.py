import importlib
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
plugin = importlib.import_module(f"{ROOT.name}.main")
history = importlib.import_module(f"{ROOT.name}.wordcloud_core.history_manager")


def onebot(name):
    return Mock(meta=Mock(return_value=SimpleNamespace(name="aiocqhttp", id=name)))


class ScheduledSessionsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(history.Base.metadata.create_all)
        sessions = async_sessionmaker(engine)
        self.manager = history.HistoryManager.__new__(history.HistoryManager)
        self.manager.db = SimpleNamespace(get_db=sessions)
        self.bot = plugin.WordCloudPlugin.__new__(plugin.WordCloudPlugin)
        self.bot.context = SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[onebot("first")]),
            send_message=AsyncMock(return_value=True),
        )
        self.manager.context = self.bot.context
        self.bot.history_manager = self.manager
        self.bot.config = {"min_messages_for_auto_wordcloud": 1, "show_user_ranking": True}
        self.bot.enabled_groups = {"10001"}
        self.bot.wordcloud_generator = Mock()
        self.bot.wordcloud_generator.generate_wordcloud.return_value = ("cloud.png", Path("cloud.png"))
        now = int(time.time())
        async with sessions.begin() as db:
            for session, name, message in [
                ("aiocqhttp_group_10001", "old name", "first message"),
                ("first:GroupMessage:10001", "new name", "second message"),
            ]:
                db.add(history.MessageHistory(session_id=session, sender_id="member", sender_name=name,
                                              message=message, timestamp=now, is_group=True))

    async def test_framework_initializes_scheduler_once(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(plugin.StarTools, "get_data_dir", return_value=Path(tmp)),
            patch.object(plugin.WordCloudPlugin, "_ensure_resource_files"),
            patch.object(plugin.WordCloudPlugin, "_init_wordcloud_generator"),
            patch.object(plugin, "HistoryManager", return_value=self.manager),
            patch.object(plugin, "TaskScheduler"),
            patch.object(plugin.WordCloudPlugin, "_setup_scheduled_tasks") as register,
        ):
            bot = plugin.WordCloudPlugin(self.bot.context, {})
            await bot.initialize()
            await asyncio.sleep(0)
            register.assert_called_once()

    async def test_scheduled_jobs_merge_aliases_before_render_and_send(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(plugin.constant_module, "DATA_DIR", tmp):
            await self.bot.daily_generate_wordcloud()
        send = self.bot.context.send_message
        self.assertEqual([call.args[0] for call in send.await_args_list], ["first:GroupMessage:10001"] * 2)
        ranking = str(send.await_args_list[1].args[1].chain[0].text)
        self.assertIn("贡献: 2 条", ranking)
        self.bot.wordcloud_generator.generate_wordcloud.assert_called_once()
        self.assertEqual(self.bot.wordcloud_generator.process_texts.call_args.args[0], ["first message", "second message"])
        send.reset_mock()
        with patch.object(plugin.asyncio, "sleep", new=AsyncMock()):
            await self.bot.auto_generate_wordcloud()
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], "first:GroupMessage:10001")
        self.assertIn("2条消息", send.await_args.args[1].chain[0].text)
        self.assertEqual(await self.manager.get_message_count_for_days("aiocqhttp_group_10001", 7), 1)
        self.assertEqual(await self.manager.get_messages_by_timestamp_range(
            ["aiocqhttp_group_10001", "first:GroupMessage:10001"], 0, int(time.time()), limit=1
        ), ["first message"])

    def test_distinct_accounts_and_private_chats(self):
        self.bot.context.platform_manager.platform_insts.append(onebot("second"))
        keys = ["aiocqhttp_group_10001", "first:GroupMessage:10001", "second:GroupMessage:10001",
                "first:GroupMessage:20002_10001", "first:FriendMessage:10001"]
        self.assertEqual(self.bot._scheduled_sessions(keys), {
            keys[1]: [keys[1], keys[3]], keys[2]: [keys[2]], keys[4]: [keys[4]],
        })
        event = Mock(get_group_id=lambda: "10001", get_platform_name=lambda: "aiocqhttp",
                     get_platform_id=lambda: "second")
        self.assertEqual(self.manager.session_for_event(event), keys[2])
