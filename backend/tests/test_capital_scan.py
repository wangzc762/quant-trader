"""``backend.scripts.capital_scan`` 的单测：算术边界 + 纯函数 + CLI 退出码。

不连 Mongo、不读真实文件、不读行情：``load_documents`` 一律在 ``_capture()`` /
``_invoke()`` 里打桩，文档全部是内存里构造的 dict。

类名统一 ``CapitalScan`` 前缀 —— ``backend/tests/test_suite_integrity.py`` 要求
全仓库 TestCase 类名唯一，这样不会和别的模块撞名。

重点覆盖：
- 坏价格（缺 / 0 / 负 / 布尔 / 字符串 / NaN / Inf）只算「无有效价格」不崩；
- 一手门槛的等号边界（价格正好 ``cap / lot`` 买得起，+0.01 买不起）；
- ``max_slots`` 在现金 / 单标上限 / 只数三种约束下的取值；
- ``capital_for_slots`` 与 ``max_slots`` 互为逆；
- ``--capital 0 / -1 / abc`` 等非法参数返回 2（``main([...])`` 的返回值，不是
  ``sys.exit``）；
- 文本与 ``--json`` 的逐字符稳定性、JSON 键序。
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from backend.scripts import capital_scan as cs


# ── fixture 工具 ─────────────────────────────────────────────────────────────

def _cand(price=None, itype="stock", code="600000", **extra) -> dict:
    """一条候选；``price=None`` 表示**不写** price 键（默认参数留空就省略）。"""
    row = {"code": code, "instrument_type": itype}
    if price is not None:
        row["price"] = price
    row.update(extra)
    return row


def _doc(day: str, rows) -> dict:
    """一份筛选文档：``date`` + ``candidates``。"""
    return {"date": day, "candidates": rows}


def _docs() -> list[dict]:
    """三天的文档，专门覆盖：跨日汇聚、缺价、门槛等号、超门槛 0.01。

    本金 5,600 / 比例 0.2 / 一手 100 → 单标上限 1,120，一手门槛 11.20。
    """
    return [
        _doc("2026-11-16", [
            _cand(10.0, code="600000"),                  # 一手 1,000 买得起
            _cand(50.0, code="600519"),                  # 一手 5,000 超上限
            _cand(1.0, itype="etf_broad", code="510880"),
        ]),
        _doc("2026-11-17", [
            _cand(11.2, code="600001"),                  # 一手 1,120 正好等于上限
            _cand(11.21, code="600002"),                 # 一手 1,121 差 1 元
        ]),
        _doc("2026-11-18", [
            _cand(itype="stock", code="600003"),         # 缺 price
            _cand(2.0, itype="etf_sector", code="512690"),
        ]),
    ]


def _capture(argv, docs=None, error=None):
    """跑一次 ``main``，把取数入口打桩；返回 ``(code, stdout, stderr)``。"""
    def _load_documents():
        if error is not None:
            raise error
        return [] if docs is None else docs

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(cs, "load_documents", _load_documents), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cs.main(argv)
    return code, out.getvalue(), err.getvalue()


def _assert_within_width(case, text, limit=cs.LINE_WIDTH):
    """逐行断言显示宽度不超过 ``limit`` 列。"""
    for line in text.splitlines():
        case.assertLessEqual(cs.display_width(line), limit, f"超宽：{line!r}")


# ── 价格与一手成本 ──────────────────────────────────────────────────────────

class CapitalScanPriceTest(unittest.TestCase):
    """``candidate_price`` / ``lot_cost`` 的坏值兜底。"""

    def test_valid_prices_are_floats(self):
        self.assertEqual(cs.candidate_price({"price": 10}), 10.0)
        self.assertEqual(cs.candidate_price({"price": 0.5}), 0.5)
        self.assertIsInstance(cs.candidate_price({"price": 10}), float)

    def test_missing_or_bad_prices_are_rejected(self):
        bad = [
            {},
            {"price": None},
            {"price": 0},
            {"price": 0.0},
            {"price": -1.5},
            {"price": True},
            {"price": False},
            {"price": "10.0"},
            {"price": "abc"},
            {"price": float("nan")},
            {"price": float("inf")},
            {"price": float("-inf")},
            None,
            "600000",
            42,
        ]
        for candidate in bad:
            with self.subTest(candidate=candidate):
                self.assertIsNone(cs.candidate_price(candidate))

    def test_lot_cost_rounds_to_cents(self):
        self.assertEqual(cs.lot_cost({"price": 11.2}), 1120.0)
        self.assertEqual(cs.lot_cost({"price": 1.0}), 100.0)
        self.assertEqual(cs.lot_cost({"price": 0.123}), 12.3)
        self.assertEqual(cs.lot_cost({"price": 10.0}, lot_size=200), 2000.0)

    def test_lot_cost_rejects_bad_lot_size(self):
        for lot in (0, -100, True, 1.5, "100x"):
            with self.subTest(lot=lot):
                self.assertIsNone(cs.lot_cost({"price": 10.0}, lot_size=lot))
        self.assertIsNone(cs.lot_cost({"price": 10.0}, lot_size=None))

    def test_lot_cost_is_none_for_bad_price(self):
        self.assertIsNone(cs.lot_cost({"price": 0}, lot_size=100))
        self.assertIsNone(cs.lot_cost({"price": "10"}, lot_size=100))


# ── 类型归一化与分桶 ────────────────────────────────────────────────────────

class CapitalScanTypeTest(unittest.TestCase):
    """``classify_type`` / ``group_by_type`` / 非标准类型键。"""

    def test_known_types_are_normalized(self):
        self.assertEqual(cs.classify_type({"instrument_type": "stock"}), "stock")
        self.assertEqual(
            cs.classify_type({"instrument_type": " ETF_BROAD "}), "etf_broad")
        self.assertEqual(cs.classify_type({"instrument_type": "etf_sector"}),
                         "etf_sector")
        self.assertEqual(cs.classify_type({"instrument_type": "ETF_STRATEGY"}),
                         "etf_strategy")
        self.assertEqual(cs.classify_type({"instrument_type": "unknown"}),
                         "unknown")

    def test_unknown_types_fall_back(self):
        for raw in (None, "", "   ", "nan", "fund", 123, True, "crypto"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    cs.classify_type({"instrument_type": raw}), "unknown")
        self.assertEqual(cs.classify_type({}), "unknown")
        self.assertEqual(cs.classify_type(None), "unknown")

    def test_group_by_type_keeps_fixed_order_and_all_buckets(self):
        buckets = cs.group_by_type([
            _cand(1.0, "stock"),
            _cand(1.0, "etf_broad"),
            _cand(1.0, "fund"),
            _cand(1.0, itype="etf_sector"),
        ])
        self.assertEqual(tuple(buckets), cs.TYPE_KEYS)
        self.assertEqual(len(buckets["stock"]), 1)
        self.assertEqual(len(buckets["etf_broad"]), 1)
        self.assertEqual(len(buckets["unknown"]), 1)
        self.assertEqual(len(buckets["etf_strategy"]), 0)

    def test_group_by_type_tolerates_single_candidate_and_garbage(self):
        self.assertEqual(len(cs.group_by_type(_cand(1.0))["stock"]), 1)
        self.assertEqual(cs.group_by_type(None), {key: [] for key in cs.TYPE_KEYS})
        self.assertEqual(cs.group_by_type("oops"), {key: [] for key in cs.TYPE_KEYS})


# ── 买得起比例 / 一手门槛边界 ───────────────────────────────────────────────

class CapitalScanAffordableTest(unittest.TestCase):
    """``affordable_stats`` 的计数、比例与等号边界。"""

    def test_counts_and_ratio_across_types(self):
        stats = cs.affordable_stats({
            "stock": [{"price": 10.0}, {"price": 50.0}],
            "etf_broad": [{"price": 1.0}],
        }, 1120.0, 100)
        self.assertEqual(stats["stock"],
                         {"buyable": 1, "total": 2, "ratio": 0.5})
        self.assertEqual(stats["etf_broad"],
                         {"buyable": 1, "total": 1, "ratio": 1.0})
        self.assertIsNone(stats["etf_sector"]["ratio"])
        self.assertEqual(tuple(stats), cs.TYPE_KEYS)

    def test_empty_type_has_none_ratio_not_zero(self):
        stats = cs.affordable_stats({}, 1120.0, 100)
        for key in cs.TYPE_KEYS:
            self.assertEqual(stats[key], {"buyable": 0, "total": 0, "ratio": None})

    def test_price_exactly_at_lot_threshold_is_buyable(self):
        cap = cs.position_cap(5600, 0.2)
        self.assertEqual(cap, 1120.0)
        self.assertEqual(cs.lot_price_cap(cap, 100), 11.2)
        boundary = cap / 100                       # 11.2
        stats = cs.affordable_stats(
            {"stock": [{"price": boundary}, {"price": boundary + 0.01}]},
            cap, 100)
        self.assertEqual(stats["stock"]["buyable"], 1)
        self.assertEqual(stats["stock"]["total"], 2)

    def test_boundary_with_awkward_cap_uses_cents(self):
        # 5,582 × 20% = 1,116.40；11.164 元一手正好 1,116.40（买得起），
        # 11.174 元一手 1,117.40（买不起）。展示门槛向下取整成 11.16。
        cap = cs.position_cap(5582, 0.2)
        self.assertEqual(cap, 1116.4)
        self.assertEqual(cs.lot_price_cap(cap, 100), 11.16)
        stats = cs.affordable_stats(
            {"stock": [{"price": 11.164}, {"price": 11.174}]}, cap, 100)
        self.assertEqual(stats["stock"]["buyable"], 1)

    def test_invalid_prices_excluded_from_denominator(self):
        rows = [
            {"price": 10.0},
            {"price": 0},
            {"price": "10.0"},
            {"price": True},
            {},
        ]
        stats = cs.affordable_stats({"stock": rows}, 1120.0, 100)
        self.assertEqual(stats["stock"]["total"], 1)
        self.assertEqual(stats["stock"]["buyable"], 1)
        self.assertEqual(stats["stock"]["ratio"], 1.0)

    def test_nonstandard_bucket_keys_merge_into_unknown(self):
        stats = cs.affordable_stats({"crypto": [{"price": 1.0}]}, 1000.0, 100)
        self.assertEqual(stats["unknown"]["total"], 1)
        self.assertEqual(stats["unknown"]["buyable"], 1)

    def test_single_candidate_and_bad_bucket_values(self):
        stats = cs.affordable_stats({"stock": {"price": 1.0}, "etf_broad": None},
                                    1000.0, 100)
        self.assertEqual(stats["stock"]["total"], 1)
        self.assertEqual(stats["etf_broad"]["total"], 0)

    def test_non_positive_cap_buys_nothing(self):
        for cap in (0, -100, None, "1120"):
            with self.subTest(cap=cap):
                stats = cs.affordable_stats({"stock": [{"price": 1.0}]}, cap, 100)
                self.assertEqual(stats["stock"]["buyable"], 0)


# ── 可持只数 ────────────────────────────────────────────────────────────────

class CapitalScanSlotsTest(unittest.TestCase):
    """``max_slots``：现金 / 单标上限 / 只数三种约束。"""

    def test_cash_shortage_limits_slots(self):
        rows = [{"price": 10.0}, {"price": 20.0}]        # 1,000 + 2,000
        self.assertEqual(cs.max_slots(rows, 5000.0, 100, 1500.0, 5), 1)
        self.assertEqual(cs.max_slots(rows, 5000.0, 100, 2999.99, 5), 1)
        self.assertEqual(cs.max_slots(rows, 5000.0, 100, 3000.0, 5), 2)

    def test_cap_shortage_limits_slots(self):
        # 单标上限 1,000：10.00 元一手正好 1,000（含等号，买得起），
        # 10.01 元一手 1,001（超一分钱就不行）。
        self.assertEqual(cs.max_slots([{"price": 10.0}], 1000.0, 100, 1e6, 5), 1)
        self.assertEqual(cs.max_slots([{"price": 10.01}], 1000.0, 100, 1e6, 5), 0)
        self.assertEqual(
            cs.max_slots([{"price": 10.01}, {"price": 10.02}], 1000.0, 100, 1e6, 5),
            0)

    def test_slots_limit_caps_count(self):
        rows = [{"price": 5.0} for _ in range(5)]        # 每只 500
        self.assertEqual(cs.max_slots(rows, 1e6, 100, 1e6, 2), 2)
        self.assertEqual(cs.max_slots(rows, 1e6, 100, 1e6, 5), 5)

    def test_greedy_picks_cheapest_first(self):
        # 现金 1,000：按输入顺序先买 9 元（900）就只剩 100，两只 5 元都买不了；
        # 先买便宜的 5 元 ×2 = 1,000，能买两只。
        rows = [{"price": 9.0}, {"price": 5.0}, {"price": 5.0}]
        self.assertEqual(cs.max_slots(rows, 5000.0, 100, 1000.0, 5), 2)

    def test_invalid_prices_do_not_count(self):
        rows = [{"price": 5.0}, {"price": None}, {"price": 0}, {"price": "5"}]
        self.assertEqual(cs.max_slots(rows, 5000.0, 100, 5000.0, 5), 1)

    def test_bad_inputs_return_zero(self):
        rows = [{"price": 5.0}]
        self.assertEqual(cs.max_slots(rows, 1000.0, 100, 1000.0, 0), 0)
        self.assertEqual(cs.max_slots(rows, 1000.0, 100, 1000.0, -1), 0)
        self.assertEqual(cs.max_slots(rows, 1000.0, 100, 1000.0, True), 0)
        self.assertEqual(cs.max_slots(rows, 1000.0, 100, 0, 5), 0)
        self.assertEqual(cs.max_slots(rows, 0, 100, 1000.0, 5), 0)
        self.assertEqual(cs.max_slots([], 1000.0, 100, 1000.0, 5), 0)
        self.assertEqual(cs.max_slots(None, 1000.0, 100, 1000.0, 5), 0)


# ── 满仓所需本金（与 max_slots 互逆）───────────────────────────────────────

class CapitalScanCapitalForSlotsTest(unittest.TestCase):
    """``capital_for_slots``：两个约束、坏输入、与 ``max_slots`` 互逆。"""

    def test_cap_constraint_dominates(self):
        # 最便宜 3 只：1,000 / 1,100 / 1,200。现金 3,300，但单标上限要求
        # C × 0.2 >= 1,200 → C >= 6,000，所以取 6,000。
        rows = [{"price": price} for price in (10.0, 11.0, 12.0, 13.0)]
        self.assertEqual(cs.capital_for_slots(rows, 100, 3, 0.2), 6000.0)

    def test_cash_constraint_dominates(self):
        # 8 只各 500：现金要 4,000，单标上限只要 2,500 → 取 4,000。
        rows = [{"price": 5.0} for _ in range(8)]
        self.assertEqual(cs.capital_for_slots(rows, 100, 8, 0.2), 4000.0)

    def test_fewer_candidates_than_slots_returns_none(self):
        rows = [{"price": 5.0}, {"price": 6.0}]
        self.assertIsNone(cs.capital_for_slots(rows, 100, 3, 0.2))

    def test_invalid_prices_are_ignored(self):
        rows = [{"price": 5.0}, {"price": 5.0}, {"price": "5"}, None, {"price": 0}]
        self.assertIsNone(cs.capital_for_slots(rows, 100, 3, 0.2))
        self.assertEqual(cs.capital_for_slots(rows, 100, 2, 0.2), 2500.0)

    def test_bad_params_return_none(self):
        rows = [{"price": 5.0}]
        self.assertIsNone(cs.capital_for_slots(rows, 100, 0, 0.2))
        self.assertIsNone(cs.capital_for_slots(rows, 100, 2, 0.2))
        self.assertIsNone(cs.capital_for_slots(rows, 100, 1, 0))
        self.assertIsNone(cs.capital_for_slots(rows, 100, 1, 1.5))
        self.assertIsNone(cs.capital_for_slots(rows, 0, 1, 0.2))

    def test_inverse_of_max_slots(self):
        cases = [
            ([{"price": price} for price in (10.0, 11.0, 12.0, 13.0)], 3, 0.2),
            ([{"price": 5.0} for _ in range(8)], 8, 0.2),
            ([{"price": 3.33}, {"price": 7.77}, {"price": 1.11}], 2, 0.3),
        ]
        for rows, slots, pct in cases:
            with self.subTest(slots=slots, pct=pct):
                need = cs.capital_for_slots(rows, 100, slots, pct)
                self.assertIsNotNone(need)
                cap = cs.position_cap(need, pct)
                self.assertEqual(
                    cs.max_slots(rows, cap, 100, need, slots), slots,
                    f"本金 {need} / 上限 {cap} 应该正好能买 {slots} 只")


# ── 汇总 ────────────────────────────────────────────────────────────────────

class CapitalScanSummarizeTest(unittest.TestCase):
    """``summarize`` 的跨日汇聚、缺价计数、中位数与满仓本金。"""

    def _summary(self, slots=2):
        return cs.summarize(_docs(), 5600, 0.2, 100, slots)

    def test_affordable_pooled_across_documents(self):
        summary = self._summary()
        stock = summary["affordable"]["stock"]
        # 四只有效价格（10 / 50 / 11.20 / 11.21），买得起 10 与 11.20。
        self.assertEqual(stock, {"buyable": 2, "total": 4, "ratio": 0.5})
        self.assertEqual(summary["affordable"]["etf_broad"]["total"], 1)
        self.assertEqual(summary["affordable"]["etf_sector"]["total"], 1)
        self.assertEqual(summary["affordable"]["etf_strategy"]["total"], 0)

    def test_missing_price_counted_and_excluded(self):
        summary = self._summary()
        self.assertEqual(summary["missing_price"], 1)
        self.assertEqual(summary["documents"], 3)
        self.assertEqual(summary["days"]["total"], 3)

    def test_day_distribution(self):
        summary = self._summary(slots=2)
        # 第 1 天能买 2 只，第 2 天 1 只，第 3 天 1 只 → 中位 1。
        self.assertEqual(summary["days"]["with_full_slots"], 1)
        self.assertEqual(summary["days"]["median_slots"], 1.0)

    def test_full_slot_capital_uses_worst_day(self):
        summary = self._summary(slots=2)
        # 第 1 天：最便宜 2 只 100 + 1,000 → max(1,100, 1,000/0.2)=5,000
        # 第 2 天：1,120 + 1,121 → max(2,241, 1,121/0.2)=5,605
        # 第 3 天只有 1 只有效价格 → 不参与。取最大 5,605，中位 5,302.5。
        self.assertEqual(summary["full_slot_capital"], 5605.0)
        self.assertEqual(summary["full_slot_capital_median"], 5302.5)

    def test_empty_documents(self):
        summary = cs.summarize([], 5600, 0.2, 100, 5)
        self.assertEqual(summary["documents"], 0)
        self.assertEqual(summary["days"],
                         {"total": 0, "with_full_slots": 0, "median_slots": None})
        self.assertIsNone(summary["full_slot_capital"])
        self.assertIsNone(summary["full_slot_capital_median"])
        self.assertEqual(summary["missing_price"], 0)
        for key in cs.TYPE_KEYS:
            self.assertEqual(summary["affordable"][key]["total"], 0)

    def test_documents_without_candidates(self):
        docs = [_doc("2026-11-16", []), {"date": "2026-11-17"}]
        summary = cs.summarize(docs, 5600, 0.2, 100, 5)
        self.assertEqual(summary["days"]["total"], 2)
        self.assertEqual(summary["days"]["median_slots"], 0.0)
        self.assertEqual(summary["days"]["with_full_slots"], 0)
        self.assertIsNone(summary["full_slot_capital"])

    def test_non_list_candidates_tolerated(self):
        docs = [{"date": "2026-11-16", "candidates": "oops"}]
        summary = cs.summarize(docs, 5600, 0.2, 100, 5)
        self.assertEqual(summary["documents"], 1)
        self.assertEqual(summary["missing_price"], 0)

    def test_invalid_capital_degrades_to_zero(self):
        for capital in (0, -1, "5600", None):
            with self.subTest(capital=capital):
                summary = cs.summarize(_docs(), capital, 0.2, 100, 2)
                self.assertEqual(summary["capital"], 0.0)
                self.assertEqual(summary["cap_per_name"], 0.0)
                self.assertEqual(summary["days"]["with_full_slots"], 0)

    def test_bad_prices_count_as_missing_in_summary(self):
        # 缺 / 0 / 负 / 布尔 / 字符串全部计入「无有效价格」，只有 10.0 进分母。
        docs = [_doc("2026-11-16", [
            {"price": 0},
            {"price": -1.0},
            {"price": True},
            {"price": "10.0"},
            {"code": "600000", "instrument_type": "stock"},
            {"code": "600001", "instrument_type": "stock", "price": 10.0},
        ])]
        summary = cs.summarize(docs, 5600, 0.2, 100, 5)
        self.assertEqual(summary["missing_price"], 5)
        self.assertEqual(summary["affordable"]["stock"]["total"], 1)
        self.assertEqual(summary["affordable"]["stock"]["buyable"], 1)

    def test_single_document_mapping_is_accepted(self):
        summary = cs.summarize(_doc("2026-11-16", _docs()[0]["candidates"]),
                               5600, 0.2, 100, 2)
        self.assertEqual(summary["documents"], 1)


# ── 文本 / JSON 渲染 ────────────────────────────────────────────────────────

class CapitalScanReportTest(unittest.TestCase):
    """``format_report`` / ``build_json`` 的内容、宽度与键序。"""

    def _summary(self):
        return cs.summarize(_docs(), 5600, 0.2, 100, 2)

    def test_text_is_stable_and_within_width(self):
        summary = self._summary()
        first = cs.format_report(summary)
        second = cs.format_report(summary)
        self.assertEqual(first, second)
        _assert_within_width(self, first)

    def test_text_contains_required_blocks(self):
        text = cs.format_report(self._summary())
        self.assertIn("本金 5,600 元", text)
        self.assertIn("单标上限 1,120 元", text)
        self.assertIn("一手门槛 ≤11.20 元", text)
        self.assertIn("候选可买：", text)
        self.assertIn("stock 2/4 (50%)", text)
        self.assertIn("可持只数：有 1/3 天能同时买到 2 只", text)
        self.assertIn("满仓 2 只需要：约 5,605 元", text)
        self.assertIn("另有 1 只候选无有效价格", text)

    def test_text_wraps_wide_type_line(self):
        summary = self._summary()
        summary["affordable"] = {
            key: {"buyable": 999, "total": 1000, "ratio": 0.999}
            for key in cs.TYPE_KEYS
        }
        text = cs.format_report(summary)
        _assert_within_width(self, text)
        lines = text.splitlines()
        self.assertGreaterEqual(len(lines), 6)       # 类型行至少折成两行
        # 非空类型都必须出现（包括 unknown，空类型才省略）。
        for key in cs.TYPE_KEYS:
            self.assertIn(f"{key} 999/1000", text)

    def test_text_handles_empty_summary(self):
        text = cs.format_report({})
        self.assertIn(cs.EMPTY_AFFORDABLE_TEXT, text)
        self.assertIn(cs.EMPTY_DAYS_TEXT, text)
        self.assertIn("没有一天有 ≥5 只有效价格", text)
        _assert_within_width(self, text)

    def test_json_key_order_is_fixed(self):
        payload = cs.build_json(self._summary())
        self.assertEqual(list(payload), [
            "capital", "cap_per_name", "lot_price_cap", "affordable",
            "days", "full_slot_capital", "documents",
        ])
        self.assertEqual(tuple(payload["affordable"]), cs.TYPE_KEYS)
        self.assertEqual(list(payload["days"]),
                         ["total", "with_full_slots", "median_slots"])

    def test_json_values(self):
        payload = cs.build_json(self._summary())
        self.assertEqual(payload["capital"], 5600.0)
        self.assertEqual(payload["cap_per_name"], 1120.0)
        self.assertEqual(payload["lot_price_cap"], 11.2)
        self.assertEqual(payload["documents"], 3)
        self.assertEqual(payload["days"],
                         {"total": 3, "with_full_slots": 1, "median_slots": 1.0})
        self.assertEqual(payload["full_slot_capital"], 5605.0)
        self.assertEqual(payload["affordable"]["stock"],
                         {"buyable": 2, "total": 4, "ratio": 0.5})
        self.assertIsNone(payload["affordable"]["etf_strategy"]["ratio"])

    def test_json_serialization_is_stable(self):
        summary = self._summary()
        first = json.dumps(cs.build_json(summary), ensure_ascii=False,
                           indent=2, allow_nan=False)
        second = json.dumps(cs.build_json(summary), ensure_ascii=False,
                            indent=2, allow_nan=False)
        self.assertEqual(first, second)
        self.assertNotIn("NaN", first)
        self.assertNotIn("Infinity", first)
        self.assertEqual(json.loads(first)["capital"], 5600.0)

    def test_json_empty_summary_is_all_null_safe(self):
        payload = cs.build_json({})
        self.assertEqual(payload["capital"], 0.0)
        self.assertIsNone(payload["full_slot_capital"])
        self.assertEqual(payload["documents"], 0)
        self.assertIsNone(payload["days"]["median_slots"])

    def test_money_formatting_keeps_cents_when_needed(self):
        self.assertEqual(cs._money(5600), "5,600")
        self.assertEqual(cs._money(5605.5), "5,605.50")
        self.assertEqual(cs._money(None), "0")


# ── CLI ─────────────────────────────────────────────────────────────────────

class CapitalScanCliTest(unittest.TestCase):
    """``main()`` 的退出码、参数校验、多本金与 JSON 稳定性。"""

    def test_help_returns_zero(self):
        code, out, _err = _capture(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage:", out)
        self.assertIn("--max-position-pct", out)

    def test_invalid_arguments_return_two_without_touching_db(self):
        cases = [
            ["--capital", "0"],
            ["--capital", "-1"],
            ["--capital", "abc"],
            ["--capital", ""],
            ["--capital", "5600,"],
            ["--capital", "nan"],
            ["--capital", "inf"],
            ["--max-position-pct", "0"],
            ["--max-position-pct", "-0.2"],
            ["--max-position-pct", "1.01"],
            ["--max-position-pct", "nan"],
            ["--max-position-pct", "abc"],
            ["--lot-size", "0"],
            ["--lot-size", "-100"],
            ["--lot-size", "abc"],
            ["--slots", "0"],
            ["--slots", "-1"],
            ["--slots", "abc"],
            ["--bogus"],
        ]
        bomb = mock.Mock(side_effect=AssertionError("参数非法时不该连库"))
        for argv in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(cs, "load_documents", bomb), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cs.main(argv), 2)
        bomb.assert_not_called()

    def test_load_failure_returns_one(self):
        code, out, err = _capture([], error=RuntimeError("mongo 挂了"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("mongo 挂了", err)

    def test_empty_documents_returns_one(self):
        code, out, err = _capture([], docs=[])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有筛选文档", err)

    def test_default_run_uses_5600(self):
        code, out, err = _capture(["--json"], docs=_docs())
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["capital"], 5600.0)
        self.assertEqual(payload["days"]["total"], 3)

    def test_text_report_success(self):
        code, out, err = _capture([], docs=_docs())
        self.assertEqual((code, err), (0, ""))
        self.assertIn("本金 5,600 元", out)
        _assert_within_width(self, out)

    def test_multiple_capitals_text(self):
        code, out, _err = _capture(["--capital", "5600,10000"], docs=_docs())
        self.assertEqual(code, 0)
        self.assertEqual(out.count("本金 "), 2)
        self.assertIn("本金 5,600 元", out)
        self.assertIn("本金 10,000 元", out)
        _assert_within_width(self, out)

    def test_multiple_capitals_json_is_list(self):
        code, out, _err = _capture(
            ["--capital", "5600,10000", "--json"], docs=_docs())
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertIsInstance(payload, list)
        self.assertEqual([item["capital"] for item in payload], [5600.0, 10000.0])
        for item in payload:
            self.assertEqual(list(item), [
                "capital", "cap_per_name", "lot_price_cap", "affordable",
                "days", "full_slot_capital", "documents",
            ])

    def test_json_output_matches_build_json(self):
        code, out, _err = _capture(["--json"], docs=_docs())
        self.assertEqual(code, 0)
        expected = cs.build_json(cs.summarize(_docs(), 5600, 0.2, 100, 5))
        self.assertEqual(json.loads(out), json.loads(json.dumps(expected)))

    def test_custom_slots_and_pct_and_lot(self):
        code, out, _err = _capture(
            ["--slots", "2", "--max-position-pct", "0.3", "--lot-size", "200"],
            docs=_docs())
        self.assertEqual(code, 0)
        self.assertIn("买到 2 只", out)
        # 5,600 × 30% = 1,680；一手 200 股 → 门槛 8.40 元。
        self.assertIn("单标上限 1,680 元", out)
        self.assertIn("一手门槛 ≤8.40 元", out)

    def test_pct_one_is_valid(self):
        code, _out, _err = _capture(["--max-position-pct", "1"], docs=_docs())
        self.assertEqual(code, 0)

    def test_main_without_arguments_defaults(self):
        code, out, _err = _capture([], docs=_docs())
        self.assertEqual(code, 0)
        self.assertIn("本金 5,600 元", out)


if __name__ == "__main__":
    unittest.main()
