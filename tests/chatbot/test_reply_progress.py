import asyncio
import io
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.chatbot.services.message_delivery import reply_with_split_response
from core.tools.reply_progress import SEARCHING, WRITING, ReplyProgress, is_progress_message


class ReplyProgressTest(IsolatedAsyncioTestCase):
    """進捗の表示から回答送信までのDiscord操作を検証します。"""

    def setUp(self) -> None:
        self.target = Mock(spec=discord.Message)
        self.status = Mock(spec=discord.Message)
        self.target.reply = AsyncMock(return_value=self.status)
        self.status.edit = AsyncMock(return_value=self.status)
        self.progress = ReplyProgress(self.target)

    async def test_fast_response_has_no_progress(self) -> None:
        """短い回答には追加の送信や編集を行いません。"""
        async with self.progress.monitor():
            self.progress.update(SimpleNamespace(type="response.created"))
        self.target.reply.assert_not_awaited()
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
        self.target.reply.assert_awaited_once()
        post_call = self.target.reply.await_args_list[0]
        if post_call.args != (SEARCHING,) or post_call.kwargs["allowed_mentions"].to_dict()["parse"]:
            self.fail("検索中の表示またはメンションの制限が不正です")
        self.status.edit.assert_awaited_once_with(content=WRITING)
        cards = [discord.Embed(title="掲載元", url="https://example.org/")]
        result = await reply_with_split_response(self.target, "回答", embeds=cards, progress=self.progress)
        if result != [self.status] or self.status.edit.await_args.kwargs["embeds"] != cards or self.progress.message:
            self.fail("進捗が画像付きの回答に置き換わりませんでした")
        self.target.reply.assert_awaited_once()

    async def test_image_search_and_error(self) -> None:
        """ツール名だけを使い、処理に失敗したら進捗表示を終了します。"""
        tool = SimpleNamespace(type="function_call", name="search_web_images", arguments="private")
        self.progress.update(SimpleNamespace(type="response.output_item.added", item=tool))
        self.status.content = self.progress.label
        self.status.author.bot = True
        if not is_progress_message(self.status) or "画像" not in self.status.content or "private" in self.status.content:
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

    async def test_rejected_embed_preserves_files_and_links(self) -> None:
        """画像の埋め込みが拒否されても、通常の添付と掲載元を届けます。"""
        self.target.reply.side_effect = [discord.Forbidden(Mock(status=403), "denied"), self.status]
        self.status.reply = AsyncMock()
        card = discord.Embed(title="掲載元", url="https://example.org/page")
        file = discord.File(io.BytesIO(b"data"), filename="data.csv")
        try:
            await reply_with_split_response(self.target, "回答", files=[file], embeds=[card])
            if self.target.reply.await_args.kwargs.get("files") != [file] or "回答" not in self.target.reply.await_args.args[0]:
                self.fail("回答または添付がありません")
            if self.status.reply.await_args_list[0].args[0] != "<https://example.org/page>":
                self.fail("掲載元のリンクがありません")
        finally:
            file.close()
