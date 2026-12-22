import os
from collections.abc import Sequence
from datetime import timedelta, timezone
from enum import Enum
from itertools import islice
from logging import getLogger
from typing import Any

import discord
import regex
from discord import Attachment, File, Message, TextChannel, Thread
from discord.ext import commands

from core.runtime_environment import get_runtime_environment
from core.tools.discord_markdown import discord_length, link_around_emoji
from core.tools.utils import parse_comma_separated_values
from core.tools.webhook import fetch_webhook

logger = getLogger(__name__)
WEBHOOK_NAME = "auditor"
JST = timezone(timedelta(hours=9))
REPLY_PREVIEW_LENGTH = 20
WEBHOOK_CONTENT_LIMIT = 2000
_PREVIEW_CHARACTER = regex.compile(r"<a?:\w+:\d+>|\X")
UNAVAILABLE_REPLY_PREFIX = "> ***in reply to an unavailable message***\n"


class Event(Enum):
    edit = "edit"
    delete = "delete"


async def _get_or_fetch_member(guild: discord.Guild, user_id: int) -> discord.Member:
    """ギルド内メンバーをキャッシュから取得し、なければAPIで取得する。存在しない場合は例外を送出する。"""
    if member := guild.get_member(user_id):
        return member
    return await guild.fetch_member(user_id)


async def _get_or_fetch_channel(guild: discord.Guild, channel_id: int) -> discord.TextChannel | discord.Thread:
    """ギルド内チャンネル/スレッドをキャッシュから取得し、なければAPIで取得する。

    THREAD_ID_LOG はスレッドを想定しているが、親が TextChannel の場合もあるため
    TextChannel | Thread に限定して返す。該当しない種別の場合は例外を送出する。
    """
    channel = guild.get_channel(channel_id)
    if isinstance(channel, (TextChannel, Thread)):
        return channel

    fetched = await guild.fetch_channel(channel_id)
    if isinstance(fetched, (TextChannel, Thread)):
        return fetched

    error_message = f"channel {channel_id} is not a text channel or thread"
    raise TypeError(error_message)


async def _create_reply_prefix(message: Message, *, available: int = WEBHOOK_CONTENT_LIMIT) -> str:
    """返信元へのリンクを含む監査ログ用のプレフィックスを作成する。"""
    if message.reference is None or message.reference.message_id is None:
        return ""

    try:
        try:
            ref = await message.channel.fetch_message(message.reference.message_id)
        except discord.NotFound:
            if not isinstance(message.channel, Thread) or not isinstance(message.channel.parent, TextChannel):
                raise
            ref = await message.channel.parent.fetch_message(message.reference.message_id)
    except discord.HTTPException:
        # 返信元は監査対象そのものではないため、取得不能でも本体の記録を優先する。
        logger.warning("Failed to fetch referenced message %s for audit log", message.reference.message_id)
        return UNAVAILABLE_REPLY_PREFIX if len(UNAVAILABLE_REPLY_PREFIX) <= available else ""

    # 複合絵文字やカスタム絵文字をプレビューの末尾で切断しない。
    characters = _PREVIEW_CHARACTER.finditer(ref.clean_content)
    preview = "".join(m[0] for m in islice(characters, REPLY_PREVIEW_LENGTH))
    if next(characters, None):
        preview += "…"
    label = f"***in reply to @{ref.author.display_name}:*** {preview}".replace("\n", "").replace("\r", "").rstrip()
    # 引用中のURLが返信元リンクを壊さないよう、表示名も含めて無効化する。
    label = regex.sub(r"(?i)(https?):/", r"\1: /", label)
    prefix = f"> {link_around_emoji(label, ref.jump_url)}\n"
    if discord_length(prefix) <= available:
        return prefix

    # 絵文字の前後でリンク先が繰り返されて上限を超える場合も、監査対象の本文を優先する。
    short = f"> [***in reply to***]({ref.jump_url})\n"
    return short if discord_length(short) <= available else ""


async def _collect_attachment_files(attachments: Sequence[Attachment]) -> tuple[list[File], list[Attachment]]:
    """取得できる添付だけをWebhook送信用ファイルへ変換する。"""
    files: list[File] = []
    unavailable_attachments: list[Attachment] = []
    for attachment in attachments:
        try:
            files.append(await attachment.to_file(use_cached=True))
        except discord.HTTPException:
            # 削除後はCDN上の実体が失われることがあるため、他の監査情報は継続して送信する。
            logger.warning("Failed to retrieve attachment %s for audit log", attachment.id)
            unavailable_attachments.append(attachment)
    return files, unavailable_attachments


def _append_unavailable_attachment_notice(content: str, attachments: Sequence[Attachment]) -> str:
    """取得不能だった添付の名前を監査本文へ追記する。"""
    if not attachments:
        return content
    notices = "\n".join(f"> ⚠️ Attachment unavailable: {attachment.filename}" for attachment in attachments)
    return f"{content}\n{notices}"


def _has_auditable_edit(before: Message, after: Message) -> bool:
    """利用者が作成する本文または添付に変更があるか判定する。"""
    return before.content != after.content or before.attachments != after.attachments


async def create_webhook_log_message(message: Message, event: Event) -> dict[str, Any]:
    """渡した`message`をベースとして、編集・削除履歴のログを送信する`Webhook`の要素を作成する。"""
    content = message.content
    interaction = ""

    if message.stickers:  # スタンプに関する処理
        content += message.stickers[0].url

    if interaction_metadata := message.interaction_metadata:  # インタラクションに関する処理
        user = interaction_metadata.user
        try:
            if message.guild:
                user = await _get_or_fetch_member(message.guild, user.id)
        except discord.HTTPException:
            user = interaction_metadata.user

        # interaction_metadata にはコマンド名が含まれないため、非推奨APIを参照せず種別のみ記録する。
        interaction = f"> ***@{user.display_name}** invoked an interaction:*\n"

    match event:
        case Event.edit:
            content += "\n[***(edited; "
        case Event.delete:
            content += "\n[***(deleted; "

    if message.edited_at:
        content += "originally edited at {})***]({})".format(
            message.edited_at.astimezone(JST).strftime("%Y/%m/%d %H:%M:%S"),
            message.jump_url,
        )
    else:
        content += "originally posted at {})***]({})".format(
            message.created_at.astimezone(JST).strftime("%Y/%m/%d %H:%M:%S"),
            message.jump_url,
        )

    files, unavailable_attachments = await _collect_attachment_files(message.attachments)
    content = _append_unavailable_attachment_notice(content, unavailable_attachments)
    available = WEBHOOK_CONTENT_LIMIT - discord_length(interaction + content)
    reply = await _create_reply_prefix(message, available=available)

    return {
        "content": interaction + reply + content,
        # 監査対象は TextChannel/Thread のみだが、Message 型には name がないため型チェックを抑制する
        "username": message.author.display_name + " on #" + message.channel.name,  # type: ignore[union-attr]
        "avatar_url": message.author.display_avatar.url,
        "files": files,
        "embeds": message.embeds,
        "allowed_mentions": discord.AllowedMentions.none(),
    }


class Audit(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot: commands.Bot = bot
        self.runtime_environment = get_runtime_environment()
        self.hook: discord.Webhook | None = None
        self.server_id: int = int(os.environ["SERVER_ID"])
        self.log_thread: int = int(os.environ["THREAD_ID_LOG"])
        self.audit_immunity = [int(channel_id) for channel_id in parse_comma_separated_values(os.environ.get("AUDIT_IMMUNITY"))]

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.runtime_environment.is_debug:
            logger.info("Disabled audit log forwarding in debug environment")
            return
        thread = await self.bot.fetch_channel(self.log_thread)
        if not isinstance(thread, (TextChannel, Thread)):
            error_message = f"audit log channel {self.log_thread} is not a text channel or thread"
            raise TypeError(error_message)
        self.hook = await fetch_webhook(thread, name=WEBHOOK_NAME)

    async def _get_hook(self, thread: TextChannel | Thread) -> discord.Webhook:
        """キャッシュ済みの送信用Webhookを返し、未取得時だけ作成する。"""
        if self.hook is None:
            self.hook = await fetch_webhook(thread, name=WEBHOOK_NAME)
        return self.hook

    @commands.Cog.listener()
    async def on_message(self, message: Message) -> None:
        # 監査ログ用Webhookからのメッセージは除外するが、現状は後続処理がない (互換維持のため残置)
        if message.author.bot or (self.hook is not None and message.webhook_id == self.hook.id):
            return

    @commands.Cog.listener("on_message_delete")
    async def message_delete_log(self, message: Message) -> None:
        if self.runtime_environment.is_debug:
            return
        if not message.guild or message.guild.id != self.server_id:
            return

        # 特定のチャンネルでの活動はaudit-logにメッセージを追記しない
        # 同等の処理は on_message_edit にも用意する必要あり

        if message.channel.id in self.audit_immunity or (
            isinstance(message.channel, Thread) and message.channel.parent_id in self.audit_immunity
        ):
            return

        if self.hook is not None and message.webhook_id == self.hook.id and message.channel.id == self.log_thread:
            thread = await _get_or_fetch_channel(message.guild, self.log_thread)
            warning_message = await thread.send("⚠️ 監査ログを削除しないでください")
            self.bot.dispatch("exclude_from_long_term_memory", warning_message)

            self.hook = None
            self.hook = await fetch_webhook(thread, name=WEBHOOK_NAME)
            files, unavailable_attachments = await _collect_attachment_files(message.attachments)
            restored_message = await self.hook.send(
                content=_append_unavailable_attachment_notice(message.content, unavailable_attachments),
                username=message.author.display_name,
                avatar_url=message.author.display_avatar.url,
                files=files,
                embeds=message.embeds,
                allowed_mentions=discord.AllowedMentions.none(),
                thread=thread,
                wait=True,
            )
            self.bot.dispatch("exclude_from_long_term_memory", restored_message)

        elif isinstance(message.channel, (TextChannel, Thread)):
            thread = await _get_or_fetch_channel(message.guild, self.log_thread)
            hook = await self._get_hook(thread)

            log_message = await hook.send(
                **(await create_webhook_log_message(message, Event.delete)),
                thread=thread,
                wait=True,
            )
            self.bot.dispatch("exclude_from_long_term_memory", log_message)

    @commands.Cog.listener("on_message_edit")
    async def message_edit_log(self, before: Message, after: Message) -> None:
        if self.runtime_environment.is_debug:
            return
        if not after.guild or after.guild.id != self.server_id:
            return

        if before.channel.id in self.audit_immunity or (
            isinstance(before.channel, Thread) and before.channel.parent_id in self.audit_immunity
        ):
            return

        if not _has_auditable_edit(before, after) or after.author.bot:
            return

        if isinstance(before.channel, (TextChannel, Thread)):
            thread = await _get_or_fetch_channel(before.guild, self.log_thread)
            hook = await self._get_hook(thread)

            log_message = await hook.send(
                **(await create_webhook_log_message(before, Event.edit)),
                thread=thread,
                wait=True,
            )
            self.bot.dispatch("exclude_from_long_term_memory", log_message)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Audit(bot))
    logger.debug("%s is added to the bot.", __name__)
