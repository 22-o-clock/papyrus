import io
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from logging import getLogger

import discord
from discord import Message

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from core.tools.discord_markdown import CannotSplitError, format_discord_messages
from core.tools.reply_progress import ReplyProgress

logger = getLogger(__name__)

# Discordの25 MiBのリクエスト上限から本文とmultipartヘッダーの分を確保する。
MAX_REPLY_FILE_BYTES = 25 * 1024 * 1024 - 64 * 1024
MAX_REPLY_FILES = 10


@dataclass
class PhotoDelivery:
    """添付予定の検索画像をDiscordの応答と照合し、送信漏れを呼び出し元へ伝えます。"""

    links: dict[str, str]
    failed: bool = False

    def sources(self) -> str:
        """添付できた画像だけを表示順に採番します。"""
        return "\n".join(f"写真{i} · {link}" for i, link in enumerate(self.links.values(), 1))

    def correct(self, delivered: Sequence[str]) -> list[str]:
        """Discordが受理しなかった画像の説明・掲載元を回答から除外します。"""
        self.failed = True
        accepted = {name: self.links[name] for name in delivered if name in self.links}
        logger.warning("Discord web photo delivery changed (missing=%d)", len(self.links) - len(accepted))
        self.links = accepted
        if not self.links:
            return ["写真をDiscordに添付できませんでした。"]
        return split_discord_response(f"写真を{len(self.links)}枚添付しました。\n{self.sources()}")


def _file_batches(files: Sequence[discord.File]) -> list[list[discord.File]]:
    """件数と合計バイト数の両方を満たすよう、添付を元の順序で分割します。"""
    batches: list[list[discord.File]] = []
    total = 0
    for file in files:
        position = file.fp.tell()
        size = file.fp.seek(0, 2) - position
        file.fp.seek(position)
        if not batches or len(batches[-1]) >= MAX_REPLY_FILES or total + size > MAX_REPLY_FILE_BYTES:
            batches.append([])
            total = 0
        batches[-1].append(file)
        total += size
    return batches


def split_discord_response(content: str, maximum_length: int = DISCORD_RESPONSE_CHUNK_LENGTH) -> list[str]:
    """応答の書式を維持しながらDiscordへ送信可能な長さに分割します。"""
    return format_discord_messages(content, maximum_length)


@contextmanager
def _prepare_text(content: str) -> Generator[tuple[list[str], list[discord.File]]]:
    """単体で長すぎるURLなどを含む場合は、原文をUTF-8の添付で届けます。"""
    try:
        chunks = split_discord_response(content)
    except CannotSplitError:
        logger.warning("Discord response requires a plain text attachment")
        file = discord.File(io.BytesIO(content.encode("utf-8")), filename="papyrus-response.txt")
        try:
            yield ["書式を保ったまま分割できないため、回答全文をテキストで添付します。"], [file]
        finally:
            file.close()
    else:
        yield chunks, []


async def send_split_response(channel: discord.abc.Messageable, content: str) -> list[Message]:
    """長文応答を分割し、同じチャンネルへ順番に送信します。"""
    with _prepare_text(content) as (chunks, files):
        if files:
            return [await channel.send(chunks[0], files=files, suppress_embeds=True)]
        return [await channel.send(chunk, suppress_embeds=True) for chunk in chunks]


async def reply_with_split_response(  # noqa: PLR0913 - 返信に付ける添付や操作は独立して指定する。
    target: discord.PartialMessage | Message,
    content: str,
    *,
    files: Sequence[discord.File] = (),
    photos: PhotoDelivery | None = None,
    progress: ReplyProgress | None = None,
    view: discord.ui.View | None = None,
) -> list[Message]:
    """本文と添付をまとめ、上限を超えた分だけ連続返信します。

    Args:
        target: 最初の返信先。
        content: 送信する本文。
        files: 添付ファイル。送信後のクローズは呼び出し側が行います。
        photos: 先頭の返信に添付する検索画像と対応する掲載元。
        progress: 表示済みの進捗があれば最初の返信として使います。
        view: 依頼者限定の操作ボタンを先頭の返信に付けます。

    Returns:
        送信したメッセージを順番に返します。

    """
    with _prepare_text(content) as (chunks, extra_files):
        # 選択時に1投稿分の件数・容量を確認した検索画像を先頭の返信にまとめる。
        batch_files = [*files, *extra_files] if photos else [*extra_files, *files]
        return await _reply_batches(target, chunks, batch_files, progress, photos, view=view)


async def _reply_batches(  # noqa: PLR0913 - 分割送信時に先頭だけに付ける要素を受け取る。
    target: discord.PartialMessage | Message,
    chunks: list[str],
    files: Sequence[discord.File],
    progress: ReplyProgress | None,
    photos: PhotoDelivery | None,
    *,
    view: discord.ui.View | None,
) -> list[Message]:
    """整形済みの本文と添付を順番に送信します。"""
    file_batches = _file_batches(files)
    reply_target = target
    sent_messages: list[Message] = []
    index = 0
    while index < max(len(chunks), len(file_batches)):
        chunk = chunks[index] if index < len(chunks) else None
        attachments = file_batches[index] if index < len(file_batches) else []
        first = progress.message if progress and index == 0 else None
        try:
            reply_target = await _send_part(reply_target, first, chunk, attachments, view if index == 0 else None)
        except discord.HTTPException as exc:
            if not attachments or exc.status not in {400, 403, 413}:
                raise
            if index == 0 and photos:
                # 写真が拒否された場合は取得済みの写真の説明やリンクを外し、他の添付を再送する。
                remaining = [f for f in attachments if f.filename not in photos.links]
                chunks = photos.correct([])
                for file in remaining:
                    file.reset()
                file_batches[0] = remaining
                photos = None
                continue
            notice = "Discordに添付を送信できませんでした。ファイルの形式・容量と添付権限を確認してください。"
            reply_target = await _send_part(
                reply_target, first, f"{chunk}\n{notice}" if chunk else notice, None, view if index == 0 else None
            )
        if index == 0 and photos:
            delivered = [file.filename for file in reply_target.attachments if file.filename in photos.links]
            if delivered != list(photos.links):
                chunks = photos.correct(delivered)
                reply_target = await reply_target.edit(
                    content=chunks[0], suppress=True, allowed_mentions=discord.AllowedMentions.none()
                )
        if progress is not None:
            progress.message = None
        sent_messages.append(reply_target)
        index += 1
    return sent_messages


async def _send_part(
    target: discord.PartialMessage | Message,
    first: Message | None,
    content: str | None,
    files: Sequence[discord.File] | None,
    view: discord.ui.View | None,
) -> Message:
    """先頭は進捗を更新し、続きと進捗がない場合は通常の返信を送信します。"""
    mentions = discord.AllowedMentions.none()
    if first is not None:
        try:
            return await first.edit(
                content=content, attachments=files or [], suppress=True, allowed_mentions=mentions, view=view
            )
        except discord.NotFound:
            for file in files or ():
                file.reset()
    if view is not None:
        if files is None:
            return await target.reply(content, suppress_embeds=True, allowed_mentions=mentions, view=view)
        return await target.reply(content, files=files, suppress_embeds=True, allowed_mentions=mentions, view=view)
    if files is None:
        return await target.reply(content, suppress_embeds=True, allowed_mentions=mentions)
    return await target.reply(content, files=files, suppress_embeds=True, allowed_mentions=mentions)
