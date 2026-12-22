# ruff: noqa: PT009, RUF001 -- unittestを使用し、Discordでの全角記号を再現する。
import unittest

from cogs.chatbot.services.discord_markdown import normalize_links
from cogs.chatbot.services.message_delivery import split_discord_response

POST = "https://discord.com/channels/1/2/3"
OTHER = "https://discord.com/channels/1/4/5"


class DiscordLinkTest(unittest.TestCase):
    """Discord向けのリンク調整で引用やURLを損なわないことを検証します。"""

    def test_reply_with_multiple_quotes_and_emoji(self) -> None:
        text = f"同点：[A B「感想」]({POST}) ／ [太郎「最高‼️😋」]({OTHER})"
        expected = f"同点： A B「感想」 [発言を見る]({POST}) ／ 太郎「最高‼️😋」 [発言を見る]({OTHER})"
        self.assertEqual(split_discord_response(text), [expected])
        self.assertEqual(normalize_links(expected), expected)

    def test_adjacent_japanese_and_links(self) -> None:
        actual = normalize_links(f"詳細は[本文]({POST})[続き]({OTHER})です。")
        self.assertEqual(actual, f"詳細は [本文]({POST}) [続き]({OTHER}) です。")
        self.assertEqual(normalize_links(actual), actual)

    def test_special_labels_and_destinations(self) -> None:
        for label, url, short in (
            ("**注目**", "https://discord.com/channels/1/2", "チャンネルを開く"),
            ("太郎「**感想**」", POST, "発言を見る"),
            ("案内[補足]", "https://example.org/a?q=1&b=2#section", "example.org"),
            ("商品📝", "https://cdn.discordapp.com/attachments/1/2/test_2.csv?ex=1", "test_2.csv"),
        ):
            with self.subTest(url=url):
                actual = normalize_links(f"[{label}]({url})")
                self.assertEqual(actual, f"{label} [{short}]({url})")
                self.assertEqual(normalize_links(actual), actual)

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
            normalize_links(f"[「非公開」]({POST}) [資料]({OTHER}")
        self.assertIn("normalized=2 fallback=1", logs.output[0])
        self.assertNotIn("非公開", logs.output[0])
        self.assertNotIn("discord.com", logs.output[0])
