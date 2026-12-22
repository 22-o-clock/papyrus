import unittest

from openai.types.responses import ResponseOutputText
from openai.types.responses.response_output_text import AnnotationURLCitation

from cogs.chatbot.services.message_delivery import split_discord_response
from cogs.chatbot.services.web_sources import add_web_citations
from core.tools.discord_markdown import discord_length

URL = "https://example.org/entry"
SCHEDULE = "https://example.org/date?year=2026#day"


def source(start: int, end: int, url: str = URL, title: str = "募集要項") -> AnnotationURLCitation:
    """APIのテキストパート内の位置を使った引用を作ります。"""
    return AnnotationURLCitation(type="url_citation", start_index=start, end_index=end, url=url, title=title)


def part(text: str, *sources: AnnotationURLCitation) -> ResponseOutputText:
    """引用付きのテキストパートを作ります。"""
    return ResponseOutputText(type="output_text", text=text, annotations=[*sources])


class WebSourcesTest(unittest.TestCase):
    """引用位置とDiscord向けのリンク整形の組み合わせを検証します。"""

    def test_keep_existing_sources(self) -> None:
        """引用が外側の丸括弧まで含む場合や裸のURLの場合も元の表現を残します。"""
        for original in [f"([公式サイト]({URL}))", f"[公式](<{URL}>)", URL, f"<{URL}>"]:
            text = "🗼こんにちは。 " + original
            result = add_web_citations(text, [part(text, source(text.index(original), len(text)))])
            if result != text:
                self.fail(result)

    def test_existing_source_after_claim(self) -> None:
        """引用範囲が主張の部分だけを指す場合にも、直後のリンクを重複させません。"""
        claim = "受付は金曜。"
        text = f"{claim} ([公式]({URL}))"
        if add_web_citations(text, [part(text, source(0, len(claim)))]) != text:
            self.fail("既存の出典と重複しました")

    def test_multiple_parts_and_sources(self) -> None:
        """絵文字を含む複数パートの位置と、同じ場所の出典の順序・重複を確認します。"""
        first = "🍎受付は金曜。"
        second = "開催は日曜。会場未定。"
        parts = [part(first, source(1, len(first))), part(second, source(0, 6, SCHEDULE, "日程"), source(0, 6), source(0, 6))]
        expected = f"{first} [募集要項]({URL})開催は日曜。 [日程]({SCHEDULE}) [募集要項]({URL})会場未定。"
        result = add_web_citations(first + second, parts)
        if result != expected:
            self.fail(result)

    def test_no_guessing(self) -> None:
        """対応しない原文や範囲外の位置、コードやリンクの途中、危険なURLは補完しません。"""
        text = f"コード `abc` [日程]({SCHEDULE})"
        data = part(
            text,
            source(-1, 3),
            source(1, len(text) + 1),
            source(0, 6),
            source(1, text.index("程")),
            source(0, 3, "javascript:alert(0)"),
            source(0, 3, "https://user@example.org/"),
        )
        if add_web_citations(text, [data]) != text or add_web_citations(text, [part("別の文", source(0, 3))]) != text:
            self.fail("補完できない箇所の本文が変化しました")

    def test_untrusted_title_and_split(self) -> None:
        """外部のページ名にMarkdownが含まれてもリンクの追加や分断を許しません。"""
        text = "長い回答です。" * 10
        title = "サイト](https://other.example) [@everyone"
        rendered = add_web_citations(text, [part(text, source(0, len(text), title=title))])
        limit = 64
        chunks = split_discord_response(rendered, maximum_length=limit)
        if not chunks[-1].endswith(f"[example.org]({URL})") or any(discord_length(c) > limit for c in chunks):
            self.fail(str(chunks))
        if "other.example" in rendered or "@everyone" in rendered:
            self.fail(rendered)
