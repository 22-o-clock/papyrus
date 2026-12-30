"""殿堂入りのリアルタイム更新と管理コマンド。"""

from __future__ import annotations

import asyncio
import os
from logging import getLogger
from time import monotonic
from typing import TYPE_CHECKING

import discord
from discord import ForumChannel, Interaction, TextChannel, Thread, app_commands
from discord.ext import commands

from core.exception import ArgumentError
from core.runtime_environment import get_runtime_environment

from .board import Board, validate_pair, validate_target
from .database import BoardStore
from .history import DEFAULT_DAYS, SCAN_SECONDS, Scan, bounds
from .posts import DEFAULT_THRESHOLD, divider_file, role_can_read
from .rebuild import RebuildView, plan_rebuild
from .sources import accessible, server_sources

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from .posts import Channel

logger = getLogger(__name__)
PROGRESS_SECONDS = 10
# 掲載記録の符号付き64ビットIDで年末まで扱える範囲。
Year = app_commands.Range[int, 2015, 2083]
YEAR_DESCRIPTION = "元投稿の年 (日本時間)。省略すると年別設定のない年に適用"
PERIOD = {
    "source": "省略時はサーバー全体。チャンネルまたは公開スレッドを指定するとその場所のみ",
    "start": f"開始日 YYYY-MM-DD (日本時間、省略時は終了日を含む{DEFAULT_DAYS}日間)",
    "end": "終了日 YYYY-MM-DD (日本時間、省略時は今日まで)",
    "after_id": "中断した処理の再開用投稿ID",
}


class Starboard(commands.Cog):
    """Bot管理者が明示的に選んだ場所の投稿を殿堂入りさせる。"""

    starboard = app_commands.Group(name="starboard", description="殿堂入りの設定と過去の投稿の集計", guild_only=True)

    def __init__(self, bot: commands.Bot, session_factory: async_sessionmaker[AsyncSession]) -> None:
        runtime = get_runtime_environment()
        self.board = Board(bot, BoardStore(session_factory, runtime.environment), runtime, int(os.environ["SERVER_ID"]))
        self.admin_role = int(os.environ["ROLE_ID_BOT_ADMIN"])
        self.scan_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        """監視元と掲載先を復元する。"""
        self.board.routes, self.board.exclusions, self.board.role_id, threshold = await self.board.store.initialize(
            self.board.guild_id
        )
        self.board.year_routes = await self.board.store.year_routes()
        self.board.card_targets = await self.board.store.card_targets()
        self.board.threshold = threshold if threshold is not None else DEFAULT_THRESHOLD
        logger.info("Loaded %d starboard routes", len(self.board.routes) + len(self.board.year_routes))

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Bot管理者に限定し、テスト用の操作場所も検証する。"""
        if (
            isinstance(interaction.user, discord.Member)
            and interaction.user.get_role(self.admin_role)
            and isinstance(interaction.channel, TextChannel | Thread)
            and self.board.allowed(interaction.channel)
        ):
            return True
        await interaction.response.send_message("Bot管理者ロールと実行チャンネルを確認してください。", ephemeral=True)
        return False

    def check_source(self, interaction: Interaction, source: Channel) -> None:
        """プレビューを含め、依頼者とBotが読める履歴だけを扱う。"""
        if not accessible(source, interaction, self.board):
            error = "除外・掲載先以外で、依頼者とBotが履歴を読めるチャンネルまたは公開スレッドを指定してください。"
            raise ArgumentError(error)
        if not role_can_read(source, self.board.role_id):
            error = "基準ロールが元の履歴を読めません。/starboard role で設定を確認してください。"
            raise ArgumentError(error)

    def role_status(self, guild: discord.Guild) -> str:
        """管理者に現在の判定基準と、ロール削除時の対処方法を伝える。"""
        if self.board.role_id is None:
            return "基準ロールは未設定です。掲載先を閲覧できる全員が元の履歴を読めるか確認します。"
        role = guild.get_role(self.board.role_id)
        if role is None:
            return "基準ロールが見つかりません。/starboard role で再設定または解除するまで掲載を停止します。"
        return f"基準ロールは {role.mention} です。このロールが履歴を読める場所を対象にします。"

    def check_reference_role(self, guild: discord.Guild | None) -> None:
        """削除されたロールのまま設定や履歴処理を開始しない。"""
        if guild and self.board.role_id is not None and guild.get_role(self.board.role_id) is None:
            raise ArgumentError(self.role_status(guild))

    @starboard.command(name="threshold", description="殿堂入りに必要な人数を設定します。引数なしで現在の人数を確認できます。")
    @app_commands.describe(people=f"投稿者本人とBotを除く必要人数 (初期値は{DEFAULT_THRESHOLD}人)")
    async def threshold(self, interaction: Interaction, people: app_commands.Range[int, 1, None] | None = None) -> None:
        """走査の途中で判定条件を変えず、変更時も既掲載分は一括更新しない。"""
        if people is not None:
            if self.scan_lock.locked():
                error = "履歴の処理が終わってから必要人数を変更してください。"
                raise ArgumentError(error)
            async with self.scan_lock:
                await interaction.response.defer(ephemeral=True, thinking=True)
                await self.board.set_threshold(people)
                await interaction.edit_original_response(
                    content=f"殿堂入りの条件を{people}人以上に設定しました。既掲載分は次の判定時に更新します。"
                    "過去分の差分は掲載先で /starboard compare を実行すると確認できます。"
                )
            return
        await interaction.response.send_message(
            f"現在の殿堂入り条件は、投稿者本人とBotを除く{self.board.threshold}人以上です。", ephemeral=True
        )

    @starboard.command(name="role", description="殿堂入りの基準ロールを設定します。引数なしで現在の設定を確認できます。")
    @app_commands.describe(role="元投稿の履歴を読めるかを判定するロール", reset="基準ロールを解除して全員判定に戻す")
    async def reference_role(self, interaction: Interaction, role: discord.Role | None = None, *, reset: bool = False) -> None:
        """掲載設定から独立して基準ロールを設定・確認・解除する。"""
        guild = interaction.guild
        if guild is None:
            error = "サーバー内で実行してください。"
            raise ArgumentError(error)
        if role is not None and reset:
            error = "ロールの指定と解除は同時にできません。"
            raise ArgumentError(error)
        await interaction.response.defer(ephemeral=True, thinking=True)
        if role is not None or reset:
            await self.board.set_reference_role(role)
        await interaction.edit_original_response(
            content=self.role_status(guild), allowed_mentions=discord.AllowedMentions.none()
        )

    @starboard.command(name="setup", description="サーバー全体または指定した場所の殿堂入り投稿をここに掲載します。")
    @app_commands.describe(
        source=PERIOD["source"], year=YEAR_DESCRIPTION, replace="既掲載分は元の場所に残して、新規掲載先をここに変更する"
    )
    async def configure(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        year: Year | None = None,
        *,
        replace: bool = False,
    ) -> None:
        """実行した場所を掲載先に設定する。"""
        self.check_reference_role(interaction.guild)
        if source:
            self.check_source(interaction, source)
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self.board.channel(interaction.channel_id or 0)
        await self.board.configure(source, target, enabled=True, year=year, replace=replace)
        scope = f"{year}年の" if year else "年別設定のない年の"
        await interaction.edit_original_response(
            content=f"{source.mention if source else 'サーバー全体の対象チャンネル'} で本人とBotを除く"
            f"{self.board.threshold}人以上が"
            f"絵文字の種類を問わず反応した{scope}投稿をここに掲載します。"
            "既掲載分は元の場所に残ります。過去分は /starboard preview で確認し、backfill で掲載できます。",
        )

    @starboard.command(name="pause", description="指定した場所からの掲載と更新を停止します。元投稿の削除は反映します。")
    @app_commands.describe(source=PERIOD["source"], year=YEAR_DESCRIPTION)
    async def pause(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        year: Year | None = None,
    ) -> None:
        """再開には同じ組み合わせでsetupを使う。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self.board.channel(interaction.channel_id or 0)
        await self.board.configure(source, target, enabled=False, year=year)
        scope = f"{year}年の" if year else "年別設定のない年の"
        command = f"/starboard setup year:{year}" if year else "/starboard setup"
        await interaction.edit_original_response(
            content=f"{scope}掲載を停止しました。同じ場所で {command} を実行すると再開します。"
        )

    @starboard.command(name="unset", description="この掲載先の設定を解除します。既掲載分は削除しません。")
    @app_commands.describe(source=PERIOD["source"], year="解除する年。省略すると年指定なしの設定だけを解除")
    async def unset(
        self, interaction: Interaction, source: TextChannel | Thread | None = None, year: Year | None = None
    ) -> None:
        """設定の継承で意図せず別の場所に掲載されないよう、解除後の状態を案内する。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self.board.channel(interaction.channel_id or 0)
        fallback = await self.board.unset(source, target, year)
        scope = f"{year}年" if year else "年指定なし"
        status = "ほかに設定のない場所では新規掲載を停止します。"
        if fallback and fallback.enabled:
            status = f"新規掲載には <#{fallback.target_id}> の設定が適用されます。"
        await interaction.edit_original_response(
            content=f"{source.mention if source else 'サーバー全体'} の{scope}の設定を解除しました。"
            f"既掲載分は残ります。{status}ほかの設定は維持されます。",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @starboard.command(name="exclude", description="殿堂入りの対象から指定した場所と配下のスレッドを除外します。")
    async def exclude(self, interaction: Interaction, source: TextChannel | ForumChannel | Thread) -> None:
        """登録前でも除外でき、既存の掲載は削除しない。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.board.set_excluded(source, excluded=True)
        await interaction.edit_original_response(content=f"{source.mention} を除外しました。既存の掲載は残ります。")

    @starboard.command(name="include", description="指定した場所の殿堂入り除外設定を解除します。")
    async def include(self, interaction: Interaction, source: TextChannel | ForumChannel | Thread) -> None:
        """解除しても過去分を自動掲載しない。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.board.set_excluded(source, excluded=False)
        note = " 親チャンネルの除外または掲載先のため、引き続き対象外です。" if self.board.excluded(source) else ""
        await interaction.edit_original_response(content=f"{source.mention} の除外設定を解除しました。{note}")

    @starboard.command(name="exclusions", description="手動で除外したチャンネルとスレッドの一覧を表示します。")
    async def exclusions(self, interaction: Interaction) -> None:
        """一覧が長い場合も本人だけに表示する。"""
        ids = sorted(self.board.exclusions)
        await interaction.response.send_message(
            f"除外設定は{len(ids)}件です。親チャンネルの除外は配下にも適用します。", ephemeral=True
        )
        for offset in range(0, len(ids), 70):
            await interaction.followup.send(" ".join(f"<#{sid}>" for sid in ids[offset : offset + 70]), ephemeral=True)

    async def check_scan(self, interaction: Interaction, source: Channel | None, job: Scan) -> None:
        """個別指定とサーバー全体のどちらも設定済みの掲載先からのみ書き込む。"""
        self.check_reference_role(interaction.guild)
        if source:
            self.check_source(interaction, source)
        key = source.id if source else self.board.guild_id
        target_id = interaction.channel_id or 0
        if job.mode == "preview":
            if self.board.year_routes and any(route.target_id == target_id for route in self.board.routes_for(key)):
                job.target_id = target_id
            return
        if not self.board.targets(key, target_id):
            error = "掲載先で同じ範囲の setup を実行してから、同じ場所で操作してください。"
            raise ArgumentError(error)
        job.target_id = target_id
        target = await self.board.channel(target_id)
        if source:
            validate_pair(source, target, role_id=self.board.role_id)
        else:
            validate_target(target)

    async def scan(self, interaction: Interaction, source: Channel | None, job: Scan, span: tuple[int, int]) -> None:
        """同時走査と掲載先の取り違えを防ぎ、結果は実行者だけに返す。"""
        await self.check_scan(interaction, source, job)
        span = self.board.target_span(job.target_id, span)
        label = f"{source.mention if source else 'サーバー全体'} (条件 {self.board.threshold}人以上)"
        if self.scan_lock.locked():
            error = "別の集計または設定変更が終わってから再実行してください。"
            raise ArgumentError(error)
        mentions = discord.AllowedMentions.none()

        async def progress() -> None:
            """履歴の取得待ちでも、同じ非公開メッセージで進捗を知らせる。"""
            while True:
                await asyncio.sleep(PROGRESS_SECONDS)
                try:
                    await interaction.edit_original_response(content=f"{label}　{job.progress()}", allowed_mentions=mentions)
                except discord.HTTPException:
                    logger.warning("Starboard progress update failed", exc_info=True)

        async def sample(view: discord.ui.LayoutView) -> None:
            """見本の送信に失敗しても集計は続ける。"""
            try:
                await interaction.followup.send(view=view, file=divider_file(), ephemeral=True, allowed_mentions=mentions)
            except discord.HTTPException:
                job.counts["見本送信失敗"] += 1
                logger.warning("Starboard sample delivery failed", exc_info=True)

        async with self.scan_lock:
            await interaction.response.send_message(
                content=f"{label}　{job.progress()}", ephemeral=True, allowed_mentions=mentions
            )
            reporter = asyncio.create_task(progress())
            started = monotonic()
            job.started = started
            try:
                try:
                    async with asyncio.timeout(SCAN_SECONDS):
                        if job.mode == "compare":
                            await job.prepare_comparison(self.board, source.id if source else None, span)
                        sources = source or await server_sources(self.board, interaction, job, span)
                except TimeoutError:
                    job.timed_out = True
                else:
                    await job.run(self.board, sources, span, on_sample=sample)
            finally:
                reporter.cancel()
                await asyncio.gather(reporter, return_exceptions=True)
            logger.info("Starboard %s checked %d messages in %.1fs", job.mode, job.checked, monotonic() - started)
            await self.finish_scan(interaction, label, job, span)

    async def finish_scan(self, interaction: Interaction, label: str, job: Scan, span: tuple[int, int]) -> None:
        """完全に走査できた再構築だけ、操作した管理者に確認ボタンを表示する。"""
        text = f"{label}　{job.final_summary()}"
        view = None
        if job.mode == "rebuild":
            try:
                plan = await plan_rebuild(self.board, interaction.channel_id or 0, job, span)
            except ArgumentError as exc:
                text += f"\n{exc}"
            else:
                if plan.candidates or plan.pending:
                    text += "\n" + plan.describe()
                    view = RebuildView(self, interaction.user.id, job, plan)
                else:
                    text += "\n再構築する投稿はありません。"
        if view is not None:
            await interaction.edit_original_response(content=text, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.edit_original_response(content=text, allowed_mentions=discord.AllowedMentions.none())

    @starboard.command(name="rebuild", description="掲載先で元投稿の日時順に再構築します。件数を確認してから実行できます。")
    @app_commands.describe(start="開始日 YYYY-MM-DD (日本時間)", end=PERIOD["end"])
    async def rebuild(self, interaction: Interaction, start: str, end: str | None = None) -> None:
        """確認までは元投稿のIDだけを集計し、掲載も削除もしない。"""
        await self.scan(interaction, None, Scan("rebuild"), bounds(start, end, None))

    @starboard.command(name="preview", description="過去の殿堂入り候補を自分だけに表示します。掲載は行いません。")
    @app_commands.describe(**PERIOD)
    async def preview(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        start: str | None = None,
        end: str | None = None,
        after_id: str | None = None,
    ) -> None:
        """掲載前に候補と件数を確認する。"""
        await self.scan(interaction, source, Scan("preview"), bounds(start, end, after_id))

    @starboard.command(name="compare", description="掲載先で既掲載分と候補を比較し、新規候補の見本を自分だけに表示します。")
    @app_commands.describe(**PERIOD)
    async def compare(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        start: str | None = None,
        end: str | None = None,
        after_id: str | None = None,
    ) -> None:
        """同じ掲載先の記録と現在の条件を照合し、投稿は変更しない。"""
        await self.scan(interaction, source, Scan("compare"), bounds(start, end, after_id))

    @starboard.command(name="backfill", description="過去の殿堂入り候補を古い順にここに掲載します。")
    @app_commands.describe(**PERIOD)
    async def backfill(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        start: str | None = None,
        end: str | None = None,
        after_id: str | None = None,
    ) -> None:
        """過去の履歴にも通常の掲載条件を適用する。"""
        await self.scan(interaction, source, Scan("backfill"), bounds(start, end, after_id))

    @starboard.command(name="sync", description="掲載済みの投稿を再確認し、更新・取り下げ・再掲載します。")
    @app_commands.describe(**PERIOD)
    async def sync(
        self,
        interaction: Interaction,
        source: TextChannel | Thread | None = None,
        start: str | None = None,
        end: str | None = None,
        after_id: str | None = None,
    ) -> None:
        """停止中に見逃した編集・削除などを反映する。"""
        await self.scan(interaction, source, Scan("sync"), bounds(start, end, after_id))

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """反応した実人数と上位の絵文字を更新する。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id):
            await self.board.refresh(payload.channel_id, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        """取り消し後の人数を再集計し、基準未満なら取り下げる。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id):
            await self.board.refresh(payload.channel_id, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        """絵文字単位の取り消しを反映する。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id):
            await self.board.refresh(payload.channel_id, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        """一括取り消しの後に残っている人数を再確認する。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id):
            await self.board.refresh(payload.channel_id, payload.message_id, existing=True)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """掲載済みの投稿の編集や画像の更新を反映する。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id):
            await self.board.refresh(payload.channel_id, payload.message_id, existing=True)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """元投稿が削除されたら掲載を取り下げる。"""
        if self.board.accepts_event(payload.guild_id, payload.channel_id, deleted=True):
            await self.board.refresh(payload.channel_id, payload.message_id, deleted=True)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        """まとめて削除された元投稿の掲載を取り下げる。"""
        if not self.board.accepts_event(payload.guild_id, payload.channel_id, deleted=True):
            return
        for message_id in payload.message_ids:
            await self.board.refresh(payload.channel_id, message_id, deleted=True)


async def setup(bot: commands.Bot, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """殿堂入りCogを登録する。"""
    await bot.add_cog(Starboard(bot, session_factory))
