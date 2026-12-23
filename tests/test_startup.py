# ruff: noqa: PT009 -- unittestの標準アサーションを使用。
"""起動時の計測区間と再接続時の動作を検証する。"""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from main import MyBot, load_cogs


class StartupTest(unittest.IsolatedAsyncioTestCase):
    async def test_first_ready_only(self) -> None:
        """初回だけ同期後の時間と合計時間を別々に記録する。"""
        bot = object.__new__(MyBot)
        bot.startup_started = 12.0
        bot._setup_finished = 15.5
        with patch("main.perf_counter", return_value=17.0), self.assertLogs("cogs.startup", level="INFO") as log:
            await bot.on_ready()
            await bot.on_ready()
        self.assertEqual(
            [record.getMessage() for record in log.records],
            ["Startup stage=gateway_ready duration=1.500s", "Startup ready total=5.000s"],
        )

    async def test_cog_durations(self) -> None:
        """各Cogの開始から完了までを個別に計測する。"""
        with (
            patch("main.admin.setup", new_callable=AsyncMock),
            patch("main.starboard.setup", new_callable=AsyncMock),
            patch("main.perf_counter", side_effect=[1.0, 2.0, 2.0, 5.0]),
            self.assertLogs("cogs.startup", level="INFO") as log,
        ):
            await load_cogs(Mock(), Mock(), Mock(), ("admin", "starboard"))
        self.assertEqual(
            [record.getMessage() for record in log.records],
            ["Startup stage=cog.admin duration=1.000s", "Startup stage=cog.starboard duration=3.000s"],
        )
