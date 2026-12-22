# ruff: noqa: PT009, PT027, RUF001 -- unittestを使用し、Discordでの全角記号を再現する。
import unittest

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from cogs.chatbot.services.discord_markdown import normalize_links
from cogs.chatbot.services.message_delivery import split_discord_response

POST = "https://discord.com/channels/1/2/3"
OTHER = "https://discord.com/channels/1/4/5"


class DiscordLinkTest(unittest.TestCase):
    """Discord向けのリンク調整で引用やURLを損なわないことを検証します。"""

    def test_reply_with_multiple_quotes_and_emoji(self) -> None:
        text = f"同点：[A B「感想」]({POST}) ／ [太郎「最高‼️😋」]({OTHER})"
        expected = f"同点：[A B「感想」]({POST}) ／ [太郎「最高]({OTHER})‼️😋[」]({OTHER})"
        self.assertEqual(split_discord_response(text), [expected])
        self.assertEqual(normalize_links(expected), expected)

    def test_adjacent_japanese_and_links(self) -> None:
        text = f"詳細は[本文]({POST})[続き]({OTHER})です。"
        self.assertEqual(normalize_links(text), text)

    def test_mobile_compatible_labels_are_preserved(self) -> None:
        for label in (
            "太郎「感想」",
            "集計表『金額』",
            "案内[補足]",
            "集計表の**金額**",
            "集計表の*金額*",
            "集計表の__金額__",
            "集計表の~~金額~~",
            "集計表の||金額||",
            "集計表の`金額`",
            r"集計表\金額",
            "集計表<金額>",
            "集計表の\n合計金額",
            "あ" * 48,
            "あ" * 49,
            "© 2026 ABC™",
        ):
            with self.subTest(label=label):
                text = f"対象は[{label}]({POST})です。"
                self.assertEqual(normalize_links(text), text)

    def test_links_each_text_run_around_emoji(self) -> None:
        for emoji in ("🍎", "🍎🍊", "👍🏽", "☝🏽", "👨‍👩‍👧‍👦", "🇯🇵", "1️⃣", "*️⃣", "❤️", "<:apple:12>", "<a:orange:34>"):
            with self.subTest(emoji=emoji):
                source = f"[{emoji}前{emoji}中 {emoji} 後{emoji}]({POST})"
                expected = f"{emoji}[前]({POST}){emoji}[中]({POST}) {emoji} [後]({POST}){emoji}"
                self.assertEqual(normalize_links(source), expected)
                self.assertEqual(normalize_links(expected), expected)

    def test_emoji_inside_markup(self) -> None:
        for label, expected in (
            ("[前🍎後]", rf"[\[前]({POST})🍎[後\]]({POST})"),
            ("**前🍎後**", f"**[前]({POST})🍎[後]({POST})**"),
            ("||前🍎後||", f"||[前]({POST})🍎[後]({POST})||"),
            ("`前🍎後`", f"[`前`]({POST})🍎[`後`]({POST})"),
            ("🍎🍊", f"🍎🍊 <{POST}>"),
            ("**🍎**", f"**🍎** <{POST}>"),
        ):
            with self.subTest(label=label):
                self.assertEqual(normalize_links(f"[{label}]({POST})"), expected)
                self.assertEqual(normalize_links(expected), expected)

    def test_url_in_label_is_only_removed_for_exact_matches(self) -> None:
        for label in (f"元投稿 {POST}", f"<{POST}> 元投稿"):
            with self.subTest(label=label):
                self.assertEqual(normalize_links(f"[{label}]({POST})"), f"[元投稿]({POST})")
        self.assertEqual(normalize_links(f"[元投稿 {OTHER}]({POST})"), f"元投稿 {OTHER} → <{POST}>")
        self.assertEqual(normalize_links(f"[{POST}0]({POST})"), f"{POST}0 → <{POST}>")
        self.assertEqual(normalize_links(f"[🍎元 {POST}]({POST})"), f"🍎[元]({POST})")
        target = "<https://example.com/a?x=1&y=2#part>"
        self.assertEqual(normalize_links(f"[前🍎後]({target})"), f"[前]({target})🍎[後]({target})")

    def test_normal_links_escapes_and_code_are_unchanged(self) -> None:
        for text in (
            f"**[元投稿]({POST})**",
            f"[元投稿](<{POST}>)",
            f"`例は[ここ]({POST})`",
            f"```md\n例は[ここ]({POST})\n```",
            f"```md\n例は[ここ]({POST})",
            rf"例は\[ここ]({POST})",
            f"参考 {POST} と <{OTHER}>",
        ):
            with self.subTest(text=text):
                self.assertEqual(normalize_links(text), text)

    def test_preserves_complete_url_in_fallback(self) -> None:
        url = "https://example.org/a_(b(c))?query=%20#part"
        self.assertEqual(normalize_links(f"[記事]({url})"), f"記事 <{url}>")
        self.assertEqual(normalize_links(f"[参照]({POST}"), f"参照 <{POST}>")
        self.assertEqual(normalize_links(f"[{POST}]({POST})"), f"<{POST}>")
        self.assertEqual(normalize_links(f'[参照]({POST} "title")'), f"[参照]({POST})")

    def test_logs_counts_without_message_or_url(self) -> None:
        with self.assertLogs("cogs.chatbot.services.discord_markdown", level="INFO") as logs:
            normalize_links(f"[「非公開🍎」]({POST}) [資料]({OTHER}")
        self.assertIn("normalized=2 fallback=1", logs.output[0])
        self.assertNotIn("非公開", logs.output[0])
        self.assertNotIn("discord.com", logs.output[0])


class DiscordSplitTest(unittest.TestCase):
    """改行優先の長文分割と分割禁止の書式を検証します。"""

    def test_split_keeps_every_link_around_emoji(self) -> None:
        """絵文字の前後にリンクを追加した後も、境界で文字やURLを失いません。"""
        source = f"同点：[太郎「テスト」]({POST}) ／ [A B「感想😋」]({OTHER})"
        expected = normalize_links(source)
        limit = DISCORD_RESPONSE_CHUNK_LENGTH
        for offset in range(len(expected) + 2):
            with self.subTest(offset=offset):
                prefix = "あ" * (limit - offset)
                chunks = split_discord_response(prefix + source)
                self.assertEqual("".join(chunks), prefix + expected)
                for link in (f"[太郎「テスト」]({POST})", f"[A B「感想]({OTHER})", f"[」]({OTHER})"):
                    self.assertEqual(sum(part.count(link) for part in chunks), 1)

    def test_each_atomic_element_can_move_to_the_next_post(self) -> None:
        for token in (
            f"[発言を見る]({POST})",
            POST,
            f"<{POST}>",
            "`[説明](https://example.org)`",
            "```py\nprint('abc')\n```",
            "**太字**",
            "||秘密||",
            "<@123456>",
            "<@!123456>",
            "<@&123456>",
            "<#123456>",
            "<a:fox:12345>",
            "<:fox:12345>",
            "<t:123456:R>",
            "</test cmd:123456>",
            r"\*",
            "👨‍👩‍👧‍👦",
            "か\u3099",
        ):
            with self.subTest(token=token):
                content = "a" * 46 + " " + token + " 続き"
                limit = 48
                chunks = split_discord_response(content, limit)
                self.assertEqual("".join(chunks), content)
                self.assertTrue(all(len(c.encode("utf-16-le")) <= 2 * limit for c in chunks))
                self.assertTrue(any(token in c for c in chunks))

    def test_newline_at_limit_and_natural_breaks(self) -> None:
        self.assertEqual(split_discord_response("12345\n67", 5), ["12345", "\n67"])
        self.assertEqual(split_discord_response("ab\n\ncd\nef", 7), ["ab\n\n", "cd\nef"])
        self.assertEqual(split_discord_response("文です。次の文です", 6), ["文です。", "次の文です"])
        self.assertEqual(split_discord_response("🍎" * 951), ["🍎" * 950, "🍎"])
        with self.assertRaises(ValueError):
            split_discord_response("x", 0)

    def test_reopens_long_styles_and_inline_code(self) -> None:
        for marker in ("**", "*", "_", "__", "***", "~~", "||", "`", "``"):
            with self.subTest(marker=marker):
                text = marker + "abcdefghi" + marker
                chunks = split_discord_response(text, 2 * len(marker) + 5)
                self.assertEqual(chunks, [marker + "abcde" + marker, marker + "fghi" + marker])
        self.assertEqual(split_discord_response("**abcd efgh ijkl**", 10), ["**abcd** ", "**efgh** ", "**ijkl**"])

    def test_nested_spoiler_and_link_are_kept_in_bold(self) -> None:
        text = "**||abcdefghij||**"
        self.assertEqual(split_discord_response(text, 13), ["**||abcde||**", "**||fghij||**"])
        link = f"[発言を見る]({POST})"
        chunks = split_discord_response(f"**前の説明です {link} 末尾の説明**", len(link) + 5)
        self.assertTrue(any(f"**{link}**" in part for part in chunks))
        self.assertEqual("".join(chunks).replace("**", ""), f"前の説明です {link} 末尾の説明")

    def test_plain_url_in_spoiler_keeps_both_delimiters(self) -> None:
        content = f"||長い前置きの文章 {POST}||"
        chunks = split_discord_response(content, len(POST) + 4)
        self.assertEqual(chunks, ["||長い前置きの文章|| ", f"||{POST}||"])
        self.assertEqual(split_discord_response("**abc *1234567890***", 11), ["**abc** ", "***12345***", "***67890***"])

    def test_reopens_code_without_interpreting_its_contents(self) -> None:
        lines = ["def example():\n", "    print('**')\n", "    return 123\n"]
        text = "```python\n" + "".join(lines) + "```"
        chunks = split_discord_response(text, 30)
        self.assertEqual(chunks, ["```python\n" + line + "```" for line in lines])
        long_line = "a" * 53
        limit = 21
        chunks = split_discord_response("```js\n" + long_line + "\n```", limit)
        self.assertTrue(all(len(c) <= limit and c.startswith("```js\n") and c.endswith("\n```") for c in chunks))
        self.assertEqual("".join(c[6:-4] for c in chunks), long_line)

    def test_long_unformatted_text_has_no_loss(self) -> None:
        text = "foo_bar_baz 例です。Apple🍏\n1. a\n2. b\n\n" * 240
        chunks = split_discord_response(text)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(s.strip() and len(s.encode("utf-16-le")) <= 2 * DISCORD_RESPONSE_CHUNK_LENGTH for s in chunks))
