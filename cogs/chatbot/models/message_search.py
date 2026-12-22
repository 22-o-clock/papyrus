"""Discordの投稿検索で利用するツール引数と検索条件。"""

import datetime
from typing import Annotated, Any, Literal

import discord
from pydantic import BaseModel, Field

SEARCH_LIMIT = 25
SEARCH_MAX_OFFSET = 9975

Snowflake = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]
Ids = Annotated[list[Snowflake], Field(min_length=1, max_length=100)]
ChannelIds = Annotated[list[Snowflake], Field(min_length=1, max_length=500)]
Filename = Annotated[str, Field(min_length=1, max_length=1024)]
Has = Literal["image", "video", "link", "file", "-image", "-video", "-link", "-file"]


class MessageSearch(BaseModel, strict=True, extra="forbid"):
    """ツール定義と実行時の検証で同じ検索条件を使用します。"""

    query: str | None = Field(None, max_length=1024, description="本文の検索語。")
    channel_id: Snowflake | ChannelIds | None = Field(None, description="対象チャンネルID。複数指定可。nullならサーバー全体。")
    author_id: Snowflake | Ids | None = Field(None, description="投稿者ID。複数指定可。")
    mentions: Ids | None = Field(None, description="メンションされたユーザーのID。")
    replied_to_message_id: Ids | None = Field(None, description="返信先の投稿ID。指定した投稿への直接の返信を探す。")
    has: list[Has] | None = Field(None, min_length=1, description="画像・動画・リンク・添付の有無。なしは - を付ける。")
    attachment_filename: list[Filename] | None = Field(None, min_length=1, max_length=100, description="添付ファイル名。")
    attachment_extension: list[Filename] | None = Field(None, min_length=1, max_length=100, description="拡張子。例: png")
    pinned: bool | None = Field(None, description="trueはピン留め済み、falseは未ピン留め。")
    after: str | None = Field(None, description="開始日時(タイムゾーン付きISO 8601)。")
    before: str | None = Field(None, description="終了日時(タイムゾーン付きISO 8601)。")
    sort: Literal["newest", "oldest", "relevance"] | None = Field(None, description="新着順(既定)・古い順・関連度順。")
    limit: int | None = Field(None, ge=1, le=SEARCH_LIMIT, description="nullなら25件。")
    offset: int | None = Field(None, ge=0, le=SEARCH_MAX_OFFSET, description="追加取得位置。nullなら0。")

    @classmethod
    def tool_properties(cls) -> dict[str, Any]:
        """全引数を必須とする関数ツール向けに既定値の指定を外します。"""
        properties = cls.model_json_schema()["properties"]
        for field in properties.values():
            field.pop("default", None)
            field.pop("title", None)
        return properties

    def params(self) -> dict[str, Any]:
        """Discordの検索API用に配列、時系列、並べ替え、真偽値を変換します。"""
        params: dict[str, Any] = {"limit": self.limit or SEARCH_LIMIT, "offset": self.offset or 0}
        if self.sort == "relevance":
            params["sort_by"] = "relevance"
        else:
            params.update(sort_by="timestamp", sort_order="asc" if self.sort == "oldest" else "desc")
        if self.query is not None:
            params["content"] = self.query
        if self.pinned is not None:
            params["pinned"] = "true" if self.pinned else "false"
        for key in (
            "channel_id",
            "author_id",
            "mentions",
            "replied_to_message_id",
            "has",
            "attachment_filename",
            "attachment_extension",
        ):
            values = getattr(self, key)
            if values is not None:
                params[key] = list(dict.fromkeys(values)) if isinstance(values, list) else [values]
        for raw, key in ((self.after, "min_id"), (self.before, "max_id")):
            if raw is not None:
                value = datetime.datetime.fromisoformat(raw)
                if value.utcoffset() is None:
                    error_message = "検索日時にはタイムゾーンを指定してください。"
                    raise ValueError(error_message)
                params[key] = str(discord.utils.time_snowflake(value))
        if "min_id" in params and "max_id" in params and int(params["min_id"]) >= int(params["max_id"]):
            error_message = "開始日時は終了日時より前にしてください。"
            raise ValueError(error_message)
        return params
