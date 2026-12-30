"""Discordの最新状態をもとに掲載・更新・取り下げを行う。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from logging import getLogger
from typing import TYPE_CHECKING

import aiohttp
import discord

from core.exception import ArgumentError

from .database import Route, YearRoute
from .history import bounds, message_year
from .posts import DEFAULT_THRESHOLD, can_share, divider_file, render_post, summarize_reactions

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from discord.ext import commands

    from core.runtime_environment import RuntimeEnvironment

    from .database import BoardStore, CardTargets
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
        self.year_routes: dict[tuple[int, int], YearRoute] = {}
        self.card_targets: CardTargets = {}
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

    def yearly(self, source_id: int, year: int) -> YearRoute | None:
        """同じ年の個別設定を全体設定より優先する。"""
        return self.year_routes.get((year, source_id)) or self.year_routes.get((year, self.guild_id))

    def configured(self, source_id: int, year: int | None) -> Route | YearRoute | None:
        """新規掲載には停止中を含めて年別設定を優先し、なければ既定値を使う。"""
        if year is not None and (route := self.yearly(source_id, year)):
            return route
        return self.routes.get(source_id) or self.routes.get(self.guild_id)

    def route_for(self, source_id: int, message_id: int) -> Route | YearRoute | None:
        """既掲載分は元の場所で更新する。解除後に設定がなければ削除だけに追従する。"""
        current = self.configured(source_id, message_year(message_id) if self.year_routes else None)
        original = self.card_targets.get((source_id, message_id))
        if original is not None and (not current or current.target_id != original):
            return Route(source_id=self.guild_id, target_id=original, enabled=bool(current and current.enabled))
        return current

    def routes_for(self, source_id: int) -> list[Route | YearRoute]:
        """投稿を取得する前に、監視元に対応する全年の設定を列挙する。"""
        routes: list[Route | YearRoute] = [
            r
            for (year, sid), r in self.year_routes.items()
            if sid == source_id or (sid == self.guild_id and (year, source_id) not in self.year_routes)
        ]
        if default := self.routes.get(source_id) or self.routes.get(self.guild_id):
            routes.append(default)
        return routes

    def target_span(self, target_id: int | None, span: tuple[int, int]) -> tuple[int, int]:
        """年専用の掲載先では、対象年以外の履歴を取得しない。"""
        if target_id is None or any(r.target_id == target_id for r in self.routes.values()):
            return span
        for route in self.year_routes.values():
            if route.target_id == target_id:
                start, end = bounds(f"{route.year}-01-01", f"{route.year}-12-31", None)
                after, before = max(start, span[0]), min(end, span[1])
                if after >= before - 1:
                    error = f"このスレッドの対象は{route.year}年です。集計期間を確認してください。"
                    raise ArgumentError(error)
                return after, before
        return span

    def targets(self, source_id: int, target_id: int) -> bool:
        """いずれかの年でこの掲載先が有効か確認する。"""
        return any(r.enabled and r.target_id == target_id for r in self.routes_for(source_id))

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
        return bool(ids & self.exclusions) or any(
            route.target_id in ids for route in (*self.routes.values(), *self.year_routes.values())
        )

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
        if guild_id != self.guild_id:
            return False
        if not self.routes_for(channel_id) and not (deleted and any(sid == channel_id for sid, _ in self.card_targets)):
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

    @asynccontextmanager
    async def exclusive(self) -> AsyncGenerator[None]:
        """進行中の送信と記録を待ち、設定変更・再構築の途中で新規掲載させない。"""
        async with self.settings_lock, AsyncExitStack() as stack:
            for lock in list(self.locks.values()):
                await stack.enter_async_context(lock)
            yield

    def check_year(self, target: Channel, year: int) -> None:
        """異なる年の掲載先に同じスレッドを割り当てない。"""
        if not isinstance(target, discord.Thread):
            error = "年を指定するときは掲載先の公開スレッドで実行してください。"
            raise ArgumentError(error)
        if any(r.target_id == target.id and r.year != year for r in self.year_routes.values()):
            error = "このスレッドは別の年の掲載先です。年ごとに別の公開スレッドを指定してください。"
            raise ArgumentError(error)

    async def keep_targets(self, key: int, year: int | None, target_id: int | None) -> CardTargets:
        """変更の影響を受ける既存カードだけ、変更前の掲載先を保存する。"""
        server = key == self.guild_id
        span = bounds(f"{year}-01-01", f"{year}-12-31", None) if year else (0, 2**63 - 1)
        keep: CardTargets = {}
        for sid, mid in await self.store.published(None if server else key, *span):
            if (sid, mid) in self.card_targets:
                continue
            if year is None and self.yearly(sid, message_year(mid)):
                continue
            if server and ((year, sid) in self.year_routes if year else sid in self.routes):
                continue
            old = self.configured(sid, year)
            if old and old.target_id != target_id:
                keep[sid, mid] = old.target_id
        return keep

    async def configure(
        self, source: Channel | None, target: Channel, *, enabled: bool, year: int | None = None, replace: bool = False
    ) -> None:
        """別の掲載先への切り替えは明示した場合だけ許可する。"""
        key = source.id if source else self.guild_id
        if (source and not self.allowed(source)) or not self.allowed(target):
            error = "本番とテスト用チャンネルを分けて指定してください。"
            raise ArgumentError(error)
        async with self.exclusive():
            current = self.yearly(key, year) if year is not None else self.configured(key, None)
            if not current and not enabled:
                error = "まだ設定されていません。"
                raise ArgumentError(error)
            if current and current.target_id != target.id and not (enabled and replace):
                error = f"掲載先は <#{current.target_id}> です。変更は新しい掲載先で setup に replace:true を指定してください。"
                raise ArgumentError(error)
            if enabled:
                self.validate_setup(source, target, year)
            keep = {}
            if (not current and year is not None and self.routes) or (current and current.target_id != target.id):
                keep = await self.keep_targets(key, year, target.id)
            if keep and not replace:
                error = f"<#{next(iter(keep.values()))}> に掲載済みです。変更するには replace:true を指定してください。"
                raise ArgumentError(error)
            await self.save_route(key, target.id, year, enabled=enabled, keep=keep)

    def validate_setup(self, source: Channel | None, target: Channel, year: int | None) -> None:
        """変更先でも通常の公開範囲と送信権限を検証する。"""
        if year is not None:
            self.check_year(target, year)
        if source:
            validate_pair(source, target, role_id=self.role_id)
        else:
            validate_target(target)

    async def unset(self, source: Channel | None, target: Channel, year: int | None) -> Route | YearRoute | None:
        """実行先と範囲が一致する設定だけを解除し、継承先を返す。"""
        key = source.id if source else self.guild_id
        async with self.exclusive():
            route = self.year_routes.get((year, key)) if year is not None else self.routes.get(key)
            if not route or route.target_id != target.id or not self.allowed(target) or (source and not self.allowed(source)):
                error = "指定した範囲の設定がありません。登録した掲載先・年・監視元を確認してください。"
                raise ArgumentError(error)
            keep = await self.keep_targets(key, year, None)
            await self.store.configure(route, keep=keep, remove=True)
            self.card_targets.update(keep)
            if year is None:
                del self.routes[key]
            else:
                del self.year_routes[year, key]
            return self.configured(key, year)

    async def save_route(self, key: int, target_id: int, year: int | None, *, enabled: bool, keep: CardTargets) -> None:
        """保存に成功した範囲だけ、メモリ上の開始・停止状態も更新する。"""
        server = key == self.guild_id
        if year is None:
            default = Route(source_id=key, target_id=target_id, enabled=enabled)
            await self.store.configure(default, server=server, keep=keep)
            self.routes[key] = default
            scope = self.routes.values()
        else:
            route = YearRoute(year=year, source_id=key, target_id=target_id, enabled=enabled)
            await self.store.configure(route, server=server, keep=keep)
            self.year_routes[year, key] = route
            scope = (r for r in self.year_routes.values() if r.year == year)
        self.card_targets.update(keep)
        if server:
            for other in scope:
                if other.target_id == target_id:
                    other.enabled = enabled

    async def refresh(
        self, source_id: int, message_id: int, *, deleted: bool = False, existing: bool = False, target_id: int | None = None
    ) -> str:
        """リアクションの増減を差分加算せず、投稿を再取得して同じ掲載先へ反映する。"""
        # 再構築の切替中は新しい更新を待たせ、完了後に最新の状態を取得する。
        async with self.settings_lock:
            lock = self.locks[source_id]
        async with lock:
            route = self.route_for(source_id, message_id)
            if (
                not route
                or (target_id is not None and route.target_id != target_id)
                or source_id == route.target_id
                or (not deleted and source_id in self.exclusions)
            ):
                return "対象外"
            if not route.enabled and not deleted:
                return "停止中"
            previous = await self.store.lookup(source_id, message_id)
            if (existing or deleted) and not previous:
                return "対象外"
            try:
                target = await self.channel(route.target_id)
            except discord.NotFound:
                if previous and (source_id, message_id) in self.card_targets:
                    return await self.forget(source_id, message_id)
                raise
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
        route = self.route_for(source_id, message_id)
        if (not route or route.source_id != source_id or self.role_id is not None) and not can_share(
            source, target, role_id=self.role_id
        ):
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
        return await self.forget(source_id, message_id)

    async def forget(self, source_id: int, message_id: int) -> str:
        """掲載カードの消失を確認してから旧掲載先と対応記録を破棄する。"""
        await self.store.record(source_id, message_id, None)
        self.card_targets.pop((source_id, message_id), None)
        return "取り下げ"

    async def publish(
        self, target: Channel, message: discord.Message, view: discord.ui.LayoutView, previous: int | None
    ) -> str:
        """掲載先が削除された場合は新規作成し、それ以外は同じ投稿を更新する。"""
        route = self.route_for(message.channel.id, message.id)
        if not route or not route.enabled or route.target_id != target.id or self.excluded(message.channel):
            return "停止中"
        mentions = discord.AllowedMentions.none()
        if previous:
            try:
                post = await target.get_partial_message(previous).edit(
                    content=None, embed=None, view=view, attachments=[divider_file()], allowed_mentions=mentions
                )
            except discord.NotFound:
                current = self.configured(message.channel.id, message_year(message.id))
                if not current or current.target_id != target.id:
                    return await self.forget(message.channel.id, message.id)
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
