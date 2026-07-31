"""bar_store：读写、合并、新鲜度、跨源保护、预热计数。

跑法（和 test_core 一致，一条命令全跑）：
    docker exec quant-backend-wsl python -m unittest discover backend/tests -v

日期全部相对「今天」生成 —— 写死日期的测试会随系统时间腐坏，而且
is_fresh 的语义本身就依赖当前时间。
"""
import unittest
from datetime import datetime, timedelta

import pandas as pd

from backend.engine import bar_store as bs

CODE = "999999"          # 测试用占位代码，每个用例前后都清掉

STALE = bs.FRESH_DAYS + 5      # 铁定过期
FRESH = 1                      # 铁定新鲜


def _d(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _bar(days_ago: int, close: float = 10.0) -> dict:
    return {"date": _d(days_ago), "open": close, "high": close + .5,
            "low": close - .5, "close": close, "volume": 1000,
            "amount": round(close * 1000, 2)}


def _frame(specs) -> pd.DataFrame:
    """specs: [(days_ago, close), ...]，按日期升序返回。"""
    return pd.DataFrame([_bar(d, c) for d, c in sorted(specs, reverse=True)])


def _purge():
    from backend.db import get_db
    db = get_db()
    if db is not None:
        db[bs.COLL].delete_many({"code": CODE})


class BarStoreTest(unittest.TestCase):
    """纯存储层行为。"""

    def setUp(self):
        _purge()

    def tearDown(self):
        _purge()

    def test_roundtrip(self):
        df = _frame([(5, 10.2), (3, 10.8), (1, 11.0)])
        self.assertEqual(bs.save_bars(CODE, df), 3)
        bs.save_bars(CODE, df)                       # 重复写不应产生冗余
        self.assertEqual(bs.coverage(CODE), (_d(5), _d(1), 3))

        out = bs.load_bars(CODE)
        self.assertEqual(len(out), 3)
        self.assertEqual(float(out.iloc[-1]["close"]), 11.0)
        self.assertEqual(list(out.columns),
                         ["date", "open", "high", "low", "close", "volume", "amount"])

    def test_range_filter(self):
        bs.save_bars(CODE, _frame([(5, 10.2), (3, 10.8), (1, 11.0)]))
        self.assertEqual(len(bs.load_bars(CODE, start=_d(3))), 2)
        self.assertEqual(len(bs.load_bars(CODE, start=_d(9), end=_d(5))), 1)

    def test_freshness(self):
        # 回测按 as_of_date 看历史，只要覆盖到那天就够，永远不用联网
        self.assertTrue(bs.is_fresh(_d(1), as_of_date=_d(5)))
        self.assertFalse(bs.is_fresh(_d(10), as_of_date=_d(5)))
        self.assertTrue(bs.is_fresh(_d(FRESH)))
        self.assertFalse(bs.is_fresh(_d(STALE)))
        self.assertFalse(bs.is_fresh(None))

    def test_gap_start_keeps_overlap(self):
        """增量起点要往前留重叠，重叠区间是复权校验的依据。"""
        self.assertEqual(bs.gap_start("2026-07-28"), "2026-07-23")
        self.assertIsNone(bs.gap_start(None))

    def test_merge_overwrites_latest_bar(self):
        """当日 K 线盘中会变，合并时新数据必须覆盖旧的。"""
        old = _frame([(5, 10.2), (3, 10.8), (1, 11.0)])
        new = pd.DataFrame([_bar(1, 11.7)])
        m = bs.merge_bars(old, new)
        self.assertEqual(len(m), 3, "同一天不应产生两行")
        self.assertEqual(float(m.iloc[-1]["close"]), 11.7)
        self.assertIsNone(bs.merge_bars(None, None))
        self.assertEqual(len(bs.merge_bars(old, None)), 3)

    def test_bad_rows_skipped(self):
        """缺收盘价的行落库时应丢弃，不能污染库存。"""
        bs.save_bars(CODE, _frame([(3, 10.0), (2, 10.5)]))
        bad = pd.DataFrame([{"date": _d(1), "open": 1.0, "high": 1.0,
                             "low": 1.0, "close": None, "volume": 0, "amount": 0.0}])
        bs.save_bars(CODE, bad)
        self.assertEqual(bs.coverage(CODE)[2], 2, "坏行不该入库")

    def test_src_tracked(self):
        """来源必须落库：东财/BaoStock 前复权基准不同，混用会让复权校验误判。"""
        sample = _frame([(3, 10.0), (1, 10.5)])
        bs.save_bars(CODE, sample, src="em")
        self.assertEqual(bs.stored_src(CODE), "em")
        bs.save_bars(CODE, sample, src="bs")
        self.assertEqual(bs.stored_src(CODE), "bs")
        self.assertIsNone(bs.stored_src("000000"), "空库应返回 None")

    def test_adjust_changed(self):
        base = _frame([(5, 10.0), (3, 10.0), (1, 10.0)])
        same = base.copy()
        self.assertFalse(bs.adjust_changed(base, same))
        shifted = base.copy()
        shifted["close"] = shifted["close"] * 0.9        # 除权效果
        self.assertTrue(bs.adjust_changed(base, shifted))
        # 没有重叠日期时无法判断，必须返回 False（不能瞎 purge）
        self.assertFalse(bs.adjust_changed(base, pd.DataFrame([_bar(100, 10.0)])))
        self.assertFalse(bs.adjust_changed(base, None))
        self.assertFalse(bs.adjust_changed(None, base))


class SourceGuardTest(unittest.TestCase):
    """跨源保护：东财限流降级到 BaoStock 时不能污染库存、不能反复重下。"""

    def setUp(self):
        from backend.engine import qbot_strategies as q
        _purge()
        q._bars_cache.pop(CODE, None)
        q._ak_consecutive_fails = 0

    def tearDown(self):
        from backend.engine import qbot_strategies as q
        _purge()
        q._bars_cache.pop(CODE, None)
        q._ak_consecutive_fails = 0

    def test_cross_source_does_not_purge(self):
        """降级到 BaoStock 时库存必须原样不动，否则限流期间会反复全量重下。"""
        from backend.engine import qbot_strategies as q

        # 用足量(>MIN_BARS)且已过期的库存，才会真的走到联网增量那一步
        stored = _frame([(STALE + i, 10.0) for i in range(40)])
        bs.save_bars(CODE, stored, src="em")
        before = bs.coverage(CODE)

        shifted = stored.copy()
        for col in ("open", "high", "low", "close"):
            shifted[col] = shifted[col] * 0.85          # BaoStock 的不同复权基准
        self.assertTrue(bs.adjust_changed(bs.load_bars(CODE), shifted),
                        "前提：15% 的价差应被判定为不一致")

        orig = q._fetch_daily_bars_baostock
        q._fetch_daily_bars_baostock = lambda *a, **k: shifted
        q._ak_consecutive_fails = q._AK_CIRCUIT_THRESHOLD     # 强制熔断走 BaoStock
        try:
            got = q._fetch_daily_bars(CODE, "stock")
        finally:
            q._fetch_daily_bars_baostock = orig

        self.assertEqual(bs.coverage(CODE), before, "跨源不该改动库存")
        self.assertEqual(bs.stored_src(CODE), "em", "库里来源不该被 BaoStock 覆盖")
        self.assertEqual(float(bs.load_bars(CODE).iloc[-1]["close"]), 10.0,
                         "库里价格不该被跨源数据改写")
        self.assertIsNotNone(got, "降级期间仍应返回可用数据（内存合并）")

    def test_source_upgrade_rules(self):
        """只有「有缺陷的源 → 完整源」才重建。

        em 与 sina 都是完整 qfq 源，互相之间不重建 —— 假设等价会污染数据，
        强行重建则是每次东财恢复都把所有标的全量重下一遍。
        """
        # 有缺陷 → 完整：该升
        for old in ("bs", "tx", "sina_etf"):
            for new in ("em", "sina"):
                self.assertTrue(bs.better_src(new, old), f"{old} → {new} 应重建")
        # 完整 → 完整：不折腾
        for old, new in (("em", "sina"), ("sina", "em")):
            self.assertFalse(bs.better_src(new, old), f"{old} → {new} 不该重建")
        # 完整 → 有缺陷：绝不降级
        for new in ("bs", "tx", "sina_etf"):
            self.assertFalse(bs.better_src(new, "em"), f"em → {new} 不该重建")
        # 有缺陷 → 有缺陷：也不折腾
        self.assertFalse(bs.better_src("tx", "bs"))
        self.assertFalse(bs.better_src(None, "bs"))

    def test_rebase_when_preferred_source_down_too_long(self):
        """首选源停摆过久 → 整段切到兜底源，至少保证能落库。"""
        from backend.engine import qbot_strategies as q

        long_stale = bs.REBASE_AFTER_DAYS + 5
        bs.save_bars(CODE, _frame([(long_stale + i, 10.0) for i in range(40)]), src="em")
        self.assertGreater(bs.stale_days(bs.coverage(CODE)[1]), bs.REBASE_AFTER_DAYS)

        # BaoStock 能给出完整历史（价位不同 = 不同复权基准）
        full = _frame([(d, 7.0) for d in range(1, 60)])
        orig = q._fetch_daily_bars_baostock
        q._fetch_daily_bars_baostock = lambda *a, **k: full
        q._ak_consecutive_fails = q._AK_CIRCUIT_THRESHOLD
        try:
            q._fetch_daily_bars(CODE, "stock")
        finally:
            q._fetch_daily_bars_baostock = orig

        self.assertEqual(bs.stored_src(CODE), "bs", "应切换到兜底源并落库")
        df = bs.load_bars(CODE)
        self.assertFalse((df["close"] == 10.0).any(), "旧基准数据必须清掉，不能留接缝")
        self.assertTrue(bs.is_fresh(bs.coverage(CODE)[1]), "切换后应是最新的")

    def test_no_rebase_when_fallback_too_few_bars(self):
        """兜底源连 MIN_BARS 都给不到时，保留旧库存。"""
        self._assert_no_rebase(fallback=_frame([(2, 7.0), (1, 7.0)]))

    def test_no_rebase_when_fallback_loses_depth(self):
        """兜底源条数远少于库存时不切换 —— 否则 ETF 三年历史会被换成几个月，
        回测直接没数据（BaoStock 的 ETF 历史比东财短得多）。"""
        self._assert_no_rebase(fallback=_frame([(d, 7.0) for d in range(1, 45)]),
                               stored_bars=300)

    def _assert_no_rebase(self, fallback, stored_bars=40):
        from backend.engine import qbot_strategies as q

        long_stale = bs.REBASE_AFTER_DAYS + 5
        bs.save_bars(CODE, _frame([(long_stale + i, 10.0) for i in range(stored_bars)]),
                     src="em")
        before = bs.coverage(CODE)
        self.assertGreaterEqual(len(fallback), 0)

        orig = q._fetch_daily_bars_baostock
        q._fetch_daily_bars_baostock = lambda *a, **k: fallback
        q._ak_consecutive_fails = q._AK_CIRCUIT_THRESHOLD
        try:
            q._fetch_daily_bars(CODE, "stock")
        finally:
            q._fetch_daily_bars_baostock = orig

        self.assertEqual(bs.coverage(CODE), before, "历史不该被毁掉")
        self.assertEqual(bs.stored_src(CODE), "em", "来源不该被覆盖")

    def test_preferred_source_rebuild(self):
        """东财恢复后，限流期间用 BaoStock 建的库存应重建为首选源。

        否则那只标的会永久停在兜底源（ETF 历史更短，也和其它标的不一致）。
        """
        from backend.engine import qbot_strategies as q
        import backend.engine.akshare_client as ac

        bs.save_bars(CODE, _frame([(STALE + i, 9.0) for i in range(40)]), src="bs")
        self.assertEqual(bs.stored_src(CODE), "bs")

        # 东财恢复，返回明显不同的价位（不同复权基准）
        fresh = pd.DataFrame([
            {"日期": _d(d), "开盘": 20.0, "最高": 20.5, "最低": 19.5,
             "收盘": 20.0, "成交量": 10, "成交额": 200.0}
            for d in range(40, 0, -1)])
        orig = ac.stock_zh_a_hist
        ac.stock_zh_a_hist = lambda **k: fresh
        try:
            q._fetch_daily_bars(CODE, "stock")
        finally:
            ac.stock_zh_a_hist = orig

        self.assertEqual(bs.stored_src(CODE), "em", "东财恢复后来源应切回 em")
        df = bs.load_bars(CODE)
        self.assertEqual(float(df.iloc[-1]["close"]), 20.0, "库里应是东财的价格")
        self.assertFalse((df["close"] == 9.0).any(),
                         "旧 BaoStock 数据必须清掉，不能在序列里留价格接缝")


class WarmupCountTest(unittest.TestCase):
    """预热计数必须反映真实结果，不能一律报成功。"""

    def setUp(self):
        import backend.config as cfg
        import backend.mysql_db as mdb
        from backend.engine import qbot_strategies as q
        _purge()
        self._orig = (cfg.get_watchlist, mdb.get_holdings, q._fetch_daily_bars_extended)
        cfg.get_watchlist = lambda: [{"code": CODE, "name": "测试", "type": "stock"}]
        mdb.get_holdings = lambda *a, **k: []

    def tearDown(self):
        import backend.config as cfg
        import backend.mysql_db as mdb
        from backend.engine import qbot_strategies as q
        cfg.get_watchlist, mdb.get_holdings, q._fetch_daily_bars_extended = self._orig
        _purge()

    def test_late_listing_counts_as_success(self):
        """已是最新、但历史拉不到 N 年（上市晚）→ 算成功，不是失败。"""
        from backend.engine import qbot_strategies as q
        bs.save_bars(CODE, _frame([(3, 10.0), (2, 10.0), (1, 10.0)]), src="em")
        q._fetch_daily_bars_extended = lambda *a, **k: None
        r = bs.warmup(years=3, refresh_stored=False)
        self.assertEqual((r["warmed"], r["failed"]), (1, 0))

    def test_stale_and_not_updated_counts_as_failure(self):
        """库里过期、这次也没更新（限流）→ 必须记为失败，不能虚报成功。"""
        from backend.engine import qbot_strategies as q
        bs.save_bars(CODE, _frame([(STALE + 1, 10.0), (STALE, 10.0)]), src="em")
        self.assertFalse(bs.is_fresh(bs.coverage(CODE)[1]), "前提：数据必须是过期的")
        q._fetch_daily_bars_extended = lambda *a, **k: None
        r = bs.warmup(years=3, refresh_stored=False)
        self.assertEqual((r["warmed"], r["failed"]), (0, 1))

    def test_real_update_counts_as_success(self):
        from backend.engine import qbot_strategies as q
        bs.save_bars(CODE, _frame([(STALE + 1, 10.0), (STALE, 10.0)]), src="em")
        q._fetch_daily_bars_extended = lambda *a, **k: bs.save_bars(
            CODE, pd.DataFrame([_bar(1, 10.0)]), src="em")
        r = bs.warmup(years=3, refresh_stored=False)
        self.assertEqual((r["warmed"], r["failed"]), (1, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
