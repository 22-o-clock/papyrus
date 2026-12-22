from collections.abc import Sequence

import discord
from discord import Message

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from cogs.chatbot.services.discord_markdown import normalize_links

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
    """応答を改行位置優先でDiscordへ送信可能な長さに分割します。"""
    if maximum_length < 1:
        error_message = "maximum_length must be greater than zero"
        raise ValueError(error_message)
    if not content:
        return []
    chunks: list[str] = []
    remaining = normalize_links(content)
    while len(remaining) > maximum_length:
        split_at = remaining.rfind("\n", 0, maximum_length + 1)
        split_at = maximum_length if split_at <= 0 else split_at + 1
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    if remaining:
        chunks.append(remaining)
    return chunks


async def send_split_response(channel: discord.abc.Messageable, content: str) -> list[Message]:
    """長文応答を分割し、同じチャンネルへ順番に送信します。"""
    return [await channel.send(chunk, suppress_embeds=True) for chunk in split_discord_response(content)]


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
    chunks = split_discord_response(content)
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
