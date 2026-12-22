"""Chatbotの回答に含まれるDiscordの書式とリンクを扱います。"""

from dataclasses import dataclass
from logging import getLogger
from urllib.parse import urlsplit

import regex

logger = getLogger(__name__)

# 左端から解釈し、エスケープ・コード・URLの内部を再解釈しない。
# リンク先の括弧は対応する閉じ括弧まで消費し、クエリやフラグメントも原文を維持する。
_TOKENS = regex.compile(
    r"(?P<escape>\\[!-~])"
    r"|(?P<code>(?P<ticks>`++)(?s:.*?)(?<!`)(?P=ticks)(?!`))"
    r"|(?P<unclosed>`{3,}+(?s:.*))"
    r"|(?P<discord><(?:@(?:[!&])?\d+|#\d+|a?:\w+:\d+|t:-?\d+(?::[tTdDfFR])?|/[\w -]+:\d+)>)"
    r"|(?P<link>(?P<label>\[(?:[^\[\]\\]++|\\.|(?&label))*+\])"
    r"\((?P<target><(?i:https?://)[^\s<>]++>|(?i:https?://)(?:[^\s()<>]++|(?P<paren>\((?:[^\s()<>]++|(?&paren))*+\)))*+)"
    r"""(?:[ \t]+["'][^"'\n]*["'](?=\)))?(?P<end>\)|(?=\s|$)))"""
    r"|(?P<url><(?i:https?://)[^\s<>]++>|(?i:https?://)[^\s<>`]+)"
)
_COMPLEX_LABEL = regex.compile(r"[\[\]「」『』*`~|\\<>\n\r]|\p{Extended_Pictographic}|__|https?://")
_MESSAGE_PATH = regex.compile(r"/channels/(?:\d+|@me)/\d+(/\d+)?/?")
_DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
_MAX_LABEL_LENGTH = 48


@dataclass
class FormatStats:
    """ログには変換件数だけを残します。"""

    normalized: int = 0
    fallback: int = 0


def _short_label(url: str) -> str | None:
    """URLを書き換えずに、リンク先を示す短い表示名を選びます。"""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        return None
    if not host or parsed.username is not None:
        return None
    if host in _DISCORD_HOSTS and (path := _MESSAGE_PATH.fullmatch(parsed.path)):
        return "発言を見る" if path[1] else "チャンネルを開く"
    if host in {"cdn.discordapp.com", "media.discordapp.net"} and parsed.path.startswith("/attachments/"):
        return parsed.path.rsplit("/", 1)[-1] or "添付ファイル"
    return host


def _simple(label: str) -> bool:
    """リンク内で別の書式として解釈されにくい表示名か判定します。"""
    return bool(label) and len(label) <= _MAX_LABEL_LENGTH and not _COMPLEX_LABEL.search(label)


def _link(label: str, target: str, end: str, stats: FormatStats) -> str:
    """複雑な表示名を本文へ移し、解釈が曖昧な場合はURL自体を表示します。"""
    label = label[1:-1].strip()
    url = target.removeprefix("<").removesuffix(">")
    short = _short_label(url)
    prefix = f"{label} " if label and label != url else ""
    if not end or not short or label == url or "(" in url or ")" in url:
        stats.fallback += 1
        return f"{prefix}<{url}>"
    if _simple(label):
        return f"[{label}]({target})"
    if not _simple(short):
        stats.fallback += 1
        return f"{prefix}<{url}>"
    return f"{prefix}[{short}]({target})"


def normalize_links(content: str) -> str:
    """コードや直接記載されたURLを維持し、本文中のリンクだけを整えます。"""
    if "](" not in content:
        return content
    stats = FormatStats()
    parts = []
    cursor = 0
    for match in _TOKENS.finditer(content):
        if match.lastgroup != "link":
            continue
        before = content[cursor : match.start()]
        after = content[match.end() : match.end() + 1]
        replacement = _link(match["label"], match["target"], match["end"], stats)
        # **[参照](...)** などの開始・終了記号の内側には空白を入れない。
        if before and not before[-1].isspace() and before[-1] not in "*_~|":
            replacement = " " + replacement
        if after and not after.isspace() and after not in "*_~|":
            replacement += " "
        if replacement != match[0]:
            stats.normalized += 1
        parts.extend((before, replacement))
        cursor = match.end()
    parts.append(content[cursor:])
    if stats.normalized:
        logger.info("Discord links normalized=%d fallback=%d", stats.normalized, stats.fallback)
    return "".join(parts)
