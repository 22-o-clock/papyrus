"""Web検索の引用元をDiscordの回答本文に反映します。"""

import re
from collections.abc import Iterator, Sequence
from urllib.parse import urlsplit

from openai.types.responses import ResponseOutputText

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from core.tools.discord_markdown import discord_length, protected_ranges

CITATION_PREFIX = " (（\t"  # noqa: RUF001 - 半角・全角の両方の括弧を扱う。
MAX_URL_LENGTH = DISCORD_RESPONSE_CHUNK_LENGTH - 2  # 掲載元のURLを囲む山括弧の分を確保。


def web_url(value: object) -> str | None:
    """Discordに渡せる公開用のHTTP(S) URLだけを受け付けます。"""
    if (
        not isinstance(value, str)
        or discord_length(value) > MAX_URL_LENGTH
        or any(not c.isprintable() or c.isspace() or c in "<>\\" for c in value)
    ):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"https", "http"} and url.hostname and url.username is None:
            return value
    except ValueError:
        return None
    return None


def _source_link(title: str, url: str) -> str:
    """外部のページ名を1行の表示名にし、記号によるリンクやメンションの混入を防ぎます。"""
    label = " ".join(title.split()) if isinstance(title, str) else ""
    if not label or re.search(r"https?://|[\[\]<>\\@]", label, re.IGNORECASE):
        label = urlsplit(url).hostname or "出典"
    label = re.sub(r"[*_~|`]", "", label).strip() or "出典"
    link = f"[{label[:60]}]({url})"
    return link if discord_length(link) <= DISCORD_RESPONSE_CHUNK_LENGTH else f"<{url}>"


def _citations(parts: Sequence[ResponseOutputText]) -> Iterator[tuple[int, int, str, str]]:
    """パートごとの引用範囲を、回答全文の文字位置に換算します。"""
    offset = 0
    for part in parts:
        length = len(part.text or "")
        for annotation in part.annotations:
            if annotation.type != "url_citation":
                continue
            start, end = annotation.start_index, annotation.end_index
            if not (isinstance(start, int) and isinstance(end, int) and 0 <= start <= end <= length):
                continue
            if url := web_url(annotation.url):
                yield offset + start, offset + end, url, annotation.title
        offset += length


def add_web_citations(text: str, parts: Sequence[ResponseOutputText]) -> str:
    """最終回答の各パートに付いた引用だけを、元の文字位置を保って補います。

    Args:
        text: SDKの返した最終回答。
        parts: その回答に対応する未整形のテキストと注釈。

    Returns:
        既存リンクとコードを保ち、出典リンクを補った本文。位置が不確かな場合は原文を維持します。

    """
    if not text or "".join(part.text or "" for part in parts) != text:
        return text
    citations = list(_citations(parts))
    if not citations:
        return text
    try:
        protected = list(protected_ranges(text))
    except TimeoutError:
        return text
    additions: dict[int, dict[str, str]] = {}
    for start, end, url, title in citations:
        # 引用範囲の直後に空白や括弧を挟んで出典がある場合も、既存リンクを優先する。
        if any(
            left < end < right
            or (target == url and right >= start and (left <= end or not text[end:left].strip(CITATION_PREFIX)))
            for left, right, target in protected
        ):
            continue
        additions.setdefault(end, {}).setdefault(url, _source_link(title, url))
    for end, links in sorted(additions.items(), reverse=True):
        before, after = text[:end], text[end:]
        space = " " if before and not before[-1].isspace() else ""
        text = before + space + " ".join(links.values()) + after
    return text
