"""``format_report`` 的「为什么没买」一行（第 29 轮）。

``build_report`` 从第 26 轮起就会返回 ``no_trade_reason``，但文本报表一直没渲染它，
于是「今天为什么没买」只有日报看得到、体检报告看不到。这一行只做展示，三条契约
都不能破：

1. 非空才出现，且**紧跟**「单笔预算」之后、「告警」之前；
2. 空串 / 纯空白 / None / 缺键 / 非字符串时，整份输出与改动前**逐字节相同**
   （不多空行、不多行 —— 直接跟「不带该键的 report」的渲染结果比整串）；
3. 行宽仍 <=100：超长就截断并以 ``…`` 收尾。

``format_report`` 是纯函数，这里全部喂手写 dict，一条也不连库。
"""

import unittest

from backend.scripts import audit_production as m

_BUDGET = "单笔预算"
_WARN = "告警"
_REASON = "为什么没买"


def _report(**overrides):
    """各节齐全、形状与 ``build_report`` 输出一致的最小 report（默认没有新键）。"""
    report = {
        "bars": {"newest": "2026-11-16", "fresh_days": 1, "codes": 5000,
                 "stale": False},
        "screening": {
            "days": 30,
            "with_regime": 20,
            "regime_counts": {"进攻": 5, "中性": 10, "防御": 5, "未知": 0},
            "executable_now": 0,
            "executable_affordability_only": 3,
            "executable_defense_etf": 1,
            "last_date": "2026-11-16",
            "per_day": [{
                "date": "2026-11-16", "regime": "防御", "n": 15,
                "affordable": 0, "passing": 0, "broad": 0,
                "executable_now": 0,
                "executable_affordability_only": 0,
                "executable_defense_etf": 0,
            }],
        },
        "account": {"total_investment": 20000.0, "available_cash": 5000.0,
                    "total_current_value": 12000.0, "holdings": 2},
        "regime": {"regime": "防御", "allow_buy": False, "close": 3100.5,
                   "ma20": 3200.0, "ma60": 3300.0, "drawdown_pct": -6.1},
        "budget": 1116.47,
        "warnings": ["净值序列过短"],
    }
    report.update(overrides)
    return report


def _lines(report):
    return m.format_report(report).splitlines()


def _baseline():
    """不带 ``no_trade_reason`` 键的 report —— 「逐字节不变」一律跟它比整串。"""
    return m.format_report(_report())


def _index(lines, label):
    """第一条以 ``label`` 开头的行号（相对定位，不用 lines[-1] / lines[-2]）。"""
    for index, line in enumerate(lines):
        if line.startswith(label):
            return index
    raise AssertionError(f"没找到以「{label}」开头的行：{lines!r}")


def _reason_line(report):
    lines = _lines(report)
    hits = [line for line in lines if line.startswith(_REASON)]
    if len(hits) != 1:
        raise AssertionError(f"「{_REASON}」行应当恰好 1 行，实际 {len(hits)} 行：{lines!r}")
    return hits[0]


# ── 出现 / 位置 / 文案 ─────────────────────────────────────────────────────

class AuditNoTradeLineRenderTest(unittest.TestCase):
    def test_reason_line_appears_when_non_empty(self):
        line = _reason_line(_report(
            no_trade_reason="为什么没买：防御档拦截 15 只候选（其中买得起 0 只）"))
        self.assertEqual(line, "为什么没买  防御档拦截 15 只候选（其中买得起 0 只）")

    def test_line_sits_right_after_budget_and_before_warnings(self):
        lines = _lines(_report(no_trade_reason="防御档拦截 15 只候选"))
        budget = _index(lines, _BUDGET)
        reason = _index(lines, _REASON)
        warn = _index(lines, _WARN)
        self.assertEqual(reason, budget + 1)
        self.assertGreater(warn, reason)
        # 单笔预算与告警之间除这一行外只剩分隔线（相对比较，不依赖末尾下标）。
        self.assertTrue(all(set(line) == {"-"} for line in lines[reason + 1:warn]))

    def test_prefix_from_producer_is_not_duplicated(self):
        # no_trade_reason() 的返回值自带「为什么没买：」前缀，报表不该再拼一遍。
        reason = m.no_trade_reason({"screening": {
            "executable_now": 0,
            "per_day": [{"regime": "防御", "n": 15, "affordable": 0,
                         "passing": 0, "executable_now": 0}],
        }})
        self.assertTrue(reason.startswith("为什么没买："))
        text = m.format_report(_report(no_trade_reason=reason))
        self.assertEqual(text.count(_REASON), 1)
        self.assertNotIn("为什么没买：", text)
        self.assertIn("为什么没买  防御档拦截 15 只候选（其中买得起 0 只）", text)

    def test_ascii_reason_is_rendered_verbatim(self):
        lines = _lines(_report(no_trade_reason="no candidate passed the 0.60 line"))
        self.assertIn("为什么没买  no candidate passed the 0.60 line", lines)

    def test_reason_is_stripped(self):
        self.assertEqual(_reason_line(_report(no_trade_reason="  防御档拦截 15 只候选  ")),
                         "为什么没买  防御档拦截 15 只候选")


# ── 不需要渲染时：整份输出逐字节不变 ────────────────────────────────────────

class AuditNoTradeLineAbsentTest(unittest.TestCase):
    def test_missing_key_matches_baseline(self):
        self.assertEqual(m.format_report(_report()), _baseline())

    def test_empty_string_matches_baseline(self):
        text = m.format_report(_report(no_trade_reason=""))
        self.assertEqual(text, _baseline())
        self.assertNotIn(_REASON, text)

    def test_whitespace_only_matches_baseline(self):
        self.assertEqual(m.format_report(_report(no_trade_reason=" \n\t ")),
                         _baseline())

    def test_none_matches_baseline(self):
        self.assertEqual(m.format_report(_report(no_trade_reason=None)),
                         _baseline())

    def test_non_string_matches_baseline(self):
        for value in (0, 123, True, ["为什么没买：x"], {"reason": "x"}):
            with self.subTest(value=value):
                self.assertEqual(m.format_report(_report(no_trade_reason=value)),
                                 _baseline())

    def test_absent_case_keeps_line_count_and_has_no_blank_line(self):
        lines = _lines(_report(no_trade_reason=""))
        self.assertEqual(lines, _baseline().splitlines())
        self.assertNotIn("", lines)


# ── 行宽 <=100：超长截断成「…」─────────────────────────────────────────────

class AuditNoTradeLineWidthTest(unittest.TestCase):
    def test_overlong_cjk_reason_is_clipped(self):
        line = _reason_line(_report(no_trade_reason="很长的原因" * 40))
        self.assertEqual(len(line), 100)
        self.assertLessEqual(len(line), 100)
        self.assertTrue(line.endswith("…"))

    def test_overlong_ascii_reason_is_clipped(self):
        line = _reason_line(_report(no_trade_reason="x" * 300))
        self.assertEqual(len(line), 100)
        self.assertTrue(line.endswith("…"))
        self.assertTrue(line.startswith("为什么没买  xxx"))

    def test_all_lines_fit_when_reason_present(self):
        lines = _lines(_report(no_trade_reason="很长的原因" * 40))
        self.assertLessEqual(max(len(line) for line in lines), 100)

    def test_short_reason_is_not_clipped(self):
        line = _reason_line(_report(no_trade_reason="没有候选过 0.60 线（最高分不足）"))
        self.assertFalse(line.endswith("…"))


# ── 其它节不受影响 ─────────────────────────────────────────────────────────

class AuditNoTradeLineIsolationTest(unittest.TestCase):
    def test_other_sections_are_unchanged(self):
        before = _baseline().splitlines()
        after = _lines(_report(no_trade_reason="防御档拦截 15 只候选"))
        for label in ("日线", "筛选", "账户", "大盘", _WARN):
            with self.subTest(label=label):
                self.assertEqual(after[_index(after, label)],
                                 before[_index(before, label)])

    def test_daily_detail_row_is_unchanged(self):
        before = _baseline().splitlines()
        after = _lines(_report(no_trade_reason="防御档拦截 15 只候选"))
        row_before = next(line for line in before if line.startswith("2026-11-16"))
        row_after = next(line for line in after if line.startswith("2026-11-16"))
        self.assertEqual(row_after, row_before)

    def test_line_count_grows_by_exactly_one(self):
        before = _baseline().splitlines()
        after = _lines(_report(no_trade_reason="防御档拦截 15 只候选"))
        self.assertEqual(len(after), len(before) + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
