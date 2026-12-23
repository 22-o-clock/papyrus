"""殿堂入りに使える履歴を、実行者・Bot・掲載先の権限から選ぶ。"""

from __future__ import annotations

import asyncio
from logging import getLogger
from typing import TYPE_CHECKING

import discord

from .history import HISTORY_CONCURRENCY
from .posts import can_share, readable, role_can_read

if TYPE_CHECKING:
    from collections.abc import Callable

    from .board import Board
    from .history import Scan
    from .posts import Channel

logger = getLogger(__name__)


def accessible(source: Channel | discord.ForumChannel, interaction: discord.Interaction, board: Board) -> bool:
    """実行者とBotの両方が読める場所に限り、年齢制限と非公開スレッドを考慮する。"""
    return (
        source.guild.id == board.guild_id
        and not board.excluded(source)
        and not (isinstance(source, discord.Thread) and (source.is_private() or source.parent is None))
        and (
            not source.is_nsfw()
            or (isinstance(interaction.channel, discord.TextChannel | discord.Thread) and interaction.channel.is_nsfw())
        )
        and isinstance(interaction.user, discord.Member)
        and readable(source, interaction.user)
        and readable(source, source.guild.me)
    )


async def server_sources(board: Board, interaction: discord.Interaction, job: Scan, span: tuple[int, int]) -> list[Channel]:
    """新しい場所も毎回列挙する。再同期は掲載記録がある場所だけを解決する。"""
    guild = interaction.guild
    target = interaction.channel
    if guild is None or not isinstance(target, discord.TextChannel | discord.Thread):
        return []
    preview = job.mode == "preview"
    found: list[Channel] = []

    def eligible(place: Channel | discord.ForumChannel) -> bool:
        """開発用の本人限定プレビューだけは通常チャンネルも参照できる。"""
        return (board.allowed(place) or (preview and board.runtime.is_debug)) and accessible(place, interaction, board)

    if job.mode == "sync":
        places = await published_sources(board, job, target, span)
    else:
        places = await histories(guild, job, span, eligible)
    for place in {p.id: p for p in places}.values():
        if not eligible(place):
            continue
        route = board.route_for(place.id)
        if not preview and (not route or not route.enabled or route.target_id != target.id):
            continue
        check_target = not preview or (route is not None and route.target_id == target.id)
        permitted = can_share(place, target, role_id=board.role_id) if check_target else role_can_read(place, board.role_id)
        if not permitted:
            job.denied += 1
            continue
        found.append(place)
    job.source_count = len(found)
    return found


async def published_sources(board: Board, job: Scan, target: Channel, span: tuple[int, int]) -> list[Channel]:
    """掲載履歴を使ってアーカイブ済みの元投稿も再同期する。"""
    job.published = await board.store.published(None, *span)
    places: list[Channel] = []
    for sid in dict.fromkeys(sid for sid, _ in job.published):
        route = board.route_for(sid)
        if not route or not route.enabled or route.target_id != target.id or sid in board.exclusions:
            continue
        try:
            source = board.bot.get_channel(sid) or await board.bot.fetch_channel(sid)
        except discord.HTTPException:
            job.skipped += 1
            continue
        if isinstance(source, discord.TextChannel | discord.Thread):
            places.append(source)
    return places


async def histories(
    guild: discord.Guild, job: Scan, span: tuple[int, int], eligible: Callable[[Channel | discord.ForumChannel], bool]
) -> list[Channel]:
    """テキスト系チャンネルと公開スレッドを、対象期間に重なるアーカイブまで含めて集める。"""
    places: list[Channel] = [*guild.text_channels, *guild.threads]
    slots = asyncio.Semaphore(HISTORY_CONCURRENCY)
    after, before = span

    async def archived(parent: discord.TextChannel | discord.ForumChannel) -> None:
        async with slots:
            try:
                async for thread in parent.archived_threads(limit=None):
                    if thread.archive_timestamp and discord.utils.time_snowflake(thread.archive_timestamp, high=True) < after:
                        break
                    if thread.id < before:
                        places.append(thread)
            except discord.HTTPException:
                job.skipped += 1
                logger.warning("Could not list archived threads for %s", parent.id, exc_info=True)

    async with asyncio.TaskGroup() as group:
        for parent in guild.channels:
            if isinstance(parent, discord.TextChannel | discord.ForumChannel) and eligible(parent):
                group.create_task(archived(parent))
    return places
