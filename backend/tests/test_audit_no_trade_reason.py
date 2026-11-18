"""``audit_production.no_trade_reason``（为什么没买）的单测。

这个函数只干一件事：把「今天为什么一笔都没成交」压成一句话，给空仓日报用。
它读的是 ``build_report`` 的 ``screening`` 块，所以两条契约不能破：

1. **文案逐字固定** —— 日报正文直接拼它，改一个字就是改用户看到的话；
2. **绝不抛异常** —— 它是补充说明，脏数据（字符串计数、缺键、``per_day`` 为空）
   只能让它退回兜底文案，不能把整张日报带下水。

全部纯函数 / 假数据，一条也不连库。
"""

import unittest

from backend.scripts import audit_production as m

_MISSING = object()

#: ``build_report`` 现有的键，**顺序敏感**。新键只准追加在这些之后。
_OLD_REPORT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings"]


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _row(**overrides):
    """``per_day`` 的一行：字段名与 ``summarize_screening`` 的现行输出一致。

    注意现行输出里「候选数」叫 ``n``、「今天买得动」叫 ``executable_now``
    （契约里写的 ``candidates`` / ``executable`` 是同一件事的别名，函数两种都认）。
    """
    row = {
        "date": "2026-11-16",
        "regime": "防御",
        "n": 15,
        "affordable": 0,
        "passing": 0,
        "broad": 0,
        "executable_now": 0,
        "executable_affordability_only": 0,
        "executable_defense_etf": 0,
    }
    row.update(overrides)
    return row


def _screening(*, executable_now=0, per_day=(), **overrides):
    """``summarize_screening`` 形状的筛选汇总（只填判定用得到的键）。"""
    data = {
        "days": 1,
        "with_regime": 1,
        "regime_counts": {"进攻": 0, "中性": 0, "防御": 1, "未知": 0},
        "affordable_days": 0,
        "zero_affordable_days": 1,
        "passing_days": 0,
        "executable_now": executable_now,
        "executable_affordability_only": 0,
        "executable_defense_etf": 0,
        "last_date": "2026-11-16",
        "per_day": list(per_day),
    }
    data.update(overrides)
    return data


def _cand(price=10.0, tech=0.70, itype="stock", code="600000"):
    """一只候选：字段名与 screener 落库的 candidates 行一致（抄自既有测试）。"""
    return {
        "code": code,
        "name": f"测试{code}",
        "price": price,
        "qbot_strategy_score": tech,
        "instrument_type": itype,
    }


def _doc(day, regime=_MISSING, candidates=None):
    """一条 screening_results 假文档（抄自既有测试）。"""
    doc = {
        "date": day,
        "candidates": [_cand()] if candidates is None else candidates,
        "summary": {},
    }
    if regime is not _MISSING:
        doc["summary"]["regime"] = regime
    return doc


def _green_kwargs():
    """一份全绿的 build_report 入参（抄自既有测试）。"""
    return dict(
        screening_docs=[_doc("2026-11-16", "进攻",
                             [_cand(price=10.0, tech=0.80)])],
        bars_newest="2026-11-16",
        bars_codes=["600000", "000001"],
        account={"total_investment": 10000.0, "available_cash": 5000.0,
                 "total_current_value": 5000.0},
        holdings=[{"code": "600000", "current_amount": 5000.0}],
        regime={"regime": "进攻", "allow_buy": True, "close": 4000.0,
                "ma20": 3900.0, "ma60": 3800.0, "drawdown_pct": 2.5},
        today="2026-11-16",
        budget=2000.0,
    )


# ── 逐条文案 ───────────────────────────────────────────────────────────────

class AuditNoTradeReasonTest(unittest.TestCase):
    def test_real_shape_defense_with_15_candidates(self):
        # 生产实况：防御档 + 15 只候选 + 一只都买不起（1178.61 元预算 vs
        # 一手成本 >= 1179 元）。文案必须逐字就是这一句。
        report = {"screening": _screening(per_day=[_row(n=15, affordable=0)])}
        self.assertEqual(
            m.no_trade_reason(report),
            "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")
        self.assertEqual(m.NO_TRADE_FALLBACK,
                         "为什么没买：今天没有可买标的（原因未细分）")

    def test_defense_text_uses_affordable_count(self):
        report = {"screening": _screening(per_day=[_row(n=15, affordable=3)])}
        self.assertEqual(
            m.no_trade_reason(report),
            "为什么没买：防御档拦截 15 只候选（其中买得起 3 只）")

    def test_executable_now_positive_returns_empty(self):
        # 今天其实买得动：不需要解释，空串（日报那边据此不加这一行）。
        report = {"screening": _screening(
            executable_now=1, per_day=[_row(n=15, affordable=15)])}
        self.assertEqual(m.no_trade_reason(report), "")

    def test_no_candidate_passes_buy_line(self):
        report = {"screening": _screening(per_day=[_row(
            regime="中性", n=5, passing=0, affordable=3)])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：没有候选过 0.60 线（最高分不足）")

    def test_passing_but_unaffordable(self):
        report = {"screening": _screening(per_day=[_row(
            regime="中性", n=4, passing=2, affordable=0)])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：2 只过线但一手买不起（单价高于预算）")

    def test_passing_and_affordable_but_not_executed(self):
        report = {"screening": _screening(per_day=[_row(
            regime="中性", n=4, passing=2, affordable=1, executable_now=0)])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：2 只过线、1 只买得起，但未成交")

    def test_empty_per_day_falls_back(self):
        self.assertEqual(m.no_trade_reason({"screening": _screening()}),
                         m.NO_TRADE_FALLBACK)
        self.assertEqual(m.NO_TRADE_FALLBACK,
                         "为什么没买：今天没有可买标的（原因未细分）")

    def test_last_day_by_date_not_list_tail(self):
        # 「最近一天」按 date 最大，不按数组尾部：乱序入参也要读对。
        per_day = [
            _row(date="2026-11-16", n=15),
            _row(date="2026-11-10", regime="中性", n=2, passing=0),
        ]
        self.assertEqual(
            m.no_trade_reason({"screening": _screening(per_day=per_day)}),
            "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")

    def test_rows_without_date_still_usable(self):
        # 一行日期都读不出来时退回「入参最后一行」，不猜日期也不崩。
        per_day = [{"regime": "防御", "n": 9, "affordable": 2}]
        self.assertEqual(
            m.no_trade_reason({"screening": _screening(per_day=per_day)}),
            "为什么没买：防御档拦截 9 只候选（其中买得起 2 只）")

    def test_contract_aliases_candidates_and_executable(self):
        # 契约名（candidates / executable）与现行名（n / executable_now）
        # 都要认：日报那边接的是后者，别的地方可能按前者写。
        report = {"screening": _screening(per_day=[
            {"date": "2026-11-16", "regime": "防御", "candidates": 15,
             "affordable": 0, "passing": 0, "executable": 0}])}
        self.assertEqual(
            m.no_trade_reason(report),
            "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")
        report = {"screening": _screening(per_day=[
            {"date": "2026-11-16", "regime": "中性", "candidates": 4,
             "affordable": 1, "passing": 2, "executable": 0}])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：2 只过线、1 只买得起，但未成交")


# ── 脏数据：只要求不抛，且不把脏值洗成正常读数 ─────────────────────────────

class AuditNoTradeReasonDirtyDataTest(unittest.TestCase):
    def test_string_and_none_counts_do_not_raise(self):
        for value in ("15", "", "abc", None, True, float("nan")):
            with self.subTest(value=value):
                report = {"screening": _screening(
                    per_day=[_row(n=value, affordable=0, passing=0)])}
                self.assertIsInstance(m.no_trade_reason(report), str)

    def test_string_count_is_not_laundered_into_number(self):
        # 字符串计数按 0 计（与 _num/_as_int 的口径一致：坏数据不当读数），
        # 于是不进「防御档拦截」分支，落到下一档。
        report = {"screening": _screening(per_day=[
            {"date": "2026-11-16", "regime": "防御", "n": "15",
             "affordable": "0", "passing": "0", "executable_now": "0"}])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：没有候选过 0.60 线（最高分不足）")

    def test_row_missing_every_optional_key(self):
        report = {"screening": _screening(per_day=[{}])}
        self.assertEqual(m.no_trade_reason(report),
                         "为什么没买：没有候选过 0.60 线（最高分不足）")

    def test_screening_missing_keys(self):
        for report in ({}, {"screening": None}, {"screening": {}},
                       {"screening": {"per_day": None}},
                       {"screening": {"per_day": "不是列表"}}):
            with self.subTest(report=report):
                self.assertEqual(m.no_trade_reason(report),
                                 m.NO_TRADE_FALLBACK)

    def test_non_mapping_report(self):
        for report in (None, [], "报告", 42):
            with self.subTest(report=report):
                self.assertEqual(m.no_trade_reason(report),
                                 m.NO_TRADE_FALLBACK)

    def test_executable_dirty_value_still_branchless(self):
        # 顶层 executable_now 是脏值时按 0 处理 —— 不能因为读不懂就当成「买得动」。
        report = {"screening": _screening(
            executable_now="1", per_day=[_row(n=15, affordable=0)])}
        self.assertEqual(
            m.no_trade_reason(report),
            "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")


# ── build_report 集成：新键只能追加在末尾 ──────────────────────────────────

class AuditNoTradeReasonBuildReportTest(unittest.TestCase):
    def test_old_keys_keep_order_and_new_key_is_appended(self):
        report = m.build_report(**_green_kwargs())
        keys = list(report)
        self.assertEqual(keys[:len(_OLD_REPORT_KEYS)], _OLD_REPORT_KEYS)
        # 追加账本：每加一个键就在这里记一笔（顺序即契约）。`resume` 是第 5 轮
        # 加的「离买入还差」视图，排在 `no_trade_reason` 之后。
        self.assertEqual(keys[len(_OLD_REPORT_KEYS):], ["no_trade_reason", "resume"])
        self.assertIsInstance(report["no_trade_reason"], str)

    def test_green_report_needs_no_explanation(self):
        report = m.build_report(**_green_kwargs())
        self.assertEqual(report["screening"]["executable_now"], 1)
        self.assertEqual(report["no_trade_reason"], "")

    def test_defense_window_from_summarize_screening(self):
        # 防御 + 15 只候选 + 一手都买不起：集成路径也要得出同一句话。
        kwargs = _green_kwargs()
        kwargs["screening_docs"] = [_doc("2026-11-16", "防御", [
            _cand(price=100.0, tech=0.90, code=f"6000{index:02d}")
            for index in range(15)])]
        report = m.build_report(**kwargs)
        row = report["screening"]["per_day"][0]
        self.assertEqual((row["regime"], row["n"], row["affordable"]),
                         ("防御", 15, 0))
        self.assertEqual(
            report["no_trade_reason"],
            "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")

    def test_neutral_window_without_passing_candidates(self):
        kwargs = _green_kwargs()
        kwargs["screening_docs"] = [_doc("2026-11-16", "中性", [
            _cand(price=10.0, tech=0.30, code="600000")])]
        report = m.build_report(**kwargs)
        self.assertEqual(report["no_trade_reason"],
                         "为什么没买：没有候选过 0.60 线（最高分不足）")

    def test_format_report_renders_the_reason_once(self):
        # 第 29 轮起体检表也渲染这一行（位置：单笔预算之后、分隔线之前），
        # 但只渲染一次、且不带重复的「为什么没买：」前缀。
        kwargs = _green_kwargs()
        kwargs["screening_docs"] = [_doc("2026-11-16", "防御", [
            _cand(price=100.0, tech=0.90)])]
        report = m.build_report(**kwargs)
        text = m.format_report(report)
        lines = [ln for ln in text.splitlines() if ln.startswith("为什么没买")]
        self.assertEqual(len(lines), 1, lines)
        self.assertNotIn("为什么没买：", lines[0])
        self.assertIn("生产体检报告", text)

    def test_format_report_stays_silent_when_there_is_a_trade(self):
        # 有可执行买点时 reason 是空串 → 整张表不许多一行（旧契约仍然成立）。
        kwargs = _green_kwargs()
        kwargs["screening_docs"] = [_doc("2026-11-16", "进攻", [
            _cand(price=3.00, tech=0.90)])]
        report = m.build_report(**kwargs)
        self.assertEqual(report.get("no_trade_reason"), "")
        self.assertNotIn("为什么没买", m.format_report(report))


if __name__ == "__main__":
    unittest.main(verbosity=2)
