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


class Exclusion(Base):
    """サーバー内で明示的に対象外としたチャンネルまたはスレッド。"""

    __tablename__ = "starboard_exclusions"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class Entry(Base):
    """元投稿と殿堂入り投稿の対応。本文やリアクションした人は保存しない。"""

    __tablename__ = "starboard_entries"
    __table_args__ = ({"schema": TALKDATA_SCHEMA},)

    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    post_id: Mapped[int] = mapped_column(BigInteger)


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

    async def initialize(self) -> tuple[dict[int, Route], set[int]]:
        """起動時にテーブルを準備し、有効・停止中の設定を読み込む。"""
        async with self.session() as session:
            connection = await session.connection()
            await connection.run_sync(
                Base.metadata.create_all, tables=[cast("Table", model.__table__) for model in (Route, Entry, Exclusion)]
            )
            routes = {route.source_id: route for route in await session.scalars(select(Route))}
            return routes, set(await session.scalars(select(Exclusion.channel_id)))

    async def set_excluded(self, channel_id: int, *, excluded: bool) -> None:
        """除外設定だけを変更し、掲載の対応記録は残す。"""
        async with self.session() as session:
            if excluded:
                await session.merge(Exclusion(channel_id=channel_id))
            else:
                await session.execute(delete(Exclusion).where(Exclusion.channel_id == channel_id))

    async def configure(self, route: Route, *, server: bool = False) -> None:
        """全体操作時は同じ掲載先の個別設定にも開始・停止を反映する。"""
        async with self.session() as session:
            if server:
                await session.execute(update(Route).where(Route.target_id == route.target_id).values(enabled=route.enabled))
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
