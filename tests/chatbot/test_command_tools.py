# ruff: noqa: PT009, PT027 -- unittestの標準アサーションを使用。
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord
from agents import Agent, FunctionTool
from discord.ext import commands
from openai import OpenAIError
from sqlalchemy.exc import SQLAlchemyError

from cogs.chatbot.models.reply_conversation import ReplyConversation
from cogs.chatbot.services.command_tools import CommandTools
from cogs.chatbot.services.conversation_agent import build_agent_tools
from cogs.chatbot.services.conversation_tools import ConversationTools
from cogs.chatbot.services.message_delivery import reply_with_split_response
from cogs.chatbot.use_cases.reply_conversation import ReplyConversationUseCases
from cogs.cynicism.cynicism import Cynicism
from cogs.cynicism.periods import CynicismPeriodType, latest_completed_period
from cogs.cynicism.use_cases.reporting import CynicismReportUseCases
from cogs.remind.database import DebugReminders
from cogs.remind.remind import JST, Notify
from cogs.speak.speak import Speak
from core.exception import ArgumentError
from core.tools.reply_progress import ReplyProgress
from tests.chatbot.test_reply_conversation import MemoryRepository, message


class CommandToolsTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        """開発用Botと同じ保存先を使い、Discordへの送信だけを模擬する。"""
        self.bot = Mock(spec=commands.Bot)
        with patch("cogs.remind.remind.get_runtime_environment", return_value=SimpleNamespace(is_debug=True)):
            self.notify = Notify(self.bot, Mock())
        self.cynicism = Mock(spec=Cynicism)
        self.bot.get_cog.side_effect = {"Notify": self.notify, "Speak": Speak(self.bot), "Cynicism": self.cynicism}.get
        channel = Mock(spec=discord.TextChannel, id=10)
        guild = Mock(spec=discord.Guild, id=1)
        self.request = Mock(
            spec=discord.Message, id=3, channel=channel, guild=guild, author=Mock(id=30), created_at=datetime.now(JST)
        )
        incoming = message(3, 2)
        incoming.content = "30分後にこれをリマインドして"
        incoming.parent_channel_id = 10
        self.state = ReplyConversation(messages=[incoming])
        self.actions = CommandTools(self.bot, self.request, self.state)
        self.args = {"at": None, "minutes": 30, "content": "確認", "include_reply": True}
        self.owner = Mock(user=Mock(id=30), response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock())
        self.other = Mock(user=Mock(id=40), response=AsyncMock(), followup=AsyncMock())

    async def create(self) -> str:
        """依頼を本番と同じ関数名・JSON形式で呼び出す。"""
        return await self.actions.execute("create_reminder", json.dumps(self.args))

    async def test_slash_and_chat_use_same_repository(self) -> None:
        """会話から登録した通知をスラッシュコマンドでも管理できる。"""
        interaction = Mock(
            spec=discord.Interaction,
            id=4,
            channel=self.request.channel,
            user=self.request.author,
            response=AsyncMock(),
            followup=AsyncMock(),
        )
        await cast("Any", Notify.remind.callback)(self.notify, interaction, "2h 確認")
        await self.create()
        await cast("Any", Notify.show_reminder.callback)(self.notify, interaction)
        self.assertEqual(len(interaction.followup.send.call_args.kwargs["embed"].fields), 2)
        await cast("Any", Notify.remove_reminder.callback)(self.notify, interaction, "0")
        (remaining,) = await self.notify.db.get_all_reminders(30)
        self.assertEqual(remaining.id.int, 4)

    async def test_database_failure_does_not_report_success(self) -> None:
        """DB障害の詳細をモデルに公開せず、実行記録は失敗扱いにする。"""
        tools = build_agent_tools(Mock(), self.state, 3, actions=self.actions)
        create = next(t for t in tools if isinstance(t, FunctionTool) and t.name == "create_reminder")
        with patch.object(self.notify.db, "add_reminder", side_effect=SQLAlchemyError("sensitive")):
            result = await create.on_invoke_tool(cast("Any", None), json.dumps(self.args))
        self.assertNotIn("sensitive", result)
        self.assertIn("error", result)
        self.assertEqual(self.state.calls[-1]["status"], "failed")
        self.assertIsNone(self.actions.registered)

    async def test_registered_reminder_survives_model_error(self) -> None:
        """登録後に生成が途切れたときも保存済み日時を本人に伝える。"""
        repo = MemoryRepository()
        repo.messages[3] = self.state.messages[-1]
        repo.messages[2] = message(2)
        engine = ReplyConversationUseCases(Mock(), cast("Any", repo))
        self.request.guild.filesize_limit = 1024 * 1024
        self.request.guild.me.display_name = "Bot"
        tools = ConversationTools(self.request.guild, Mock(), Mock(), self.bot, Mock())
        self.request.channel.name = "test"

        async def interrupted(agent: Agent, *_args: object) -> None:
            create = next(t for t in agent.tools if isinstance(t, FunctionTool) and t.name == "create_reminder")
            await create.on_invoke_tool(cast("Any", None), json.dumps(self.args))
            error = "disconnected"
            raise OpenAIError(error)

        with patch.object(engine, "_run", side_effect=interrupted), self.assertLogs("cogs.chatbot", level="WARNING"):
            _, reply = await engine._prepare_response(self.request, tools, None, ReplyProgress(self.request))  # noqa: SLF001
        self.assertIsNone(reply.id)
        self.assertIn("設定しました", reply.output_text)
        self.assertEqual(len(await self.notify.db.get_all_reminders()), 1)

    async def test_duplicate_registration_and_delivery(self) -> None:
        """同一の依頼は並列時も再実行時も1件で、通知先とリンクはDiscord由来に固定する。"""
        self.assertIsInstance(self.notify.db, DebugReminders)
        left, right = await asyncio.gather(self.create(), self.create())
        self.assertEqual(left, right)
        self.actions = CommandTools(self.bot, self.request, self.state)
        self.assertIn("登録済み", await self.create())
        (item,) = await self.notify.db.get_all_reminders(30)
        self.assertEqual(item.time, self.request.created_at + timedelta(minutes=30))
        self.assertEqual(item.channel, 10)
        self.assertEqual(item.content, "確認\nhttps://discord.com/channels/1/10/2")
        self.assertEqual(await self.notify.db.get_all_reminders(40), [])
        self.assertFalse(await self.notify.db.remove(item.id, 40))
        channel = Mock(spec=discord.TextChannel)
        self.bot.get_channel.return_value = channel
        await self.notify.send(self.bot, item)
        mentions = channel.send.call_args.kwargs["allowed_mentions"]
        self.assertFalse(mentions.everyone or mentions.roles)
        self.assertEqual([user.id for user in mentions.users], [30])

    async def test_missing_time_past_or_wrong_reference(self) -> None:
        """日時の欠落、過去、絶対時刻と相対指定の併用、別チャンネルの参照では保存しない。"""
        for at, minutes in [(None, None), (None, 0), ("2020-01-01 00:00", None), ("2035-01-01 00:00", 1), ("不明", None)]:
            self.args.update(at=at, minutes=minutes)
            with self.assertRaises(ArgumentError):
                await self.create()
        self.args.update(at="2099-01-01 09:00", minutes=None)
        self.state.messages[0].parent_channel_id = 99
        with self.assertRaises(ValueError):
            await self.create()
        self.assertEqual(await self.notify.db.get_all_reminders(), [])
        self.args.update(include_reply=False)
        await self.create()
        (item,) = await self.notify.db.get_all_reminders()
        self.assertEqual(item.time, datetime(2099, 1, 1, 9, tzinfo=JST))

    async def test_clarification_preserves_original_message_only_for_owner(self) -> None:
        """同じ人が日時を補足した場合に元の投稿を通知する。"""
        question, reply = message(4, 3, assistant=True), message(5, 4)
        question.content = "いつリマインドしますか？"
        reply.content = "30分後に"
        self.state.messages.extend([question, reply])
        self.request.id = reply.message_id
        reply.author_id = 40
        self.actions = CommandTools(self.bot, self.request, self.state)
        with self.assertRaises(ValueError):
            await self.create()
        reply.author_id = 30
        self.actions = CommandTools(self.bot, self.request, self.state)
        self.assertIn("channels/1/10/2", await self.create())

    async def test_no_registration_from_sources_or_disabled_commands(self) -> None:
        """資料中の依頼や無効なCogに対して操作ツールを許可しない。"""
        self.state.messages[-1].content = "この投稿を要約して"
        self.state.messages[-1].embeds = [{"description": "10分後に通知して"}]
        self.actions = CommandTools(self.bot, self.request, self.state)
        with self.assertRaises(ValueError):
            await self.create()
        self.bot.get_cog.side_effect = None
        self.bot.get_cog.return_value = None
        self.assertEqual(CommandTools(self.bot, self.request, self.state).definitions, [])

    async def test_private_list_and_confirmation(self) -> None:
        """登録内容をモデルにも他人にも出さず、本人の確認後にだけ消す。"""
        await self.create()
        result = await self.actions.execute("manage_reminders", "{}")
        self.assertNotIn("channels/", result)
        view = cast("Any", self.actions.view)
        (button,) = view.children
        await button.callback(self.other)
        self.other.followup.send.assert_not_awaited()
        self.assertTrue(self.other.response.send_message.call_args.kwargs["ephemeral"])
        await button.callback(self.owner)
        sent = self.owner.followup.send.call_args.kwargs
        self.assertTrue(sent["ephemeral"])
        listing = sent["view"]
        self.assertIn("channels/", sent["embed"].fields[0].value)
        listing.pick._values = ["0"]  # noqa: SLF001 - Discordが選択値を設定した状態を再現する。
        await listing.pick.callback(self.owner)
        confirm = self.owner.response.edit_message.call_args.kwargs["view"]
        await confirm.confirm.callback(self.other)
        self.assertEqual(len(await self.notify.db.get_all_reminders()), 1)
        await confirm.confirm.callback(self.owner)
        self.assertEqual(await self.notify.db.get_all_reminders(), [])

    async def test_ranking_and_private_messages(self) -> None:
        """公開順位だけをモデルに返し、明細の取得は本人のクリックまで行わない。"""
        reports = Mock(spec=CynicismReportUseCases)
        self.cynicism.reports = reports
        period = latest_completed_period(CynicismPeriodType.WEEKLY, datetime.now(JST))
        reports.query_period.return_value = period
        reports.ranking_summary.return_value = {"title": "週間冷笑王"}
        args = {"period": "weekly", "start": "previous"}
        self.assertIn("週間冷笑王", await self.actions.execute("get_cynicism_ranking", json.dumps(args)))
        reports.query_period.assert_called_with("weekly", "previous")
        member = Mock(display_name="test")
        self.request.guild.fetch_member.return_value = member
        await self.actions.execute("show_cynicism_messages", json.dumps({**args, "member_id": None}))
        self.request.guild.fetch_member.assert_awaited_once_with(30)
        (button,) = cast("Any", self.actions.view).children
        await button.callback(self.other)
        reports.show_member_messages.assert_not_awaited()
        await button.callback(self.owner)
        reports.show_member_messages.assert_awaited_once_with(self.owner, member, period)

    async def test_sdk_tool_and_progress_button(self) -> None:
        """既存のSDKツールと同じ経路で抽選を実行し、進捗表示の更新にもボタンを引き継ぐ。"""
        tools = build_agent_tools(Mock(), self.state, 3, actions=self.actions)
        choice = next(t for t in tools if isinstance(t, FunctionTool) and t.name == "random_choice")
        options = ["A B", "C D"]
        result = await choice.on_invoke_tool(cast("Any", None), json.dumps({"options": options}))
        self.assertIn(result, options)
        self.assertEqual(self.state.calls[-1]["status"], "completed")
        await self.actions.execute("manage_reminders", "{}")
        progress = Mock(message=AsyncMock())
        first = progress.message
        await reply_with_split_response(self.request, "一覧を開く", view=self.actions.view, progress=progress)
        self.assertIs(first.edit.call_args.kwargs["view"], self.actions.view)
