# ruff: noqa: PT009, PT027 -- unittestで実行するため標準のアサーションを使用。
import json
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.chatbot.models.reply_conversation import ConversationMessage, ReplyConversation
from cogs.chatbot.services.conversation_agent import build_agent_tools
from cogs.chatbot.services.conversation_tools import ConversationTools


def post(number: int) -> SimpleNamespace:
    """投稿の取得順序を検証できるテストデータを返します。"""
    return SimpleNamespace(
        id=number,
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(id=30, display_name="person"),
        created_at=discord.utils.snowflake_time(number),
        content=f"text {number}",
        reference=None,
        embeds=[],
        attachments=[],
        jump_url=f"https://discord.com/channels/1/10/{number}",
    )


def history(**kwargs: Any) -> Any:  # noqa: ANN401
    """要求した側の投稿をDiscordと同じ順序で返します。"""
    iterator = AsyncMock()
    iterator.__aiter__.return_value = [post(9), post(8)] if "before" in kwargs else [post(11), post(12)]
    return iterator


class MessageToolsTest(unittest.IsolatedAsyncioTestCase):
    """検索・直接取得・前後取得の結果と権限境界を検証します。"""

    def setUp(self) -> None:
        self.request = AsyncMock()
        self.messages = Mock(get_attachments=AsyncMock(return_value=[]))
        guild = SimpleNamespace(id=1, me=None, _state=SimpleNamespace(http=SimpleNamespace(request=self.request)))
        self.tools: Any = ConversationTools(
            cast("Any", guild), self.messages, cast("Any", None), Mock(user=SimpleNamespace(id=20)), cast("Any", None)
        )
        self.channel = SimpleNamespace(id=10, fetch_message=AsyncMock(side_effect=post), history=Mock(side_effect=history))
        self.tools.channel = AsyncMock(return_value=self.channel)

    async def execute(self, name: str, **args: Any) -> Any:  # noqa: ANN401
        """登録されたツールをJSON経由で呼び出します。"""
        return json.loads(str(await self.tools.execute(name, json.dumps(args))))

    async def test_context_orders_both_sides_and_anchor(self) -> None:
        result = await self.execute("get_message_context", channel_id="10", message_id="10", before_limit=2, after_limit=2)
        self.assertEqual([m["message_id"] for m in result["messages"]], [8, 9, 10, 11, 12])
        self.assertEqual(result["anchor_message_id"], "10")
        calls = self.channel.history.call_args_list
        self.assertFalse(calls[0].kwargs["oldest_first"])
        self.assertTrue(calls[1].kwargs["oldest_first"])
        self.messages.get_attachments.assert_awaited_once_with([8, 9, 10, 11, 12])

    async def test_history_default_and_full_page(self) -> None:
        """既定50件、最大100件の時系列と次ページの境界を確認します。"""
        await self.execute("get_messages", channel_id="10", limit=None)
        self.channel.history.assert_called_once_with(limit=50, before=None)
        page = AsyncMock()
        page.__aiter__.return_value = [post(i) for i in range(200, 100, -1)]
        self.channel.history.side_effect = None
        self.channel.history.return_value = page
        self.messages.get_attachments.reset_mock()
        result = await self.execute("get_messages", channel_id="10", limit=100, before="201")
        self.assertEqual(self.channel.history.call_args.kwargs["limit"], 100)
        self.assertEqual(self.channel.history.call_args.kwargs["before"].id, 201)
        self.assertEqual([m["message_id"] for m in result["messages"]], list(range(101, 201)))
        self.assertEqual(result["next_before"], "101")
        self.messages.get_attachments.assert_awaited_once_with(list(range(101, 201)))

    async def test_context_default_and_maximum(self) -> None:
        """前後の既定件数を維持し、両側で100件ずつ要求できます。"""
        for limit, expected in ((None, 10), (100, 100)):
            self.channel.history.reset_mock()
            await self.execute("get_message_context", channel_id="10", message_id="10", before_limit=limit, after_limit=limit)
            self.assertEqual([call.kwargs["limit"] for call in self.channel.history.call_args_list], [expected, expected])

    async def test_limits_rejected_before_fetching(self) -> None:
        """履歴と前後取得の上限を超えた場合はDiscordを呼び出しません。"""
        with self.assertRaises(ValueError):
            await self.execute("get_messages", channel_id="10", limit=101)
        for key in ("before_limit", "after_limit"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                await self.execute("get_message_context", channel_id="10", message_id="10", **{key: 101})
        self.tools.channel.assert_not_awaited()

    async def test_context_matches_attachment_summaries_by_message(self) -> None:
        """一括取得した解析を元投稿に対応付け、添付のURLは省きます。"""
        anchor = post(10)
        anchor.attachments = [SimpleNamespace(id=21, filename="data.png", content_type="image/png", url="private", size=8)]
        self.channel.fetch_message.side_effect = None
        self.channel.fetch_message.return_value = anchor
        self.messages.get_attachments.return_value = [
            SimpleNamespace(message_id=10, id=21, summary="target", important_text=""),
            SimpleNamespace(message_id=9, id=21, summary="other", important_text=""),
        ]
        result = await self.execute("get_message_context", channel_id="10", message_id="10")
        attachment = result["messages"][2]["attachments"][0]
        self.assertEqual(attachment["summary"], "target")
        self.assertNotIn("url", attachment)

    async def test_zero_context_only_returns_anchor(self) -> None:
        result = await self.execute("get_message_context", channel_id="10", message_id="10", before_limit=0, after_limit=0)
        self.assertEqual([m["message_id"] for m in result["messages"]], [10])
        self.channel.history.assert_not_called()

    async def test_direct_message_contains_source_link(self) -> None:
        result = await self.execute("get_message", channel_id="10", message_id="42")
        self.assertEqual(result["content"], "text 42")
        self.assertEqual(result["url"], "https://discord.com/channels/1/10/42")

    async def test_permission_failure_prevents_fetch(self) -> None:
        self.tools.channel.side_effect = ValueError("forbidden")
        with self.assertRaises(ValueError):
            await self.execute("get_message", channel_id="11", message_id="42")
        self.channel.fetch_message.assert_not_awaited()

    async def test_search_filters_and_sparse_page_continuation(self) -> None:
        self.request.return_value = {"messages": [[{"id": "42", "channel_id": "10", "hit": True}]], "total_results": 80}
        result = await self.execute(
            "search_messages",
            query="旅行",
            channel_id="10",
            author_id="30",
            after="2020-01-01T00:00:00+09:00",
            before="2021-01-01T00:00:00+09:00",
            limit=25,
            offset=25,
        )
        self.assertEqual(result["next_offset"], 50)
        self.assertEqual(result["messages"][0]["content"], "text 42")
        params = self.request.call_args.kwargs["params"]
        self.assertEqual(params["content"], "旅行")
        self.assertEqual(params["author_id"], ["30"])
        self.assertEqual(params["channel_id"], ["10"])
        self.assertLess(int(params["min_id"]), int(params["max_id"]))

    async def test_search_default_has_no_date_or_channel_restriction(self) -> None:
        self.request.return_value = {"messages": [], "total_results": 0}
        result = await self.execute("search_messages")
        self.assertEqual(
            self.request.call_args.kwargs["params"], {"limit": 25, "offset": 0, "sort_by": "timestamp", "sort_order": "desc"}
        )
        self.assertIsNone(result["next_offset"])

    async def test_combined_search_filters(self) -> None:
        """複数の検索対象と絞り込みをDiscordのクエリに変換します。"""
        self.request.return_value = {"messages": [], "total_results": 0}
        await self.execute(
            "search_messages",
            channel_id=["10", "11", "10"],
            author_id=["30", "31"],
            mentions=["32"],
            replied_to_message_id=["42"],
            has=["file", "-video", "-link", "image"],
            attachment_filename=["photo.png"],
            attachment_extension=["png", "jpg"],
            pinned=False,
            sort="oldest",
        )
        self.assertEqual([call.args[0] for call in self.tools.channel.await_args_list], [10, 11])
        self.assertEqual(
            self.request.call_args.kwargs["params"],
            {
                "limit": 25,
                "offset": 0,
                "channel_id": ["10", "11"],
                "author_id": ["30", "31"],
                "mentions": ["32"],
                "replied_to_message_id": ["42"],
                "has": ["file", "-video", "-link", "image"],
                "attachment_filename": ["photo.png"],
                "attachment_extension": ["png", "jpg"],
                "pinned": "false",
                "sort_by": "timestamp",
                "sort_order": "asc",
            },
        )

    async def test_relevance_and_pinned_search(self) -> None:
        """関連度順とピン留めを指定し、日時順の指定を省きます。"""
        self.request.return_value = {"messages": [], "total_results": 0}
        await self.execute("search_messages", query="旅行", sort="relevance", pinned=True)
        params = self.request.call_args.kwargs["params"]
        self.assertEqual(params["pinned"], "true")
        self.assertEqual(params["sort_by"], "relevance")
        self.assertNotIn("sort_order", params)

    async def test_all_requested_channels_need_permission(self) -> None:
        """指定チャンネルの一部に権限がない場合も検索を実行しません。"""
        self.tools.channel.side_effect = [self.channel, ValueError("forbidden")]
        with self.assertRaisesRegex(ValueError, "forbidden"):
            await self.execute("search_messages", channel_id=["10", "11"])
        self.request.assert_not_awaited()

    async def test_indexing_is_distinct_from_empty_results(self) -> None:
        self.request.return_value = {"code": 110000, "retry_after": 2}
        result = await self.execute("search_messages", query="test")
        self.assertEqual(result, {"status": "indexing", "retry_after": 2})

    async def test_search_omits_context_duplicates_and_inaccessible_posts(self) -> None:
        self.request.return_value = {
            "messages": [
                [{"id": "41", "channel_id": "10", "hit": False}, {"id": "42", "channel_id": "10"}],
                [{"id": "42", "channel_id": "10"}, {"id": "43", "channel_id": "11"}],
            ],
            "total_results": 2,
        }
        self.tools.channel.side_effect = [self.channel, ValueError("forbidden")]
        result = await self.execute("search_messages", query="test")
        self.assertEqual([m["message_id"] for m in result["messages"]], [42])
        self.assertEqual(result["unavailable_message_ids"], ["43"])
        self.channel.fetch_message.assert_awaited_once_with(42)

    async def test_pagination_limit_is_explicit(self) -> None:
        self.request.return_value = {"messages": [], "total_results": 11000}
        result = await self.execute("search_messages", offset=9975)
        self.assertTrue(result["pagination_limited"])
        self.assertIsNone(result["next_offset"])

    async def test_invalid_filters_do_not_call_discord(self) -> None:
        for args in (
            {"limit": True},
            {"limit": 26},
            {"offset": -1},
            {"query": "a" * 1025},
            {"channel_id": []},
            {"channel_id": ["10", "bad"]},
            {"channel_id": ["10"] * 501},
            {"author_id": ["30"] * 101},
            {"mentions": [True]},
            {"replied_to_message_id": ["-1"]},
            {"attachment_filename": ["x" * 1025]},
            {"attachment_extension": [""]},
            {"has": ["unknown"]},
            {"pinned": "false"},
            {"sort": "random"},
            {"after": "2020-01-01"},
            {"after": "2021-01-01T00:00:00Z", "before": "2020-01-01T00:00:00Z"},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                await self.execute("search_messages", **args)
        self.request.assert_not_awaited()

    async def test_actual_channel_guard_rejects_other_guild_and_hidden_history(self) -> None:
        channel = Mock(spec=discord.TextChannel)
        guild = SimpleNamespace(id=1, me=SimpleNamespace(display_name="bot"), get_channel_or_thread=Mock(return_value=channel))
        tools = ConversationTools(
            cast("Any", guild), cast("Any", None), cast("Any", None), Mock(user=SimpleNamespace(id=20)), cast("Any", None)
        )
        for guild_id, view, read in ((2, True, True), (1, False, True), (1, True, False)):
            channel.guild.id = guild_id
            channel.permissions_for.return_value = SimpleNamespace(view_channel=view, read_message_history=read)
            with self.subTest(guild_id=guild_id, view=view, read=read), self.assertRaises(ValueError):
                await tools.channel(10)

    def test_new_tools_are_available_to_agent(self) -> None:
        names = {tool.name for tool in build_agent_tools(self.tools, ReplyConversation(), 1)}
        self.assertTrue({"search_messages", "get_message", "get_message_context", "get_member"} <= names)

    async def test_unused_search_arguments_accept_null(self) -> None:
        """関数ツールが省略する条件をすべてnullで渡せることを確認します。"""
        tool = next(t for t in build_agent_tools(self.tools, ReplyConversation(), 1) if t.name == "search_messages")
        schema = cast("Any", tool).params_json_schema
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertIn("replied_to_message_id", schema["properties"])
        self.request.return_value = {"messages": [], "total_results": 0}
        await self.execute("search_messages", **dict.fromkeys(schema["required"]))
        self.assertEqual(
            self.request.call_args.kwargs["params"], {"limit": 25, "offset": 0, "sort_by": "timestamp", "sort_order": "desc"}
        )


class EmbedToolsTest(unittest.IsolatedAsyncioTestCase):
    """返信入力と投稿の再取得で同じEmbedを利用できることを検証します。"""

    def setUp(self) -> None:
        self.embed = discord.Embed(title="案内", description="説明").add_field(name="時刻", value="12時")
        self.embed.set_footer(text="備考").set_author(name="作者").set_thumbnail(url="https://example.org/thumb.png")
        self.post = Mock(
            id=42,
            content="",
            reference=None,
            attachments=[],
            embeds=[self.embed],
            jump_url="https://discord.com/channels/1/10/42",
        )
        self.post.channel.id = 10
        self.post.author = SimpleNamespace(id=30, display_name="person")
        self.post.created_at = discord.utils.snowflake_time(42)
        self.messages = Mock(get_attachments=AsyncMock(return_value=[]))
        self.tools: Any = ConversationTools(Mock(), self.messages, Mock(), Mock(user=SimpleNamespace(id=20)), Mock())
        self.tools.channel = AsyncMock(return_value=Mock(fetch_message=AsyncMock(return_value=self.post)))

    async def test_embed_only_input_and_legacy_snapshot(self) -> None:
        snapshot = await self.tools.snapshot(self.post)
        parts = snapshot.as_input(include_media=False)["content"]
        data = json.loads(parts[1]["text"])["metadata"]["embeds"][0]
        self.assertEqual(data["fields"][0]["value"], "12時")
        self.assertEqual(data["author"]["name"], "作者")
        self.assertEqual(data["footer"]["text"], "備考")
        legacy = ConversationMessage.model_validate(snapshot.model_dump(exclude={"embeds"}))
        self.assertEqual(legacy.embeds, [])
        self.post.author.id = 20
        assistant = (await self.tools.snapshot(self.post)).as_input(include_media=False)
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(json.loads(assistant["content"])["embeds"][0]["title"], "案内")

    async def test_explicit_embed_fetch_uses_proxy_image_data(self) -> None:
        """明示的に画像を再取得する場合もDiscordのプロキシを優先します。"""
        proxy = "https://images-ext-1.discordapp.net/external/test"
        self.post.embeds = [discord.Embed.from_dict({"image": {"url": "https://example.org/a.png", "proxy_url": proxy}})]
        snapshot = await self.tools.snapshot(self.post)
        args = {"channel_id": "10", "message_id": "42", "attachment_id": snapshot.embeds[0]["image"]["attachment_id"]}
        with patch("cogs.chatbot.services.conversation_tools.discord_image_input", new=AsyncMock(return_value="data")) as fetch:
            result = await self.tools.execute("get_attachment", json.dumps(args))
        fetch.assert_awaited_once_with(proxy)
        self.assertEqual(result, [{"type": "input_image", "image_url": "data"}])

    async def test_live_image_without_analysis_and_removal(self) -> None:
        args = {"channel_id": "10", "message_id": "42"}
        data = json.loads(await self.tools.execute("get_message", json.dumps(args)))["embeds"][0]
        image_id = data["thumbnail"]["attachment_id"]
        self.assertLess(int(image_id), 0)
        self.assertNotIn("attachment_id", self.embed.to_dict()["thumbnail"])
        request = json.dumps({**args, "attachment_id": image_id})
        result = await self.tools.execute("get_attachment", request)
        self.assertEqual(result, [{"type": "input_image", "image_url": "https://example.org/thumb.png"}])
        self.messages.get_attachments.return_value = [SimpleNamespace(id=int(image_id))]
        self.post.embeds.clear()
        with self.assertRaises(ValueError):
            await self.tools.execute("get_attachment", request)


class MemberToolsTest(unittest.IsolatedAsyncioTestCase):
    """公開プロフィールと画像の選択、所属確認を検証します。"""

    def setUp(self) -> None:
        state = Mock()
        self.download = state.http.get_from_cdn = AsyncMock(return_value=b"png")
        self.guild = Mock(id=1, default_role=None)
        self.guild.get_role.return_value = SimpleNamespace(id=7, name="管理", is_default=lambda: False)
        data: Any = {"id": "30", "username": "test", "discriminator": "0", "avatar": "global", "banner": "banner"}
        user = discord.User(state=state, data=data)
        state.store_user.return_value = user
        member_data: Any = {
            "user": data,
            "roles": ["7"],
            "flags": 0,
            "nick": "太郎",
            "avatar": "local",
            "joined_at": "2026-01-01T00:00:00Z",
        }
        member = discord.Member(state=state, guild=self.guild, data=member_data)
        self.guild.fetch_member = AsyncMock(return_value=member)
        self.client = Mock(fetch_user=AsyncMock(return_value=user))
        self.tools = ConversationTools(self.guild, Mock(), Mock(), self.client, Mock())

    async def profile(self, image: str | None) -> Any:  # noqa: ANN401
        """指定した画像を含むプロフィールを要求します。"""
        return await self.tools.execute("get_member", json.dumps({"user_id": "30", "image": image}))

    async def test_metadata_without_download(self) -> None:
        data = json.loads(await self.profile(None))
        self.assertEqual(data["display_name"], "太郎")
        self.assertEqual(data["roles"], [{"id": "7", "name": "管理"}])
        self.assertEqual(data["display_avatar"], data["guild_avatar"])
        self.assertTrue(data["joined_at"].startswith("2026-01-01"))
        self.download.assert_not_awaited()

    async def test_selected_image_is_sent_with_text(self) -> None:
        for image, path in (("display_avatar", "local"), ("global_avatar", "global"), ("display_banner", "banner")):
            with self.subTest(image=image):
                text, media = await self.profile(image)
                self.assertEqual(json.loads(text["text"])["requested_image"], image)
                self.assertEqual(media, {"type": "input_image", "image_url": "data:image/png;base64,cG5n"})
                self.assertIn(f"/{path}.png?size=512", self.download.call_args.args[0])

    async def test_failure_keeps_member_data_and_reports_missing_image(self) -> None:
        self.client.fetch_user.side_effect = TimeoutError
        self.download.side_effect = TimeoutError
        data = json.loads(await self.profile("display_avatar"))
        self.assertEqual(data["user_id"], "30")
        self.assertIn("image_error", data)

    async def test_nonmember_cannot_trigger_lookup(self) -> None:
        self.guild.fetch_member.side_effect = discord.NotFound(Mock(status=404), "unknown member")
        with self.assertRaises(discord.NotFound):
            await self.profile("display_avatar")
        self.client.fetch_user.assert_not_awaited()
        self.download.assert_not_awaited()
