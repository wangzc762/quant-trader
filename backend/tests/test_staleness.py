"""`backend.engine.staleness` 的纯函数契约。"""

from __future__ import annotations

import unittest

from backend.engine import staleness as st


def _row(day="2026-11-13", fresh=-1.88, stale=1.94, pool=-5.68, overlap=1):
    return {"day": day, "fresh": fresh, "stale": stale, "pool": pool,
            "overlap": overlap}


class TopCodesTest(unittest.TestCase):
    def test_sorts_by_score_desc(self):
        scores = {"a": 0.2, "b": 0.9, "c": 0.5}
        self.assertEqual(st.top_codes(scores, 3), ["b", "c", "a"])

    def test_ties_break_by_code_ascending(self):
        # 同分必须给出确定顺序，否则两次运行的日志没法逐字节比对
        scores = {"600002": 0.5, "600001": 0.5, "600003": 0.5}
        self.assertEqual(st.top_codes(scores, 3), ["600001", "600002", "600003"])

    def test_drops_garbage_scores(self):
        scores = {"a": None, "b": float("nan"), "c": float("inf"),
                  "d": True, "e": "abc", "f": 0.3}
        self.assertEqual(st.top_codes(scores, 5), ["f"])

    def test_numeric_strings_are_accepted(self):
        self.assertEqual(st.top_codes({"a": "0.4", "b": 0.2}, 2), ["a", "b"])

    def test_k_bounds(self):
        scores = {"a": 0.1, "b": 0.2}
        self.assertEqual(st.top_codes(scores, 0), [])
        self.assertEqual(st.top_codes(scores, -3), [])
        self.assertEqual(st.top_codes(scores, 10), ["b", "a"])

    def test_non_mapping_returns_empty(self):
        for bad in (None, [], "abc", 3):
            with self.subTest(bad=bad):
                self.assertEqual(st.top_codes(bad, 3), [])


class MeanTest(unittest.TestCase):
    def test_ignores_missing_and_garbage(self):
        self.assertAlmostEqual(st.mean([1.0, None, 3.0, float("nan"), True]), 2.0)

    def test_all_invalid_is_none(self):
        self.assertIsNone(st.mean([None, "x", float("inf")]))
        self.assertIsNone(st.mean([]))
        self.assertIsNone(st.mean(None))


class StalenessSummarizeTest(unittest.TestCase):
    def test_excess_and_decay(self):
        rows = [_row(fresh=-3.0, stale=-1.0, pool=-4.0),
                _row(day="2026-11-14", fresh=1.0, stale=3.0, pool=0.0)]
        summary = st.summarize(rows)
        self.assertEqual(summary["days"], 2)
        self.assertEqual(summary["usable"], 2)
        self.assertAlmostEqual(summary["fresh_mean"], -1.0)
        self.assertAlmostEqual(summary["stale_mean"], 1.0)
        self.assertAlmostEqual(summary["pool_mean"], -2.0)
        self.assertAlmostEqual(summary["fresh_excess"], 1.0)
        self.assertAlmostEqual(summary["stale_excess"], 3.0)
        self.assertAlmostEqual(summary["decay"], -2.0)
        self.assertAlmostEqual(summary["overlap_mean"], 1.0)

    def test_missing_pool_makes_excess_none_but_keeps_means(self):
        summary = st.summarize([_row(pool=None)])
        self.assertAlmostEqual(summary["fresh_mean"], -1.88)
        self.assertIsNone(summary["pool_mean"])
        self.assertIsNone(summary["fresh_excess"])

    def test_lag_zero_rows_have_no_stale(self):
        rows = [{"day": "2026-11-13", "fresh": 1.0, "stale": None,
                 "pool": -1.0, "overlap": None}]
        summary = st.summarize(rows)
        self.assertIsNone(summary["stale_mean"])
        self.assertIsNone(summary["decay"])
        self.assertAlmostEqual(summary["fresh_excess"], 2.0)

    def test_empty_rows(self):
        summary = st.summarize([])
        self.assertEqual(summary["days"], 0)
        self.assertEqual(summary["usable"], 0)
        self.assertIsNone(summary["fresh_mean"])

    def test_key_order_is_fixed(self):
        self.assertEqual(tuple(st.summarize([])), st.SUMMARY_KEYS)


class FormatReportTest(unittest.TestCase):
    def test_contains_params_and_summary(self):
        text = st.format_report(
            [_row()],
            {"end": "2026-11-24", "days": 1, "lag": 5, "horizon": 5, "k": 5,
             "codes_file": "pool.txt"},
        )
        self.assertIn("参数：end=2026-11-24", text)
        self.assertIn("codes=pool.txt", text)
        self.assertIn("汇总：天数 1（可用 1）", text)
        self.assertIn("超额 +3.80", text)      # -1.88 - (-5.68)
        self.assertIn("decay（fresh − stale）-3.82", text)

    def test_none_values_render_as_none(self):
        text = st.format_report([{"day": "2026-11-13", "fresh": None,
                                  "stale": None, "pool": None,
                                  "overlap": None}], {})
        self.assertIn("None", text)
        self.assertNotIn("nan", text.lower())

    def test_empty_rows_message(self):
        self.assertIn("没有可用的测量日", st.format_report([], {"end": "2026-11-24"}))

    def test_lines_fit_100_columns(self):
        text = st.format_report([_row()], {"end": "2026-11-24", "days": 20,
                                           "lag": 5, "horizon": 5, "k": 5})
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_deterministic(self):
        rows = [_row(), _row(day="2026-11-14", fresh=0.5, stale=None)]
        self.assertEqual(st.format_report(rows, {"k": 5}),
                         st.format_report(rows, {"k": 5}))


# ---------------------------------------------------------------------------
# 随机 K 只对照臂：stable_seed / random_control / summarize / format_report
# ---------------------------------------------------------------------------


def _control_row(day="2026-11-13", fresh=-1.88, stale=1.94, pool=-5.68,
                 overlap=1, control=-2.0):
    """带对照臂的一行；``control=None`` 表示当天没抽成（或没开对照臂）。"""
    return {"day": day, "fresh": fresh, "stale": stale, "pool": pool,
            "control": control, "overlap": overlap}


class StalenessStableSeedTest(unittest.TestCase):
    def test_same_input_twice_is_identical(self):
        # 同一份数据重跑必须抽到同一批组合，否则日志没法逐字节比对
        self.assertEqual(st.stable_seed(20261124, "2026-11-13"),
                         st.stable_seed(20261124, "2026-11-13"))

    def test_different_day_changes_seed(self):
        # 每天要抽不同组合，否则「随机」对照会退化成固定的一批股票
        self.assertNotEqual(st.stable_seed(20261124, "2026-11-13"),
                            st.stable_seed(20261124, "2026-11-14"))

    def test_different_seed_changes_value(self):
        # 换种子应当换一批组合，否则 seed 参数形同虚设
        self.assertNotEqual(st.stable_seed(1, "2026-11-13"),
                            st.stable_seed(2, "2026-11-13"))

    def test_seed_and_day_are_not_interchangeable(self):
        # 用 ":" 拼接两个字段，交换后必须不同，否则 seed/day 会互相串位
        self.assertNotEqual(st.stable_seed("abc", "2026-11-13"),
                            st.stable_seed("2026-11-13", "abc"))

    def test_returns_non_negative_int_within_64_bits(self):
        value = st.stable_seed(20261124, "2026-11-13")
        self.assertIsInstance(value, int)
        self.assertGreaterEqual(value, 0, "random.Random 不接受负种子")
        self.assertLess(value, 2 ** 64, "取 sha256 前 8 字节，最多 64 位")

    def test_string_seed_does_not_raise(self):
        # seed 直接来自命令行 / 参数文件，可能是字符串、None 或浮点
        for seed in ("abc", "", None, 0, 3.5):
            with self.subTest(seed=seed):
                value = st.stable_seed(seed, "2026-11-13")
                self.assertIsInstance(value, int)
                self.assertGreaterEqual(value, 0)

    def test_matches_sha256_prefix_constant(self):
        # 11850112682803828624 = sha256("abc:2026-11-13") 前 8 字节的大端整数。
        # 写成硬编码常量是为了锁住「换进程 / 换 PYTHONHASHSEED 也是同一个种子」，
        # 用 hash() 的实现过不了这一条。
        self.assertEqual(st.stable_seed("abc", "2026-11-13"), 11850112682803828624)


class StalenessRandomControlTest(unittest.TestCase):
    def test_draws_non_positive_returns_none(self):
        returns = {"c%d" % i: float(i) for i in range(10)}
        for draws in (0, -1, -20, None):
            with self.subTest(draws=draws):
                self.assertEqual(st.random_control(returns, 3, draws=draws, seed=1),
                                 (None, None))

    def test_none_and_empty_mapping_return_none(self):
        self.assertEqual(st.random_control(None, 5), (None, None))
        self.assertEqual(st.random_control({}, 5), (None, None))

    def test_non_mapping_returns_none(self):
        # 调用方可能把 None / 列表 / 字符串 / 数字直接传进来
        for bad in ([], "abc", 3):
            with self.subTest(bad=bad):
                self.assertEqual(st.random_control(bad, 5, draws=5, seed=1),
                                 (None, None))

    def test_k_non_positive_returns_none(self):
        returns = {"a": 1.0, "b": 2.0, "c": 3.0}
        for k in (0, -3, None):
            with self.subTest(k=k):
                self.assertEqual(st.random_control(returns, k, draws=5, seed=1),
                                 (None, None))

    def test_fewer_codes_than_k_uses_whole_pool(self):
        # 池子比 K 还小时只能全取，没有「随机」可言，sd 必须是 None
        self.assertEqual(st.random_control({"a": 1.0, "b": 3.0}, 5, draws=20, seed=7),
                         (2.0, None))

    def test_exactly_k_codes_uses_whole_pool(self):
        # len(池) == k：也只有一种组合，sd 仍为 None
        self.assertEqual(st.random_control({"a": 1.0, "b": 3.0}, 2, draws=7, seed=0),
                         (2.0, None))

    def test_garbage_values_are_filtered(self):
        # 只有 1.0 / 2.0 / 3.0 是有效收益；None/bool/NaN/inf/字符串都不算
        dirty = {"a": None, "b": True, "c": float("nan"), "d": float("inf"),
                 "e": "x", "f": 1.0, "g": 2.0, "h": 3.0}
        clean = {"f": 1.0, "g": 2.0, "h": 3.0}
        self.assertEqual(st.random_control(dirty, 2, draws=20, seed=0),
                         st.random_control(clean, 2, draws=20, seed=0))
        # 若把 True 当成 1.0 收下，池子会变成 [1.0, 2.0] 两个值、均值不再是 2.0
        self.assertEqual(st.random_control({"a": True, "b": 2.0}, 2, draws=5, seed=0),
                         (2.0, None))

    def test_same_seed_is_bit_identical(self):
        # 逐位相同（不是近似）：日志/回测要靠它复现
        returns = {"c%02d" % i: float(i) for i in range(10)}
        first = st.random_control(returns, 3, draws=5, seed=42)
        second = st.random_control(returns, 3, draws=5, seed=42)
        self.assertEqual(first, second)
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[1], second[1])

    def test_different_seeds_differ(self):
        returns = {"c%02d" % i: float(i) for i in range(10)}
        self.assertNotEqual(st.random_control(returns, 3, draws=5, seed=1),
                            st.random_control(returns, 3, draws=5, seed=2))

    def test_insertion_order_does_not_matter(self):
        # 抽样前按代码排序；否则 dict 构造顺序会改变抽样结果，回测不可复现
        ordered = {"c%02d" % i: float(i) for i in range(10)}
        shuffled = dict(reversed(list(ordered.items())))
        self.assertEqual(st.random_control(ordered, 3, draws=5, seed=1),
                         st.random_control(shuffled, 3, draws=5, seed=1))

    def test_sd_is_non_negative(self):
        returns = {"c%02d" % i: float(i) for i in range(10)}
        for draws in (2, 5, 20):
            with self.subTest(draws=draws):
                average, sd = st.random_control(returns, 3, draws=draws, seed=3)
                self.assertIsNotNone(average)
                self.assertIsNotNone(sd)
                self.assertGreaterEqual(sd, 0.0, "样本 sd 是平方根，不可能为负")

    def test_single_draw_has_no_sd(self):
        # 只抽一次算不出样本 sd，必须返回 None 而不是 0.0（0.0 会被当成「很稳」）
        returns = {"c%02d" % i: float(i) for i in range(10)}
        average, sd = st.random_control(returns, 3, draws=1, seed=1)
        self.assertIsNotNone(average)
        self.assertIsNone(sd)

    def test_large_sample_tracks_pool_mean(self):
        # 随机 K 只的期望等于全池均值。这里故意让「按代码排序后的前 5 只」全是
        # -2.0：一个永远取前 K 只的有偏实现会给出 -2.0（偏离全池 1.6+），过不了。
        returns = {}
        for i in range(100):
            if i < 5:
                returns["c%03d" % i] = -2.0
            else:
                returns["c%03d" % i] = ((i * 7) % 21 - 10) / 10.0
        pool_mean = st.mean(returns.values())
        average, sd = st.random_control(returns, 5, draws=200, seed=20261124)
        self.assertIsNotNone(average)
        self.assertIsNotNone(sd)
        self.assertLess(abs(average - pool_mean), 0.5,
                        f"随机均值 {average} 偏离全池均值 {pool_mean} 超过 0.5，抽样可能有偏")


class StalenessControlSummaryTest(unittest.TestCase):
    def test_control_summary_keys_contract(self):
        # 这两个键的名字/顺序是给下游脚本读的，改了就破坏兼容
        self.assertEqual(st.CONTROL_SUMMARY_KEYS,
                         ("control_mean", "fresh_vs_control"))

    def test_no_control_rows_keep_nine_keys_and_order(self):
        # 没开对照臂时输出必须与旧版逐字节一致：键集和顺序都不能变
        summary = st.summarize([_row(), _row(day="2026-11-14", fresh=1.0)])
        self.assertEqual(tuple(summary), st.SUMMARY_KEYS)
        self.assertEqual(len(summary), 9)

    def test_control_rows_append_two_keys(self):
        summary = st.summarize([
            _control_row(control=-2.0),
            _control_row(day="2026-11-14", fresh=1.0, stale=None,
                         pool=-4.0, overlap=3, control=-4.0),
        ])
        self.assertEqual(tuple(summary), st.SUMMARY_KEYS + st.CONTROL_SUMMARY_KEYS)
        self.assertAlmostEqual(summary["control_mean"], -3.0)
        # fresh_vs_control 必须就是 fresh_mean − control_mean，不能另算一份
        self.assertEqual(summary["fresh_vs_control"],
                         summary["fresh_mean"] - summary["control_mean"])
        self.assertAlmostEqual(summary["fresh_vs_control"], 2.56)

    def test_control_mean_skips_missing_days(self):
        # 某天没抽成（None）时只对有效的对照值取均值，天数/可用数不受影响
        summary = st.summarize([_control_row(control=None),
                                _control_row(day="2026-11-14", control=4.0),
                                _control_row(day="2026-11-15", control=2.0)])
        self.assertEqual(summary["days"], 3)
        self.assertAlmostEqual(summary["control_mean"], 3.0)
        self.assertAlmostEqual(summary["fresh_vs_control"], -1.88 - 3.0)

    def test_all_invalid_control_adds_nothing(self):
        # 全 None / NaN / inf / bool / 字符串 = 实际没有对照臂，键集必须回到 9 个
        for bad in (None, float("nan"), float("inf"), True, "x", ""):
            with self.subTest(control=bad):
                summary = st.summarize([_control_row(control=bad)])
                self.assertEqual(tuple(summary), st.SUMMARY_KEYS)


class StalenessControlReportTest(unittest.TestCase):
    def _rows(self):
        return [_control_row(control=-2.0),
                _control_row(day="2026-11-14", fresh=1.0, stale=None,
                             pool=-4.0, overlap=3, control=-4.0)]

    def test_no_control_report_has_no_control_column(self):
        # 没开对照臂时报表与旧版完全一致：没有 control 列、没有对照那行
        rows = [_row(), _row(day="2026-11-14", fresh=1.0, stale=None,
                             pool=-4.0, overlap=3)]
        text = st.format_report(rows, {"end": "2026-11-24", "days": 2, "lag": 5,
                                       "horizon": 5, "k": 5})
        self.assertNotIn("control", text)
        self.assertEqual(len(text.splitlines()), 7,
                         "标题+参数+表头+2 行数据+2 行汇总 = 7 行")

    def test_control_report_adds_column_and_line(self):
        text = st.format_report(self._rows(), {"end": "2026-11-24", "days": 2,
                                               "lag": 5, "horizon": 5, "k": 5})
        lines = text.splitlines()
        self.assertEqual(len(lines), 8, "有对照时多一行「随机对照」")
        self.assertIn("control", lines[2])
        self.assertIn("随机对照", lines[-1])

    def test_control_column_renders_per_day_value(self):
        lines = st.format_report(self._rows(), {"k": 5}).splitlines()
        self.assertIn("-2.00", lines[3], lines[3])
        self.assertIn("-4.00", lines[4], lines[4])

    def test_control_summary_line_values(self):
        # control 均值 -3.00，fresh 均值 -0.44 => +2.56
        text = st.format_report(self._rows(), {"k": 5})
        self.assertIn("随机对照 -3.00（2 天）=> fresh 相对随机 +2.56（逐日配对 2 天）", text)

    def test_control_param_renders_draws_and_seed(self):
        # 参数行要能自证「这次报告用的是哪种对照、抽了几次、种子是多少」
        text = st.format_report(self._rows(), {"control": "random5",
                                               "control_draws": 20,
                                               "control_seed": 20261124})
        self.assertIn("control=random5×20", text)
        self.assertIn("seed=20261124", text)

    def test_control_none_param_is_not_rendered(self):
        # control=none / "" / 缺省 都表示没开对照臂，参数行不能多出 control=
        for params in ({"control": "none"}, {"control": ""}, {}):
            with self.subTest(params=params):
                self.assertNotIn("control=", st.format_report([_row()], params))

    def test_control_rows_render_column_without_param(self):
        # 有没有 control 列由「行里有没有 control」决定，与参数行无关
        text = st.format_report(self._rows(), {})
        self.assertIn("control", text.splitlines()[2])
        self.assertNotIn("control=", text)

    def test_control_lines_fit_100_columns(self):
        text = st.format_report(self._rows(), {"end": "2026-11-24", "days": 20,
                                               "lag": 5, "horizon": 5, "k": 5,
                                               "control": "random5",
                                               "control_draws": 20,
                                               "control_seed": 20261124})
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)


if __name__ == "__main__":
    unittest.main()
