"""Web写真の取得に失敗しても、壊れたファイルを添付しないことを確認します。"""

import base64
import io
import socket
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from PIL import Image

from cogs.chatbot.services.web_image_download import _public_socket, discord_image_input, fetch_image

IMAGE = "https://example.org/image.jpg"
THUMBNAIL = "https://example.org/thumb.png"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


def response(status: int, data: bytes) -> AsyncMock:
    """Content-Lengthのない画像サーバーの応答を模擬します。"""
    stream = AsyncMock()
    stream.__aiter__.return_value = [data[:10], data[10:]]
    content = Mock(iter_chunked=Mock(return_value=stream))
    request = AsyncMock()
    request.__aenter__.return_value = Mock(status=status, content_length=None, content=content)
    return request


class WebImageDownloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_discord_proxy_preserves_escaped_query_in_path(self) -> None:
        """署名対象のパスを再エンコードせず、画像データをモデルへ渡します。"""
        proxy = "https://images-ext-1.discordapp.net/external/signature/https/example.org/photo%3Fw%3D1200%26h%3D630"
        with patch.object(aiohttp.ClientSession, "get", return_value=response(200, PNG)) as get:
            data = await discord_image_input(proxy)
        if str(get.call_args.args[0]) != proxy or get.call_args.kwargs["allow_redirects"]:
            self.fail("プロキシのパスが変わったかリダイレクトが有効です")
        if data != "data:image/png;base64," + base64.b64encode(PNG).decode("ascii"):
            self.fail("取得した画像データが変化しました")

    async def test_non_proxy_urls_are_not_fetched_locally(self) -> None:
        """通常の添付URLや似た名前のホストをプロキシとして扱いません。"""
        with patch.object(aiohttp.ClientSession, "get") as get:
            for url in (
                IMAGE,
                "https://images-ext-1.discordapp.net.example.org/test",
                "https://cdn.discordapp.com/attachments/a",
            ):
                if await discord_image_input(url) != url:
                    self.fail("プロキシ以外のURLを変更しました")
            get.assert_not_called()

    def test_block_local_or_non_http_endpoints(self) -> None:
        """DNS解決後の接続先が公開HTTPの範囲外なら接続しません。"""
        for ip, port in (
            ("127.0.0.1", 80),
            ("::1", 443),
            ("::ffff:192.168.1.1", 80),
            ("169.254.169.254", 80),
            ("224.0.0.1", 80),
            ("8.8.8.8", 22),
        ):
            with self.subTest(ip=ip), self.assertRaises(OSError):  # noqa: PT027 - unittestを使用。
                _public_socket((socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)))

    async def test_fallback_to_real_thumbnail(self) -> None:
        """アクセス拒否・偽画像・通信失敗の場合はサムネイルを試します。"""
        for first in (response(403, b"denied"), response(200, b"<html>error</html>"), TimeoutError()):
            with patch.object(aiohttp.ClientSession, "get", side_effect=[first, response(200, PNG)]) as get:
                result = await fetch_image((IMAGE, THUMBNAIL), len(PNG))
                if not result or (result.content, result.extension, result.url) != (PNG, "png", THUMBNAIL):
                    self.fail("サムネイルが添付候補になりませんでした")
                get.assert_called_with(THUMBNAIL, allow_redirects=False)

    async def test_oversized_truncated_or_redirect_is_not_attached(self) -> None:
        """宣言サイズに依存せず、破損・上限超過・リダイレクトを拒否します。"""
        for data, limit, status in ((PNG, len(PNG) - 1, 200), (PNG[:32], len(PNG), 200), (PNG, len(PNG), 302)):
            with patch.object(aiohttp.ClientSession, "get", return_value=response(status, data)):
                if await fetch_image((IMAGE,), limit) is not None:
                    self.fail("送信できないファイルを受け入れました")

    async def test_original_bytes_are_preserved(self) -> None:
        """URLの拡張子よりも実体を優先し、画像の再圧縮や追加取得は行いません。"""
        with patch.object(aiohttp.ClientSession, "get", return_value=response(200, PNG)) as get:
            result = await fetch_image((IMAGE, THUMBNAIL), len(PNG))
            if not result or (result.content, result.extension, result.url) != (PNG, "png", IMAGE):
                self.fail("取得した画像の形式や内容が変わりました")
            get.assert_called_once_with(IMAGE, allow_redirects=False)
            with Image.open(io.BytesIO(base64.b64decode(result.preview.removeprefix("data:image/jpeg;base64,")))) as preview:
                preview.load()
                if preview.format != "JPEG" or preview.size != (1, 1):
                    self.fail("確認用の静止画を読み込めませんでした")
