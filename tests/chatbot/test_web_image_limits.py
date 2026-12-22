"""画像検索の件数、再検索、費用・メモリ対策を実際の通信なしで検証します。"""

import json
from collections.abc import Sequence
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from openai.types.responses import Response, ResponseFunctionWebSearch

from cogs.chatbot.models.reply_conversation import ReplyConversation
from cogs.chatbot.services.message_delivery import MAX_REPLY_FILES
from cogs.chatbot.services.web_image_download import DownloadedImage
from cogs.chatbot.services.web_images import MAX_CANDIDATE_REQUESTS, MAX_SEARCH_ATTEMPTS, WebImages


def results(*names: str) -> Response:
    """指定した名前と同じ掲載ページ・画像を持つ検索結果を作ります。"""
    search = ResponseFunctionWebSearch.model_validate(
        {
            "id": "ws",
            "type": "web_search_call",
            "status": "completed",
            "action": {"type": "search", "query": "塔"},
            "results": [
                {
                    "type": "image_result",
                    "image_url": f"https://example.org/{n}.jpg",
                    "source_website_url": f"https://example.org/{n}",
                }
                for n in names
            ],
        }
    )
    return Response.model_construct(id="resp", usage=None, output=[search])


async def photo(urls: tuple[str, ...], _limit: int) -> DownloadedImage:
    """画像ごとに異なる1バイトの添付データを返します。"""
    return DownloadedImage(urls[0][-5].encode(), "jpg", urls[0], "data:image/jpeg;base64,AA==")


class WebImageLimitsTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.create = AsyncMock(return_value=results())
        client = Mock()
        client.responses.create = self.create
        self.client = client
        self.configure_tools()
        self.enterContext(patch("cogs.chatbot.observability._record_increment", new=AsyncMock()))
        self.download = self.enterContext(patch("cogs.chatbot.services.web_images.fetch_image", side_effect=photo))

    def configure_tools(self) -> None:
        """1回答に閉じた画像検索と選択を準備します。"""
        self.images = WebImages(self.client, 1024)
        state = ReplyConversation()
        self.search = self.images.tool(state, 1)
        self.select = self.images.selection_tool(state, 1)

    async def request_images(self, count: object, query: str = "塔") -> object:
        """モデルのツール引数を直接渡し、スキーマ検証に依存しない制約を確認します。"""
        args = json.dumps({"query": query, "candidate_count": count})
        return await self.search.on_invoke_tool(cast("Any", None), args)

    async def choose(self, ids: Sequence[object]) -> None:
        await self.select.on_invoke_tool(cast("Any", None), json.dumps({"candidate_ids": ids}))

    async def test_rejects_oversize_before_network(self) -> None:
        """過大・負数・型違いの指定は画像検索APIを呼ぶ前に拒否します。"""
        for bad in (10_000, -1, True, "10000"):
            await self.request_images(bad)
        self.create.assert_not_awaited()
        self.download.assert_not_awaited()

    async def test_reserves_on_empty_or_failed_search(self) -> None:
        """最初の検索が失敗しても、分割した要求の合計を上限内に保ちます。"""
        self.create.side_effect = [ValueError("bad response"), results()]
        await self.request_images(MAX_CANDIDATE_REQUESTS - 1)
        await self.request_images(2)
        self.create.assert_awaited_once()
        await self.request_images(1)
        await self.request_images(1)
        actual = [call.kwargs["tools"][0]["image_settings"]["max_results"] for call in self.create.await_args_list]
        if actual != [MAX_CANDIDATE_REQUESTS - 1, 1] or self.images.can_search:
            self.fail(str(actual))

    async def test_empty_searches_stop(self) -> None:
        """候補ゼロでも同じ依頼では試行回数を超過できません。"""
        for _ in range(MAX_SEARCH_ATTEMPTS + 2):
            await self.request_images(1)
        if self.create.await_count != MAX_SEARCH_ATTEMPTS or self.images.can_search:
            self.fail("空振りで試行枠が復活しました")

    async def test_select_across_queries_and_stop_after_selection(self) -> None:
        """APIが多く返した場合にも要求件数を守り、別の検索語の結果をまとめて選べます。"""
        self.create.side_effect = [results("a", "b", "x"), results("b", "c", "d", "e")]
        await self.request_images(2, "昼の塔")
        await self.request_images(4, "夜の塔")
        await self.choose([4, 1, 3, 2])
        await self.request_images(1)
        if [f.content for f in self.images.files] != [b"d", b"a", b"c", b"b"]:
            self.fail("候補番号または選択順が不正です")
        if [call.kwargs["input"] for call in self.create.await_args_list] != ["昼の塔", "夜の塔"]:
            self.fail("選択確定後に検索が行われました")
        if list(self.images.links) != [f.filename for f in self.images.files]:
            self.fail("添付と掲載元が一致しません")

    async def test_storage_and_upload_budgets(self) -> None:
        """取得済み画像の保持と選択した画像の送信には別々の容量制限を適用します。"""
        with patch("cogs.chatbot.services.web_images.MAX_STORED_BYTES", 2):
            self.configure_tools()
        self.create.return_value = results("a", "b", "c")
        await self.request_images(3)
        if self.images.can_search:
            self.fail("保持容量が尽きても検索が有効です")
        with patch("cogs.chatbot.services.web_images.MAX_REPLY_FILE_BYTES", 1):
            await self.choose([1, 2])
            if self.images.files or not self.images.pending:
                self.fail("添付上限を超えた選択が確定しました")
            await self.choose([2])
        if [f.content for f in self.images.files] != [b"b"]:
            self.fail("容量内での再選択に失敗しました")

    async def test_invalid_selections_stop(self) -> None:
        """不正な選択の繰り返しでは写真を確定させません。"""
        self.create.return_value = results("a")
        await self.request_images(1)
        for ids in ([True], [1, 0], ["1"], [1]):
            await self.choose(ids)
        if self.images.files or not self.images.pending:
            self.fail("不正な選択後に未確認の写真が添付されました")

    async def test_reselect_within_discord_file_limit(self) -> None:
        """1回の送信で扱える件数に絞るまで、写真を確定しません。"""
        names = [chr(97 + i) for i in range(MAX_REPLY_FILES + 1)]
        self.create.return_value = results(*names)
        await self.request_images(len(names))
        await self.choose(list(range(1, len(names) + 1)))
        if self.images.files or not self.images.pending:
            self.fail("添付件数の上限が適用されませんでした")
        await self.choose(list(range(1, MAX_REPLY_FILES + 1)))
        if len(self.images.files) != MAX_REPLY_FILES:
            self.fail("上限内で確定できませんでした")
