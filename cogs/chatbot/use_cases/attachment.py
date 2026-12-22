import asyncio
from logging import getLogger

from openai import AsyncOpenAI

from cogs.chatbot.repositories.short_term_message import ChatbotShortTermMessageRepository, StoredAttachmentInput
from cogs.chatbot.responses_api import AttachmentInMemory, ShortTermMemory
from cogs.chatbot.services.attachment_analysis import analyze_attachment
from cogs.chatbot.services.model_selection import DEFAULT_MODEL

logger = getLogger(__name__)


class AttachmentUseCases:
    """Chatbotの添付ファイル解析と短期文脈への反映を担当する。"""

    def __init__(
        self,
        message_repository: ChatbotShortTermMessageRepository,
        short_term_memories: dict[int, ShortTermMemory],
        background_tasks: set[asyncio.Task[None]],
    ) -> None:
        self._message_repository = message_repository
        self._short_term_memories = short_term_memories
        self._background_tasks = background_tasks

    def get_kind(self, content_type: str | None) -> str | None:
        """短期文脈の解析対象にする添付種別を返す。"""
        if content_type in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            return "image"
        if content_type == "application/pdf":
            return "pdf"
        return None

    def schedule(self, attachment: StoredAttachmentInput, *, proxy_url: str | None = None) -> None:
        """添付内容の要約を、投稿処理を待たせずに生成する。"""
        self.update_context(
            attachment.message_id,
            AttachmentInMemory(
                attachment_id=attachment.id,
                filename=attachment.filename,
                kind=attachment.kind,
                analysis_status="pending",
            ),
        )
        task = asyncio.create_task(self._analyze(attachment, proxy_url))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _analyze(self, attachment: StoredAttachmentInput, proxy_url: str | None) -> None:
        """画像またはPDFを解析し、短い説明と重要テキストを保存する。"""
        try:
            result = await analyze_attachment(
                AsyncOpenAI(), DEFAULT_MODEL, "attachment_analysis", attachment.kind, attachment.url, proxy_url=proxy_url
            )
            if result is None:
                logger.warning("Failed to parse chatbot attachment analysis (attachment_id=%s)", attachment.id)
        except Exception:
            logger.exception("Failed to analyze chatbot attachment (attachment_id=%s)", attachment.id)
            result = None
        status = "completed" if result is not None else "failed"
        summary = result.summary if result is not None else None
        important_text = result.important_text if result is not None else None
        await self._message_repository.save_attachment_analysis(
            attachment.id, summary=summary, important_text=important_text, status=status
        )
        self.update_context(
            attachment.message_id,
            AttachmentInMemory(
                attachment_id=attachment.id,
                filename=attachment.filename,
                kind=attachment.kind,
                analysis_status=status,
                summary=summary,
                important_text=important_text,
            ),
        )

    def update_context(self, message_id: int, attachment: AttachmentInMemory) -> None:
        """解析結果を稼働中の全短期記憶へ反映する。"""
        for memory in self._short_term_memories.values():
            memory.set_attachment_analysis(message_id, attachment)
