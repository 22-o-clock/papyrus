import io
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from logging import getLogger

import discord
from discord import Message

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from cogs.chatbot.services.discord_markdown import CannotSplitError, format_discord_messages

logger = getLogger(__name__)

# Discordの25 MiBのリクエスト上限から本文とmultipartヘッダーの分を確保する。
MAX_REPLY_FILE_BYTES = 25 * 1024 * 1024 - 64 * 1024
MAX_REPLY_FILES = 10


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


async def reply_with_split_response(
    target: discord.PartialMessage | Message, content: str, *, files: Sequence[discord.File] = ()
) -> list[Message]:
    """本文と添付をまとめ、上限を超えた分だけ連続返信します。

    Args:
        target: 最初の返信先。
        content: 送信する本文。
        files: 添付ファイル。送信後のクローズは呼び出し側が行います。

    Returns:
        送信したメッセージを順番に返します。

    """
    with _prepare_text(content) as (chunks, extra_files):
        return await _reply_batches(target, chunks, [*extra_files, *files])


async def _reply_batches(
    target: discord.PartialMessage | Message, chunks: list[str], files: Sequence[discord.File]
) -> list[Message]:
    """整形済みの本文と添付を順番に送信します。"""
    file_batches = _file_batches(files)
    reply_target = target
    sent_messages: list[Message] = []
    for index in range(max(len(chunks), len(file_batches))):
        chunk = chunks[index] if index < len(chunks) else None
        attachments = file_batches[index] if index < len(file_batches) else []
        try:
            reply_target = await reply_target.reply(
                chunk, files=attachments, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException as exc:
            if not attachments or exc.status not in {400, 403, 413}:
                raise
            notice = "Discordに添付を送信できませんでした。ファイルの形式・容量と添付権限を確認してください。"
            reply_target = await reply_target.reply(
                f"{chunk}\n{notice}" if chunk else notice,
                suppress_embeds=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        sent_messages.append(reply_target)
    return sent_messages
