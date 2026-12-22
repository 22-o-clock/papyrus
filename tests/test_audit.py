import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import Attachment, Message, TextChannel

from cogs.audit.audit import (
    Audit,
    Event,
    _has_auditable_edit,
    create_webhook_log_message,
)
from core.tools.replies import UNAVAILABLE_REPLY_PREFIX, fetch_reply_prefix

if TYPE_CHECKING:
    from discord.ext import commands


def _not_found() -> discord.NotFound:
    response = Mock(status=404, reason="Not Found", headers={})
    return discord.NotFound(response, {"code": 10008, "message": "Unknown Message"})


class AuditableEditTest(unittest.TestCase):
    def test_detects_attachment_addition_without_content_change(self) -> None:
        before = cast("Message", SimpleNamespace(content="same", attachments=[]))
        after = cast("Message", SimpleNamespace(content="same", attachments=[object()]))

        if not _has_auditable_edit(before, after):
            raise AssertionError

    def test_ignores_non_content_update_when_attachments_are_unchanged(self) -> None:
        attachment = object()
        before = cast("Message", SimpleNamespace(content="same", attachments=[attachment]))
        after = cast("Message", SimpleNamespace(content="same", attachments=[attachment]))

        if _has_auditable_edit(before, after):
            raise AssertionError


class AuditLogMessageTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _message(*, attachments: list[Attachment], fetch_message: AsyncMock | None = None) -> Message:
        channel = SimpleNamespace(name="general", fetch_message=fetch_message or AsyncMock())
        return cast(
            "Message",
            SimpleNamespace(
                attachments=attachments,
                author=SimpleNamespace(display_name="member", display_avatar=SimpleNamespace(url="https://example.com/avatar")),
                channel=channel,
                content="message body",
                created_at=datetime(2026, 7, 26, tzinfo=UTC),
                edited_at=None,
                embeds=[],
                guild=None,
                interaction_metadata=None,
                jump_url="https://discord.com/channels/1/2/3",
                reference=None,
                stickers=[],
            ),
        )

    def _reply(self, name: str, text: str) -> Message:
        """表示名と引用文を指定して返信の監査対象を作る。"""
        ref = SimpleNamespace(
            author=SimpleNamespace(display_name=name), clean_content=text, jump_url="https://discord.com/channels/1/2/456"
        )
        message = self._message(attachments=[], fetch_message=AsyncMock(return_value=ref))
        message.reference = SimpleNamespace(message_id=456)
        return message

    async def test_links_reply_text_around_emoji_in_both_events(self) -> None:
        """返信元の絵文字をリンクから外し、監査対象の本文はそのまま残す。"""
        url = "https://discord.com/channels/1/2/456"
        message = self._reply("前🍎後", "資料👩‍💻続き🍎🍊")
        message.content = "[本文🍎](https://example.com)"
        expected = f"> ***[in reply to @前]({url})🍎[後:]({url})*** [資料]({url})👩‍💻[続き]({url})🍎🍊\n"
        for event in Event:
            with self.subTest(event=event):
                content = (await create_webhook_log_message(message, event))["content"]
                if not content.startswith(expected + message.content + "\n") or not content.endswith(f"]({message.jump_url})"):
                    self.fail(content)

    async def test_shows_domains_before_truncating_reply_preview(self) -> None:
        """URLをドメインにしてから引用し、リンク先は返信元の投稿に保つ。"""
        url = "https://discord.com/channels/1/2/456"
        for text, preview in (
            ("通常の\n引用", "通常の引用"),
            ("https://www.example.com/article/123456?x=1#top", "example.com"),
            ("記事「HTTP://WWW.News.Example.org:8080/path」", "記事「news.example.org」"),
            ("[a](HTTPS://t.co)", r"\[a\](t.co)"),
            ("https://a.com/ と https://b.com/", "a.com と b.com"),
            ("https://www.research-center.example.com/report", "research-center.example.com"),
            ("参考 https://research-center.example.com/report 続き", "参考 research-center.example.com…"),
            ("あ" * 19 + "https://example.com/", "あ" * 19 + "example.com"),
            ("あ" * 20 + "https://example.com/", "あ" * 20 + "…"),
            ("https://example.com/ " + "あ" * 9, "example.com " + "あ" * 8 + "…"),
            ("https://" + "a" * 300, "【リンク】"),
            ("https://[invalid", "【リンク】"),
        ):
            with self.subTest(text=text):
                prefix, _ = await fetch_reply_prefix(self._reply("member", text))
                if prefix != f"> [***in reply to @member:*** {preview}]({url})\n":
                    self.fail(prefix)

    async def test_keeps_reply_target_and_body_with_urls_and_emoji(self) -> None:
        """表示名と引用文のURLだけを短縮し、絵文字を挟んでも元投稿へリンクする。"""
        url = "https://discord.com/channels/1/2/456"
        message = self._reply("https://www.example.net", "確認🍎https://www.example.com/news")
        message.content = "本文 https://www.example.com/news"
        expected = f"> [***in reply to @example.net:*** 確認]({url})🍎[example.com]({url})\n{message.content}\n"
        for event in Event:
            with self.subTest(event=event):
                content = (await create_webhook_log_message(message, event))["content"]
                if not content.startswith(expected):
                    self.fail(content)

    async def test_keeps_complete_emoji_at_preview_limit(self) -> None:
        """引用末尾の絵文字を途中で切らず、省略記号も返信元にリンクする。"""
        url = "https://discord.com/channels/1/2/456"
        start = "あ" * 19
        for emoji in ("👩‍💻", "<a:apple:123456789123456789>"):
            with self.subTest(emoji=emoji):
                prefix, _ = await fetch_reply_prefix(self._reply("member", f"{start}{emoji}続き"))
                if prefix != f"> [***in reply to @member:*** {start}]({url}){emoji}[…]({url})\n":
                    self.fail(prefix)

    async def test_repeated_reply_links_do_not_crowd_out_original_content(self) -> None:
        """リンクの繰り返しで上限を超えた場合も引用を維持し、本文だけを添付する。"""
        message = self._reply("member", "前🍎" * 10)
        message.content = "🍊" * 880
        payload = await create_webhook_log_message(message, Event.delete)
        prefix, _ = await fetch_reply_prefix(message)
        if not payload["content"].startswith(prefix) or "(deleted;" not in payload["content"]:
            self.fail(payload["content"])
        (file,) = payload["files"]
        if file.fp.read() != message.content.encode("utf-8") or file.filename not in payload["content"]:
            self.fail("本文を原文のまま添付できていません")

    async def test_continues_when_referenced_message_is_unavailable(self) -> None:
        fetch_message = AsyncMock(side_effect=_not_found())
        message = self._message(attachments=[], fetch_message=fetch_message)
        message.reference = SimpleNamespace(message_id=456)

        with self.assertLogs("core.tools.replies", level="WARNING"):
            prefix, missing = await fetch_reply_prefix(message)

        if not missing or prefix != UNAVAILABLE_REPLY_PREFIX:
            raise AssertionError(prefix)
        fetch_message.assert_awaited_once_with(456)

    async def test_uses_cached_attachment_and_keeps_log_when_one_is_unavailable(self) -> None:
        available_file = Mock()
        available_to_file = AsyncMock(return_value=available_file)
        available = cast(
            "Attachment",
            SimpleNamespace(
                id=1,
                filename="available.txt",
                to_file=available_to_file,
            ),
        )
        unavailable_to_file = AsyncMock(side_effect=_not_found())
        unavailable = cast(
            "Attachment",
            SimpleNamespace(
                id=2,
                filename="missing.txt",
                to_file=unavailable_to_file,
            ),
        )
        message = self._message(attachments=[available, unavailable])

        payload = await create_webhook_log_message(message, Event.delete)

        if payload["files"] != [available_file]:
            raise AssertionError(payload["files"])
        if "Attachment unavailable: missing.txt" not in payload["content"]:
            raise AssertionError(payload["content"])
        available_to_file.assert_awaited_once_with(use_cached=True)
        unavailable_to_file.assert_awaited_once_with(use_cached=True)


class AuditLogMemoryExclusionTest(unittest.IsolatedAsyncioTestCase):
    @patch("cogs.audit.audit.create_webhook_log_message", new_callable=AsyncMock)
    @patch("cogs.audit.audit._get_or_fetch_channel", new_callable=AsyncMock)
    async def test_marks_webhook_log_as_excluded(
        self,
        get_or_fetch_channel: AsyncMock,
        create_webhook_log_message: AsyncMock,
    ) -> None:
        sent_message = SimpleNamespace(id=500)
        hook = SimpleNamespace(id=900, send=AsyncMock(return_value=sent_message))
        channel = Mock(spec=TextChannel)
        channel.id = 20
        message = cast(
            "Message",
            SimpleNamespace(
                guild=SimpleNamespace(id=1),
                channel=channel,
                webhook_id=None,
            ),
        )
        create_webhook_log_message.return_value = {"content": "監査ログ"}
        get_or_fetch_channel.return_value = SimpleNamespace(id=30)
        bot = Mock()
        cog = object.__new__(Audit)
        cog.bot = cast("commands.Bot", bot)
        cog.runtime_environment = cast("Any", SimpleNamespace(is_debug=False))
        cog.server_id = 1
        cog.log_thread = 30
        cog.audit_immunity = []
        cog.hook = cast("discord.Webhook", hook)

        await cog.message_delete_log(message)

        hook.send.assert_awaited_once_with(content="監査ログ", thread=get_or_fetch_channel.return_value, wait=True)
        bot.dispatch.assert_called_once_with("exclude_from_long_term_memory", sent_message)
