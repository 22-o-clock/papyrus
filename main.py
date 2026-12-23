from __future__ import annotations

import json
import os
from logging import config, getLogger
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

import dotenv
from discord import Intents
from discord.ext import commands

from cogs import (
    admin,
    agree,
    api_usage,
    audit,
    chatbot,
    cynicism,
    hwh,
    monitor,
    moving,
    poll,
    remind,
    speak,
    spotify_embed,
    starboard,
    talkdata,
    voice,
    voicevox,
)
from cogs.chatbot.repositories.schema import CHATBOT_DATABASE_SCHEMA, create_chatbot_tables
from core.db import create_session_factory, create_tables, dispose_engine, init_engine
from core.runtime_environment import AVAILABLE_COG_NAMES, configure_runtime_environment, get_runtime_environment

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

startup_logger = getLogger("cogs.startup")


def log_stage(stage: str, started: float) -> float:
    """直前の処理にかかった秒数を記録し、次の処理の開始時刻を返す。"""
    now = perf_counter()
    startup_logger.info("Startup stage=%s duration=%.3fs", stage, now - started)
    return now


async def load_cogs(
    bot: commands.Bot,
    session_factory: async_sessionmaker,
    chatbot_session_factory: async_sessionmaker,
    enabled_cogs: tuple[str, ...],
) -> None:
    """検証済みのCogだけを既定順にロードします。"""
    loaders: dict[str, Callable[[], Awaitable[None]]] = {
        "admin": lambda: admin.setup(bot),
        "agree": lambda: agree.setup(bot),
        "audit": lambda: audit.setup(bot),
        "api_usage": lambda: api_usage.setup(bot, chatbot_session_factory),
        "chatbot": lambda: chatbot.setup(bot, chatbot_session_factory),
        "cynicism": lambda: cynicism.setup(bot, session_factory),
        "hwh": lambda: hwh.setup(bot),
        "monitor": lambda: monitor.setup(bot),
        "moving": lambda: moving.setup(bot),
        "poll": lambda: poll.setup(bot, session_factory),
        "remind": lambda: remind.setup(bot, session_factory),
        "speak": lambda: speak.setup(bot),
        "spotify_embed": lambda: spotify_embed.setup(bot),
        "starboard": lambda: starboard.setup(bot, session_factory),
        "talkdata": lambda: talkdata.setup(bot, session_factory),
        "voice": lambda: voice.setup(bot, session_factory),
        "voicevox": lambda: voicevox.setup(bot, session_factory),
    }
    if tuple(loaders) != AVAILABLE_COG_NAMES:
        message = "Cog loader registry does not match AVAILABLE_COG_NAMES"
        raise RuntimeError(message)

    for cog_name in enabled_cogs:
        started = perf_counter()
        await loaders[cog_name]()
        log_stage(f"cog.{cog_name}", started)


class MyBot(commands.Bot):
    _chatbot_engine: AsyncEngine | None = None
    startup_started: float | None = None
    _setup_finished: float | None = None

    async def setup_hook(self) -> None:
        """Discordログイン後の初期化とコマンド同期を計測する。"""
        if self.startup_started is None:
            self.startup_started = perf_counter()
        started = log_stage("before_setup", self.startup_started)
        session_factory = init_engine()
        chatbot_engine, chatbot_session_factory = create_session_factory(
            os.environ["CHATBOT_SUPABASE_CONNECTION_STRING"],
            search_path=f"{CHATBOT_DATABASE_SCHEMA},extensions,public",
        )
        self._chatbot_engine = chatbot_engine
        runtime = get_runtime_environment()
        log_stage("db_engines", started)
        await load_cogs(self, session_factory, chatbot_session_factory, runtime.enabled_cogs)
        if runtime.is_production:
            started = perf_counter()
            await create_tables()
            started = log_stage("tables", started)
            await create_chatbot_tables(chatbot_engine)
            log_stage("chatbot_tables", started)
        else:
            getLogger(__name__).info("Skipped shared database schema updates in debug environment")
        started = perf_counter()
        my_server = await self.fetch_guild(int(os.environ["SERVER_ID"]))
        started = log_stage("fetch_guild", started)
        self.tree.copy_global_to(guild=my_server)
        await self.tree.sync(guild=my_server)
        self._setup_finished = log_stage("command_sync", started)

    async def on_ready(self) -> None:
        """再接続では重複させず、初回の接続完了までの時間を記録する。"""
        if self._setup_finished is None or self.startup_started is None:
            return
        ready = log_stage("gateway_ready", self._setup_finished)
        self._setup_finished = None
        startup_logger.info("Startup ready total=%.3fs", ready - self.startup_started)

    async def close(self) -> None:
        await dispose_engine()
        if self._chatbot_engine is not None:
            await self._chatbot_engine.dispose()
            self._chatbot_engine = None
        await super().close()


def main() -> None:
    """設定の読み込み開始から初回の接続完了までを計測する。"""
    started = perf_counter()
    dotenv.load_dotenv()
    configure_runtime_environment()

    with Path("./log/logging_conf.json").open("r", encoding="utf-8") as f:
        config.dictConfig(json.load(f))

    cogs_logger = getLogger("cogs")
    cogs_logger.setLevel(os.getenv("LOG_LEVEL", "WARNING"))

    bot = MyBot(command_prefix="!?", intents=Intents.all())
    bot.startup_started = started
    bot.run(os.environ["DISCORD_BOT_TOKEN"])


if __name__ == "__main__":
    main()
