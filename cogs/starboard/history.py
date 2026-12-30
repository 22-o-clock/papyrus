"""初回の候補確認・過去分の掲載・既存掲載の再同期。"""

from __future__ import annotations

import asyncio
import datetime
import heapq
from collections import Counter
from dataclasses import dataclass, field
from logging import getLogger
from time import monotonic
from typing import TYPE_CHECKING, Literal

import discord

from core.exception import ArgumentError

from .posts import candidate, role_can_read, summarize_reactions

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from .board import Board
    from .posts import Channel, ReactionSummary

JST = datetime.timezone(datetime.timedelta(hours=9))
DEFAULT_DAYS = 30
SCAN_SECONDS = 12 * 60
PREVIEW_LIMIT = 3
REACTION_CONCURRENCY = 3
HISTORY_BUFFER = 100
HISTORY_CONCURRENCY = 4
type Mode = Literal["preview", "compare", "backfill", "sync", "rebuild"]
type ReactionResult = ReactionSummary | Literal["失敗"] | None
type Item = tuple[int, int, discord.Message | None]
type Pending = tuple[Item, asyncio.Task[ReactionResult] | None]
type SampleHandler = Callable[[discord.ui.LayoutView], Awaitable[None]]
logger = getLogger(__name__)


async def inspect_reactions(message: discord.Message, slots: asyncio.Semaphore, threshold: int) -> ReactionResult:
    """候補の取得失敗を他の候補に波及させず、集計は投稿順に行う。"""
    async with slots:
        try:
            return await summarize_reactions(message, threshold)
        except discord.HTTPException:
            logger.warning("Starboard preview failed for message %s", message.id, exc_info=True)
            return "失敗"


def message_year(message_id: int) -> int:
    """編集や削除のイベントでも元投稿の日本時間の年を使う。"""
    return discord.utils.snowflake_time(message_id).astimezone(JST).year


def bounds(start: str | None, end: str | None, after_id: str | None) -> tuple[int, int]:
    """JSTの開始日と終了日を両端とも含むよう、排他的な投稿IDの範囲に変換する。"""
    try:
        last = datetime.date.fromisoformat(end) if end else datetime.datetime.now(JST).date()
        first = datetime.date.fromisoformat(start) if start else last - datetime.timedelta(days=DEFAULT_DAYS - 1)
        after = discord.utils.time_snowflake(datetime.datetime.combine(first, datetime.time.min, JST)) - 1
        until = datetime.datetime.combine(last, datetime.time.min, JST) + datetime.timedelta(days=1)
        before = discord.utils.time_snowflake(until)
        cursor = int(after_id) if after_id else 0
    except (ValueError, OverflowError):
        error = "日付は YYYY-MM-DD、再開位置は投稿IDで指定してください。"
        raise ArgumentError(error) from None
    if first > last or cursor < 0 or cursor >= before:
        error = "期間と再開位置を確認してください。"
        raise ArgumentError(error)
    return max(after, cursor), before


@dataclass
class Scan:
    """走査の進み具合を保持し、プレビューでは掲載先や掲載記録を変更しない。"""

    mode: Mode
    checked: int = 0
    target_id: int | None = None
    counts: Counter[str] = field(default_factory=Counter)
    samples: list[discord.ui.LayoutView] = field(default_factory=list)
    last_checked: int | None = None
    resume: int | None = None
    history_failed: bool = False
    published: list[tuple[int, int]] | None = None
    source_count: int | None = None
    skipped: int = 0
    denied: int = 0
    started: float | None = None
    timed_out: bool = False
    candidates: list[tuple[int, int]] = field(default_factory=list)
    unmatched: set[int] = field(default_factory=set)

    async def prepare_comparison(self, board: Board, source_id: int | None, span: tuple[int, int]) -> None:
        """同じ掲載先・期間の記録を保持し、除外や権限変更で読めない場所も照合対象に残す。"""
        if self.target_id is None:
            error = "比較する掲載先が設定されていません。"
            raise ArgumentError(error)
        records = await board.store.published(source_id, *span)
        self.unmatched = {
            mid for sid, mid in records if (current := board.route_for(sid, mid)) and current.target_id == self.target_id
        }

    def final_summary(self) -> str:
        """進捗表示には確定前の差分を含めない。"""
        summary = self.summary()
        if self.mode == "compare":
            summary += "\n" + self.comparison_summary()
        return summary

    def comparison_summary(self) -> str:
        """途中終了時に未処理分を差分と誤認させない。"""
        if self.timed_out or self.resume or self.history_failed or self.skipped or self.counts["失敗"]:
            return "比較未完了。取得失敗や中断があるため、差分は確定していません。"
        return (
            f"引き続き対象 {self.counts['継続']}件 / 新規候補 {self.counts['新規候補']}件 / "
            f"既掲載で候補にないもの {len(self.unmatched)}件 (除外・閲覧不可を含む)"
        )

    async def sync_items(self, board: Board, sources: list[Channel], span: tuple[int, int]) -> AsyncIterator[Item]:
        """再同期では削除された元投稿も含めて掲載記録から取り出す。"""
        ids = {s.id for s in sources}
        if self.published is None:
            self.published = await board.store.published(sources[0].id if len(sources) == 1 else None, *span)
        for source_id, message_id in self.published:
            if source_id in ids:
                yield source_id, message_id, None

    async def items(self, sources: list[Channel], span: tuple[int, int]) -> AsyncIterator[Item]:
        """各履歴の先頭を比較し、サーバー全体で投稿IDが小さい順に確定する。"""
        after, before = span
        streams = {
            s.id: aiter(s.history(limit=None, oldest_first=True, after=discord.Object(after), before=discord.Object(before)))
            for s in sources
        }
        heads: list[tuple[int, int, discord.Message]] = []
        slots = asyncio.Semaphore(HISTORY_CONCURRENCY)

        async def advance(source_id: int) -> None:
            """未確認の履歴を飛ばして再開位置が進まないよう、取得失敗時は全体を止める。"""
            async with slots:
                try:
                    message = await anext(streams[source_id], None)
                except (discord.Forbidden, discord.NotFound):
                    # 列挙後に閲覧できなくなった場所は他の履歴の処理を妨げない。
                    self.skipped += 1
                    return
                except discord.HTTPException:
                    self.history_failed = True
                    logger.warning("Starboard history failed for channel %s", source_id, exc_info=True)
                    return
                if message is not None:
                    heapq.heappush(heads, (message.id, source_id, message))

        async with asyncio.TaskGroup() as group:
            for sid in streams:
                group.create_task(advance(sid))
        while heads and not self.history_failed:
            mid, sid, message = heapq.heappop(heads)
            yield sid, mid, message
            await advance(sid)

    async def prefetch(self, board: Board, items: AsyncIterator[Item], queue: asyncio.Queue[Pending]) -> None:
        """履歴を先読みし、掲載を伴わない人数確認だけを並行する。"""
        threshold = board.threshold
        slots = asyncio.Semaphore(REACTION_CONCURRENCY)
        try:
            async with asyncio.TaskGroup() as reads:
                async for item in items:
                    source_id, message_id, message = item
                    if self.target_id is not None:
                        route = board.route_for(source_id, message_id)
                        if not route or route.target_id != self.target_id or (not route.enabled and self.mode != "preview"):
                            continue
                    check = None
                    if self.mode in ("preview", "compare", "rebuild") and message and candidate(message, threshold):
                        check = reads.create_task(inspect_reactions(message, slots, threshold))
                    await queue.put((item, check))
        finally:
            queue.shutdown()

    async def preview(
        self, board: Board, message: discord.Message, top: ReactionResult, on_sample: SampleHandler | None
    ) -> None:
        """候補総数を集計しながら先頭数件だけはすぐに表示する。"""
        if top == "失敗":
            self.counts["失敗"] += 1
        elif top:
            self.counts["候補"] += 1
            if self.mode == "rebuild":
                self.candidates.append((message.channel.id, message.id))
                return
            if self.mode == "compare":
                if message.id in self.unmatched:
                    self.unmatched.remove(message.id)
                    self.counts["継続"] += 1
                    return
                self.counts["新規候補"] += 1
            if len(self.samples) < PREVIEW_LIMIT:
                view = await board.render(message, top)
                self.samples.append(view)
                if on_sample:
                    await on_sample(view)

    async def consume(self, board: Board, pending: Pending, on_sample: SampleHandler | None) -> None:
        """投稿単位で完了を確定し、除外設定の変更を反映する。"""
        (source_id, message_id, message), check = pending
        if message and (board.excluded(message.channel) or not role_can_read(message.channel, board.role_id)):
            self.counts["対象外"] += 1
        elif check and message:
            await self.preview(board, message, await check, on_sample)
        elif message is None or (self.mode == "backfill" and candidate(message, board.threshold)):
            try:
                result = await board.refresh(source_id, message_id, existing=self.mode == "sync", target_id=self.target_id)
                self.counts[result] += 1
            except discord.HTTPException:
                self.counts["失敗"] += 1
                logger.warning("Starboard scan failed for message %s", message_id, exc_info=True)
        self.checked += 1
        self.last_checked = message_id

    async def run(
        self,
        board: Board,
        source: Channel | list[Channel],
        span: tuple[int, int],
        on_sample: SampleHandler | None = None,
    ) -> None:
        """古い順に結果を確定し、時間切れの場合は確定済みの位置から再開する。"""
        deadline = (self.started if self.started is not None else monotonic()) + SCAN_SECONDS
        queue = asyncio.Queue[Pending](maxsize=HISTORY_BUFFER)
        sources = source if isinstance(source, list) else [source]
        items = self.sync_items(board, sources, span) if self.mode == "sync" else self.items(sources, span)
        reader = asyncio.create_task(self.prefetch(board, items, queue))
        try:
            while True:
                try:
                    wait = deadline - monotonic() if self.started is not None and queue.empty() else None
                    async with asyncio.timeout(wait):
                        pending = await queue.get()
                except TimeoutError:
                    self.timed_out = True
                    self.resume = self.last_checked
                    break
                except asyncio.QueueShutDown:
                    await reader
                    if self.history_failed:
                        self.resume = self.last_checked
                    break
                await self.consume(board, pending, on_sample)
                if monotonic() >= deadline:
                    self.resume = self.last_checked
                    break
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    def progress(self) -> str:
        """先読み分を含めず、確認が済んだ最後の投稿の日付を表示する。"""
        text = f"処理中　{self.summary()}"
        if self.last_checked:
            date = discord.utils.snowflake_time(self.last_checked).astimezone(JST)
            text += f"\n{date:%Y-%m-%d %H:%M} JST の投稿まで確認済み"
        return text

    def empty_reason(self) -> str:
        """履歴を読めなかった場合と掲載済みの投稿がなかった場合を区別する。"""
        if self.denied:
            return "掲載できる場所がありません。/starboard role で基準ロールと閲覧権限を確認してください。"
        if self.mode == "sync" and not self.published:
            return "指定期間に掲載記録がありません。"
        return "対象の履歴がありません。閲覧権限・掲載先・/starboard exclusions を確認してください。"

    def summary(self) -> str:
        """処理件数と、必要なら再開方法を表示する。"""
        text = f"確認 {self.checked}件"
        if self.source_count is not None:
            text = f"対象 {self.source_count}か所 / {text}"
        reasons = (("公開範囲で除外", self.denied), ("取得できない場所", self.skipped))
        text += "".join(f" / {label} {count}か所" for label, count in reasons if count)
        if self.source_count == 0:
            return f"{text}\n{self.empty_reason()}"
        if self.mode == "rebuild":
            return text + f" / 候補 {self.counts['候補']}件 (確認のみ)"
        if self.mode in ("preview", "compare"):
            scope = "新規候補の" if self.mode == "compare" else ""
            text += f" / 候補 {self.counts['候補']}件 ({scope}先頭{PREVIEW_LIMIT}件まで表示、掲載なし)"
        else:
            text += "".join(f" / {key} {self.counts[key]}件" for key in ("新規", "更新", "取り下げ", "対象外", "停止中"))
        if self.counts["失敗"]:
            text += f" / 失敗 {self.counts['失敗']}件"
        if self.counts["見本送信失敗"]:
            text += f" / 見本送信失敗 {self.counts['見本送信失敗']}件"
        if self.history_failed:
            text += "\n履歴の取得に失敗しました。"
        if self.timed_out and not self.resume:
            text += "\n確認開始前に時間切れになりました。期間やチャンネルを絞ってください。"
        if self.resume:
            text += f"\n途中まで確認しました。同じ条件で after_id に {self.resume} を指定すると続きから処理します。"
        return text
