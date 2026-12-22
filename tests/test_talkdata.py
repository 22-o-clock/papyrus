import unittest
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

from cogs.talkdata.database import TALKDATA_SCHEMA, TALKDATA_TEST_SCHEMA, MessageLog, TalkDataNotFoundError, get_talkdata_schema
from cogs.talkdata.talkdata import DELETED_STATUS, TalkData, _send_history, format_upsert_result, insert_message
from core.runtime_environment import BotEnvironment
from core.tools.discord_markdown import DISCORD_CONTENT_LIMIT, discord_length
from core.tools.replies import UNAVAILABLE_REPLY_PREFIX
from core.tools.reply_progress import PREPARING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    """保存した本文を改変せず履歴を表示できることを検証する。"""

    async def test_skip_transient_reply(self) -> None:
        """Papyrus自身の回答準備中の投稿を編集履歴に含めません。"""
        progress = Mock(content=PREPARING)
        progress.author = progress.guild.me
        await insert_message(self.session, progress)
        self.session.scalar.assert_not_awaited()
        self.session.execute.assert_not_awaited()

    def setUp(self) -> None:
        self.cog = object.__new__(TalkData)
        self.cog.db = Mock()
        self.session = AsyncMock()
        session_context = AsyncMock()
        session_context.__aenter__.return_value = self.session
        self.cog.db.session.return_value = session_context
        self.interaction = Mock(channel_id=2, guild_id=1, guild=Mock(id=1))
        self.interaction.response.defer = AsyncMock()
        self.interaction.followup.send = AsyncMock()
        self.message = Mock(
            post_time=datetime(2026, 1, 1, tzinfo=UTC),
            status=DELETED_STATUS,
            reply_id=123,
            reply_edit_count=2,
            content="[原文🍎](https://example.com)",
            attachment="https://example.com/doc",
        )

        result = Mock()
        result.all.return_value = [self.message]
        self.session.scalars.return_value = result

    async def test_missing_reply_retains_history(self) -> None:
        """返信元だけがDBにない場合も本文・投稿日時・添付を表示する。"""
        self.cog.db.get_message_log = AsyncMock(side_effect=TalkDataNotFoundError)
        # Cogにバインドされる前のコールバックには第1引数でCogを渡す。
        callback = cast("Callable[..., Awaitable[None]]", TalkData.get_depreciated_message.callback)
        with self.assertLogs("cogs.talkdata.talkdata", level="WARNING"):
            await callback(self.cog, self.interaction, Mock(id=3, display_name="member"))
        self.interaction.response.defer.assert_awaited_once_with(thinking=True)
        self.interaction.followup.send.assert_awaited_once()
        content = self.interaction.followup.send.await_args.args[0]
        expected = (
            f"2026-01-01 09:00:00\n{UNAVAILABLE_REPLY_PREFIX}{self.message.content}\n<https://example.com/doc>\n\n(削除済)"
        )
        if not content.endswith(expected):
            self.fail(content)

    async def test_history_links_to_saved_reply_version(self) -> None:
        """引用の装飾と履歴本体を区別する。"""
        lookup = AsyncMock(return_value=MessageLog("member", 2, "前🍎後 https://ex.com"))
        self.cog.db.get_message_log = lookup
        self.session.get.return_value = Mock(display_name="member")
        self.message.id = 456
        self.message.author.id = 3
        self.message.jump_url = "https://discord.com/channels/1/2/456"
        await self.cog.get_message_history(self.interaction, self.message)
        lookup.assert_awaited_once_with(self.session, 123, 2)
        self.interaction.response.defer.assert_awaited_once_with(thinking=True)
        self.interaction.followup.send.assert_awaited_once()
        content = self.interaction.followup.send.await_args.args[0]
        url = "https://discord.com/channels/1/2/123"
        expected = f"> [***in reply to @member:*** 前]({url})🍎[後 https: //ex.com]({url})\n{self.message.content}"
        if expected not in content:
            self.fail(content)

    async def test_pages_keep_records_together_and_suppress_mentions(self) -> None:
        """単独で収まる履歴は途中で分割しない。"""
        first = "あ" * 1100
        second = "🍎" * 550 + "\n<@123> (削除済)"
        await _send_history(self.interaction, ["見出し", first, second])
        calls = self.interaction.followup.send.await_args_list
        if [call.args[0] for call in calls] != ["見出し\n" + first, second]:
            self.fail("履歴単位で分割されていません")
        if any(call.kwargs["allowed_mentions"].users for call in calls):
            self.fail("履歴内のメンションが有効です")

    async def test_long_record_keeps_original_links_and_order(self) -> None:
        """1件だけでも長い場合は履歴のリンクを整形せずに分割する。"""
        text = "あ" * 1990 + self.message.content + "🍎" * 900
        await _send_history(self.interaction, [text])
        parts = [call.args[0] for call in self.interaction.followup.send.await_args_list]
        if "".join(parts) != text or not any(self.message.content in part for part in parts):
            self.fail("リンクが改変または分断されました")
        if any(discord_length(part) > DISCORD_CONTENT_LIMIT for part in parts):
            self.fail("投稿上限を超えています")

    async def test_long_record_keeps_timestamp_and_reply_with_body(self) -> None:
        """日時や引用の直後に改行があっても、短い冒頭だけを別送しない。"""
        header = f"2026-01-01 09:00:00\n{UNAVAILABLE_REPLY_PREFIX}履歴1 "
        entry = header + "あ" * 2534 + "\n<https://example.com/data.csv>\n\n(削除済)"
        await _send_history(self.interaction, [entry])
        first, second = [call.args[0] for call in self.interaction.followup.send.await_args_list]
        if not first.startswith(header + "あ") or first + second != entry:
            self.fail("見出しと本文が分離したか、原文が失われました")

    async def test_oversized_url_does_not_block_next_record(self) -> None:
        """分割できないURLはファイルに退避して次の履歴を送る。"""
        url = "https://example.com/" + "x" * DISCORD_CONTENT_LIMIT
        await _send_history(self.interaction, ["前", url, "後"])
        before, file, after = self.interaction.followup.send.await_args_list
        if before.args != ("前",) or file.kwargs["file"].fp.read() != url.encode() or after.args != ("後",):
            self.fail("分割できない項目の前後で履歴が失われました")


class FormatUpsertResultTest(unittest.TestCase):
    def test_success_only_omits_error_section(self) -> None:
        result = format_upsert_result(["alpha"], [], "メンバー")

        if result != "以下のメンバーを登録しました\nalpha":
            raise AssertionError

    def test_errors_only_omits_success_section(self) -> None:
        result = format_upsert_result([], ["beta"], "チャンネル")

        if result != "以下のチャンネルは登録できませんでした\nbeta":
            raise AssertionError

    def test_success_and_errors_include_both_sections(self) -> None:
        result = format_upsert_result(["alpha"], ["beta"], "メンバー")

        expected = "以下のメンバーを登録しました\nalpha\n以下のメンバーは登録できませんでした\nbeta"
        if result != expected:
            raise AssertionError


class TalkDataSchemaTest(unittest.TestCase):
    def test_uses_production_schema_in_production(self) -> None:
        if get_talkdata_schema(BotEnvironment.PRODUCTION) != TALKDATA_SCHEMA:
            self.fail("本番環境でTalkData本番スキーマが選択されていません")

    def test_uses_test_schema_in_debug(self) -> None:
        if get_talkdata_schema(BotEnvironment.DEBUG) != TALKDATA_TEST_SCHEMA:
            self.fail("デバッグ環境でTalkDataテストスキーマが選択されていません")
