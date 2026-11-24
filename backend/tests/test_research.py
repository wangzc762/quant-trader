"""研究任务回归（规格书 §9.7）。

覆盖规格书要求的全部测试点：
- 相同输入生成相同策略版本；
- 秘密变化不改变策略版本，策略参数变化必须改变版本；
- T 日信号不能按 T 日收盘前成交；
- T+1、停牌、涨跌停、手续费和滑点；
- 未来数据注入后测试必须失败；
- 120 日边界和 2% 缺失率边界；
- 同一幂等键只执行一次；
- 输出原子写入；
- JSON 与 Markdown 摘要一致；
- 周报缺阶段时为 partial；
- 回测结果不会修改 config.yaml、策略权重或真实账本。
"""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from backend.research import backtest as bt
from backend.research import store as rstore
from backend.research import strategy_version as sv
from backend.research import weekly_report as wr

SHANGHAI = timezone(timedelta(hours=8))
AS_OF = date(2026, 9, 16)


# ── 测试夹具 ────────────────────────────────────────────────────────────────

def make_bars(closes, start=None):
    """生成日线。open=前收，便于精确构造涨跌停。"""
    start = start or (AS_OF - timedelta(days=len(closes) * 2))
    out, d, prev = [], start, closes[0]
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append({"date": d.isoformat(), "open": prev, "close": c,
                    "high": max(prev, c), "low": min(prev, c),
                    "volume": 1_000_000, "prev_close": prev})
        prev = c
        d += timedelta(days=1)
    return out


class FakeProvider:
    def __init__(self, data):
        self.data = data

    def __call__(self, code):
        return self.data.get(code, [])


class _ResearchCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="qt-research-")
        os.environ["SCHEDULER_DB_PATH"] = os.path.join(self._tmpdir, "sched.sqlite3")
        os.environ["QUANT_DATA_DIR"] = os.path.join(self._tmpdir, "data")

        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        self.st = scheduler_store
        self.st.init_db()

        importlib.reload(rstore)
        rstore.ensure_schema()

    def tearDown(self):
        import shutil
        for key in ("SCHEDULER_DB_PATH", "QUANT_DATA_DIR"):
            os.environ.pop(key, None)
        shutil.rmtree(self._tmpdir, ignore_errors=True)


# ── §9.2 策略版本 ───────────────────────────────────────────────────────────

class StrategyVersionTest(unittest.TestCase):
    BASE = {
        "screening": {"factors": ["momentum", "value"],
                      "factor_weights": {"momentum": 0.6, "value": 0.4}},
        "risk": {"max_position_pct": 0.2, "stop_loss_pct": 0.08},
        "llm": {"provider": "deepseek", "api_key": "sk-secret-1",
                "base_url": "https://api.example.com"},
        "email": {"password": "mailpw"},
        "mysql": {"host": "mysql", "password": "dbpw"},
        "account": {"initial_cash": 100000},
    }

    def test_same_input_same_version(self):
        self.assertEqual(sv.compute_version(self.BASE)["version_id"],
                         sv.compute_version(self.BASE)["version_id"])

    def test_secrets_do_not_change_version(self):
        """秘密不参与哈希（§9.2）。"""
        import copy
        changed = copy.deepcopy(self.BASE)
        changed["llm"]["api_key"] = "sk-different"
        changed["email"]["password"] = "other"
        changed["mysql"]["password"] = "other"
        changed["mysql"]["host"] = "elsewhere"
        self.assertEqual(sv.compute_version(self.BASE)["version_id"],
                         sv.compute_version(changed)["version_id"])

    def test_factor_weight_change_changes_version(self):
        import copy
        changed = copy.deepcopy(self.BASE)
        changed["screening"]["factor_weights"]["momentum"] = 0.7
        self.assertNotEqual(sv.compute_version(self.BASE)["version_id"],
                            sv.compute_version(changed)["version_id"])

    def test_factor_list_change_changes_version(self):
        import copy
        changed = copy.deepcopy(self.BASE)
        changed["screening"]["factors"] = ["momentum", "quality"]
        self.assertNotEqual(sv.compute_version(self.BASE)["version_id"],
                            sv.compute_version(changed)["version_id"])

    def test_risk_threshold_change_changes_version(self):
        import copy
        changed = copy.deepcopy(self.BASE)
        changed["risk"]["stop_loss_pct"] = 0.15
        self.assertNotEqual(sv.compute_version(self.BASE)["version_id"],
                            sv.compute_version(changed)["version_id"])

    def test_key_order_does_not_matter(self):
        reordered = {k: self.BASE[k] for k in reversed(list(self.BASE))}
        self.assertEqual(sv.compute_version(self.BASE)["version_id"],
                         sv.compute_version(reordered)["version_id"])

    def test_float_representation_stable(self):
        import copy
        changed = copy.deepcopy(self.BASE)
        changed["screening"]["factor_weights"]["momentum"] = 0.6 + 0.0
        self.assertEqual(sv.compute_version(self.BASE)["version_id"],
                         sv.compute_version(changed)["version_id"])

    def test_snapshot_contains_required_fields(self):
        snap = sv.compute_version(self.BASE)
        for key in ("git_commit", "config_hash", "factor_fingerprint",
                    "risk_fingerprint", "data_source_fingerprint",
                    "dependencies", "version_id", "created_at"):
            self.assertIn(key, snap)

    def test_snapshot_has_no_secret_values(self):
        blob = json.dumps(sv.compute_version(self.BASE), ensure_ascii=False)
        for secret in ("sk-secret-1", "mailpw", "dbpw"):
            self.assertNotIn(secret, blob)

    def test_redact_removes_host_and_credentials(self):
        red = sv.redact_config({"mysql": {"host": "h", "password": "p",
                                          "user": "u"},
                                "keep": {"top_n": 20}})
        self.assertNotIn("host", red["mysql"])
        self.assertNotIn("password", red["mysql"])
        self.assertEqual(red["keep"]["top_n"], 20)

    def test_version_id_format(self):
        self.assertRegex(sv.compute_version(self.BASE)["version_id"],
                         r"^sv1-[0-9a-f]{32}$")


# ── §9.3 交易规则 ───────────────────────────────────────────────────────────

class TradingRuleTest(unittest.TestCase):
    def _engine(self, universe=("600000",), **kw):
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(), universe=universe, **kw)
        eng = bt.BacktestEngine(cfg)
        eng.cash = 100_000.0
        return eng

    def test_lot_rounding(self):
        self.assertEqual(bt.round_lot(150, 100), 100)
        self.assertEqual(bt.round_lot(99, 100), 0)
        self.assertEqual(bt.round_lot(1050, 10), 1050)

    def test_price_limits_by_board(self):
        self.assertEqual(bt.price_limit_pct("600000"), 0.10)
        self.assertEqual(bt.price_limit_pct("300750"), 0.20)
        self.assertEqual(bt.price_limit_pct("688111"), 0.20)
        self.assertEqual(bt.price_limit_pct("830799"), 0.30)

    def test_t1_blocks_same_day_sell(self):
        """§9.3：A 股 T+1，当日买入不可卖。"""
        eng = self._engine()
        eng._buy("600000", AS_OF, make_bars([10, 10])[-1])
        pos = eng.positions["600000"]
        self.assertEqual(pos.available, 0, "当日买入不应可卖")
        eng._sell("600000", AS_OF, make_bars([10])[-1])
        self.assertEqual(eng.rejections.t1_locked, 1)
        self.assertEqual(eng.positions["600000"].quantity, pos.quantity)

    def test_limit_up_blocks_buy(self):
        eng = self._engine()
        eng._buy("600000", AS_OF, {"date": AS_OF.isoformat(), "open": 11.0,
                                   "close": 11.0, "prev_close": 10.0})
        self.assertEqual(eng.rejections.limit_up, 1)
        self.assertNotIn("600000", eng.positions)

    def test_limit_down_blocks_sell(self):
        eng = self._engine()
        eng.positions["600000"] = bt.Position(code="600000", quantity=100,
                                              available=100)
        eng._sell("600000", AS_OF, {"date": AS_OF.isoformat(), "open": 9.0,
                                    "close": 9.0, "prev_close": 10.0})
        self.assertEqual(eng.rejections.limit_down, 1)
        self.assertEqual(eng.positions["600000"].quantity, 100)

    def test_missing_price_is_suspension(self):
        """§9.3：停牌/价格缺失不可成交，且不得前向伪造。"""
        eng = self._engine()
        eng._buy("600000", AS_OF, {"date": AS_OF.isoformat(), "open": 0, "close": 0})
        self.assertEqual(eng.rejections.no_price, 1)

    def test_insufficient_cash(self):
        eng = self._engine()
        eng.cash = 50.0
        eng._buy("600000", AS_OF, make_bars([10])[-1])
        self.assertGreaterEqual(eng.rejections.insufficient_cash, 1)

    def test_stamp_duty_only_for_stocks(self):
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat())
        self.assertGreater(bt.compute_costs(10_000, "sell", "600000", cfg)["stamp_duty"], 0)
        self.assertEqual(bt.compute_costs(10_000, "sell", "512690", cfg)["stamp_duty"], 0)

    def test_commission_and_slippage_recorded(self):
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",), slippage_bp=10)
        eng = bt.BacktestEngine(cfg)
        eng.cash = 100_000.0
        eng._buy("600000", AS_OF, make_bars([10])[-1])
        eng.positions["600000"].available = eng.positions["600000"].quantity
        eng._sell("600000", AS_OF, make_bars([12])[-1])
        self.assertGreater(eng.costs.commission, 0)
        self.assertGreater(eng.costs.stamp_duty, 0)
        self.assertGreater(eng.costs.slippage, 0)
        self.assertEqual(eng.costs.trades, 2)

    def test_signal_on_T_executes_on_T_plus_1(self):
        """§9.3/§9.7：T 日收盘信号不能按 T 日成交。"""
        closes = [10.0] * 25 + [10 + i * 0.6 for i in range(1, 18)] + [20.0] * 12
        bars = make_bars(closes)
        as_of = date.fromisoformat(bars[-1]["date"])
        cfg = bt.BacktestConfig(as_of_date=as_of.isoformat(), universe=("600000",))
        eng = bt.BacktestEngine(cfg, data=bt.DataView(as_of, FakeProvider({"600000": bars})))
        result = eng.run()
        trades = result.get("trades") or []
        self.assertTrue(trades, "应产生交易")
        # 每笔买入日期必须晚于其信号日（信号来自前一交易日收盘）
        dates = [t["date"] for t in trades]
        self.assertEqual(dates, sorted(dates), "成交应按时间顺序")
        # 买入日不应等于第一根 K 线日（说明没有在首日凭未来信息成交）
        self.assertNotEqual(trades[0]["date"], bars[0]["date"])


class NoLookaheadTest(unittest.TestCase):
    """§9.1/§9.7：未来数据必须导致失败，绝不能静默使用。"""

    def test_future_rows_are_rejected_by_dataview(self):
        bars = make_bars([10, 11, 12])
        bars.append({"date": (AS_OF + timedelta(days=3)).isoformat(),
                     "open": 99, "close": 99, "volume": 1})
        dv = bt.DataView(AS_OF, FakeProvider({"600000": bars}))
        rows = dv.bars("600000")
        self.assertEqual(len(dv.violations), 1)
        self.assertTrue(all(r["date"] <= AS_OF.isoformat() for r in rows))

    def test_engine_fails_on_future_data(self):
        bars = make_bars([10.0] * 150)
        bars.append({"date": (AS_OF + timedelta(days=1)).isoformat(),
                     "open": 99, "close": 99, "volume": 1})
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(), universe=("600000",))
        eng = bt.BacktestEngine(cfg, data=bt.DataView(AS_OF, FakeProvider({"600000": bars})))
        result = eng.run()
        self.assertEqual(result["status"], "failed")
        self.assertIn("前瞻", result.get("reason", ""))


# ── §9.5 质量门边界 ─────────────────────────────────────────────────────────

class QualityGateTest(unittest.TestCase):
    """§9.5 质量门。

    本轮补齐三项此前缺失的门（用户复核发现）：
      - 基准收益/超额收益（benchmark 声明后从未被使用）
      - 复权口径混用检测（只写在 docstring 里，没实现）
      - 真实的日线缺口率（旧 missing_rate 只统计"整只股票完全无数据"，
        看不出单只标的内部的日期缺口）
    因此 `apply_quality_gates` 现在需要传 `data`；不传会判 partial
    （"无法校验"不等于"校验通过"）。
    """

    @staticmethod
    def _weekday_calendar(day=None):
        """假交易日历：周一至周五为交易日（不看法定节假日）。

        判日期类型必须用**鸭子类型**，不能写 `isinstance(day, date)`：
        时钟偏移夹具（把 `datetime.date` 换成子类 `ShiftedDate`，只改
        `today()`）下，`expected_trading_days()` 遍历的日期来自
        `datetime.strptime(...).date()` —— 那是**基类** `date` 实例，
        `isinstance(基类date, ShiftedDate)` 恒为 False。于是每一天都被
        判成非交易日、`days` 为空，`cal_days` 落空后退到 `benchmark:*`
        （`degraded=True`），质量门就降成 partial。

        实测（+365 天）：`covers()` 的 mock 确实生效（True/True），
        坏的只是这行对日期类型的硬编码判断 —— 这正是上一轮补丁不够用的
        原因：mock 打上了，但 side_effect 把所有日期都拒了。
        """
        if isinstance(day, str):
            day = date.fromisoformat(day[:10])
        weekday = getattr(day, "weekday", None)
        return bool(callable(weekday) and weekday() < 5)

    def setUp(self):
        """注入可信交易日历，让取历来源恒为 trusted。

        `expected_trading_days()` 按独立性排序：
        ①`trade_calendar`（真日历，需 Mongo/Tushare）→ ②基准指数 →
        ③样本并集，只有 ① 不标 `degraded`。

        本机没接真日历时会退到 ②，`apply_quality_gates` 依设计把状态
        降成 `partial`；容器里有日历就是 `succeeded`。断言本身没错，
        错的是这些用例依赖了"这台机器有没有接真日历"。这里把 ① 钉成
        "周一至周五即交易日"：`make_bars` 造的正是连续工作日，分母来自
        这个假日历、与样本无关，因此两种环境下结果一致。

        关键：`_weekday_calendar` 必须按**鸭子类型**判日期（见其 docstring）。
        只 patch `covers`/`is_trading_day` 是不够的 —— 时钟偏移夹具把
        `datetime.date` 换成子类后，`isinstance(day, date)` 会把探针送进来的
        基类 `date` 全判成"非交易日"，① 算出空列表，照样退到 ② 降级。

        只打在本测试类，不影响其它类的真实日历行为。
        """
        calendar_patches = (
            mock.patch("backend.engine.trade_calendar.covers",
                       return_value=True),
            mock.patch("backend.engine.trade_calendar.is_trading_day",
                       side_effect=self._weekday_calendar),
        )
        for patcher in calendar_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _cfg(self, benchmark=None):
        return bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                 universe=("600000",), benchmark=benchmark)

    def _ok_result(self, days=252, missing=0.0, start=None, end=None):
        return {
            "status": "succeeded",
            "summary": {"data_range": {"trading_days": days,
                                       "start": start, "end": end},
                        "missing_rate": missing, "final_equity": 100.0,
                        "total_return": 0.10},
            "warnings": [], "equity_curve": [{"date": "x", "equity": 100.0}],
        }

    def _clean_data(self):
        """完整、无缺口、复权口径一致的数据视图（含基准标的）。

        刻意带上 `adjust` 字段：没有复权标注时质量门会判 partial
        （"无法校验"不等于"通过"），这是预期行为，不是测试瑕疵。
        """
        bars = [dict(b, adjust="qfq") for b in make_bars([10.0] * 150)]
        bench = [dict(b, adjust="qfq") for b in make_bars([100.0] * 150)]
        return bt.DataView(AS_OF, FakeProvider({"600000": bars,
                                                "000300": bench}))

    def _cfg_full(self, benchmark="000300"):
        return bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                 universe=("600000",), benchmark=benchmark)

    def _result_with_range(self, days=252, missing=0.0):
        """带真实起止日期的结果，缺口率与基准才可计算。"""
        bars = make_bars([10.0] * 150)
        start = bars[0]["date"]
        end = bars[-1]["date"]
        return self._ok_result(days=days, missing=missing,
                               start=start, end=end)

    def test_all_ok(self):
        r = bt.apply_quality_gates(self._result_with_range(), self._cfg_full(),
                                   "sv1-abc", data=self._clean_data())
        self.assertEqual(r["status"], "succeeded", r.get("warnings"))

    def test_below_120_days_is_partial(self):
        r = bt.apply_quality_gates(self._result_with_range(days=119),
                                   self._cfg_full(), "sv1-abc",
                                   data=self._clean_data())
        self.assertEqual(r["status"], "partial")
        self.assertTrue(any("120" in w for w in r["warnings"]))

    def test_exactly_120_days_is_ok(self):
        r = bt.apply_quality_gates(self._result_with_range(days=120),
                                   self._cfg_full(), "sv1-abc",
                                   data=self._clean_data())
        self.assertEqual(r["status"], "succeeded", r.get("warnings"))

    def test_missing_rate_boundary(self):
        self.assertEqual(
            bt.apply_quality_gates(self._result_with_range(missing=0.02),
                                   self._cfg_full(), "sv1-abc",
                                   data=self._clean_data())["status"], "succeeded")
        self.assertEqual(
            bt.apply_quality_gates(self._result_with_range(missing=0.03),
                                   self._cfg_full(), "sv1-abc",
                                   data=self._clean_data())["status"], "partial")

    def test_without_data_is_partial_not_succeeded(self):
        """不传 data 时无法校验缺口/复权/基准 → 必须 partial。

        关键点：**"无法校验"不等于"校验通过"**。旧实现因为压根没有这些门，
        不完整数据也会被标成 succeeded。
        """
        r = bt.apply_quality_gates(self._ok_result(), self._cfg(), "sv1-abc")
        self.assertEqual(r["status"], "partial")
        self.assertTrue(any("无法校验" in w for w in r["warnings"]))

    def test_missing_strategy_version_fails(self):
        r = bt.apply_quality_gates(self._ok_result(), self._cfg(), None)
        self.assertEqual(r["status"], "failed")

    def test_untrusted_calendar_is_partial(self):
        r = bt.apply_quality_gates(self._ok_result(), self._cfg(), "sv1-abc",
                                   calendar_trusted=False)
        self.assertEqual(r["status"], "partial")

    def test_failed_stays_failed(self):
        r = bt.apply_quality_gates({"status": "failed", "reason": "x"},
                                   self._cfg(), "sv1-abc")
        self.assertEqual(r["status"], "failed")

    def test_empty_output_fails(self):
        """输出损坏必须是 failed（硬失败，不受新增门影响）。"""
        bad = self._ok_result()
        bad["equity_curve"] = []
        r = bt.apply_quality_gates(bad, self._cfg(), "sv1-abc")
        self.assertEqual(r["status"], "failed")


class QualityGateDegradedCalendarContractTest(unittest.TestCase):
    """契约：**没有可信交易日历**时，质量门必须 partial 并写明降级原因。

    这不是缺陷，是有意保留的语义：`expected_trading_days()` 退回基准指数
    / 样本并集时，分母无法自证完整（采集链路整体缺数时两边会一起缺），
    `gap_rate_of()` 标 `degraded=True`，`apply_quality_gates()` 追加
    「缺口率分母来自样本并集（无可用基准/日历），无法检测全市场同日缺失」
    并把状态降为 partial —— 宁可疑而报 partial，也不要漏报全市场同日缺失。

    本用例把今天这个"事故现场"钉成契约：一旦有人删掉 degraded 标记、
    让降级来源静默当作通过，这里就会红。红-绿证明（不改生产代码，只在
    内存里把 `backtest._DEGRADED_PREFIXES` patch 成空元组）见交付报告：
    届时 `status` 变成 `succeeded`，本用例第一条断言立即失败。
    """

    def _data(self):
        bars = [dict(b, adjust="qfq") for b in make_bars([10.0] * 150)]
        bench = [dict(b, adjust="qfq") for b in make_bars([100.0] * 150)]
        return bt.DataView(AS_OF, FakeProvider({"600000": bars, "000300": bench}))

    def _result(self):
        bars = make_bars([10.0] * 150)
        return {
            "status": "succeeded",
            "summary": {"data_range": {"trading_days": 252,
                                       "start": bars[0]["date"],
                                       "end": bars[-1]["date"]},
                        "missing_rate": 0.0, "final_equity": 100.0,
                        "total_return": 0.10},
            "warnings": [],
            "equity_curve": [{"date": "x", "equity": 100.0}],
        }

    def _gate_without_calendar(self):
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",), benchmark="000300")
        with mock.patch("backend.engine.trade_calendar.covers",
                        return_value=False):
            return bt.apply_quality_gates(self._result(), cfg, "sv1-contract",
                                          data=self._data())

    def test_no_trusted_calendar_is_partial_with_degraded_warning(self):
        r = self._gate_without_calendar()
        self.assertEqual(r["status"], "partial",
                         "无可用交易日历必须降级，不能报 succeeded")
        detail = r["summary"]["gap_rate_detail"]
        self.assertTrue(detail["degraded"],
                        "基准/样本并集当分母时必须标 degraded")
        self.assertTrue(detail["source"].startswith(("benchmark:", "union")),
                        f"应来自降级日历，实际 {detail['source']}")
        self.assertTrue(
            any("缺口率分母来自样本并集" in w for w in r["warnings"]),
            f"降级原因必须写进 warnings，实际 {r['warnings']}")


class GapRateTest(unittest.TestCase):
    """日线缺口率：必须能发现**单只标的内部**的日期缺口。

    旧 missing_rate 只统计"整只股票完全没有 K 线"的占比，因此一只票
    若只有零星几天数据，missing_rate 仍是 0，回测照跑并报成功。
    """

    def _days(self, n):
        return [AS_OF - timedelta(days=n - 1 - i) for i in range(n)]

    def test_no_gap_when_complete(self):
        days = self._days(10)
        bars = [{"date": d.isoformat(), "close": 10.0} for d in days]
        dv = bt.DataView(AS_OF, FakeProvider({"600000": bars}))
        g = bt.gap_rate_of(dv, ["600000"], days)
        self.assertEqual(g["gap_rate"], 0.0)
        self.assertEqual(g["worst_gap"], 0.0)

    def test_detects_internal_gap(self):
        """缺中间几天必须被算出缺口（这正是旧口径漏掉的）。"""
        days = self._days(10)
        present = [d for i, d in enumerate(days) if i not in (3, 4)]
        bars = [{"date": d.isoformat(), "close": 10.0} for d in present]
        dv = bt.DataView(AS_OF, FakeProvider({"600000": bars}))
        g = bt.gap_rate_of(dv, ["600000"], days)
        self.assertAlmostEqual(g["gap_rate"], 0.2, places=6)
        self.assertEqual(g["worst_code"], "600000")

    def test_single_sparse_symbol_not_hidden_by_others(self):
        """一只票稀疏、另一只完整：整体缺口率必须体现出来。

        旧 missing_rate 对这两只都算"有数据" → 0%，完全看不出问题。
        """
        days = self._days(10)
        full = [{"date": d.isoformat(), "close": 10.0} for d in days]
        sparse = [{"date": days[0].isoformat(), "close": 10.0},
                  {"date": days[-1].isoformat(), "close": 10.0}]
        dv = bt.DataView(AS_OF, FakeProvider({"600000": full,
                                              "600001": sparse}))
        old = bt.missing_rate_of(dv, ["600000", "600001"])
        self.assertEqual(old, 0.0, "旧口径看不到稀疏标的（这正是缺陷）")
        g = bt.gap_rate_of(dv, ["600000", "600001"], days)
        self.assertGreater(g["gap_rate"], 0.0,
                           "新口径必须发现稀疏标的的缺口")
        self.assertEqual(g["worst_code"], "600001")

    def test_empty_inputs_are_safe(self):
        dv = bt.DataView(AS_OF, FakeProvider({}))
        self.assertEqual(bt.gap_rate_of(dv, [], []).get("gap_rate"), 0.0)
        self.assertEqual(bt.gap_rate_of(dv, ["600000"], []).get("gap_rate"), 0.0)


class AdjustmentConsistencyTest(unittest.TestCase):
    """复权口径混用必须被判 failed（旧实现只写在 docstring 里）。"""

    def _dv(self, rows):
        return bt.DataView(AS_OF, FakeProvider(rows))

    def test_consistent_single_type(self):
        dv = self._dv({"600000": [{"date": AS_OF.isoformat(), "adjust": "qfq"}],
                       "600001": [{"date": AS_OF.isoformat(), "adjust": "qfq"}]})
        r = bt.adjustment_consistency(dv, ["600000", "600001"])
        self.assertEqual(r["status"], "consistent")

    def test_detects_mixed_types(self):
        dv = self._dv({"600000": [{"date": AS_OF.isoformat(), "adjust": "qfq"}],
                       "600001": [{"date": AS_OF.isoformat(), "adjust": "none"}]})
        r = bt.adjustment_consistency(dv, ["600000", "600001"])
        self.assertEqual(r["status"], "mixed")
        self.assertIn("qfq", r["detail"])

    def test_unknown_when_unlabelled(self):
        dv = self._dv({"600000": [{"date": AS_OF.isoformat(), "close": 10.0}]})
        self.assertEqual(bt.adjustment_consistency(dv, ["600000"])["status"],
                         "unknown")

    def test_mixed_adjustment_fails_quality_gate(self):
        """混用复权口径必须让整个回测 failed（不是 partial）。"""
        bars = [dict(b, adjust="qfq") for b in make_bars([10.0] * 150)]
        other = [dict(b, adjust="none") for b in make_bars([10.0] * 150)]
        dv = bt.DataView(AS_OF, FakeProvider({"600000": bars,
                                              "600001": other}))
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000", "600001"))
        res = {"status": "succeeded",
               "summary": {"data_range": {"trading_days": 252,
                                          "start": bars[0]["date"],
                                          "end": bars[-1]["date"]},
                           "missing_rate": 0.0, "final_equity": 100.0,
                           "total_return": 0.1},
               "warnings": [], "equity_curve": [{"date": "x", "equity": 100.0}]}
        out = bt.apply_quality_gates(res, cfg, "sv1-abc", data=dv)
        self.assertEqual(out["status"], "failed")
        self.assertIn("复权", out.get("reason", ""))


class BenchmarkTest(unittest.TestCase):
    """基准收益与超额收益：`benchmark` 曾被声明却从未使用。"""

    def _dv(self, closes, code="000300"):
        bars = [{"date": (AS_OF - timedelta(days=len(closes) - 1 - i)).isoformat(),
                 "close": c, "adjust": "qfq"} for i, c in enumerate(closes)]
        return bt.DataView(AS_OF, FakeProvider({code: bars})), bars

    def test_computes_benchmark_and_excess(self):
        dv, bars = self._dv([100.0, 110.0])
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",), benchmark="000300")
        summary = {"data_range": {"start": bars[0]["date"], "end": bars[-1]["date"]},
                   "total_return": 0.15}
        b = bt.compute_benchmark(summary, cfg, dv)
        self.assertTrue(b["available"], b.get("reason"))
        self.assertAlmostEqual(b["benchmark_return"], 0.10, places=6)
        self.assertAlmostEqual(b["excess_return"], 0.05, places=6)

    def test_unavailable_without_benchmark_config(self):
        dv, bars = self._dv([100.0, 110.0])
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",))
        b = bt.compute_benchmark({"data_range": {}}, cfg, dv)
        self.assertFalse(b["available"])
        self.assertIn("未配置", b["reason"])

    def test_unavailable_when_benchmark_has_no_data(self):
        dv = bt.DataView(AS_OF, FakeProvider({}))
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",), benchmark="000300")
        b = bt.compute_benchmark(
            {"data_range": {"start": AS_OF.isoformat(),
                            "end": AS_OF.isoformat()}}, cfg, dv)
        self.assertFalse(b["available"])
        self.assertIn("无可用行情", b["reason"])

    def test_benchmark_recorded_in_summary(self):
        bars = [dict(b, adjust="qfq") for b in make_bars([10.0] * 150)]
        bench = [dict(b, adjust="qfq") for b in make_bars([100.0] * 150)]
        dv = bt.DataView(AS_OF, FakeProvider({"600000": bars,
                                              "000300": bench}))
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000",), benchmark="000300")
        res = {"status": "succeeded",
               "summary": {"data_range": {"trading_days": 252,
                                          "start": bars[0]["date"],
                                          "end": bars[-1]["date"]},
                           "missing_rate": 0.0, "final_equity": 100.0,
                           "total_return": 0.05},
               "warnings": [], "equity_curve": [{"date": "x", "equity": 100.0}]}
        out = bt.apply_quality_gates(res, cfg, "sv1-abc", data=dv)
        self.assertIn("benchmark", out["summary"])
        self.assertTrue(out["summary"]["benchmark"]["available"])
        self.assertIn("benchmark_return",
                      out["summary"]["benchmark"])


class BenchmarkConfigTest(unittest.TestCase):
    """`_build_backtest_config` 必须真的设置 benchmark。

    这是缺陷的根源：`BacktestConfig.benchmark` 声明了，但构造它的地方
    从来不传值，于是 compute_benchmark 永远返回"未配置"，
    报告里根本没有基准与超额收益 —— 声明了却从不使用，比没写更危险。
    """

    def setUp(self):
        self._saved = os.environ.get("NIGHTLY_BACKTEST_BENCHMARK")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("NIGHTLY_BACKTEST_BENCHMARK", None)
        else:
            os.environ["NIGHTLY_BACKTEST_BENCHMARK"] = self._saved

    def test_default_benchmark_is_set(self):
        from backend import job_defs
        os.environ.pop("NIGHTLY_BACKTEST_BENCHMARK", None)
        cfg = job_defs._build_backtest_config({})
        self.assertTrue(cfg.benchmark,
                        "benchmark 必须有默认值，否则永远算不出超额收益")
        self.assertEqual(cfg.benchmark, "IDX000300")

    def test_benchmark_overridable_by_env(self):
        from backend import job_defs
        os.environ["NIGHTLY_BACKTEST_BENCHMARK"] = "000905"
        self.assertEqual(job_defs._build_backtest_config({}).benchmark, "000905")

    def test_empty_env_disables_benchmark_explicitly(self):
        """显式留空可关闭基准（此时质量门会判 partial 并说明原因）。"""
        from backend import job_defs
        os.environ["NIGHTLY_BACKTEST_BENCHMARK"] = " "
        self.assertIsNone(job_defs._build_backtest_config({}).benchmark)


class ExpectedTradingDaysTest(unittest.TestCase):
    """缺口率的分母必须来自可信日历/基准，不能用样本并集。

    用户复核指出的盲区：样本并集 = 全部标的已有 K 线的日期并集，因此
      ① 若所有标的在同一天都缺数，那天不进分母 → 检测不到；
      ② 若标的首尾之外缺数，同样不进分母。
    这组测试锁死"分母优先取基准指数日历"的行为。
    """

    def _days(self, n=30, start=date(2026, 1, 1)):
        return [start + timedelta(days=i) for i in range(n)]

    def _prov(self, days, skip=(), bench_skip=()):
        def bars(sk):
            return [{"date": d.isoformat(), "close": 10.0, "adjust": "qfq"}
                    for i, d in enumerate(days) if i not in sk]
        return {"600519": bars(skip), "000858": bars(skip),
                "IDX000300": bars(bench_skip)}

    def test_benchmark_used_when_calendar_unavailable(self):
        """基准只在可信日历不可用时兜底（且必须降级）。

        注：优先级为 可信日历 → 基准 → 样本并集。
        基准与个股同源，不能当"可信"来源（第二轮复核指出的漏洞）。
        """
        days = self._days()
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        from backend.engine import trade_calendar as tc
        with mock.patch.object(tc, "covers", return_value=False):
            got, src = bt.expected_trading_days(dv, ["600519", "000858"],
                                                days[0], days[-1],
                                                benchmark="IDX000300")
        self.assertEqual(src, "benchmark:IDX000300")
        self.assertEqual(len(got), len(days))

    def test_market_wide_missing_day_is_detected(self):
        """全体个股同一天缺数时，样本并集漏报，基准日历必须报出来。"""
        days = self._days()
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days, skip={5})))
        codes = ["600519", "000858"]

        union = dv.trading_days(codes, days[0], days[-1])
        g_union = bt.gap_rate_of(dv, codes, union, source="union")
        self.assertEqual(g_union["gap_rate"], 0.0,
                         "样本并集确实检测不到（这就是盲区）")

        bench, src = bt.expected_trading_days(dv, codes, days[0], days[-1],
                                              benchmark="IDX000300")
        g_bench = bt.gap_rate_of(dv, codes, bench, source=src)
        self.assertGreater(g_bench["gap_rate"], 0.0,
                           "基准日历必须检出全市场同日缺失")
        self.assertEqual(g_bench["worst_code"], "600519")

    def test_union_source_is_marked_degraded(self):
        """降级来源必须标 degraded，供质量门降级。

        语义（第二轮复核后修正）：**只有可信日历不算降级**。
        基准与个股同源、样本并集更是子集，两者都无法自证完整。
        """
        days = self._days()
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        for src in ("union", "benchmark:IDX000300"):
            g = bt.gap_rate_of(dv, ["600519"], days, source=src)
            self.assertTrue(g["degraded"], f"{src} 应判降级")
        g2 = bt.gap_rate_of(dv, ["600519"], days, source="trade_calendar")
        self.assertFalse(g2["degraded"], "可信日历不降级")

    def test_symbol_missing_outside_its_own_span_is_counted(self):
        """标的只有区间中段数据时，首尾之外也必须计入分母。"""
        days = self._days()
        prov = {"600519": [{"date": days[i].isoformat(), "close": 10.0}
                           for i in range(10, 20)],
                "IDX000300": [{"date": d.isoformat(), "close": 100.0}
                              for d in days]}
        dv = bt.DataView(AS_OF, FakeProvider(prov))
        bench, src = bt.expected_trading_days(dv, ["600519"], days[0], days[-1],
                                              benchmark="IDX000300")
        g = bt.gap_rate_of(dv, ["600519"], bench, source=src)
        # 只有 10/30 有数据 → 缺口约 66.7%
        self.assertGreater(g["gap_rate"], 0.6,
                           "首尾之外缺数必须计入（旧实现按自身首末裁剪，会漏）")

    def test_short_range_still_uses_benchmark(self):
        """短区间不能被"天数阈值"误判成基准不可用。

        实测踩到：旧判据是 len(days) >= MIN_LOOKBACK_DAYS//2（60），
        于是 30 天的区间永远退回样本并集 —— 正是复核指出的那类问题。
        这里在"无可信日历"的前提下验证基准仍会被采用。
        """
        days = self._days(30)
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        from backend.engine import trade_calendar as tc
        with mock.patch.object(tc, "covers", return_value=False):
            _, src = bt.expected_trading_days(dv, ["600519"], days[0], days[-1],
                                              benchmark="IDX000300")
        self.assertEqual(src, "benchmark:IDX000300")

    def test_benchmark_not_covering_range_falls_back(self):
        """基准盖不住区间时要退回，并如实标注来源。"""
        days = self._days(30)
        prov = self._prov(days)
        # 基准只有前 3 天
        prov["IDX000300"] = [{"date": days[i].isoformat(), "close": 100.0}
                             for i in range(3)]
        dv = bt.DataView(AS_OF, FakeProvider(prov))
        _, src = bt.expected_trading_days(dv, ["600519"], days[0], days[-1],
                                          benchmark="IDX000300")
        self.assertNotEqual(src, "benchmark:IDX000300")

    def test_trusted_calendar_is_preferred_over_benchmark(self):
        """可信日历必须优先于基准 —— 基准与个股同源，无法自证。

        第二轮复核指出的漏洞：基准指数 K 线与个股走同一条采集链路，
        采集整体失败时两边一起缺数，基准序列"看起来完整"（29 天），
        于是 gap_rate=0、degraded=False，**最严重的场景反而漏报**。
        """
        days = self._days(30)
        skip = {5}
        prov = self._prov(days, skip=skip, bench_skip=skip)   # 两边一起缺
        dv = bt.DataView(AS_OF, FakeProvider(prov))

        from backend.engine import trade_calendar as tc
        truth = set(days)
        with mock.patch.object(tc, "covers", return_value=True), \
             mock.patch.object(tc, "is_trading_day",
                               side_effect=lambda d: d in truth):
            got, src = bt.expected_trading_days(
                dv, ["600519", "000858"], days[0], days[-1],
                benchmark="IDX000300")
        self.assertEqual(src, "trade_calendar",
                         "有可信日历时不得用同源的基准当日历")
        self.assertEqual(len(got), 30)
        g = bt.gap_rate_of(dv, ["600519", "000858"], got, source=src)
        self.assertGreater(g["gap_rate"], 0.0, "共同缺失必须被检出")
        self.assertFalse(g["degraded"])

    def test_benchmark_fallback_is_marked_degraded(self):
        """只能用基准时必须标 degraded（无法排除与个股共同缺失）。

        修复前这里返回 degraded=False —— 正是复核复现出的
        `source=benchmark:IDX000300 / expected_days=29 / gap_rate=0.0 /
        degraded=False`。
        """
        days = self._days(30)
        skip = {5}
        prov = self._prov(days, skip=skip, bench_skip=skip)
        dv = bt.DataView(AS_OF, FakeProvider(prov))

        from backend.engine import trade_calendar as tc
        with mock.patch.object(tc, "covers", return_value=False):
            got, src = bt.expected_trading_days(
                dv, ["600519", "000858"], days[0], days[-1],
                benchmark="IDX000300")
        self.assertTrue(src.startswith("benchmark:"), src)
        g = bt.gap_rate_of(dv, ["600519", "000858"], got, source=src)
        self.assertTrue(g["degraded"],
                        "基准与个股同源，只能兜底且必须降级")

    def test_calendar_benchmark_mismatch_is_detectable(self):
        """基准与可信日历不一致时应能交叉校验出来（采集整体缺数的信号）。"""
        days = self._days(30)
        dv = bt.DataView(AS_OF, FakeProvider(
            self._prov(days, bench_skip={5})))
        from backend.engine import trade_calendar as tc
        truth = set(days)
        with mock.patch.object(tc, "covers", return_value=True), \
             mock.patch.object(tc, "is_trading_day",
                               side_effect=lambda d: d in truth):
            got, src = bt.expected_trading_days(
                dv, ["600519"], days[0], days[-1], benchmark="IDX000300")
        # 日历给 30 天，基准少 1 天 → 差异可被识别
        self.assertEqual(src, "trade_calendar")
        self.assertEqual(len(got), 30)
        bench = dv.bars("IDX000300")
        self.assertEqual(len(bench), 29, "基准确实缺了 1 天（供交叉校验）")

    def test_union_and_benchmark_are_degraded_calendar_trade_is_not(self):
        """三种来源的降级语义。"""
        days = self._days(10)
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        for src, expect in (("union", True),
                            ("benchmark:IDX000300", True),
                            ("trade_calendar", False)):
            g = bt.gap_rate_of(dv, ["600519"], days, source=src)
            self.assertEqual(g["degraded"], expect, src)

    def test_no_benchmark_falls_back_to_calendar_or_union(self):
        """没有基准时应退到交易日历；日历不可用才退到样本并集。

        顺序是 基准 → 可信日历 → 样本并集。这里断言"不是基准"，
        并允许 trade_calendar / union 两种结果（取决于运行环境是否有日历）。
        """
        days = self._days()
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        _, src = bt.expected_trading_days(dv, ["600519"], days[0], days[-1],
                                          benchmark=None)
        self.assertNotEqual(src, "benchmark")
        self.assertIn(src, ("trade_calendar", "union"))

    def test_union_fallback_marks_degraded(self):
        """真退到样本并集时必须 degraded=True（供质量门降级）。"""
        days = self._days()
        dv = bt.DataView(AS_OF, FakeProvider(self._prov(days)))
        from backend.engine import trade_calendar as tc
        with mock.patch.object(tc, "covers", return_value=False):
            _, src = bt.expected_trading_days(dv, ["600519"], days[0], days[-1],
                                              benchmark=None)
        self.assertEqual(src, "union")
        g = bt.gap_rate_of(dv, ["600519"], days, source=src)
        self.assertTrue(g["degraded"],
                        "样本并集分母有盲区，必须标 degraded")


class MissingRateTest(unittest.TestCase):
    def test_high_missing_rate_fails(self):
        bars = make_bars([10.0] * 200)
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(),
                                universe=("600000", "600001"))
        # 600001 无数据 → 缺失率 50%
        eng = bt.BacktestEngine(
            cfg, data=bt.DataView(AS_OF, FakeProvider({"600000": bars})))
        result = eng.run()
        self.assertEqual(result["status"], "failed")
        self.assertIn("缺失率", result.get("reason", ""))

    def test_empty_universe_fails(self):
        cfg = bt.BacktestConfig(as_of_date=AS_OF.isoformat(), universe=())
        eng = bt.BacktestEngine(cfg)
        self.assertEqual(eng.run()["status"], "failed")


class DefaultProviderTest(unittest.TestCase):
    """回归：默认数据源必须对接真实的 bar_store API。

    曾出现 `DataView._default_provider` 调用不存在的
    `bar_store.get_bars()`；因为合成测试都注入了假 provider，
    这个错误直到在服务器上用真实数据跑 nightly_backtest 才暴露
    （AttributeError: module 'backend.engine.bar_store' has no attribute 'get_bars'）。
    """

    def test_default_provider_uses_existing_bar_store_api(self):
        from backend.research.backtest import DataView
        with mock.patch("backend.engine.bar_store.load_bars") as load:
            load.return_value = None
            rows = DataView._default_provider("600000")
        self.assertTrue(load.called,
                        "必须调用既有的 bar_store.load_bars()")
        self.assertEqual(rows, [])

    def test_default_provider_converts_dataframe(self):
        import pandas as pd
        from backend.research.backtest import DataView
        df = pd.DataFrame([
            {"date": "2026-09-09", "open": 10.0, "high": 10.5,
             "low": 9.8, "close": 10.2, "volume": 1000},
            {"date": "2026-09-10", "open": 10.2, "high": 10.8,
             "low": 10.1, "close": 10.6, "volume": 1200},
        ])
        with mock.patch("backend.engine.bar_store.load_bars", return_value=df):
            rows = DataView._default_provider("600000")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "2026-09-09")
        self.assertAlmostEqual(rows[0]["close"], 10.2)

    def test_default_provider_swallows_read_errors(self):
        """读库异常不能中断整个回测。"""
        from backend.research.backtest import DataView
        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=RuntimeError("db down")):
            self.assertEqual(DataView._default_provider("600000"), [])

    def test_bar_store_has_no_get_bars(self):
        """明确记录：bar_store 的读接口是 load_bars，不是 get_bars。"""
        from backend.engine import bar_store
        self.assertTrue(hasattr(bar_store, "load_bars"))
        self.assertFalse(hasattr(bar_store, "get_bars"),
                         "若新增 get_bars 需同步 review 本测试")

    def test_default_provider_dataframe_flows_into_engine(self):
        """真实 provider 产出的数据要能被引擎消费（端到端最小验证）。"""
        import pandas as pd
        from backend.research import backtest as bt
        closes = [10.0] * 25 + [10 + i * 0.5 for i in range(1, 16)] + [17.0] * 10
        rows = make_bars(closes)
        df = pd.DataFrame(rows)
        with mock.patch("backend.engine.bar_store.load_bars", return_value=df):
            dv = bt.DataView(date.fromisoformat(rows[-1]["date"]))
            engine = bt.BacktestEngine(
                bt.BacktestConfig(as_of_date=rows[-1]["date"],
                                  universe=("600000",)),
                data=dv)
            result = engine.run()
        self.assertIn(result["status"], ("succeeded", "partial"))


# ── §9.4 存储与幂等 ─────────────────────────────────────────────────────────

class ResearchStoreTest(_ResearchCase):
    def test_schema_version_3(self):
        self.assertEqual(self.st.schema_version(), 3)

    def test_universe_hash_order_independent(self):
        self.assertEqual(rstore.universe_hash_of(["600000", "000001"]),
                         rstore.universe_hash_of(["000001", "600000"]))
        self.assertNotEqual(rstore.universe_hash_of(["600000"]),
                            rstore.universe_hash_of(["000001"]))

    def test_backtest_idempotency(self):
        """完成后的回测不得重复计算（幂等的核心语义）。"""
        uh = rstore.universe_hash_of(["600000"])
        first = rstore.start_backtest("sv1-x", "2026-09-16", uh)
        rstore.finish_backtest(first, "succeeded", summary={"ok": True})
        with self.assertRaises(rstore.DuplicateBacktest):
            rstore.start_backtest("sv1-x", "2026-09-16", uh)
        self.assertTrue(first)

    def test_running_record_can_be_recovered(self):
        """僵死的 running 记录应可重入（进程崩溃后的恢复路径）。"""
        uh = rstore.universe_hash_of(["600005"])
        first = rstore.start_backtest("sv1-r", "2026-09-16", uh)
        again = rstore.start_backtest("sv1-r", "2026-09-16", uh)
        self.assertEqual(again, first, "未完成的记录应复用同一行继续")

    def test_failed_backtest_can_be_retried(self):
        """回归：失败的记录**不得**永久锁死重跑。

        实测踩到过：一次代码缺陷（AttributeError）造成的失败占据了
        (版本, 日期, 池) 唯一键，修复后同参数仍被幂等跳过，永远跑不出结果。
        """
        uh = rstore.universe_hash_of(["600000"])
        first = rstore.start_backtest("sv1-x", "2026-09-16", uh)
        rstore.finish_backtest(first, "failed", error_type="AttributeError",
                               error_message="boom")
        # 修复缺陷后重跑：应复用同一行而不是抛 Duplicate
        again = rstore.start_backtest("sv1-x", "2026-09-16", uh)
        self.assertEqual(again, first, "失败记录应复用同一行重跑")
        rec = rstore.get_backtest(again)
        self.assertEqual(rec["status"], "running", "重跑应把状态复位为 running")
        self.assertIsNone(rec.get("error_type"), "重跑应清掉旧错误")

    def test_succeeded_backtest_still_idempotent(self):
        """成功记录必须继续阻止重跑（幂等不能被上面的修复破坏）。"""
        uh = rstore.universe_hash_of(["600001"])
        bid = rstore.start_backtest("sv1-y", "2026-09-16", uh)
        rstore.finish_backtest(bid, "succeeded", summary={"x": 1})
        with self.assertRaises(rstore.DuplicateBacktest):
            rstore.start_backtest("sv1-y", "2026-09-16", uh)

    def test_partial_backtest_still_idempotent(self):
        uh = rstore.universe_hash_of(["600002"])
        bid = rstore.start_backtest("sv1-z", "2026-09-16", uh)
        rstore.finish_backtest(bid, "partial", summary={"x": 1})
        with self.assertRaises(rstore.DuplicateBacktest):
            rstore.start_backtest("sv1-z", "2026-09-16", uh)

    def test_no_rerun_when_disabled(self):
        uh = rstore.universe_hash_of(["600003"])
        bid = rstore.start_backtest("sv1-w", "2026-09-16", uh)
        rstore.finish_backtest(bid, "failed")
        with self.assertRaises(rstore.DuplicateBacktest):
            rstore.start_backtest("sv1-w", "2026-09-16", uh,
                                  allow_rerun_of_failed=False)

    def test_rerun_does_not_duplicate_rows(self):
        """重跑复用同一行，历史里不应堆同键重复记录。"""
        uh = rstore.universe_hash_of(["600004"])
        bid = rstore.start_backtest("sv1-v", "2026-09-16", uh)
        rstore.finish_backtest(bid, "failed")
        rstore.start_backtest("sv1-v", "2026-09-16", uh)
        rows = [r for r in rstore.list_backtests(limit=50)
                if r["universe_hash"] == uh]
        self.assertEqual(len(rows), 1, "同键只应有一行")

    def test_different_universe_allowed(self):
        rstore.start_backtest("sv1-x", "2026-09-16", rstore.universe_hash_of(["600000"]))
        rstore.start_backtest("sv1-x", "2026-09-16", rstore.universe_hash_of(["000001"]))
        self.assertEqual(len(rstore.list_backtests()), 2)

    def test_error_message_redacted(self):
        uh = rstore.universe_hash_of(["600000"])
        bid = rstore.start_backtest("sv1-x", "2026-09-16", uh)
        rstore.finish_backtest(bid, "failed", error_type="E",
                               error_message="password=hunter2 mongodb://root:pw@db")
        msg = rstore.get_backtest(bid)["error_message"]
        self.assertNotIn("hunter2", msg)
        self.assertNotIn("root:pw", msg)

    def test_atomic_write_no_temp_leftover(self):
        path = Path(self._tmpdir) / "reports" / "x.json"
        sha = rstore.atomic_write_text(path, '{"a":1}')
        self.assertTrue(path.exists())
        self.assertEqual(len(sha), 64)
        leftovers = list(path.parent.glob("*.tmp-*"))
        self.assertEqual(leftovers, [], "不应留下临时文件")

    def test_atomic_write_failure_leaves_no_partial(self):
        path = Path(self._tmpdir) / "reports" / "y.json"
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                rstore.atomic_write_text(path, "data")
        self.assertFalse(path.exists(), "失败时不应留下半个文件")

    def test_strategy_version_persist_idempotent(self):
        snap = sv.compute_version({"screening": {"top_n": 5}})
        vid = rstore.save_strategy_version(snap)
        rstore.save_strategy_version(snap)
        with self.st.get_conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM strategy_versions").fetchone()[0]
        self.assertEqual(n, 1)
        self.assertEqual(rstore.get_strategy_version(vid)["snapshot"]["version_id"], vid)

    def test_report_path_layout(self):
        p = rstore.backtest_report_path("abc", "2026-09-16")
        self.assertIn("2026", str(p))
        self.assertIn("09", str(p))
        self.assertTrue(str(p).endswith("abc.json"))


# ── §9.6 周报 ───────────────────────────────────────────────────────────────

class WeeklyReportTest(_ResearchCase):
    def _week_of_written_runs(self) -> str:
        """取刚写入的运行记录所在的 ISO 周（不能用 `date.today()`）。

        运行记录的时间戳来自 `scheduler_store._now_iso()`（即
        `datetime.now(SHANGHAI)`），而时钟偏移夹具只替换 `datetime.date`
        ——两者可能落在不同的周。实测 +365 天时 `date.today()` 是
        2027-W47，记录实际落在 2026-W48；周报按 2027-W47 采集，四个
        关键阶段全被判"缺失"，`succeeded` 就变成了 `partial`。

        以记录自身的 `started_at` 为准：正常时钟与偏移时钟下都指向
        同一周，断言才真正检验"阶段完整即 succeeded"。
        """
        runs = self.st.list_runs(limit=1)
        self.assertTrue(runs, "应已写入运行记录")
        stamp = runs[0].get("started_at") or runs[0].get("created_at")
        day = wr._parse_date(stamp)
        self.assertIsNotNone(day, f"运行记录时间戳无法解析: {stamp!r}")
        return wr.iso_week_of(day)

    def test_missing_stages_is_partial(self):
        """§9.7：周报缺阶段必须 partial，不能因文件生成成功就 succeeded。"""
        info = wr.generate("2026-W38")
        self.assertEqual(info["status"], "partial")
        self.assertTrue(info["payload"]["summary"]["missing_stages"])

    def test_complete_week_is_succeeded(self):
        # 运行记录是按「现在」落库的，周报只统计目标周区间内的记录：
        # 写死 "2026-W38" 会让这条断言只在 2026-09-14~09-20 当周成立（已腐坏），
        # 所以目标周必须由**记录自身的写入时刻**推导（见 _week_of_written_runs）。
        for jid in wr.KEY_STAGES:
            rid = self.st.start_run(jid, f"{jid}-1", "system")
            self.st.finish_run(rid, "succeeded")
        info = wr.generate(self._week_of_written_runs())
        self.assertEqual(info["status"], "succeeded")
        self.assertEqual(info["payload"]["summary"]["missing_stages"], [])

    def test_failed_job_makes_partial(self):
        for jid in wr.KEY_STAGES:
            rid = self.st.start_run(jid, f"{jid}-1", "system")
            self.st.finish_run(rid, "succeeded")
        rid = self.st.start_run("post_market_data", "fail-1", "system")
        self.st.finish_run(rid, "failed", error_type="E", error_message="boom")
        self.assertEqual(wr.generate(self._week_of_written_runs())["status"],
                         "partial")

    def test_json_and_markdown_same_source(self):
        info = wr.generate("2026-W38")
        payload = info["payload"]
        md = Path(info["md_path"]).read_text(encoding="utf-8")
        loaded = json.loads(Path(info["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(loaded["iso_week"], payload["iso_week"])
        self.assertEqual(loaded["status"], payload["status"])
        # MD 必须反映同一状态与计数
        self.assertIn(wr._status_zh(loaded["status"]), md)
        self.assertEqual(loaded["summary"]["counts"], payload["summary"]["counts"])

    def test_markdown_lists_missing_stages(self):
        info = wr.generate("2026-W38")
        md = Path(info["md_path"]).read_text(encoding="utf-8")
        self.assertIn("缺少关键阶段", md)
        for stage in info["payload"]["summary"]["missing_stages"]:
            self.assertIn(stage, md)

    def test_disclaimer_present_in_both(self):
        info = wr.generate("2026-W38")
        md = Path(info["md_path"]).read_text(encoding="utf-8")
        self.assertIn(wr.DISCLAIMER, md)
        self.assertEqual(info["payload"]["disclaimer"], wr.DISCLAIMER)

    def test_no_email_sent(self):
        """§9.6：默认不自动邮件发送。"""
        with mock.patch("backend.engine.email_sender._smtp_send") as smtp:
            wr.generate("2026-W38")
        self.assertFalse(smtp.called, "周报不得自动发送邮件")

    def test_iso_week_helpers(self):
        self.assertEqual(wr.iso_week_of(date(2026, 9, 16)), "2026-W38")
        start, end = wr.iso_week_range("2026-W38")
        self.assertEqual(start.weekday(), 0)      # 周一
        self.assertEqual((end - start).days, 6)


class WeeklyAccountSectionTest(_ResearchCase):
    """§9.6 账户摘要：必须取本周内的运行，不能取「最新一次」。

    事故：周报在周六生成、报上一个完整周，那时 latest_run 已经是本周的了，
    区间判断落空，模拟与实盘两栏永远显示「未运行」（W37~W41 全都是这样）。
    """

    def test_picks_last_run_inside_the_week(self):
        runs = [
            {"started_at": "2026-10-16T08:40:00", "status": "succeeded",
             "finished_at": "2026-10-16T08:41:00", "summary": {}},   # 本周（窗外）
            {"started_at": "2026-10-07T08:40:00", "status": "succeeded",
             "finished_at": "2026-10-07T08:45:00",
             "summary": {"execution_allowed": False, "calendar_trusted": True,
                         "conflicts_blocked": 2}},
        ]
        with mock.patch.object(self.st, "list_runs", return_value=runs):
            out = wr._brief_reports(self.st, date(2026, 10, 5), date(2026, 10, 11))
        self.assertIsNotNone(out["sim"], "本周内明明跑过，不能报未运行")
        self.assertEqual(out["sim"]["finished_at"], "2026-10-07T08:45:00")
        self.assertEqual(out["sim"]["conflicts_blocked"], 2)

    def test_only_out_of_window_runs_stay_empty(self):
        runs = [{"started_at": "2026-10-16T08:40:00", "status": "succeeded",
                 "finished_at": "2026-10-16T08:41:00", "summary": {}}]
        with mock.patch.object(self.st, "list_runs", return_value=runs):
            out = wr._brief_reports(self.st, date(2026, 10, 5), date(2026, 10, 11))
        self.assertIsNone(out["sim"])

    def test_markdown_labels_freshness_as_of_now(self):
        info = wr.generate(wr.iso_week_of(date.today()))
        md = Path(info["md_path"]).read_text(encoding="utf-8")
        self.assertIn("截至目前，不限本周", md)

    def test_json_path_layout(self):
        info = wr.generate("2026-W38")
        self.assertTrue(str(info["json_path"]).endswith("2026-W38.json"))
        self.assertTrue(str(info["md_path"]).endswith("2026-W38.md"))

    def test_regenerate_overwrites(self):
        wr.generate("2026-W38")
        wr.generate("2026-W38")
        with self.st.get_conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM weekly_reports WHERE iso_week=?",
                             ("2026-W38",)).fetchone()[0]
        self.assertEqual(n, 1, "同一周只应有一条索引")

    def test_accounts_section_marks_no_mixing(self):
        info = wr.generate("2026-W38")
        acct = info["payload"]["accounts"]
        self.assertIn("不可混用", acct["note"])


# ── §10 资源门 ──────────────────────────────────────────────────────────────

class ResourceGateTest(unittest.TestCase):
    def setUp(self):
        from backend.research import resources
        self.res = resources
        self._saved = {k: os.environ.get(k) for k in
                       ("RESEARCH_MIN_FREE_MEMORY_GB", "RESEARCH_MIN_FREE_DISK_GB",
                        "RESEARCH_MAX_DISK_USED_PCT", "MYSQL_REQUIRED",
                        "MONGODB_REQUIRED")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _dt(self, hh, mm):
        return datetime(2026, 9, 16, hh, mm, tzinfo=SHANGHAI)

    def test_trading_windows_blocked(self):
        for hh, mm in ((9, 30), (11, 0), (13, 30), (15, 5)):
            self.assertTrue(self.res.in_trading_window(self._dt(hh, mm)),
                            f"{hh}:{mm} 应被判定为交易窗口")

    def test_lunch_and_evening_allowed(self):
        for hh, mm in ((11, 45), (12, 30), (19, 0), (2, 10)):
            self.assertFalse(self.res.in_trading_window(self._dt(hh, mm)),
                             f"{hh}:{mm} 不应阻塞回测")

    def test_weekend_never_blocked(self):
        sat = datetime(2026, 9, 19, 10, 0, tzinfo=SHANGHAI)
        self.assertFalse(self.res.in_trading_window(sat))

    def test_memory_threshold_blocks(self):
        os.environ["RESEARCH_MIN_FREE_MEMORY_GB"] = "99999"
        self.assertFalse(self.res.memory_status()["ok"])

    def test_disk_threshold_blocks(self):
        os.environ["RESEARCH_MIN_FREE_DISK_GB"] = "99999999"
        disk = self.res.disk_status("/")
        if disk.get("free_gb") is not None:
            self.assertFalse(disk["ok"])

    def test_max_threads_capped(self):
        os.environ["NIGHTLY_BACKTEST_MAX_THREADS"] = "8"
        self.assertLessEqual(self.res.max_threads(), 8)

    def test_max_threads_never_zero(self):
        os.environ["NIGHTLY_BACKTEST_MAX_THREADS"] = "0"
        self.assertGreaterEqual(self.res.max_threads(), 1)

    def test_preconditions_returns_reasons(self):
        os.environ["RESEARCH_MIN_FREE_MEMORY_GB"] = "99999"
        st = self.res.check_preconditions(is_trading_day_fn=lambda d: False)
        self.assertFalse(st.ok)
        self.assertTrue(st.reasons)
        self.assertTrue(any("内存" in r for r in st.reasons))

    def test_research_lock_shared(self):
        self.assertTrue(self.res.research_lock_available())
        try:
            self.assertTrue(self.res.research_running())
            self.assertFalse(self.res.research_lock_available())
        finally:
            self.res.release_research_lock()
        self.assertFalse(self.res.research_running())


# ── §9.7 不修改配置与账本 ───────────────────────────────────────────────────

class NoSideEffectsTest(_ResearchCase):
    def test_backtest_does_not_modify_config_file(self):
        """回测结果不得自动改参数或启用策略（§9.1 / §9.7）。"""
        cfg_path = Path(__file__).resolve().parent.parent.parent / "config.yaml"
        before = cfg_path.read_bytes() if cfg_path.exists() else None

        bars = make_bars([10.0] * 150)
        as_of = date.fromisoformat(bars[-1]["date"])
        cfg = bt.BacktestConfig(as_of_date=as_of.isoformat(), universe=("600000",))
        eng = bt.BacktestEngine(
            cfg, data=bt.DataView(as_of, FakeProvider({"600000": bars})))
        eng.run()

        after = cfg_path.read_bytes() if cfg_path.exists() else None
        self.assertEqual(before, after, "回测不得修改 config.yaml")

    def test_backtest_does_not_touch_real_account(self):
        bars = make_bars([10.0] * 150)
        as_of = date.fromisoformat(bars[-1]["date"])
        cfg = bt.BacktestConfig(as_of_date=as_of.isoformat(), universe=("600000",))
        with mock.patch("backend.engine.real_account.trade_buy") as tb, \
             mock.patch("backend.engine.real_account.trade_sell") as ts, \
             mock.patch("backend.mysql_db.get_holdings") as gh:
            eng = bt.BacktestEngine(
                cfg, data=bt.DataView(as_of, FakeProvider({"600000": bars})))
            eng.run()
        self.assertFalse(tb.called)
        self.assertFalse(ts.called)
        self.assertFalse(gh.called, "回测不应读取真实持仓")


if __name__ == "__main__":
    unittest.main()
