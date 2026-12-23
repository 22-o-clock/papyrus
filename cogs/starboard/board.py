"""Discordの最新状態をもとに掲載・更新・取り下げを行う。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import suppress
from dataclasses import replace
from logging import getLogger
from typing import TYPE_CHECKING

import aiohttp
import discord

from core.exception import ArgumentError

from .database import Route
from .posts import DEFAULT_THRESHOLD, can_share, divider_file, render_post, summarize_reactions

if TYPE_CHECKING:
    from discord.ext import commands

    from core.runtime_environment import RuntimeEnvironment

    from .database import BoardStore
    from .posts import Channel, ReactionSummary

logger = getLogger(__name__)
APPLICATION_EMOJI_LIMIT = 2000


class Board:
    """履歴の取り込みとイベント処理で同じ掲載記録を共有する。"""

    def __init__(self, bot: commands.Bot, store: BoardStore, runtime: RuntimeEnvironment, guild_id: int) -> None:
        self.bot = bot
        self.store = store
        self.runtime = runtime
        self.guild_id = guild_id
        self.routes: dict[int, Route] = {}
        self.exclusions: set[int] = set()
        self.role_id: int | None = None
        self.threshold = DEFAULT_THRESHOLD
        self.settings_lock = asyncio.Lock()
        self.locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.emoji_lock = asyncio.Lock()
        self.app_emojis: dict[str, discord.Emoji] | None = None

    async def application_emoji(self, emoji: discord.PartialEmoji) -> str:
        """外部の絵文字を元のIDで識別し、再起動後もアプリに登録済みの画像を使う。"""
        name = f"starboard_{emoji.id}"
        async with self.emoji_lock:
            if self.app_emojis is None:
                self.app_emojis = {e.name: e for e in await self.bot.fetch_application_emojis()}
            if existing := self.app_emojis.get(name):
                return str(existing)
            if any(e.id == emoji.id for e in self.app_emojis.values()):
                return str(emoji)
            if len(self.app_emojis) >= APPLICATION_EMOJI_LIMIT:
                return f":{emoji.name}:"
            image = await emoji.read()
            created = await self.bot.create_application_emoji(name=name, image=image)
            self.app_emojis[name] = created
            return str(created)

    async def render(self, message: discord.Message, top: ReactionSummary) -> discord.ui.LayoutView:
        """掲載・見本に表示する上位の外部絵文字だけを解決する。"""
        labels = list(top.emojis)
        for reaction in message.reactions:
            emoji = reaction.emoji
            # 参加サーバーの絵文字は Emoji、それ以外のカスタム絵文字は PartialEmoji で届く。
            if not isinstance(emoji, discord.PartialEmoji) or not emoji.id or str(emoji) not in top.emojis:
                continue
            try:
                label = await self.application_emoji(emoji)
            except (discord.HTTPException, aiohttp.ClientError, OSError, ValueError):
                logger.warning("Could not prepare starboard emoji %s", emoji.id, exc_info=True)
                label = f":{emoji.name}:"
            labels[top.emojis.index(str(emoji))] = label
        return render_post(message, replace(top, emojis=tuple(labels)))

    def allowed(self, channel: Channel | discord.ForumChannel) -> bool:
        """開発環境ではテストチャンネルとその配下だけで掲載する。"""
        parent = channel.parent_id if isinstance(channel, discord.Thread) else channel.id
        return channel.guild.id == self.guild_id and self.runtime.should_process_chatbot_channel(parent)

    def route_for(self, source_id: int) -> Route | None:
        """個別の掲載先があれば優先し、新設された場所にも全体設定を適用する。"""
        return self.routes.get(source_id) or self.routes.get(self.guild_id)

    async def set_threshold(self, people: int) -> None:
        """サーバーの必要人数を保存し、次回の判定から使う。"""
        if people < 1:
            error = "必要人数は1人以上を指定してください。"
            raise ArgumentError(error)
        async with self.settings_lock:
            await self.store.set_threshold(self.guild_id, people)
            self.threshold = people

    async def set_reference_role(self, role: discord.Role | None) -> None:
        """サーバー全体の基準ロールを保存し、次の掲載判定から反映する。"""
        if role is not None and role.guild.id != self.guild_id:
            error = "このサーバーのロールを指定してください。"
            raise ArgumentError(error)
        role_id = role.id if role else None
        async with self.settings_lock:
            await self.store.set_reference_role(self.guild_id, role_id)
            self.role_id = role_id

    def excluded(self, channel: Channel | discord.ForumChannel) -> bool:
        """掲載先自身と、除外した親チャンネル配下のスレッドも対象外にする。"""
        ids = {channel.id}
        if isinstance(channel, discord.Thread):
            ids.add(channel.parent_id)
        return bool(ids & self.exclusions) or any(route.target_id in ids for route in self.routes.values())

    async def set_excluded(self, channel: Channel | discord.ForumChannel, *, excluded: bool) -> None:
        """除外リストだけを更新し、個別設定や既存の掲載は維持する。"""
        if channel.guild.id != self.guild_id or (self.runtime.is_production and not self.allowed(channel)):
            error = "この環境の対象外です。"
            raise ArgumentError(error)
        async with self.settings_lock:
            await self.store.set_excluded(channel.id, excluded=excluded)
            if excluded:
                self.exclusions.add(channel.id)
            else:
                self.exclusions.discard(channel.id)

    def accepts_event(self, guild_id: int | None, channel_id: int, *, deleted: bool = False) -> bool:
        """無関係なサーバーや環境のイベントではDBや履歴にアクセスしない。"""
        if guild_id != self.guild_id or not self.route_for(channel_id):
            return False
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            # キャッシュ外のスレッドは更新時に再解決する。
            return True
        if not isinstance(channel, discord.TextChannel | discord.Thread) or not self.allowed(channel):
            return False
        return deleted or not self.excluded(channel)

    async def channel(self, channel_id: int) -> Channel:
        """キャッシュ外のアーカイブ済みスレッドにも対応する。"""
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel | discord.Thread) or not self.allowed(channel):
            error = "この環境の対象外です。"
            raise ArgumentError(error)
        return channel

    async def configure(self, source: Channel | None, target: Channel, *, enabled: bool) -> None:
        """監視元を登録または停止する。既存の掲載履歴を別の場所に流用しない。"""
        key = source.id if source else self.guild_id
        async with self.settings_lock:
            current = self.route_for(key)
            if (source and not self.allowed(source)) or not self.allowed(target):
                error = "本番とテスト用チャンネルを分けて指定してください。"
                raise ArgumentError(error)
            if current and current.target_id != target.id:
                error = "別の掲載先が設定されています。設定済みの場所で実行してください。"
                raise ArgumentError(error)
            if not current and not enabled:
                error = "まだ設定されていません。"
                raise ArgumentError(error)
            if enabled:
                if source:
                    validate_pair(source, target, role_id=self.role_id)
                else:
                    validate_target(target)
            route = Route(source_id=key, target_id=target.id, enabled=enabled)
            await self.store.configure(route, server=source is None)
            if source is None:
                for other in self.routes.values():
                    if other.target_id == target.id:
                        other.enabled = enabled
            self.routes[key] = route

    async def refresh(self, source_id: int, message_id: int, *, deleted: bool = False, existing: bool = False) -> str:
        """リアクションの増減を差分加算せず、投稿を再取得して同じ掲載先へ反映する。"""
        if not self.route_for(source_id):
            return "対象外"
        # 再構築の切替中は新しい更新を待たせ、完了後に最新の状態を取得する。
        async with self.settings_lock:
            lock = self.locks[source_id]
        async with lock:
            route = self.route_for(source_id)
            if not route or (not route.enabled and not deleted):
                return "停止中"
            if source_id == route.target_id or (not deleted and source_id in self.exclusions):
                return "対象外"
            previous = await self.store.lookup(source_id, message_id)
            if (existing or deleted) and not previous:
                return "対象外"
            target = await self.channel(route.target_id)
            if deleted:
                return await self.withdraw(target, source_id, message_id, previous)
            return await self.update_post(target, source_id, message_id, previous)

    async def update_post(self, target: Channel, source_id: int, message_id: int, previous: int | None) -> str:
        """個別設定のない場所でも現在の権限・公開範囲を確認してから掲載する。"""
        source = self.bot.get_channel(source_id) or await self.bot.fetch_channel(source_id)
        if (
            not isinstance(source, discord.TextChannel | discord.Thread)
            or not self.allowed(source)
            or self.excluded(source)
            or (isinstance(source, discord.Thread) and (source.is_private() or source.parent is None))
        ):
            return "対象外"
        if (source_id not in self.routes or self.role_id is not None) and not can_share(source, target, role_id=self.role_id):
            return "対象外"
        try:
            message = await source.fetch_message(message_id)
        except discord.NotFound:
            message = None
        threshold = self.threshold
        top = await summarize_reactions(message, threshold) if message else None
        if threshold != self.threshold:
            return "対象外"
        if message and top:
            validate_pair(source, target, role_id=self.role_id)
            view = await self.render(message, top)
            # 外部絵文字の登録待ちに権限や基準ロールが変更される場合がある。
            if threshold != self.threshold or not can_share(source, target, role_id=self.role_id):
                return "対象外"
            return await self.publish(target, message, view, previous)
        return await self.withdraw(target, source_id, message_id, previous)

    async def withdraw(self, target: Channel, source_id: int, message_id: int, previous: int | None) -> str:
        """削除済みでも取り下げを完了させる。"""
        if not previous:
            return "対象外"
        with suppress(discord.NotFound):
            await target.get_partial_message(previous).delete()
        await self.store.record(source_id, message_id, None)
        return "取り下げ"

    async def publish(
        self, target: Channel, message: discord.Message, view: discord.ui.LayoutView, previous: int | None
    ) -> str:
        """掲載先が削除された場合は新規作成し、それ以外は同じ投稿を更新する。"""
        route = self.route_for(message.channel.id)
        if not route or not route.enabled or self.excluded(message.channel):
            return "停止中"
        mentions = discord.AllowedMentions.none()
        if previous:
            try:
                post = await target.get_partial_message(previous).edit(
                    content=None, embed=None, view=view, attachments=[divider_file()], allowed_mentions=mentions
                )
            except discord.NotFound:
                pass
            else:
                self.bot.dispatch("exclude_from_long_term_memory", post)
                return "更新"
        post = await target.send(view=view, file=divider_file(), allowed_mentions=mentions, silent=True)
        self.bot.dispatch("exclude_from_long_term_memory", post)
        try:
            await self.store.record(message.channel.id, message.id, post.id)
        except Exception:
            # DBに記録できない投稿が次の再試行で重複するのを防ぐ。
            await post.delete()
            raise
        return "新規"


def validate_pair(source: Channel, target: Channel, *, role_id: int | None = None) -> None:
    """設定時と送信直前に閲覧範囲とBotの権限を確認する。"""
    if not can_share(source, target, role_id=role_id):
        error = "掲載先は元の履歴を読める人だけが閲覧できる別のチャンネルか公開スレッドにしてください。"
        if role_id is not None:
            error = "基準ロールとBotの履歴閲覧権限、掲載先の公開範囲を確認してください。"
        raise ArgumentError(error)
    validate_target(target)


def validate_target(target: Channel) -> None:
    """掲載先でカードを公開できるか検証する。"""
    if isinstance(target, discord.Thread) and target.is_private():
        error = "非公開スレッドは掲載先にできません。"
        raise ArgumentError(error)
    permissions = target.permissions_for(target.guild.me)
    send = permissions.send_messages_in_threads if isinstance(target, discord.Thread) else permissions.send_messages
    if not send or not permissions.embed_links or not permissions.attach_files:
        error = "掲載先でBotの送信・埋め込み・ファイル添付権限が必要です。"
        raise ArgumentError(error)
