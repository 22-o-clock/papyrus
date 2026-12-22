from io import BytesIO
from zipfile import ZipFile

from discord import File, TextChannel, Thread, Webhook

from core.tools.discord_markdown import DISCORD_CONTENT_LIMIT, discord_length

MAX_WEBHOOK_FILES = 10


def _available_filename(files: list[File], name: str) -> str:
    """投稿に元からある添付と同名にならないようにする。"""
    while any(file.filename.removeprefix("SPOILER_") == name for file in files):
        name = "original-" + name
    return name


def _make_file_slots(files: list[File], count: int) -> None:
    """添付枠が足りない場合だけ、必要最小限の既存添付をひとつのZIPにまとめる。"""
    if len(files) + count <= MAX_WEBHOOK_FILES:
        return
    keep = MAX_WEBHOOK_FILES - count - 1
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for index, file in enumerate(files[keep:], 1):
            name = file.filename.replace("\\", "/").split("/")[-1]
            archive.writestr(f"{index}-{name}", file.fp.read())
    buffer.seek(0)
    name = _available_filename(files, "attachments.zip")
    files[keep:] = [File(buffer, filename=name, spoiler=any(f.spoiler for f in files[keep:]))]


def webhook_content(body: str, files: list[File], *, prefix: str = "", suffix: str = "") -> str:
    """送信上限を超えた場合だけ、原文をUTF-8の添付に移して引用と付加情報を残す。"""
    content = prefix + body + suffix
    if discord_length(content) <= DISCORD_CONTENT_LIMIT:
        return content

    name = _available_filename(files, "message.txt")
    notice = f"📄 本文は添付の {name} に保存しました。"
    content = prefix + notice + suffix
    extra = [File(BytesIO(body.encode("utf-8")), filename=name)] if body else []
    if discord_length(content) > DISCORD_CONTENT_LIMIT:
        # 引用のリンクや取得不能の添付名だけで上限を超える場合も情報を落とさない。
        metadata = _available_filename(files, "metadata.txt")
        extra.append(File(BytesIO((prefix + suffix).encode("utf-8")), filename=metadata))
        content = (notice + "\n" if body else "") + f"付加情報は添付の {metadata} に保存しました。"
    _make_file_slots(files, len(extra))
    files.extend(extra)
    return content


async def fetch_webhook(channel: TextChannel | Thread, *, name: str | None = None) -> Webhook:
    """メッセージ送信に使えるトークン付きWebhookを取得または作成する。

    Discord APIのチャンネルWebhook一覧にはWebhookトークンが含まれないため、
    既存Webhookをそのまま返すと ``Webhook.send`` が失敗する。名前を指定した
    場合は同名の既存Webhookをボット認証で削除して再作成する。
    """
    if isinstance(channel, Thread):
        if not isinstance(channel.parent, TextChannel):
            error_message = f"thread's parent should be TextChannel, actually got {type(channel)}"
            raise TypeError(error_message)

        channel = channel.parent

    if hooks := await channel.webhooks():
        if name is None:
            return hooks[0]

        for hook in hooks:
            if hook.name == name:
                await hook.delete(reason="Webhookトークンを再取得するため")
                break

    webhook_name = "bot-webhook-" + channel.name if name is None else name
    return await channel.create_webhook(name=webhook_name)
