"""筹码改成本地算。

中转的 token 在 2026-08-03 全部失效，筹码库停更。找免费替代时发现
akshare 的 stock_cyq_em 拉的是**普通 K线**、在本地用 JS 算筹码 ——
数据源是 K线，不是什么「筹码接口」。我们自己就有一库 K线，所以直接本地算，
零网络请求。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest

import pandas as pd

from backend.engine import chip_ingest as ci


def _bars(n=100, price=100.0):
    return pd.DataFrame([{
        "date": f"2026-0{4 + i // 30}-{i % 30 + 1:02d}",
        "open": price + i * 0.1, "close": price + i * 0.1 + 0.2,
        "high": price + i * 0.1 + 0.5, "low": price + i * 0.1 - 0.5,
        "volume": 1_000_000, "amount": 1e8,
    } for i in range(n)])


class HslGuardTest(unittest.TestCase):
    """换手率缺失时 JS 会把衰减退成 0，筹码全错且不报错 —— 必须拦住。"""

    def _run(self, hsl_map):
        from backend.engine import bar_store
        saved = (bar_store.load_bars, ci._turnover_map)
        bar_store.load_bars = lambda c, **kw: _bars()
        ci._turnover_map = lambda c: hsl_map
        try:
            return ci.compute_for("600519")
        finally:
            (bar_store.load_bars, ci._turnover_map) = saved

    def test_no_turnover_returns_empty(self):
        self.assertEqual(self._run({}), [], "一条换手率都没有时不该硬算")

    def test_low_coverage_rejected(self):
        """覆盖率不足就整只跳过，不拿半截数据凑。"""
        bars = _bars()
        partial = {str(d)[:10]: 1.5 for d in bars["date"][:40]}   # 40%
        self.assertEqual(self._run(partial), [])

    def test_threshold_is_strict(self):
        self.assertGreaterEqual(ci.MIN_HSL_COVER, 0.9)


class ComputeTest(unittest.TestCase):
    """真的跑一遍 akshare 的 JS，确认输出结构和量纲。

    依赖 py_mini_racer 经典包（PyPI 已下架，仅服务端预装环境具备）；
    本地环境装不上时跳过并在 skip 信息里说明，避免把打包问题当计算错误。
    """

    @classmethod
    def setUpClass(cls):
        try:
            ci._calculator()
        except Exception as e:
            raise unittest.SkipTest(f"环境缺少可用的 py_mini_racer 经典包: {e}")

    def test_produces_expected_fields(self):
        from backend.engine import bar_store, metrics_store
        bars = _bars()
        full = {str(d)[:10]: 1.8 for d in bars["date"]}
        saved = (bar_store.load_bars, ci._turnover_map)
        bar_store.load_bars = lambda c, **kw: bars
        ci._turnover_map = lambda c: full
        try:
            rows = ci.compute_for("600519")
        finally:
            (bar_store.load_bars, ci._turnover_map) = saved

        self.assertTrue(rows, "有 K线有换手率就该算得出来")
        r = rows[-1]
        known = set(metrics_store.KINDS["chip"])
        self.assertTrue(set(r) - {"code", "date"} <= known,
                        f"这些键 metrics_store 不认识: {set(r) - known - {'code','date'}}")
        # winner_rate 要转成百分数（JS 给的 benefitPart 是 0~1）
        self.assertGreaterEqual(r["winner_rate"], 0)
        self.assertLessEqual(r["winner_rate"], 100)
        # 价格分位必须单调
        self.assertLessEqual(r["cost_5pct"], r["cost_15pct"])
        self.assertLessEqual(r["cost_15pct"], r["cost_85pct"])
        self.assertLessEqual(r["cost_85pct"], r["cost_95pct"])

    def test_too_few_bars(self):
        from backend.engine import bar_store
        saved = bar_store.load_bars
        bar_store.load_bars = lambda c, **kw: _bars(n=10)
        try:
            self.assertEqual(ci.compute_for("600519"), [])
        finally:
            bar_store.load_bars = saved


class ScopeTest(unittest.TestCase):

    def test_etf_excluded(self):
        """ETF 不是股票，没有筹码分布。"""
        seen = []
        saved = ci.compute_for
        ci.compute_for = lambda c: seen.append(c) or []
        try:
            ci.refresh(codes=["600519", "512690", "159611", "000858"])
            self.assertEqual(sorted(seen), ["000858", "600519"])
        finally:
            ci.compute_for = saved


class ChipIcFallbackTest(unittest.TestCase):
    """本地算不出中位成本，集中度要退到平均成本做分母。"""

    def test_concentration_without_cost_50(self):
        from backend.engine import chip_ic
        row = {"cost_15pct": 110.0, "cost_85pct": 130.0, "weight_avg": 120.0}
        f = chip_ic._factors(row, close=125.0)
        self.assertAlmostEqual(f["concentration"], 20 / 120, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
