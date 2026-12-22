import re
from logging import getLogger
from pathlib import PurePosixPath

from agents import RunResultStreaming
from openai import AsyncOpenAI
from openai.types.responses.response_output_text import AnnotationContainerFileCitation

from cogs.chatbot.models.reply_conversation import DOCUMENT_EXTENSIONS, GeneratedFile
from cogs.chatbot.services.web_sources import add_web_citations

logger = getLogger(__name__)
OUTPUT_EXTENSIONS = DOCUMENT_EXTENSIONS | {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".zip"}
SANDBOX_LINK = re.compile(r"!?\[([^\]\n]*)\]\(sandbox:/[^)\n]*\)")
SANDBOX_PATH = re.compile(r"sandbox:/[^\s)\]]+")


def _unique_filename(filename: str, used: set[str]) -> str:
    """ディレクトリと制御文字を除き、同じ返信内のファイル名の重複を避けます。"""
    path = PurePosixPath(filename.replace("\\", "/"))
    stem = re.sub(r"[^\w. -]", "_", path.stem).strip(" .")[:60] or "file"
    name = f"{stem}{path.suffix}"
    index = 1
    while name.casefold() in used:
        index += 1
        name = f"{stem}-{index}{path.suffix}"
    used.add(name.casefold())
    return name


async def _download(client: AsyncOpenAI, citation: AnnotationContainerFileCitation, limit: int) -> bytes | None:
    """コンテナの生成物を読み込み、送信上限を超えた時点で中止します。"""
    content = bytearray()
    async with client.containers.files.content.with_streaming_response.retrieve(
        citation.file_id, container_id=citation.container_id
    ) as response:
        async for chunk in response.iter_bytes(chunk_size=64 * 1024):
            if len(content) + len(chunk) > limit:
                return None
            content.extend(chunk)
    return bytes(content)


async def collect_reply_files(
    client: AsyncOpenAI, result: RunResultStreaming, images: list[GeneratedFile], limit: int
) -> tuple[str, list[GeneratedFile]]:
    """最終回答に引用された生成物だけを既存の画像と一緒に返します。

    Args:
        client: コンテナのファイルを取得するAPIクライアント。
        result: 今回のエージェントの実行結果。
        images: 画像生成・編集ツールから返された添付。
        limit: Discordへ送信できる1ファイルの最大バイト数。

    Returns:
        内部リンクを除いた本文と添付。取得失敗時は本文に理由を追記します。

    """
    # SDKは最後のメッセージのテキストを連結する。内部リンクの置換前に原文の引用位置を使う。
    messages = [
        item
        for item in result.raw_responses[-1].output
        if item.type == "message" and item.phase != "commentary" and item.status == "completed"
    ]
    parts = [part for part in messages[-1].content if part.type == "output_text"] if messages else []
    text = add_web_citations(result.final_output or "", parts)
    text = SANDBOX_LINK.sub(r"\1", text)
    text = SANDBOX_PATH.sub("生成ファイル", text)
    files = list(images)
    names = {image.filename.casefold() for image in images}
    citations = {
        (a.container_id, a.file_id): a
        for item in messages
        for part in item.content
        if part.type == "output_text"
        for a in part.annotations
        if a.type == "container_file_citation"
    }
    notices = []
    for citation in citations.values():
        if PurePosixPath(citation.filename).suffix.lower() not in OUTPUT_EXTENSIONS:
            notices.append("対応していない形式のため、生成ファイルを添付できませんでした。")
            continue
        name = _unique_filename(citation.filename, names)
        try:
            content = await _download(client, citation, limit)
        except Exception:
            logger.exception("Failed to retrieve a generated file")
            notices.append(f"「{name}」を取得できませんでした。")
            continue
        if content is None:
            notices.append(f"「{name}」はDiscordの添付サイズ上限を超えています。")
        else:
            files.append(GeneratedFile(name, content))
    if not citations and "sandbox:/" in (result.final_output or ""):
        notices.append("生成ファイルの取得情報がないため、添付できませんでした。")
    return "\n".join(filter(None, [text, *notices])), files
