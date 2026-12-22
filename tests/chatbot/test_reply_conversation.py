import asyncio
import base64
import datetime
import json
import unittest
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import discord
import httpx2
from agents import FunctionTool
from openai import AsyncOpenAI, BadRequestError, NotFoundError
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFunctionToolCall,
    ResponseFunctionWebSearch,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_output_text import AnnotationContainerFileCitation, AnnotationURLCitation

from cogs.chatbot.models.reply_conversation import ConversationAttachment, ConversationMessage, ReplyConversation
from cogs.chatbot.services.attachment_analysis import analyze_attachment
from cogs.chatbot.services.conversation_agent import build_agent_tools
from cogs.chatbot.services.conversation_tools import ConversationTools
from cogs.chatbot.services.web_image_download import DownloadedImage
from cogs.chatbot.services.web_images import WebImages
from cogs.chatbot.use_cases.reply_conversation import ReplyConversationUseCases


def ensure(condition: object) -> None:
    if not condition:
        raise AssertionError


def answer() -> Response:
    """実際のSDKが処理できる回答オブジェクトを作ります。"""
    return Response.model_construct(
        id="resp_new",
        usage=None,
        output=[
            ResponseOutputMessage(
                id="msg_answer",
                type="message",
                role="assistant",
                status="completed",
                content=[ResponseOutputText(type="output_text", text="answer", annotations=[])],
            )
        ],
    )


def message(number: int, parent: int | None = None, *, assistant: bool = False) -> ConversationMessage:
    return ConversationMessage(
        message_id=number,
        channel_id=10,
        author_id=20 if assistant else 30,
        author_name="bot" if assistant else "person",
        created_at="2026-09-05T00:00:00Z",
        content=f"message {number}",
        parent_id=parent,
        is_assistant=assistant,
    )


def citation(file_id: str, filename: str) -> AnnotationContainerFileCitation:
    """コード実行結果に付与されるファイル参照を作ります。"""
    return AnnotationContainerFileCitation(
        type="container_file_citation", container_id="cntr_test", file_id=file_id, filename=filename, start_index=0, end_index=1
    )


class ResponsesMock(AsyncMock):
    """SDKのストリーム要求には完了イベント、通常要求には従来どおり応答を返します。"""

    async def _execute_mock_call(self, *args: object, **kwargs: object) -> object:
        response = await super()._execute_mock_call(*args, **kwargs)
        if not kwargs.get("stream"):
            return response

        async def events() -> AsyncIterator[ResponseCompletedEvent]:
            yield ResponseCompletedEvent(type="response.completed", response=response, sequence_number=0)

        return events()


class MemoryRepository:
    def __init__(self) -> None:
        self.messages: dict[int, ConversationMessage] = {}
        self.turns: dict[int, ReplyConversation] = {}

    async def get_message(self, number: int) -> ConversationMessage | None:
        value = self.messages.get(number)
        return value.model_copy(deep=True) if value else None

    async def save_message(self, value: ConversationMessage) -> ConversationMessage:
        self.messages.setdefault(value.message_id, value.model_copy(deep=True))
        return self.messages[value.message_id].model_copy(deep=True)

    async def get_turn(self, number: int) -> ReplyConversation | None:
        value = self.turns.get(number)
        return value.model_copy(deep=True) if value else None

    async def save_turn(self, number: int, value: ReplyConversation) -> None:
        self.turns[number] = value.model_copy(deep=True)


class ReplyConversationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.repository = MemoryRepository()
        self.responses = SimpleNamespace(
            create=ResponsesMock(),
            input_tokens=SimpleNamespace(count=AsyncMock(return_value=SimpleNamespace(input_tokens=100))),
        )
        self.client = SimpleNamespace(responses=self.responses)
        self.engine = ReplyConversationUseCases(cast("Any", self.client), cast("Any", self.repository))  # type: ignore[arg-type]
        self.typing = AsyncMock()
        self.incoming = SimpleNamespace(id=3, channel=SimpleNamespace(id=10, name="general", typing=self.typing))
        self.tools: Any = SimpleNamespace(
            snapshot=AsyncMock(),
            channel=AsyncMock(),
            bot_name="Papyrus",
            messages=SimpleNamespace(get_attachments=AsyncMock(return_value=[])),
            execute=AsyncMock(return_value="PRIVATE TOOL RESULT"),
        )

    async def test_member_list_attaches_aliases_only_to_current_members(self) -> None:
        """有効な別名を本人に結び付け、未登録者は空配列、サーバー外の人物は除外します。"""
        members = [
            SimpleNamespace(id=30, name="taro", display_name="太郎", bot=False),
            SimpleNamespace(id=40, name="hanako", display_name="花子", bot=False),
        ]
        member_iterator = AsyncMock()
        member_iterator.__aiter__.return_value = members
        guild = SimpleNamespace(me=None, fetch_members=Mock(return_value=member_iterator))
        aliases = SimpleNamespace(get_active_aliases=AsyncMock(return_value={"たろ": 30, "たー": 30, "別の人": 99}))
        tools = ConversationTools(
            cast("Any", guild), cast("Any", None), cast("Any", None), Mock(user=SimpleNamespace(id=20)), cast("Any", aliases)
        )
        result = json.loads(str(await tools.execute("list_members", "{}")))
        ensure(
            result
            == [
                {"user_id": "30", "name": "taro", "display_name": "太郎", "bot": False, "aliases": ["たろ", "たー"]},
                {"user_id": "40", "name": "hanako", "display_name": "花子", "bot": False, "aliases": []},
            ]
        )
        aliases.get_active_aliases.assert_awaited_once()
        guild.fetch_members.assert_called_once_with(limit=None)

    async def test_channel_list_nests_categories_channels_and_threads(self) -> None:
        """所属なし・空カテゴリ・アーカイブ・非表示チャンネルを含む階層を検証します。"""
        category = Mock(spec=discord.CategoryChannel, id=1, position=0)
        category.name = "交流"
        empty_category = Mock(spec=discord.CategoryChannel, id=2, position=1)
        empty_category.name = "空カテゴリ"
        channel = Mock(spec=discord.TextChannel, id=10, category_id=1, position=0, type=discord.ChannelType.text)
        channel.name = "雑談"
        uncategorized = Mock(spec=discord.VoiceChannel, id=20, category_id=None, position=1, type=discord.ChannelType.voice)
        uncategorized.name = "通話"
        hidden = Mock(spec=discord.TextChannel, id=30)
        hidden.permissions_for.return_value.view_channel = False
        active = SimpleNamespace(
            id=100, name="進行中", parent_id=10, archived=False, permissions_for=lambda _: SimpleNamespace(view_channel=True)
        )
        archived = SimpleNamespace(id=101, name="終了", parent_id=10, archived=True)
        iterator = AsyncMock()
        iterator.__aiter__.return_value = [archived]
        channel.archived_threads.return_value = iterator
        guild = SimpleNamespace(
            me=SimpleNamespace(display_name="Bot"),
            fetch_channels=AsyncMock(return_value=[channel, category, empty_category, uncategorized, hidden]),
            active_threads=AsyncMock(return_value=[active]),
        )
        tools = ConversationTools(
            cast("Any", guild), cast("Any", None), cast("Any", None), Mock(user=SimpleNamespace(id=99)), cast("Any", None)
        )
        result = json.loads(str(await tools.execute("list_channels", "{}")))
        ensure(
            result
            == {
                "categories": [
                    {
                        "category_id": "1",
                        "name": "交流",
                        "channels": [
                            {
                                "channel_id": "10",
                                "name": "雑談",
                                "type": "text",
                                "threads": [
                                    {"channel_id": "100", "name": "進行中", "archived": False},
                                    {"channel_id": "101", "name": "終了", "archived": True},
                                ],
                            },
                        ],
                    },
                    {"category_id": "2", "name": "空カテゴリ", "channels": []},
                    {
                        "category_id": None,
                        "name": None,
                        "channels": [
                            {"channel_id": "20", "name": "通話", "type": "voice", "threads": []},
                        ],
                    },
                ],
                "incomplete_archive_channels": [],
            }
        )

    async def test_typing_sent_once_before_generation(self) -> None:
        """回答の準備を始める前に入力中表示を一度だけ送ります。"""
        events = []
        self.typing.side_effect = lambda: events.append("typing")
        self.repository.messages[3] = message(3)
        self.tools.snapshot.return_value = message(4, 3, assistant=True)

        async def generate(**_: object) -> Response:
            events.append("generate")
            return answer()

        async def send(*_: object, **_kwargs: object) -> list[SimpleNamespace]:
            events.append("send")
            return [SimpleNamespace(id=4)]

        self.responses.create.side_effect = generate
        with patch("cogs.chatbot.use_cases.reply_conversation.reply_with_split_response", new=send):
            await self.engine.respond(self.incoming, self.tools, None)
        ensure(events == ["typing", "generate", "send"])
        ensure(self.repository.turns[4].response_id == "resp_new")

    def test_user_input_separates_body_metadata_and_media(self) -> None:
        """本文を先頭に置き、メタデータから本文とチャンネルIDを除外することを確認します。"""
        incoming = message(3, 2)
        incoming.attachments = [
            ConversationAttachment(attachment_id=5, filename="photo.png", url="https://example.com/photo.png", kind="image")
        ]
        parts = incoming.as_input(include_media=True)["content"]
        ensure(parts[0] == {"type": "input_text", "text": "message 3"})
        metadata = json.loads(parts[1]["text"])["metadata"]
        ensure("content" not in metadata)
        ensure("channel_id" not in metadata)
        ensure(metadata["author_id"] == incoming.author_id)
        ensure(metadata["parent_id"] == incoming.parent_id)
        ensure(metadata["attachments"][0]["attachment_id"] == incoming.attachments[0].attachment_id)
        ensure("url" not in metadata["attachments"][0])
        ensure(parts[2] == {"type": "input_image", "image_url": "https://example.com/photo.png"})
        ensure(incoming.as_input(include_media=False)["content"] == parts[:2])

    def test_document_inputs_and_metadata_only_attachments(self) -> None:
        """文書とソースを拡張子で判定し、非対応のバイナリや圧縮ファイルは送信しません。"""
        incoming = message(3)
        for suffix in ("txt", "MD", "csv", "tsv", "XLSX", "docx", "pptx", "json", "py", "zip", "exe"):
            with self.subTest(suffix=suffix):
                incoming.attachments = [
                    ConversationAttachment(
                        attachment_id=1, filename=f"data.{suffix}", url="https://example.com/data", kind="file"
                    )
                ]
                content = incoming.as_input(include_media=True)["content"]
                expected = [] if suffix in {"zip", "exe"} else [{"type": "input_file", "file_url": "https://example.com/data"}]
                ensure(content[2:] == expected)
                ensure(incoming.as_input(include_media=False)["content"] == content[:2])

    def test_document_limits_prioritize_current_request_and_apply_to_continuations(self) -> None:
        """容量超過のファイルは省略し、今回の投稿と以前の投稿の順序を維持します。"""
        previous, current = message(2), message(3, 2)
        previous.attachments = [
            ConversationAttachment(attachment_id=5, filename="a.pdf", kind="pdf", url="old", size=30_000_000)
        ]
        current.attachments = [
            ConversationAttachment(attachment_id=6, filename="b.csv", kind="file", url="large", size=50_000_000),
            ConversationAttachment(attachment_id=7, filename="c.csv", kind="file", url="new", size=20_000_001),
        ]
        state = ReplyConversation(messages=[previous, current])
        for pending in (None, [previous, current]):
            parts = state.inputs(3, compact=False, pending=pending)
            ensure("上限" in parts[0]["content"][2]["text"])
            ensure("上限" in parts[1]["content"][2]["text"])
            ensure(parts[1]["content"][3] == {"type": "input_file", "file_url": "new"})

    async def test_attachment_tool_reads_current_document_after_channel_check(self) -> None:
        """指定投稿の取得時に現在の添付URLを使い、容量超過時にはURLを返しません。"""
        attachment = SimpleNamespace(id=5, content_type="application/octet-stream", filename="資料.xlsx", url="fresh", size=900)
        channel = SimpleNamespace(id=10, fetch_message=AsyncMock())
        channel.fetch_message.return_value = SimpleNamespace(
            id=1,
            channel=channel,
            content="資料",
            author=SimpleNamespace(id=12, display_name="user"),
            created_at=datetime.datetime.now(datetime.UTC),
            attachments=[attachment],
            embeds=[],
            reference=None,
        )
        tools = ConversationTools(Mock(), self.tools.messages, Mock(), Mock(user=SimpleNamespace(id=20)), Mock())
        arguments = '{"channel_id":"10","message_id":"1","attachment_id":"5"}'
        with patch.object(tools, "channel", new=AsyncMock(return_value=channel)) as lookup:
            ensure(await tools.execute("get_attachment", arguments) == [{"type": "input_file", "file_url": "fresh"}])
            lookup.assert_awaited_once_with(10)
            channel.fetch_message.assert_awaited_once_with(1)
            attachment.size = 50_000_000
            result = str(await tools.execute("get_attachment", arguments))
            ensure("上限" in result and "fresh" not in result)

    async def test_typing_not_repeated_when_generation_fails(self) -> None:
        """生成に失敗しても入力中表示を繰り返しません。"""
        self.repository.messages[3] = message(3)
        self.responses.create.side_effect = ValueError("generation failed")
        try:
            await self.engine.respond(self.incoming, self.tools, None)
        except ValueError:
            pass
        else:
            self.fail("Generation should fail")
        self.typing.assert_awaited_once()

    async def test_follows_only_ancestors_and_preserves_original_text(self) -> None:
        self.repository.messages = {1: message(1), 2: message(2, 1), 3: message(3, 1)}
        self.tools.snapshot.return_value = message(4, 2)
        state, pending = await self.engine.load(SimpleNamespace(id=4), self.tools)  # type: ignore[arg-type]
        ensure([m.message_id for m in state.messages] == [1, 2, 4])
        ensure([m.message_id for m in pending] == [1, 2, 4])
        self.tools.snapshot.return_value.content = "edited"
        state, _ = await self.engine.load(SimpleNamespace(id=4), self.tools)  # type: ignore[arg-type]
        ensure(state.messages[-1].content == "message 4")

    async def test_resume_after_restart_and_sibling_branches_are_independent(self) -> None:
        self.repository.messages[2] = message(2, 1, assistant=True)
        self.repository.turns[2] = ReplyConversation(
            response_id="resp_old",
            messages=[message(1), message(2, 1, assistant=True)],
            profile={"name": "test", "model": "gpt-5.6-terra", "instructions": "test"},
        )
        self.tools.snapshot.return_value = message(3, 2)
        state, pending = await self.engine.load(SimpleNamespace(id=3), self.tools)  # type: ignore[arg-type]
        ensure(state.response_id == "resp_old")
        ensure(len(pending) == 1)
        ensure((state.profile or {})["name"] == "test")  # type: ignore[index]
        self.tools.snapshot.return_value = message(4, 2)
        sibling, _ = await self.engine.load(SimpleNamespace(id=4), self.tools)  # type: ignore[arg-type]
        ensure([m.message_id for m in sibling.messages] == [1, 2, 4])

    async def test_missing_parent_keeps_available_history(self) -> None:
        self.tools.snapshot.return_value = message(2, 1)
        self.tools.channel.side_effect = ValueError("missing")
        state, _ = await self.engine.load(SimpleNamespace(id=2), self.tools)  # type: ignore[arg-type]
        ensure(state.missing_history)
        ensure(len(state.messages) == 1)

    async def test_rebuild_keeps_current_media_and_does_not_summarize_if_it_fits(self) -> None:
        old, current = message(1), message(2, 1)
        for value in [old, current]:
            value.attachments = [
                ConversationAttachment(
                    attachment_id=value.message_id,
                    filename="image.png",
                    kind="image",
                    url=f"https://example.com/{value.message_id}",
                    summary="添付の要約",
                )
            ]
        state = ReplyConversation(response_id="resp_old", messages=[old, current], calls=[{"name": "get_memory"}])
        inputs = await self.engine.rebuild(state, 2, self.tools)
        serialized = json.dumps(inputs, ensure_ascii=False)
        ensure("https://example.com/1" not in serialized)
        ensure("https://example.com/2" in serialized)
        ensure("添付の要約" in serialized)
        ensure("get_memory" in serialized)
        ensure(state.response_id is None)
        self.responses.create.assert_not_awaited()

    async def test_embed_image_data_stays_out_of_saved_conversation(self) -> None:
        """モデルの入力だけに画像本体を入れ、会話にはプロキシURLを残します。"""
        current = message(3)
        proxy = "https://images-ext-1.discordapp.net/external/test"
        current.attachments = [ConversationAttachment(attachment_id=-1, filename="embed", kind="image", url=proxy)]
        self.repository.messages[3] = current
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        self.responses.create.return_value = answer()
        data = "data:image/jpeg;base64,dGVzdA=="
        with patch("cogs.chatbot.use_cases.reply_conversation.discord_image_input", new=AsyncMock(return_value=data)) as fetch:
            await self.engine.respond(self.incoming, self.tools, None)
        fetch.assert_awaited_once_with(proxy)
        ensure(data in json.dumps(self.responses.create.call_args.kwargs["input"]))
        saved = self.repository.turns[4].model_dump_json()
        ensure(proxy in saved and data not in saved)

    async def test_rebuild_describes_embed_using_proxy_and_separate_text_limits(self) -> None:
        """会話の復元でも元画像に対応するプロキシを使い、要約と重要テキストを分けます。"""
        old = message(1)
        old.attachments = [ConversationAttachment(attachment_id=-1, filename="embed", kind="image", url="original")]
        old.embeds = [
            {"image": {"url": "original", "attachment_id": "-1"}},
            {"thumbnail": {"url": "original", "proxy_url": "proxy", "attachment_id": "-1"}},
            {"image": {"url": "original", "attachment_id": "-1"}},
        ]
        state = ReplyConversation(messages=[old, message(2, 1)])
        self.responses.parse = AsyncMock(
            return_value=SimpleNamespace(output_parsed=SimpleNamespace(summary="a" * 320, important_text="b" * 520))
        )
        await self.engine.rebuild(state, 2, self.tools)
        parts = self.responses.parse.await_args_list[0].kwargs["input"][0]["content"]
        ensure(parts[1]["image_url"] == "proxy")
        ensure("300文字" in parts[0]["text"] and "500文字" in parts[0]["text"])
        ensure(old.attachments[0].summary == "a" * 300)
        ensure(old.attachments[0].important_text == "b" * 500)

    async def test_proxy_download_failure_falls_back_once(self) -> None:
        """プロキシから取得できなかった場合だけ元URLを試します。"""
        http_response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"))
        failure = BadRequestError("Error while downloading file", response=http_response, body=None)
        success = SimpleNamespace(output_parsed=SimpleNamespace(summary="画像", important_text=""))
        self.responses.parse = AsyncMock(side_effect=[failure, success])
        result = await analyze_attachment(
            self.engine.client, "model", "attachment_analysis", "image", "original", proxy_url="proxy"
        )
        ensure(result is not None and result.summary == "画像")
        ensure(
            [call.kwargs["input"][0]["content"][1]["image_url"] for call in self.responses.parse.await_args_list]
            == ["proxy", "original"]
        )

    async def test_proxy_does_not_retry_other_bad_requests(self) -> None:
        """取得とは関係のないAPIエラーで重複したリクエストを送りません。"""
        error = BadRequestError(
            "Invalid schema",
            response=httpx2.Response(400, request=httpx2.Request("POST", "https://api.openai.com/v1/responses")),
            body=None,
        )
        self.responses.parse = AsyncMock(side_effect=error)
        try:
            await analyze_attachment(self.engine.client, "model", "attachment_analysis", "image", "original", proxy_url="proxy")
        except BadRequestError:
            self.responses.parse.assert_awaited_once()
        else:
            self.fail("無関係なAPIエラーを無視しました")

    async def test_rebuild_retains_text_without_local_token_counting(self) -> None:
        """復元時は本文を削らず、圧縮をサーバーに任せます。"""
        state = ReplyConversation(messages=[message(1), message(2, 1)])
        inputs = await self.engine.rebuild(state, 2, self.tools)
        ensure([m.message_id for m in state.messages] == [1, 2])
        ensure(inputs == state.inputs(2, compact=True))
        self.responses.input_tokens.count.assert_not_awaited()
        self.responses.create.assert_not_awaited()

    async def test_tool_results_are_returned_but_only_call_records_are_persisted(self) -> None:
        state = ReplyConversation()
        tool = next(
            t for t in build_agent_tools(self.tools, state, 1) if isinstance(t, FunctionTool) and t.name == "get_memory"
        )
        output = await tool.on_invoke_tool(cast("Any", None), '{"kind":"shared","user_id":null}')
        ensure(output == "PRIVATE TOOL RESULT")
        ensure("PRIVATE TOOL RESULT" not in state.model_dump_json())
        ensure(state.calls[0]["name"] == "get_memory")

    async def test_continuation_sends_only_new_message_and_inherits_profile(self) -> None:
        self.repository.messages[2] = message(2, 1, assistant=True)
        self.repository.turns[2] = ReplyConversation(
            response_id="resp_old",
            messages=[message(1), message(2, 1, assistant=True)],
            profile={"name": "test", "model": "gpt-5.6-terra", "instructions": "custom"},
        )
        self.tools.snapshot.side_effect = [message(3, 2), message(4, 3, assistant=True)]
        self.responses.create.return_value = answer()
        with patch(
            "cogs.chatbot.use_cases.reply_conversation.reply_with_split_response",
            new=AsyncMock(return_value=[SimpleNamespace(id=4)]),
        ):
            await self.engine.respond(self.incoming, self.tools, None)  # type: ignore[arg-type]
        params = self.responses.create.call_args.kwargs
        ensure(params["previous_response_id"] == "resp_old")
        ensure(params["model"] == "gpt-6.2-sol")
        ensure(params["context_management"] == [{"type": "compaction", "compact_threshold": 100_000}])
        ensure(params["parallel_tool_calls"] is True)
        self.responses.input_tokens.count.assert_not_awaited()
        ensure(len(params["input"]) == 1)
        ensure("custom" in params["instructions"])
        ensure("#general (id: 10)" in params["instructions"])
        for name in ("get_messages", "list_channels", "get_attachment", "list_members", "get_memory"):
            ensure(f"{name}()" in params["instructions"])
        ensure("{function_name_" not in params["instructions"])
        ensure("{channel_" not in params["instructions"])
        ensure(self.repository.turns[4].response_id == "resp_new")

    async def test_expired_response_is_rebuilt_from_saved_conversation(self) -> None:
        self.repository.messages[2] = message(2, 1, assistant=True)
        self.repository.turns[2] = ReplyConversation(
            response_id="resp_expired",
            messages=[message(1), message(2, 1, assistant=True)],
        )
        error = NotFoundError(
            "Response not found",
            response=httpx2.Response(404, request=httpx2.Request("POST", "https://api.openai.com/v1/responses")),
            body={"param": "previous_response_id"},
        )
        self.responses.create.side_effect = [error, answer()]
        self.tools.snapshot.side_effect = [message(3, 2), message(4, 3, assistant=True)]
        self.responses.create.return_value = answer()
        with patch(
            "cogs.chatbot.use_cases.reply_conversation.reply_with_split_response",
            new=AsyncMock(return_value=[SimpleNamespace(id=4)]),
        ):
            await self.engine.respond(self.incoming, self.tools, None)
        params = self.responses.create.call_args.kwargs
        ensure(params["model"] == "gpt-6.2-sol")
        ensure(params["reasoning"].effort == "medium")
        ensure(not isinstance(params.get("previous_response_id"), str))
        expected_message_count = 3
        ensure(len(params["input"]) == expected_message_count)

    async def test_removed_media_is_not_reintroduced_by_later_reconstruction(self) -> None:
        old = message(1)
        old.attachments = [
            ConversationAttachment(
                attachment_id=1, filename="old.pdf", kind="pdf", url="https://example.com/old.pdf", summary="要約"
            )
        ]
        state = ReplyConversation(messages=[old, message(2, 1)])
        await self.engine.rebuild(state, 2, self.tools)
        ensure("https://example.com/old.pdf" not in json.dumps(state.inputs(3, compact=False)))

    async def test_tool_failure_returns_error_without_losing_call_record(self) -> None:
        self.tools.execute.side_effect = ValueError("not found")
        state = ReplyConversation()
        tool = next(
            t for t in build_agent_tools(self.tools, state, 1) if isinstance(t, FunctionTool) and t.name == "get_attachment"
        )
        output = await tool.on_invoke_tool(cast("Any", None), "{}")
        ensure(json.loads(output)["error"] == "not found")
        ensure(state.calls[0]["status"] == "failed")

    async def test_sdk_delivers_only_cited_files_and_keeps_failures_local(self) -> None:
        """SDKのファイル取得、重複排除、容量超過、取得失敗、履歴保存をまとめて確認します。"""
        requested = []

        def download(request: httpx2.Request) -> httpx2.Response:
            requested.append(request.url.path)
            if "/lost/" in request.url.path:
                return httpx2.Response(404, json={"error": {"message": "expired"}})
            return httpx2.Response(200, content=b"X" * 30 if "/big/" in request.url.path else b"PRIVATE FILE")

        self.repository.messages[3] = message(3)
        self.incoming.guild = SimpleNamespace(filesize_limit=20)
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        result = answer()
        part = cast("Any", result.output[0]).content[0]
        part.text = "資料 [表](sandbox:/mnt/data/data.xlsx) [参考](https://example.com)\n受付は金曜。開催は日曜。"
        part.annotations = [
            citation("first", "../data.xlsx"),
            citation("first", "../data.xlsx"),
            citation("big", "big.pdf"),
            citation("lost", "lost.csv"),
            citation("bad", "bad.exe"),
            citation("second", "data.xlsx"),
            AnnotationURLCitation(
                type="url_citation",
                start_index=part.text.index("受付"),
                end_index=part.text.index("開催"),
                title="募集要項",
                url="https://example.com/entry",
            ),
        ]
        self.responses.create.return_value = result
        async with AsyncOpenAI(
            api_key="test", max_retries=0, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(download))
        ) as client:
            self.client.containers = client.containers
            with self.assertLogs("cogs.chatbot.services.generated_files", level="ERROR"):
                await self.engine.respond(self.incoming, self.tools, None)
        ensure(requested == [f"/v1/containers/cntr_test/files/{key}/content" for key in ("first", "big", "lost", "second")])
        sent = self.incoming.reply.await_args
        if sent is None:
            self.fail("添付付き返信が送られていません")
        text = sent.args[0]
        ensure("sandbox:" not in text and "[参考](https://example.com)" in text)
        ensure("受付は金曜。 [募集要項](https://example.com/entry)開催は日曜。" in text)
        ensure("上限" in text and "取得できません" in text and "対応していない" in text)
        ensure([f.filename for f in sent.kwargs["files"]] == ["data.xlsx", "data-2.xlsx"])
        ensure("PRIVATE FILE" not in self.repository.turns[4].model_dump_json())

    async def test_sdk_searches_existing_images_and_reports_usage(self) -> None:
        """画像検索結果の掲載元、表示件数、利用量、次の返信の継続点を検証します。"""
        self.repository.messages[3] = message(3)
        call = ResponseFunctionToolCall(
            id="fc_search",
            type="function_call",
            call_id="call_search",
            name="search_web_images",
            arguments='{"query":"東京タワー","candidate_count":8}',
        )
        photo = {
            "type": "image_result",
            "image_url": "https://example.org/a.jpg",
            "source_website_url": "https://example.org/page",
            "caption": "東京タワー",
        }
        search = ResponseFunctionWebSearch.model_validate(
            {
                "id": "ws_test",
                "type": "web_search_call",
                "status": "completed",
                "action": {"type": "search", "query": "東京タワー"},
                "results": [
                    {**photo, "source_website_url": None},
                    {**photo, "source_website_url": "javascript:alert(0)"},
                    {**photo, "image_url": "file:///local.png"},
                    photo,
                    photo,
                    {**photo, "image_url": None, "thumbnail_url": "https://example.org/b.jpg"},
                    {
                        **photo,
                        "image_url": "https://example.org/c.jpg",
                        "source_website_url": "https://example.org/blocked",
                        "caption": "UNAVAILABLE",
                    },
                    {**photo, "image_url": "https://example.org/copy.jpg"},
                    {**photo, "image_url": "https://example.org/d.jpg", "source_website_url": "https://example.org/alternate"},
                    {
                        **photo,
                        "image_url": "https://example.org/extra.jpg",
                        "source_website_url": "https://example.org/unselected",
                    },
                ],
            }
        )
        self.responses.create.side_effect = [
            Response.model_construct(id="resp_call", usage=None, output=[call]),
            Response.model_construct(id="resp_search", usage=None, output=[search]),
            Response.model_construct(
                id="resp_choice",
                usage=None,
                output=[
                    ResponseFunctionToolCall(
                        id="fc_choice",
                        type="function_call",
                        call_id="call_choice",
                        name="select_web_images",
                        arguments='{"candidate_ids":[3,2,1]}',
                    )
                ],
            ),
            answer(),
        ]
        names = ["web-photo-1.jpg", "web-photo-2.jpg", "web-photo-3.jpg"]
        uploaded = [SimpleNamespace(filename=name) for name in names]
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4, attachments=uploaded))
        self.tools.snapshot.return_value = message(4, 3, assistant=True)

        async def fetch(urls: tuple[str, ...], _limit: int) -> DownloadedImage | None:
            if urls[0].endswith("c.jpg"):
                return None
            data = urls[0].replace("copy.jpg", "a.jpg").encode()
            return DownloadedImage(data, "jpg", urls[0], "data:image/jpeg;base64," + base64.b64encode(data).decode())

        with (
            patch("cogs.chatbot.observability._record_increment", new=AsyncMock()) as usage,
            patch("cogs.chatbot.services.web_images.fetch_image", side_effect=fetch) as download,
        ):
            await self.engine.respond(self.incoming, self.tools, None)
        self.incoming.reply.assert_awaited_once()
        call_args = self.incoming.reply.await_args_list[0]
        ensure([f.filename for f in call_args.kwargs["files"]] == names)
        ensure(call_args.kwargs["suppress_embeds"] and "embeds" not in call_args.kwargs)
        ensure("画像取得不可" not in call_args.args[0] and "サムネイル" in call_args.args[0])
        ensure("blocked" not in call_args.args[0] and "alternate" in call_args.args[0])
        ensure(photo["source_website_url"] in call_args.args[0])
        tool_output = str(self.responses.create.await_args_list[2].kwargs["input"])
        ensure("blocked" not in tool_output and "UNAVAILABLE" not in tool_output and "alternate" in tool_output)
        ensure("unselected" in tool_output and "unselected" not in call_args.args[0])
        ensure(call_args.args[0].index("alternate") < call_args.args[0].index("サムネイル"))
        ensure(
            [f.fp.getvalue() for f in call_args.kwargs["files"]]
            == [f"https://example.org/{name}.jpg".encode() for name in ("d", "b", "a")]
        )
        inputs = self.responses.create.await_args_list[2].kwargs["input"][0]["output"]
        for number, image_name in enumerate(("a", "b", "d", "extra"), 1):
            ensure(json.loads(inputs[2 * number - 1]["text"])["candidate_id"] == number)
            ensure(inputs[2 * number]["type"] == "input_image")
            ensure(
                base64.b64decode(inputs[2 * number]["image_url"].split(",")[1])
                == f"https://example.org/{image_name}.jpg".encode()
            )
        ensure("ready_to_attach" in str(self.responses.create.await_args_list[3].kwargs["input"]))
        search_request = self.responses.create.await_args_list[1].kwargs
        ensure(search_request["input"] == "東京タワー" and search_request["store"] is False)
        ensure(search_request["include"] == ["web_search_call.results"])
        ensure(search_request["tools"][0]["image_settings"]["max_results"] == json.loads(call.arguments)["candidate_count"])
        ensure(
            [args.args[0][0] for args in download.await_args_list]
            == [f"https://example.org/{photo}.jpg" for photo in ("a", "b", "c", "copy", "d", "extra")]
        )
        increments = [item.args[0] for item in usage.await_args_list]
        ensure(
            [item.operation for item in increments]
            == ["reply_generation", "web_image_search", "reply_generation", "reply_generation"]
        )
        ensure([item.web_search_calls for item in increments] == [0, 1, 0, 0])
        turn = self.repository.turns[4]
        ensure(turn.response_id == "resp_new")
        ensure(
            turn.calls
            == [
                {"name": name, "status": "completed", "requested_by_message_id": "3"}
                for name in ("search_web_images", "select_web_images")
            ]
        )
        ensure("base64" not in turn.model_dump_json() and "unselected" not in turn.model_dump_json())

    def _single_photo_response(self) -> Response:
        """候補が1枚だけの画像検索を模擬します。"""
        search = ResponseFunctionWebSearch.model_validate(
            {
                "id": "ws_empty",
                "type": "web_search_call",
                "status": "completed",
                "action": {"type": "search", "query": "塔"},
                "results": [
                    {
                        "type": "image_result",
                        "image_url": "https://example.org/x.jpg",
                        "source_website_url": "https://example.org/blocked",
                        "caption": "BLOCKED",
                    }
                ],
            }
        )
        return Response.model_construct(id="resp_empty", usage=None, output=[search])

    async def test_no_usable_photo_does_not_expose_failed_sources(self) -> None:
        """取得に全て失敗したとき、回答生成用の結果と返信のどちらにも掲載元を残しません。"""
        self.responses.create.return_value = self._single_photo_response()
        photos = WebImages(cast("Any", self.client), 1024)
        tool = photos.tool(ReplyConversation(), 3)
        with patch("cogs.chatbot.services.web_images.fetch_image", return_value=None):
            output = await tool.on_invoke_tool(cast("Any", None), '{"query":"塔","candidate_count":1}')
        ensure(json.loads(output)["image_results"] == [] and "blocked" not in output)
        ensure(not photos.files and not photos.links)

    async def test_selection_rejects_unknown_ids_and_allows_no_match(self) -> None:
        """実際に表示した候補だけ選択でき、該当なしなら添付も掲載元も残りません。"""
        state = ReplyConversation()
        photos = WebImages(cast("Any", self.client), 1024)
        choose = photos.selection_tool(state, 3)
        self.responses.create.return_value = self._single_photo_response()
        image = DownloadedImage(b"photo", "png", "https://example.org/x.jpg", "data:image/jpeg;base64,AA==")
        with patch("cogs.chatbot.services.web_images.fetch_image", return_value=image):
            await photos.tool(state, 3).on_invoke_tool(cast("Any", None), '{"query":"塔","candidate_count":2}')
        ensure(photos.pending and not photos.files and not photos.links)
        for ids in ([2], [1, 1]):
            await choose.on_invoke_tool(cast("Any", None), json.dumps({"candidate_ids": ids}))
            ensure(photos.pending and not photos.files and not photos.links)
        result = await choose.on_invoke_tool(cast("Any", None), '{"candidate_ids":[]}')
        ensure(json.loads(result) == {"ready_to_attach": []})
        await choose.on_invoke_tool(cast("Any", None), '{"candidate_ids":[1]}')
        ensure(not photos.pending and not photos.files and not photos.links)

    async def test_no_unreviewed_photo_when_model_skips_selection(self) -> None:
        """選択関数を呼ばず最終回答した場合、未確定の添付や回答を会話に残しません。"""
        self.repository.messages[3] = message(3)
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        call = ResponseFunctionToolCall(
            id="fc_search",
            type="function_call",
            call_id="call_search",
            name="search_web_images",
            arguments='{"query":"塔","candidate_count":1}',
        )
        self.responses.create.side_effect = [
            Response.model_construct(id="resp_call", usage=None, output=[call]),
            self._single_photo_response(),
            answer(),
        ]
        image = DownloadedImage(b"photo", "jpg", "https://example.org/x.jpg", "data:image/jpeg;base64,AA==")
        with patch("cogs.chatbot.services.web_images.fetch_image", return_value=image):
            await self.engine.respond(self.incoming, self.tools, None)
        sent = self.incoming.reply.await_args_list[0]
        ensure(not sent.kwargs["files"] and sent.args[0] == "依頼に合う写真を選べませんでした。")
        ensure(self.repository.turns[4].response_id is None)

    async def test_sdk_generates_and_delivers_image_with_conversation_state(self) -> None:
        """実際のRunnerから画像生成を呼び、画像返信を継続点として保存します。"""
        self.repository.messages[3] = message(3)
        self.client.images = SimpleNamespace(
            generate=AsyncMock(
                return_value=SimpleNamespace(
                    data=[SimpleNamespace(b64_json="iVBORw0KGgp0ZXN0")],
                    usage=None,
                )
            )
        )
        call = ResponseFunctionToolCall(
            id="fc_image",
            type="function_call",
            call_id="call_image",
            name="generate_image",
            arguments='{"prompt":"猫を描いて"}',
        )
        self.responses.create.side_effect = [
            Response.model_construct(id="resp_image", usage=None, output=[call]),
            answer(),
        ]
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        sent, _ = await self.engine.respond(self.incoming, self.tools, None)
        ensure([m.id for m in sent] == [4])
        ensure(self.repository.turns[4].response_id == "resp_new")
        self.incoming.reply.assert_awaited_once()
        sent_call = self.incoming.reply.await_args
        if sent_call is None:
            self.fail("返信が送信されていません")
        ensure(sent_call.args == ("answer",))
        ensure(sent_call.kwargs["files"][0].filename == "generated-1.png")
        ensure("iVBOR" not in self.repository.turns[4].model_dump_json())
        ensure(self.client.images.generate.await_args.kwargs["model"] == "gpt-image-2.6-flare")

    async def test_sdk_edits_reply_attachment_and_delivers_result(self) -> None:
        """返信先の画像編集をRunnerから呼び、本文と結果を一緒に送信します。"""
        self.repository.messages[3] = message(3, 2)
        self.repository.messages[2] = message(2, assistant=True)
        self.tools.channel.return_value.fetch_message = AsyncMock(
            return_value=SimpleNamespace(
                attachments=[
                    SimpleNamespace(
                        id=5,
                        filename="source.png",
                        content_type="image/png",
                        size=9,
                        read=AsyncMock(return_value=b"source image"),
                    )
                ]
            )
        )
        self.client.images = SimpleNamespace(
            edit=AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="iVBORw0KGgp0ZXN0")], usage=None))
        )
        call = ResponseFunctionToolCall(
            id="fc_edit",
            type="function_call",
            call_id="call_edit",
            name="edit_image",
            arguments=json.dumps(
                {"prompt": "背景を青く", "images": [{"channel_id": "10", "message_id": "2", "attachment_id": "5"}]}
            ),
        )
        self.responses.create.side_effect = [Response.model_construct(id="resp_edit", usage=None, output=[call]), answer()]
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        sent, _ = await self.engine.respond(self.incoming, self.tools, None)
        ensure([m.id for m in sent] == [4])
        self.client.images.edit.assert_awaited_once()
        ensure(self.repository.turns[4].response_id == "resp_new")
        ensure(self.repository.turns[4].calls[0]["name"] == "edit_image")

    async def test_sdk_limits_concurrent_discord_calls_and_matches_results(self) -> None:
        """4件を一度に要求しても実行は最大3件で、結果が元の呼び出しに対応します。"""
        self.repository.messages[3] = message(3)
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        self.incoming.reply = AsyncMock(return_value=SimpleNamespace(id=4))
        calls = [
            ResponseFunctionToolCall(
                id=f"fc_{i}",
                type="function_call",
                call_id=f"call_{i}",
                name="get_message",
                arguments=json.dumps({"channel_id": "10", "message_id": str(i)}),
            )
            for i in range(1, 5)
        ]
        self.responses.create.side_effect = [Response.model_construct(id="resp_tools", usage=None, output=calls), answer()]
        expected_peak = 3
        active = peak = 0
        ready = asyncio.Event()

        async def fetch(_name: str, arguments: str) -> str:
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == expected_peak:
                ready.set()
            await asyncio.wait_for(ready.wait(), 2)
            active -= 1
            return json.loads(arguments)["message_id"]

        self.tools.execute.side_effect = fetch
        await self.engine.respond(self.incoming, self.tools, None)
        ensure(peak == expected_peak)
        outputs = self.responses.create.call_args.kwargs["input"]
        ensure({item["call_id"]: item["output"] for item in outputs} == {f"call_{i}": str(i) for i in range(1, 5)})

    async def test_image_tools_share_one_lock_per_reply(self) -> None:
        """同じ回答内の画像検索・選択・生成・編集は同時実行しません。"""
        active = peak = 0

        async def invoke(_context: object, _arguments: str) -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return "ok"

        def tool(name: str) -> FunctionTool:
            return FunctionTool(
                name=name, description=name, params_json_schema={"type": "object", "properties": {}}, on_invoke_tool=invoke
            )

        images, web = Mock(), Mock()
        images.tool.return_value = tool("generate_image")
        images.edit_tool.return_value = tool("edit_image")
        web.tool.return_value = tool("search_web_images")
        web.selection_tool.return_value = tool("select_web_images")
        tools = build_agent_tools(self.tools, ReplyConversation(), 1, images, web)
        outputs = await asyncio.gather(
            *(t.on_invoke_tool(Mock(), "{}") for t in tools if isinstance(t, FunctionTool) and "image" in t.name)
        )
        ensure(outputs == ["ok"] * 4 and peak == 1)

    async def test_sdk_executes_attachment_and_continues_with_native_media(self) -> None:
        """実際のRunnerでツール実行から画像・PDF付きの継続生成までを検証します。"""
        self.repository.messages[3] = message(3)
        self.tools.snapshot.return_value = message(4, 3, assistant=True)
        self.tools.execute.return_value = [
            {"type": "input_text", "text": "プロフィール情報"},
            {"type": "input_image", "image_url": "https://example.com/image.png"},
            {"type": "input_file", "file_url": "https://example.com/file.pdf"},
        ]
        call = ResponseFunctionToolCall(
            id="fc_1",
            type="function_call",
            call_id="call_1",
            name="get_attachment",
            arguments='{"channel_id":"10","message_id":"3","attachment_id":"5"}',
        )
        self.responses.create.side_effect = [
            Response.model_construct(id="resp_tool", usage=None, output=[call]),
            answer(),
        ]
        with patch(
            "cogs.chatbot.use_cases.reply_conversation.reply_with_split_response",
            new=AsyncMock(return_value=[SimpleNamespace(id=4)]),
        ):
            await self.engine.respond(self.incoming, self.tools, None)
        self.tools.execute.assert_awaited_once_with("get_attachment", call.arguments)
        params = self.responses.create.call_args.kwargs
        ensure(params["previous_response_id"] == "resp_tool")
        ensure(
            params["input"]
            == [
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": self.tools.execute.return_value,
                }
            ]
        )
        ensure(self.repository.turns[4].response_id == "resp_new")
        ensure(self.repository.turns[4].calls[0]["name"] == "get_attachment")
        ensure("example.com" not in json.dumps(self.repository.turns[4].calls))
        ensure("プロフィール情報" not in self.repository.turns[4].model_dump_json())


if __name__ == "__main__":
    unittest.main()
