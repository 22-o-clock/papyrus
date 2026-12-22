import io
from types import SimpleNamespace
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import discord

from cogs.chatbot.constants import DISCORD_RESPONSE_CHUNK_LENGTH
from cogs.chatbot.services.message_delivery import reply_with_split_response


class MessageDeliveryTest(IsolatedAsyncioTestCase):
    async def test_oversized_url_preserves_response_and_other_files(self) -> None:
        """URL単体が上限を超える場合は原文を添付し、元の添付も維持します。"""
        content = "資料 [参照](https://example.org/file?q=" + "x" * DISCORD_RESPONSE_CHUNK_LENGTH + ")"
        existing = discord.File(io.BytesIO(b"data"), filename="report.csv")
        target = SimpleNamespace(reply=AsyncMock())
        try:
            with self.assertLogs("cogs.chatbot.services.message_delivery", level="WARNING") as logs:
                await reply_with_split_response(cast("Any", target), content, files=[existing])
            target.reply.assert_awaited_once()
            call = target.reply.await_args
            fallback, original = call.kwargs["files"]
            if original is not existing or fallback.filename != "papyrus-response.txt":
                self.fail("添付が欠けています")
            if fallback.fp.getvalue().decode("utf-8") != content or "https" in call.args[0] or "https" in logs.output[0]:
                self.fail("原文が保持されていないか、分割できないURLが本文またはログに含まれています")
        finally:
            existing.close()

    async def test_split_by_total_bytes_preserves_file_positions(self) -> None:
        """本文や件数が上限内でも合計容量が大きい場合は分割します。"""
        second = SimpleNamespace(reply=AsyncMock())
        target = SimpleNamespace(reply=AsyncMock(return_value=second))
        files = [discord.File(io.BytesIO(b"1234"), filename=f"{i}.csv") for i in range(3)]
        try:
            with patch("cogs.chatbot.services.message_delivery.MAX_REPLY_FILE_BYTES", 8):
                await reply_with_split_response(cast("Any", target), "report", files=files)
            if target.reply.await_args.kwargs["files"] != files[:2] or second.reply.await_args.kwargs["files"] != files[2:]:
                self.fail("合計容量に応じて分割されませんでした")
            if any(file.fp.tell() for file in files):
                self.fail("容量確認によって添付の読み込み位置が変わりました")
        finally:
            for file in files:
                file.close()

    async def test_discord_rejection_keeps_text_and_notifies_user(self) -> None:
        """Discordが添付を拒否しても回答本文を届けます。"""
        rejected = discord.HTTPException(cast("Any", SimpleNamespace(status=413, reason="Too large")), "too large")
        target = SimpleNamespace(reply=AsyncMock(side_effect=[rejected, SimpleNamespace(id=2)]))
        file = discord.File(io.BytesIO(b"test"), filename="example.csv")
        try:
            await reply_with_split_response(cast("Any", target), "集計結果", files=[file])
            retried = target.reply.await_args
            if "集計結果" not in retried.args[0] or "添付を送信できません" not in retried.args[0] or "files" in retried.kwargs:
                self.fail("添付失敗の通知または本文が不足しています")
        finally:
            file.close()

    async def test_batches_text_and_files_without_empty_or_duplicate_messages(self) -> None:
        """文字数・添付数の境界と画像のみの回答を確認します。"""
        for content, count, expected in (
            ("caption", 1, [("caption", 1)]),
            ("", 1, [(None, 1)]),
            ("caption", 11, [("caption", 10), (None, 1)]),
            ("a" * (DISCORD_RESPONSE_CHUNK_LENGTH + 1), 1, [("a" * DISCORD_RESPONSE_CHUNK_LENGTH, 1), ("a", 0)]),
            ("", 0, []),
        ):
            with self.subTest(length=len(content), images=count):
                target = SimpleNamespace(reply=AsyncMock())
                second = SimpleNamespace(reply=AsyncMock(return_value=SimpleNamespace(id=2)))
                target.reply.return_value = second
                files = [discord.File(io.BytesIO(b"image"), filename=f"{index}.png") for index in range(count)]
                try:
                    sent = await reply_with_split_response(cast("Any", target), content, files=files)
                    calls = target.reply.await_args_list + second.reply.await_args_list
                    actual = [(call.args[0], len(call.kwargs["files"])) for call in calls]
                    if actual != expected or len(sent) != len(expected):
                        self.fail("送信内容または分割数が一致しません")
                    delivered = [file for call in calls for file in call.kwargs["files"]]
                    if delivered != files:
                        self.fail("添付の順序が変わったか重複・欠落があります")
                finally:
                    for file in files:
                        file.close()
