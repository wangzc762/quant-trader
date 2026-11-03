"""空窗 K 线必须能被下游识别（backend/engine/qbot_strategies.py）。

背景：`_evaluate_symbol_uncached` 在 K 线为空或不足 35 根时返回 score=0.5 的
「中性」结果。下游（screener / backtest）只看到 0.5，分不清「真的中性」和
「根本没数据」，回测因此在空窗日也成交（已造成过假收益）。

本文件钉住新增的两个键：
1. 空窗：`evaluable is False`、`data_gap == "bars"`，score 仍为 0.5（旧调用方
   行为不变），signals 为空，summary 文案与实现一起钉住；
2. 正常路径（180 根 K 线）：`evaluable is True`、`data_gap is None`；
3. 经过 `evaluate_symbol` 的 TTL 缓存包装（deepcopy）后两个键仍在，且调用方
   就地改「缓存命中」拿到的那份不会污染缓存。

全程不联网、不读库：K 线直接 patch `_fetch_daily_bars`；资金流因子与自定义
权重都与本用例无关，固定成「不参与」，保证离线可重复。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs

# 空窗 summary 的文案：需求允许保留原文案，这里把它钉住，改文案必须同步改测试。
_GAP_SUMMARY = "历史K线不足，暂按中性处理"

_AS_OF = "2025-06-18"   # 固定历史日期：缓存 TTL 走 6 小时档，不会在用例内过期


def _mk_df(rows: int = 180) -> pd.DataFrame:
    """造一段走势平滑的 OHLCV；列与 `test_bars_window._mk_df` 同款。"""
    days = pd.bdate_range("2025-01-02", periods=rows)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in days],
        "open": [10.0 + i * 0.01 for i in range(rows)],
        "high": [10.5 + i * 0.01 for i in range(rows)],
        "low": [9.5 + i * 0.01 for i in range(rows)],
        "close": [10.2 + i * 0.01 for i in range(rows)],
        "volume": [1000] * rows,
        "amount": [10000] * rows,
    })


class QbotEvaluableTest(unittest.TestCase):
    """`evaluable` / `data_gap` 的取值，以及缓存包装的透传。"""

    def setUp(self):
        qs.clear_eval_cache()
        self.addCleanup(qs.clear_eval_cache)

    def _bars(self, df):
        """把 K 线取数固定成给定 DataFrame（None 表示取不到）。"""
        return mock.patch.object(qs, "_fetch_daily_bars", return_value=df)

    def _offline_factors(self):
        """资金流因子与自定义权重与本用例无关：固定成不参与，避免联网/读配置。"""
        stack = ExitStack()
        stack.enter_context(mock.patch(
            "backend.engine.fund_flow.fund_flow_signal", return_value=None))
        stack.enter_context(mock.patch.object(
            qs, "_get_custom_weights", return_value=None))
        return stack

    def _assert_gap(self, result: dict, label: str = "") -> None:
        """空窗返回值的完整断言（score 必须仍是 0.5，向后兼容）。"""
        with self.subTest(case=label or "空窗"):
            self.assertIs(result["evaluable"], False)
            self.assertEqual(result["data_gap"], "bars")
            self.assertEqual(result["score"], 0.5)
            self.assertEqual(result["signals"], [])
            self.assertEqual(result["summary"], _GAP_SUMMARY)
            self.assertIn("model_extensions", result)

    def test_short_bars_is_not_evaluable(self):
        """只有 20 根 K 线（< 35）：标成数据缺口，不能当成真中性。"""
        with self._bars(_mk_df(20)), self._offline_factors():
            result = qs._evaluate_symbol_uncached("600519", "stock", as_of_date=_AS_OF)
        self._assert_gap(result, "20 根")

    def test_empty_or_missing_bars_is_not_evaluable(self):
        """空 df、None、以及 34 根（差一根到门槛）都算空窗。"""
        cases = (
            ("空 df", _mk_df(0)),
            ("None", None),
            ("34 根", _mk_df(34)),
        )
        for label, df in cases:
            with self._bars(df), self._offline_factors():
                result = qs._evaluate_symbol_uncached(
                    "600519", "stock", as_of_date=_AS_OF)
            self._assert_gap(result, label)

    def test_normal_bars_is_evaluable(self):
        """180 根 K 线走完整因子链路：显式 evaluable=True、data_gap=None。"""
        with self._bars(_mk_df(180)), self._offline_factors():
            result = qs._evaluate_symbol_uncached("600519", "stock", as_of_date=_AS_OF)
        self.assertIs(result["evaluable"], True)
        self.assertIsNone(result["data_gap"])
        self.assertGreater(len(result["signals"]), 0, "正常路径应当算出因子信号")
        self.assertGreaterEqual(result["score"], 0.0)
        self.assertLessEqual(result["score"], 1.0)

    def test_cache_wrapper_keeps_gap_keys_and_deepcopies(self):
        """`evaluate_symbol` 两次都带缺口标记，且返回的是各自独立的 dict。"""
        calls = []

        def fake_bars(code, instrument_type=None, *, as_of_date=None):
            calls.append((code, instrument_type, as_of_date))
            return _mk_df(20)

        with mock.patch.object(qs, "_fetch_daily_bars", side_effect=fake_bars), \
                self._offline_factors():
            first = qs.evaluate_symbol("600519", "stock", as_of_date=_AS_OF)
            second = qs.evaluate_symbol("600519", "stock", as_of_date=_AS_OF)
            self.assertEqual(len(calls), 1, "同参数第二次必须是缓存命中")

            # 同一条断言跑两次：首次（未命中）与第二次（命中）都要透传两个键
            self._assert_gap(first, "首次计算")
            self._assert_gap(second, "缓存命中")
            self.assertIsNot(first, second, "缓存命中必须返回 deepcopy 的独立 dict")

            # 就地改「命中」拿到的那份，不能把缓存里的标记改脏
            second["evaluable"] = True
            second["data_gap"] = None
            second["signals"].append({"name": "伪造的信号", "vote": 1.0})
            third = qs.evaluate_symbol("600519", "stock", as_of_date=_AS_OF)
            self.assertEqual(len(calls), 1, "改副本后仍应命中缓存")
            self._assert_gap(third, "改副本后再取")

    def test_cache_wrapper_normal_path_keeps_keys(self):
        """正常路径经过缓存包装后同样显式带 evaluable=True / data_gap=None。"""
        with self._bars(_mk_df(180)), self._offline_factors():
            first = qs.evaluate_symbol("600519", "stock", as_of_date=_AS_OF)
            second = qs.evaluate_symbol("600519", "stock", as_of_date=_AS_OF)
        for label, result in (("首次计算", first), ("缓存命中", second)):
            with self.subTest(case=label):
                self.assertIs(result["evaluable"], True)
                self.assertIsNone(result["data_gap"])
        self.assertIsNot(first, second)


if __name__ == "__main__":
    unittest.main(verbosity=2)
