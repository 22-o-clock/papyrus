import asyncio
import re
import uuid
from datetime import datetime, timedelta, timezone
from logging import getLogger

import discord
from discord import AllowedMentions, Interaction, Object, TextChannel, Thread, app_commands
from discord.ext import commands, tasks
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cogs.remind.database import DebugReminders, ReminderDatabase, ReminderTable
from cogs.remind.views import show_reminders
from core.exception.exception import ArgumentError
from core.runtime_environment import get_runtime_environment

logger = getLogger(__name__)

JST = timezone(timedelta(hours=9))
MAX_REMINDER_INDEX_LENGTH = 10
MAX_REMINDER_LENGTH = 1800


def prepare_reminder(request: Interaction | discord.Message, time: datetime, content: str) -> ReminderTable:
    """実際の依頼から所有者・通知先・重複防止用IDを決める。"""
    if not isinstance(request.channel, TextChannel | Thread):
        message = "テキストチャンネルまたはスレッドから依頼してください。"
        raise ArgumentError(message)
    if not content.strip() or len(content) > MAX_REMINDER_LENGTH:
        message = f"通知内容は1〜{MAX_REMINDER_LENGTH}文字で指定してください。"
        raise ArgumentError(message)
    author = request.user if isinstance(request, Interaction) else request.author
    return ReminderTable(
        id=uuid.UUID(int=request.id), author=author.id, channel=request.channel.id, time=time, content=content.strip()
    )


class Notify(commands.Cog):
    reminder = app_commands.Group(name="reminder", description="登録済みリマインダーを管理します。")

    pat1 = re.compile(r"^(?:(\d+)/(\d+)\s+)*(\d+):(\d+)\s+(.+)$")  # 08/31 03:09, 03:09
    pat2 = re.compile(r"^(?:(\d+)h)*(?:(\d+)m)*\s+(.+)$")  # 8h31m, 8h, 31m

    def __init__(self, bot: commands.Bot, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.bot = bot
        self.runtime_environment = get_runtime_environment()
        self.db = DebugReminders() if self.runtime_environment.is_debug else ReminderDatabase(session_factory)

    async def register(self, reminder: ReminderTable) -> str:
        """保存結果を確認してから登録メッセージを組み立てる。"""
        if reminder.time <= datetime.now(JST):
            message = "通知時刻を過ぎています。未来の日時を指定してください。"
            raise ArgumentError(message)
        if not await self.db.add_reminder(reminder):
            return "この依頼のリマインダーは登録済みです。"
        note = " (開発用・通知なし)" if self.runtime_environment.is_debug else ""
        return f"{reminder.time:%Y/%m/%d %H:%M} JST に {reminder.content} のリマインダーを設定しました。{note}"

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.runtime_environment.is_debug:
            logger.info("Disabled reminder delivery worker in debug environment")
            return
        if not self.loop_wrapper.is_running():
            self.loop_wrapper.start()

    @tasks.loop(seconds=20)
    async def loop_wrapper(self) -> None:
        await self.check_all(self.bot)
        await self.check_behind(self.bot)

    @app_commands.command(name="remind", description="リマインダーを設定します。")
    @app_commands.describe(option="リマインダーの設定文字列")
    async def remind(self, interaction: Interaction, option: str) -> None:
        """リマインダーを設定します。直接日時を指定することも，現時点からの増分で指定することもできます。"""
        now = datetime.now(tz=JST)
        des, content = None, None

        if match1 := self.pat1.match(option):
            month, day, hour, minute, content = match1.groups()
            des = now.replace(hour=int(hour), minute=int(minute))

            if month is not None and day is not None:
                des = des.replace(month=int(month), day=int(day))
                if des < now:
                    des = des.replace(year=now.year + 1)
            elif des < now:
                des += timedelta(days=1)

        elif match2 := self.pat2.match(option):
            hour, minute, content = match2.groups()

            if hour is not None or minute is not None:
                des = now + timedelta(hours=int(hour) if hour else 0, minutes=int(minute) if minute else 0)

        if des is None or content is None:
            error_message = (
                "option は下記の形式で指定してください... 💦\n"
                "`[option] : <time> <content>`\n"
                "`   <time>   : ex. 08/31 03:09, 03:09, 3h9m, 3h, 9m`\n"
                "`   <content>: reminder text`"
            )
            raise ArgumentError(error_message)

        result = await self.register(prepare_reminder(interaction, des, content))
        await interaction.response.send_message(result, allowed_mentions=AllowedMentions.none())

    @reminder.command(name="list", description="登録されたリマインダーを表示します。")
    async def show_reminder(self, interaction: Interaction) -> None:
        await show_reminders(interaction, self.db)

    @reminder.command(name="remove", description="登録されたリマインダーを削除します。")
    @app_commands.describe(indicator="リマインダーの番号を指定")
    async def remove_reminder(self, interaction: Interaction, indicator: str) -> None:
        if indicator.isdecimal() and len(indicator) <= MAX_REMINDER_INDEX_LENGTH:
            try:
                rem = (await self.db.get_all_reminders(interaction.user.id))[int(indicator)]
            except IndexError:
                error_message = "指定した番号のリマインダーは存在しません... 💦"
                raise ArgumentError(error_message) from None
        else:
            try:
                reminder_id = uuid.UUID(indicator)
            except ValueError:
                error_message = "リマインダーの番号またはUUIDを指定してください... 💦"
                raise ArgumentError(error_message) from None
            rem = await self.db.get_reminder(reminder_id, interaction.user.id)
            if rem is None:
                error_message = "指定した id のリマインダーは存在しません... 💦"
                raise ArgumentError(error_message)

        removed = await self.db.remove(rem.id, interaction.user.id)
        await interaction.response.send_message(
            "リマインダーを削除しました。" if removed else "すでに削除または配送されています。", ephemeral=True
        )

    async def check_all(self, bot: commands.Bot) -> None:
        """現在の時刻に設定されたリマインダーがあれば、メッセージを送信して DB から削除します。"""
        now: datetime = datetime.now(tz=JST)

        for reminder in await self.db.get_all_reminders():
            if reminder.almost_equal(now):
                await asyncio.gather(
                    asyncio.create_task(self.send(bot, reminder)),
                    asyncio.create_task(self.db.remove(reminder.id)),
                )

    async def check_behind(self, bot: commands.Bot) -> None:
        """送信に失敗しているリマインダーがあれば、メッセージを送信して DB から削除します。"""
        now: datetime = datetime.now(tz=JST)

        # dictionary size must not be changed during iteration although there is remove
        for reminder in await self.db.get_all_reminders():
            if reminder.behind(now):
                await asyncio.gather(
                    asyncio.create_task(self.send(bot, reminder, on_time=False)),
                    asyncio.create_task(self.db.remove(reminder.id)),
                )

    async def send(self, bot: commands.Bot, reminder: ReminderTable, *, on_time: bool = True) -> None:
        """リマインダーの内容を送信します。"""
        channel = bot.get_channel(reminder.channel) or await bot.fetch_channel(reminder.channel)
        if not isinstance(channel, (TextChannel, Thread)):
            logger.error(
                "Failed to send reminder; unexpected channel type: channel_id=%s type=%s",
                reminder.channel,
                type(channel),
            )
            return

        if on_time:
            content = f"<@{reminder.author}> 指定の時刻です: {reminder.content}"
        else:
            content = (
                f"<@{reminder.author}> {reminder.time:%H:%M} "
                f"に設定されたリマインダー: {reminder.content} の送信に失敗していました... 💦"
            )
        await channel.send(
            content, allowed_mentions=AllowedMentions(users=[Object(reminder.author)], roles=False, everyone=False)
        )


async def setup(bot: commands.Bot, session_factory: async_sessionmaker[AsyncSession]) -> None:
    await bot.add_cog(Notify(bot, session_factory=session_factory))
    logger.debug("%s is added to the bot.", __name__)
