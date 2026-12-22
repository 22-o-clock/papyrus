import uuid
from datetime import datetime, timedelta, timezone
from logging import Logger, getLogger
from uuid import uuid4

from sqlalchemy import BigInteger, Text, delete, select
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import MappedColumn, mapped_column

from core.db import Base

logger: Logger = getLogger(__name__)
JST = timezone(timedelta(hours=9))


class ReminderTable(Base):
    __tablename__ = "reminder"

    id = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    author = mapped_column(BigInteger, nullable=False)
    channel = mapped_column(BigInteger, nullable=False)
    content = mapped_column(Text, nullable=False)
    time: MappedColumn[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    def __repr__(self) -> str:
        """デバッグ用にリマインダーの全項目を表現する。"""
        return f"ReminderTable({self.id=}, {self.author=}, {self.channel=}, \
                {self.content=}, {self.time=})"

    def almost_equal(self, now: datetime) -> bool:
        return self.time.astimezone(JST).strftime("%Y-%m-%d %H:%M") == now.astimezone(JST).strftime("%Y-%m-%d %H:%M")

    def behind(self, now: datetime) -> bool:
        return self.time.astimezone(JST) < now.astimezone(JST)


class ReminderDatabase:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_all_reminders(self, author_id: int | None = None) -> list[ReminderTable]:
        """本人の一覧は所有者で絞り、配送用には全件を取得する。"""
        async with self._session_factory() as session:
            query = select(ReminderTable).order_by(ReminderTable.time, ReminderTable.id)
            if author_id is not None:
                query = query.where(ReminderTable.author == author_id)
            result = await session.execute(query)
            reminders = [
                ReminderTable(
                    id=rem.id,
                    author=rem.author,
                    channel=rem.channel,
                    content=rem.content,
                    time=rem.time.astimezone(JST),
                )
                for rem in result.scalars().all()
            ]
            return list(reminders)

    async def add_reminder(self, reminder: ReminderTable) -> bool:
        """同じ依頼の再試行は重複登録しない。"""
        async with self._session_factory.begin() as session:
            statement = (
                insert(ReminderTable)
                .values(
                    id=reminder.id,
                    author=reminder.author,
                    channel=reminder.channel,
                    content=reminder.content,
                    time=reminder.time,
                )
                .on_conflict_do_nothing(index_elements=[ReminderTable.id])
                .returning(ReminderTable.id)
            )
            return await session.scalar(statement) is not None

    async def get_reminder(self, reminder_id: uuid.UUID, author_id: int) -> ReminderTable | None:
        """指定利用者が所有するリマインダーをIDで取得する。"""
        async with self._session_factory() as session:
            result = await session.execute(
                select(ReminderTable).where(ReminderTable.id == reminder_id, ReminderTable.author == author_id)
            )
            return result.scalar_one_or_none()

    async def remove(self, reminder_id: uuid.UUID, author_id: int | None = None) -> bool:
        """確認時点の所有者とIDで削除し、配送済みや削除済みならFalseを返す。"""
        async with self._session_factory.begin() as session:
            query = delete(ReminderTable).where(ReminderTable.id == reminder_id)
            if author_id is not None:
                query = query.where(ReminderTable.author == author_id)
            return await session.scalar(query.returning(ReminderTable.id)) is not None


class DebugReminders:
    """本番の配送ワーカーから隔離した、開発用Botの起動中だけの保存先。"""

    def __init__(self) -> None:
        self.items: dict[uuid.UUID, ReminderTable] = {}

    async def get_all_reminders(self, author_id: int | None = None) -> list[ReminderTable]:
        """本番と同じ日時・ID順で返す。"""
        items = (r for r in self.items.values() if author_id is None or r.author == author_id)
        return sorted(items, key=lambda r: (r.time, r.id))

    async def add_reminder(self, reminder: ReminderTable) -> bool:
        """依頼ごとに1件だけ登録する。"""
        if reminder.id in self.items:
            return False
        self.items[reminder.id] = reminder
        return True

    async def get_reminder(self, reminder_id: uuid.UUID, author_id: int) -> ReminderTable | None:
        """本人の登録のみ返す。"""
        item = self.items.get(reminder_id)
        return item if item and item.author == author_id else None

    async def remove(self, reminder_id: uuid.UUID, author_id: int | None = None) -> bool:
        """指定された所有者の登録を削除する。"""
        item = self.items.get(reminder_id)
        if not item or (author_id is not None and item.author != author_id):
            return False
        del self.items[reminder_id]
        return True
