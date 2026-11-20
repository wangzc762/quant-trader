"""``backend.engine.pair_compare`` 的回归：键序、None 与 False 的区别、行宽。

这几条是这个模块存在的理由，坏掉任何一条都会让「快速 vs 深度」的复盘说错话：

1. 键序错位 → 下游按列读数据会静默错位（不报错，数字全错）；
2. ``None``（不可比）被当成 ``False``（分歧）→ 一致率被「跑挂了」拉低，
   看起来像深度模型和快速模型看法不同，其实深度根本没跑出来；
3. 空输入缺键 → ``format_table`` 直接 KeyError；
4. 打印行超 100 列 → 终端里折行，矩阵和一致率被切成两半。

跑法：``.venv\\Scripts\\python.exe -m unittest backend.tests.test_pair_compare -v``
"""

import enum
import types
import unicodedata
import unittest

from backend.engine import pair_compare as pc

#: 规格里写死的键序。这里再抄一遍而不是直接引用 PAIR_KEYS —— 常量被改顺序时
#: 这条断言才会红（引用常量自己和自己比永远相等）。
EXPECTED_PAIR_KEYS = (
    "code", "day",
    "fast_action", "fast_confidence", "fast_raw_action", "fast_raw_confidence",
    "deep_action", "deep_confidence", "deep_raw_action", "deep_raw_confidence",
    "agree_action", "agree_raw_action", "delta_confidence",
    "fast_seconds", "deep_seconds", "fast_error", "deep_error",
)

EXPECTED_SUMMARY_KEYS = [
    "pairs", "with_both", "agree_action", "agree_raw_action",
    "agreement_rate", "mean_delta_confidence", "matrix", "codes",
    "agreement_ci", "action_confusion",
]

SIDE_KEYS = ("action", "confidence", "raw_action", "raw_confidence", "error")


def _width(text):
    """显示宽度：东亚宽/全角算 2 列（与终端一致）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _signal(action, confidence, raw_action=None, raw_confidence=None, **extra):
    """Signal 的 duck-typing 替身：只放字段，不 import backend.models。"""
    return types.SimpleNamespace(
        stock_code="600519", day="2026-11-20", action=action, confidence=confidence,
        raw_action=raw_action, raw_confidence=raw_confidence,
        decision_source="model", reasoning="……", **extra)


def _side(action, confidence=None, raw_action=None, raw_confidence=None):
    return {"action": action, "confidence": confidence,
            "raw_action": raw_action, "raw_confidence": raw_confidence}


class PairCompareNormaliseTest(unittest.TestCase):
    """normalise_side：不管喂什么进去都不许抛，五个键每次都要齐。"""

    def test_none_side_is_all_none(self):
        side = pc.normalise_side(None)
        self.assertEqual(tuple(side), SIDE_KEYS)
        self.assertEqual(side, dict.fromkeys(SIDE_KEYS))

    def test_exception_becomes_error_text(self):
        side = pc.normalise_side(RuntimeError("深度分析超时"))
        self.assertEqual(tuple(side), SIDE_KEYS)
        self.assertIsNone(side["action"])
        self.assertIsNone(side["confidence"])
        self.assertEqual(side["error"], "RuntimeError: 深度分析超时")

    def test_missing_dict_fields_are_none_not_missing(self):
        side = pc.normalise_side({"action": "买入"})
        self.assertEqual(tuple(side), SIDE_KEYS)
        self.assertEqual(side["action"], "买入")
        for key in ("confidence", "raw_action", "raw_confidence", "error"):
            self.assertIsNone(side[key], f"{key} 缺字段时该是 None")

    def test_signal_like_object_reads_fields(self):
        side = pc.normalise_side(_signal("买入", 0.72, "持有", 0.66))
        self.assertEqual(side["action"], "买入")
        self.assertEqual(side["raw_action"], "持有")
        self.assertAlmostEqual(side["confidence"], 0.72)
        self.assertAlmostEqual(side["raw_confidence"], 0.66)
        self.assertIsNone(side["error"])

    def test_other_fields_are_not_mistaken_for_action(self):
        # Signal 里字段很多，别把 stock_code / decision_source 当成 action
        side = pc.normalise_side(types.SimpleNamespace(
            stock_code="600519", decision_source="rule_floor", reasoning="买入"))
        self.assertIsNone(side["action"])
        self.assertIsNone(side["confidence"])

    def test_dict_reads_same_named_keys(self):
        side = pc.normalise_side({"action": "卖出", "confidence": "0.40",
                                  "raw_action": "持有", "raw_confidence": 0.3})
        self.assertEqual(side["action"], "卖出")
        self.assertAlmostEqual(side["confidence"], 0.40)  # 数字字符串也要能用
        self.assertEqual(side["raw_action"], "持有")
        self.assertAlmostEqual(side["raw_confidence"], 0.3)

    def test_placeholder_error_is_kept(self):
        side = pc.normalise_side({"action": None, "error": "TimeoutError: deep"})
        self.assertEqual(side["error"], "TimeoutError: deep")

    def test_broken_property_does_not_raise(self):
        class Broken:
            @property
            def action(self):
                raise RuntimeError("字段坏了")

            @property
            def confidence(self):
                raise RuntimeError("字段坏了")

        side = pc.normalise_side(Broken())
        self.assertEqual(tuple(side), SIDE_KEYS)
        self.assertIsNone(side["action"])
        self.assertIsNone(side["confidence"])

    def test_junk_confidence_becomes_none(self):
        """NaN/inf 会把均值污染成 NaN，必须当「没有这个数」。"""
        for junk in (float("nan"), float("inf"), float("-inf"), "abc", True, [], {}):
            with self.subTest(junk=repr(junk)):
                side = pc.normalise_side({"confidence": junk})
                self.assertIsNone(side["confidence"])

    def test_str_enum_action_renders_as_plain_text(self):
        """``class Action(str, Enum)`` 的成员不能 format 成 ``Action.BUY``。"""
        class Action(str, enum.Enum):
            BUY = "买入"

        side = pc.normalise_side({"action": Action.BUY})
        self.assertEqual(side["action"], "买入")
        self.assertEqual(f"{side['action']}->持有", "买入->持有")


class PairComparePairRecordTest(unittest.TestCase):
    """pair_record：键序、delta 的符号与舍入、agree 的三态。"""

    def test_key_order_is_positional(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.7), _signal("买入", 0.6))
        self.assertEqual(tuple(record), pc.PAIR_KEYS)
        self.assertEqual(tuple(record), EXPECTED_PAIR_KEYS)
        # 逐位比：不只是键集合相同
        for index, key in enumerate(EXPECTED_PAIR_KEYS):
            self.assertEqual(list(record)[index], key, f"第 {index} 位该是 {key}")
        self.assertEqual(pc.PAIR_KEYS, EXPECTED_PAIR_KEYS)

    def test_delta_positive_when_deep_more_confident(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.62), _signal("买入", 0.81))
        self.assertAlmostEqual(record["delta_confidence"], 0.19, places=4)

    def test_delta_negative_when_deep_less_confident(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.62), _signal("买入", 0.58))
        self.assertAlmostEqual(record["delta_confidence"], -0.04, places=4)
        self.assertLess(record["delta_confidence"], 0)

    def test_delta_rounded_to_four_places(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.12345), _signal("买入", 0.67891))
        self.assertEqual(record["delta_confidence"], 0.5555)

    def test_delta_zero_when_confidences_equal(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.5), _signal("买入", 0.5))
        self.assertEqual(record["delta_confidence"], 0.0)
        self.assertIsNotNone(record["delta_confidence"], "0.0 是有效差值，不是缺失")

    def test_delta_none_when_one_confidence_missing(self):
        record = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.62), _side("买入"))
        self.assertIsNone(record["delta_confidence"])

    def test_agree_action_true_false(self):
        same = pc.pair_record("600519", "2026-11-20",
                              _signal("买入", 0.7), _signal("买入", 0.6))
        self.assertIs(same["agree_action"], True)
        differ = pc.pair_record("600519", "2026-11-20",
                                _signal("买入", 0.7), _signal("卖出", 0.6))
        self.assertIs(differ["agree_action"], False)

    def test_agree_action_none_when_either_side_missing(self):
        """任一侧没有动作 = 不可比，必须是 None 而不是 False。"""
        fast_missing = pc.pair_record("600519", "2026-11-20",
                                      None, _signal("买入", 0.6))
        deep_failed = pc.pair_record("600519", "2026-11-20",
                                     _signal("买入", 0.7), TimeoutError("超时"))
        no_action = pc.pair_record("600519", "2026-11-20",
                                   {"action": None}, _side(None))
        for record in (fast_missing, deep_failed, no_action):
            self.assertIsNone(record["agree_action"])
            self.assertIsNot(record["agree_action"], False)

    def test_agree_raw_action_is_independent_of_final_action(self):
        record = pc.pair_record(
            "600519", "2026-11-20",
            _signal("买入", 0.7, "持有", 0.55), _signal("买入", 0.6, "买入", 0.61))
        self.assertIs(record["agree_action"], True)
        self.assertIs(record["agree_raw_action"], False, "原判一个是持有一个是买入")

    def test_seconds_are_passed_through(self):
        record = pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7),
                                _signal("买入", 0.6), fast_seconds=1.5, deep_seconds=42)
        self.assertEqual(record["fast_seconds"], 1.5)
        self.assertEqual(record["deep_seconds"], 42.0)
        self.assertIsNone(record["fast_error"])
        self.assertIsNone(record["deep_error"])

    def test_seconds_default_none(self):
        record = pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7),
                                _signal("买入", 0.6))
        self.assertIsNone(record["fast_seconds"])
        self.assertIsNone(record["deep_seconds"])

    def test_errors_are_recorded_per_side(self):
        record = pc.pair_record("600519", "2026-11-20",
                                ValueError("快挂了"), _signal("买入", 0.6))
        self.assertEqual(record["fast_error"], "ValueError: 快挂了")
        self.assertIsNone(record["deep_error"])

    def test_garbage_sides_never_raise(self):
        for side in (None, ValueError("x"), object(), {"action": None}, 42, ["买入"]):
            with self.subTest(side=repr(side)):
                record = pc.pair_record("600519", "2026-11-20", side, side)
                self.assertEqual(tuple(record), EXPECTED_PAIR_KEYS)
                self.assertIsNone(record["agree_action"])


class PairCompareSummarizeTest(unittest.TestCase):
    """summarize：分母是「可比」不是「输入」，矩阵与代码去重保序。"""

    def test_empty_input_has_every_key(self):
        summary = pc.summarize([])
        self.assertEqual(sorted(summary), sorted(EXPECTED_SUMMARY_KEYS))
        self.assertEqual(summary["pairs"], 0)
        self.assertEqual(summary["with_both"], 0)
        self.assertEqual(summary["agree_action"], 0)
        self.assertEqual(summary["agree_raw_action"], 0)
        self.assertIsNone(summary["agreement_rate"])
        self.assertIsNone(summary["mean_delta_confidence"])
        self.assertEqual(summary["matrix"], {})
        self.assertEqual(summary["codes"], [])

    def test_none_input_looks_like_empty(self):
        self.assertEqual(pc.summarize(None), pc.summarize([]))

    def test_with_both_counts_only_comparable_rows(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7), _signal("买入", 0.6)),
            pc.pair_record("600519", "2026-11-20", _signal("卖出", 0.6), _signal("买入", 0.55)),
            pc.pair_record("510880", "2026-11-20", None, _signal("买入", 0.65)),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["pairs"], 3)
        self.assertEqual(summary["with_both"], 2)
        self.assertEqual(summary["agree_action"], 1)
        # 分母是 2（可比），不是 3（输入）：第三对没跑快速，不算分歧
        self.assertEqual(summary["agreement_rate"], 0.5)
        self.assertNotEqual(summary["agreement_rate"], 1 / 3)

    def test_agreement_rate_none_when_nothing_comparable(self):
        summary = pc.summarize([
            pc.pair_record("600519", "2026-11-20", None, _signal("买入", 0.7)),
        ])
        self.assertEqual(summary["with_both"], 0)
        self.assertIsNone(summary["agreement_rate"], "0/0 没有一致率，不是 0.0")

    def test_false_is_disagreement_none_is_not(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7), _signal("卖出", 0.6)),
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7), RuntimeError("超时")),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["with_both"], 1)
        self.assertEqual(summary["agree_action"], 0, "False 不进分子，None 也不进")
        self.assertEqual(summary["agreement_rate"], 0.0)

    def test_matrix_counts_and_ordering(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("持有")),
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("持有")),
            pc.pair_record("600519", "2026-11-20", _side("持有"), _side("持有")),
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("买入")),
            pc.pair_record("600519", "2026-11-20", None, _side("买入")),  # 不可比，不进矩阵
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["matrix"], {"买入->持有": 2,
                                             "持有->持有": 1,
                                             "买入->买入": 1})
        expected_order = [f"{fast}->{deep}" for fast, deep in
                          sorted([("买入", "持有"), ("持有", "持有"), ("买入", "买入")])]
        self.assertEqual(list(summary["matrix"]), expected_order,
                         "矩阵键按 (快速, 深度) 字典序，不按计数")

    def test_matrix_empty_when_no_comparable_pair(self):
        summary = pc.summarize([
            pc.pair_record("600519", "2026-11-20", None, None),
        ])
        self.assertEqual(summary["matrix"], {})

    def test_codes_dedupe_keeps_first_seen_order(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("买入")),
            pc.pair_record("000858", "2026-11-20", _side("买入"), _side("买入")),
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("卖出")),
            pc.pair_record("510880", "2026-11-20", _side("买入"), _side("买入")),
            pc.pair_record("000858", "2026-11-20", _side("卖出"), _side("卖出")),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["codes"], ["600519", "000858", "510880"])
        self.assertEqual(summary["pairs"], 5, "去重只影响 codes，不影响条数")

    def test_mean_delta_rounds_and_skips_missing(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.5), _signal("买入", 0.6)),
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.5), _signal("买入", 0.7)),
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.5), _side("买入")),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["mean_delta_confidence"], 0.15)

    def test_mean_delta_none_without_samples(self):
        summary = pc.summarize([
            pc.pair_record("600519", "2026-11-20", None, _signal("买入", 0.7)),
        ])
        self.assertIsNone(summary["mean_delta_confidence"])

    def test_mean_delta_ignores_extreme_rounding(self):
        """0.1 + 0.2 的浮点噪声不能漏到 4 位以外。"""
        summary = pc.summarize([
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.4), _signal("买入", 0.5)),
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.5), _signal("买入", 0.7)),
        ])
        self.assertEqual(summary["mean_delta_confidence"], 0.15)

    def test_agree_raw_action_counts_separately(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7, "买入", 0.5),
                           _signal("买入", 0.6, "买入", 0.55)),
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.7, "持有", 0.5),
                           _signal("买入", 0.6, "买入", 0.55)),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["agree_action"], 2)
        self.assertEqual(summary["agree_raw_action"], 1)

    def test_hand_built_rows_without_flags_are_recomputed(self):
        """手搓 dict 没带 agree_action 时按动作算，别当成「没记」。"""
        summary = pc.summarize([
            {"code": "600519", "fast_action": "买入", "deep_action": "买入"},
            {"code": "600519", "fast_action": "买入", "deep_action": "卖出"},
        ])
        self.assertEqual(summary["with_both"], 2)
        self.assertEqual(summary["agree_action"], 1)
        self.assertEqual(summary["agreement_rate"], 0.5)

    def test_generator_input_is_accepted(self):
        def rows():
            yield pc.pair_record("600519", "2026-11-20", _side("买入"), _side("买入"))
            yield pc.pair_record("600519", "2026-11-20", _side("卖出"), _side("卖出"))

        summary = pc.summarize(rows())
        self.assertEqual(summary["pairs"], 2)
        self.assertEqual(summary["agreement_rate"], 1.0)


class PairCompareFormatTableTest(unittest.TestCase):
    """format_table：四行都要有，每行 ≤ 100 显示列。"""

    def setUp(self):
        self.summary = pc.summarize([
            pc.pair_record("600519", "2026-11-20", _signal("买入", 0.70, "买入", 0.66),
                           _signal("买入", 0.62, "持有", 0.55),
                           fast_seconds=2.0, deep_seconds=40.0),
            pc.pair_record("000858", "2026-11-20", _signal("卖出", 0.58, "卖出", 0.58),
                           _signal("卖出", 0.51, "卖出", 0.50)),
            pc.pair_record("510880", "2026-11-20", None, _signal("持有", 0.40)),
        ])

    def test_every_line_fits_100_columns(self):
        lines = pc.format_table(self.summary)
        self.assertTrue(lines, "至少要有一行")
        for line in lines:
            self.assertLessEqual(_width(line), 100, f"超宽：{line}")
            self.assertTrue(line.strip(), "不该有空行")

    def test_required_lines_are_present(self):
        text = "\n".join(pc.format_table(self.summary))
        for needle in ("配对", "可比", "动作一致", "原判一致", "平均置信度差", "动作矩阵"):
            self.assertIn(needle, text)

    def test_counts_and_rate_are_rendered(self):
        lines = pc.format_table(self.summary)
        self.assertIn("配对 3 条（可比 2 条）", lines[0])
        # 最终动作两对都一致，但原判一对被规则改写（买入 vs 持有）→ 1/2
        self.assertIn("动作一致 2/2（100.0%）", lines[1])
        self.assertIn("原判一致 1/2", lines[1])

    def test_mean_delta_uses_sign(self):
        lines = pc.format_table(self.summary)
        # delta = -0.08（0.62-0.70）与 -0.07（0.51-0.58）→ 均值 -0.0750
        self.assertIn("-0.0750", lines[4])

    def test_empty_summary_still_prints_all_lines(self):
        lines = pc.format_table(pc.summarize([]))
        self.assertEqual(len(lines), 4)
        self.assertIn("配对 0 条（可比 0 条）", lines[0])
        self.assertIn("0/0", lines[1])
        self.assertIn("无样本", lines[2])
        self.assertIn("无", lines[3])
        for line in lines:
            self.assertLessEqual(_width(line), 100, f"超宽：{line}")

    def test_matrix_lists_at_most_three_and_folds_the_rest(self):
        pairs = [
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("买入")),
            pc.pair_record("600519", "2026-11-20", _side("买入"), _side("持有")),
            pc.pair_record("600519", "2026-11-20", _side("卖出"), _side("买入")),
            pc.pair_record("600519", "2026-11-20", _side("卖出"), _side("持有")),
            pc.pair_record("600519", "2026-11-20", _side("持有"), _side("持有")),
        ]
        line = pc.format_table(pc.summarize(pairs))[5]
        self.assertEqual(line.count("->"), 3, line)
        self.assertIn("等 2 种", line, "5 种组合只列 3 种，剩下 2 种要折起来")
        self.assertLessEqual(_width(line), 100)

    def test_matrix_line_survives_absurd_key_lengths(self):
        """组合名被塞得超长时也要截断，不能撑破 100 列。"""
        summary = pc.summarize([])
        summary["matrix"] = {"买入" * 40 + "->持有": 9, "卖出->买入": 1}
        for line in pc.format_table(summary):
            self.assertLessEqual(_width(line), 100, f"超宽：{line}")

    def test_partial_summary_does_not_raise(self):
        lines = pc.format_table({"pairs": 3})
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertLessEqual(_width(line), 100)

    def test_garbage_input_does_not_raise(self):
        for value in (None, {}, [], 42, "summary"):
            with self.subTest(value=repr(value)):
                lines = pc.format_table(value)
                self.assertEqual(len(lines), 4)
                for line in lines:
                    self.assertLessEqual(_width(line), 100)


class PairComparePurityTest(unittest.TestCase):
    """硬约束：纯标准库、不 import backend.models、不写文件不联网。"""

    def test_module_has_no_heavy_imports(self):
        with open(pc.__file__, encoding="utf-8") as fh:
            source = fh.read()
        imports = [line.strip() for line in source.splitlines()
                   if line.strip().startswith(("import ", "from "))]
        for forbidden in ("backend.models", "backend.", "pymysql", "requests",
                          "sqlalchemy", "openai"):
            for line in imports:
                self.assertNotIn(forbidden, line, f"纯函数模块不该依赖 {forbidden}：{line}")

    def test_public_api_is_exactly_the_spec(self):
        for name in ("PAIR_KEYS", "normalise_side", "pair_record", "summarize", "format_table"):
            self.assertTrue(hasattr(pc, name), f"缺 {name}")
        self.assertIsInstance(pc.PAIR_KEYS, tuple)


if __name__ == "__main__":
    unittest.main(verbosity=2)
