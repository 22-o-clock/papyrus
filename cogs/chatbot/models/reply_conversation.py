import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from cogs.chatbot.services.model_selection import DEFAULT_MODEL

FILE_INPUT_LIMIT = 50_000_000
DOCUMENT_EXTENSIONS = (
    {".pdf", ".doc", ".docx", ".rtf", ".odt", ".ppt", ".pptx", ".xls", ".xlsx", ".csv", ".tsv"}
    | {".txt", ".text", ".md", ".markdown", ".rst", ".log", ".json", ".jsonl", ".xml", ".yaml", ".yml", ".toml"}
    | {".html", ".htm", ".css", ".js", ".mjs", ".ts", ".jsx", ".tsx", ".py", ".sql", ".sh", ".r"}
    | {".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".go", ".rs", ".rb", ".php", ".swift", ".kt"}
)


@dataclass(frozen=True, slots=True)
class GeneratedFile:
    """今回の返信にだけ添付し、会話履歴には保存しないファイル。"""

    filename: str
    content: bytes


@dataclass
class FileInputBudget:
    """一度のリクエストで読み込むファイルの合計サイズを制限します。"""

    remaining: int = FILE_INPUT_LIMIT


class ConversationAttachment(BaseModel):
    """添付の取得先と、再構成時に残す解析済みテキストを保持します。"""

    attachment_id: int
    filename: str
    url: str
    kind: str
    size: int = 0
    summary: str = ""
    important_text: str = ""

    def input_part(self, budget: FileInputBudget) -> dict[str, str] | None:
        """対応する添付の参照を返します。旧履歴の汎用ファイルも拡張子で判定します。"""
        if self.kind == "image":
            return {"type": "input_image", "image_url": self.url}
        if self.kind != "pdf" and PurePosixPath(self.filename).suffix.lower() not in DOCUMENT_EXTENSIONS:
            return None
        if self.size >= FILE_INPUT_LIMIT or self.size > budget.remaining:
            return {"type": "input_text", "text": f"添付ID {self.attachment_id} はファイル容量の上限で省略しました。"}
        budget.remaining -= self.size
        return {"type": "input_file", "file_url": self.url}


class ConversationMessage(BaseModel):
    """会話に取り込んだ時点の投稿と返信先、添付情報を保持します。"""

    message_id: int
    channel_id: int
    author_id: int
    author_name: str
    created_at: str
    content: str
    parent_id: int | None = None
    parent_channel_id: int | None = None
    is_assistant: bool = False
    attachments: list[ConversationAttachment] = Field(default_factory=list)
    embeds: list[dict[str, Any]] = Field(default_factory=list)

    def as_input(self, *, include_media: bool, budget: FileInputBudget | None = None) -> dict[str, Any]:
        """投稿をResponses APIの入力へ変換します。

        Args:
            include_media: ユーザー投稿の対応添付も入力に含めるか。
            budget: 同じリクエスト内の添付容量の残り。

        Returns:
            ユーザー投稿は本文、チャンネルIDを除いたメタデータ、添付本体の順の入力。
            Bot投稿は回答本文と、存在する場合は埋め込み情報を持つ入力。

        """
        metadata = self.model_dump(exclude={"content", "channel_id", "attachments"})
        metadata["attachments"] = [a.model_dump(exclude={"url"}) for a in self.attachments]

        parts: list[dict[str, Any]] = [
            {"type": "input_text", "text": self.content},
            {"type": "input_text", "text": json.dumps({"metadata": metadata}, ensure_ascii=False)},
        ]
        if include_media and not self.is_assistant:
            budget = budget or FileInputBudget()
            parts.extend(part for attachment in self.attachments if (part := attachment.input_part(budget)))
        if self.is_assistant:
            content = self.content
            if self.embeds:
                content += "\n" + json.dumps({"embeds": self.embeds}, ensure_ascii=False)
            return {"role": "assistant", "content": content}
        return {"role": "user", "content": parts}


class ReplyConversation(BaseModel):
    """返信経路ごとの継続点、要約、結果を含まないツール呼び出し履歴を保持します。"""

    response_id: str | None = None
    model: str = DEFAULT_MODEL
    messages: list[ConversationMessage] = Field(default_factory=list)
    summary: str = ""
    calls: list[dict[str, Any]] = Field(default_factory=list)
    profile: dict[str, str] | None = None
    missing_history: bool = False
    media_omitted: set[int] = Field(default_factory=set)

    def inputs(
        self, current_id: int, *, compact: bool, pending: list[ConversationMessage] | None = None
    ) -> list[dict[str, Any]]:
        """保存した会話または継続点以降の投稿から入力を組み立てます。

        Args:
            current_id: 添付本体を自動で含める今回の呼び出し元ID。
            compact: 過去の添付本体を省略するか。一度省略した本体は再追加しません。
            pending: 継続IDで送信する未処理投稿。未指定の場合は会話を復元します。

        Returns:
            要約・呼び出し履歴を参考情報として先頭に置いた、時系列順の入力。

        """
        result: list[dict[str, Any]] = []
        if pending is None and (self.summary or self.calls or self.missing_history):
            result.append(
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "reference_only": True,
                            "conversation_summary": self.summary,
                            "past_tool_calls_without_results": self.calls,
                            "missing_history": self.missing_history,
                        },
                        ensure_ascii=False,
                    ),
                }
            )
        # 今回の依頼に添付されたファイルを優先し、送信順は時系列のままにする。
        budget = FileInputBudget()
        messages = self.messages if pending is None else pending
        parts = [
            m.as_input(
                include_media=m.message_id == current_id or (not compact and m.message_id not in self.media_omitted),
                budget=budget,
            )
            for m in reversed(messages)
        ]
        result.extend(reversed(parts))
        return result
