"""コピー・監査ログ・履歴で使う返信元の取得と引用表示。"""

from logging import getLogger
from urllib.parse import urlsplit

import discord
import regex

from core.tools.discord_markdown import link_around_emoji

logger = getLogger(__name__)
REPLY_PREVIEW_LENGTH = 20
_MAX_HOST_LENGTH = 253
_PREVIEW_TOKEN = regex.compile(
    r"(?P<url>(?i:https?://)(?:[^\s<>`()「」『』\uff08\uff09、。！？\p{Emoji_Presentation}]++|\([^()\s<>]*\))*+)"
    r"|<a?:\w+:\d+>|\X"
)
UNAVAILABLE_REPLY_PREFIX = "> ***in reply to an unavailable message***\n"


def _preview_domain(url: str) -> str:
    """引用内のURLから先頭のwww.を除いたホスト名だけを残す。"""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    domain = (host or "").removeprefix("www.")
    return domain if domain and len(domain) <= _MAX_HOST_LENGTH else "【リンク】"


def _preview_text(text: str, limit: int | None = None) -> str:
    """引用中のURLをドメインに置き換え、ドメインや絵文字の途中では切らない。"""
    parts = []
    length = 0
    for token in _PREVIEW_TOKEN.finditer(text):
        if limit is not None and length >= limit:
            parts.append("…")
            break
        if token["url"]:
            domain = _preview_domain(token[0])
            parts.append(domain)
            length += len(domain)
        else:
            parts.append(token[0])
            length += 1
    return "".join(parts)


def reply_preview(text: str, *, limit: int = REPLY_PREVIEW_LENGTH) -> str:
    """返信元の発言を、URLや絵文字の途中で切らずに1行にまとめる。"""
    return _preview_text(text, limit).replace("\n", "").replace("\r", "").rstrip()


def format_reply_prefix(name: str, text: str, url: str) -> str:
    """複合絵文字とカスタム絵文字をそれぞれ1文字として引用し、返信元へのリンクを付ける。"""
    # PC版Discordでは空白を挟んだURLも返信元リンクを壊すため、切り詰める前に変換する。
    name = _preview_text(name)
    label = f"***in reply to @{name}:*** {reply_preview(text)}".replace("\n", "").replace("\r", "").rstrip()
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
