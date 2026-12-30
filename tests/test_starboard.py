# ruff: noqa: PT009, PT027 -- unittestの標準アサーションを使用。
"""殿堂入りの人数・公開範囲・履歴とイベントの整合性を検証する。"""

import asyncio
import datetime
import unittest
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

from cogs.starboard.board import Board
from cogs.starboard.database import BoardStore, Route
from cogs.starboard.history import JST, REACTION_CONCURRENCY, Scan, bounds
from cogs.starboard.posts import ReactionSummary, can_share, candidate, render_post, summarize_reactions
from cogs.starboard.rebuild import RebuildView, apply_plan, plan_rebuild
from cogs.starboard.sources import server_sources
from cogs.starboard.starboard import Starboard
from core.exception import ArgumentError
from core.runtime_environment import BotEnvironment, RuntimeEnvironment


def reaction(emoji: str | discord.PartialEmoji, *normal: int, burst: tuple[int, ...] = ()) -> Mock:
    """利用者ID 0はBot、1は投稿者を表す。"""

    async def users(*, type: discord.ReactionType, limit: int) -> AsyncIterator[Mock]:  # noqa: A002 - discord.pyの引数名
        ids = burst if type == discord.ReactionType.burst else normal
        for user_id in ids[:limit]:
            yield Mock(id=user_id, bot=user_id == 0)

    return Mock(emoji=emoji, count=len(normal) + len(burst), burst_count=len(burst), users=users)


def message() -> Mock:
    """同じ絵文字で5人が反応した投稿を作る。"""
    msg = Mock(spec=discord.Message, id=100, webhook_id=None, reference=None, stickers=[], attachments=[], embeds=[])
    msg.is_system.return_value = False
    msg.author = Mock(id=1, bot=False, display_name="テスト")
    msg.author.display_avatar.url = "https://example.com/avatar"
    msg.channel = Mock(id=10, mention="<#10>")
    msg.jump_url = "https://discord.com/channels/1/10/100"
    msg.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    msg.clean_content = "朝の海です"
    msg.reactions = [reaction("😂", 0, 1, 2, 3, 4, 5, burst=(2, 6)), reaction("🍎", 2, 4)]
    return msg


def card_text(view: discord.ui.LayoutView) -> list[str]:
    """カード内の本文と投稿者情報を表示順に取得する。"""
    return [item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)]


class PeopleTest(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_people_across_reaction_types(self) -> None:
        """通常・スーパーは同一絵文字内で重複を除き、本人とBotも除外する。"""
        msg = message()
        self.assertEqual(await summarize_reactions(msg), ReactionSummary(("😂", "🍎"), 5))
        msg.author.bot = True
        self.assertIsNone(await summarize_reactions(msg))
        msg.author.bot = False
        msg.reactions = [reaction("😂", 0, 1, 2, 3, 4, 5, burst=(2, 3))]
        self.assertIsNone(await summarize_reactions(msg))

    async def test_distinct_people_across_emoji(self) -> None:
        """異なる絵文字にまたがって5人に達したら掲載し、同一人物の重複は除く。"""
        msg = message()
        msg.reactions = [reaction("😂", 2, 3, 4, 5), reaction("🍎", 6, 7)]
        self.assertTrue(candidate(msg))
        self.assertEqual(await summarize_reactions(msg), ReactionSummary(("😂", "🍎"), 6))
        msg.reactions[1] = reaction("🍎", 2, 3, burst=(6, 0, 1))
        self.assertEqual(await summarize_reactions(msg), ReactionSummary(("😂", "🍎"), 5))
        msg.reactions[1] = reaction("🍎", 2, 3, burst=(4, 0, 1))
        self.assertIsNone(await summarize_reactions(msg))

    async def test_winner_uses_eligible_people_and_stable_ties(self) -> None:
        """総数が少なくても有効人数の多い絵文字を優先し、同点なら順序に依存しない。"""
        msg = message()
        custom = discord.PartialEmoji(name="apple", id=123456789, animated=True)
        msg.reactions.append(reaction(custom, 2, 3, 4, 5, 6, 7))
        self.assertEqual(await summarize_reactions(msg), ReactionSummary((str(custom), "😂", "🍎"), 6))
        msg.reactions.append(reaction("💡", 2, 3, 4, 5, 6, 7))
        winner = await summarize_reactions(msg)
        self.assertEqual(winner, ReactionSummary((str(custom), "💡", "😂"), 6))
        if winner is None:
            self.fail("反応した6人が集計されていません")
        self.assertIn(f"{custom}💡😂 **6人**", card_text(render_post(msg, winner))[2])
        msg.reactions.reverse()
        self.assertEqual(await summarize_reactions(msg), winner)

    async def test_hidden_emoji_counts_toward_threshold(self) -> None:
        """4種類目の1人で掲載基準に届き、カードには上位3種類と実人数だけを表示する。"""
        msg = message()
        msg.reactions = [reaction("🍎", 2, 3, 4), reaction("🍊", 3, 4), reaction("🍓", 4, 5), reaction("🍋", 6)]
        summary = await summarize_reactions(msg)
        if summary is None:
            self.fail("4種類目にだけ反応した人が集計されていません")
        self.assertTrue(card_text(render_post(msg, summary))[2].startswith("🍎🍊🍓 **5人**"))

    def test_card_keeps_links_image_and_time(self) -> None:
        """添付のスポイラーを公開せず、投稿者と返信元と投稿時刻を保持する。"""
        msg = message()
        hidden = Mock(content_type="image/png", url="https://example.com/hidden")
        hidden.is_spoiler.return_value = True
        visible = Mock(content_type="image/png", url="https://example.com/photo")
        visible.is_spoiler.return_value = False
        msg.attachments = [hidden, visible]
        reply = message()
        reply.clean_content = "晴れましたか？"
        reply.jump_url = "https://discord.com/channels/1/10/99"
        msg.reference = Mock(channel_id=10, resolved=reply)
        top = ReactionSummary(("😂",), 5)
        view = render_post(msg, top)
        body, byline, details = card_text(view)
        self.assertEqual(body, f"> [晴れましたか？]({reply.jump_url})\n**朝の海です**")
        self.assertEqual(byline, f"-# テスト  {discord.utils.format_dt(msg.created_at, style='f')}")
        self.assertEqual(details, f"😂 **5人**　<#10>　[元の投稿を見る]({msg.jump_url})　添付 2件")
        _, photo, divider, footer = view.to_components()[0]["components"]
        self.assertEqual(photo["items"][0]["media"]["url"], visible.url)
        self.assertEqual(divider["items"][0]["media"]["url"], "attachment://divider.png")
        self.assertEqual(footer["accessory"]["media"]["url"], msg.author.display_avatar.url)
        self.assertEqual(footer["accessory"]["size"], 4)
        msg.reference.channel_id = 90
        self.assertEqual(card_text(render_post(msg, top))[0], "**朝の海です**")

    def test_reply_preview_and_url_body(self) -> None:
        """リンクと絵文字を含む発言や本文がない返信元でも、引用リンクを維持する。"""
        msg = message()
        msg.clean_content = "https://example.com/story"
        reply = message()
        msg.reference = Mock(channel_id=10, resolved=reply)
        top = ReactionSummary(("😂",), 5)
        reply.clean_content = "記事🍎https://www.example.com/story"
        self.assertEqual(
            card_text(render_post(msg, top))[0],
            f"> [記事]({reply.jump_url})🍎[example.com]({reply.jump_url})\n{msg.clean_content}",
        )
        reply.clean_content = ""
        self.assertEqual(card_text(render_post(msg, top))[0], f"> [返信元を見る]({reply.jump_url})\n{msg.clean_content}")
        msg.reference.resolved = None
        self.assertEqual(card_text(render_post(msg, top))[0], msg.clean_content)

    def test_reply_preview_uses_35_characters(self) -> None:
        """35文字までは全文を表示し、末尾の絵文字やドメインは途中で切らない。"""
        msg = message()
        reply = message()
        msg.reference = Mock(channel_id=10, resolved=reply)
        url = reply.jump_url
        prefix = "あ" * 34
        for text, quote in (
            (prefix + "い", f"[{prefix}い]({url})"),
            (prefix + "いう", f"[{prefix}い…]({url})"),
            (prefix + "👩‍💻続き", f"[{prefix}]({url})👩‍💻[…]({url})"),
            (prefix + "https://example.com/path 続き", f"[{prefix}example.com…]({url})"),
            ("あ" * 20 + "🍎い" * 10, f"[{'あ' * 20}…]({url})"),
        ):
            with self.subTest(text=text):
                reply.clean_content = text
                body = card_text(render_post(msg, ReactionSummary(("👏",), 6)))[0]
                self.assertEqual(body, f"> {quote}\n**朝の海です**")

    def test_original_timestamp_after_edit(self) -> None:
        """編集後も投稿者欄に元の投稿時刻を使う。"""
        msg = message()
        msg.created_at = datetime.datetime(2025, 12, 31, 15, 8, tzinfo=datetime.UTC)
        msg.edited_at = datetime.datetime(2026, 1, 2, 21, 9, tzinfo=datetime.UTC)
        view = render_post(msg, ReactionSummary(("👏",), 6))
        self.assertEqual(card_text(view)[1], f"-# テスト  {discord.utils.format_dt(msg.created_at, style='f')}")

    def test_date_range(self) -> None:
        """開始日の0時と終了日の最終ミリ秒を含め、再開位置は含めない。"""
        day = datetime.datetime(2026, 5, 1, tzinfo=JST)
        first = discord.utils.time_snowflake(day)
        following = discord.utils.time_snowflake(day + datetime.timedelta(days=1))
        self.assertEqual(bounds("2026-05-01", "2026-05-01", None), (first - 1, following))
        self.assertEqual(bounds(None, "2026-05-01", str(first)), (first, following))
        with self.assertRaises(ArgumentError):
            bounds("2026-05-02", "2026-05-01", None)

    def test_default_range_includes_thirty_jst_dates(self) -> None:
        """省略時は終了日を含む30日間とし、明示した開始日はそれより前でも使える。"""
        self.assertEqual(bounds(None, "2026-12-23", None), bounds("2026-11-24", "2026-12-23", None))
        self.assertEqual(bounds(None, "2024-03-01", None), bounds("2024-02-01", "2024-03-01", None))
        start, end = bounds(None, None, None)
        first = discord.utils.snowflake_time(start + 1).astimezone(JST)
        until = discord.utils.snowflake_time(end).astimezone(JST)
        self.assertEqual(until - first, datetime.timedelta(days=30))
        self.assertEqual(first.time(), datetime.time.min)
        self.assertEqual(until.date(), datetime.datetime.now(JST).date() + datetime.timedelta(days=1))
        self.assertLess(bounds("2025-01-01", "2026-12-23", None)[0], bounds(None, "2026-12-23", None)[0])


class BoardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        """DiscordとDBの代替を用意する。"""
        guild = Mock(id=1, chunked=True, members=[Mock()])
        self.source = Mock(spec=discord.TextChannel, id=10, guild=guild)
        self.target = Mock(spec=discord.Thread, id=11, parent_id=10, guild=guild)
        self.target.is_private.return_value = False
        self.msg = message()
        self.source.fetch_message = AsyncMock(return_value=self.msg)
        self.post = AsyncMock(id=23)
        self.target.send = AsyncMock(return_value=self.post)
        self.target.get_partial_message.return_value = self.post
        self.bot = Mock()
        self.bot.get_channel.side_effect = {10: self.source, 11: self.target}.get
        self.bot.fetch_application_emojis = AsyncMock(return_value=[])
        self.bot.create_application_emoji = AsyncMock()
        self.store = Mock(spec=BoardStore)
        self.store.year_routes.return_value = {}
        self.store.card_targets.return_value = {}
        self.store.published.return_value = []
        entries: dict[tuple[int, int], int | None] = {}

        async def record(channel: int, mid: int, post: int | None) -> None:
            entries[channel, mid] = post

        self.store.record.side_effect = record
        self.store.lookup.side_effect = lambda channel, mid: entries.get((channel, mid))
        runtime = RuntimeEnvironment(BotEnvironment.DEBUG, ("starboard",), frozenset({10}), 2, 3)
        self.board = Board(self.bot, self.store, runtime, guild.id)
        self.board.routes[10] = Route(source_id=10, target_id=11, enabled=True)

    def new_year(self) -> tuple[Mock, Mock, Mock]:
        """日本時間の年越しを挟む元投稿と、新年の掲載先を用意する。"""
        target = Mock(spec=discord.Thread, id=12, parent_id=10, guild=self.source.guild)
        target.is_private.return_value = False
        target.send = AsyncMock(return_value=AsyncMock(id=24))
        target.get_partial_message.return_value = AsyncMock()
        self.bot.get_channel.side_effect = {10: self.source, 11: self.target, 12: target}.get
        first = message()
        first.id = discord.utils.time_snowflake(datetime.datetime(2026, 12, 31, 15, tzinfo=datetime.UTC))
        last = message()
        last.id = first.id - 1
        self.source.fetch_message.side_effect = {first.id: first, last.id: last}.__getitem__
        return target, last, first

    async def test_yearly_setup_pause_and_deletion(self) -> None:
        """元投稿の日本時間で振り分け、停止中も削除だけは同じ年に反映する。"""
        target, last, first = self.new_year()
        self.board.routes.clear()
        cog = object.__new__(Starboard)
        cog.board = self.board
        interaction = Mock(
            channel_id=target.id, guild=self.source.guild, response=AsyncMock(), edit_original_response=AsyncMock()
        )
        await AsyncMock(wraps=Starboard.configure.callback)(cog, interaction, year=2027)
        self.assertEqual(await self.board.refresh(10, last.id), "対象外")
        await self.board.configure(None, self.target, enabled=True, year=2026)
        self.assertTrue(self.board.accepts_event(1, 10))
        self.assertFalse(self.board.accepts_event(1, 11))
        self.assertFalse(self.board.accepts_event(1, 12))
        for msg in (last, first):
            self.assertEqual(await self.board.refresh(10, msg.id), "新規")
        self.target.send.assert_awaited_once()
        target.send.assert_awaited_once()
        await AsyncMock(wraps=Starboard.pause.callback)(cog, interaction, year=2027)
        self.store.initialize.return_value = ({}, set(), None, None)
        self.store.year_routes.return_value = self.board.year_routes
        self.board.year_routes = {}
        await cog.cog_load()
        self.assertEqual(await self.board.refresh(10, last.id, existing=True), "更新")
        self.assertEqual(await self.board.refresh(10, first.id), "停止中")
        self.assertEqual(await self.board.refresh(10, first.id, deleted=True), "取り下げ")
        target.get_partial_message.assert_called_once_with(24)
        target.get_partial_message.return_value.delete.assert_awaited_once()
        self.post.delete.assert_not_awaited()
        await self.board.configure(None, target, enabled=True, year=2027)
        self.assertEqual(await self.board.refresh(10, first.id), "新規")

    async def test_yearly_override_keeps_default_and_protects_existing_cards(self) -> None:
        """従来の掲載を保護し、停止した年の更新を既定の掲載先に流さない。"""
        target, last, first = self.new_year()
        self.store.published.return_value = [(10, first.id)]
        with self.assertRaisesRegex(ArgumentError, "<#11>"):
            await self.board.configure(None, target, enabled=True, year=2027)
        self.store.published.assert_awaited_once_with(None, *bounds("2027-01-01", "2027-12-31", None))
        self.store.configure.assert_not_awaited()
        self.store.published.return_value = []
        await self.board.configure(self.source, target, enabled=True, year=2027)
        await self.board.configure(self.source, target, enabled=False, year=2027)
        self.assertEqual(await self.board.refresh(10, first.id), "停止中")
        self.assertEqual(await self.board.refresh(10, last.id), "新規")
        self.target.send.assert_awaited_once()
        with self.assertRaises(ArgumentError):
            await self.board.configure(None, self.source, enabled=True, year=2026)
        with self.assertRaises(ArgumentError):
            await self.board.configure(None, target, enabled=True, year=2026)
        with self.assertRaises(ArgumentError):
            await self.board.configure(self.source, self.target, enabled=True, year=2027)

    async def test_replace_year_preserves_old_card_after_restart(self) -> None:
        """既存カードは旧スレッドで更新・削除し、新規掲載だけを新スレッドに送る。"""
        target, _, first = self.new_year()
        self.board.routes.clear()
        await self.board.configure(None, self.target, enabled=True, year=2027)
        self.assertEqual(await self.board.refresh(10, first.id), "新規")
        self.store.published.return_value = [(10, first.id)]
        await self.board.configure(None, self.target, enabled=False, year=2027)
        with self.assertRaisesRegex(ArgumentError, "replace:true"):
            await self.board.configure(None, target, enabled=True, year=2027)
        cog = object.__new__(Starboard)
        cog.board = self.board
        interaction = Mock(channel_id=12, guild=self.source.guild, response=AsyncMock(), edit_original_response=AsyncMock())
        await AsyncMock(wraps=Starboard.configure.callback)(cog, interaction, year=2027, replace=True)
        self.assertEqual(self.store.configure.await_args.kwargs["keep"], {(10, first.id): 11})
        self.store.initialize.return_value = ({}, set(), None, None)
        self.store.year_routes.return_value = self.board.year_routes.copy()
        self.store.card_targets.return_value = self.board.card_targets.copy()
        self.board.card_targets.clear()
        self.board.year_routes.clear()
        await cog.cog_load()
        self.assertEqual(await self.board.refresh(10, first.id, existing=True), "更新")
        self.post.edit.assert_awaited_once()
        self.assertEqual(await self.board.refresh(10, first.id, target_id=12), "対象外")
        target.send.assert_not_awaited()
        second = message()
        second.id = first.id + 1
        self.source.fetch_message.side_effect = {second.id: second, first.id: first}.__getitem__
        self.assertEqual(await self.board.refresh(10, second.id), "新規")
        target.send.assert_awaited_once()
        self.assertEqual(await self.board.refresh(10, first.id, deleted=True), "取り下げ")
        self.post.delete.assert_awaited_once()
        self.assertEqual(self.board.card_targets, {})
        self.assertEqual(await self.board.refresh(10, first.id), "新規")
        self.assertEqual(target.send.await_count, 2)

    async def test_old_cards_are_not_imported_or_rebuilt_at_new_target(self) -> None:
        """別の場所で掲載したカードは新しい掲載先の取り込みや再構築に含めない。"""
        target, _, first = self.new_year()
        await self.board.refresh(10, first.id)
        self.store.published.return_value = [(10, first.id)]
        self.store.cards.return_value = {(10, first.id): 23}
        self.store.pending_cards.return_value = set()
        await self.board.configure(None, target, enabled=True, year=2027, replace=True)
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [first]
        span = bounds("2027-01-01", "2027-12-31", None)
        for job in (Scan("backfill", target_id=12), Scan("sync", target_id=12), Scan("rebuild", target_id=12)):
            await job.run(self.board, self.source, span)
            self.assertEqual(job.checked, 0)
            if job.mode == "rebuild":
                plan = await plan_rebuild(self.board, 12, job, span)
                self.assertEqual(plan.existing, {})
                self.assertEqual(plan.candidates, ())
        self.post.edit.side_effect = discord.NotFound(Mock(status=404), "Unknown Message")
        self.assertEqual(await self.board.refresh(10, first.id), "取り下げ")
        self.assertIsNone(await self.store.lookup(10, first.id))
        self.assertEqual(self.board.card_targets, {})
        self.target.send.assert_awaited_once()
        target.send.assert_not_awaited()

    async def test_unset_exact_year_and_fallback(self) -> None:
        """個別設定を明示した場合だけ解除し、年別全体、従来設定へ順に戻す。"""
        target, _, first = self.new_year()
        await self.board.configure(None, target, enabled=True, year=2027)
        with self.assertRaises(ArgumentError):
            await self.board.unset(self.source, target, 2027)
        await self.board.configure(self.source, self.target, enabled=True, year=2027, replace=True)
        with self.assertRaises(ArgumentError):
            await self.board.unset(self.source, target, 2027)
        cog = object.__new__(Starboard)
        cog.board = self.board
        interaction = Mock(channel_id=11, response=AsyncMock(), edit_original_response=AsyncMock())
        await AsyncMock(wraps=Starboard.unset.callback)(cog, interaction, source=self.source, year=2027)
        self.assertIn("<#12>", interaction.edit_original_response.await_args.kwargs["content"])
        self.assertTrue(self.store.configure.await_args.kwargs["remove"])
        self.assertNotIn((2027, 10), self.board.year_routes)
        self.assertEqual(self.board.route_for(10, first.id), self.board.year_routes[2027, 1])
        await self.board.unset(None, target, 2027)
        self.assertEqual(self.board.route_for(10, first.id), self.board.routes[10])

    async def test_unset_last_route_preserves_deletion_and_allows_new_target(self) -> None:
        """設定がなくなっても元投稿の削除を追跡し、解除済みの年を再設定できる。"""
        target, _, first = self.new_year()
        self.board.routes.clear()
        await self.board.configure(self.source, target, enabled=True, year=2027)
        await self.board.refresh(10, first.id)
        self.store.published.return_value = [(10, first.id)]
        await self.board.unset(self.source, target, 2027)
        self.assertFalse(self.board.accepts_event(1, 10))
        self.assertTrue(self.board.accepts_event(1, 10, deleted=True))
        self.assertEqual(await self.board.refresh(10, first.id + 1), "対象外")
        self.assertEqual(await self.board.refresh(10, first.id, deleted=True), "取り下げ")
        target.get_partial_message.return_value.delete.assert_awaited_once()
        self.assertFalse(self.board.accepts_event(1, 10, deleted=True))
        await self.board.configure(self.source, self.target, enabled=True, year=2027)
        self.assertEqual(await self.board.refresh(10, first.id), "新規")
        self.target.send.assert_awaited_once()

    async def test_change_default_and_unset_do_not_change_yearly_settings(self) -> None:
        """年を省略した変更・解除では年別設定とその年の既掲載分を維持する。"""
        target, last, first = self.new_year()
        await self.board.configure(None, self.target, enabled=True, year=2026)
        self.store.published.return_value = [(10, last.id), (10, first.id)]
        await self.board.configure(self.source, target, enabled=True, replace=True)
        self.assertEqual(self.board.card_targets, {(10, first.id): 11})
        self.assertEqual(self.board.route_for(10, first.id + 1), self.board.routes[10])
        self.assertEqual(self.board.routes[10].target_id, 12)
        await self.board.unset(self.source, target, None)
        self.assertIsNone(self.board.route_for(10, first.id + 1))
        self.assertEqual(self.board.route_for(10, last.id), self.board.year_routes[2026, 1])

    async def test_change_validation_and_failed_save_leave_settings_intact(self) -> None:
        """変更先を再検証し、保存失敗時は設定とカードの所在を変えない。"""
        target, _, first = self.new_year()
        self.store.published.return_value = [(10, first.id)]
        target.is_private.return_value = True
        with self.assertRaises(ArgumentError):
            await self.board.configure(self.source, target, enabled=True, replace=True)
        self.store.configure.assert_not_awaited()
        target.is_private.return_value = False
        self.store.configure.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            await self.board.configure(self.source, target, enabled=True, replace=True)
        with self.assertRaises(RuntimeError):
            await self.board.unset(self.source, self.target, None)
        self.assertEqual(self.board.routes[10].target_id, 11)
        self.assertEqual(self.board.card_targets, {})

    async def test_yearly_scans_only_process_current_thread(self) -> None:
        """年をまたぐ期間でも比較・取り込み・同期・並べ直しは実行先に限定する。"""
        target, last, first = self.new_year()
        await self.board.configure(None, self.target, enabled=True)
        await self.board.configure(None, target, enabled=True, year=2027)
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [last, first]
        span = bounds("2026-12-31", "2027-01-01", None)
        self.assertEqual(self.board.target_span(12, span), (last.id, span[1]))
        self.assertEqual(self.board.target_span(11, span), span)
        with self.assertRaises(ArgumentError):
            self.board.target_span(12, bounds("2026-01-01", "2026-12-31", None))
        records = [(10, last.id), (10, first.id)]
        self.store.published.return_value = records
        self.store.cards.return_value = dict.fromkeys(records, 23)
        self.store.pending_cards.return_value = set()
        cog = object.__new__(Starboard)
        cog.board = self.board
        interaction = Mock(channel_id=11, channel=self.target, guild=self.source.guild)
        for job in (Scan("preview"), Scan("compare"), Scan("backfill"), Scan("sync"), Scan("rebuild")):
            await cog.check_scan(interaction, None, job)
            if job.mode == "compare":
                await job.prepare_comparison(self.board, None, span)
            await job.run(self.board, self.source, span)
            self.assertEqual(job.checked, 1)
            self.assertEqual(job.last_checked, last.id)
            if job.mode == "compare":
                self.assertEqual(job.counts["継続"], 1)
                self.assertEqual(job.unmatched, set())
            if job.mode == "rebuild":
                plan = await plan_rebuild(self.board, 11, job, span)
                self.assertEqual(plan.existing, {(10, last.id): 23})
                self.assertEqual(plan.candidates, ((10, last.id),))
        self.target.send.assert_awaited_once()
        self.post.edit.assert_awaited_once()
        target.send.assert_not_awaited()

    async def test_refresh_deduplication_and_withdrawal(self) -> None:
        """最多の絵文字が変わっても1件だけ更新し、実人数が4人以下になったら取り下げる。"""
        await asyncio.gather(self.board.refresh(10, 100), self.board.refresh(10, 100))
        self.target.send.assert_awaited_once()
        self.assertIn("😂🍎 **5人**", card_text(self.target.send.await_args.kwargs["view"])[2])
        self.assertEqual(self.target.send.await_args.kwargs["file"].filename, "divider.png")
        self.assertFalse(self.target.send.await_args.kwargs["allowed_mentions"].everyone)
        self.msg.clean_content = "編集後"
        self.msg.reactions.append(reaction("👏", 2, 3, 4, 5, 6, 7))
        await self.board.refresh(10, 100, existing=True)
        self.assertIsNone(self.post.edit.await_args.kwargs["content"])
        edit = self.post.edit.await_args.kwargs
        self.assertIsNone(edit["embed"])
        self.assertEqual([f.filename for f in edit["attachments"]], ["divider.png"])
        self.assertEqual(card_text(edit["view"])[0], "**編集後**")
        self.assertIn("👏😂🍎 **6人**", card_text(edit["view"])[2])
        self.msg.reactions.pop()
        await self.board.refresh(10, 100)
        self.assertIn("😂🍎 **5人**", card_text(self.post.edit.await_args.kwargs["view"])[2])
        self.msg.reactions = [reaction("😂", 2, 3, 4, 5), reaction("👏", 3, 4, 5)]
        await self.board.refresh(10, 100)
        self.post.delete.assert_awaited_once()
        await self.board.refresh(10, 100)
        self.target.send.assert_awaited_once()
        self.assertIsNone(await self.store.lookup(10, 100))

    async def test_external_emoji_shared_by_preview_and_publication(self) -> None:
        """同じ外部絵文字の同時表示・掲載・再起動で1件のアプリ絵文字を共有する。"""
        emoji = discord.PartialEmoji(name="apple", id=123456789012345678, animated=True)
        self.msg.reactions = [reaction(emoji, 2, 3, 4, 5, 6)]
        name = f"starboard_{emoji.id}"
        saved = discord.PartialEmoji(name=name, id=222222222222222222, animated=True)
        self.bot.create_application_emoji.return_value = saved
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg]
        job = Scan("preview")
        with patch.object(discord.PartialEmoji, "read", return_value=b"image") as read:
            await asyncio.gather(job.run(self.board, self.source, (0, 200)), self.board.refresh(10, 100))
            self.bot.fetch_application_emojis.return_value = [saved]
            restarted = Board(self.bot, self.store, self.board.runtime, self.board.guild_id)
            restored = await restarted.render(self.msg, ReactionSummary((str(emoji),), 5))
            read.assert_awaited_once()
        self.bot.create_application_emoji.assert_awaited_once_with(name=name, image=b"image")
        for view in (job.samples[0], self.target.send.await_args.kwargs["view"], restored):
            self.assertTrue(card_text(view)[2].startswith(f"{saved} **5人**"))

    async def test_only_visible_external_emoji_are_saved(self) -> None:
        """標準・サーバー内・4種類目・4件目以降の見本にはアプリの枠を使わない。"""
        custom = discord.PartialEmoji(name="apple", id=123456789012345678)
        local = MagicMock(spec=discord.Emoji)
        local.__str__.return_value = "<:orange:123456789012345679>"
        messages = [message() for _ in range(4)]
        messages[0].reactions = [
            reaction(local, 2, 3, 4, 5, 6),
            reaction("👍", 2, 3),
            reaction("🍎", 3, 4),
            reaction(custom, 1, 2),
        ]
        messages[-1].reactions = [reaction(custom, 2, 3, 4, 5, 6)]
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = messages
        job = Scan("preview")
        await job.run(self.board, self.source, (0, 200))
        self.assertEqual(job.counts["候補"], 4)
        self.assertIn(str(local), card_text(job.samples[0])[2])
        self.bot.fetch_application_emojis.assert_not_called()
        self.bot.create_application_emoji.assert_not_called()

    async def test_unavailable_external_emoji_keeps_post(self) -> None:
        """元の画像が消えていても絵文字名と実人数を表示し、掲載を続ける。"""
        emoji = discord.PartialEmoji(name="apple", id=123456789012345678)
        self.msg.reactions = [reaction(emoji, 2, 3, 4, 5, 6)]
        error = discord.NotFound(Mock(status=404), "Missing")
        with (
            patch.object(discord.PartialEmoji, "read", side_effect=error),
            self.assertLogs("cogs.starboard.board", level="WARNING"),
        ):
            await self.board.refresh(10, 100)
        self.assertIn(":apple: **5人**", card_text(self.target.send.await_args.kwargs["view"])[2])
        self.bot.create_application_emoji.assert_not_called()

    async def test_access_and_environment(self) -> None:
        """掲載先にしか閲覧権限のない人がいれば拒否し、開発環境の書き込みも分離する。"""
        self.assertTrue(can_share(self.source, self.target))
        outsider = self.source.guild.members[0]
        self.source.permissions_for.side_effect = lambda member: Mock(view_channel=member is not outsider)
        self.assertFalse(can_share(self.source, self.target))
        with self.assertRaises(ArgumentError):
            await self.board.refresh(10, 100)
        self.target.send.assert_not_awaited()
        self.target.parent_id = 99
        self.assertFalse(self.board.allowed(self.target))
        with self.assertRaises(ArgumentError):
            await self.board.configure(self.source, self.target, enabled=True)
        self.store.configure.assert_not_awaited()

    async def test_pause_and_delete(self) -> None:
        """停止中は新規掲載をせず、元投稿の削除には追従する。"""
        await self.board.refresh(10, 100)
        await self.board.configure(self.source, self.target, enabled=False)
        await self.board.refresh(10, 101)
        self.target.send.assert_awaited_once()
        await self.board.refresh(10, 100, deleted=True)
        self.post.delete.assert_awaited_once()

    def make_reference_role(self) -> Mock:
        """指定したロールとPapyrusだけが履歴を読める状態にする。"""
        guild = self.source.guild
        role = Mock(spec=discord.Role, guild=guild, id=45, mention="<@&45>")
        guild.get_role.side_effect = {role.id: role}.get
        self.source.permissions_for.side_effect = lambda who: Mock(
            view_channel=True, read_message_history=who in (role, guild.me)
        )
        return role

    async def test_reference_role_replaces_only_audience_check(self) -> None:
        """全員判定で外れる投稿を掲載できても、Botの履歴権限や公開範囲の制限は必須。"""
        role = self.make_reference_role()
        self.assertFalse(can_share(self.source, self.target))
        await self.board.set_reference_role(role)
        self.store.set_reference_role.assert_awaited_once_with(1, 45)
        self.assertEqual(await self.board.refresh(10, 100), "新規")
        self.target.is_private.return_value = True
        self.assertFalse(can_share(self.source, self.target, role_id=role.id))
        self.target.is_private.return_value = False
        self.source.is_nsfw.return_value = True
        self.target.is_nsfw.return_value = False
        self.assertFalse(can_share(self.source, self.target, role_id=role.id))
        self.source.is_nsfw.return_value = False
        self.source.permissions_for.side_effect = lambda who: Mock(view_channel=True, read_message_history=who is role)
        self.assertFalse(can_share(self.source, self.target, role_id=role.id))
        self.assertEqual(await self.board.refresh(10, 100), "対象外")
        self.post.edit.assert_not_awaited()
        await self.board.set_reference_role(None)
        self.store.set_reference_role.assert_awaited_with(1, None)
        self.assertIsNone(self.board.role_id)

    async def test_reference_role_lost_while_rendering(self) -> None:
        """カードの準備中にロールが削除された場合も送信しない。"""
        await self.board.set_reference_role(self.make_reference_role())

        async def remove_role(message: discord.Message, top: ReactionSummary) -> discord.ui.LayoutView:
            self.source.guild.get_role.side_effect = lambda _: None
            return render_post(message, top)

        with patch.object(self.board, "render", side_effect=remove_role):
            self.assertEqual(await self.board.refresh(10, 100), "対象外")
        self.target.send.assert_not_awaited()

    async def test_reference_role_applies_to_all_scans_and_live_reactions(self) -> None:
        """基準ロールの権限を変更したら、各コマンドとリアルタイム判定に直ちに反映する。"""
        guild = self.source.guild
        role = self.make_reference_role()
        self.source.is_nsfw.return_value = False
        guild.channels = guild.text_channels = [self.source]
        guild.threads = []
        self.source.archived_threads.return_value = MagicMock()
        self.store.published.return_value = [(10, 100)]
        interaction = Mock(guild=guild, channel=self.target, user=Mock(spec=discord.Member))
        await self.board.set_reference_role(role)
        for granted in (True, False):
            role_rights = Mock(view_channel=True, read_message_history=granted)
            self.source.permissions_for.side_effect = lambda who, rights=role_rights: (
                rights if who is role else Mock(view_channel=True, read_message_history=who in (guild.me, interaction.user))
            )
            for job in (Scan("preview"), Scan("compare"), Scan("backfill"), Scan("sync")):
                sources = await server_sources(self.board, interaction, job, (0, 200))
                self.assertEqual(sources, [self.source] if granted else [])
                if not granted:
                    self.assertIn("公開範囲で除外 1か所", job.summary())
                    self.assertIn("/starboard role", job.summary())
        self.assertEqual(await self.board.refresh(10, 100), "対象外")
        self.source.fetch_message.assert_not_awaited()

    async def test_reference_role_command_and_missing_role(self) -> None:
        """設定を復元し、削除されたロールでは公開せず、管理者が明示的に解除できる。"""
        cog = object.__new__(Starboard)
        cog.board = self.board
        guild = self.source.guild
        role = Mock(spec=discord.Role, guild=guild, id=45, mention="<@&45>")
        guild.get_role.return_value = role
        interaction = Mock(guild=guild, response=AsyncMock(), edit_original_response=AsyncMock())
        action = AsyncMock(wraps=Starboard.reference_role.callback)
        await action(cog, interaction, role)
        self.assertIn(role.mention, interaction.edit_original_response.await_args.kwargs["content"])
        await action(cog, interaction)
        self.store.set_reference_role.assert_awaited_once_with(1, 45)
        with self.assertRaises(ArgumentError):
            await action(cog, interaction, role, reset=True)
        with self.assertRaises(ArgumentError):
            await self.board.set_reference_role(Mock(guild=Mock(id=999)))
        self.store.initialize.return_value = (self.board.routes, set(), role.id, None)
        self.board.role_id = None
        await cog.cog_load()
        self.assertEqual(self.board.role_id, role.id)
        guild.get_role.return_value = None
        with self.assertRaises(ArgumentError):
            await cog.check_scan(interaction, None, Scan("preview"))
        self.assertEqual(await self.board.refresh(10, 100), "対象外")
        self.target.send.assert_not_awaited()
        await action(cog, interaction, reset=True)
        self.assertIsNone(self.board.role_id)
        self.assertEqual(await self.board.refresh(10, 100), "新規")

    async def test_server_route_exclusions_and_deletion(self) -> None:
        """新しいスレッドを自動で扱い、親・子の除外を個別に維持する。"""
        await self.board.configure(None, self.target, enabled=True)
        thread = Mock(spec=discord.Thread, id=12, parent_id=10, guild=self.source.guild)
        thread.parent = self.source
        thread.is_private.return_value = False
        self.msg.channel = thread
        thread.fetch_message = AsyncMock(return_value=self.msg)
        self.bot.get_channel.side_effect = {10: self.source, 11: self.target, 12: thread}.get
        self.assertFalse(self.board.accepts_event(2, thread.id))
        self.assertFalse(self.board.accepts_event(1, self.target.id))
        self.assertTrue(self.board.accepts_event(1, thread.id))
        self.assertEqual(await self.board.refresh(thread.id, 100), "新規")
        await self.board.set_excluded(self.source, excluded=True)
        self.store.set_excluded.assert_awaited_once_with(10, excluded=True)
        self.assertFalse(self.board.accepts_event(1, thread.id))
        self.assertTrue(self.board.accepts_event(1, thread.id, deleted=True))
        self.assertEqual(await self.board.refresh(thread.id, 100), "対象外")
        self.post.edit.assert_not_called()
        self.assertEqual(await self.board.refresh(thread.id, 100, deleted=True), "取り下げ")
        self.post.delete.assert_awaited_once()
        await self.board.set_excluded(thread, excluded=True)
        await self.board.set_excluded(self.source, excluded=False)
        self.assertTrue(self.board.excluded(thread))
        self.assertFalse(self.board.excluded(self.source))
        await self.board.set_excluded(thread, excluded=False)
        self.assertFalse(self.board.excluded(thread))
        await self.board.configure(None, self.target, enabled=False)
        self.assertEqual(await self.board.refresh(10, 101), "停止中")
        self.assertEqual(await self.board.refresh(thread.id, 102), "停止中")

    async def test_server_history_is_ordered_across_channels(self) -> None:
        """複数の履歴で見本の先頭3件、掲載順、再開IDの基準を共有する。"""
        other = Mock(spec=discord.TextChannel, id=12)
        for source, ids in [(self.source, [102, 103]), (other, [101, 104])]:
            messages = []
            for mid in ids:
                msg = message()
                msg.id = mid
                msg.clean_content = str(mid)
                msg.channel = source
                messages.append(msg)
            source.history.return_value = MagicMock()
            source.history.return_value.__aiter__.return_value = messages
        sources: list[discord.TextChannel | discord.Thread] = [self.source, other]
        job = Scan("preview")
        await job.run(self.board, sources, (0, 200))
        self.assertEqual(job.counts["候補"], 4)
        self.assertEqual([card_text(v)[0] for v in job.samples], ["**101**", "**102**", "**103**"])
        with patch.object(self.board, "refresh", return_value="新規") as refresh:
            await Scan("backfill").run(self.board, sources, (0, 200))
            self.assertEqual([call.args for call in refresh.await_args_list], [(12, 101), (10, 102), (10, 103), (12, 104)])
        short = Scan("preview")
        with patch("cogs.starboard.history.SCAN_SECONDS", 0):
            await short.run(self.board, sources, (0, 200))
        self.assertEqual(short.resume, 101)

    async def test_server_scope_permissions_and_archive(self) -> None:
        """公開スレッドの重複・非公開・掲載先・権限不足・除外を区別する。"""
        await self.board.configure(None, self.target, enabled=True)
        guild = self.source.guild
        self.source.is_nsfw.return_value = False
        self.target.is_nsfw.return_value = False
        threads = [Mock(spec=discord.Thread, id=i, parent_id=10, guild=guild, archive_timestamp=None) for i in range(12, 17)]
        active, archived, private, hidden, excluded = threads
        for thread in threads:
            thread.parent = self.source
            thread.is_nsfw.return_value = False
            thread.is_private.return_value = thread is private
        hidden.permissions_for.return_value.view_channel = False
        await self.board.set_excluded(excluded, excluded=True)
        guild.text_channels = guild.channels = [self.source]
        guild.threads = [active, private, hidden, self.target, excluded]
        self.source.archived_threads.return_value = MagicMock()
        self.source.archived_threads.return_value.__aiter__.return_value = [archived, active]
        interaction = Mock(guild=guild, channel=self.target, user=Mock(spec=discord.Member))
        job = Scan("backfill")
        sources = await server_sources(self.board, interaction, job, (0, 200))
        self.assertEqual({s.id for s in sources}, {10, 12, 13})
        self.assertEqual(job.source_count, 3)
        await self.board.set_excluded(self.source, excluded=True)
        self.assertEqual(await server_sources(self.board, interaction, Scan("preview"), (0, 200)), [])
        self.source.archived_threads.assert_called_once()

    async def test_server_sync_only_uses_published_channels(self) -> None:
        """全体の再同期では履歴を列挙せず、除外済みの掲載は変更しない。"""
        await self.board.configure(None, self.target, enabled=True)
        self.store.published.return_value = [(10, 100), (12, 101)]
        self.board.exclusions.add(12)
        interaction = Mock(guild=self.source.guild, channel=self.target, user=Mock(spec=discord.Member))
        job = Scan("sync")
        sources = await server_sources(self.board, interaction, job, (0, 200))
        with patch.object(self.board, "refresh", return_value="更新") as refresh:
            await job.run(self.board, sources, (0, 200))
            refresh.assert_awaited_once_with(10, 100, existing=True, target_id=None)
        self.store.published.assert_awaited_once_with(None, 0, 200)
        self.source.history.assert_not_called()

    def test_optional_source_for_server_commands(self) -> None:
        """全体操作は引数なしで実行でき、除外設定には対象の指定が必要。"""
        for command in (
            Starboard.configure,
            Starboard.pause,
            Starboard.preview,
            Starboard.compare,
            Starboard.backfill,
            Starboard.sync,
        ):
            self.assertFalse(any(p.required for p in command.parameters))
        for command in (Starboard.exclude, Starboard.include):
            self.assertTrue(command.parameters[0].required)

    async def test_history_preview_backfill_and_sync(self) -> None:
        """プレビューは書き込みなしで確認でき、再実行しても重複しない。"""
        other = message()
        other.id = 101
        other.reactions = [reaction("😂", 2, 3, 4, 5, burst=(2,)), reaction("👏", 2, 3)]
        self.source.fetch_message.side_effect = {100: self.msg, 101: other}.__getitem__
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg, other]
        span = (0, 200)
        preview = Scan("preview")
        await preview.run(self.board, self.source, span)
        self.assertEqual(preview.counts["候補"], 1)
        self.assertEqual(card_text(preview.samples[0])[0], f"**{self.msg.clean_content}**")
        self.assertIn("😂🍎 **5人**", card_text(preview.samples[0])[2])
        self.target.send.assert_not_awaited()
        self.store.record.assert_not_awaited()
        for _ in range(2):
            await Scan("backfill").run(self.board, self.source, span)
        self.target.send.assert_awaited_once()
        self.store.published.return_value = [(10, 100)]
        self.source.fetch_message.side_effect = discord.NotFound(Mock(status=404), "Unknown Message")
        await Scan("sync").run(self.board, self.source, span)
        self.post.delete.assert_awaited_once()
        with patch("cogs.starboard.history.monotonic", side_effect=[0, 800]):
            await preview.run(self.board, self.source, span)
        self.assertEqual(preview.resume, 100)

    async def test_threshold_command_and_restore(self) -> None:
        """必要人数の確認は読み取り専用で、設定を復元し、集計中の変更は拒否する。"""
        cog = object.__new__(Starboard)
        cog.board = self.board
        cog.scan_lock = asyncio.Lock()
        interaction = Mock(response=AsyncMock(), edit_original_response=AsyncMock())
        action = AsyncMock(wraps=Starboard.threshold.callback)
        await action(cog, interaction)
        self.assertIn("5人以上", interaction.response.send_message.await_args.args[0])
        self.store.set_threshold.assert_not_awaited()
        with self.assertRaises(ArgumentError):
            await self.board.set_threshold(0)
        await action(cog, interaction, 4)
        self.store.set_threshold.assert_awaited_once_with(1, 4)
        self.assertEqual(self.board.threshold, 4)
        async with cog.scan_lock:
            with self.assertRaises(ArgumentError):
                await action(cog, interaction, 6)
        self.store.initialize.return_value = (self.board.routes, set(), None, 6)
        await cog.cog_load()
        self.assertEqual(self.board.threshold, 6)
        self.store.record.assert_not_awaited()

    async def test_threshold_applies_to_all_modes(self) -> None:
        """新規掲載・差分・見本・再同期は全てサーバーの必要人数を使う。"""
        self.msg.reactions = [reaction("👍", 2, 3), reaction("✨", 4, 5)]
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg]
        await self.board.set_threshold(4)
        for job in (Scan("preview"), Scan("compare")):
            await job.run(self.board, self.source, (0, 200))
            self.assertEqual(job.counts["候補"], 1)
        await Scan("backfill").run(self.board, self.source, (0, 200))
        self.target.send.assert_awaited_once()
        self.assertEqual(await self.board.refresh(10, 100), "更新")
        await self.board.set_threshold(5)
        self.post.delete.assert_not_awaited()
        self.store.published.return_value = [(10, 100)]
        await Scan("sync").run(self.board, self.source, (0, 200))
        self.post.delete.assert_awaited_once()
        await self.board.set_threshold(1)
        self.msg.reactions = [reaction("👍", 1, 0)]
        self.assertEqual(await self.board.refresh(10, 100), "対象外")
        self.msg.reactions = [reaction("👍", 2)]
        self.assertEqual(await self.board.refresh(10, 100), "新規")

    async def test_rebuild_plan_preserves_ordered_prefix(self) -> None:
        """実行前はIDだけを照合し、候補の欠落や後続期間の掲載があれば止める。"""
        self.store.cards.return_value = {(10, 90): 20, (10, 100): 21, (10, 103): 22}
        self.store.pending_cards.return_value = set()
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg]
        job = Scan("rebuild")
        await job.run(self.board, self.source, (95, 200))
        self.assertEqual(job.candidates, [(10, 100)])
        with self.assertRaises(ArgumentError):
            await plan_rebuild(self.board, 11, job, (95, 200))
        job.candidates.extend([(10, 103), (10, 101)])
        plan = await plan_rebuild(self.board, 11, job, (95, 200))
        self.assertEqual(plan.keep, 1)
        self.assertEqual(plan.previous, {22})
        self.assertEqual(plan.candidates, ((10, 100), (10, 101), (10, 103)))
        with self.assertRaises(ArgumentError):
            await plan_rebuild(self.board, 11, job, (95, 103))
        job.timed_out = True
        with self.assertRaises(ArgumentError):
            await plan_rebuild(self.board, 11, job, (95, 200))
        self.target.send.assert_not_awaited()
        self.post.delete.assert_not_awaited()

    async def test_rebuild_replaces_after_delivery(self) -> None:
        """作成後に一括切替し、登録済みの自分のカードだけを削除する。"""
        self.store.cards.return_value = {(10, 100): 21, (10, 103): 22}
        self.store.pending_cards.side_effect = [{30}, {22, 30, 31}]
        job = Scan("rebuild", candidates=[(10, 100), (10, 101), (10, 103)])
        plan = await plan_rebuild(self.board, 11, job, (0, 200))
        self.target.send.side_effect = [AsyncMock(id=41), AsyncMock(id=42)]
        self.source.is_nsfw.return_value = False
        interaction = Mock(user=Mock(spec=discord.Member), channel=self.target)
        old = AsyncMock(author=self.bot.user, webhook_id=None)
        foreign = AsyncMock(author=Mock(id=999), webhook_id=None)
        self.target.fetch_message = AsyncMock(side_effect=[old, foreign])
        remaining = await apply_plan(self.board, interaction, plan)
        self.assertEqual(remaining, 1)
        self.post.edit.assert_awaited_once()
        self.assertEqual(self.store.stage_card.await_count, 2)
        self.store.switch_cards.assert_awaited_once_with(11, {(10, 101): 41, (10, 103): 42}, {22})
        old.delete.assert_awaited_once()
        foreign.delete.assert_not_awaited()
        self.store.forget_card.assert_awaited_once_with(22)

    async def test_rebuild_interrupted_preserves_old_posts(self) -> None:
        """投稿失敗で既存の対応を変えず、一時カードだけを片付ける。"""
        self.store.cards.return_value = {(10, 103): 22}
        self.store.pending_cards.side_effect = [set(), {41}]
        job = Scan("rebuild", candidates=[(10, 101), (10, 103)])
        plan = await plan_rebuild(self.board, 11, job, (0, 200))
        self.source.is_nsfw.return_value = False
        interaction = Mock(user=Mock(spec=discord.Member), channel=self.target)
        self.target.send.side_effect = [AsyncMock(id=41), RuntimeError("send failed")]
        self.target.fetch_message = AsyncMock(return_value=AsyncMock(author=self.bot.user, webhook_id=None))
        with self.assertRaises(RuntimeError):
            await apply_plan(self.board, interaction, plan)
        self.store.switch_cards.assert_not_awaited()
        self.target.fetch_message.assert_awaited_once_with(41)
        self.store.forget_card.assert_awaited_once_with(41)
        self.post.delete.assert_not_awaited()

    async def test_rebuild_requires_confirmation_and_same_state(self) -> None:
        """他人の操作と設定変更後の確認を拒否する。"""
        self.board.routes[1] = self.board.routes[10]
        self.store.cards.return_value = {(10, 103): 22}
        self.store.pending_cards.return_value = set()
        job = Scan("rebuild", candidates=[(10, 101), (10, 103)])
        plan = await plan_rebuild(self.board, 11, job, (0, 200))
        cog = object.__new__(Starboard)
        cog.board = self.board
        cog.scan_lock = asyncio.Lock()
        view = RebuildView(cog, 42, job, plan)
        interaction = Mock(channel_id=11, user=Mock(id=7), response=AsyncMock())
        await view.confirm.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertFalse(view.used)
        await self.board.set_threshold(6)
        with self.assertRaises(ArgumentError):
            await view.execute(interaction)
        self.target.send.assert_not_awaited()

    async def test_compare_only_samples_additions(self) -> None:
        """掲載記録との差分を集計し、掲載も取り下げも行わない。"""
        other = message()
        other.id = 101
        other.clean_content = "新規候補"
        other.reactions = [reaction("👍", 2, 3, 4), reaction("✨", 4, 5, 6)]
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg, other]
        self.store.published.return_value = [(10, 100), (10, 102), (12, 103)]
        job = Scan("compare", target_id=11)
        await job.prepare_comparison(self.board, 10, (0, 200))
        await job.run(self.board, self.source, (0, 200))
        self.assertEqual(job.unmatched, {102})
        self.assertEqual(job.counts["継続"], 1)
        self.assertEqual(job.counts["新規候補"], 1)
        self.assertIn("既掲載で候補にないもの 1件", job.final_summary())
        self.assertEqual([card_text(v)[0] for v in job.samples], ["**新規候補**"])
        self.target.send.assert_not_awaited()
        self.store.record.assert_not_awaited()
        job.timed_out = True
        self.assertIn("未完了", job.final_summary())

    async def test_private_preview_matches_live_posts(self) -> None:
        """各候補を本人限定で1件ずつ表示し、掲載時と同じカード内で本文の下に反応を置く。"""
        cog = object.__new__(Starboard)
        cog.board = self.board
        cog.scan_lock = asyncio.Lock()
        self.source.is_nsfw.return_value = False
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg, message()]
        interaction = Mock(user=Mock(spec=discord.Member), response=AsyncMock(), followup=AsyncMock())
        interaction.edit_original_response = AsyncMock()
        await cog.scan(interaction, self.source, Scan("preview"), (0, 200))
        initial = interaction.response.send_message.await_args.kwargs
        self.assertTrue(initial["ephemeral"])
        self.assertIn("処理中", initial["content"])
        self.assertNotIn("処理中", interaction.edit_original_response.await_args_list[-1].kwargs["content"])
        self.assertEqual(interaction.followup.send.await_count, 2)
        self.target.send.assert_not_awaited()
        await self.board.refresh(10, 100)
        actual = self.target.send.await_args
        for sample in interaction.followup.send.await_args_list:
            self.assertTrue(sample.kwargs["ephemeral"])
            self.assertFalse(sample.args or actual.args)
            self.assertNotIn("content", sample.kwargs)
            self.assertNotIn("content", actual.kwargs)
            self.assertEqual(sample.kwargs["file"].filename, "divider.png")
            self.assertEqual(sample.kwargs["view"].to_components(), actual.kwargs["view"].to_components())

    async def test_preview_order_and_concurrency(self) -> None:
        """先頭の判定が最後に完了しても、見本・確認位置は元の順で確定する。"""
        messages = [message() for _ in range(6)]
        for mid, msg in enumerate(messages, 100):
            msg.id = mid
            msg.clean_content = str(mid)
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = messages
        started = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0

        async def check(msg: discord.Message, _threshold: int) -> ReactionSummary:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == REACTION_CONCURRENCY:
                started.set()
            await release.wait()
            if msg.id == messages[0].id:
                await asyncio.sleep(0)
            active -= 1
            return ReactionSummary(("😂",), 5)

        job = Scan("preview")
        with patch("cogs.starboard.history.summarize_reactions", check):
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                group.create_task(job.run(self.board, self.source, (0, 200)))
                await started.wait()
                self.assertEqual(job.checked, 0)
                release.set()
        self.assertEqual(peak, REACTION_CONCURRENCY)
        self.assertEqual(job.counts["候補"], 6)
        self.assertEqual([card_text(view)[0] for view in job.samples], ["**100**", "**101**", "**102**"])

    async def test_preview_streams_samples_and_progress(self) -> None:
        """次ページが未取得の間にも見本が届き、進捗には確認済みの日時だけが出る。"""
        cog = object.__new__(Starboard)
        cog.board = self.board
        cog.scan_lock = asyncio.Lock()
        self.source.is_nsfw.return_value = False
        interaction = Mock(user=Mock(spec=discord.Member), response=AsyncMock(), followup=AsyncMock())
        done = asyncio.Event()
        self.msg.id = discord.utils.time_snowflake(self.msg.created_at)

        async def edit(*, content: str, allowed_mentions: discord.AllowedMentions) -> None:
            self.assertFalse(allowed_mentions.everyone)
            if "確認 1件" in content and "処理中" in content:
                interaction.followup.send.assert_awaited_once()
                self.assertIn("候補 1件", content)
                self.assertIn("2026-01-01 09:00 JST", content)
                done.set()

        async def history() -> AsyncIterator[discord.Message]:
            yield self.msg
            await done.wait()
            yield message()

        self.source.history.return_value = history()
        interaction.edit_original_response = AsyncMock(side_effect=edit)
        with patch("cogs.starboard.starboard.PROGRESS_SECONDS", 0.01):
            async with asyncio.timeout(2):
                await cog.scan(interaction, self.source, Scan("preview"), (0, self.msg.id + 1))
        self.assertEqual(interaction.followup.send.await_count, 2)
        self.assertIn("確認 2件", interaction.edit_original_response.await_args_list[-1].kwargs["content"])
        self.assertFalse(cog.scan_lock.locked())

    async def test_timeout_discards_prefetched_results(self) -> None:
        """制限時間を過ぎたら判定中の投稿をキャンセルし、次回の確認対象に残す。"""
        second = message()
        second.id = 101
        self.source.history.return_value = MagicMock()
        self.source.history.return_value.__aiter__.return_value = [self.msg, second]
        pending = asyncio.Event()
        stopped = asyncio.Event()

        async def check(msg: discord.Message, _threshold: int) -> ReactionSummary:
            if msg.id == second.id:
                pending.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            await pending.wait()
            return ReactionSummary(("😂",), 5)

        job = Scan("preview")
        with patch("cogs.starboard.history.summarize_reactions", check), patch("cogs.starboard.history.SCAN_SECONDS", 0):
            async with asyncio.timeout(2):
                await job.run(self.board, self.source, (0, 200))
        self.assertTrue(stopped.is_set())
        self.assertEqual(job.checked, 1)
        self.assertEqual(job.resume, 100)

    async def test_history_failure_preserves_completed_page(self) -> None:
        """次ページの取得が失敗しても、それまでの結果と再開位置は残す。"""

        async def history() -> AsyncIterator[discord.Message]:
            yield self.msg
            raise discord.HTTPException(Mock(status=503), "Unavailable")

        self.source.history.return_value = history()
        job = Scan("preview")
        with self.assertLogs("cogs.starboard.history", level="WARNING"):
            await job.run(self.board, self.source, (0, 200))
        self.assertIn("候補 1件", job.summary())
        self.assertIn("履歴の取得に失敗", job.summary())
        self.assertEqual(job.resume, self.msg.id)

    async def test_backfill_reads_ahead_but_publishes_in_order(self) -> None:
        """最初の掲載待ちの間に次ページを取得しても、掲載処理は重ならない。"""
        publishing = asyncio.Event()
        loaded = asyncio.Event()
        second = message()
        second.id = self.msg.id + 1
        order = []

        async def history() -> AsyncIterator[discord.Message]:
            yield self.msg
            await publishing.wait()
            yield second
            loaded.set()

        async def refresh(source_id: int, message_id: int, *, existing: bool, target_id: int | None) -> str:
            self.assertIsNone(target_id)
            self.assertEqual(source_id, self.source.id)
            self.assertFalse(existing)
            if message_id == self.msg.id:
                publishing.set()
                await loaded.wait()
            order.append(message_id)
            return "新規"

        self.source.history.return_value = history()
        job = Scan("backfill")
        with patch.object(self.board, "refresh", refresh):
            async with asyncio.timeout(2):
                await job.run(self.board, self.source, (0, 200))
        self.assertEqual(order, [self.msg.id, second.id])
        self.assertEqual(job.counts["新規"], 2)
