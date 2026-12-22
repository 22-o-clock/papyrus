"""既存コマンドのうち、会話から使える機能と依頼者専用の操作。"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import commands

from cogs.chatbot.models.reply_conversation import ConversationMessage, ReplyConversation
from cogs.chatbot.services.conversation_tools import function
from cogs.cynicism.cynicism import Cynicism
from cogs.remind.remind import JST, Notify, prepare_reminder
from cogs.remind.views import show_reminders
from cogs.speak.speak import Speak
from core.exception import ArgumentError

PERIOD = {
    "period": {"type": "string", "enum": ["weekly", "monthly", "yearly"]},
    "start": {
        "type": ["string", "null"],
        "description": "今期ならnull、前期はprevious、他は期間内のYYYY-MM-DD。週は金曜22時JST始まり。",
    },
}
RANKING = function("get_cynicism_ranking", "冷笑王・冷笑率・ポイントの公開ランキングを集計します。", PERIOD)
DETAILS = function(
    "show_cynicism_messages",
    "メンバーが冷笑ポイントを得た発言の明細を、依頼者だけが開けるボタンで表示します。",
    {**PERIOD, "member_id": {"type": ["string", "null"], "description": "対象メンバーID。依頼者本人ならnull。"}},
)
CHOICE = function(
    "random_choice",
    "ユーザーの依頼で候補から公平に1つ抽選します。複数語の候補は分割しません。",
    {"options": {"type": "array", "items": {"type": "string"}, "minItems": 2}},
)
MANAGE = function(
    "manage_reminders",
    "自分のリマインダーの一覧・削除用ボタンを用意します。削除は本人が選択・確認して行います。",
    {},
)
CREATE = function(
    "create_reminder",
    "本人が明示的に依頼した場合だけこのチャンネルにリマインダーを登録します。日時か内容が曖昧なら呼ばずに聞き返します。",
    {
        "at": {"type": ["string", "null"], "description": "絶対時刻は日本時間のYYYY-MM-DD HH:MM、相対指定ならnull。"},
        "minutes": {"type": ["integer", "null"], "minimum": 1, "description": "何分後か。絶対時刻ならnull。"},
        "content": {"type": "string", "description": "本人への通知内容。宛先のメンションは不要。"},
        "include_reply": {"type": "boolean", "description": "返信元へのリンクを通知に含めるときtrue。"},
    },
)

# 取得した資料や別人の発言だけを根拠に登録しない。
CLARIFICATION_LENGTH = 3
REMINDER_REQUEST = re.compile(
    r"リマイン|思い出させ|通知|知らせて|声を?[掛か]けて|起こして|アラーム|タイマー|忘れないように|remind|notify|"
    r"(?:時|分後|時間後|日後|明日|来週|\d:\d).*教えて",
    re.IGNORECASE,
)


class PrivateButton(discord.ui.Button):
    """依頼者だけに非公開の応答を返す。"""

    def __init__(self, label: str, owner: int, action: Callable[[discord.Interaction], Awaitable[None]]) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.owner = owner
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        """別のメンバーが押してもデータを取得しない。"""
        if interaction.user.id != self.owner:
            await interaction.response.send_message("依頼した本人だけが利用できます。", ephemeral=True)
            return
        await self.action(interaction)


class CommandTools:
    """呼び出された投稿と読み込み済みCogに応じて利用可能な操作を組み立てる。"""

    def __init__(self, bot: commands.Bot, message: discord.Message, state: ReplyConversation) -> None:
        self.message = message
        self.view: discord.ui.View | None = None
        self.definitions = []
        self.registration_lock = asyncio.Lock()
        self.registered: str | None = None
        self.source = _reminder_source(state)
        self.notify = bot.get_cog("Notify")
        self.speak = bot.get_cog("Speak")
        self.cynicism = bot.get_cog("Cynicism")
        if isinstance(self.speak, Speak):
            self.definitions.append(CHOICE)
        if isinstance(self.cynicism, Cynicism):
            self.definitions.extend([RANKING, DETAILS])
        if isinstance(self.notify, Notify):
            self.definitions.append(MANAGE)
            if isinstance(message.channel, discord.TextChannel | discord.Thread) and self.source is not None:
                self.definitions.append(CREATE)

    def _button(self, label: str, action: Callable[[discord.Interaction], Awaitable[None]]) -> str:
        if self.view is None:
            self.view = discord.ui.View(timeout=300)
        if not any(isinstance(b, PrivateButton) and b.label == label for b in self.view.children):
            self.view.add_item(PrivateButton(label, self.message.author.id, action))
        return f"「{label}」ボタンを回答に付けます。5分以内に本人が押すと本人だけに表示されます。"

    async def execute(self, name: str, arguments: str) -> str:
        """ツールの許可を再確認し、非公開の一覧や明細をモデルに返さない。"""
        if not any(d["name"] == name for d in self.definitions):
            message = "この依頼ではその機能は使えません。"
            raise ValueError(message)
        args = json.loads(arguments)
        if name == "random_choice" and isinstance(self.speak, Speak):
            return self.speak.choose(args["options"])
        notify = self.notify
        if isinstance(notify, Notify):
            if name == "manage_reminders":
                return self._button("リマインダー一覧・削除", lambda i: show_reminders(i, notify.db))
            if name == "create_reminder":
                async with self.registration_lock:
                    return await self._register(notify, args)
        if isinstance(self.cynicism, Cynicism) and self.message.guild:
            reports = self.cynicism.reports
            period = reports.query_period(args["period"], args["start"])
            if name == "get_cynicism_ranking":
                return json.dumps(await reports.ranking_summary(self.message.guild, period), ensure_ascii=False)
            member_id = int(args["member_id"]) if args["member_id"] is not None else self.message.author.id
            member = await self.message.guild.fetch_member(member_id)
            return self._button(
                f"{member.display_name}の{period.label}冷笑明細 ({period.start_date})",
                lambda i: reports.show_member_messages(i, member, period),
            )
        message = "この機能は利用できません。"
        raise ValueError(message)

    async def _register(self, notify: Notify, args: dict[str, Any]) -> str:
        """並列呼び出しや再試行で同じ依頼を重複登録しない。"""
        if self.registered is not None:
            return self.registered
        time = _notification_time(args["at"], args["minutes"], self.message.created_at)
        content = args["content"]
        if args["include_reply"]:
            source = self.source
            if (
                not self.message.guild
                or source is None
                or not source.parent_id
                or source.parent_channel_id != self.message.channel.id
            ):
                message = "同じチャンネルの返信元を特定できません。通知する内容を確認してください。"
                raise ValueError(message)
            content += f"\nhttps://discord.com/channels/{self.message.guild.id}/{source.channel_id}/{source.parent_id}"
        item = prepare_reminder(self.message, time, content)
        self.registered = await notify.register(item)
        return self.registered


def _reminder_source(state: ReplyConversation) -> ConversationMessage | None:
    """依頼者の発言、または同じ本人による聞き返しへの返信だけを対象にする。"""
    current = state.messages[-1]
    if REMINDER_REQUEST.search(current.content):
        return current
    if len(state.messages) < CLARIFICATION_LENGTH:
        return None
    previous, question = state.messages[-3:-1]
    if (
        question.is_assistant
        and previous.author_id == current.author_id
        and previous.channel_id == current.channel_id
        and REMINDER_REQUEST.search(previous.content)
        and not any(
            c.get("name") == "create_reminder"
            and c.get("requested_by_message_id") == str(previous.message_id)
            and c.get("status") == "completed"
            for c in state.calls
        )
    ):
        return previous
    return None


def _notification_time(at: str | None, minutes: int | None, requested_at: datetime) -> datetime:
    """相対時間は生成完了時刻ではなく依頼時刻を起点にする。"""
    try:
        if at is None and isinstance(minutes, int) and minutes > 0:
            return requested_at.astimezone(JST) + timedelta(minutes=minutes)
        if at and minutes is None:
            return datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=JST)
    except (ValueError, OverflowError):
        pass
    message = "日時を日本時間で指定するか、何分後かを指定してください。"
    raise ArgumentError(message)
