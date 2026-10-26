"""信号复盘「按大盘档位拆分」的回归测试。

背景：同一套判断在防御日（沪深300 同时跌破 MA20/MA60）和非防御日的成绩
可能反向。混成一个命中率，会让模型把「防御日普遍下跌」的差成绩记到自己头上，
也会让「防御挡对了」看起来像「选股没边际」。

纯函数 + 一次带 mock 的集成测试，不依赖网络、不写库。
"""

import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

from backend.engine import signal_review as sr


def _bench_df(n: int = 80, flat: int = 60, drop_to: float = 90.0):
    """前 flat 根平在 100（不算防御），其后线性跌到 drop_to（算防御）。"""
    start = date(2026, 6, 1)
    rows = []
    for i in range(n):
        d = start + timedelta(days=i)
        if i < flat:
            close = 100.0
        else:
            step = (100.0 - drop_to) / max(1, n - flat)
            close = 100.0 - step * (i - flat + 1)
        rows.append({"date": d.isoformat(), "open": close, "close": close,
                     "high": close, "low": close, "volume": 1.0})
    return pd.DataFrame(rows)


def _code_df(dates, base: float = 10.0, gain: float = 1.05):
    """每根 open=base，close 按索引递增 gain 的幂，保证前向收益为正。"""
    rows = []
    for i, d in enumerate(dates):
        close = base * (gain ** i)
        rows.append({"date": d, "open": base, "close": close,
                     "high": close, "low": close, "volume": 1.0})
    return pd.DataFrame(rows)


class RegimeMapTest(unittest.TestCase):
    def test_decline_marks_defense(self):
        dates, flags = sr._regime_map(_bench_df())
        self.assertTrue(flags[-1], "跌破 MA20/MA60 应记为防御日")
        self.assertEqual(len(dates), len(flags))

    def test_flat_market_is_not_defense(self):
        dates, flags = sr._regime_map(_bench_df(n=80, flat=80))
        self.assertIs(flags[-1], False, "收盘不低于均线不该算防御")

    def test_short_history_still_judges_ma20(self):
        dates, flags = sr._regime_map(_bench_df(n=25, flat=25))
        self.assertIs(flags[0], None, "不足 20 根无法判断")
        self.assertIs(flags[-1], False)

    def test_empty_bars(self):
        self.assertEqual(sr._regime_map(None), ([], []))
        self.assertEqual(sr._regime_map(pd.DataFrame()), ([], []))


class RegimeAtTest(unittest.TestCase):
    def test_uses_latest_bar_not_future(self):
        dates, flags = sr._regime_map(_bench_df())
        day = dates[70]
        got = sr._regime_at(dates, flags, day)
        # 70 已在下跌段内 → 防御
        self.assertEqual(got, "defense")
        # 更早的普通日仍应是 normal
        self.assertEqual(sr._regime_at(dates, flags, dates[30]), "normal")

    def test_unknown_before_history(self):
        dates, flags = sr._regime_map(_bench_df())
        self.assertEqual(sr._regime_at(dates, flags, "2020-01-01"), "unknown")

    def test_unknown_when_no_flags(self):
        self.assertEqual(sr._regime_at([], [], "2026-10-20"), "unknown")


class ReviewIntegrationTest(unittest.TestCase):
    """review() 的 by_regime 必须真的把防御日/非防御日分开。"""

    def _run(self, rows, bench, code_df):
        def fake_load(code):
            if code == "IDX000300":
                return bench
            return code_df
        with mock.patch("backend.storage.list_signals", return_value=rows), \
             mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=fake_load):
            return sr.review(limit=50, save=False)

    def test_splits_defense_and_normal(self):
        bench = _bench_df()
        dates = [str(x)[:10] for x in bench["date"].tolist()]
        code_df = _code_df(dates)
        rows = [
            {"stock_code": "510880", "action": "买入", "confidence": 0.7,
             "created_at": dates[30], "reasoning": "技术综合评分0.70", "mode": "real"},
            {"stock_code": "510880", "action": "买入", "confidence": 0.7,
             "created_at": dates[70], "reasoning": "技术综合评分0.70", "mode": "real"},
        ]
        r = self._run(rows, bench, code_df)
        self.assertTrue(r.get("available"))
        by_regime = r.get("by_regime") or {}
        self.assertIn("非防御日", by_regime)
        self.assertIn("防御日", by_regime)
        self.assertEqual(by_regime["非防御日"]["n"], 1)
        self.assertEqual(by_regime["防御日"]["n"], 1)

    def test_hold_not_counted_in_regime(self):
        bench = _bench_df()
        dates = [str(x)[:10] for x in bench["date"].tolist()]
        code_df = _code_df(dates)
        rows = [
            {"stock_code": "510880", "action": "持有", "confidence": 0.6,
             "created_at": dates[70], "reasoning": "技术综合评分0.55", "mode": "real"},
        ]
        r = self._run(rows, bench, code_df)
        self.assertEqual((r.get("by_regime") or {}), {},
                         "持有信号不判命中，也不该进档位分档")


class CalibrationPromptRegimeTest(unittest.TestCase):
    """校准 prompt 里要把「防御档命中率」单独说出来。"""

    def _render(self, payload):
        from backend.engine import analyst
        with mock.patch("backend.engine.signal_review.latest",
                        return_value=payload):
            return analyst._review_calibration()

    def test_regime_line_rendered(self):
        out = self._render({
            "available": True,
            "overall": {"buy": {"n": 24, "hit_rate": 0.375},
                        "sell": {"n": 5, "hit_rate": 0.4}},
            "by_regime": {"防御日": {"n": 21, "hit_rate": 0.381},
                          "非防御日": {"n": 3, "hit_rate": 0.667}},
            "execution": {"filled": 0, "unexecuted": 21},
        })
        self.assertIn("防御档", out)
        self.assertIn("21", out)

    def test_regime_line_suppressed_when_small(self):
        out = self._render({
            "available": True,
            "overall": {"buy": {"n": 4, "hit_rate": 0.5}},
            "by_regime": {"防御日": {"n": 2, "hit_rate": 0.5}},
            "execution": {"filled": 0, "unexecuted": 2},
        })
        self.assertNotIn("防御档", out)

    def test_no_by_regime_key_is_safe(self):
        out = self._render({
            "available": True,
            "overall": {"buy": {"n": 24, "hit_rate": 0.375}},
            "execution": {"filled": 0, "unexecuted": 0},
        })
        self.assertIn("买入信号", out)


if __name__ == "__main__":
    unittest.main()
