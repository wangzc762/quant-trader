"""``backend.engine.context_ab`` 的契约测试。

覆盖：三态 arm 判定、动作归一、按日聚合（排序 / 空臂 / 时间截断）、按日配对
的跳过计数、百分数四舍五入、summarize 在 0/5/9/10/20 天的边界、bootstrap
固定种子可复现、format_report 的行数与 100 列宽度，以及脏输入不抛异常。
"""
import random
import sys
import unittest
import unicodedata
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.engine import context_ab as ab  # noqa: E402


def _row(day, context, action):
    return {"day": day, "market_context": context, "action": action}


def _width(text: str) -> int:
    """测试侧独立实现的显示宽度（中文按 2 列）。"""
    total = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return total


# 11-20 两臂各 3 条；11-21 两臂各 6 条；11-22 只有 on；11-23 只有 off；
# 11-24 只有未知臂。
PAIR_ROWS = [
    _row("2026-11-20", 1, "持有"),
    _row("2026-11-20", 1, "持有"),
    _row("2026-11-20", 1, "买入"),
    _row("2026-11-20", 0, "持有"),
    _row("2026-11-20", 0, "买入"),
    _row("2026-11-20", 0, "卖出"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "持有"),
    _row("2026-11-21", 0, "买入"),
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-22", True, "持有"),
    _row("2026-11-22", True, "买入"),
    _row("2026-11-23", False, "持有"),
    _row("2026-11-24", None, "持有"),
]

DAY_ROWS = [
    _row("2026-11-21", 1, "持有"),
    _row("2026-11-21", 1, "买入"),
    _row("2026-11-21", 1, "观察"),      # 其他动作：只进 n
    _row("2026-11-21", 0, "持有"),
    _row("2026-11-21", 0, "卖出"),
    _row("2026-11-21", 0, "买入"),
    _row("2026-11-20", 1, "买入"),
    _row("2026-11-20", 0, "持有"),
    _row("2026-11-20T09:31:00", 0, "持有"),   # 截断到同一天
    _row("2026-11-19", None, "买入"),          # 未知臂：完全不进聚合
    _row("2026-11-18", 1, "持有"),             # 只有 on 的日子
    {"market_context": 1, "action": "持有"},   # 没有 day：跳过
]


class ContextAbArmOfTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(ab.MIN_DAYS, 10)
        self.assertEqual(ab.READY_DAYS, 20)
        self.assertEqual(ab.ARM_ON, "on")
        self.assertEqual(ab.ARM_OFF, "off")

    def test_true_and_int_one_are_on(self):
        for value in (True, 1):
            with self.subTest(value=value):
                self.assertEqual(ab.arm_of({"market_context": value}), ab.ARM_ON)

    def test_false_and_int_zero_are_off(self):
        for value in (False, 0):
            with self.subTest(value=value):
                self.assertEqual(ab.arm_of({"market_context": value}), ab.ARM_OFF)

    def test_bool_is_not_mistaken_for_other_int(self):
        # bool 是 int 的子类：True 必须走 on，而不是落进「其他整数」。
        self.assertEqual(ab.arm_of({"market_context": True}), "on")
        self.assertEqual(ab.arm_of({"market_context": False}), "off")

    def test_none_and_missing_are_unknown(self):
        self.assertIsNone(ab.arm_of({"market_context": None}))
        self.assertIsNone(ab.arm_of({}))
        self.assertIsNone(ab.arm_of(None))

    def test_string_digits_are_unknown(self):
        for value in ("1", "0", "true", "on", ""):
            with self.subTest(value=value):
                self.assertIsNone(ab.arm_of({"market_context": value}))

    def test_other_numbers_are_unknown(self):
        for value in (2, -1, 3, 0.5, float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertIsNone(ab.arm_of({"market_context": value}))

    def test_float_one_and_zero_are_recognised(self):
        # SQLite / 某些驱动可能把 INTEGER 列读成 1.0 / 0.0。
        self.assertEqual(ab.arm_of({"market_context": 1.0}), "on")
        self.assertEqual(ab.arm_of({"market_context": 0.0}), "off")
        self.assertEqual(ab.arm_of({"market_context": -0.0}), "off")

    def test_plain_object_row(self):
        self.assertEqual(
            ab.arm_of(SimpleNamespace(market_context=True)), "on")
        self.assertEqual(
            ab.arm_of(SimpleNamespace(market_context=0)), "off")
        self.assertIsNone(ab.arm_of(SimpleNamespace()))

    def test_mapping_proxy_row(self):
        row = MappingProxyType({"market_context": 1})
        self.assertEqual(ab.arm_of(row), "on")


class ContextAbActionOfTest(unittest.TestCase):
    def test_exact_chinese_actions(self):
        for action in ("持有", "买入", "卖出"):
            with self.subTest(action=action):
                self.assertEqual(ab.action_of({"action": action}), action)

    def test_strips_whitespace(self):
        self.assertEqual(ab.action_of({"action": "  持有 \n"}), "持有")

    def test_empty_and_whitespace_are_none(self):
        for value in ("", "   ", "\t\n"):
            with self.subTest(value=value):
                self.assertIsNone(ab.action_of({"action": value}))

    def test_non_string_is_none(self):
        for value in (1, 0.5, True, ["买入"], {"a": 1}):
            with self.subTest(value=value):
                self.assertIsNone(ab.action_of({"action": value}))

    def test_missing_key_and_none_row(self):
        self.assertIsNone(ab.action_of({}))
        self.assertIsNone(ab.action_of(None))

    def test_custom_field_and_plain_object(self):
        self.assertEqual(
            ab.action_of({"signal": " 卖出 "}, field="signal"), "卖出")
        self.assertEqual(
            ab.action_of(SimpleNamespace(action="买入")), "买入")

    def test_str_enum_action(self):
        class _FakeAction(str, Enum):
            HOLD = "持有"

        self.assertEqual(ab.action_of({"action": _FakeAction.HOLD}), "持有")


class ContextAbDayCountsTest(unittest.TestCase):
    def test_empty_inputs(self):
        self.assertEqual(ab.day_arm_counts([]), [])
        self.assertEqual(ab.day_arm_counts(None), [])

    def test_sorted_and_time_is_truncated(self):
        result = ab.day_arm_counts(DAY_ROWS)
        self.assertEqual(
            [item["day"] for item in result],
            ["2026-11-18", "2026-11-20", "2026-11-21"])

    def test_empty_arm_still_present(self):
        result = ab.day_arm_counts(DAY_ROWS)
        only_on = result[0]
        self.assertEqual(only_on["day"], "2026-11-18")
        self.assertEqual(only_on["on"], {"n": 1, "hold": 1, "buy": 0, "sell": 0})
        self.assertEqual(only_on["off"], {"n": 0, "hold": 0, "buy": 0, "sell": 0})

    def test_action_classification_and_other_actions(self):
        result = ab.day_arm_counts(DAY_ROWS)
        # 11-21：on 3 条（持有/买入/观察），off 3 条（持有/卖出/买入）。
        day = result[2]
        self.assertEqual(day["on"], {"n": 3, "hold": 1, "buy": 1, "sell": 0})
        self.assertEqual(day["off"], {"n": 3, "hold": 1, "buy": 1, "sell": 1})
        # 11-20：on 1 条买入；off 2 条持有（其中一条来自带时间的 day）。
        day = result[1]
        self.assertEqual(day["on"], {"n": 1, "hold": 0, "buy": 1, "sell": 0})
        self.assertEqual(day["off"], {"n": 2, "hold": 2, "buy": 0, "sell": 0})

    def test_unknown_arm_and_missing_day_are_skipped(self):
        result = ab.day_arm_counts(DAY_ROWS)
        self.assertNotIn("2026-11-19", [item["day"] for item in result])
        total = sum(item["on"]["n"] + item["off"]["n"] for item in result)
        # 12 行里：未知臂 1 行 + 没有 day 1 行，其余 10 行都进聚合。
        self.assertEqual(total, 10)

    def test_generator_and_plain_object_rows(self):
        rows = (row for row in [
            SimpleNamespace(day="2026-11-25", market_context=True, action="卖出")
        ])
        result = ab.day_arm_counts(rows)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["day"], "2026-11-25")
        self.assertEqual(result[0]["on"], {"n": 1, "hold": 0, "buy": 0, "sell": 1})
        self.assertEqual(result[0]["off"], {"n": 0, "hold": 0, "buy": 0, "sell": 0})

    def test_key_order(self):
        result = ab.day_arm_counts(DAY_ROWS)
        self.assertEqual(list(result[0]), ["day", "on", "off"])
        self.assertEqual(list(result[0]["on"]), ["n", "hold", "buy", "sell"])
        self.assertEqual(list(result[0]["off"]), ["n", "hold", "buy", "sell"])

    def test_created_at_fallback_for_real_signal_rows(self):
        # 真实 signals 表没有 day 列，只有 created_at；CLI 原样透传时也要能归日。
        rows = [
            {"created_at": "2026-11-20 08:52:00", "market_context": 1,
             "action": "持有"},
            {"created_at": "2026-11-20 08:52:00", "market_context": 0,
             "action": "买入"},
        ]
        result = ab.day_arm_counts(rows)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["day"], "2026-11-20")
        diffs, skipped = ab.hold_share_diff(rows)
        self.assertEqual(skipped, 0)
        self.assertEqual(diffs[0]["on_share"], 100.0)
        self.assertEqual(diffs[0]["off_share"], 0.0)

    def test_day_wins_over_created_at(self):
        rows = [{
            "day": "2026-11-21",
            "created_at": "2026-11-20 08:52:00",
            "market_context": 1,
            "action": "持有",
        }]
        self.assertEqual(ab.day_arm_counts(rows)[0]["day"], "2026-11-21")

    def test_custom_action_field_with_signal_column(self):
        rows = [
            {"day": "2026-11-26", "market_context": 1, "signal": "持有"},
            {"day": "2026-11-26", "market_context": 0, "signal": "卖出"},
        ]
        result = ab.day_arm_counts(rows, field="signal")
        self.assertEqual(result[0]["on"]["hold"], 1)
        self.assertEqual(result[0]["off"]["sell"], 1)


class ContextAbShareDiffTest(unittest.TestCase):
    def test_empty_inputs(self):
        self.assertEqual(ab.hold_share_diff([]), ([], 0))
        self.assertEqual(ab.hold_share_diff(None), ([], 0))
        self.assertEqual(ab.buy_share_diff(123), ([], 0))

    def test_only_paired_days_and_skipped_count(self):
        diffs, skipped = ab.hold_share_diff(PAIR_ROWS)
        self.assertEqual([item["day"] for item in diffs],
                         ["2026-11-20", "2026-11-21"])
        # 11-22 只有 on、11-23 只有 off，11-24 连臂都判不出来（market_context
        # 是 None）—— 第三天过去会整条消失，现在也记一笔跳过。
        self.assertEqual(skipped, 3)
        diffs, skipped = ab.buy_share_diff(PAIR_ROWS)
        self.assertEqual([item["day"] for item in diffs],
                         ["2026-11-20", "2026-11-21"])
        self.assertEqual(skipped, 3)

    def test_unclassifiable_day_counts_as_skipped(self):
        """上线头几天的真实形状：整天的 market_context 都是 NULL。"""
        rows = [
            {"day": "2026-11-27", "market_context": None, "action": "持有"},
            {"day": "2026-11-27", "market_context": None, "action": "买入"},
        ]
        diffs, skipped = ab.hold_share_diff(rows)
        self.assertEqual(diffs, [])
        self.assertEqual(skipped, 1)

    def test_partially_unclassifiable_day_is_not_double_counted(self):
        """同一天既有可判臂也有 NULL 行：这一天仍能配对，不算跳过。"""
        rows = [
            {"day": "2026-11-28", "market_context": 1, "action": "持有"},
            {"day": "2026-11-28", "market_context": 0, "action": "买入"},
            {"day": "2026-11-28", "market_context": None, "action": "持有"},
        ]
        diffs, skipped = ab.hold_share_diff(rows)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(skipped, 0)

    def test_hold_shares_and_precision(self):
        diffs, _ = ab.hold_share_diff(PAIR_ROWS)
        first = diffs[0]
        self.assertEqual(first["n_on"], 3)
        self.assertEqual(first["n_off"], 3)
        self.assertEqual(first["on_share"], 66.67)   # 2/3
        self.assertEqual(first["off_share"], 33.33)  # 1/3
        self.assertEqual(first["diff"], 33.34)
        second = diffs[1]
        self.assertEqual(second["on_share"], 16.67)  # 1/6
        self.assertEqual(second["off_share"], 83.33)  # 5/6
        self.assertEqual(second["diff"], -66.66)

    def test_buy_shares_and_precision(self):
        diffs, _ = ab.buy_share_diff(PAIR_ROWS)
        first = diffs[0]
        self.assertEqual(first["on_share"], 33.33)
        self.assertEqual(first["off_share"], 33.33)
        self.assertEqual(first["diff"], 0.0)
        second = diffs[1]
        self.assertEqual(second["on_share"], 83.33)
        self.assertEqual(second["off_share"], 16.67)
        self.assertEqual(second["diff"], 66.66)

    def test_diff_is_difference_of_rounded_shares(self):
        diffs, _ = ab.hold_share_diff(PAIR_ROWS)
        for item in diffs:
            self.assertEqual(
                item["diff"],
                round(item["on_share"] - item["off_share"], 2))

    def test_round_half_up_not_bankers(self):
        # on: 1/32 = 3.125%。银行家舍入会给 3.12，四舍五入必须是 3.13。
        rows = ([_row("2026-12-01", 1, "持有")]
                + [_row("2026-12-01", 1, "买入") for _ in range(31)]
                + [_row("2026-12-01", 0, "持有")])
        diffs, skipped = ab.hold_share_diff(rows)
        self.assertEqual(skipped, 0)
        self.assertEqual(diffs[0]["on_share"], 3.13)
        self.assertEqual(diffs[0]["off_share"], 100.0)
        self.assertEqual(diffs[0]["diff"], -96.87)

    def test_other_actions_count_in_denominator(self):
        rows = [
            _row("2026-12-02", 1, "观察"),
            _row("2026-12-02", 1, "持有"),
            _row("2026-12-02", 0, "持有"),
        ]
        diffs, _ = ab.hold_share_diff(rows)
        self.assertEqual(diffs[0]["n_on"], 2)       # 观察也计入 n
        self.assertEqual(diffs[0]["on_share"], 50.0)
        self.assertEqual(diffs[0]["diff"], -50.0)

    def test_key_order(self):
        diffs, _ = ab.hold_share_diff(PAIR_ROWS)
        self.assertEqual(
            list(diffs[0]),
            ["day", "n_on", "n_off", "on_share", "off_share", "diff"])

    def test_custom_action_field(self):
        rows = [
            {"day": "2026-12-03", "market_context": 1, "signal": "持有"},
            {"day": "2026-12-03", "market_context": 0, "signal": "卖出"},
        ]
        diffs, skipped = ab.hold_share_diff(rows, field="signal")
        self.assertEqual(skipped, 0)
        self.assertEqual(diffs[0]["on_share"], 100.0)
        self.assertEqual(diffs[0]["off_share"], 0.0)


class ContextAbSummarizeTest(unittest.TestCase):
    @staticmethod
    def _diffs(values):
        return [{"day": f"2026-11-{index + 1:02d}", "diff": value}
                for index, value in enumerate(values)]

    def test_zero_days(self):
        result = ab.summarize([], 0)
        self.assertEqual(result, {
            "metric": None,
            "days": 0,
            "skipped_days": 0,
            "mean_diff": None,
            "ci_low": None,
            "ci_high": None,
            "positive_days": 0,
            "ready": False,
            "verdict": "样本不足（0/10 天），不作结论（建议至少 10 天再读数）",
        })

    def test_five_days_has_mean_but_no_ci(self):
        result = ab.summarize(self._diffs([1, 2, 3, 4, 5]), 2)
        self.assertEqual(result["days"], 5)
        self.assertEqual(result["skipped_days"], 2)
        self.assertEqual(result["mean_diff"], 3.0)
        self.assertIsNone(result["ci_low"])
        self.assertIsNone(result["ci_high"])
        self.assertFalse(result["ready"])
        self.assertIn("样本不足（5/10 天），不作结论", result["verdict"])
        self.assertIn("建议至少 10 天再读数", result["verdict"])

    def test_nine_days_still_insufficient(self):
        result = ab.summarize(self._diffs([1] * 9), 0)
        self.assertEqual(result["days"], 9)
        self.assertIsNone(result["ci_low"])
        self.assertIsNone(result["ci_high"])
        self.assertIn("样本不足（9/10 天）", result["verdict"])

    def test_ten_days_computes_ci(self):
        result = ab.summarize(self._diffs([10.0] * 10), 0)
        self.assertEqual(result["days"], 10)
        self.assertEqual(result["mean_diff"], 10.0)
        self.assertEqual(result["ci_low"], 10.0)
        self.assertEqual(result["ci_high"], 10.0)
        self.assertEqual(result["positive_days"], 10)
        self.assertTrue(result["ready"])   # 默认 ready_days=MIN_DAYS=10
        self.assertEqual(result["verdict"], "差异显著：on 更高")

    def test_twenty_days_ready(self):
        result = ab.summarize(self._diffs([5.0] * 20), 0)
        self.assertEqual(result["days"], 20)
        self.assertTrue(result["ready"])
        self.assertEqual(result["ci_low"], 5.0)
        self.assertEqual(result["ci_high"], 5.0)
        self.assertNotIn("建议至少", result["verdict"])

    def test_key_order_is_fixed(self):
        result = ab.summarize([], 0)
        self.assertEqual(list(result), [
            "metric", "days", "skipped_days", "mean_diff", "ci_low",
            "ci_high", "positive_days", "ready", "verdict",
        ])

    def test_custom_ready_days_appends_hint(self):
        result = ab.summarize(self._diffs([1.0] * 10), 0, ready_days=20)
        self.assertEqual(result["days"], 10)
        self.assertFalse(result["ready"])
        self.assertIn("（建议至少 20 天再读数）", result["verdict"])

    def test_negative_direction(self):
        result = ab.summarize(self._diffs([-3.0] * 10), 0)
        self.assertIn("差异显著", result["verdict"])
        self.assertIn("on 更低", result["verdict"])

    def test_interval_containing_zero_is_not_significant(self):
        result = ab.summarize(self._diffs([-5.0, 5.0] * 5), 0)
        self.assertEqual(result["mean_diff"], 0.0)
        self.assertLessEqual(result["ci_low"], 0.0)
        self.assertGreaterEqual(result["ci_high"], 0.0)
        self.assertIn("差异不显著", result["verdict"])
        self.assertIn("95% 区间含 0", result["verdict"])

    def test_positive_days_counts_only_strictly_positive(self):
        result = ab.summarize(self._diffs([0, 1, -2, 3, 0]), 0)
        self.assertEqual(result["positive_days"], 2)

    def test_bootstrap_zero_yields_no_ci(self):
        result = ab.summarize(self._diffs([1.0] * 10), 0, bootstrap=0)
        self.assertIsNone(result["ci_low"])
        self.assertIsNone(result["ci_high"])
        self.assertIn("差异不显著", result["verdict"])
        self.assertIn("置信区间不可用", result["verdict"])

    def test_skipped_days_passthrough(self):
        self.assertEqual(ab.summarize([], 7)["skipped_days"], 7)
        self.assertEqual(ab.summarize([], -3)["skipped_days"], 0)


class ContextAbBootstrapTest(unittest.TestCase):
    DIFFS = [{"day": f"2026-10-{index + 1:02d}", "diff": value}
             for index, value in enumerate(
                 [3.0, -1.0, 8.0, 2.0, 0.0, 5.0, -4.0, 6.0, 1.0, 7.0,
                  2.5, -0.5])]

    def test_same_seed_same_result(self):
        first = ab.summarize(self.DIFFS, 1, seed=42, bootstrap=500)
        second = ab.summarize(self.DIFFS, 1, seed=42, bootstrap=500)
        self.assertEqual(first, second)
        self.assertIsNotNone(first["ci_low"])
        self.assertIsNotNone(first["ci_high"])

    def test_default_seed_is_reproducible(self):
        first = ab.summarize(self.DIFFS, 0)
        second = ab.summarize(self.DIFFS, 0)
        self.assertEqual(first, second)

    def test_independent_of_global_random_state(self):
        first = ab.summarize(self.DIFFS, 0, seed=7)
        random.seed(12345)
        random.random()
        second = ab.summarize(self.DIFFS, 0, seed=7)
        self.assertEqual(first, second)


class ContextAbReportTest(unittest.TestCase):
    def test_empty_report(self):
        summary = ab.summarize([], 0)
        text = ab.format_report([], summary)
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "档位注入 A/B：持有占比（按日配对）")
        self.assertEqual(lines[1], "交易日 0 天（还没有两臂齐全的日子）")
        self.assertEqual(
            lines[2],
            "样本不足（0/10 天），不作结论（建议至少 10 天再读数）")

    def test_five_day_report_has_no_interval(self):
        diffs = [{"diff": value} for value in (1.0, 2.0, 3.0, 4.0, 5.0)]
        text = ab.format_report(diffs, ab.summarize(diffs, 0))
        lines = text.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[1], "交易日 5 天（跳过的单臂日 0 天）")
        self.assertEqual(lines[2], "均值差 +3.00pp")
        self.assertNotIn("95% 区间", text)

    def test_ten_day_report_structure(self):
        diffs = [{"diff": 10.0} for _ in range(10)]
        text = ab.format_report(diffs, ab.summarize(diffs, 2))
        lines = text.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], "档位注入 A/B：持有占比（按日配对）")
        self.assertEqual(lines[1], "交易日 10 天（跳过的单臂日 2 天）")
        self.assertEqual(lines[2], "均值差 +10.00pp")
        self.assertEqual(lines[3], "95% 区间 [+10.00, +10.00]")
        self.assertEqual(lines[4], "差异显著：on 更高")

    def test_buy_metric_title(self):
        diffs = [{"diff": 1.0} for _ in range(10)]
        summary = ab.summarize(diffs, 0)
        summary["metric"] = "buy"
        text = ab.format_report(diffs, summary)
        self.assertEqual(text.splitlines()[0],
                         "档位注入 A/B：买入占比（按日配对）")

    def test_every_line_within_100_columns(self):
        diffs = [{"diff": 1.0} for _ in range(10)]
        summary = ab.summarize(diffs, 0)
        text = ab.format_report(diffs, summary)
        for line in text.splitlines():
            self.assertLessEqual(_width(line), 100, line)

    def test_long_verdict_is_truncated(self):
        summary = {
            "days": 10,
            "skipped_days": 0,
            "mean_diff": 1.0,
            "ci_low": 0.5,
            "ci_high": 1.5,
            "verdict": "很长的结论" * 80,
        }
        text = ab.format_report([{"diff": 1.0}] * 10, summary)
        lines = text.splitlines()
        for line in lines:
            self.assertLessEqual(_width(line), 100)
        self.assertTrue(lines[-1].endswith("…"))

    def test_line_count_always_matches_join(self):
        cases = [
            ([], ab.summarize([], 0)),
            ([{"diff": 1.0}] * 5, ab.summarize([{"diff": 1.0}] * 5, 0)),
            ([{"diff": 1.0}] * 10, ab.summarize([{"diff": 1.0}] * 10, 0)),
        ]
        for diffs, summary in cases:
            with self.subTest(days=summary["days"]):
                text = ab.format_report(diffs, summary)
                self.assertEqual(len(text.splitlines()), text.count("\n") + 1)

    def test_empty_without_summary_renders(self):
        text = ab.format_report([], None)
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1], "交易日 0 天（还没有两臂齐全的日子）")
        self.assertIn("样本不足", lines[-1])


class ContextAbDirtyInputTest(unittest.TestCase):
    def test_arm_of_dirty_rows_do_not_raise(self):
        for row in (None, 0, 12.5, "x", object(), [], {}, {"market_context": []}):
            with self.subTest(row=row):
                self.assertIsNone(ab.arm_of(row))

    def test_action_of_dirty_rows_do_not_raise(self):
        for row in (None, 3, object(), [], {}, {"action": object()}):
            with self.subTest(row=row):
                self.assertIsNone(ab.action_of(row))

    def test_day_counts_dirty_rows_do_not_raise(self):
        class _BadDay:
            def __str__(self):
                raise RuntimeError("boom")

        rows = [
            None, 3, "x", [], {},
            {"day": None, "market_context": 1, "action": "持有"},
            {"day": _BadDay(), "market_context": 1, "action": "持有"},
            {"day": object(), "market_context": 1, "action": "持有"},
        ]
        result = ab.day_arm_counts(rows)
        self.assertIsInstance(result, list)

    def test_share_diffs_dirty_inputs_do_not_raise(self):
        for rows in (None, 3, object(), ["x", None]):
            with self.subTest(rows=rows):
                self.assertEqual(ab.hold_share_diff(rows), ([], 0))
                self.assertEqual(ab.buy_share_diff(rows), ([], 0))

    def test_summarize_dirty_diffs_do_not_raise(self):
        for diffs in (None, 3, "abc", [None, "bad", {}, [], object()]):
            with self.subTest(diffs=diffs):
                result = ab.summarize(diffs, 0)
                self.assertEqual(result["days"], 0)
                self.assertIsNone(result["mean_diff"])
                self.assertIsNone(result["ci_low"])
                self.assertFalse(result["ready"])

    def test_summarize_numeric_string_diff_is_accepted(self):
        result = ab.summarize([{"diff": "11.5"}], 0)
        self.assertEqual(result["days"], 1)
        self.assertEqual(result["mean_diff"], 11.5)

    def test_summarize_bad_options_do_not_raise(self):
        diffs = [{"diff": 1.0}] * 10
        result = ab.summarize(
            diffs, "7", ready_days=None, seed=object(), bootstrap="many")
        self.assertEqual(result["days"], 10)
        self.assertEqual(result["skipped_days"], 7)
        self.assertTrue(result["ready"])
        self.assertIsNotNone(result["ci_low"])

    def test_format_report_dirty_summaries_do_not_raise(self):
        cases = [
            (None, None),
            (None, {}),
            ([], {"days": "x", "verdict": 3}),
            (123, 456),
            ([{"diff": "bad"}], {"days": None, "ci_low": "x"}),
            ([{"diff": 1.0}], []),
        ]
        for diffs, summary in cases:
            with self.subTest(diffs=diffs, summary=summary):
                text = ab.format_report(diffs, summary)
                self.assertIsInstance(text, str)
                self.assertTrue(text)

    def test_exploding_attributes_do_not_raise(self):
        class _Exploding:
            @property
            def market_context(self):
                raise RuntimeError("boom")

            @property
            def action(self):
                raise RuntimeError("boom")

            @property
            def day(self):
                raise RuntimeError("boom")

        row = _Exploding()
        self.assertIsNone(ab.arm_of(row))
        self.assertIsNone(ab.action_of(row))
        self.assertEqual(ab.day_arm_counts([row]), [])

    def test_bad_mapping_does_not_raise(self):
        class _BadMapping(Mapping):
            def __getitem__(self, key):
                raise RuntimeError("boom")

            def __iter__(self):
                return iter(())

            def __len__(self):
                return 0

        self.assertIsNone(ab.arm_of(_BadMapping()))
        self.assertEqual(ab.day_arm_counts([_BadMapping()]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
