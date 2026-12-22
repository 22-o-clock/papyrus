from datetime import UTC, datetime
from io import BytesIO
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import discord

from cogs.moving.moving import CopyProgress, create_webhook_message, fetch_message_id_from_url, send_copy_via_webhook
from core.exception.exception import ArgumentError
from core.tools.discord_markdown import DISCORD_CONTENT_LIMIT
from core.tools.replies import UNAVAILABLE_REPLY_PREFIX
from core.tools.webhook import MAX_WEBHOOK_FILES, webhook_content

MESSAGE_ID = 123456789
COPIED = "https://discord.com/channels/1/3/4"


def _not_found() -> discord.NotFound:
    """テスト用のメッセージ取得失敗を作成する。"""
    return discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown Message")


class CopyTest(IsolatedAsyncioTestCase):
    """返信先の解決・送信結果・原文の維持を検証する。"""

    def setUp(self) -> None:
        self.message = Mock(
            id=2,
            content="本文",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            edited_at=None,
            stickers=[],
            interaction_metadata=None,
            attachments=[],
            embeds=[],
            reference=Mock(message_id=1),
        )
        self.message.author.display_name = "member"
        self.message.channel.fetch_message = AsyncMock(side_effect=_not_found())

    async def test_missing_reply_does_not_prevent_sending_or_hide_other_failures(self) -> None:
        """返信元だけの取得失敗と実際の送信失敗を区別する。"""
        hook = Mock(send=AsyncMock(side_effect=[Mock(jump_url=COPIED), _not_found()]))
        progress = CopyProgress()
        with self.assertLogs(level="WARNING"):
            await send_copy_via_webhook(hook, Mock(), self.message, progress, 0)
            self.message.id = 3
            self.message.reference = None
            await send_copy_via_webhook(hook, Mock(), self.message, progress, 0)
        if hook.send.await_args_list[0].kwargs["content"] != UNAVAILABLE_REPLY_PREFIX + "本文":
            self.fail("返信元が取得できなくても本文のコピーが必要です")
        if progress.urls != {2: COPIED} or progress.summary() != "コピー結果\n成功 1件 / 失敗 1件\n返信元の取得失敗 1件":
            self.fail(progress.summary())

    async def test_uses_known_copy_if_original_disappears(self) -> None:
        """元の投稿が消えた後もコピー先を参照する。"""
        progress = CopyProgress(urls={1: COPIED})
        with self.assertLogs("core.tools.replies", level="WARNING"):
            payload = await create_webhook_message(self.message, progress)
        if payload["content"] != f"> [***in reply to a message***]({COPIED})\n本文" or progress.missing_replies != 1:
            self.fail(payload["content"])

    async def test_long_copy_retains_reply_edit_and_original_attachment(self) -> None:
        """返信引用を短縮せず、本文のみ別ファイルにする。"""
        ref = Mock(clean_content="前🍎後", jump_url="https://discord.com/channels/1/2/1")
        ref.author.display_name = "member"
        self.message.channel.fetch_message = AsyncMock(return_value=ref)
        self.message.content = "本文" * 990
        self.message.edited_at = self.message.created_at
        original = discord.File(BytesIO(b"file"), filename="message.txt")
        self.message.attachments = [Mock(to_file=AsyncMock(return_value=original))]
        payload = await create_webhook_message(self.message, CopyProgress(urls={1: COPIED}))
        prefix = f"> [***in reply to @member:*** 前]({COPIED})🍎[後]({COPIED})\n"
        if not payload["content"].startswith(prefix) or not payload["content"].endswith(" *(edited)*"):
            self.fail(payload["content"])
        first, body = payload["files"]
        if first is not original or body.filename == first.filename or body.fp.read() != self.message.content.encode():
            self.fail("添付または本文が失われました")


class WebhookContentTest(TestCase):
    """Webhookの文字数および添付枠の境界を検証する。"""

    def test_exact_limit_stays_inline(self) -> None:
        """上限ちょうどでファイルに切り替えない。"""
        files: list[discord.File] = []
        text = "あ" * (DISCORD_CONTENT_LIMIT - 2)
        if webhook_content(text, files, prefix="🍎") != "🍎" + text or files:
            self.fail("上限以内の本文が変更されました")
        webhook_content(text, files, prefix="🍎A")
        if len(files) != 1 or files[0].fp.read() != text.encode():
            self.fail("上限超過時に本文を添付できていません")

    def test_oversized_metadata_retains_original_body_separately(self) -> None:
        """引用などの付加情報だけで上限を超える場合も本文とは別に保持する。"""
        files = [discord.File(BytesIO(b"other"), filename="metadata.txt")]
        prefix = "前🍎" * 800
        content = webhook_content("本文\r\n", files, prefix=prefix, suffix="(edited)")
        _, body, metadata = files
        if metadata.filename == "metadata.txt" or metadata.filename not in content:
            self.fail("付加情報のファイルを区別できません")
        if body.fp.read() != "本文\r\n".encode() or metadata.fp.read() != (prefix + "(edited)").encode():
            self.fail("原文または付加情報が変更されました")

    def test_full_attachment_slots_preserve_all_files(self) -> None:
        """元の添付枠が埋まっているときも本文と全添付を保持する。"""
        files = [discord.File(BytesIO(bytes([n])), filename=f"{n}.dat") for n in range(MAX_WEBHOOK_FILES)]
        files[-1].spoiler = True
        text = "あ" * (DISCORD_CONTENT_LIMIT + 1)
        webhook_content(text, files)
        if len(files) != MAX_WEBHOOK_FILES or not files[-2].spoiler or files[-1].fp.read() != text.encode():
            self.fail("添付枠を超過したか、本文またはスポイラーが失われました")
        with ZipFile(files[-2].fp) as archive:
            data = [file.fp.read() for file in files[:-2]] + [archive.read(item) for item in archive.namelist()]
        if data != [bytes([n]) for n in range(MAX_WEBHOOK_FILES)]:
            self.fail("ZIP内に全ての元ファイルが保持されていません")


class FetchMessageIdFromUrlTest(TestCase):
    def test_extracts_message_id(self) -> None:
        result = fetch_message_id_from_url(f"https://discord.com/channels/1/2/{MESSAGE_ID}")
        if result != MESSAGE_ID:
            raise AssertionError

    def test_rejects_invalid_url(self) -> None:
        try:
            fetch_message_id_from_url("https://example.com/not-a-message")
        except ArgumentError as error:
            if not str(error):
                raise AssertionError from error
            return
        raise AssertionError
