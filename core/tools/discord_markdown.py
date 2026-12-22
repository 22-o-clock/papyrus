"""Discordの投稿に含まれる書式とリンクを扱います。"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from logging import getLogger
from urllib.parse import urlsplit

import regex

logger = getLogger(__name__)
DISCORD_CONTENT_LIMIT = 2000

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
# 国旗・肌色・ZWJを含む絵文字を1文字として扱い、通常の数字や記号は分割しない。
_EMOJI = regex.compile(
    r"(<a?:\w+:\d+>|(?=\p{Emoji_Presentation}(?!\ufe0e)"
    r"|\p{Extended_Pictographic}[\ufe0f\u200d\p{Emoji_Modifier}]|[0-9#*]\ufe0f?\u20e3)\X)"
)
_LABEL_URL = regex.compile(r"<(?i:https?://)[^\s<>]+>|(?i:https?://)[^\s<>]+")


@dataclass
class FormatStats:
    """ログには変換件数だけを残します。"""

    normalized: int = 0
    fallback: int = 0


def _deduplicate_url(label: str, url: str) -> str | None:
    """表示名からリンク先と完全に同じURLだけを除き、別のURLがあればNoneを返します。"""
    parts = []
    cursor = 0
    for match in _LABEL_URL.finditer(label):
        if match[0].removeprefix("<").removesuffix(">") != url:
            return None
        parts.append(label[cursor : match.start()])
        cursor = match.end()
    if not cursor:
        return label
    parts.append(label[cursor:])
    return "".join(parts).strip()


def _text_link(text: str, target: str, code: str = "") -> str:
    """絵文字の両側にある空白をそのまま残し、文字のある範囲だけをリンクにします。"""
    inner = text.strip()
    if not inner:
        return text
    # 絵文字の前後で分かれた角括弧や末尾のバックスラッシュがリンクを壊さないようにする。
    escaped = regex.sub(r"\\.(*SKIP)(*F)|[\[\]]|\\$", r"\\\g<0>", inner)
    return text.replace(inner, f"[{code}{escaped}{code}]({target})", 1)


def _link(label: str, target: str, end: str, stats: FormatStats) -> str:
    """リンク名の範囲を保ち、絵文字を挟む文字列を同じリンク先に分けます。"""
    label = label[1:-1]
    url = target.removeprefix("<").removesuffix(">")
    cleaned = _deduplicate_url(label, url)
    if cleaned is None:
        stats.fallback += 1
        return f"{label} → <{url}>"
    try:
        parsed = urlsplit(url)
        valid = parsed.hostname and parsed.username is None
    except ValueError:
        valid = False
    if end and valid and "(" not in url and ")" not in url and cleaned.strip():
        if not _EMOJI.search(cleaned):
            return f"[{cleaned}]({target})"
        linked = link_around_emoji(cleaned, target)
        if f"]({target})" in linked:
            return linked
    stats.fallback += 1
    return f"{cleaned} <{url}>" if cleaned.strip() else f"<{url}>"


def protected_ranges(text: str) -> Iterator[tuple[int, int, str | None]]:
    """挿入で壊れるコード・リンクなどの範囲と、リンクの場合はそのURLを返します。"""
    for match in _TOKENS.finditer(text, timeout=0.5):
        target = match["target"] or match["url"]
        yield match.start(), match.end(), target.strip("<>") if target else None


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
        replacement = _link(match["label"], match["target"], match["end"], stats)
        if replacement != match[0]:
            stats.normalized += 1
        parts.extend((content[cursor : match.start()], replacement))
        cursor = match.end()
    parts.append(content[cursor:])
    if stats.normalized:
        logger.info("Discord links normalized=%d fallback=%d", stats.normalized, stats.fallback)
    return "".join(parts)


class CannotSplitError(ValueError):
    """書式やURLを損なわずに1投稿へ収めることができません。"""


# 同一記号を入れ子にせず、対応が取れた装飾だけをまとめる。
_MARKERS = regex.compile(r"\*{1,3}(?!\ufe0f?\u20e3)|_{1,3}|~~|\|\|")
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


def _link_runs(text: str, target: str, code: str = "") -> str:
    """絵文字を区切りとして保持し、間の文字列ごとに同じリンクを設定します。"""
    return "".join(_text_link(part, target, code) if i % 2 == 0 else part for i, part in enumerate(_EMOJI.split(text)))


def link_around_emoji(label: str, target: str) -> str:
    """URLを含まない表示文のうち、絵文字以外の部分に同じリンクを付けます。"""
    parts = []
    pending = []
    for span in _group(label):
        if span.kind not in {"style", "code"} or not _EMOJI.search(span.text):
            pending.append(span.text)
            continue
        parts.append(_link_runs("".join(pending), target))
        pending.clear()
        marker = span.marker
        inner = span.text[len(marker) : -len(marker)]
        if span.kind == "style":
            parts.append(marker + link_around_emoji(inner, target) + marker)
        else:
            parts.append(_link_runs(inner, target, marker))
    parts.append(_link_runs("".join(pending), target))
    return "".join(parts)


def discord_length(text: str) -> int:
    """絵文字などのサロゲートペアも考慮して送信文字数を安全側に見積もります。"""
    return len(text.encode("utf-16-le")) // 2 if not text.isascii() else len(text)


def _boundary(parts: list[str], minimum_length: int) -> int:
    """段落、改行、文末、空白の順に、末尾に近い境界を選びます。"""
    best = len(parts)
    rank = 0
    remaining = minimum_length
    for i, part in enumerate(parts, 1):
        if remaining > 0:
            remaining -= discord_length(part)
            if remaining > 0:
                continue
        if part.endswith("\n"):
            priority = 4 if i > 1 and parts[i - 2].endswith("\n") else 3
        elif part.endswith(("。", "！", "？", ".", "!", "?")):
            priority = 2
        else:
            priority = int(part[-1].isspace())
        if priority >= rank:
            best, rank = i, priority
    return best if any(p.strip() for p in parts[:best]) else len(parts)


def _pack(pieces: Iterable[str], limit: int, *, minimum_length: int = 0) -> list[str]:
    """分割できない単位を上限まで詰め、次の投稿に継続します。"""
    chunks = []
    buffer: list[str] = []
    used = 0
    for piece in pieces:
        size = discord_length(piece)
        if size > limit:
            raise CannotSplitError
        while used + size > limit:
            cut = _boundary(buffer, minimum_length)
            chunks.append("".join(buffer[:cut]))
            buffer = buffer[cut:]
            used = sum(map(discord_length, buffer))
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
    capacity = limit - discord_length(opening + closing)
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
        elif discord_length(span.text) <= limit:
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
        return split_discord_text(normalize_links(content), maximum_length)
    except TimeoutError as exc:
        raise CannotSplitError from exc


def split_discord_text(text: str, maximum_length: int = DISCORD_CONTENT_LIMIT, *, minimum_length: int = 0) -> list[str]:
    """既存の投稿のリンクを整形せず、書式を保って上限に収まるように分割する。"""
    if discord_length(text) <= maximum_length:
        return [text] if text.strip() else []
    try:
        chunks = _pack(_pieces(_group(text), maximum_length), maximum_length, minimum_length=minimum_length)
    except TimeoutError as exc:
        raise CannotSplitError from exc
    logger.info("Discord response split into %d chunks", len(chunks))
    return [chunk for chunk in chunks if chunk.strip()]
