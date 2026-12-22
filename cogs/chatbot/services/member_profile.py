import base64
import json
from contextlib import suppress
from typing import Any

import aiohttp
import discord

PROFILE_IMAGES = ("display_avatar", "global_avatar", "display_banner", "global_banner")


async def member_profile(
    guild: discord.Guild, client: discord.Client, user_id: int, image: str | None
) -> str | list[dict[str, Any]]:
    """現在のサーバーメンバーの公開情報と、指定されたプロフィール画像を返します。

    Args:
        guild: 呼び出し元のサーバー。
        client: バナーなどのグローバル情報を補完するDiscordクライアント。
        user_id: 詳細を確認するメンバー。
        image: モデルに画像として渡す項目。未指定の場合は情報だけを返します。

    Returns:
        プロフィールのJSON、またはJSONと静止画を含むツール出力。

    Raises:
        discord.HTTPException: サーバーへの所属を確認できない場合。
        ValueError: 未対応の画像が指定された場合。

    """
    if image is not None and image not in PROFILE_IMAGES:
        message = "プロフィール画像の種類が不正です。"
        raise ValueError(message)
    member = await guild.fetch_member(user_id)
    user: discord.User | discord.Member = member
    # グローバル情報の取得に失敗しても、所属確認済みのメンバー情報は利用する。
    with suppress(discord.HTTPException, aiohttp.ClientError, TimeoutError):
        user = await client.fetch_user(member.id)
    avatar = user.avatar or user.default_avatar
    assets = {
        "display_avatar": member.guild_avatar or avatar,
        "global_avatar": avatar,
        "display_banner": member.guild_banner or user.banner,
        "global_banner": user.banner,
    }
    profile = _public_fields(member, user)
    profile.update({key: asset.url if asset else None for key, asset in assets.items()})
    if image is not None:
        asset = assets[image]
        profile["requested_image"] = image
        if asset is None:
            profile["image_error"] = "指定された画像を取得できません。"
        else:
            try:
                content = await asset.replace(format="png", size=512).read()
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
                profile["image_error"] = "Discordから画像を読み込めませんでした。"
            else:
                encoded = base64.b64encode(content).decode("ascii")
                return [
                    {"type": "input_text", "text": json.dumps(profile, ensure_ascii=False)},
                    {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"},
                ]
    return json.dumps(profile, ensure_ascii=False)


def _public_fields(member: discord.Member, user: discord.User | discord.Member) -> dict[str, Any]:
    """公開プロフィールの項目だけを選び、非公開のアカウント設定や管理情報を除きます。"""
    primary = user.primary_guild
    return {
        "user_id": str(member.id),
        "username": user.name,
        "discriminator": user.discriminator,
        "global_name": user.global_name,
        "display_name": member.display_name,
        "nickname": member.nick,
        "bot": user.bot,
        "system": user.system,
        "created_at": user.created_at.isoformat(),
        "joined_at": member.joined_at.isoformat() if member.joined_at else None,
        "boosting_since": member.premium_since.isoformat() if member.premium_since else None,
        "roles": [{"id": str(role.id), "name": role.name} for role in member.roles if not role.is_default()],
        "display_color": str(member.colour),
        "accent_color": str(user.accent_color) if user.accent_color is not None else None,
        "public_flags": [flag.name for flag in user.public_flags.all()],
        "guild_avatar": member.guild_avatar.url if member.guild_avatar else None,
        "guild_banner": member.guild_banner.url if member.guild_banner else None,
        "default_avatar": user.default_avatar.url,
        "avatar_decoration": user.avatar_decoration.url if user.avatar_decoration else None,
        "collectibles": [{"label": item.label, "url": item.static.url} for item in user.collectibles],
        "primary_guild": {
            "id": str(primary.id) if primary.id is not None else None,
            "tag": primary.tag,
            "badge": primary.badge.url if primary.badge else None,
        }
        if primary.identity_enabled
        else None,
    }
