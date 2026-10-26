"""阶段可见性：数据阶段不许「什么都没做也记成功」。

背景（2026-10-20 生产实测）：

* `post_market_data` 的台账里 `bar_warmup` 写着 0 只成功、2 只失败，状态却是
  succeeded —— `bar_store.warmup` 永远返回 `ok: True`。
* `metrics` 阶段只留下 {"date": "2026-10-20"} —— `_brief` 把嵌套字典整个过滤掉，
  三种指标一起失败也看不出异常，而 `metrics_ingest.ingest_day` 本身也不抛异常。

这些用例锁住两条约定：阶段返回值必须能表达失败（`ok: False` + `error`），
而台账摘要必须把嵌套证据保留下来（压成字符串，不撑库）。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend import job_defs
from backend.engine import bar_store, chip_ingest, metrics_ingest


class BriefTest(unittest.TestCase):
    """_brief：小摘要要留证据，不能把嵌套结果整段丢掉。"""

    def test_keeps_nested_dict_as_compact_string(self):
        detail = {"date": "2026-10-20",
                  "fund_flow": {"取到": 1200, "入库": 1180},
                  "basic": {"error": "官方未返回足够数据（0 行，要求 1000）"}}
        brief = job_defs._brief(detail)
        self.assertEqual(brief["date"], "2026-10-20")
        self.assertIsInstance(brief["fund_flow"], str)
        self.assertIn("入库", brief["fund_flow"])
        self.assertIn("fund_flow", brief)

    def test_long_nested_value_is_truncated(self):
        brief = job_defs._brief({"rows": [{"i": i} for i in range(200)]})
        self.assertLessEqual(len(brief["rows"]), 180)

    def test_key_count_is_bounded(self):
        brief = job_defs._brief({f"k{i}": i for i in range(40)})
        self.assertLessEqual(len(brief), 14)

    def test_none_and_scalar_unchanged(self):
        self.assertIsNone(job_defs._brief(None))
        self.assertEqual(job_defs._brief({"a": 1, "b": "x", "c": True}),
                         {"a": 1, "b": "x", "c": True})
        self.assertEqual(job_defs._brief("boom")[:4], "boom")


class SelfReportedFailureTest(unittest.TestCase):
    """阶段自报失败必须能变成 stage failed / 任务 partial。"""

    def test_ok_false_becomes_failure(self):
        reason = job_defs._self_reported_failure(
            {"ok": False, "error": "两行都没入库"})
        self.assertEqual(reason, "两行都没入库")

    def test_errors_list_becomes_failure(self):
        reason = job_defs._self_reported_failure(
            {"errors": ["价格同步失败: 连接被拒"]})
        self.assertIn("价格同步失败", reason)

    def test_ok_true_is_not_a_failure(self):
        self.assertIsNone(
            job_defs._self_reported_failure({"ok": True, "warmed": 0}))

    def test_stage_failed_makes_job_partial(self):
        stages = {}
        job_defs._stage(stages, "bar_warmup",
                        lambda: {"ok": False, "error": "2 只标的没补到最新"},
                        critical=False, dry_run=False)
        self.assertEqual(stages["bar_warmup"]["status"], "failed")
        self.assertEqual(job_defs._overall(stages), "partial")


class MetricsIngestTest(unittest.TestCase):
    """ingest_day：三种指标一起失败时必须自报失败。"""

    def _run(self, fetch_side_effect, save_side_effect):
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True), \
             mock.patch.object(metrics_ingest, "_fetch_day",
                               side_effect=fetch_side_effect), \
             mock.patch("backend.engine.metrics_store.save",
                        side_effect=save_side_effect), \
             mock.patch("backend.engine.metrics_ingest.time.sleep"):
            return metrics_ingest.ingest_day("2026-10-20")

    def test_all_kinds_failing_reports_not_ok(self):
        out = self._run(RuntimeError("tushare 未启用"), lambda *a, **k: 0)
        self.assertFalse(out["ok"])
        self.assertIn("拉取失败", out["error"])

    def test_zero_rows_reports_not_ok(self):
        out = self._run(lambda *a, **k: [], lambda *a, **k: 0)
        self.assertFalse(out["ok"])
        self.assertIn("一行都没入库", out["error"])
        for kind in metrics_ingest.APIS:
            self.assertIn(kind, out)

    def test_suspend_zero_is_allowed(self):
        def save(kind, rows, src=None):
            return 0 if kind == "suspend" else 500
        out = self._run(lambda *a, **k: [{"ts_code": "600519.SH"}], save)
        self.assertTrue(out["ok"])
        self.assertNotIn("error", out)
        self.assertEqual(out["fund_flow"]["入库"], 500)

    def test_success_reports_ok(self):
        out = self._run(lambda *a, **k: [{"ts_code": "600519.SH"}],
                        lambda *a, **k: 600)
        self.assertTrue(out["ok"])

    def test_partial_failure_keeps_per_kind_detail(self):
        def fetch(api, date, kind=""):
            if kind == "suspend":
                raise RuntimeError("接口超时")
            return [{"ts_code": "600519.SH"}]
        out = self._run(fetch, lambda *a, **k: 300)
        self.assertFalse(out["ok"])
        self.assertIn("suspend", out["error"])
        self.assertIn("error", out["suspend"])


class WarmupHonestyTest(unittest.TestCase):
    """warmup：跟踪标的补不上时必须 ok=False（它以前永远 True）。"""

    def _warmup(self, fetch_effect):
        watchlist = [{"code": "600519", "type": "stock"}]
        with mock.patch("backend.config.get_watchlist", return_value=watchlist), \
             mock.patch("backend.mysql_db.get_holdings", return_value=[]), \
             mock.patch.object(bar_store, "coverage",
                               return_value=("2020-01-01", "2026-10-17", 100)), \
             mock.patch.object(bar_store, "is_fresh", return_value=False), \
             mock.patch.object(bar_store, "stats", return_value={"bars": 1}), \
             mock.patch.object(bar_store, "_coll", return_value=None), \
             mock.patch("backend.engine.qbot_strategies."
                        "_fetch_daily_bars_extended",
                        side_effect=fetch_effect):
            return bar_store.warmup(years=1, refresh_stored=False)

    def test_failed_target_reports_not_ok(self):
        out = self._warmup(RuntimeError("行情源限流"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"], 1)
        self.assertIn("没能补到最新", out["error"])
        self.assertEqual(out["failed_codes"], ["600519(行情源限流)"][:10])

    def test_all_targets_fresh_reports_ok(self):
        with mock.patch("backend.config.get_watchlist",
                        return_value=[{"code": "600519", "type": "stock"}]), \
             mock.patch("backend.mysql_db.get_holdings", return_value=[]), \
             mock.patch.object(bar_store, "coverage",
                               return_value=("2020-01-01", "2026-10-20", 100)), \
             mock.patch.object(bar_store, "is_fresh", return_value=True), \
             mock.patch.object(bar_store, "stats", return_value={"bars": 1}), \
             mock.patch.object(bar_store, "_coll", return_value=None):
            out = bar_store.warmup(years=1, refresh_stored=False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["failed"], 0)
        self.assertNotIn("error", out)

    def test_empty_watchlist_is_not_a_failure(self):
        with mock.patch("backend.config.get_watchlist", return_value=[]), \
             mock.patch("backend.mysql_db.get_holdings", return_value=[]):
            out = bar_store.warmup(years=1)
        self.assertFalse(out["ok"])
        self.assertIn("无标的可预热", out["message"])


class WarmupWaitingTest(unittest.TestCase):
    """15:25 盘后跑预热：候选停在上一交易日是「等发布」，不是「停滞」。

    2026-10-26 实测：bar_warmup 报「122 只未更新」，日报据此写「日线源停滞
    122 只（多为停牌/退市）」—— 其实那 122 只只是当天的日线还没发布。
    """

    def test_candidate_stuck_on_prev_close_is_waiting_not_stalled(self):
        class _Coll:
            def distinct(self, key):
                return ["510880"]

        with mock.patch("backend.config.get_watchlist",
                        return_value=[{"code": "600519", "type": "stock"}]), \
             mock.patch("backend.mysql_db.get_holdings", return_value=[]), \
             mock.patch.object(bar_store, "coverage",
                               return_value=("2020-01-01", "2026-10-23", 100)), \
             mock.patch.object(bar_store, "is_fresh", return_value=False), \
             mock.patch.object(bar_store, "stats", return_value={"bars": 1}), \
             mock.patch.object(bar_store, "_coll", return_value=_Coll()), \
             mock.patch.object(bar_store, "_unsettled_today", return_value=[]), \
             mock.patch.object(bar_store, "_today_bars_pending",
                               return_value=True), \
             mock.patch("backend.engine.qbot_strategies."
                        "_fetch_daily_bars", return_value=None), \
             mock.patch("backend.engine.qbot_strategies."
                        "_fetch_daily_bars_extended", return_value=None):
            out = bar_store.warmup(years=1, max_refresh=5)
        self.assertEqual((out["waiting"], out["stalled"]), (1, 0))
        self.assertIn("等今日日线发布", out["message"])
        self.assertTrue(out["ok"])


class ChipVisibilityTest(unittest.TestCase):
    """筹码汇集：一只都算不出来时必须报失败并给出补救办法。

    实测 2026-10-20：台账连续多天 `标的3 / 算出0 / 入库0` 全绿，因为
    换手率历史只有 11 天（metrics 回填从没跑过），而阶段不知道这是失败。
    """

    def _refresh(self, rows):
        with mock.patch("backend.engine.metrics_ingest.relevant_codes",
                        return_value={"600519"}), \
             mock.patch.object(chip_ingest, "compute_for", return_value=rows), \
             mock.patch.object(chip_ingest, "_turnover_map",
                               return_value={"2026-10-20": 0.58}), \
             mock.patch("backend.engine.bar_store.load_bars",
                        return_value=[{"date": "2026-10-20"}] * 70), \
             mock.patch("backend.engine.metrics_store.save", return_value=3):
            return chip_ingest.refresh()

    def test_no_rows_reports_not_ok_with_hint(self):
        out = self._refresh([])
        self.assertFalse(out["ok"])
        self.assertEqual(out["算出"], 0)
        self.assertIn("backfill", out["error"])
        self.assertIn("换手率历史 1 天", out["error"])

    def test_rows_reports_ok(self):
        out = self._refresh([{"date": "2026-10-20", "winner_rate": 50.0}])
        self.assertTrue(out["ok"])
        self.assertEqual(out["算出"], 1)

    def test_no_relevant_codes_is_not_a_failure(self):
        with mock.patch("backend.engine.metrics_ingest.relevant_codes",
                        return_value=set()):
            out = chip_ingest.refresh()
        self.assertNotIn("ok", out)
        self.assertEqual(out["标的"], 0)


class NewsVisibilityTest(unittest.TestCase):
    """新闻汇集：五个源全军覆没不能记成功。

    以前只打一行 info 并返回 `{"added": 0, "sources": {}}`，台账照记
    succeeded —— 新闻因子可以这样静默饿死整天。
    """

    def test_all_sources_empty_reports_failure(self):
        from backend.engine import news_ingest
        with mock.patch.object(news_ingest, "_from_akshare", return_value=[]), \
             mock.patch("backend.engine.news_store.stats", return_value={"total": 1}):
            out = news_ingest.ingest(force=True)
        self.assertFalse(out["ok"])
        self.assertEqual(out["added"], 0)
        self.assertIn("所有新闻源", out["error"])

    def test_some_source_ok_reports_success(self):
        from backend.engine import news_ingest
        items = [{"title": "T", "content": "", "time": "", "url": ""}]
        with mock.patch.object(news_ingest, "_from_akshare",
                               return_value=[(items, "东财快讯")]), \
             mock.patch("backend.engine.news_store.save", return_value=1), \
             mock.patch("backend.engine.news_store.stats", return_value={"total": 1}):
            out = news_ingest.ingest(force=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["added"], 1)

    def test_throttled_call_is_skipped(self):
        from backend.engine import news_ingest
        news_ingest._last_run = 0.0
        with mock.patch.object(news_ingest, "_from_akshare",
                               return_value=[([{"title": "T"}], "东财快讯")]):
            news_ingest.ingest(force=True)          # 第一次真正跑
            second = news_ingest.ingest(force=False)
        self.assertTrue(second.get("skipped"))
        self.assertIn("已汇集过", second["reason"])


class EtfShareVisibilityTest(unittest.TestCase):
    """ETF 份额：两个交易所都抛异常时不能只报 0 行。"""

    def test_both_exchanges_fail_reports_error(self):
        with mock.patch.object(metrics_ingest, "_fetch_sse_scale",
                               side_effect=RuntimeError("sse 502")), \
             mock.patch.object(metrics_ingest, "_fetch_szse_scale",
                               side_effect=RuntimeError("szse timeout")):
            out = metrics_ingest.ingest_etf_share("2026-10-21")
        self.assertFalse(out["ok"])
        self.assertEqual(out["取到"], 0)
        self.assertIn("sse 502", out["error"])
        self.assertIn("szse timeout", out["error"])

    def test_empty_without_error_is_not_a_failure(self):
        with mock.patch.object(metrics_ingest, "_fetch_sse_scale", return_value=None), \
             mock.patch.object(metrics_ingest, "_fetch_szse_scale", return_value=None):
            out = metrics_ingest.ingest_etf_share("2026-10-21")
        self.assertNotIn("ok", out)
        self.assertIn("尚未发布", out["reason"])

    def test_partial_exchange_failure_is_visible(self):
        import pandas as pd
        df = pd.DataFrame([{"基金代码": "510050", "基金份额": "1,000",
                            "统计日期": "2026-10-21"}])
        with mock.patch.object(metrics_ingest, "_fetch_sse_scale",
                               side_effect=RuntimeError("sse 502")), \
             mock.patch.object(metrics_ingest, "_fetch_szse_scale", return_value=df), \
             mock.patch("backend.engine.metrics_ingest.relevant_codes",
                        return_value={"510050"}), \
             mock.patch("backend.engine.metrics_store.save", return_value=1):
            out = metrics_ingest.ingest_etf_share("2026-10-21")
        self.assertEqual(out["入库"], 1)
        self.assertEqual(out["errors"], ["sse: sse 502"])


class PortfolioCorrVisibilityTest(unittest.TestCase):
    """持仓相关性：读持仓/落库失败要说出来，不能静默返回 available=False。"""

    def test_holdings_read_failure_is_reported(self):
        from backend.engine import portfolio_corr
        with mock.patch("backend.mysql_db.get_holdings",
                        side_effect=RuntimeError("mysql down")):
            out = portfolio_corr.update_real()
        self.assertFalse(out["ok"])
        self.assertIn("mysql down", out["error"])

    def test_save_failure_is_reported(self):
        import pandas as pd
        from backend.engine import portfolio_corr

        def fake_bars(code):
            dates = pd.date_range("2026-06-01", periods=40, freq="D")
            return pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in dates],
                                 "close": [1.0 + i * 0.01 for i in range(40)]})

        with mock.patch("backend.mysql_db.get_holdings",
                        return_value=[{"stock_code": "510050"}, {"stock_code": "510300"}]), \
             mock.patch("backend.engine.bar_store.load_bars", side_effect=fake_bars), \
             mock.patch("backend.db.get_db", side_effect=RuntimeError("mongo down")):
            out = portfolio_corr.update_real()
        self.assertTrue(out["available"])
        self.assertFalse(out["ok"])
        self.assertIn("mongo down", out["error"])

    def test_too_few_holdings_is_not_a_failure(self):
        from backend.engine import portfolio_corr
        with mock.patch("backend.mysql_db.get_holdings", return_value=[]):
            out = portfolio_corr.update_real()
        self.assertFalse(out["available"])
        self.assertNotIn("ok", out)


class PriceSyncHonestyTest(unittest.TestCase):
    """行情全挂时不能把账户市值写成 0（会把熔断和账户页一起污染）。"""

    HOLDINGS = [
        {"stock_code": "510050", "module": "手动", "count": 100,
         "avg_cost": 3.0, "cost_amount": 300.0, "current_amount": 320.0,
         "stock_name": "50ETF"},
        {"stock_code": "510300", "module": "手动", "count": 200,
         "avg_cost": 4.0, "cost_amount": 800.0, "current_amount": 820.0,
         "stock_name": "300ETF"},
    ]

    def _run(self, quotes):
        from backend.engine import price_sync
        calls = {}
        with mock.patch("backend.mysql_db.get_holdings", return_value=self.HOLDINGS), \
             mock.patch("backend.engine.price_sync._get_quotes_with_fallback",
                        return_value=quotes), \
             mock.patch("backend.mysql_db.sync_holdings_prices",
                        side_effect=lambda u: calls.setdefault("updates", u)), \
             mock.patch("backend.mysql_db.update_account_summary",
                        side_effect=lambda c, v: calls.setdefault("summary", (c, v))), \
             mock.patch("backend.engine.price_sync.record_today_pnl"):
            price_sync.sync_realtime_prices()
        return calls

    def test_no_quotes_raises_and_does_not_touch_summary(self):
        from backend.engine import price_sync
        with self.assertRaises(RuntimeError) as ctx:
            self._run({})
        self.assertIn("没有返回任何持仓的报价", str(ctx.exception))

    def test_partial_quotes_keep_last_known_market_value(self):
        calls = self._run({"510050": {"price": 3.5, "name": "50ETF"}})
        cost, value = calls["summary"]
        self.assertAlmostEqual(cost, 1100.0)     # 两只成本都算上
        self.assertAlmostEqual(value, 350.0 + 820.0)   # 缺报价那只沿用上次市值
        self.assertEqual(len(calls["updates"]), 1)

    def test_all_quotes_updates_both(self):
        calls = self._run({"510050": {"price": 3.5, "name": "50ETF"},
                           "510300": {"price": 4.2, "name": "300ETF"}})
        self.assertEqual(len(calls["updates"]), 2)
        cost, value = calls["summary"]
        self.assertAlmostEqual(value, 350.0 + 840.0)

    def test_no_holdings_writes_zero_value_without_raising(self):
        from backend.engine import price_sync
        calls = {}
        with mock.patch("backend.mysql_db.get_holdings", return_value=[]), \
             mock.patch("backend.mysql_db.update_account_summary",
                        side_effect=lambda c, v: calls.setdefault("summary", (c, v))):
            price_sync.sync_realtime_prices()
        self.assertEqual(calls["summary"], (0.0, 0.0))


class PriceAlertsHonestyTest(unittest.TestCase):
    """启用中的到价提醒必须真被检查；行情缺失不能静默跳过。"""

    class _Coll:
        def __init__(self, docs):
            self.docs = docs
            self.updated = []

        def find(self, *_a, **_k):
            return list(self.docs)

        def update_one(self, flt, update):
            self.updated.append((flt, update))
            return mock.Mock(modified_count=1)

    class _DB:
        def __init__(self, coll):
            self.coll = coll

        def __getitem__(self, _name):
            return self.coll

    def _alerts(self):
        return [{"_id": "a1", "stock_code": "510050", "condition": "below",
                 "target_price": 3.4, "enabled": True, "note": ""},
                {"_id": "a2", "stock_code": "510300", "condition": "above",
                 "target_price": 5.0, "enabled": True, "note": ""}]

    def _run(self, prices):
        from backend.engine import price_alerts
        coll = self._Coll(self._alerts())
        with mock.patch("backend.db.get_db", return_value=self._DB(coll)), \
             mock.patch("backend.feed.get_batch_prices", return_value=prices), \
             mock.patch("backend.engine.email_sender.send_price_alert"):
            return price_alerts.check_alerts(), coll

    def test_no_prices_reports_unpriced_instead_of_silent_return(self):
        scan, coll = self._run({})
        self.assertEqual(scan["active"], 2)
        self.assertEqual(scan["priced"], 0)
        self.assertEqual(scan["fired"], 0)
        self.assertEqual(scan["unpriced"], ["510050", "510300"])
        self.assertEqual(coll.updated, [])

    def test_trigger_fires_and_marks_disabled(self):
        scan, coll = self._run({"510050": 3.1, "510300": 5.2})
        self.assertEqual(scan["fired"], 2)
        self.assertEqual(len(coll.updated), 2)
        self.assertEqual(scan["unpriced"], [])

    def test_partial_prices_report_the_missing_code(self):
        scan, _ = self._run({"510050": 3.9})
        self.assertEqual(scan["fired"], 0)
        self.assertEqual(scan["unpriced"], ["510300"])
        self.assertEqual(scan["priced"], 1)


if __name__ == "__main__":
    unittest.main()
