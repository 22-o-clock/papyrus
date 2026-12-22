"""コピー・監査ログ・履歴で使う返信元の取得と引用表示。"""

from itertools import islice
from logging import getLogger

import discord
import regex

from core.tools.discord_markdown import link_around_emoji

logger = getLogger(__name__)
REPLY_PREVIEW_LENGTH = 20
_PREVIEW_CHARACTER = regex.compile(r"<a?:\w+:\d+>|\X")
UNAVAILABLE_REPLY_PREFIX = "> ***in reply to an unavailable message***\n"


def format_reply_prefix(name: str, text: str, url: str) -> str:
    """複合絵文字とカスタム絵文字をそれぞれ1文字として引用し、返信元へのリンクを付ける。"""
    characters = _PREVIEW_CHARACTER.finditer(text)
    preview = "".join(m[0] for m in islice(characters, REPLY_PREVIEW_LENGTH))
    if next(characters, None):
        preview += "…"
    label = f"***in reply to @{name}:*** {preview}".replace("\n", "").replace("\r", "").rstrip()
    # 引用中のURLが返信元リンクを壊さないよう、表示名も含めて無効化する。
    label = regex.sub(r"(?i)(https?):/", r"\1: /", label)
    return f"> {link_around_emoji(label, url)}\n"


async def fetch_reply_prefix(message: discord.Message, copied_url: str | None = None) -> tuple[str, bool]:
    """返信元を取得し、引用表示と取得失敗の有無を返す。コピー先のリンクを優先する。"""
    if message.reference is None or message.reference.message_id is None:
        return "", False

    ref_id = message.reference.message_id
    try:
        try:
            ref = await message.channel.fetch_message(ref_id)
        except discord.NotFound:
            if not isinstance(message.channel, discord.Thread) or not isinstance(message.channel.parent, discord.TextChannel):
                raise
            ref = await message.channel.parent.fetch_message(ref_id)
    except discord.HTTPException:
        logger.warning("Failed to fetch referenced message %s", ref_id)
        if copied_url:
            return f"> [***in reply to a message***]({copied_url})\n", True
        return UNAVAILABLE_REPLY_PREFIX, True
    return format_reply_prefix(ref.author.display_name, ref.clean_content, copied_url or ref.jump_url), False
