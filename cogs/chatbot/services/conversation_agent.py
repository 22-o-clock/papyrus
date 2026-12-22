import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, cast

import discord
from agents import CodeInterpreterTool, FunctionTool, OpenAIResponsesModel, Tool, WebSearchTool
from agents.tool import ToolOutputFileContent, ToolOutputImage, ToolOutputText
from agents.tool_context import ToolContext
from openai import AsyncOpenAI
from openai.types.responses import Response, ResponseCompletedEvent, ResponseStreamEvent

from cogs.chatbot.models.reply_conversation import ReplyConversation
from cogs.chatbot.observability import log_chatbot_api_call, record_chatbot_api_result
from cogs.chatbot.services.conversation_tools import FUNCTION_TOOLS, ConversationTools
from cogs.chatbot.services.image_generation import ImageGeneration
from core.tools.reply_progress import ReplyProgress

COMPACT_THRESHOLD = 30_000


class ObservedResponsesModel(OpenAIResponsesModel):
    """SDK経由の各API呼び出しを既存の日次利用量集計へ記録します。"""

    def __init__(self, state: ReplyConversation, client: AsyncOpenAI, progress: ReplyProgress) -> None:
        """会話状態とAPIクライアントを設定します。"""
        super().__init__(model=state.model, openai_client=client)
        self.state = state
        self.progress = progress
        self.completed_responses = 0

    async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[ResponseStreamEvent]:  # noqa: ANN401
        """ツールの進捗を反映し、ストリームごとに完了応答の利用量を一度だけ記録します。"""
        log_chatbot_api_call("reply_generation", self.state.model, custom_profile=(self.state.profile or {}).get("name"))
        completed = None
        try:
            events = cast("AsyncGenerator[ResponseStreamEvent]", super().stream_response(*args, **kwargs))
            async with aclosing(events) as stream:
                async for event in stream:
                    self.progress.update(event)
                    if isinstance(event, ResponseCompletedEvent):
                        completed = event.response
                        self._remember_calls(completed)
                    yield event
        finally:
            await record_chatbot_api_result("reply_generation", self.state.model, completed)

    def _remember_calls(self, response: Response) -> None:
        """組み込みツールは検索結果を除いた呼び出し情報だけ保存します。"""
        self.completed_responses += 1
        for item in response.output:
            if item.type.endswith("_call") and item.type != "function_call":
                record = item.model_dump(exclude_none=True)
                self.state.calls.append(
                    {"type": item.type, "id": item.id, "action": record.get("action"), "status": record.get("status")}
                )


def build_agent_tools(
    tools: ConversationTools, state: ReplyConversation, message_id: int, images: ImageGeneration | None = None
) -> list[Tool]:
    """既存の取得処理をSDKのツールへ接続します。

    Args:
        tools: Discordの権限確認と情報取得を行う処理。
        state: 結果本文を含めず呼び出し履歴を追記する会話状態。
        message_id: 呼び出しの起点となった投稿ID。
        images: 今回の回答に添付する画像の生成処理。

    Returns:
        Web検索・コード実行と、既存のスキーマを使う関数ツールの一覧。

    """
    return [
        *([images.tool(state, message_id), images.edit_tool(state, message_id, tools)] if images is not None else []),
        WebSearchTool(),
        CodeInterpreterTool(tool_config={"type": "code_interpreter", "container": {"type": "auto"}}),
        *[_function_tool(definition, tools, state, message_id) for definition in FUNCTION_TOOLS],
    ]


def _function_tool(
    definition: dict[str, Any], tools: ConversationTools, state: ReplyConversation, message_id: int
) -> FunctionTool:
    """取得結果をSDK形式に変換し、成功・失敗を記録する関数ツールを作ります。"""
    name = definition["name"]

    async def invoke(
        _context: ToolContext, arguments: str
    ) -> str | list[ToolOutputImage | ToolOutputFileContent | ToolOutputText]:
        """取得失敗はモデルへ返し、対応する添付はSDKへ直接渡します。"""
        try:
            output = await tools.execute(name, arguments)
            status = "completed"
        except (discord.HTTPException, ValueError, KeyError, TypeError) as exc:
            output = json.dumps({"error": str(exc)}, ensure_ascii=False)
            status = "failed"
        state.calls.append({"name": name, "arguments": arguments, "status": status, "requested_by_message_id": str(message_id)})
        if isinstance(output, str):
            return output
        parts: list[ToolOutputImage | ToolOutputFileContent | ToolOutputText] = []
        for part in output:
            if part["type"] == "input_text":
                parts.append(ToolOutputText(text=part["text"]))
            elif part["type"] == "input_image":
                parts.append(ToolOutputImage(image_url=part["image_url"]))
            else:
                parts.append(ToolOutputFileContent(file_url=part["file_url"]))
        return parts

    return FunctionTool(
        name=name,
        description=definition["description"],
        params_json_schema=definition["parameters"],
        on_invoke_tool=invoke,
    )
