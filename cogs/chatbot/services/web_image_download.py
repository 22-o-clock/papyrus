"""画像検索結果の公開URLから、Discordに添付できる画像を取得します。"""

import asyncio
import io
import ipaddress
import socket
from http import HTTPStatus
from logging import getLogger
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

from cogs.chatbot.services.web_sources import web_url

logger = getLogger(__name__)
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}


def _public_socket(info: aiohttp.AddrInfoType) -> socket.socket:
    """DNS解決後の実際の接続先を検査し、ローカル・予約済みアドレスを拒否します。"""
    family, kind, protocol, _, address = info
    ip = ipaddress.ip_address(address[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_reserved or address[1] not in {80, 443}:
        reason = "Not a public HTTP endpoint"
        raise OSError(reason)
    return socket.socket(family, kind, protocol)


def _image_extension(data: bytes) -> str | None:
    """画素数を制限して実際にデコードし、HTMLや破損した画像を除外します。"""
    try:
        with Image.open(io.BytesIO(data), formats=list(_FORMATS)) as image:
            if image.width * image.height > MAX_PIXELS:
                return None
            image.load()
            return _FORMATS.get(image.format or "")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


async def _download(session: aiohttp.ClientSession, url: str, limit: int) -> bytes | None:
    """認証情報やCookieを送らず、容量を確認しながら元の画像を読み込みます。"""
    if not web_url(url) or urlsplit(url).port not in (None, 80, 443):
        return None
    async with session.get(url, allow_redirects=False) as response:
        if response.status != HTTPStatus.OK or (response.content_length or 0) > limit:
            logger.info("Skipped web image (status=%s)", response.status)
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            if len(data) + len(chunk) > limit:
                return None
            data.extend(chunk)
        return bytes(data)


async def fetch_image(urls: tuple[str, ...], limit: int) -> tuple[bytes, str, str] | None:
    """原画像を優先し、失敗時は検索結果に含まれるサムネイルを試します。

    Args:
        urls: OpenAIの画像検索結果に由来する候補URL。優先順に並べます。
        limit: Discord側の添付上限バイト数。

    Returns:
        画像本体、判定した拡張子、採用したURL。取得できなければNone。

    """
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(socket_factory=_public_socket),
        timeout=aiohttp.ClientTimeout(total=6, connect=3),
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"Accept": "image/jpeg,image/png,image/webp,image/gif", "Accept-Encoding": "identity"},
        auto_decompress=False,
    ) as session:
        for url in urls:
            try:
                data = await _download(session, url, min(MAX_IMAGE_BYTES, limit))
                if data and (extension := await asyncio.to_thread(_image_extension, data)):
                    return data, extension, url
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                logger.info("Failed to retrieve a web image")
    return None
