"""本人だけが開けるリマインダーの一覧と削除確認。"""

import discord

from cogs.remind.database import DebugReminders, ReminderDatabase, ReminderTable

PAGE_SIZE = 5
PREVIEW_LENGTH = 950


async def show_reminders(interaction: discord.Interaction, db: ReminderDatabase | DebugReminders) -> None:
    """会話やモデルには一覧を渡さず、ボタンを押した本人にだけ返す。"""
    await interaction.response.defer(ephemeral=True, thinking=True)
    items = await db.get_all_reminders(interaction.user.id)
    if not items:
        await interaction.followup.send("登録済みのリマインダーはありません。", ephemeral=True)
        return
    view = ReminderList(db, items)
    await interaction.followup.send(embed=view.page(), view=view, ephemeral=True)


class ReminderList(discord.ui.View):
    """一覧の順番が変わっても選択時のUUIDに対してだけ削除を行う。"""

    def __init__(self, db: ReminderDatabase | DebugReminders, items: list[ReminderTable]) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.items = items
        self.start = 0

    def page(self) -> discord.Embed:
        """長い通知文は選択時に全文を見せる。"""
        self.previous.disabled = self.start == 0
        self.forward.disabled = self.start + PAGE_SIZE >= len(self.items)
        self.pick.options = []
        embed = discord.Embed(title="登録済みリマインダー", colour=discord.Colour.dark_blue())
        for index, item in enumerate(self.items[self.start : self.start + PAGE_SIZE], self.start):
            name = f"No.{index}　{item.time:%Y/%m/%d %H:%M} JST"
            preview = item.content if len(item.content) <= PREVIEW_LENGTH else item.content[: PREVIEW_LENGTH - 1] + "…"
            embed.add_field(name=name, value=preview, inline=False)
            self.pick.add_option(label=name, value=str(index), description=item.content[:95])
        return embed

    @discord.ui.select(placeholder="詳細を確認・削除するリマインダーを選択", row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        """選択した通知内容を表示し、削除前に確認を求める。"""
        item = self.items[int(select.values[0])]
        embed = discord.Embed(title=f"{item.time:%Y/%m/%d %H:%M} JST", description=item.content)
        embed.set_footer(text="このリマインダーを削除しますか？")
        await interaction.response.edit_message(embed=embed, view=ConfirmRemoval(self, item))

    @discord.ui.button(label="前へ", row=1)
    async def previous(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """前の一覧を表示する。"""
        self.start = max(0, self.start - PAGE_SIZE)
        await interaction.response.edit_message(embed=self.page(), view=self)

    @discord.ui.button(label="次へ", row=1)
    async def forward(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """次の一覧を表示する。"""
        if self.start + PAGE_SIZE < len(self.items):
            self.start += PAGE_SIZE
        await interaction.response.edit_message(embed=self.page(), view=self)


class ConfirmRemoval(discord.ui.View):
    """削除対象を確認画面ごとに固定する。"""

    def __init__(self, listing: ReminderList, item: ReminderTable) -> None:
        super().__init__(timeout=300)
        self.listing = listing
        self.item = item

    @discord.ui.button(label="一覧へ戻る")
    async def back(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """変更せず一覧へ戻る。"""
        await interaction.response.edit_message(embed=self.listing.page(), view=self.listing)

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """本人が明示的に確定したときだけ削除する。"""
        item = self.item
        if interaction.user.id != item.author:
            await interaction.response.send_message("対象を選び直してください。", ephemeral=True)
            return
        await interaction.response.defer()
        removed = await self.listing.db.remove(item.id, interaction.user.id)
        self.stop()
        text = "リマインダーを削除しました。" if removed else "すでに削除または配送されています。"
        await interaction.edit_original_response(content=text, embed=None, view=None)
