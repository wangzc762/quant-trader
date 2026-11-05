"""回测空交易日诊断：同一个「无交易日数据」必须能区分三种故障。

背景（2026-11-05 真实事故）：回测配置把代码清单写进 ``config["codes"]``
（引擎读的是 ``config["universe"]``），又把 ``max_etf_picks`` 放进
``risk_overrides``；16 个格子全部 ``status=error, error="无交易日数据"``，
一个字的线索都没有。根因是 ``run()`` 里唯一出口：

    trading_days = self._get_trading_days()
    if not trading_days:
        return self._build_result("error", "无交易日数据")

而 ``_get_trading_days()`` 只从 ``_bars_cache`` 里取每只标的的 ``df["date"]``，
于是下面三种完全不同的故障都变成同一个空列表：

1. universe 为空（配置键写错）→ 提示正确的键名并列出当前顶层配置键；
2. universe 有、但缓存里没有一只可用帧（无键 / 帧为 None）→ prefetch 失败；
3. 帧有数据、但窗口内没有交易日（或帧没有 date 列）→ 给出缓存覆盖区间。

本文件守住 ``_empty_days_reason()`` 的三态文本、互不相同、以及 ``run()``
的接线（error 就是该方法返回值，且只调用一次）。全部打桩，不联网、不连库：
``prefetch_bars`` / ``_bars_cache`` / 全局配置 / bar_store 全部 mock。
"""
from __future__ import annotations

import ast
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

def _cfg(**overrides) -> dict:
    """BASE_CFG 的深拷贝改法：risk_overrides / universe 不共享可变对象。"""
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


def _frame(dates: list[str]) -> pd.DataFrame:
    """最小日线帧：`_get_trading_days` 只读 date 列，够用即可。"""
    return pd.DataFrame({"date": list(dates), "close": [10.0] * len(dates)})


def _stamp() -> float:
    return time.time()


class _DiagnosticsCase(unittest.TestCase):
    """统一打桩：全局配置、bar_store（不连库）、extract_features、K 线缓存。"""

    def setUp(self):
        # _snapshot_db_missing 是模块级负缓存，会串到别的用例，逐例复位。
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
            # 数据版本快照：_calc_metrics/_build_result 会查一次库，直接判无库。
            mock.patch.object(qs.bar_store, "_coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _restore_bars_cache(self):
        qs._bars_cache.clear()
        qs._bars_cache.update(self._cache_backup)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))


class UniverseEmptyTest(_DiagnosticsCase):
    """状态 1：universe 为空 —— 提示正确的键，并列出当前顶层键名。"""

    def test_empty_universe_names_right_key_and_lists_config_keys(self):
        eng = self._engine(universe=[], codes=["600519", "000858"],
                           max_etf_picks=2)
        text = eng._empty_days_reason()

        self.assertIn("universe 为空", text)
        # 必须点名正确的键与常见错键，读者才知道该改哪一行
        self.assertIn("不是 codes/code_list", text)
        # 当前配置键按字典序列出：放错的 codes / max_etf_picks 要肉眼可见
        self.assertIn("'codes'", text)
        self.assertIn("'max_etf_picks'", text)

    def test_config_key_list_is_sorted_and_capped_at_eight(self):
        extras = {f"zz_extra_{i}": i for i in range(10)}
        eng = self._engine(universe=[], **extras)
        text = eng._empty_days_reason()

        keys = ast.literal_eval(text.split("当前配置键：", 1)[1])
        self.assertLessEqual(len(keys), 8, "键名最多列 8 个，避免一行刷屏")
        self.assertEqual(keys, sorted(keys), "键名必须按字典序，便于扫读")
        self.assertIn("universe", keys)


class EmptyCacheTest(_DiagnosticsCase):
    """状态 2：universe 有，但缓存里一只可用帧都没有。"""

    def test_empty_cache_reports_universe_count(self):
        eng = self._engine()
        with mock.patch.object(qs, "_bars_cache", {}):
            text = eng._empty_days_reason()

        self.assertIn("K 线缓存为空", text)
        self.assertIn("universe=3 只", text)
        self.assertIn("prefetch", text)

    def test_none_frame_counts_as_empty_cache(self):
        eng = self._engine()
        cache = {code: (None, _stamp()) for code in BASE_CFG["universe"]}
        with mock.patch.object(qs, "_bars_cache", cache):
            text = eng._empty_days_reason()

        self.assertIn("K 线缓存为空", text)
        self.assertIn("universe=3 只", text)


class OutOfWindowTest(_DiagnosticsCase):
    """状态 3：帧在，但窗口内没有交易日。"""

    def test_out_of_window_reports_coverage_and_counts(self):
        eng = self._engine()        # 窗口 2026-01-05 .. 2026-01-09
        cache = {
            "600519": (_frame(["2025-12-01", "2025-12-02",
                               "2025-12-03"]), _stamp()),
            "000858": (None, _stamp()),        # 无帧，不计入「已加载」
            "601318": (_frame(["2025-12-03", "2025-12-04"]), _stamp()),
        }
        with mock.patch.object(qs, "_bars_cache", cache):
            text = eng._empty_days_reason()

        self.assertIn("K 线已加载 2 只", text)
        self.assertIn("窗口 [2026-01-05, 2026-01-09]", text)
        self.assertIn("内无交易日", text)
        self.assertIn("2025-12-01..2025-12-04", text)
        self.assertIn("共 4 个不同日期", text)

    def test_missing_date_column_explains_why_coverage_is_unknown(self):
        eng = self._engine()
        cache = {"600519": (pd.DataFrame({"close": [10.0]}), _stamp())}
        with mock.patch.object(qs, "_bars_cache", cache):
            text = eng._empty_days_reason()

        self.assertIn("K 线已加载 1 只", text)
        self.assertIn("帧无 date 列", text)
        self.assertIn("无法确定覆盖区间", text)
        self.assertNotIn("缓存覆盖", text)


class NormalWindowTest(_DiagnosticsCase):
    """窗口内有交易日：run() 照常 done，不触发任何诊断文本。"""

    def test_non_empty_window_runs_done_without_diagnostic_text(self):
        eng = self._engine()
        days = ["2026-01-05", "2026-01-06", "2026-01-07",
                "2026-01-08", "2026-01-09"]
        cache = {code: (_frame(days), _stamp())
                 for code in BASE_CFG["universe"]}

        with mock.patch.object(qs, "_bars_cache", cache), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None), \
                mock.patch("backend.engine.backtest.evaluate_symbol",
                           return_value={"score": 0.5, "signals": []}), \
                mock.patch.object(qs, "get_open_price", return_value=10.0), \
                mock.patch.object(qs, "get_close_price", return_value=10.0):
            result = eng.run("diag-ok")

        self.assertEqual(result["status"], "done")
        self.assertIsNone(result["error"])
        self.assertEqual([p["date"] for p in result["nav_curve"]], days)
        for marker in ("universe 为空", "K 线缓存为空", "内无交易日"):
            self.assertNotIn(marker, result["error"] or "")


class DistinctTextsTest(_DiagnosticsCase):
    """三态文本互不相同且都非空（同一条错误里能读出区别）。"""

    def test_three_reasons_are_non_empty_and_mutually_distinct(self):
        reasons = []
        reasons.append(self._engine(universe=[])._empty_days_reason())
        with mock.patch.object(qs, "_bars_cache", {}):
            reasons.append(self._engine()._empty_days_reason())
        cache = {code: (_frame(["2025-12-01"]), _stamp())
                 for code in BASE_CFG["universe"]}
        with mock.patch.object(qs, "_bars_cache", cache):
            reasons.append(self._engine()._empty_days_reason())

        for text in reasons:
            self.assertTrue(text.strip(), "诊断文本不能为空")
        self.assertEqual(len(set(reasons)), 3, reasons)


class RunWiringTest(_DiagnosticsCase):
    """run() 的空交易日出口必须原样使用 _empty_days_reason()。"""

    def test_run_error_is_exactly_the_reason_and_reason_called_once(self):
        eng = self._engine()
        marker = "自定义诊断文案"

        with mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None), \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                                  return_value=[]), \
                mock.patch.object(bt.BacktestEngine, "_empty_days_reason",
                                  return_value=marker) as reason:
            result = eng.run("diag-run")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], marker)
        reason.assert_called_once_with()
        # 诊断只进 error 文本，不能顺手新增 metrics 键（已有测试对键集精确断言）
        self.assertEqual(set(result["metrics"]), {
            "skipped_no_data", "skipped_no_price", "exit_reasons",
            "data_snapshot", "selection_random_seed", "selection_rank",
            "selection_rank_requested", "max_etf_picks",
            "max_etf_picks_requested",
        })

    def test_run_wires_empty_universe_diagnostic_end_to_end(self):
        """不 mock _empty_days_reason：空 universe 跑完整 run() 要带上键名提示。"""
        eng = self._engine(universe=[], codes=["600519", "000858"])
        with mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None):
            result = eng.run("diag-universe")

        self.assertEqual(result["status"], "error")
        self.assertIn("universe 为空", result["error"])
        self.assertIn("'codes'", result["error"])


class _Unset:
    pass


_UNSET = _Unset()


class MislayedRiskOverrideTest(unittest.TestCase):
    """放错层级的参数必须 warning，不能静默失效。

    2026-11-05：`max_etf_picks` 被写进 `risk_overrides`，引擎只从顶层读，
    十六格读数全是「不限配额」——看起来像「这个参数没用」，实际是根本没生效。
    """

    @staticmethod
    def _config(risk_overrides=_UNSET):
        cfg = {
            "universe": ["600519"],
            "start_date": "2026-01-05",
            "end_date": "2026-01-09",
            "initial_cash": 100000,
            "top_n": 3,
        }
        if risk_overrides is not _UNSET:
            cfg["risk_overrides"] = risk_overrides
        return cfg

    def test_unknown_risk_override_warns_with_key_name(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING") as captured:
            bt.BacktestEngine(self._config({"max_stocks": 5, "max_etf_picks": 1}))
        text = "\n".join(captured.output)
        self.assertIn("max_etf_picks", text)
        self.assertIn("未识别键", text)
        # 正常键不能跟着一起报
        self.assertNotIn("'max_stocks'", text)

    def test_known_overrides_do_not_warn(self):
        cfg = self._config({
            "max_stocks": 5, "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
            "max_position_pct": 0.2, "stop_loss_mode": "pct",
            "atr_stop_multiplier": 2.0, "position_mode": "pct", "atr_risk_pct": 0.01,
        })
        with mock.patch.object(bt, "logger") as fake_logger:
            bt.BacktestEngine(cfg)
        fake_logger.warning.assert_not_called()

    def test_non_dict_risk_overrides_warns_and_does_not_crash(self):
        for value in (None, [], "x", 5):
            with self.subTest(value=value):
                with mock.patch.object(bt, "logger") as fake_logger:
                    engine = bt.BacktestEngine(self._config(value))
                self.assertGreater(engine.max_stocks, 0)
                if value is None or value == []:
                    # 空值/空表按「没配」处理，不必吵
                    fake_logger.warning.assert_not_called()
                else:
                    text = " ".join(str(c) for c in fake_logger.warning.call_args_list)
                    self.assertIn("应为对象", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
