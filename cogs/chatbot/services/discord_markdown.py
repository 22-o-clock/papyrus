"""Chatbotの回答に含まれるDiscordの書式とリンクを扱います。"""

from collections.abc import Iterable, Iterator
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
    r"|(?P<unclosed>(?P<open_ticks>`{3,}+)(?s:.*))"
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
    for match in _TOKENS.finditer(content, timeout=0.5):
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


class CannotSplitError(ValueError):
    """書式やURLを損なわずに1投稿へ収めることができません。"""


# 同一記号を入れ子にせず、対応が取れた装飾だけをまとめる。
_MARKERS = regex.compile(r"\*{1,3}|_{1,3}|~~|\|\|")
_GRAPHEME = regex.compile(r"\X")
_FENCE_LENGTH = 3


@dataclass(frozen=True, slots=True)
class _Span:
    """分割単位となる原文。装飾の場合は記号の内側も保持します。"""

    text: str
    kind: str = "text"
    marker: str = ""
    children: tuple["_Span", ...] = ()


def _text_spans(text: str) -> Iterator[_Span]:
    """通常文から装飾記号を取り出します。単語中の下線は除外します。"""
    cursor = 0
    for mark in _MARKERS.finditer(text):
        left = text[mark.start() - 1 : mark.start()]
        right = text[mark.end() : mark.end() + 1]
        if mark[0].startswith("_") and left.isalnum() and right.isalnum():
            continue
        if mark.start() > cursor:
            yield _Span(text[cursor : mark.start()])
        yield _Span(mark[0], "marker")
        cursor = mark.end()
    if cursor < len(text):
        yield _Span(text[cursor:])


def _tokens(text: str) -> Iterator[_Span]:
    """リンク、Discord固有表記、コードの内部は装飾の探索から除外します。"""
    cursor = 0
    for match in _TOKENS.finditer(text, timeout=0.5):
        yield from _text_spans(text[cursor : match.start()])
        if match.lastgroup in {"code", "unclosed"}:
            yield _Span(match[0], "code", match["ticks"] or match["open_ticks"])
        else:
            yield _Span(match[0], "url" if match.lastgroup == "url" else "atomic")
        cursor = match.end()
    yield from _text_spans(text[cursor:])


def _separate_closers(text: str, stack: list[tuple[str, int]]) -> Iterator[_Span]:
    """URL末尾や入れ子の連続した閉じ記号を、開いた順に対応させて切り出します。"""
    for token in _tokens(text):
        if token.kind not in {"url", "marker"} or not stack:
            yield token
            continue
        suffix = ""
        closing = []
        for marker, _ in reversed(stack):
            if not token.text.endswith(suffix + marker):
                break
            suffix += marker
            closing.append(_Span(marker, "marker"))
        if not closing or (token.kind == "marker" and suffix != token.text):
            yield token
            continue
        if token.kind == "url":
            yield _Span(token.text.removesuffix(suffix), "url")
        yield from closing


def _group(text: str) -> list[_Span]:
    """太字・斜体・下線・取り消し線・スポイラーの開始と終了を対応付けます。"""
    result: list[_Span] = []
    stack: list[tuple[str, int]] = []
    offset = 0
    for token in _separate_closers(text, stack):
        start = offset
        offset += len(token.text)
        if token.kind == "marker":
            marker = token.text
            if stack and stack[-1][0] == marker and not text[start - 1].isspace():
                _, index = stack.pop()
                children = tuple(result[index + 1 :])
                inner = "".join(part.text for part in children)
                result[index:] = [_Span(marker + inner + marker, "style", marker, children)]
                continue
            if offset < len(text) and not text[offset].isspace() and all(m != marker for m, _ in stack):
                stack.append((marker, len(result)))
        result.append(token)
    return result


def _size(text: str) -> int:
    """絵文字などのサロゲートペアも考慮して送信文字数を安全側に見積もります。"""
    return len(text.encode("utf-16-le")) // 2 if not text.isascii() else len(text)


def _boundary(parts: list[str]) -> int:
    """段落、改行、文末、空白の順に、末尾に近い境界を選びます。"""
    best = len(parts)
    rank = 0
    for i, part in enumerate(parts, 1):
        if part.endswith("\n"):
            priority = 4 if i > 1 and parts[i - 2].endswith("\n") else 3
        elif part.endswith(("。", "！", "？", ".", "!", "?")):
            priority = 2
        else:
            priority = int(part[-1].isspace())
        if priority >= rank:
            best, rank = i, priority
    return best if any(p.strip() for p in parts[:best]) else len(parts)


def _pack(pieces: Iterable[str], limit: int) -> list[str]:
    """分割できない単位を上限まで詰め、次の投稿に継続します。"""
    chunks = []
    buffer: list[str] = []
    used = 0
    for piece in pieces:
        size = _size(piece)
        if size > limit:
            raise CannotSplitError
        while used + size > limit:
            cut = _boundary(buffer)
            chunks.append("".join(buffer[:cut]))
            buffer = buffer[cut:]
            used = sum(map(_size, buffer))
        buffer.append(piece)
        used += size
    if buffer:
        chunks.append("".join(buffer))
    return chunks


def _code_chunks(span: _Span, limit: int) -> Iterator[str]:
    """長いコードは言語指定を引き継ぎ、コード内のMarkdownを変更せずに分割します。"""
    marker = span.marker
    body = span.text[len(marker) :].removesuffix(marker)
    opening = closing = marker
    if len(marker) >= _FENCE_LENGTH:
        language, newline, rest = body.partition("\n")
        if newline and regex.fullmatch(r"[\w#+.-]*", language):
            opening += language + newline
            body = rest
        else:
            opening += "\n"
        closing = "\n" + marker
    capacity = limit - _size(opening + closing)
    if capacity < 1 or not body:
        raise CannotSplitError
    for part in _pack(_GRAPHEME.findall(body), capacity):
        end = marker if part.endswith("\n") else closing
        yield opening + part + end


def _pieces(spans: Iterable[_Span], limit: int) -> Iterator[str]:
    """収まる装飾はまとめ、単独で長すぎる場合だけ内側を分割して再装飾します。"""
    for span in spans:
        if span.kind == "text":
            yield from _GRAPHEME.findall(span.text)
        elif _size(span.text) <= limit:
            yield span.text
        elif span.kind == "style":
            capacity = limit - 2 * len(span.marker)
            if capacity < 1:
                raise CannotSplitError
            for part in _pack(_pieces(span.children, capacity), capacity):
                # 開閉記号の内側に空白が来ると装飾されないため、分割点の空白は外に置く。
                inner = part.strip()
                yield part.replace(inner, span.marker + inner + span.marker, 1) if inner else part
        elif span.kind == "code":
            yield from _code_chunks(span, limit)
        else:
            raise CannotSplitError


def format_discord_messages(content: str, maximum_length: int) -> list[str]:
    """リンクを整形し、書式と文字数の上限を守った投稿に分割します。

    Args:
        content: 生成ファイルの内部リンクを取り除いた回答本文。
        maximum_length: 1投稿の最大長。

    Returns:
        Discordに送る本文の一覧。空の回答では空リスト。

    Raises:
        ValueError: 最大長が正の整数でない場合。
        CannotSplitError: 分割できないURLなどが上限を超える場合。

    """
    if maximum_length < 1:
        message = "maximum_length must be greater than zero"
        raise ValueError(message)
    try:
        text = normalize_links(content)
        if _size(text) <= maximum_length:
            return [text] if text.strip() else []
        chunks = _pack(_pieces(_group(text), maximum_length), maximum_length)
    except TimeoutError as exc:
        raise CannotSplitError from exc
    logger.info("Discord response split into %d chunks", len(chunks))
    return [chunk for chunk in chunks if chunk.strip()]
