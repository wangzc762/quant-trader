"""``backend/scripts/audit_production.py`` 的单测。

全部用假数据 / mock：**一条也不连 Mongo、MySQL、行情源**。这些用例要能在一台
没有数据库的机器上跑，否则「生产体检」本身就成了又一个必须先有生产环境才能
验证的东西。
"""

import contextlib
import io
import json
import unittest
from datetime import date, timedelta
from unittest import mock

from backend.scripts import audit_production as m

_MISSING = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _cand(price=10.0, tech=0.70, itype="stock", code="600000"):
    """一只候选：字段名与 screener 落库的 candidates 行一致。"""
    return {
        "code": code,
        "name": f"测试{code}",
        "price": price,
        "qbot_strategy_score": tech,
        "instrument_type": itype,
    }


def _doc(day, regime=_MISSING, candidates=None):
    """一条 screening_results 假文档。regime 传 _MISSING 表示 summary 里没有它。"""
    doc = {
        "date": day,
        "candidates": [_cand()] if candidates is None else candidates,
        "summary": {},
    }
    if regime is not _MISSING:
        doc["summary"]["regime"] = regime
    return doc


@contextlib.contextmanager
def _stubbed(*, docs=(), newest=None, codes=0, account=None, holdings=(),
             regime=None, fail=None, shadow_exc=None, equity_rows=None,
             equity_exc=None):
    """把 main 的四个取数函数 + 影子/净值两个旁路模块全部打桩。

    fail 指定哪个取数函数抛 RuntimeError；shadow_exc / equity_exc 让对应旁路
    模块抛异常（用来测「检查没做成就得报警」）；equity_rows 默认给 12 行
    「现金不变」的健康序列，避免空表被当成「净值序列过短」。
    """
    account = {"total_investment": 10000.0, "available_cash": 5000.0,
               "total_current_value": 5000.0} if account is None else account
    stubs = {
        "load_screening_docs": mock.Mock(return_value=list(docs)),
        "load_bars_state": mock.Mock(return_value=(newest, codes)),
        "load_account_state": mock.Mock(return_value=(account, list(holdings))),
        "load_regime": mock.Mock(return_value=regime or {}),
        # 体检新增的「日线陈旧」也要连库；无 Mongo 环境会走 DNS 重试并往
        # stderr 写一行，让「全部绿色」类用例的 assertEqual(err, "") 失败。
        "summarize_staleness": mock.Mock(return_value=None),
    }
    if fail:
        stubs[fail] = mock.Mock(side_effect=RuntimeError("boom"))
    today = date.today()
    if equity_rows is None:
        equity_rows = [{"record_date": (today - timedelta(days=offset)).isoformat(),
                        "total_assets": 10000.0,
                        "available_cash": 5000.0,
                        "market_value": 5000.0,
                        "holdings_count": 1}
                       for offset in range(11, -1, -1)]

    shadow_mod = mock.Mock()
    shadow_mod.DEFAULT_WINDOWS = (20, 60)
    if shadow_exc is None:
        shadow_mod._compute = mock.Mock(
            side_effect=lambda days=60: {"days": int(days), "basket_mean": 1.0,
                                         "strategy_ret": 4.0, "excess": 3.0,
                                         "invest": 0.65})
    else:
        shadow_mod._compute = mock.Mock(side_effect=shadow_exc)
    # 同理：允许调用方传异常实例/异常类，测两条告警分支。
    equity_mod = mock.Mock()
    if equity_exc is None:
        equity_mod.get_daily_equity = mock.Mock(
            side_effect=lambda days=60: list(equity_rows))
    else:
        equity_mod.get_daily_equity = mock.Mock(side_effect=equity_exc)
    modules = {"backend.scripts.shadow_benchmark": shadow_mod,
               "backend.mysql_db": equity_mod}
    shim = mock.Mock()
    shim.import_module = mock.Mock(side_effect=lambda name: modules[name])
    with mock.patch.multiple(m, **stubs) as patched, \
            mock.patch.object(m, "importlib", shim, create=True):
        yield patched


def _run_main(argv):
    """跑 main，收走 stdout/stderr，返回 (rc, out, err)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _green_kwargs():
    """一份全绿的 build_report 入参。"""
    today = date.today()
    return dict(
        screening_docs=[_doc(today.isoformat(), "进攻",
                             [_cand(price=10.0, tech=0.80)])],
        bars_newest=today.isoformat(),
        bars_codes=["600000", "000001"],
        account={"total_investment": 10000.0, "available_cash": 5000.0,
                 "total_current_value": 5000.0},
        holdings=[{"code": "600000", "current_amount": 5000.0}],
        regime={"regime": "进攻", "allow_buy": True, "close": 4000.0,
                "ma20": 3900.0, "ma60": 3800.0, "drawdown_pct": 2.5},
        today=today,
        budget=2000.0,
    )


# ── 预算与一手成本 ─────────────────────────────────────────────────────────

class AuditProductionMathTest(unittest.TestCase):
    def test_slot_budget_matches_round_seven_reading(self):
        # 第 7 轮背景里的那组数：5,893.06 总资产 / 5 个名额 = 1,178.61。
        self.assertEqual(m.slot_budget(5893.06), 1178.61)

    def test_slot_budget_zero_is_zero(self):
        self.assertEqual(m.slot_budget(0), 0.0)
        self.assertEqual(m.slot_budget(0.0, 0.2), 0.0)

    def test_slot_budget_negative_is_zero(self):
        self.assertEqual(m.slot_budget(-1000.0), 0.0)
        self.assertEqual(m.slot_budget(1000.0, -0.2), 0.0)

    def test_slot_budget_custom_pct_rounds_to_cents(self):
        self.assertEqual(m.slot_budget(1000.0, 0.333), 333.0)
        self.assertEqual(m.slot_budget(1000.0, 0.3333), 333.3)
        self.assertEqual(m.slot_budget(1000.0, 1.0), 1000.0)

    def test_max_affordable_price_uses_one_lot(self):
        self.assertEqual(m.max_affordable_price(1178.61), 11.79)
        self.assertEqual(m.max_affordable_price(1234.0), 12.34)

    def test_max_affordable_price_non_positive_is_zero(self):
        self.assertEqual(m.max_affordable_price(0), 0.0)
        self.assertEqual(m.max_affordable_price(-1), 0.0)

    def test_max_affordable_price_custom_lot(self):
        self.assertEqual(m.max_affordable_price(1000.0, lot=200), 5.0)
        self.assertEqual(m.max_affordable_price(1000.0, lot=0), 0.0)

    def test_candidate_lot_cost_numeric(self):
        self.assertEqual(m.candidate_lot_cost({"price": 12.34}), 1234.0)
        self.assertEqual(m.candidate_lot_cost({"price": 12.345}), 1234.5)
        self.assertEqual(m.candidate_lot_cost({"price": 5}), 500.0)

    def test_candidate_lot_cost_custom_lot(self):
        self.assertEqual(m.candidate_lot_cost({"price": 5.0}, lot=200), 1000.0)

    def test_candidate_lot_cost_missing_price(self):
        self.assertIsNone(m.candidate_lot_cost({}))
        self.assertIsNone(m.candidate_lot_cost({"code": "600000"}))

    def test_candidate_lot_cost_rejects_string_price(self):
        # 坏数据不能洗成「买得起」。
        self.assertIsNone(m.candidate_lot_cost({"price": "12.34"}))
        self.assertIsNone(m.candidate_lot_cost({"price": ""}))

    def test_candidate_lot_cost_rejects_zero_and_negative(self):
        self.assertIsNone(m.candidate_lot_cost({"price": 0}))
        self.assertIsNone(m.candidate_lot_cost({"price": -5.0}))

    def test_candidate_lot_cost_rejects_none_bool_and_nan(self):
        self.assertIsNone(m.candidate_lot_cost({"price": None}))
        self.assertIsNone(m.candidate_lot_cost({"price": True}))
        self.assertIsNone(m.candidate_lot_cost({"price": float("nan")}))

    def test_candidate_lot_cost_invalid_lot(self):
        self.assertIsNone(m.candidate_lot_cost({"price": 10.0}, lot=0))
        self.assertIsNone(m.candidate_lot_cost({"price": 10.0}, lot=-100))


# ── 可执行性汇总 ───────────────────────────────────────────────────────────

class AuditProductionSummarizeTest(unittest.TestCase):
    def test_empty_docs(self):
        got = m.summarize_screening([], budget=1000.0)
        self.assertEqual(got["days"], 0)
        self.assertEqual(got["with_regime"], 0)
        self.assertEqual(got["regime_counts"],
                         {"进攻": 0, "中性": 0, "防御": 0, "未知": 0})
        self.assertEqual(got["affordable_days"], 0)
        self.assertEqual(got["zero_affordable_days"], 0)
        self.assertEqual(got["passing_days"], 0)
        self.assertEqual(got["executable_now"], 0)
        self.assertEqual(got["executable_affordability_only"], 0)
        self.assertEqual(got["executable_defense_etf"], 0)
        self.assertIsNone(got["last_date"])
        self.assertEqual(got["per_day"], [])

    def test_doc_without_regime_counts_but_never_executable(self):
        # 没有 summary.regime：计入 days / 买得起 / 过线，但 executable 一律 0。
        got = m.summarize_screening(
            [_doc("2026-11-16", _MISSING, [_cand(price=10.0, tech=0.90)])],
            budget=1000.0)
        self.assertEqual(got["days"], 1)
        self.assertEqual(got["with_regime"], 0)
        self.assertEqual(got["regime_counts"]["未知"], 1)
        self.assertEqual(got["affordable_days"], 1)
        self.assertEqual(got["passing_days"], 1)
        self.assertEqual(got["executable_now"], 0)
        self.assertEqual(got["executable_affordability_only"], 0)
        self.assertEqual(got["executable_defense_etf"], 0)
        self.assertIsNone(got["per_day"][0]["regime"])

    def test_executable_now_requires_non_defense(self):
        docs = [_doc("2026-11-16", "中性", [_cand(price=10.0, tech=0.80)])]
        got = m.summarize_screening(docs, budget=1000.0)
        self.assertEqual(got["executable_now"], 1)
        self.assertEqual(got["executable_affordability_only"], 1)
        self.assertEqual(got["executable_defense_etf"], 1)

    def test_affordability_only_still_counts_in_defense(self):
        # 防御 + 个股：现状 0，只看钱 1，防御放宽 0（放宽只给宽基/策略 ETF）。
        got = m.summarize_screening(
            [_doc("2026-11-16", "防御", [_cand(price=10.0, tech=0.90)])],
            budget=1000.0)
        self.assertEqual(got["executable_now"], 0)
        self.assertEqual(got["executable_affordability_only"], 1)
        self.assertEqual(got["executable_defense_etf"], 0)
        self.assertEqual(got["per_day"][0]["broad"], 0)

    def test_defense_broad_uses_looser_defense_line(self):
        # tech=0.50 不到买入线 0.60，但 >= 防御放宽线 0.45，且是宽基 ETF。
        got = m.summarize_screening(
            [_doc("2026-11-16", "防御",
                  [_cand(price=10.0, tech=0.50, itype="etf_broad")])],
            budget=1000.0)
        self.assertEqual(got["passing_days"], 0)          # 没过买入线
        self.assertEqual(got["affordable_days"], 1)
        self.assertEqual(got["executable_now"], 0)
        self.assertEqual(got["executable_affordability_only"], 0)
        self.assertEqual(got["executable_defense_etf"], 1)
        self.assertEqual(got["per_day"][0]["broad"], 1)

    def test_defense_strategy_etf_also_allowed(self):
        got = m.summarize_screening(
            [_doc("2026-11-16", "防御",
                  [_cand(price=10.0, tech=0.50, itype="etf_strategy")])],
            budget=1000.0)
        self.assertEqual(got["executable_defense_etf"], 1)

    def test_defense_broad_below_defense_line_not_counted(self):
        got = m.summarize_screening(
            [_doc("2026-11-16", "防御",
                  [_cand(price=10.0, tech=0.40, itype="etf_broad")])],
            budget=1000.0)
        self.assertEqual(got["executable_defense_etf"], 0)

    def test_defense_broad_unaffordable_not_counted(self):
        got = m.summarize_screening(
            [_doc("2026-11-16", "防御",
                  [_cand(price=100.0, tech=0.50, itype="etf_broad")])],
            budget=1000.0)
        self.assertEqual(got["affordable_days"], 0)
        self.assertEqual(got["zero_affordable_days"], 1)
        self.assertEqual(got["executable_defense_etf"], 0)

    def test_non_defense_broad_still_needs_buy_line(self):
        # 中性档不放宽：宽基也要过 0.60 的买入线。
        got = m.summarize_screening(
            [_doc("2026-11-16", "中性",
                  [_cand(price=10.0, tech=0.50, itype="etf_broad")])],
            budget=1000.0)
        self.assertEqual(got["executable_now"], 0)
        self.assertEqual(got["executable_affordability_only"], 0)
        self.assertEqual(got["executable_defense_etf"], 0)

    def test_regime_counts_buckets_and_unknown(self):
        docs = [
            _doc("2026-11-10", "进攻"),
            _doc("2026-11-11", "中性"),
            _doc("2026-11-12", "防御"),
            _doc("2026-11-13", "震荡"),           # 非三档 → 未知
            _doc("2026-11-14", _MISSING),         # 缺失 → 未知
        ]
        got = m.summarize_screening(docs, budget=1000.0)
        self.assertEqual(got["days"], 5)
        self.assertEqual(got["with_regime"], 4)
        self.assertEqual(got["regime_counts"],
                         {"进攻": 1, "中性": 1, "防御": 1, "未知": 2})

    def test_zero_candidate_doc_is_still_a_day(self):
        # 「0 候选」是最严重的不可执行，不能从报表里消失。
        got = m.summarize_screening(
            [{"date": "2026-11-16", "summary": {"regime": "进攻"},
              "candidates": []}], budget=1000.0)
        self.assertEqual(got["days"], 1)
        self.assertEqual(got["zero_affordable_days"], 1)
        self.assertEqual(got["per_day"][0]["n"], 0)
        self.assertEqual(got["per_day"][0]["affordable"], 0)

    def test_per_day_counts_sorted_and_last_date(self):
        docs = [
            _doc("2026-11-16", "进攻", [
                _cand(price=10.0, tech=0.80, code="600000"),   # 买得起 + 过线
                _cand(price=100.0, tech=0.90, code="600001"),  # 过线但买不起
                _cand(price=5.0, tech=0.30, itype="etf_broad"),  # 宽基但不过线
            ]),
            _doc("2026-11-14", "防御", [_cand(price=20.0, tech=0.70)]),
        ]
        got = m.summarize_screening(docs, budget=1000.0)
        self.assertEqual([row["date"] for row in got["per_day"]],
                         ["2026-11-14", "2026-11-16"])
        self.assertEqual(got["last_date"], "2026-11-16")
        row = got["per_day"][1]
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["affordable"], 2)
        self.assertEqual(row["passing"], 2)
        self.assertEqual(row["broad"], 1)
        self.assertEqual(row["executable_now"], 1)
        self.assertEqual(row["executable_affordability_only"], 1)
        self.assertEqual(row["executable_defense_etf"], 1)

    def test_per_day_flags_sum_to_totals(self):
        docs = [
            _doc("2026-11-14", "防御", [_cand(price=10.0, tech=0.70)]),
            _doc("2026-11-15", "防御",
                 [_cand(price=10.0, tech=0.50, itype="etf_broad")]),
            _doc("2026-11-16", "进攻", [_cand(price=10.0, tech=0.80)]),
        ]
        got = m.summarize_screening(docs, budget=1000.0)
        for key in ("executable_now", "executable_affordability_only",
                    "executable_defense_etf"):
            self.assertEqual(sum(row[key] for row in got["per_day"]), got[key])

    def test_budget_boundary_is_inclusive(self):
        docs = [_doc("2026-11-16", "进攻", [_cand(price=12.34, tech=0.80)])]
        self.assertEqual(
            m.summarize_screening(docs, budget=1234.0)["affordable_days"], 1)
        self.assertEqual(
            m.summarize_screening(docs, budget=1233.99)["affordable_days"], 0)

    def test_bool_and_string_scores_are_not_scores(self):
        docs = [_doc("2026-11-16", "进攻", [
            _cand(price=10.0, tech=True),
            _cand(price=10.0, tech="0.90"),
        ])]
        got = m.summarize_screening(docs, budget=1000.0)
        self.assertEqual(got["passing_days"], 0)
        self.assertEqual(got["executable_now"], 0)


# ── build_report ───────────────────────────────────────────────────────────

class AuditProductionReportTest(unittest.TestCase):
    def test_all_green_has_no_warnings(self):
        report = m.build_report(**_green_kwargs())
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["bars"]["fresh_days"], 0)
        self.assertFalse(report["bars"]["stale"])
        self.assertEqual(report["bars"]["codes"], 2)
        self.assertEqual(report["screening"]["executable_now"], 1)
        self.assertEqual(report["account"]["holdings"], 1)
        self.assertEqual(report["budget"], 2000.0)

    def test_stale_bars_warning(self):
        kwargs = _green_kwargs()
        kwargs["bars_newest"] = (date.today() - timedelta(days=4)).isoformat()
        report = m.build_report(**kwargs)
        self.assertTrue(report["bars"]["stale"])
        self.assertEqual(report["bars"]["fresh_days"], 4)
        self.assertIn("日线过期 4 天", report["warnings"])

    def test_stale_days_threshold_is_configurable(self):
        kwargs = _green_kwargs()
        kwargs["bars_newest"] = (date.today() - timedelta(days=4)).isoformat()
        report = m.build_report(**kwargs, stale_days=5)
        self.assertNotIn("日线过期 4 天", report["warnings"])

    def test_missing_bars_date_warns(self):
        kwargs = _green_kwargs()
        kwargs["bars_newest"] = None
        report = m.build_report(**kwargs)
        self.assertTrue(report["bars"]["stale"])
        self.assertIsNone(report["bars"]["fresh_days"])
        self.assertIn("日线日期缺失，无法判断新鲜度", report["warnings"])

    def test_no_executable_warning_uses_screening_days(self):
        kwargs = _green_kwargs()
        kwargs["screening_docs"] = [
            _doc("2026-11-15", "防御", [_cand(price=10.0, tech=0.90)]),
            _doc("2026-11-16", "防御", [_cand(price=10.0, tech=0.90)]),
        ]
        report = m.build_report(**kwargs)
        self.assertEqual(report["screening"]["executable_now"], 0)
        self.assertIn("最近 2 天没有可执行买点", report["warnings"])

    def test_empty_account_warning(self):
        kwargs = _green_kwargs()
        kwargs["holdings"] = []
        report = m.build_report(**kwargs)
        self.assertEqual(report["account"]["holdings"], 0)
        self.assertIn("空仓", report["warnings"])

    def test_no_empty_account_warning_when_cash_is_zero(self):
        kwargs = _green_kwargs()
        kwargs["holdings"] = []
        kwargs["account"] = {"total_investment": 0.0, "available_cash": 0.0,
                             "total_current_value": 0.0}
        report = m.build_report(**kwargs)
        self.assertNotIn("空仓", report["warnings"])

    def test_unaffordable_budget_adds_no_budget_warning(self):
        # 预算买不起最便宜的候选属于数据问题，只体现在 per_day，不另发 warning。
        kwargs = _green_kwargs()
        kwargs["budget"] = 50.0
        kwargs["screening_docs"] = [
            _doc("2026-11-16", "进攻", [_cand(price=100.0, tech=0.90)])]
        report = m.build_report(**kwargs)
        self.assertEqual(report["screening"]["zero_affordable_days"], 1)
        self.assertEqual(report["screening"]["per_day"][0]["affordable"], 0)
        self.assertFalse(any("预算" in text for text in report["warnings"]))

    def test_account_block_and_market_value_fallback(self):
        kwargs = _green_kwargs()
        kwargs["account"] = {"total_investment": 8000.0, "available_cash": 1200.0}
        kwargs["holdings"] = [
            {"code": "600000", "count": 100, "current_price": 10.0},
            {"code": "000001", "current_amount": 300.0},
        ]
        report = m.build_report(**kwargs)
        self.assertEqual(report["account"]["total_investment"], 8000.0)
        self.assertEqual(report["account"]["available_cash"], 1200.0)
        # 100*10 + 300 = 1300
        self.assertEqual(report["account"]["total_current_value"], 1300.0)
        self.assertEqual(report["account"]["holdings"], 2)

    def test_regime_block_keeps_none_values(self):
        kwargs = _green_kwargs()
        kwargs["regime"] = {"regime": "防御", "allow_buy": False}
        report = m.build_report(**kwargs)
        self.assertEqual(report["regime"]["regime"], "防御")
        self.assertFalse(report["regime"]["allow_buy"])
        self.assertIsNone(report["regime"]["close"])
        self.assertIsNone(report["regime"]["ma20"])
        self.assertIsNone(report["regime"]["ma60"])
        self.assertIsNone(report["regime"]["drawdown_pct"])

    def test_bars_codes_accepts_sequence_or_count(self):
        kwargs = _green_kwargs()
        kwargs["bars_codes"] = ["a", "b", "c"]
        self.assertEqual(m.build_report(**kwargs)["bars"]["codes"], 3)
        kwargs["bars_codes"] = 777
        self.assertEqual(m.build_report(**kwargs)["bars"]["codes"], 777)


# ── format_report ──────────────────────────────────────────────────────────

class AuditProductionFormatTest(unittest.TestCase):
    def test_lines_fit_and_key_numbers_present(self):
        report = m.build_report(**_green_kwargs())
        text = m.format_report(report)
        lines = text.splitlines()
        self.assertTrue(lines)
        self.assertLessEqual(max(len(line) for line in lines), 100)
        self.assertIn("生产体检报告", text)
        self.assertIn("2000.00", text)          # 单笔预算
        self.assertIn("5000.00", text)          # 可用现金
        self.assertIn("每日明细", text)

    def test_header_and_divider_are_ascii(self):
        text = m.format_report(m.build_report(**_green_kwargs()))
        self.assertTrue(any(set(line) == {"="} for line in text.splitlines()))
        self.assertTrue(any(set(line) == {"-"} for line in text.splitlines()))

    def test_empty_warnings_render_as_none(self):
        text = m.format_report(m.build_report(**_green_kwargs()))
        self.assertIn("告警      无", text)

    def test_long_warning_is_clipped_to_width(self):
        report = {
            "bars": {},
            "screening": {"days": 0, "per_day": []},
            "account": {},
            "regime": {},
            "budget": 0.0,
            "warnings": ["很长" * 200],
        }
        lines = m.format_report(report).splitlines()
        self.assertLessEqual(max(len(line) for line in lines), 100)

    def test_empty_report_does_not_crash(self):
        text = m.format_report({})
        self.assertIsInstance(text, str)
        self.assertLessEqual(max(len(line) for line in text.splitlines()), 100)


# ── CLI ────────────────────────────────────────────────────────────────────

class AuditProductionCliTest(unittest.TestCase):
    def test_rc_zero_when_all_green(self):
        today = date.today()
        with _stubbed(
                docs=[_doc(today.isoformat(), "进攻",
                           [_cand(price=10.0, tech=0.80)])],
                newest=today.isoformat(), codes=2,
                holdings=[{"code": "600000", "current_amount": 5000.0}],
                regime={"regime": "进攻", "allow_buy": True}):
            rc, out, err = _run_main(["--days", "30"])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("生产体检报告", out)

    def test_rc_one_when_there_is_a_warning(self):
        today = date.today()
        with _stubbed(
                docs=[],
                newest=(today - timedelta(days=10)).isoformat(), codes=500,
                holdings=[{"code": "600000", "current_amount": 1.0}],
                regime={"regime": "防御", "allow_buy": False}):
            rc, out, _ = _run_main([])
        self.assertEqual(rc, 1)
        self.assertIn("日线过期 10 天", out)
        self.assertIn("最近 0 天没有可执行买点", out)

    def test_rc_two_when_loader_raises(self):
        with _stubbed(fail="load_bars_state"):
            rc, out, err = _run_main([])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("审计失败: boom", err)

    def test_rc_two_on_negative_days(self):
        with _stubbed():
            rc, out, err = _run_main(["--days", "-1"])
        self.assertEqual(rc, 2)
        self.assertIn("--days", err)
        self.assertIn("error", err)

    def test_rc_two_on_negative_cash(self):
        with _stubbed():
            rc, _out, err = _run_main(["--cash", "-1"])
        self.assertEqual(rc, 2)
        self.assertIn("--cash", err)

    def test_rc_two_on_bad_position_pct(self):
        for value in ("0", "-0.2", "1.5", "nan"):
            with self.subTest(value=value), _stubbed():
                rc, _out, err = _run_main(["--max-position-pct", value])
            self.assertEqual(rc, 2)
            self.assertIn("--max-position-pct", err)

    def test_rc_two_on_bad_buy_line(self):
        for value in ("0", "1.01", "-1"):
            with self.subTest(value=value), _stubbed():
                rc, _out, err = _run_main(["--buy-line", value])
            self.assertEqual(rc, 2)
            self.assertIn("--buy-line", err)

    def test_json_output_is_parseable(self):
        today = date.today()
        with _stubbed(
                docs=[_doc(today.isoformat(), "防御",
                           [_cand(price=10.0, tech=0.90)])],
                newest=today.isoformat(), codes=777,
                holdings=[{"code": "600000", "current_amount": 1.0}],
                regime={"regime": "防御", "allow_buy": False}):
            rc, out, _ = _run_main(["--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertEqual(set(payload) >= {"bars", "screening", "account",
                                          "regime", "warnings"}, True)
        self.assertEqual(payload["bars"]["codes"], 777)
        self.assertIn("防御", out)              # ensure_ascii=False

    def test_cash_override_sets_budget(self):
        today = date.today()
        with _stubbed(
                docs=[_doc(today.isoformat(), "进攻",
                           [_cand(price=10.0, tech=0.90)])],
                newest=today.isoformat(), codes=1,
                holdings=[{"code": "600000", "current_amount": 1.0}],
                regime={"regime": "进攻"}):
            rc, out, _ = _run_main(["--cash", "5893.06", "--max-position-pct",
                                    "0.2", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["budget"], 1178.61)

    def test_budget_falls_back_to_account_equity(self):
        today = date.today()
        with _stubbed(
                docs=[_doc(today.isoformat(), "进攻",
                           [_cand(price=1.0, tech=0.90)])],
                newest=today.isoformat(), codes=1,
                account={"total_investment": 9999.0, "available_cash": 1000.0,
                         "total_current_value": 0.0},
                holdings=[{"code": "600000", "current_amount": 0.0}],
                regime={"regime": "进攻"}):
            rc, out, _ = _run_main(["--json"])
        self.assertEqual(rc, 0)
        # 总资产 = 现金 1000 + 市值 0 = 1000；20% = 200。
        self.assertEqual(json.loads(out)["budget"], 200.0)

    def test_json_warning_still_returns_one(self):
        today = date.today()
        with _stubbed(docs=[], newest=today.isoformat(), codes=0,
                      holdings=[{"code": "600000", "current_amount": 1.0}],
                      regime={"regime": "进攻"}):
            rc, out, _ = _run_main(["--json"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["screening"]["days"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
