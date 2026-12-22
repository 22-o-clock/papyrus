"""Discordの返信1件を進捗表示から最終回答へ更新するための処理。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from logging import getLogger

import discord

logger = getLogger(__name__)

INITIAL_DELAY = 5.0
UPDATE_INTERVAL = 3.0
PREPARING = "⏳ Thinking…"
WRITING = "✍️ Writing a reply…"
SEARCHING = "🔎 Searching the web…"
COMPUTING = "📊 Running code…"
_TOOL_LABELS = {
    "select_web_images": "🔍 Selecting photos…",
    "search_web_images": "🔎 Searching for images…",
    "generate_image": "🎨 Generating an image…",
    "edit_image": "🎨 Editing an image…",
    "get_attachment": "📎 Checking attachments…",
    "get_memory": "📚 Checking memory…",
    "get_member": "👤 Looking up member details…",
}
_LABELS = {PREPARING, WRITING, SEARCHING, COMPUTING, *_TOOL_LABELS.values()}


def is_progress_message(message: discord.Message) -> bool:
    """Bot自身が出す一時的な進捗を会話や履歴に残さないために識別します。"""
    return message.author.bot and message.content in _LABELS


class ReplyProgress:
    """応答ごとに独立した状態を持ち、推論内容や検索語を送信せず処理の種類だけを示します。"""

    def __init__(self, target: discord.Message) -> None:
        self.target = target
        self.message: discord.Message | None = None
        self.label = PREPARING

    def update(self, event: object) -> None:
        """Responses APIの通知を固定の表示文に変換します。"""
        kind = getattr(event, "type", "")
        if kind == "response.created":
            self.label = PREPARING
        elif kind in {"response.web_search_call.in_progress", "response.web_search_call.searching"}:
            self.label = SEARCHING
        elif kind in {"response.code_interpreter_call.in_progress", "response.code_interpreter_call.interpreting"}:
            self.label = COMPUTING
        elif kind in {
            "response.web_search_call.completed",
            "response.code_interpreter_call.completed",
            "response.output_text.delta",
        }:
            self.label = WRITING
        elif kind in {"response.output_item.added", "response.output_item.done"}:
            item = getattr(event, "item", None)
            if getattr(item, "type", None) == "function_call":
                self.label = _TOOL_LABELS.get(getattr(item, "name", ""), PREPARING)

    @asynccontextmanager
    async def monitor(self) -> AsyncGenerator[None]:
        """入力中表示を一度送り、時間のかかる回答は進捗の投稿に切り替えます。"""
        # 1回の入力中表示は10秒有効。5秒後の進捗投稿と自動更新が重ならないようにする。
        with suppress(discord.HTTPException):
            await self.target.channel.typing()
        done = asyncio.Event()
        worker = asyncio.create_task(self._show(done))
        try:
            yield
        finally:
            done.set()
            await worker

    async def _show(self, done: asyncio.Event) -> None:
        """ストリームの読み取りを止めず、表示が変わったときだけ投稿を更新します。"""
        previous = None
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), INITIAL_DELAY if not previous else UPDATE_INTERVAL)
            except TimeoutError:
                pass
            else:
                return
            label = self.label
            if label == previous or done.is_set():
                continue
            try:
                if self.message is None:
                    self.message = await self.target.reply(label, allowed_mentions=discord.AllowedMentions.none())
                else:
                    self.message = await self.message.edit(content=label)
                previous = label
            except discord.HTTPException:
                logger.warning("Failed to display reply progress (message_id=%s)", self.target.id)
                if self.message is None and not done.is_set():
                    with suppress(discord.HTTPException):
                        async with self.target.channel.typing():
                            await done.wait()
                return

    async def finish_error(self, text: str) -> bool:
        """既に表示した進捗をエラー案内に置き換え、送信できたか返します。"""
        if self.message is None:
            return False
        try:
            await self.message.edit(content=text)
        except discord.HTTPException:
            return False
        return True
