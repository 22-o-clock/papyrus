"""殿堂入りの転送設定と投稿の対応を保存する。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

from sqlalchemy import BigInteger, Table, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from cogs.talkdata.database import TALKDATA_SCHEMA, get_talkdata_schema
from core.db import Base
from core.runtime_environment import BotEnvironment


class Route(Base):
    """監視元ごとの掲載先。サーバーIDを監視元とする行は全体の既定値。"""

    __tablename__ = "starboard_routes"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    target_id: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool]


class YearRoute(Base):
    """元投稿の年と監視元に対応する掲載先。従来の設定はそのまま残す。"""

    __tablename__ = "starboard_year_routes"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    year: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    target_id: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool]


class Exclusion(Base):
    """サーバー内で明示的に対象外としたチャンネルまたはスレッド。"""

    __tablename__ = "starboard_exclusions"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class ReferenceRole(Base):
    """元投稿の公開範囲を判断するために設定したサーバーごとのロール。"""

    __tablename__ = "starboard_reference_roles"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    role_id: Mapped[int] = mapped_column(BigInteger)


class Threshold(Base):
    """サーバーごとの殿堂入りに必要な人数。"""

    __tablename__ = "starboard_thresholds"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    people: Mapped[int] = mapped_column(BigInteger)


class Entry(Base):
    """元投稿と殿堂入り投稿の対応。本文やリアクションした人は保存しない。"""

    __tablename__ = "starboard_entries"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    post_id: Mapped[int] = mapped_column(BigInteger)


type CardTargets = dict[tuple[int, int], int]


class CardTarget(Base):
    """設定を変更・解除した後も、既掲載のカードが実際にある場所を保持する。"""

    __tablename__ = "starboard_card_targets"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    target_id: Mapped[int] = mapped_column(BigInteger)


class PendingCard(Base):
    """再構築の途中で作成したカード、または切替後に削除を待つ旧カード。"""

    __tablename__ = "starboard_pending_cards"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    post_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    target_id: Mapped[int] = mapped_column(BigInteger)


class BoardStore:
    """実行環境ごとのスキーマに設定と掲載履歴を保持する。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession], environment: BotEnvironment) -> None:
        self.factory = factory
        self.schema = get_talkdata_schema(environment)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """同一トランザクション内だけでスキーマを切り替える。"""
        async with self.factory.begin() as session:
            await session.connection(execution_options={"schema_translate_map": {TALKDATA_SCHEMA: self.schema}})
            yield session

    async def initialize(self, guild_id: int) -> tuple[dict[int, Route], set[int], int | None, int | None]:
        """起動時にテーブルを準備し、有効・停止中の設定を読み込む。"""
        async with self.session() as session:
            connection = await session.connection()
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[
                    cast("Table", model.__table__)
                    for model in (Route, YearRoute, Entry, CardTarget, Exclusion, ReferenceRole, Threshold, PendingCard)
                ],
            )
            routes = {route.source_id: route for route in await session.scalars(select(Route))}
            exclusions = set(await session.scalars(select(Exclusion.channel_id)))
            reference = await session.get(ReferenceRole, guild_id)
            threshold = await session.get(Threshold, guild_id)
            return routes, exclusions, reference.role_id if reference else None, threshold.people if threshold else None

    async def year_routes(self) -> dict[tuple[int, int], YearRoute]:
        """停止中の年も含めて復元する。"""
        async with self.session() as session:
            return {(r.year, r.source_id): r for r in await session.scalars(select(YearRoute))}

    async def card_targets(self) -> CardTargets:
        """設定から掲載先を復元できなくなったカードの所在を読み込む。"""
        async with self.session() as session:
            return {(r.source_id, r.message_id): r.target_id for r in await session.scalars(select(CardTarget))}

    async def set_threshold(self, guild_id: int, people: int) -> None:
        """掲載記録には触れず、必要人数だけを保存する。"""
        async with self.session() as session:
            await session.merge(Threshold(guild_id=guild_id, people=people))

    async def set_reference_role(self, guild_id: int, role_id: int | None) -> None:
        """掲載先や過去の掲載記録を変更せずに基準ロールを保存・解除する。"""
        async with self.session() as session:
            if role_id is None:
                await session.execute(delete(ReferenceRole).where(ReferenceRole.guild_id == guild_id))
            else:
                await session.merge(ReferenceRole(guild_id=guild_id, role_id=role_id))

    async def set_excluded(self, channel_id: int, *, excluded: bool) -> None:
        """除外設定だけを変更し、掲載の対応記録は残す。"""
        async with self.session() as session:
            if excluded:
                await session.merge(Exclusion(channel_id=channel_id))
            else:
                await session.execute(delete(Exclusion).where(Exclusion.channel_id == channel_id))

    async def configure(
        self, route: Route | YearRoute, *, server: bool = False, keep: CardTargets | None = None, remove: bool = False
    ) -> None:
        """旧カードの所在と設定を同時に確定する。解除時は指定した1行だけを消す。"""
        async with self.session() as session:
            if keep:
                session.add_all(CardTarget(source_id=sid, message_id=mid, target_id=tid) for (sid, mid), tid in keep.items())
            if remove:
                if isinstance(route, YearRoute):
                    await session.execute(
                        delete(YearRoute).where(YearRoute.year == route.year, YearRoute.source_id == route.source_id)
                    )
                else:
                    await session.execute(delete(Route).where(Route.source_id == route.source_id))
                return
            if server:
                if isinstance(route, YearRoute):
                    statement = update(YearRoute).where(YearRoute.year == route.year, YearRoute.target_id == route.target_id)
                else:
                    statement = update(Route).where(Route.target_id == route.target_id)
                await session.execute(statement.values(enabled=route.enabled))
            await session.merge(route)

    async def lookup(self, source_id: int, message_id: int) -> int | None:
        """掲載済みの投稿IDを返す。"""
        async with self.session() as session:
            entry = await session.get(Entry, (source_id, message_id))
            return entry.post_id if entry else None

    async def record(self, source_id: int, message_id: int, post_id: int | None) -> None:
        """投稿の成功後に対応を保存し、取り下げ時は削除する。"""
        async with self.session() as session:
            if post_id is None:
                await session.execute(
                    delete(CardTarget).where(CardTarget.source_id == source_id, CardTarget.message_id == message_id)
                )
                await session.execute(delete(Entry).where(Entry.source_id == source_id, Entry.message_id == message_id))
            else:
                await session.merge(Entry(source_id=source_id, message_id=message_id, post_id=post_id))

    async def published(self, source_id: int | None, after: int, before: int) -> list[tuple[int, int]]:
        """期間内の掲載済み元投稿をチャンネル横断で古い順に返す。"""
        async with self.session() as session:
            query = select(Entry.source_id, Entry.message_id).where(Entry.message_id > after, Entry.message_id < before)
            if source_id is not None:
                query = query.where(Entry.source_id == source_id)
            return [(sid, mid) for sid, mid in await session.execute(query.order_by(Entry.message_id))]

    async def cards(self) -> dict[tuple[int, int], int]:
        """掲載順で元投稿と掲載カードの対応を返す。"""
        async with self.session() as session:
            rows = await session.scalars(select(Entry).order_by(Entry.post_id))
            return {(row.source_id, row.message_id): row.post_id for row in rows}

    async def pending_cards(self, target_id: int) -> set[int]:
        """中断後も回収できるよう、現在の掲載カード以外の削除待ちIDを返す。"""
        async with self.session() as session:
            query = select(PendingCard.post_id).where(
                PendingCard.target_id == target_id, PendingCard.post_id.not_in(select(Entry.post_id))
            )
            return set(await session.scalars(query))

    async def stage_card(self, target_id: int, post_id: int) -> None:
        """新カードを切り替え前の仮投稿として記録する。"""
        async with self.session() as session:
            session.add(PendingCard(target_id=target_id, post_id=post_id))

    async def forget_card(self, post_id: int) -> None:
        """削除を確認したカードだけを回収対象から外す。"""
        async with self.session() as session:
            await session.execute(delete(PendingCard).where(PendingCard.post_id == post_id))

    async def switch_cards(self, target_id: int, replacements: dict[tuple[int, int], int], previous: set[int]) -> None:
        """全件の送信後、掲載記録と削除対象を同じトランザクションで切り替える。"""
        async with self.session() as session:
            await session.execute(delete(PendingCard).where(PendingCard.post_id.in_(list(replacements.values()))))
            session.add_all(PendingCard(target_id=target_id, post_id=pid) for pid in previous)
            await session.execute(delete(Entry).where(Entry.post_id.in_(previous)))
            session.add_all(Entry(source_id=sid, message_id=mid, post_id=pid) for (sid, mid), pid in replacements.items())
