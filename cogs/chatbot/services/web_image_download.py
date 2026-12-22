"""Web画像検索結果とDiscordのEmbedプロキシから画像を取得します。"""

import asyncio
import base64
import io
import ipaddress
import re
import socket
from dataclasses import dataclass
from http import HTTPStatus
from logging import getLogger
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps
from yarl import URL

from cogs.chatbot.services.web_sources import web_url

logger = getLogger(__name__)
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
PREVIEW_EDGE = 1024
_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
_DISCORD_PROXY = re.compile(r"https://(?:images-ext-[0-9]+|media)\.discordapp\.net/")


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    """Discordに送る元ファイルと、同じ画像から作ったモデル確認用の静止画。"""

    content: bytes
    extension: str
    url: str
    preview: str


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


def _decode_image(data: bytes, url: str) -> DownloadedImage | None:
    """元のバイト列を保ち、向きを反映した縮小画像だけをモデルの入力用に変換します。"""
    try:
        with Image.open(io.BytesIO(data), formats=list(_FORMATS)) as image:
            if image.width * image.height > MAX_PIXELS:
                return None
            extension = _FORMATS[image.format or ""]
            image.load()
            image.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE))
            ImageOps.exif_transpose(image, in_place=True)
            # 透過領域は白背景に合成し、アニメーションは先頭フレームだけを渡す。
            rgba = image.convert("RGBA")
            preview = Image.new("RGB", rgba.size, "white")
            preview.paste(rgba, mask=rgba.getchannel("A"))
            buffer = io.BytesIO()
            preview.save(buffer, format="JPEG", quality=85)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            return DownloadedImage(data, extension, url, f"data:image/jpeg;base64,{encoded}")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


async def _download(session: aiohttp.ClientSession, url: str, limit: int) -> bytes | None:
    """認証情報やCookieを送らず、容量を確認しながら元の画像を読み込みます。"""
    if not web_url(url) or urlsplit(url).port not in (None, 80, 443):
        return None
    # Discordの署名付きパス内の %3D や %26 を復号すると、同じ画像でも401になる。
    target = URL(url, encoded=True) if _DISCORD_PROXY.match(url) else url
    async with session.get(target, allow_redirects=False) as response:
        if response.status != HTTPStatus.OK or (response.content_length or 0) > limit:
            logger.info("Skipped web image (status=%s)", response.status)
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            if len(data) + len(chunk) > limit:
                return None
            data.extend(chunk)
        return bytes(data)


async def fetch_image(urls: tuple[str, ...], limit: int) -> DownloadedImage | None:
    """原画像を優先し、失敗時は検索結果に含まれるサムネイルを試します。

    Args:
        urls: 画像検索結果またはDiscordの画像プロキシのURL。優先順に並べます。
        limit: Discord側の添付上限バイト数。

    Returns:
        画像本体と確認用画像、判定した拡張子、採用したURL。取得できなければNone。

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
                if data and (image := await asyncio.to_thread(_decode_image, data, url)):
                    return image
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                logger.info("Failed to retrieve a web image")
    return None


async def discord_image_input(url: str) -> str:
    """Discordのプロキシ画像はURLを再解釈されないよう、取得できれば画像データで渡します。"""
    if _DISCORD_PROXY.match(url) and (image := await fetch_image((url,), MAX_IMAGE_BYTES)):
        if image.extension == "gif":
            return image.preview
        subtype = "jpeg" if image.extension == "jpg" else image.extension
        return f"data:image/{subtype};base64,{base64.b64encode(image.content).decode('ascii')}"
    return url
