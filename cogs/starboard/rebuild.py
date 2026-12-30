"""掲載先のカードを、元の投稿日時順に並べ直す。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING

import discord

from core.exception import ArgumentError

from .board import validate_pair
from .posts import divider_file, summarize_reactions
from .sources import accessible

if TYPE_CHECKING:
    from .board import Board
    from .history import Scan
    from .posts import Channel
    from .starboard import Starboard

logger = getLogger(__name__)
type Key = tuple[int, int]


@dataclass(frozen=True)
class Plan:
    """確認画面と実行時に照合する掲載順・設定のスナップショット。"""

    target_id: int
    span: tuple[int, int]
    threshold: int
    role_id: int | None
    existing: dict[Key, int]
    pending: set[int]
    candidates: tuple[Key, ...]
    keep: int

    @property
    def previous(self) -> set[int]:
        """並びが変わる位置以降の旧カードだけを返す。"""
        return set(list(self.existing.values())[self.keep :])

    def describe(self) -> str:
        """実行前に削除と追加の範囲を伝える。"""
        return (
            f"先頭 {self.keep}件をその場で更新 / 新規 {len(self.candidates) - len(self.existing)}件 / "
            f"再掲載 {len(self.previous)}件 / 前回の整理待ち {len(self.pending)}件\n"
            "確認後に元投稿の日時順で掲載し、差し替えた旧カードと整理待ちのカードを削除します。"
            "削除したカードへのリンクやリアクションは引き継げません。通常の投稿は残ります。"
        )


async def plan_rebuild(board: Board, target_id: int, job: Scan, span: tuple[int, int]) -> Plan:
    """中断・取得失敗・既掲載分の欠落があれば、削除を伴う計画を作らない。"""
    if job.timed_out or job.resume or job.history_failed or job.skipped or job.counts["失敗"]:
        error = "全件を確認できませんでした。再構築は行いません。"
        raise ArgumentError(error)
    after, before = span
    existing = {}
    for key, pid in (await board.store.cards()).items():
        route = board.route_for(*key)
        if route and route.target_id == target_id and key[1] > after:
            existing[key] = pid
    if any(mid >= before for _, mid in existing):
        error = "指定期間より後にも掲載があります。終了日を延ばしてください。"
        raise ArgumentError(error)
    candidates = tuple(sorted(set(job.candidates), key=lambda key: key[1]))
    missing = existing.keys() - set(candidates)
    if missing:
        error = f"既掲載の{len(missing)}件が候補にありません。compare で確認してください。再構築は行いません。"
        raise ArgumentError(error)
    keep = 0
    for old, new in zip(existing, candidates, strict=False):
        if old != new:
            break
        keep += 1
    pending = await board.store.pending_cards(target_id)
    return Plan(target_id, span, board.threshold, board.role_id, existing, pending, candidates, keep)


async def clean_cards(board: Board, target: Channel, ids: set[int]) -> int:
    """切替済みの不要なBot投稿を回収する。失敗分は次回も照合できるよう残す。"""
    remaining = 0
    for pid in sorted(ids & await board.store.pending_cards(target.id)):
        try:
            with suppress(discord.NotFound):
                card = await target.fetch_message(pid)
                if not board.bot.user or card.author.id != board.bot.user.id or card.webhook_id:
                    remaining += 1
                    continue
                await card.delete()
            await board.store.forget_card(pid)
        except discord.HTTPException:
            remaining += 1
            logger.warning("Could not remove superseded card %s", pid, exc_info=True)
    return remaining


async def make_card(board: Board, interaction: discord.Interaction, target: Channel, key: Key) -> discord.ui.LayoutView:
    """確認後の権限・掲載条件を元投稿ごとに再検証する。"""
    sid, mid = key
    route = board.route_for(sid, mid)
    source = await board.channel(sid)
    if not route or not route.enabled or route.target_id != target.id or not accessible(source, interaction, board):
        error = "掲載設定または閲覧権限が変更されました。"
        raise ArgumentError(error)
    validate_pair(source, target, role_id=board.role_id)
    msg = await source.fetch_message(mid)
    summary = await summarize_reactions(msg, board.threshold)
    if summary is None:
        error = "候補のリアクションが変わりました。再度確認してください。"
        raise ArgumentError(error)
    view = await board.render(msg, summary)
    validate_pair(source, target, role_id=board.role_id)
    return view


async def apply_plan(board: Board, interaction: discord.Interaction, plan: Plan) -> int:
    """新規投稿を先に揃え、旧カードの削除はDB切替後に限定する。"""
    target = await board.channel(plan.target_id)
    staged: dict[Key, int] = {}
    try:
        for index, key in enumerate(plan.candidates):
            view = await make_card(board, interaction, target, key)
            mentions = discord.AllowedMentions.none()
            if index < plan.keep:
                card = target.get_partial_message(plan.existing[key])
                await card.edit(content=None, embed=None, view=view, attachments=[divider_file()], allowed_mentions=mentions)
                continue
            post = await target.send(view=view, file=divider_file(), allowed_mentions=mentions, silent=True)
            board.bot.dispatch("exclude_from_long_term_memory", post)
            try:
                await board.store.stage_card(target.id, post.id)
            except Exception:
                await post.delete()
                raise
            staged[key] = post.id
        if staged:
            await board.store.switch_cards(target.id, staged, plan.previous)
    except (Exception, asyncio.CancelledError):
        await clean_cards(board, target, set(staged.values()))
        raise
    return await clean_cards(board, target, plan.previous | plan.pending)


class RebuildView(discord.ui.View):
    """集計した管理者だけが5分間、一度だけ再掲載を確定できる。"""

    def __init__(self, cog: Starboard, owner: int, job: Scan, plan: Plan) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.owner = owner
        self.job = job
        self.plan = plan
        self.used = False

    async def execute(self, interaction: discord.Interaction) -> str:
        """掲載中は設定とリアルタイム更新を待たせ、確認時の内容が変わったら止める。"""
        board = self.cog.board
        async with board.settings_lock, AsyncExitStack() as stack:
            for lock in list(board.locks.values()):
                await stack.enter_async_context(lock)
            await self.cog.check_scan(interaction, None, self.job)
            if await plan_rebuild(board, self.plan.target_id, self.job, self.plan.span) != self.plan:
                error = "設定や掲載内容が変わりました。再度 rebuild を実行してください。"
                raise ArgumentError(error)
            remaining = await apply_plan(board, interaction, self.plan)
        return f"元投稿の日時順に{len(self.plan.candidates)}件を掲載しました。整理待ち {remaining}件。"

    @discord.ui.button(label="日付順に再掲載して旧カードを削除", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """本人・管理者・掲載先を改めて確認してから実行する。"""
        if interaction.user.id != self.owner or interaction.channel_id != self.plan.target_id or self.used:
            await interaction.response.send_message("この確認ボタンは使用できません。", ephemeral=True)
            return
        if not await self.cog.interaction_check(interaction):
            return
        if self.cog.scan_lock.locked():
            await interaction.response.send_message("別の集計の終了後に再度押してください。", ephemeral=True)
            return
        self.used = True
        self.stop()
        async with self.cog.scan_lock:
            await interaction.response.edit_message(content="再掲載中です。", view=None)
            try:
                result = await self.execute(interaction)
            except ArgumentError as exc:
                result = str(exc)
            except Exception:
                logger.exception("Starboard rebuild failed")
                result = "再構築が中断されました。掲載状況を確認し、再度 rebuild を実行してください。"
            await interaction.edit_original_response(content=result)
