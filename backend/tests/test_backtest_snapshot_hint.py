"""拒写快照 → 预取落空 → 「K 线缓存为空」时，报错必须能自解释。

背景（2026-11-20 实测）：`bar_store.save_bars()` 对非线上集合（实验快照，
例如 `QUANT_BARS_COLLECTION=daily_bars_frozen`）默认整批拒写并返回 0。在冻结
集合上跑 `backend/scripts/backtest_walk_forward.py`、**不传** `--bars-offline`、
窗口终点又晚于快照末日时，`run()` 会返回：

    回测未完成（status='error'）：universe=645 只，但 K 线缓存为空：
    prefetch 没有取到数据（检查 bar_store/日线库）

方向是对的（fail-closed），但这句话把人引向「查日线库」——库其实是好的，真实
链路是「拒写 → 预取结果没有落库 → 引擎拿不到数据」，正确动作是加
`--bars-offline`（只读离线模式）或显式 `QUANT_BARS_ALLOW_SNAPSHOT_WRITE=1`。

本文件守住四件事（对应 ``BacktestEngine._snapshot_readonly_hint()``）：

1. 不可写 + 缓存空 → 原文本逐字不变，**追加**的提示带集合名与两条出路；
2. 可写 + 缓存空 → 一字不加；
3. 不可写 + 缓存不空 → 一字不加（帧在、只是日期不在窗口内，与拒写无关）；
4. 探测 `bar_store.write_allowed()` 抛异常 → 退回原文本，不抛。

全部打桩：不连 Mongo、不联网（`prefetch_bars` / `_bars_cache` / 全局配置 /
`bar_store._coll` / `load_bars` 全部 mock）。
"""
from __future__ import annotations

import contextlib
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

# 引擎初始化 / 卖出印花税 / 基准都会读全局配置。打桩掉，避免读 config.yaml，
# 更避免 get_db() 连 MongoDB（连接失败要等 5 秒超时）。
APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003, "commission_min": 5.0,
        "stamp_duty_rate": 0.001, "lot_size": 100,
    },
}

BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}

# 改动前 `_empty_days_reason()` 在「缓存为空」分支的原文：逐字不变是硬约束，
# 本文件所有用例都拿它当基准（只允许在后面追加）。
BASE_ERROR = ("universe=3 只，但 K 线缓存为空："
              "prefetch 没有取到数据（检查 bar_store/日线库）")
HINT_MARK = "是实验快照，默认只读"
HINT_ACTION = "请加 --bars-offline，或设 QUANT_BARS_ALLOW_SNAPSHOT_WRITE=1"
FROZEN = "daily_bars_frozen"
EXPECTED_HINT = (f"（当前集合 {FROZEN} {HINT_MARK}；{HINT_ACTION}）")


def _frame(dates: list[str]) -> pd.DataFrame:
    """最小日线帧：`_get_trading_days` 只读 date 列，够用即可。"""
    return pd.DataFrame({"date": list(dates), "close": [10.0] * len(dates)})


def _stamp() -> float:
    return time.time()


class SnapshotHintCase(unittest.TestCase):
    """统一打桩：全局配置、bar_store 的库访问、K 线缓存。"""

    def setUp(self):
        # 缓存是模块级全局，别的测试文件也会写它：进出都复位，避免串味。
        self._cache_backup = dict(qs._bars_cache)
        self.addCleanup(self._restore_bars_cache)
        qs._bars_cache.clear()

        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(bt, "_snapshot_db_missing", False),
            mock.patch.object(qs, "extract_features", return_value=None),
            # 基准 K 线：None = 覆盖不足，不读库、不联网。
            mock.patch.object(qs.bar_store, "load_bars", return_value=None),
            # 数据版本快照：_build_result 会查一次库，直接判无库。
            mock.patch.object(qs.bar_store, "_coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _restore_bars_cache(self):
        qs._bars_cache.clear()
        qs._bars_cache.update(self._cache_backup)

    def _engine(self, **overrides):
        cfg = dict(BASE_CFG)
        cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
        cfg["universe"] = list(BASE_CFG["universe"])
        cfg.update(overrides)
        return bt.BacktestEngine(cfg)

    @staticmethod
    def _blocked(coll=FROZEN):
        """`write_allowed()` 返回 False 且集合名固定的上下文。"""
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch("backend.engine.bar_store.write_allowed", return_value=False))
        stack.enter_context(mock.patch("backend.engine.bar_store.COLL", coll))
        return stack

    @staticmethod
    def _writable():
        return mock.patch("backend.engine.bar_store.write_allowed", return_value=True)


class SnapshotHintBlockedEmptyCacheTest(SnapshotHintCase):
    """不可写 + 缓存为空：原文逐字保留，追加一句带集合名的补救提示。"""

    def test_hint_is_appended_with_collection_name_and_both_ways_out(self):
        eng = self._engine()
        with self._blocked(), mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertEqual(text, BASE_ERROR + EXPECTED_HINT)
        # 前半段逐字不变：提示只能是「追加」，不能改写原有措辞。
        self.assertTrue(text.startswith(BASE_ERROR), text)
        # 集合名必须出现（否则读者不知道该拿掉哪个环境变量）。
        self.assertIn(FROZEN, text)
        self.assertIn("当前集合", text)

    def test_hint_stays_on_one_line_and_within_budget(self):
        eng = self._engine()
        with self._blocked(), mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertNotIn("\n", text)
        self.assertNotIn("\r", text)
        # 硬约束：附加部分 ≤200 字符，否则原本一行能读完的报错会被撑成日志墙。
        self.assertLessEqual(len(text) - len(BASE_ERROR), 200)

    def test_long_or_dirty_collection_name_cannot_break_the_line(self):
        eng = self._engine()
        coll = "  " + "x" * 120 + "\n\tsecond   line  "
        with self._blocked(coll), mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertTrue(text.startswith(BASE_ERROR), text)
        self.assertNotIn("\n", text)
        self.assertNotIn("\t", text)
        self.assertLessEqual(len(text) - len(BASE_ERROR), 200)
        # 截断后仍能看出是哪个集合（保留前缀），并且明确标了省略。
        self.assertIn("x" * 48 + "…", text)
        self.assertNotIn("x" * 49, text)

    def test_missing_collection_name_falls_back_to_generic_wording(self):
        eng = self._engine()
        for value in ("", None):
            with self.subTest(COLL=value):
                with self._blocked(value), \
                        mock.patch.object(qs, "_bars_cache", {}):
                    text = eng._empty_days_reason()

                self.assertTrue(text.startswith(BASE_ERROR), text)
                # 取不到集合名就写「当前集合」，不能凭空造一个名字（更不能印 None）。
                self.assertIn("（当前集合是实验快照，默认只读；", text)
                self.assertNotIn("None", text)

    def test_allow_env_name_comes_from_bar_store_not_duplicated(self):
        """放行变量的名字从 bar_store 读：改名时提示不会跟着过期。"""
        eng = self._engine()
        with self._blocked(), mock.patch.object(qs, "_bars_cache", {}), \
                mock.patch("backend.engine.bar_store.ALLOW_SNAPSHOT_WRITE_ENV",
                           "QUANT_BARS_ALLOW_SNAPSHOT_WRITE_V2"):
            text = eng._empty_days_reason()

        self.assertIn("QUANT_BARS_ALLOW_SNAPSHOT_WRITE_V2=1", text)
        self.assertNotIn(HINT_ACTION, text)


class SnapshotHintNotAppendedTest(SnapshotHintCase):
    """只有「不可写 + 缓存空」这一态才追加；其余两态一字不加。"""

    def test_writable_and_empty_cache_keeps_original_text(self):
        eng = self._engine()
        with self._writable(), mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertEqual(text, BASE_ERROR)
        self.assertNotIn(HINT_MARK, text)

    def test_blocked_but_cache_not_empty_keeps_original_text(self):
        """帧在、只是日期全在窗口外：这是「数据覆盖不足」，与拒写无关。"""
        eng = self._engine()            # 窗口 2026-01-05 .. 2026-01-09
        cache = {
            code: (_frame(["2025-12-01", "2025-12-02"]), _stamp())
            for code in BASE_CFG["universe"]
        }
        with self._blocked(), mock.patch.object(qs, "_bars_cache", cache):
            text = eng._empty_days_reason()

        self.assertNotIn("K 线缓存为空", text)
        self.assertNotIn(HINT_MARK, text)
        self.assertIn("内无交易日", text)

    def test_blocked_with_frame_lacking_date_column_keeps_original_text(self):
        """帧不空但不贡献日历：仍属「缓存不空」，不该建议 --bars-offline。"""
        eng = self._engine()
        cache = {code: (pd.DataFrame({"close": [10.0]}), _stamp())
                 for code in BASE_CFG["universe"]}
        with self._blocked(), mock.patch.object(qs, "_bars_cache", cache):
            text = eng._empty_days_reason()

        self.assertNotIn(HINT_MARK, text)
        self.assertIn("帧无 date 列", text)

    def test_blocked_with_empty_universe_keeps_original_text(self):
        """universe 为空是配置故障，与快照拒写无关，不能抢答。"""
        eng = self._engine(universe=[], codes=["600519", "000858"])
        with self._blocked(), mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertIn("universe 为空", text)
        self.assertNotIn(HINT_MARK, text)


class SnapshotHintProbeFailureTest(SnapshotHintCase):
    """探测自身失败不能变成新故障：退回原文本，不抛、不改字。"""

    def test_write_allowed_exception_falls_back_to_original_text(self):
        eng = self._engine()
        with mock.patch("backend.engine.bar_store.write_allowed",
                        side_effect=RuntimeError("boom")), \
                mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()      # 不抛

        self.assertEqual(text, BASE_ERROR)

    def test_import_failure_falls_back_to_original_text(self):
        """`from backend.engine import bar_store` 失败也只是没有提示。"""
        real_import = __import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            # `from backend.engine import bar_store` → __import__("backend.engine",
            # fromlist=("bar_store",))；只拦这一种，其余 import 原样放行。
            if name == "backend.engine" and "bar_store" in (fromlist or ()):
                raise ImportError("simulated missing module")
            return real_import(name, globals, locals, fromlist, level)

        eng = self._engine()
        with mock.patch("builtins.__import__", side_effect=fake_import), \
                mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertEqual(text, BASE_ERROR)


class SnapshotHintRunWiringTest(SnapshotHintCase):
    """端到端：run() 的 error 文本就是要给跑批的人看的那一句。"""

    def test_run_error_carries_hint_to_caller(self):
        eng = self._engine()
        with self._blocked(), mock.patch.object(qs, "_bars_cache", {}), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None):
            result = eng.run("snapshot-hint-run")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], BASE_ERROR + EXPECTED_HINT)

    def test_run_error_stays_clean_when_writable(self):
        eng = self._engine()
        with self._writable(), mock.patch.object(qs, "_bars_cache", {}), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None):
            result = eng.run("snapshot-hint-clean")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], BASE_ERROR)


if __name__ == "__main__":
    unittest.main(verbosity=2)
