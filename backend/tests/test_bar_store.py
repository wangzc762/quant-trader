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
# 「新鲜」必须是今天。装了交易日历之后 is_fresh 要求覆盖到最近一个开市日，
# 昨天的数据在交易日里就是不新鲜的 —— 用 1 会让这些测试的结果取决于
# 部署机上有没有日历（这正是当初漏掉的：本机没日历时全绿，装上就红）。
FRESH = 0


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

    def test_freshness_uses_calendar_when_available(self):
        """有日历时按「最近已收盘的开市日」精确判断，而不是「N 天内」的容差。

        差别是实打实的：长假后第一天，昨天的数据其实就是最新的；而节前
        连着几天不开市时，3 天前的数据反而是过期的。
        """
        from backend.engine import trade_calendar as tc
        orig = tc.last_settled_trading_day
        tc.last_settled_trading_day = lambda *a, **k: _d(3)
        try:
            self.assertTrue(bs.is_fresh(_d(3)), "覆盖到最近已收盘的开市日就算新鲜")
            self.assertTrue(bs.is_fresh(_d(0)))
            self.assertFalse(bs.is_fresh(_d(4)), "差一个开市日就不算")
        finally:
            tc.last_settled_trading_day = orig

    def test_freshness_falls_back_without_calendar(self):
        """没有日历时退回 FRESH_DAYS 容差，不能整个失效。"""
        from backend.engine import trade_calendar as tc
        orig = tc.last_settled_trading_day
        tc.last_settled_trading_day = lambda *a, **k: None
        try:
            self.assertTrue(bs.is_fresh(_d(bs.FRESH_DAYS - 1)))
            self.assertFalse(bs.is_fresh(_d(STALE)))
        finally:
            tc.last_settled_trading_day = orig

    def test_settled_amount_rejects_intraday_bar(self):
        """盘中抓的那根，成交额只是当时的累计，不能当全天总额用。

        实测 000858 的 2026-07-30 那根写于当天 13:30，45.64 亿；全天实际
        56.81 亿，差 24%。拿它去校验资金流数据，会把正确的数据判成错的 ——
        而且专挑最近一天，正是实盘决策最依赖的那天。
        """
        from backend.db import get_db
        bs.save_bars(CODE, _frame([(1, 10.0), (0, 10.0)]), src="em")
        db = get_db()
        today, ymd = _d(0), _d(0)

        db[bs.COLL].update_one({"_id": f"{CODE}_{ymd}"},
                               {"$set": {"updated_at": f"{today} 13:30:39"}})
        self.assertEqual(bs.settled_amount(CODE, ymd), 0.0, "盘中写的不算数")

        db[bs.COLL].update_one({"_id": f"{CODE}_{ymd}"},
                               {"$set": {"updated_at": f"{today} 15:30:00"}})
        self.assertGreater(bs.settled_amount(CODE, ymd), 0, "收盘后写的可以用")

        db[bs.COLL].update_one({"_id": f"{CODE}_{ymd}"},
                               {"$set": {"updated_at": f"{_d(-1)} 09:00:00"}})
        self.assertGreater(bs.settled_amount(CODE, ymd), 0, "隔天写的当然可以用")

    def test_basis_matches_same_data(self):
        """同一份数据必然一致。实测同源比对就是 0.0000%。"""
        df = _frame([(i, 10.0 + i * 0.1) for i in range(20)])
        ok, med, n = bs.basis_matches(df, df)
        self.assertTrue(ok)
        self.assertAlmostEqual(med, 0.0, places=6)
        self.assertEqual(n, 20)

    def test_basis_matches_tolerates_small_drift(self):
        """两家的细微差异该放行 —— 实测个股跨源中位 0.1176%。"""
        old = _frame([(i, 100.0) for i in range(20)])
        new = _frame([(i, 100.12) for i in range(20)])      # 0.12%
        ok, med, _ = bs.basis_matches(old, new)
        self.assertTrue(ok, f"0.12% 不该被判成基准不同（实测中位 {med*100:.4f}%）")

    def test_basis_mismatch_rejected(self):
        """分红送转后的真实重算是 1~3% 量级，必须挡住。"""
        old = _frame([(i, 100.0) for i in range(20)])
        new = _frame([(i, 98.0) for i in range(20)])        # 2%
        ok, med, _ = bs.basis_matches(old, new)
        self.assertFalse(ok)
        self.assertAlmostEqual(med, 0.02, places=4)

    def test_single_day_glitch_does_not_reject(self):
        """用中位数而不是最大值：单日毛刺不该让整批数据作废
        （实测 510880 有一天差 0.39%，其余 44 天为 0）。"""
        old = _frame([(i, 100.0) for i in range(20)])
        rows = [(i, 100.0) for i in range(1, 20)] + [(0, 105.0)]   # 一天差 5%
        ok, med, _ = bs.basis_matches(old, _frame(rows))
        self.assertTrue(ok, "只有一天不同就整批拒绝的话，会因噪音停更")

    def test_too_little_overlap_rejected(self):
        """重叠不足就不敢判 —— 拿一两天去断言基准一致是自欺。"""
        old = _frame([(i, 100.0) for i in range(20)])
        new = _frame([(i, 100.0) for i in range(2)])
        ok, _, n = bs.basis_matches(old, new)
        self.assertFalse(ok)
        self.assertLess(n, bs.MIN_OVERLAP)

    def test_overlap_threshold_matches_incremental_pull(self):
        """阈值必须容得下正常的增量重叠。

        gap_start 往前留 5 个日历日 ≈ 3~4 个交易日。阈值定成 5 的话，
        每一次正常增量都会被判成「基准不同」而不落库 —— 实测 159611
        重叠 4 天、中位偏差 0.0000%，却因为差一天被拒。
        """
        self.assertLessEqual(bs.MIN_OVERLAP, 4)
        old = _frame([(i, 100.0) for i in range(20)])
        new = _frame([(i, 100.0) for i in range(4)])      # 典型增量重叠
        ok, med, n = bs.basis_matches(old, new)
        self.assertTrue(ok, f"4 天重叠、偏差 {med*100:.4f}% 该被判为一致")

    def test_staleness_reports_stale_symbols(self):
        """首选源熔断时跨源不写库，库会悄悄落后几天 —— 这件事必须能看见。

        分析用的是内存里的新鲜数据不受影响，但筹码计算、回测、IC、图表
        都读库，它们在用旧数据而没有任何提示。
        """
        from backend.engine import trade_calendar as tc
        bs.save_bars(CODE, _frame([(STALE + 1, 10.0), (STALE, 10.0)]), src="em")
        orig = tc.last_trading_day
        tc.last_trading_day = lambda *a, **k: _d(0)
        # 隔离 core 集合：依赖服务器真实持仓/自选的话，测试结果会随
        # 环境漂移（新服务器有持仓但 K线库为空 → 提示被抑制）。固定为
        # 测试代码本身，保证任何环境都走到「核心标的陈旧」分支。
        orig_core = bs._core_codes
        bs._core_codes = lambda: {CODE}
        try:
            s = bs.staleness()
            self.assertTrue(s.get("available"))
            self.assertGreaterEqual(s.get("stale_count", 0), 1)
            self.assertIn("跨源", s.get("note", ""))
            # oldest 必须按日期升序 —— 按代码排的话这个名字就是骗人的
            dates = [x["last"] for x in s.get("oldest", [])]
            self.assertEqual(dates, sorted(dates), "oldest 该是最旧的在前")
        finally:
            bs._core_codes = orig_core
            tc.last_trading_day = orig

    def test_settled_amount_missing_bar(self):
        self.assertEqual(bs.settled_amount(CODE, _d(99)), 0.0)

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
        from backend.engine import trade_calendar as tc
        _purge()
        q._bars_cache.pop(CODE, None)
        q._ak_consecutive_fails = 0
        # 不允许测试库里其它标的的历史上界改变“新鲜”语义。这里构造的
        # 首选源数据最多到昨天，因此把最近已结算交易日固定为昨天。
        self._orig_last_settled = tc.last_settled_trading_day
        tc.last_settled_trading_day = lambda *a, **k: _d(1)

    def tearDown(self):
        from backend.engine import qbot_strategies as q
        from backend.engine import trade_calendar as tc
        tc.last_settled_trading_day = self._orig_last_settled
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
        full = _frame([(d, 7.0) for d in range(0, 60)])   # 含今天，切换后才算最新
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
        from backend.engine import trade_calendar as tc
        _purge()
        self._orig = (cfg.get_watchlist, mdb.get_holdings, q._fetch_daily_bars_extended)
        self._orig_last_settled = tc.last_settled_trading_day
        tc.last_settled_trading_day = lambda *a, **k: _d(1)
        cfg.get_watchlist = lambda: [{"code": CODE, "name": "测试", "type": "stock"}]
        mdb.get_holdings = lambda *a, **k: []

    def tearDown(self):
        import backend.config as cfg
        import backend.mysql_db as mdb
        from backend.engine import qbot_strategies as q
        from backend.engine import trade_calendar as tc
        cfg.get_watchlist, mdb.get_holdings, q._fetch_daily_bars_extended = self._orig
        tc.last_settled_trading_day = self._orig_last_settled
        _purge()

    def test_late_listing_counts_as_success(self):
        """已是最新、但历史拉不到 N 年（上市晚）→ 算成功，不是失败。"""
        from backend.engine import qbot_strategies as q
        bs.save_bars(CODE, _frame([(2, 10.0), (1, 10.0), (0, 10.0)]), src="em")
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

    def test_shallow_history_is_deepened_even_when_fresh(self):
        """库里的候选只有 3 根（预检补洞留下的），日期是新的也不算完整。

        `is_fresh(last)` 为真就跳过的话，它们会永远停在十几根 K 线上，
        均线/区间类因子会在残缺序列上悄悄算出一个看着正常的数字。
        """
        from backend.engine import qbot_strategies as q
        import backend.config as cfg
        cfg.get_watchlist = lambda: [{"code": "888888", "name": "别的", "type": "stock"}]
        bs.save_bars(CODE, _frame([(2, 10.0), (1, 10.0), (0, 10.0)]), src="em")
        seen = {}

        def _fetch(code, start, end, instrument_type=None):
            seen["code"], seen["start"] = code, start
            return None

        q._fetch_daily_bars_extended = _fetch
        r = bs.warmup(years=3, refresh_stored=True)
        self.assertEqual(seen.get("code"), CODE, "历史太短的候选应被补深")
        self.assertLessEqual(seen.get("start"), _d(365), "补深至少要拉一年以上")
        self.assertGreaterEqual(r["refreshed"], 0)      # 计数不崩即可


if __name__ == "__main__":
    unittest.main(verbosity=2)
