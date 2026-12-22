import asyncio
import io
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.chatbot.services.message_delivery import PhotoDelivery, reply_with_split_response
from core.tools.reply_progress import SEARCHING, WRITING, ReplyProgress, is_progress_message


class ReplyProgressTest(IsolatedAsyncioTestCase):
    """進捗の表示から回答送信までのDiscord操作を検証します。"""

    def setUp(self) -> None:
        self.target = Mock(spec=discord.Message)
        self.target.channel.typing = AsyncMock()
        self.status = Mock(spec=discord.Message)
        self.target.reply = AsyncMock(return_value=self.status)
        self.status.edit = AsyncMock(return_value=self.status)
        self.progress = ReplyProgress(self.target)

    async def test_fast_response_has_no_progress(self) -> None:
        """短い回答には追加の送信や編集を行いません。"""
        async with self.progress.monitor():
            self.progress.update(SimpleNamespace(type="response.created"))
        self.target.reply.assert_not_awaited()
        self.target.channel.typing.assert_awaited_once()
        await reply_with_split_response(self.target, "回答", progress=self.progress)
        self.target.reply.assert_awaited_once()
        self.status.edit.assert_not_awaited()

    async def test_updates_same_reply_with_images(self) -> None:
        """検索中の固定文だけを表示し、同じ投稿を画像付き回答へ更新します。"""
        sent = asyncio.Event()
        edited = asyncio.Event()

        async def post(*_args: object, **_kwargs: object) -> Mock:
            sent.set()
            return self.status

        async def edit(**_kwargs: object) -> Mock:
            edited.set()
            return self.status

        self.target.reply.side_effect = post
        self.status.edit.side_effect = edit
        with patch("core.tools.reply_progress.INITIAL_DELAY", 0.001), patch("core.tools.reply_progress.UPDATE_INTERVAL", 0.001):
            async with self.progress.monitor():
                self.progress.update(SimpleNamespace(type="response.web_search_call.searching", query="private"))
                await asyncio.wait_for(sent.wait(), 2)
                self.progress.update(SimpleNamespace(type="response.output_text.delta", delta="private"))
                await asyncio.wait_for(edited.wait(), 2)
                self.target.channel.typing.assert_called_once_with()
        self.target.reply.assert_awaited_once()
        post_call = self.target.reply.await_args_list[0]
        if post_call.args != (SEARCHING,) or post_call.kwargs["allowed_mentions"].to_dict()["parse"]:
            self.fail("検索中の表示またはメンションの制限が不正です")
        self.status.edit.assert_awaited_once_with(content=WRITING)
        photo = discord.File(io.BytesIO(b"data"), filename="photo.jpg")
        try:
            result = await reply_with_split_response(self.target, "回答", files=[photo], progress=self.progress)
        finally:
            photo.close()
        if result != [self.status] or self.status.edit.await_args.kwargs["attachments"] != [photo] or self.progress.message:
            self.fail("進捗が画像付きの回答に置き換わりませんでした")
        self.target.reply.assert_awaited_once()

    async def test_typing_continues_only_if_initial_post_fails(self) -> None:
        """最初の進捗を投稿できない場合は回答準備の終了まで入力中表示を更新します。"""
        started = asyncio.Event()
        typing = AsyncMock()
        typing.__aenter__.side_effect = started.set
        initial = AsyncMock()
        self.target.channel.typing = Mock(side_effect=[initial(), typing])
        self.target.reply.side_effect = discord.Forbidden(Mock(status=403), "denied")
        with patch("core.tools.reply_progress.INITIAL_DELAY", 0.001), self.assertLogs("core.tools.reply_progress", "WARNING"):
            async with self.progress.monitor():
                await asyncio.wait_for(started.wait(), 2)
                typing.__aexit__.assert_not_awaited()
        initial.assert_awaited_once()
        typing.__aexit__.assert_awaited_once()

    async def test_image_search_and_error(self) -> None:
        """ツール名だけを使い、処理に失敗したら進捗表示を終了します。"""
        tool = SimpleNamespace(type="function_call", name="search_web_images", arguments="private")
        self.progress.update(SimpleNamespace(type="response.output_item.added", item=tool))
        self.status.content = self.progress.label
        self.status.author.bot = True
        if not is_progress_message(self.status) or self.status.content != "🔎 Searching for images…":
            self.fail("画像検索の表示が不正です")
        self.status.author.bot = False
        if is_progress_message(self.status):
            self.fail("ユーザーの投稿を進捗扱いしました")
        self.progress.message = self.status
        if not await self.progress.finish_error("失敗"):
            self.fail("失敗を表示できませんでした")
        self.status.edit.assert_awaited_once_with(content="失敗")

    async def test_deleted_progress_gets_new_reply(self) -> None:
        """途中で進捗の投稿が消えた場合も元の依頼へ回答します。"""
        self.progress.message = self.status
        self.status.edit.side_effect = discord.NotFound(Mock(status=404), "deleted")
        await reply_with_split_response(self.target, "回答", progress=self.progress)
        self.target.reply.assert_awaited_once()

    async def test_rejected_photos_omit_sources_and_keep_other_files(self) -> None:
        """画像の送信失敗時には成功を前提とした文を残さず、他の添付は再送します。"""
        self.target.reply.side_effect = [discord.Forbidden(Mock(status=403), "denied"), self.status]
        source = "[掲載元](https://example.org/page)"
        file = discord.File(io.BytesIO(b"data"), filename="data.csv")
        photo = discord.File(io.BytesIO(b"photo"), filename="web-photo-1.jpg")
        try:
            with self.assertLogs("cogs.chatbot.services.message_delivery", level="WARNING"):
                await reply_with_split_response(
                    self.target, "写真を添付しました", files=[photo, file], photos=PhotoDelivery({photo.filename: source})
                )
            retry = self.target.reply.await_args_list[-1]
            if retry.kwargs["files"] != [file] or source in retry.args[0] or "添付しました" in retry.args[0]:
                self.fail("送信結果と回答が一致しません")
        finally:
            file.close()
            photo.close()

    async def test_missing_uploaded_file_corrects_progress_reply(self) -> None:
        """Discordからの成功応答でも、添付が欠けた場合は文面を訂正します。"""
        self.progress.message = self.status
        self.status.attachments = []
        photo = discord.File(io.BytesIO(b"photo"), filename="web-photo-1.jpg")
        try:
            with self.assertLogs("cogs.chatbot.services.message_delivery", level="WARNING"):
                await reply_with_split_response(
                    self.target,
                    "写真を添付しました",
                    files=[photo],
                    progress=self.progress,
                    photos=PhotoDelivery({photo.filename: "掲載元"}),
                )
            correction = self.status.edit.await_args_list[-1].kwargs
            if (
                "写真をDiscordに添付できませんでした" not in correction["content"]
                or "掲載元" in correction["content"]
                or "attachments" in correction
            ):
                self.fail("不足した添付の案内がありません")
        finally:
            photo.close()

    def test_partial_upload_only_shows_delivered_photos(self) -> None:
        """一部だけ受理されたときは残った添付の順に掲載元を付けます。"""
        delivery = PhotoDelivery({"a.jpg": "A", "b.jpg": "B", "c.jpg": "C"})
        with self.assertLogs("cogs.chatbot.services.message_delivery", level="WARNING"):
            corrected = delivery.correct(["b.jpg", "c.jpg"])
        if corrected != ["写真を2枚添付しました。\n写真1 · B\n写真2 · C"] or not delivery.failed:
            self.fail("実際の添付と掲載元が一致しません")
