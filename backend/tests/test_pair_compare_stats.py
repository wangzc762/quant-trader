"""``pair_compare`` 一致率的统计判读：Wilson 区间、动作混淆、新增两行。

补的是「一致率到底算不算数」这个问题：

1. 3/3 和 30/30 都是 100%，但前者什么也说明不了 —— 点估计必须配区间；
2. 区间用 Wilson 而不是 Wald：0/10 的 Wald 区间是 ``0–0``，读起来像
   「一致率绝不可能是 0%」，Wilson 在两端仍然给出有意义的宽度；
3. 分歧得能看出方向 —— ``action_confusion`` 记「深度|快速」，一眼能看出
   深度把多少「买入」降成了「持有」；
4. 没有配对行的时候不许平白多出两行：旧调用的输出要逐字节不变。

跑法：``.venv\\Scripts\\python.exe -m unittest backend.tests.test_pair_compare_stats -v``
"""

import importlib.util
import subprocess
import tempfile
import unicodedata
import unittest
from pathlib import Path

from backend.engine import pair_compare as pc

#: 仓库根（``backend/tests/`` 往上两级）
REPO_ROOT = Path(__file__).resolve().parents[2]

#: 加这个功能之前的模块，用来逐字节对拍
HEAD_REL_PATH = "backend/engine/pair_compare.py"

#: 加功能之前的键序：新键只许追加在它后面
LEGACY_SUMMARY_KEYS = [
    "pairs", "with_both", "agree_action", "agree_raw_action",
    "agreement_rate", "mean_delta_confidence", "matrix", "codes",
]


def _width(text):
    """显示宽度：与模块同一套口径，``W``/``F``/``A`` 都算 2 列（保守）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F", "A") else 1
               for ch in text)


def _side(action):
    return {"action": action}


def _pair(fast_action, deep_action):
    """一条可比/不可比的配对记录；``None`` 侧就是不可比。"""
    return pc.pair_record("600519", "2026-11-20",
                          _side(fast_action), _side(deep_action))


class PairCompareStatsWilsonTest(unittest.TestCase):
    """wilson_interval：手算值、边界夹取、样本越多区间越窄。"""

    def test_hand_computed_intervals(self):
        cases = [
            (0, 10, (0.0, 0.278)),
            (10, 10, (0.722, 1.0)),
            (5, 10, (0.237, 0.763)),
        ]
        for successes, total, expected in cases:
            with self.subTest(successes=successes, total=total):
                self.assertEqual(pc.wilson_interval(successes, total), expected)

    def test_zero_total_is_not_an_interval(self):
        for total in (0, -1, -10, 0.0):
            with self.subTest(total=repr(total)):
                self.assertEqual(pc.wilson_interval(0, total), (None, None),
                                 "0 条样本没有区间可言，不能是 (0, 1)")

    def test_junk_total_is_none_not_zero(self):
        for total in (None, "abc", float("nan"), float("inf"), [], {}):
            with self.subTest(total=repr(total)):
                self.assertEqual(pc.wilson_interval(1, total), (None, None))

    def test_successes_are_clamped_into_range(self):
        self.assertEqual(pc.wilson_interval(-3, 10), pc.wilson_interval(0, 10))
        self.assertEqual(pc.wilson_interval(12, 10), pc.wilson_interval(10, 10))
        self.assertEqual(pc.wilson_interval(None, 10), pc.wilson_interval(0, 10))

    def test_interval_is_ordered_and_bounded(self):
        for successes in range(0, 11):
            with self.subTest(successes=successes):
                low, high = pc.wilson_interval(successes, 10)
                self.assertGreaterEqual(low, 0.0)
                self.assertLessEqual(high, 1.0)
                self.assertLessEqual(low, high)
                self.assertFalse(str(low).startswith("-"), "不能印出 -0.0")

    def test_bigger_sample_narrows_the_interval(self):
        small_low, small_high = pc.wilson_interval(3, 10)
        big_low, big_high = pc.wilson_interval(30, 100)
        self.assertGreater(small_high - small_low, big_high - big_low)
        self.assertLess(big_low, big_high)

    def test_result_is_rounded_to_three_places(self):
        for successes, total in ((1, 7), (17, 23), (2, 3)):
            for value in pc.wilson_interval(successes, total):
                with self.subTest(value=value):
                    self.assertEqual(value, round(value, 3))

    def test_wider_z_gives_wider_interval(self):
        low, high = pc.wilson_interval(5, 10)
        wide_low, wide_high = pc.wilson_interval(5, 10, z=2.576)
        self.assertLess(wide_low, low)
        self.assertGreater(wide_high, high)

    def test_bad_z_falls_back_to_default(self):
        self.assertEqual(pc.wilson_interval(5, 10, z=0), pc.wilson_interval(5, 10))
        self.assertEqual(pc.wilson_interval(5, 10, z=None), pc.wilson_interval(5, 10))
        self.assertEqual(pc.wilson_interval(5, 10, z="abc"), pc.wilson_interval(5, 10))

    def test_numeric_strings_are_accepted(self):
        self.assertEqual(pc.wilson_interval("5", "10"), pc.wilson_interval(5, 10))

    def test_default_z_is_95_percent(self):
        self.assertEqual(pc.WILSON_Z, 1.96)
        self.assertEqual(pc.wilson_interval(5, 10), pc.wilson_interval(5, 10, z=1.96))


class PairCompareStatsSummarizeTest(unittest.TestCase):
    """summarize：新键追加在末尾，分子分母与一致率同一组。"""

    def test_new_keys_are_appended_after_legacy_keys(self):
        keys = list(pc.summarize([]))
        self.assertEqual(keys[:len(LEGACY_SUMMARY_KEYS)], LEGACY_SUMMARY_KEYS,
                         "既有键序不能动")
        self.assertEqual(keys[len(LEGACY_SUMMARY_KEYS):],
                         ["agreement_ci", "action_confusion"])

    def test_empty_input_has_zero_valued_stats(self):
        summary = pc.summarize([])
        self.assertEqual(summary["agreement_ci"], {"low": None, "high": None})
        self.assertEqual(summary["action_confusion"], {})

    def test_ci_uses_comparable_denominator(self):
        pairs = [
            _pair("买入", "买入"),   # 可比且一致
            _pair("买入", "卖出"),   # 可比但不一致
            _pair(None, "持有"),     # 不可比：不进分母
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["with_both"], 2)
        self.assertEqual(summary["agreement_ci"],
                         dict(zip(("low", "high"), pc.wilson_interval(1, 2))))
        self.assertNotEqual(summary["agreement_ci"]["low"],
                            pc.wilson_interval(1, 3)[0],
                            "不可比的条目不能被算进分母")

    def test_ci_is_none_when_nothing_comparable(self):
        summary = pc.summarize([_pair(None, "持有")])
        self.assertIsNone(summary["agreement_ci"]["low"])
        self.assertIsNone(summary["agreement_ci"]["high"])

    def test_ci_matches_rate_for_perfect_agreement(self):
        summary = pc.summarize([_pair("买入", "买入")] * 10)
        self.assertEqual(summary["agreement_rate"], 1.0)
        self.assertEqual(summary["agreement_ci"], {"low": 0.722, "high": 1.0})

    def test_confusion_key_direction_is_deep_then_fast(self):
        pairs = [
            _pair("买入", "持有"),
            _pair("买入", "持有"),
            _pair("持有", "持有"),
            _pair("买入", "买入"),
        ]
        summary = pc.summarize(pairs)
        self.assertEqual(summary["action_confusion"], {
            "买入|买入": 1,   # 深度买入 / 快速买入
            "持有|买入": 2,   # 深度持有 / 快速买入
            "持有|持有": 1,
        })

    def test_confusion_keys_are_lexicographically_sorted(self):
        confusion = pc.summarize([
            _pair("卖出", "买入"), _pair("买入", "持有"),
            _pair("持有", "卖出"), _pair("买入", "卖出"),
        ])["action_confusion"]
        self.assertEqual(list(confusion), sorted(confusion))
        self.assertIn("买入|卖出", confusion, "深度买入 / 快速卖出")

    def test_confusion_skips_incomparable_rows(self):
        summary = pc.summarize([
            _pair(None, "持有"),
            pc.pair_record("600519", "2026-11-20", TimeoutError("超时"), _side("买入")),
        ])
        self.assertEqual(summary["with_both"], 0)
        self.assertEqual(summary["action_confusion"], {})

    def test_confusion_total_equals_comparable_count(self):
        pairs = [_pair("买入", "持有"), _pair("卖出", "卖出"),
                 _pair(None, "买入"), _pair("持有", "持有")]
        summary = pc.summarize(pairs)
        self.assertEqual(sum(summary["action_confusion"].values()),
                         summary["with_both"])
        for count in summary["action_confusion"].values():
            self.assertIsInstance(count, int)
            self.assertNotIsInstance(count, bool)


class PairCompareStatsFormatTest(unittest.TestCase):
    """format_table：两行新内容的位置、文案、宽度与上限。"""

    def test_two_new_lines_sit_right_after_the_rate_line(self):
        lines = pc.format_table(pc.summarize([_pair("买入", "买入")]))
        self.assertEqual(len(lines), 6, "\n".join(lines))
        self.assertIn("配对 1 条（可比 1 条）", lines[0])
        self.assertIn("动作一致", lines[1])
        self.assertTrue(lines[2].startswith("一致率 95% 区间："), lines[2])
        self.assertTrue(lines[3].startswith("动作混淆："), lines[3])
        self.assertIn("平均置信度差", lines[4])
        self.assertTrue(lines[5].startswith("动作矩阵："), lines[5])

    def test_interval_line_renders_range_and_sample_size(self):
        line = pc.format_table(pc.summarize([_pair("买入", "买入")] * 10))[2]
        self.assertIn("0.72 – 1.00（n=10）", line)

    def test_interval_line_renders_na_without_comparable_rows(self):
        summary = pc.summarize([_pair(None, "持有")])
        self.assertEqual(pc.format_table(summary)[2], "一致率 95% 区间：n/a（可比 0 条）")

    def test_confusion_line_orders_by_count_desc(self):
        summary = pc.summarize([
            _pair("买入", "持有"), _pair("买入", "持有"), _pair("买入", "持有"),
            _pair("持有", "持有"),
        ])
        line = pc.format_table(summary)[3]
        self.assertLess(line.index("持有|买入 3"), line.index("持有|持有 1"),
                        "计数多的组排在前面")

    def test_confusion_line_breaks_ties_by_key(self):
        summary = pc.summarize([
            _pair("持有", "持有"), _pair("买入", "持有"), _pair("买入", "买入"),
        ])
        line = pc.format_table(summary)[3]
        positions = [line.index(key) for key in ("买入|买入", "持有|买入", "持有|持有")]
        self.assertEqual(positions, sorted(positions), line)

    def test_confusion_line_caps_at_five_groups(self):
        pairs = []
        for count, (fast, deep) in zip(range(7, 0, -1),
                                       [("买入", "买入"), ("买入", "持有"), ("买入", "卖出"),
                                        ("持有", "买入"), ("持有", "持有"), ("持有", "卖出"),
                                        ("卖出", "买入")]):
            pairs.extend([_pair(fast, deep)] * count)
        line = pc.format_table(pc.summarize(pairs))[3]
        self.assertEqual(line.count("|"), pc.MAX_CONFUSION_ITEMS, line)
        self.assertIn("… 等 2 组", line, "7 组只列 5 组，剩下 2 组要折起来")

    def test_confusion_line_is_wu_when_no_comparable_pair(self):
        line = pc.format_table(pc.summarize([_pair(None, "持有")]))[3]
        self.assertEqual(line, "动作混淆：无")

    def test_every_line_fits_100_columns_with_long_action_names(self):
        long_action = "买入" * 40
        summary = pc.summarize([_pair(long_action, "持有"), _pair(long_action, "买入")] * 5)
        lines = pc.format_table(summary)
        self.assertEqual(len(lines), 6)
        for line in lines:
            self.assertLessEqual(_width(line), 100, f"超宽：{line}")

    def test_every_line_fits_with_absurd_confusion_keys(self):
        summary = pc.summarize([_pair("买入", "买入")])
        summary["action_confusion"] = {f"{'持有' * 30}|{'卖出' * 30}": 9,
                                      "持有|买入": 1}
        for line in pc.format_table(summary):
            self.assertLessEqual(_width(line), 100, f"超宽：{line}")

    def test_garbage_stats_do_not_raise(self):
        summary = pc.summarize([_pair("买入", "买入")])
        for junk in (None, [], 42, "n/a", {"low": "x"}, {}):
            with self.subTest(junk=repr(junk)):
                summary["agreement_ci"] = junk
                summary["action_confusion"] = junk
                lines = pc.format_table(summary)
                self.assertEqual(len(lines), 6)
                for line in lines:
                    self.assertLessEqual(_width(line), 100, f"超宽：{line}")

    def test_empty_summary_keeps_the_old_four_lines(self):
        lines = pc.format_table(pc.summarize([]))
        self.assertEqual(len(lines), 4, "0 条样本不许平白多出两行")
        self.assertIn("配对 0 条（可比 0 条）", lines[0])
        self.assertIn("无样本", lines[2])
        self.assertIn("无", lines[3])

    def test_legacy_partial_summary_keeps_the_old_four_lines(self):
        lines = pc.format_table({"pairs": 3})
        self.assertEqual(len(lines), 4)
        self.assertIn("配对 3 条", lines[0])


class PairCompareStatsBackCompatTest(unittest.TestCase):
    """逐字节对拍：没有配对行时，输出必须与 HEAD 版本完全一致。"""

    @classmethod
    def setUpClass(cls):
        try:
            done = subprocess.run(
                ["git", "show", "HEAD:{}".format(HEAD_REL_PATH)],
                cwd=str(REPO_ROOT), capture_output=True, text=True,
                encoding="utf-8", timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:  # git 不可用就跳过
            raise unittest.SkipTest("读不到 git：{}".format(exc))
        if done.returncode != 0 or not done.stdout.strip():
            raise unittest.SkipTest("HEAD 里没有旧版模块：{}".format(done.stderr[:200]))

        cls._tmp = tempfile.TemporaryDirectory()
        path = Path(cls._tmp.name) / "pair_compare_head.py"
        path.write_text(done.stdout, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("pair_compare_head_copy", path)
        cls.old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.old)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_empty_summary_output_is_byte_identical(self):
        self.assertEqual(pc.format_table(pc.summarize([])),
                         self.old.format_table(self.old.summarize([])))

    def test_legacy_inputs_are_byte_identical(self):
        for value in (None, {}, [], 42, "summary", {"pairs": 3},
                      {"pairs": 0, "with_both": 0}, {"pairs": 2, "with_both": 0}):
            with self.subTest(value=repr(value)):
                self.assertEqual(pc.format_table(value), self.old.format_table(value))

    def test_old_summary_dict_passed_to_new_format_table_is_identical(self):
        old_summary = self.old.summarize([
            self.old.pair_record("600519", "2026-11-20",
                                 {"action": None}, {"action": "持有"}),
        ])
        self.assertEqual(pc.format_table(old_summary),
                         self.old.format_table(old_summary))


class PairCompareStatsPurityTest(unittest.TestCase):
    """硬约束：纯标准库，且 engine 不许反向依赖 CLI。"""

    def setUp(self):
        self.source = Path(pc.__file__).read_text(encoding="utf-8")

    def test_no_third_party_numeric_libraries(self):
        imports = [line.strip() for line in self.source.splitlines()
                   if line.strip().startswith(("import ", "from "))]
        for forbidden in ("numpy", "scipy", "pandas", "statsmodels"):
            for line in imports:
                self.assertNotIn(forbidden, line, f"不许依赖 {forbidden}：{line}")

    def test_engine_does_not_import_the_cli(self):
        for forbidden in ("deep_paired", "backend.scripts", "backend.storage"):
            self.assertNotIn(forbidden, self.source,
                             f"依赖方向只能是 CLI → engine，不能出现 {forbidden}")

    def test_stats_api_is_exported(self):
        for name in ("wilson_interval", "WILSON_Z", "MAX_CONFUSION_ITEMS"):
            self.assertTrue(hasattr(pc, name), f"缺 {name}")
            self.assertIn(name, pc.__all__, f"{name} 该进 __all__")
        self.assertEqual(pc.MAX_CONFUSION_ITEMS, 5)
        self.assertEqual(pc.WILSON_DIGITS, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
