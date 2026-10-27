"""每日指标库：读写、回测口径的时间容忍、来源标记。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest
from datetime import datetime, timedelta

from backend.engine import metrics_store as ms

CODE = "999998"          # 测试用占位代码


def _cleanup():
    from backend.db import get_db
    db = get_db()
    if db is not None:
        db[ms.COLL].delete_many({"code": CODE})


def _d(days_ago=0):
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


class MetricsStoreTest(unittest.TestCase):

    def setUp(self):
        _cleanup()

    def tearDown(self):
        _cleanup()

    def test_save_and_get(self):
        n = ms.save("fund_flow", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                                   "buy_elg_amount": 1234.5,
                                   "buy_lg_amount": 100.0}], src="测试")
        self.assertEqual(n, 1)
        row = ms.get("fund_flow", CODE, "2026-07-30")
        self.assertIsNotNone(row)
        self.assertEqual(row["buy_elg_amount"], 1234.5)
        self.assertEqual(row["src"], "测试")

    def test_net_mf_amount_not_stored(self):
        """该字段与同一行的分项自相矛盾（工行分项 -1.65亿、它 +9.73亿），
        存下来只会诱使以后又去读它。"""
        ms.save("fund_flow", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                               "net_mf_amount": 99999.0,
                               "buy_elg_amount": 1.0}], src="测试")
        self.assertNotIn("net_mf_amount", ms.get("fund_flow", CODE, "2026-07-30"))

    def test_date_and_code_normalisation(self):
        """各源的代码/日期格式不一 —— 20260730 与 2026-07-30、600519.SH 与 600519
        必须归一，否则同一天会存成两条、查也查不到。"""
        ms.save("fund_flow", [{"ts_code": f"{CODE}.SZ", "trade_date": "20260730",
                               "buy_elg_amount": 1.0}], src="A")
        ms.save("fund_flow", [{"code": CODE, "date": "2026-07-30",
                               "buy_elg_amount": 2.0}], src="B")
        row = ms.get("fund_flow", f"{CODE}.SH", "20260730")
        self.assertIsNotNone(row, "带后缀/紧凑日期也要查得到")
        self.assertEqual(row["buy_elg_amount"], 2.0, "同一天应覆盖而非新增")

    def test_backtest_gap_tolerance(self):
        """回测请求很早的日期时，不能拿一条差很远的记录冒充 —— 会污染回测。"""
        ms.save("fund_flow", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                               "buy_elg_amount": 10.0}], src="测试")
        self.assertIsNotNone(ms.get("fund_flow", CODE, "2026-08-02"),  # 差 3 天
                             "3 天内应该容忍（停牌/周末）")
        self.assertIsNone(ms.get("fund_flow", CODE, "2026-09-30"),
                          "差两个月必须返回 None，不能拿旧数据冒充")

    def test_only_known_fields_kept(self):
        """原始返回几十列，只留用得上的 —— 否则库会白白胀好几倍。"""
        ms.save("fund_flow", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                               "buy_elg_amount": 1.0, "buy_sm_vol": 999,
                               "无关字段": "x"}], src="测试")
        row = ms.get("fund_flow", CODE, "2026-07-30")
        self.assertIn("buy_elg_amount", row)
        self.assertNotIn("buy_sm_vol", row)
        self.assertNotIn("无关字段", row)

    def test_rows_without_values_skipped(self):
        n = ms.save("fund_flow", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730"}],
                    src="测试")
        self.assertEqual(n, 0, "一个有用字段都没有的行不该入库")

    def test_unknown_kind_rejected(self):
        self.assertEqual(ms.save("不存在的类型", [{"ts_code": "600519.SH"}]), 0)

    def test_chip_fields(self):
        ms.save("chip", [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                          "winner_rate": 45.59, "cost_50pct": 1362.9}], src="测试")
        row = ms.get("chip", CODE, "2026-07-30")
        self.assertEqual(row["winner_rate"], 45.59)
        self.assertEqual(row["cost_50pct"], 1362.9)


def _row(**over):
    """一行典型的资金流分项（单位万元）。

    买边 20+20+25+35 = 100e4 万元 = 100亿；卖边 15+15+30+40 = 100e4，两边相等
    —— 真实数据就是这样（每笔成交买卖各记一次）。
    主力净额 = (20+20)-(15+15) = 10e4 万元 = 10亿  →  净占比 10%
    """
    r = {"date": "2026-07-30",
         "buy_elg_amount": 20e4, "buy_lg_amount": 20e4,
         "buy_md_amount": 25e4, "buy_sm_amount": 35e4,
         "sell_elg_amount": 15e4, "sell_lg_amount": 15e4,
         "sell_md_amount": 30e4, "sell_sm_amount": 40e4}
    r.update(over)
    return r


class FundFlowPctTest(unittest.TestCase):
    """主力净占比的算法。这里每一条都对应一个真实踩过的坑。"""

    def _flow(self, row=None, bars_turnover=0.0):
        from backend.engine import fund_flow as ff
        orig = ff._turnover_from_bars
        ff._turnover_from_bars = lambda code, date: bars_turnover
        try:
            return ff._flow_from_row("600519", row or _row())
        finally:
            ff._turnover_from_bars = orig

    def test_main_net_over_turnover(self):
        self.assertAlmostEqual(self._flow()["net_pct"], 10.0, places=2)

    def test_denominator_is_buy_side_not_all_eight(self):
        """八项相加是重复计算 —— 买卖两边各自就等于全天成交额。

        踩过：分母用了八项合计（200亿），占比全部腰斩。
        """
        f = self._flow()
        self.assertAlmostEqual(f["net_pct"], 10.0, places=2,
                               msg="应为 10亿/100亿；八项相加会算成 5%")

    def test_ignores_contradictory_net_mf_amount(self):
        """老数据里带着 net_mf_amount，它和分项对不上，绝不能被读到。

        踩过：直接用该字段，600519 算出 +16.33%、工行 +22%，
        五只 ETF 全部满票 —— 因子退化成常数。
        """
        f = self._flow(_row(net_mf_amount=90e4))       # 该字段说 90 亿
        self.assertAlmostEqual(f["net_pct"], 10.0, places=2,
                               msg="必须以分项为准")

    def test_rejected_when_turnover_disagrees_with_bars(self):
        """成交额和自己的 K线库差太多就不能用（口径校验）。"""
        self.assertIsNone(self._flow(bars_turnover=300e8),
                          "差 3 倍还采用的话，等于没有校验")

    def test_small_deviation_accepted(self):
        f = self._flow(bars_turnover=101e8)            # 差 1%，正常口径差
        self.assertIsNotNone(f)
        self.assertAlmostEqual(f["net_pct"], 10.0, places=2)

    def test_rejected_when_sides_disagree(self):
        """买边不等于卖边 → 口径变了，sum(buy_*) 不再是成交额。

        这是不花钱也不依赖外部数据的一道校验，且正是当初查出问题的那道。
        """
        self.assertIsNone(self._flow(_row(sell_sm_amount=10e4)),
                          "卖边少了 30 亿还照算的话，占比会系统性偏大")

    def test_missing_component_returns_none(self):
        row = _row()
        del row["buy_sm_amount"]
        self.assertIsNone(self._flow(row), "缺一档就算不出成交额，宁可没有")

    def test_net_amount_in_yuan(self):
        self.assertAlmostEqual(self._flow()["net_amount"], 10e8, places=0)

    def test_vote_thresholds(self):
        from backend.engine.fund_flow import fund_flow_vote
        self.assertEqual(fund_flow_vote(6.0)[0], 1.0)
        self.assertEqual(fund_flow_vote(3.0)[0], 0.6)
        self.assertEqual(fund_flow_vote(0.5)[0], 0.0)
        self.assertEqual(fund_flow_vote(-3.0)[0], -0.6)
        self.assertEqual(fund_flow_vote(-6.0)[0], -1.0)


class EtfFlowTest(unittest.TestCase):
    """ETF 的资金流靠重仓股加权 —— 资金流接口都是个股口径，不覆盖 ETF，
    不做这个的话八因子对 ETF 组合永远只有七个。"""

    def test_weighted_by_holdings(self):
        from backend.engine import fund_flow as ff, company_news, metrics_store

        holds = [{"code": "600519", "weight": 60.0},
                 {"code": "000858", "weight": 30.0},
                 {"code": "000568", "weight": 10.0}]
        rows = {                       # 净占比分别 10% / 4% / -10%
            "600519": _row(),
            "000858": _row(buy_elg_amount=17e4, buy_lg_amount=17e4,
                           buy_md_amount=31e4, buy_sm_amount=35e4),
            "000568": _row(buy_elg_amount=15e4, buy_lg_amount=15e4,
                           buy_md_amount=30e4, buy_sm_amount=40e4,
                           sell_elg_amount=20e4, sell_lg_amount=20e4,
                           sell_md_amount=25e4, sell_sm_amount=35e4),
        }
        saved = (company_news.etf_constituents,
                 metrics_store.get, ff._turnover_from_bars)
        company_news.etf_constituents = lambda code, top=6: holds
        metrics_store.get = lambda kind, code, as_of=None, **kw: rows.get(code)
        ff._turnover_from_bars = lambda code, date: 0.0
        try:
            r = ff._etf_flow_from_constituents("512690", None)
            self.assertIsNotNone(r)
            # (10*60 + 4*30 + (-10)*10) / 100 = 6.2
            self.assertAlmostEqual(r["net_pct"], 6.2, places=1)
            self.assertIn("3只", r["source"])
        finally:
            (company_news.etf_constituents,
             metrics_store.get, ff._turnover_from_bars) = saved

    def test_too_few_holdings_returns_none(self):
        """只有一两只成分股有数据时不硬凑 —— 代表不了一篮子。"""
        from backend.engine import fund_flow as ff, company_news, metrics_store
        saved = (company_news.etf_constituents, metrics_store.get)
        company_news.etf_constituents = lambda code, top=6: [
            {"code": "600519", "weight": 50.0}, {"code": "000858", "weight": 50.0}]
        metrics_store.get = lambda kind, code, as_of=None, **kw: _row()
        try:
            self.assertIsNone(ff._etf_flow_from_constituents("512690", None))
        finally:
            (company_news.etf_constituents, metrics_store.get) = saved


class EtfFlowSkipsIndividualApiTest(unittest.TestCase):
    """ETF 不该再去请求个股资金流接口。

    2026-10-27 实测：ETF 每调用一次个股资金流接口都要白等约 10 秒（口径不
    覆盖 ETF，永远返回空），选股池上百只时盘前 40 分钟里一大半耗在这上面
    （前一天 19 分钟）。ETF 的取数路径只该是「重仓股加权」。
    """

    def test_etf_does_not_call_individual_api(self):
        from backend.engine import fund_flow as ff, company_news, metrics_store
        calls = []
        saved = (company_news.etf_constituents, metrics_store.get,
                 ff._fetch_fund_flow, ff._turnover_from_bars)
        holds = [{"code": "600519", "weight": 50.0},
                 {"code": "000858", "weight": 30.0},
                 {"code": "000568", "weight": 20.0}]
        company_news.etf_constituents = lambda code, top=6: holds
        metrics_store.get = lambda kind, code, as_of=None, **kw: (
            None if code == "512690" else _row())
        ff._fetch_fund_flow = lambda code: calls.append(code) or None
        ff._turnover_from_bars = lambda code, date: 0.0
        try:
            flow = ff.get_fund_flow("512690", "2026-10-26")
            self.assertIsNotNone(flow, "ETF 应该能由成分股加权拿到资金流")
            self.assertEqual(calls, [], "ETF 不应对个股资金流接口发起请求")
            self.assertIn("3只", flow["source"])
        finally:
            (company_news.etf_constituents, metrics_store.get,
             ff._fetch_fund_flow, ff._turnover_from_bars) = saved


class RelevantCodesTest(unittest.TestCase):
    """关注名单不能因为一次上游抖动就缩水 —— 缩水是完全静默的。"""

    def setUp(self):
        from backend.engine import metrics_ingest as mi
        mi._codes_cache = None
        self._saved = (mi._baseline, mi._save_baseline)

    def tearDown(self):
        from backend.engine import metrics_ingest as mi
        mi._baseline, mi._save_baseline = self._saved
        mi._codes_cache = None

    def _stub(self, etf_ok: bool, baseline: set):
        from backend.engine import metrics_ingest as mi, company_news
        import backend.config as cfg
        import backend.mysql_db as mdb
        self._more = (cfg.get_watchlist, mdb.get_holdings,
                      company_news.etf_constituents)
        cfg.get_watchlist = lambda: [{"code": "512690"}]
        mdb.get_holdings = lambda *a, **k: []

        def cons(code, top=6):
            if not etf_ok:
                raise RuntimeError("东财抖了")
            return [{"code": "600519"}, {"code": "000858"}]
        company_news.etf_constituents = cons
        self.saved_base = list(baseline)
        mi._baseline = lambda: set(self.saved_base)
        mi._save_baseline = lambda c: self.saved_base.clear() or self.saved_base.extend(c)

    def _restore(self):
        from backend.engine import company_news
        import backend.config as cfg
        import backend.mysql_db as mdb
        (cfg.get_watchlist, mdb.get_holdings,
         company_news.etf_constituents) = self._more

    def test_complete_run_updates_baseline(self):
        from backend.engine import metrics_ingest as mi
        self._stub(etf_ok=True, baseline=set())
        try:
            codes, complete = mi.relevant_codes(with_status=True)
            self.assertTrue(complete)
            self.assertIn("600519", codes)
            self.assertIn("600519", set(self.saved_base), "查全了才写基线")
        finally:
            self._restore()

    def test_failure_falls_back_to_baseline(self):
        """成分股查失败时用基线补回，而不是悄悄少收几十只。"""
        from backend.engine import metrics_ingest as mi
        self._stub(etf_ok=False, baseline={"600519", "000858", "512690"})
        try:
            codes, complete = mi.relevant_codes(with_status=True)
            self.assertFalse(complete)
            self.assertIn("600519", codes, "基线里的成分股必须补回来")
            self.assertIn("000858", codes)
        finally:
            self._restore()

    def test_failure_does_not_overwrite_baseline(self):
        from backend.engine import metrics_ingest as mi
        self._stub(etf_ok=False, baseline={"600519", "000858", "512690"})
        try:
            mi.relevant_codes()
            self.assertIn("600519", set(self.saved_base), "残缺结果不能覆盖基线")
        finally:
            self._restore()

    def test_prune_skipped_when_incomplete(self):
        """按残缺名单删除 = 把 ETF 成分股的数据全删掉。调度器每天跑这个。"""
        from backend.engine import metrics_ingest as mi
        self._stub(etf_ok=False, baseline=set())
        deleted = []
        real = ms._coll
        try:
            class FakeColl:
                def delete_many(self, q):
                    deleted.append(q)
                    raise AssertionError("名单没查全时不该执行删除")
            ms._coll = lambda: FakeColl()
            self.assertEqual(ms.prune_irrelevant(), 0)
            self.assertEqual(deleted, [])
        finally:
            ms._coll = real
            self._restore()


class OfficialSourceTest(unittest.TestCase):
    """指标数据只走 Tushare 官方。

    第三方中转已于 2026-08 移除（两家 token 过期且不再续）。官方给不够
    就直接报错，不拿残缺数据冒充完整数据 —— 残缺的一天会被当成已完成，
    永远补不上。
    """

    def setUp(self):
        from backend.engine import metrics_ingest as mi
        mi._codes_cache = ({"600519"}, float("inf"), True)   # 跳过名单查询

    def tearDown(self):
        from backend.engine import metrics_ingest as mi
        mi._codes_cache = None

    def _run(self, official):
        from backend.engine import metrics_ingest as mi, tushare_pro
        saved = (tushare_pro.enabled, tushare_pro.call)

        def _off(api, params, fields=""):
            if isinstance(official, Exception):
                raise official
            return official

        tushare_pro.enabled = lambda: True
        tushare_pro.call = _off
        try:
            return mi._fetch_day("moneyflow", "2026-07-30")
        finally:
            (tushare_pro.enabled, tushare_pro.call) = saved

    def _market(self, n):
        return [{"ts_code": "600519.SH", "trade_date": "20260730"}] * n

    def test_official_rows_accepted(self):
        rows = self._run(self._market(5197))
        self.assertEqual(len(rows), 5197)

    def test_official_failure_raises(self):
        """官方失败就直接报错，让上层按「今天没收到」处理。"""
        with self.assertRaises(RuntimeError):
            self._run(RuntimeError("频率超限"))

    def test_official_truncated_raises(self):
        """官方返回得太少同样按截断处理，不能当成「今天就这么点」。"""
        with self.assertRaises(RuntimeError):
            self._run(self._market(60))


class ThinDayTest(unittest.TestCase):
    """截断的天会冒充「已完成」，挡住补全 —— 必须能识别出来。"""

    def setUp(self):
        _cleanup_days()

    def tearDown(self):
        _cleanup_days()

    def test_finds_truncated_day(self):
        # 注入高密度块（31 天 × 100 行）使中位数由注入数据主导，不受库里
        # 既有的稀疏探针数据（实测生产环境仅 2 行/天）干扰 —— 否则中位数 2、
        # 阈值 1，截断日根本不会被识别出来（基线 0834136 在稀疏库上同样失败）。
        fields = {f: 1.0 for f in ms.KINDS["fund_flow"]}
        for i in range(31):
            rows = [{"ts_code": f"{MARK}{k:03d}.SH",
                     "trade_date": f"209900{i + 1:02d}", **fields}
                    for k in range(100)]
            ms.save("fund_flow", rows, src="测试")
        rows = [{"ts_code": f"{MARK}{k:03d}.SH", "trade_date": "20990301", **fields}
                for k in range(3)]
        ms.save("fund_flow", rows, src="测试")
        bad = [d for d, _ in ms.thin_days("fund_flow")]
        self.assertIn("2099-03-01", bad, "3 行 vs 中位 100 行，明显是截断")
        self.assertNotIn("2099-01-01", bad)


MARK = "8888"


def _cleanup_days():
    from backend.db import get_db
    db = get_db()
    if db is not None:
        db[ms.COLL].delete_many({"code": {"$regex": f"^{MARK}"}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
