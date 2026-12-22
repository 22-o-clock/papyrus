import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from logging import getLogger
from typing import Any

import discord
from discord import ForumChannel, Interaction, Member, Message, TextChannel, Thread, Webhook, app_commands
from discord.ext import commands

from core.exception.exception import ArgumentError, MissingRequiredRoleError
from core.tools.replies import fetch_reply_prefix
from core.tools.webhook import fetch_webhook, webhook_content

WEBHOOK_NAME = "papyrus-moving"
MESSAGE_URL_PATTERN = re.compile(r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/\d+/\d+/(\d+)(?:\?.*)?$")
SEND_INTERVAL_SECONDS = 1.5
JST = timezone(timedelta(hours=9))
logger = getLogger(__name__)


def fetch_message_id_from_url(url: str) -> int:
    """DiscordメッセージURLからメッセージIDを取り出す。"""
    match = MESSAGE_URL_PATTERN.search(url)
    if match is None:
        error_message = "DiscordのメッセージURLを指定してください…💦"
        raise ArgumentError(error_message)
    return int(match.group(1))


def _require_message_channel(channel: object) -> TextChannel | Thread:
    """移動元が履歴を取得できるテキストチャンネルまたはスレッドか確認する。"""
    if isinstance(channel, TextChannel):
        return channel
    if isinstance(channel, Thread) and isinstance(channel.parent, (TextChannel, ForumChannel)):
        return channel

    error_message = "ここはテキストチャンネルでもスレッドでもありません…💦"
    raise ArgumentError(error_message)


async def thread_overlap_detection(channel: TextChannel, thread_name: str) -> None:
    """同名のアクティブなスレッドがある場合は作成を中断する。"""
    if any(thread.name == thread_name for thread in channel.threads):
        error_message = "既存のスレッドと同名のスレッドは作成できません…💦"
        raise ArgumentError(error_message)


@dataclass
class CopyProgress:
    """一回のコピー内で返信先の対応と送信結果を保持する。"""

    urls: dict[int, str] = field(default_factory=dict)
    failed: int = 0
    missing_replies: int = 0

    def summary(self) -> str:
        """返信元だけが取得できない場合も本文の送信結果で集計する。"""
        return f"コピー結果\n成功 {len(self.urls)}件 / 失敗 {self.failed}件\n返信元の取得失敗 {self.missing_replies}件"


async def create_webhook_message(message: Message, progress: CopyProgress) -> dict[str, Any]:
    """元メッセージを変更せず、Webhook送信用の要素を作成する。"""
    ref_id = message.reference.message_id if message.reference else None
    copied_url = progress.urls.get(ref_id) if ref_id else None
    prefix, missing = await fetch_reply_prefix(message, copied_url)
    if missing:
        progress.missing_replies += 1
    suffix = str(message.stickers[0].url) if message.stickers else ""

    if interaction_metadata := message.interaction_metadata:
        user = interaction_metadata.user
        if message.guild is not None:
            member = message.guild.get_member(user.id)
            if member is None:
                try:
                    member = await message.guild.fetch_member(user.id)
                except discord.HTTPException:
                    member = None
            if member is not None:
                user = member
        prefix = f"> ***@{user.display_name}** invoked an interaction:*\n" + prefix

    if message.edited_at is not None:
        suffix += " *(edited)*"

    files = [await attachment.to_file() for attachment in message.attachments]
    return {
        "content": webhook_content(message.content, files, prefix=prefix, suffix=suffix),
        "username": message.author.display_name + message.created_at.astimezone(JST).strftime(" (%Y/%m/%d %H:%M)"),
        "avatar_url": message.author.display_avatar.url,
        "files": files,
        "embeds": message.embeds,
        "allowed_mentions": discord.AllowedMentions.none(),
    }


async def send_copy_via_webhook(
    hook: Webhook,
    destination: Thread | TextChannel,
    message: Message,
    progress: CopyProgress,
    interval: float = SEND_INTERVAL_SECONDS,
) -> None:
    """メッセージをWebhookで複製し、元IDと複製先URLの対応を更新する。"""
    try:
        sent_message = await hook.send(
            **(await create_webhook_message(message, progress)),
            thread=destination if isinstance(destination, Thread) else discord.utils.MISSING,
            wait=True,
        )
    except discord.HTTPException:
        progress.failed += 1
        logger.exception("Failed to copy message via webhook: message_id=%s", message.id)
    else:
        if sent_message is not None:
            progress.urls[message.id] = sent_message.jump_url
        else:
            progress.failed += 1

    await asyncio.sleep(interval)


async def transport_messages(
    hook: Webhook,
    original: TextChannel | Thread,
    destination: Thread | TextChannel,
    *,
    exclude_last: bool = True,
) -> CopyProgress:
    """移動元の全メッセージを古い順に複製する。"""
    progress = CopyProgress()
    last_id = original.last_message_id if exclude_last else None
    is_first = True

    async for message in original.history(limit=None, oldest_first=True):
        if is_first:
            await _copy_parent_reference(hook, original, destination, message, progress)
            is_first = False

        if message.id != last_id:
            await send_copy_via_webhook(hook, destination, message, progress)
    return progress


async def _copy_parent_reference(
    hook: Webhook,
    original: TextChannel | Thread,
    destination: Thread | TextChannel,
    first_message: Message,
    progress: CopyProgress,
) -> None:
    """スレッド先頭メッセージが親チャンネルへ返信している場合、その返信先も複製する。"""
    if not isinstance(original, Thread) or not isinstance(original.parent, TextChannel):
        return
    if first_message.reference is None or first_message.reference.message_id is None:
        return

    try:
        referenced = await original.parent.fetch_message(first_message.reference.message_id)
    except discord.HTTPException:
        return
    await send_copy_via_webhook(hook, destination, referenced, progress)


async def transport_messages_in_specified_period(
    hook: Webhook,
    original: TextChannel | Thread,
    destination: Thread | TextChannel,
    start: Message,
    last: Message,
) -> CopyProgress:
    """指定された先頭・末尾メッセージを含む期間を古い順に複製する。"""
    progress = CopyProgress()
    after = discord.Object(id=start.id - 1)
    before = discord.Object(id=last.id + 1)

    async for message in original.history(limit=None, oldest_first=True, after=after, before=before):
        await send_copy_via_webhook(hook, destination, message, progress)
    return progress


class Moving(commands.Cog):
    copy = app_commands.Group(name="copy", description="メッセージ履歴を別の場所へコピーします。")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.admin_role_id = int(os.environ["ROLE_ID_BOT_ADMIN"])

    async def interaction_check(self, interaction: Interaction) -> bool:
        """全コマンドの実行者が管理者ロールを持つか確認する。"""
        if isinstance(interaction.user, Member) and any(role.id == self.admin_role_id for role in interaction.user.roles):
            return True
        error_message = "コマンドを実行するのに必要なロールがありません。"
        raise MissingRequiredRoleError(error_message)

    @copy.command(name="to_new_thread", description="現在の履歴を新しいスレッドへコピーします。")
    @app_commands.describe(channel="新規スレッドを作成するチャンネル", thread_name="新規スレッドの名称")
    async def duplicate_thread(self, interaction: Interaction, channel: TextChannel, thread_name: str) -> None:
        original = _require_message_channel(interaction.channel)
        await interaction.response.defer(thinking=True)
        await thread_overlap_detection(channel, thread_name)

        destination = await channel.create_thread(name=thread_name, type=discord.ChannelType.public_thread)
        hook = await fetch_webhook(destination, name=WEBHOOK_NAME)
        source_name = "チャンネル" if isinstance(original, TextChannel) else "スレッド"
        await destination.send(f"{source_name} {original.mention} を複製します…")
        progress = await transport_messages(hook, original, destination)
        summary = progress.summary()
        await destination.send(f"{source_name} {original.mention} の{summary}")
        await interaction.followup.send(summary)

    @copy.command(name="all", description="現在の全履歴を移動先へコピーします。")
    @app_commands.describe(destination="移動先のチャンネルまたはスレッド")
    async def postscript_thread(self, interaction: Interaction, destination: TextChannel | Thread) -> None:
        original = _require_message_channel(interaction.channel)
        await interaction.response.defer(thinking=True)
        hook = await fetch_webhook(destination, name=WEBHOOK_NAME)
        source_name = "チャンネル" if isinstance(original, TextChannel) else "スレッド"
        await destination.send(f"{source_name} {original.mention} のメッセージを追加します…")
        progress = await transport_messages(hook, original, destination)
        summary = progress.summary()
        await destination.send(f"{source_name} {original.mention} の{summary}")
        await interaction.followup.send(summary)

    @copy.command(name="range", description="指定範囲のメッセージを移動先へコピーします。")
    @app_commands.describe(
        destination="移動先のチャンネルまたはスレッド",
        start_url="先頭メッセージのURL",
        last_url="末尾メッセージのURL",
    )
    async def postscript_thread_two(
        self,
        interaction: Interaction,
        destination: TextChannel | Thread,
        start_url: str,
        last_url: str,
    ) -> None:
        original = _require_message_channel(interaction.channel)
        await interaction.response.defer(thinking=True)
        start = await self._fetch_boundary_message(original, start_url)
        last = await self._fetch_boundary_message(original, last_url)
        if start.id > last.id:
            error_message = "指定された `last_url` は `start_url` より先に送信されたメッセージです…💦"
            raise ArgumentError(error_message)

        hook = await fetch_webhook(destination, name=WEBHOOK_NAME)
        source_name = "チャンネル" if isinstance(original, TextChannel) else "スレッド"
        await destination.send(f"{source_name} {original.mention} のメッセージの指定部分を追加します…")
        progress = await transport_messages_in_specified_period(hook, original, destination, start, last)
        summary = progress.summary()
        await destination.send(f"{source_name} {original.mention} の{summary}")
        await interaction.followup.send(summary)

    @staticmethod
    async def _fetch_boundary_message(channel: TextChannel | Thread, url: str) -> Message:
        """URLが示す境界メッセージを現在のチャンネルから取得する。"""
        try:
            return await channel.fetch_message(fetch_message_id_from_url(url))
        except discord.HTTPException as error:
            error_message = f"対応するメッセージが見つかりませんでした…💦: url={url}"
            raise ArgumentError(error_message) from error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Moving(bot))
