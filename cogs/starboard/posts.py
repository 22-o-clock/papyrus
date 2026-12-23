"""殿堂入りの対象判定と、プレビューにも使う投稿の組み立て。"""

from dataclasses import dataclass
from functools import cache
from io import BytesIO

import discord
from discord import ui
from PIL import Image

from core.tools.discord_markdown import discord_length, link_around_emoji
from core.tools.replies import REPLY_PREVIEW_LENGTH, reply_preview

DEFAULT_THRESHOLD = 5
MAX_TEXT = 1200
MAX_FORMATTED_TEXT = 3000
QUOTE_PREVIEW_LENGTH = 35
MAX_QUOTE = 400
type Channel = discord.TextChannel | discord.Thread


@dataclass(frozen=True, slots=True)
class ReactionSummary:
    """表示する上位3種類までの絵文字と全体の実人数。"""

    emojis: tuple[str, ...]
    people: int


def readable(channel: Channel | discord.ForumChannel, member: discord.Member | discord.Role) -> bool:
    """投稿と履歴の両方を閲覧できるかを返す。"""
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.read_message_history


def role_can_read(source: Channel, role_id: int | None) -> bool:
    """基準ロールが指定されている場合は、そのロールで元の履歴が読めることを求める。"""
    if role_id is None:
        return True
    role = source.guild.get_role(role_id)
    return role is not None and readable(source, role)


def can_share(source: Channel, target: Channel, *, role_id: int | None = None) -> bool:
    """掲載先との共通の制限を確認し、公開範囲は基準ロールまたは従来の全員判定で決める。"""
    guild = source.guild
    if guild.id != target.guild.id or source.id == target.id or (source.is_nsfw() and not target.is_nsfw()):
        return False
    if any(isinstance(place, discord.Thread) and place.is_private() for place in (source, target)):
        return False
    if not readable(source, guild.me):
        return False
    if role_id is not None:
        return role_can_read(source, role_id)
    if not guild.chunked or (
        target.permissions_for(guild.default_role).view_channel and not readable(source, guild.default_role)
    ):
        return False
    return all(not target.permissions_for(member).view_channel or readable(source, member) for member in guild.members)


def candidate(message: discord.Message, threshold: int = DEFAULT_THRESHOLD) -> bool:
    """履歴走査時、人数の上限が基準未満の投稿ではユーザー取得を省略する。"""
    return (
        not message.author.bot
        and not message.webhook_id
        and not message.is_system()
        and sum(r.count for r in message.reactions) >= threshold
    )


async def summarize_reactions(message: discord.Message, threshold: int = DEFAULT_THRESHOLD) -> ReactionSummary | None:
    """本人とBotを除き、全種類を通して1人1票、表示順は絵文字ごとの実人数で決める。"""
    if not candidate(message, threshold):
        return None
    everyone: set[int] = set()
    ranking: list[tuple[int, str]] = []
    for reaction in message.reactions:
        users: set[int] = set()
        kinds = (
            (discord.ReactionType.normal, reaction.count - reaction.burst_count),
            (discord.ReactionType.burst, reaction.burst_count),
        )
        for kind, count in kinds:
            if count:
                async for user in reaction.users(type=kind, limit=count):
                    if not user.bot and user.id != message.author.id:
                        users.add(user.id)
        if users:
            everyone.update(users)
            ranking.append((-len(users), str(reaction.emoji)))
    if len(everyone) < threshold:
        return None
    ranking.sort()
    visible = tuple(label for _, label in ranking[:3])
    return ReactionSummary(visible, len(everyone))


class SmallAvatar(ui.Thumbnail):
    """discord.py 2.7 が未対応の Small サイズを送信時に指定する。"""

    def to_component_dict(self) -> dict[str, object]:
        """右下の投稿者アイコンを最小サイズにする。"""
        return {**super().to_component_dict(), "size": 4}


@cache
def _divider_png() -> bytes:
    """短文でも個別投稿の幅が揃うよう、横長の半透明の罫線を用意する。"""
    buffer = BytesIO()
    Image.new("RGBA", (1132, 2), (140, 145, 145, 65)).save(buffer, format="PNG")
    return buffer.getvalue()


def divider_file() -> discord.File:
    """Discordへの送信ごとに使い切りの添付ファイルを返す。"""
    return discord.File(BytesIO(_divider_png()), filename="divider.png")


def _quote(message: discord.Message) -> str:
    """同じ場所の返信元だけを、発言の抜粋から元投稿に飛べる引用として表示する。"""
    reference = message.reference
    if not reference or reference.channel_id != message.channel.id or not isinstance(reference.resolved, discord.Message):
        return ""
    reply = reference.resolved
    # 絵文字でリンクが分割されて長くなる場合は、従来の短い引用を試す。
    for limit in (QUOTE_PREVIEW_LENGTH, REPLY_PREVIEW_LENGTH):
        preview = reply_preview(reply.clean_content, limit=limit).strip()
        quote = link_around_emoji(preview, reply.jump_url)
        if reply.jump_url in quote and discord_length(quote) <= MAX_QUOTE:
            return f"> {quote}\n"
    return f"> [返信元を見る]({reply.jump_url})\n"


def _body(message: discord.Message) -> str:
    """発言だけを太字にして、URLや既存のMarkdownの表示を保つ。"""
    text = message.clean_content
    if message.stickers:
        text += " " + " ".join(sticker.name for sticker in message.stickers)
    if discord_length(text) > MAX_TEXT:
        text = text.encode("utf-16-le")[: MAX_TEXT * 2].decode("utf-16-le", errors="ignore") + "…"
    text = text.strip()
    if not text:
        return "添付・メディア"
    if any(marker in text for marker in ("```", "**", "||")):
        return text
    lines = []
    for line in text.split("\n"):
        if not line.strip() or line.startswith((">", "# ", "## ", "### ", "-# ")) or "https://" in line or "http://" in line:
            lines.append(line)
        else:
            lines.append(f"**{line.strip()}**")
    # 改行の多い投稿でも、引用・投稿者情報を含む全体を4000文字以内に収める。
    emphasized = "\n".join(lines)
    return emphasized if discord_length(emphasized) <= MAX_FORMATTED_TEXT else text


def render_post(message: discord.Message, top: ReactionSummary) -> ui.LayoutView:
    """本文と画像を上に、投稿者・元の投稿日時・リアクションとリンクを罫線の下に配置する。"""
    card = ui.Container(ui.TextDisplay(_quote(message) + _body(message)), accent_colour=0xEDB447)
    if image := first_image(message):
        card.add_item(ui.MediaGallery(discord.MediaGalleryItem(image, description="元の投稿の画像")))
    card.add_item(ui.MediaGallery(discord.MediaGalleryItem("attachment://divider.png", description="区切り線")))
    author = message.author
    name = discord.utils.escape_markdown(author.display_name)
    date = discord.utils.format_dt(message.created_at, style="f")
    labels = "".join(top.emojis)
    details = f"{labels} **{top.people}人**　{message.channel.mention}　[元の投稿を見る]({message.jump_url})"
    if message.attachments:
        details += f"　添付 {len(message.attachments)}件"
    card.add_item(
        ui.Section(
            ui.TextDisplay(f"-# {name}  {date}"),
            ui.TextDisplay(details),
            accessory=SmallAvatar(author.display_avatar.url, description=author.display_name),
        )
    )
    return ui.LayoutView(timeout=None).add_item(card)


def first_image(message: discord.Message) -> str | None:
    """スポイラー添付を避け、画像のない投稿ではリンク先のプレビューも探す。"""
    for attachment in message.attachments:
        if not attachment.is_spoiler() and (attachment.content_type or "").startswith("image/"):
            return attachment.url
    if not message.flags.suppress_embeds and not message.attachments and "||" not in message.clean_content:
        for original in message.embeds:
            if original.image.url or original.thumbnail.url:
                return original.image.url or original.thumbnail.url
    return None
