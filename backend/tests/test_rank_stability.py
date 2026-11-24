"""`backend.engine.rank_stability` 的行为契约：排名一致性的度量尺子。

锁的是五件事：

1. **数值口径**：Spearman 用平均秩处理并列，完全正/反相关必须精确是
   ±1.0，不是 0.9999999999 或 -0.9999999998；
2. **确定性**：Top-K 在分数并列时按代码升序取，同一份输入与 dict 插入顺序
   无关（否则同一份实验换台机器就会给出不同答案）；
3. **全函数**：bool / NaN / ±inf / 字符串 / None / 嵌套 / 非可迭代对象只被
   丢弃，绝不抛异常 —— 一条脏值不该让一整天的读数消失；
4. **汇总阈值**：三种 verdict 的边界、`days` 与 `days_usable` 的分母差异、
   rho 为 None 的日子算几天，以及 `runnable_days` 的口径（n >= 3）。
5. **阶梯口径**：`ladder()` 按 lag 升序分组，`days` 含 rho 为 None 的行、
   `usable` 只数 rho 可算的行；非法 lag（0 / 负数 / 字符串 / None / bool /
   浮点）整行跳过，被跳过的行不进任何分组。

并列秩的期望值是手算的：``xs=[1,2,2,3]`` 的秩为 ``[1,2.5,2.5,4]``，
与 ``ys`` 的 ``[1,2,3,4]`` 算 Pearson 得 ``4.5 / sqrt(4.5*5) = 3/sqrt(10)``。
"""
import math
import unittest

from backend.engine import rank_stability as rs


def _row(rho, overlap=4, n=10):
    """构造 aggregate 的最小输入行（键与 summarize 输出一致）。"""
    return {"n": n, "rho": rho, "top_overlap": overlap}


class RankStabilitySpearmanTest(unittest.TestCase):
    """秩相关的数值与容错。"""

    def test_perfect_positive_returns_one(self):
        self.assertEqual(
            rs.spearman([1, 2, 3, 4, 5], [10, 20, 30, 40, 50]), 1.0)

    def test_perfect_reverse_returns_minus_one(self):
        self.assertEqual(
            rs.spearman([1, 2, 3, 4, 5], [50, 40, 30, 20, 10]), -1.0)

    def test_ties_use_average_ranks(self):
        # xs 秩 [1, 2.5, 2.5, 4]，ys 秩 [1, 2, 3, 4]；
        # 协方差 4.5，两侧方差 4.5 / 5.0，rho = 4.5 / sqrt(22.5) = 3/sqrt(10)。
        rho = rs.spearman([1, 2, 2, 3], [10, 20, 30, 40])
        self.assertAlmostEqual(rho, 3 / math.sqrt(10), places=12)
        # 并列若被当成连续秩（1,2,3,4），结果会是 1.0，这里必须不是。
        self.assertNotAlmostEqual(rho, 1.0, places=6)

    def test_fewer_than_three_pairs_returns_none(self):
        self.assertIsNone(rs.spearman([], []))
        self.assertIsNone(rs.spearman([1, 2], [2, 1]))
        # 脏值丢掉后只剩 2 对，同样不足 3 对。
        self.assertIsNone(rs.spearman([1, 2, "3"], [1, 2, 3]))

    def test_zero_variance_returns_none(self):
        self.assertIsNone(rs.spearman([1, 1, 1, 1], [1, 2, 3, 4]))
        self.assertIsNone(rs.spearman([1, 2, 3], [7, 7, 7]))

    def test_non_finite_and_bool_are_dropped(self):
        xs = [1.0, 2.0, float("nan"), float("inf"), None, "3", True, 4.0]
        ys = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]
        # 只剩 (1,10)、(2,20)、(4,80)，严格单调 → 1.0。
        # True 若被当成 1.0，会多出 (True,70) 这一对，结果不再是 1.0。
        self.assertEqual(rs.spearman(xs, ys), 1.0)
        self.assertIsNone(
            rs.spearman([float("nan"), float("inf"), True], [1.0, 2.0, 3.0]))

    def test_bad_containers_do_not_raise(self):
        cases = [
            (None, [1.0, 2.0, 3.0]),       # 非可迭代
            (42, [1.0, 2.0, 3.0]),         # 非可迭代的数字
            ([[1.0], [2.0], [3.0]], [1.0, 2.0, 3.0]),  # 嵌套
            ("abc", "def"),                # 字符串按字符拆开，全部不可用
            ({}, {}),
        ]
        for xs, ys in cases:
            with self.subTest(xs=xs):
                self.assertIsNone(rs.spearman(xs, ys))


class RankStabilityTopOverlapTest(unittest.TestCase):
    """Top-K 重合：交集语义、并列 tie-break、k 边界。"""

    def test_intersection_of_top_k(self):
        today = {"a": 1.0, "b": 2.0, "c": 3.0, "d": 4.0}
        before = {"b": 9.0, "c": 1.0, "d": 2.0, "e": 3.0}
        # today top3 = {b,c,d}；before top3 = {b,d,e} → 交集 2。
        self.assertEqual(rs.top_overlap(today, before, 3), 2)
        # k 超过任一侧规模：两边全部代码的交集 {b,c,d} = 3。
        self.assertEqual(rs.top_overlap(today, before, 10), 3)

    def test_ties_break_by_code_ascending(self):
        today = {"d": 5.0, "c": 5.0, "b": 5.0, "a": 1.0}
        before = {"a": 2.0, "b": 1.0, "c": 0.0}
        # today 三个 5.0 并列：按代码升序取 b、c；若按插入顺序会取 d、c。
        # before top2 = a、b → 交集只有 b。
        self.assertEqual(rs.top_overlap(today, before, 2), 1)

    def test_non_positive_k_returns_zero(self):
        for k in (0, -1, -99):
            with self.subTest(k=k):
                self.assertEqual(
                    rs.top_overlap({"a": 1.0}, {"a": 1.0}, k), 0)

    def test_non_finite_and_bool_scores_ignored(self):
        today = {"a": True, "b": float("nan"), "c": 0.5, "d": "9"}
        before = {"a": 100.0, "c": 0.4, "e": 0.3}
        # today 唯一可用分数是 c=0.5。若 True 被当成 1.0，top1 会变成 a，
        # 与 before 的 top1（a）重合 1 —— 这里的 0 就是 bool 被拒的证据。
        self.assertEqual(rs.top_overlap(today, before, 1), 0)
        self.assertEqual(
            rs.top_overlap({"x": 5.0, "y": float("inf")},
                           {"x": 1.0, "z": 2.0}, 2), 1)

    def test_malformed_inputs_return_zero(self):
        cases = [
            (None, {"a": 1.0}),
            ({"a": 1.0}, None),
            ([("a", 1.0)], {"a": 1.0}),
            ("x", "y"),
            ({}, {}),
        ]
        for xs, ys in cases:
            with self.subTest(xs=xs):
                self.assertEqual(rs.top_overlap(xs, ys, 5), 0)


class RankStabilityPairwiseTest(unittest.TestCase):
    """交集配对：只留两边都有的代码，按代码升序。"""

    def test_intersection_only_and_sorted_by_code(self):
        today = {"600000": 1.0, "000001": 2.0,
                 "600519": 3.0, "300750": 4.0}
        before = {"600519": 9.0, "000001": 8.0,
                  "002415": 7.0, "600000": 6.0}
        self.assertEqual(
            rs.pairwise(today, before),
            [("000001", 2.0, 8.0),
             ("600000", 1.0, 6.0),
             ("600519", 3.0, 9.0)])

    def test_invalid_scores_and_bool_dropped(self):
        today = {"a": float("nan"), "b": 2.0, "c": True,
                 "d": float("inf"), "e": 5.0}
        before = {"a": 1.0, "b": 3.0, "c": 4.0, "d": 6.0, "e": "5"}
        # a/d 非有限、c 是 bool、e 在 before 里是字符串 → 只剩 b。
        self.assertEqual(rs.pairwise(today, before), [("b", 2.0, 3.0)])

    def test_empty_and_malformed_inputs(self):
        self.assertEqual(rs.pairwise(None, {"a": 1.0}), [])
        self.assertEqual(rs.pairwise({"a": 1.0}, None), [])
        self.assertEqual(rs.pairwise({"a": 1.0}, {"b": 1.0}), [])
        self.assertEqual(rs.pairwise("ab", "ab"), [])


class RankStabilitySummarizeTest(unittest.TestCase):
    """单日读数的键序、Top 名单与 k 边界。"""

    def test_key_set_and_order(self):
        out = rs.summarize({"a": 1.0}, {"a": 2.0})
        self.assertEqual(
            list(out),
            ["n", "rho", "top_overlap", "k", "top_today", "top_before"])
        self.assertEqual(out["n"], 1)
        self.assertIsNone(out["rho"])          # 1 对，不足 3 对
        self.assertEqual(out["top_overlap"], 1)
        self.assertEqual(out["k"], 5)
        self.assertEqual(out["top_today"], ["a"])
        self.assertEqual(out["top_before"], ["a"])

    def test_ranks_top_lists_and_overlap(self):
        today = {"b": 2.0, "a": 1.0, "c": 3.0, "d": 4.0}
        before = {"d": 1.0, "c": 2.0, "b": 3.0, "a": 4.0}
        out = rs.summarize(today, before, k=2)
        self.assertEqual(out["n"], 4)
        self.assertEqual(out["rho"], -1.0)     # 排名完全反向
        self.assertEqual(out["k"], 2)
        self.assertEqual(out["top_today"], ["d", "c"])
        self.assertEqual(out["top_before"], ["a", "b"])
        self.assertEqual(out["top_overlap"], 0)

    def test_top_lists_not_limited_to_intersection(self):
        today = {"a": 1.0, "b": 2.0, "c": 3.0, "e": 9.0}
        before = {"a": 4.0, "b": 3.0, "c": 2.0, "d": 1.0}
        out = rs.summarize(today, before, k=2)
        self.assertEqual(out["n"], 3)                  # e / d 只在一侧
        self.assertEqual(out["rho"], -1.0)
        self.assertEqual(out["top_today"], ["e", "c"])  # e 只出现在 today
        self.assertEqual(out["top_before"], ["a", "b"])
        self.assertEqual(out["top_overlap"], 0)

    def test_zero_k_drops_top_lists(self):
        out = rs.summarize({"a": 1.0, "b": 2.0},
                           {"b": 3.0, "a": 4.0}, k=0)
        self.assertEqual(out["k"], 0)
        self.assertEqual(out["n"], 2)
        self.assertEqual(out["top_today"], [])
        self.assertEqual(out["top_before"], [])
        self.assertEqual(out["top_overlap"], 0)

    def test_malformed_inputs_keep_complete_shape(self):
        self.assertEqual(rs.summarize(None, None), {
            "n": 0,
            "rho": None,
            "top_overlap": 0,
            "k": 5,
            "top_today": [],
            "top_before": [],
        })


class RankStabilityAggregateTest(unittest.TestCase):
    """多日汇总：三种 verdict、两个分母、runnable 与 below-half 口径。"""

    def test_key_set_order_and_stable(self):
        rows = [_row(0.9), _row(0.8), _row(0.7), _row(0.6), _row(0.5)]
        out = rs.aggregate(rows)
        self.assertEqual(
            list(out),
            ["days", "n_total", "rho_mean", "rho_median",
             "days_rho_below_half", "top_overlap_mean", "days_usable",
             "runnable_days", "verdict"])
        self.assertEqual(out["days"], 5)
        self.assertEqual(out["n_total"], 50)
        self.assertAlmostEqual(out["rho_mean"], 0.7, places=12)
        self.assertEqual(out["rho_median"], 0.7)
        self.assertEqual(out["days_rho_below_half"], 0)   # 0.5 不算「低于」
        self.assertEqual(out["top_overlap_mean"], 4.0)
        self.assertEqual(out["days_usable"], 5)
        self.assertEqual(out["runnable_days"], 5)
        self.assertEqual(out["verdict"], "stable")

    def test_fewer_than_five_usable_days_is_insufficient(self):
        out = rs.aggregate([_row(0.9)] * 4)
        self.assertEqual(out["days"], 4)
        self.assertEqual(out["days_usable"], 4)
        self.assertEqual(out["verdict"], "insufficient")

    def test_low_median_absolute_rho_is_unstable(self):
        rows = [_row(rho) for rho in (0.1, 0.2, 0.3, 0.4, 0.45)]
        out = rs.aggregate(rows)
        self.assertAlmostEqual(out["rho_median"], 0.3, places=12)
        self.assertEqual(out["verdict"], "unstable")

    def test_low_top_overlap_mean_is_unstable(self):
        rows = [_row(0.9, overlap) for overlap in (1, 1, 2, 2, 3)]
        out = rs.aggregate(rows)
        self.assertEqual(out["rho_median"], 0.9)
        self.assertAlmostEqual(out["top_overlap_mean"], 1.8, places=12)
        self.assertEqual(out["verdict"], "unstable")

    def test_none_rho_counts_in_days_not_usable(self):
        rows = [
            _row(0.9, n=10),
            _row(0.8, n=12),
            _row(0.7, n=8),
            _row(0.6, n=11),
            _row(None, n=9, overlap=1),
        ]
        out = rs.aggregate(rows)
        self.assertEqual(out["days"], 5)          # rho 为 None 也算一天
        self.assertEqual(out["n_total"], 50)      # 含 None 那天的 n=9
        self.assertEqual(out["days_usable"], 4)   # 但不算可用日
        self.assertEqual(out["runnable_days"], 5)  # n 都 >= 3
        self.assertAlmostEqual(out["rho_mean"], 0.75, places=12)
        self.assertAlmostEqual(out["rho_median"], 0.75, places=12)
        # rho 为 None 的行仍参与 Top-K 重合均值：(4+4+4+4+1)/5 = 3.4。
        self.assertAlmostEqual(out["top_overlap_mean"], 3.4, places=12)
        self.assertEqual(out["verdict"], "insufficient")

    def test_days_below_half_counts_negative_rho(self):
        rows = [_row(rho) for rho in (-0.9, -0.7, 0.2, 0.3, 0.8)]
        out = rs.aggregate(rows)
        # 按 rho < 0.5 计（-0.9 / -0.7 / 0.2 / 0.3 共 4 天），不是 |rho|。
        self.assertEqual(out["days_rho_below_half"], 4)
        self.assertEqual(out["verdict"], "unstable")

    def test_mixed_sign_high_absolute_median_is_unstable(self):
        rows = [_row(rho) for rho in (-0.95, -0.9, -0.1, 0.9, 0.95)]
        out = rs.aggregate(rows)
        self.assertAlmostEqual(out["rho_median"], -0.1, places=12)
        # 单日 |rho| 的中位数远高于 0.5，但方向来回翻 → 不稳定。
        self.assertEqual(out["verdict"], "unstable")

    def test_runnable_days_counts_n_at_least_three(self):
        rows = [
            _row(None, n=2, overlap=1),
            _row(None, n=3, overlap=2),
            _row(0.6, n=4, overlap=3),
            _row(0.7, n=5, overlap=4),
        ]
        out = rs.aggregate(rows)
        self.assertEqual(out["days"], 4)
        self.assertEqual(out["n_total"], 14)
        self.assertEqual(out["days_usable"], 2)   # 只有 n>=3 且零方差之外的两天
        self.assertEqual(out["runnable_days"], 3)  # n = 2 的那天不算
        self.assertAlmostEqual(out["top_overlap_mean"], 2.5, places=12)
        self.assertEqual(out["verdict"], "insufficient")

    def test_empty_rows(self):
        self.assertEqual(rs.aggregate([]), {
            "days": 0,
            "n_total": 0,
            "rho_mean": None,
            "rho_median": None,
            "days_rho_below_half": 0,
            "top_overlap_mean": None,
            "days_usable": 0,
            "runnable_days": 0,
            "verdict": "insufficient",
        })

    def test_malformed_rows_do_not_raise(self):
        rows = [
            None,
            "x",
            42,
            {"n": True, "rho": True, "top_overlap": "3"},
            {"n": -1, "rho": float("nan"), "top_overlap": -2},
            _row(0.8, n=10, overlap=4),
        ]
        out = rs.aggregate(rows)
        self.assertEqual(out["days"], 6)          # days 按行数算
        self.assertEqual(out["n_total"], 10)      # 脏 n 不计入
        self.assertEqual(out["days_usable"], 1)   # 只有最后一行有合法 rho
        self.assertEqual(out["runnable_days"], 1)
        self.assertEqual(out["days_rho_below_half"], 0)
        self.assertEqual(out["top_overlap_mean"], 4.0)
        self.assertEqual(out["verdict"], "insufficient")


def _ladder_row(lag, rho=0.5, overlap=4):
    """构造 ladder 的最小输入行：lag / rho / top_overlap（n 不参与阶梯）。"""
    return {"lag": lag, "rho": rho, "top_overlap": overlap}


class RankStabilityLadderTest(unittest.TestCase):
    """lag 阶梯：分组排序、两个分母、跳过边界与类型。"""

    def test_groups_by_lag_ascending_with_stats(self):
        # 故意打乱输入顺序：输出必须按 lag 升序，不跟插入顺序。
        rows = [
            _ladder_row(5, 0.4, 2),
            _ladder_row(1, 0.9, 5),
            _ladder_row(3, 0.6, 3),
            _ladder_row(1, 0.7, 4),
            _ladder_row(5, 0.8, 5),
            _ladder_row(3, 0.2, 1),
        ]
        out = rs.ladder(rows)
        self.assertEqual([item["lag"] for item in out], [1, 3, 5])
        self.assertEqual(
            list(out[0]),
            ["lag", "days", "usable", "rho_mean", "rho_median",
             "top_overlap_mean"])
        # 每个 lag 两行：均值 / 中位 / 重合均值都是手算的。
        expected = {
            1: (2, 2, 0.8, 0.8, 4.5),   # rho 0.9/0.7，overlap 5/4
            3: (2, 2, 0.4, 0.4, 2.0),   # rho 0.6/0.2，overlap 3/1
            5: (2, 2, 0.6, 0.6, 3.5),   # rho 0.4/0.8，overlap 2/5
        }
        for item in out:
            days, usable, mean, median, overlap = expected[item["lag"]]
            with self.subTest(lag=item["lag"]):
                self.assertEqual(item["days"], days)
                self.assertEqual(item["usable"], usable)
                self.assertAlmostEqual(item["rho_mean"], mean, places=12)
                self.assertAlmostEqual(item["rho_median"], median, places=12)
                self.assertAlmostEqual(
                    item["top_overlap_mean"], overlap, places=12)

    def test_all_none_rho_keeps_days_but_no_stats(self):
        rows = [
            _ladder_row(2, None, 3),
            _ladder_row(2, None, 1),
            _ladder_row(2, float("nan"), 5),   # NaN 也不是可用的 rho
            _ladder_row(1, 0.6, 4),
        ]
        out = rs.ladder(rows)
        self.assertEqual([item["lag"] for item in out], [1, 2])
        dead = out[1]
        self.assertEqual(dead["days"], 3)        # 三行都测了
        self.assertEqual(dead["usable"], 0)      # 但没有一行算出 rho
        self.assertIsNone(dead["rho_mean"])
        self.assertIsNone(dead["rho_median"])
        # rho 不可算不影响 Top-K 重合：(3+1+5)/3。
        self.assertAlmostEqual(dead["top_overlap_mean"], 3.0, places=12)

    def test_all_none_top_overlap_returns_none(self):
        out = rs.ladder([
            _ladder_row(1, 0.9, None),
            _ladder_row(1, 0.1, None),
        ])
        self.assertEqual(out[0]["usable"], 2)
        self.assertIsNone(out[0]["top_overlap_mean"])

    def test_empty_and_none_input_return_empty_list(self):
        for rows in ([], None, (), 42):
            with self.subTest(rows=rows):
                self.assertEqual(rs.ladder(rows), [])
        # 可迭代但元素不是 Mapping：逐行跳过，仍然不抛。
        self.assertEqual(rs.ladder(["x", 42, None]), [])

    def test_invalid_lag_rows_are_skipped(self):
        rows = [
            _ladder_row(0, 0.9, 5),
            _ladder_row(-3, 0.8, 4),
            _ladder_row("x", 0.7, 3),
            _ladder_row(None, 0.6, 2),
            _ladder_row(True, 0.5, 1),    # bool 不是 lag
            _ladder_row(5.0, 0.4, 1),     # 整值浮点也不猜成 5
            None,                          # 非 Mapping 行
            _ladder_row(2, 0.6, 3),
        ]
        out = rs.ladder(rows)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["lag"], 2)
        # 被跳过的 7 行不进任何分组，也不计入 days。
        self.assertEqual(out[0]["days"], 1)
        self.assertEqual(out[0]["usable"], 1)
        self.assertAlmostEqual(out[0]["rho_mean"], 0.6, places=12)

    def test_even_count_median_is_middle_pair_mean(self):
        # 4 个 rho：升序 0.1 / 0.3 / 0.5 / 0.9，中位 (0.3+0.5)/2 = 0.4。
        rows = [_ladder_row(1, rho) for rho in (0.9, 0.1, 0.5, 0.3)]
        item = rs.ladder(rows)[0]
        self.assertEqual(item["days"], 4)
        self.assertEqual(item["usable"], 4)
        self.assertAlmostEqual(item["rho_median"], 0.4, places=12)
        self.assertAlmostEqual(item["rho_mean"], 0.45, places=12)
        # 中位数不是「中间两行」，也不是均值。
        self.assertNotAlmostEqual(item["rho_median"], item["rho_mean"],
                                  places=6)

    def test_result_types_are_plain_python(self):
        item = rs.ladder([_ladder_row(3, 0.9, 4),
                          _ladder_row(3, 0.7, 5)])[0]
        self.assertIsInstance(item["lag"], int)
        self.assertNotIsInstance(item["lag"], bool)
        self.assertIs(type(item["lag"]), int)
        self.assertIsInstance(item["days"], int)
        self.assertIsInstance(item["usable"], int)
        self.assertIsInstance(item["rho_mean"], float)
        self.assertIsInstance(item["rho_median"], float)
        self.assertIsInstance(item["top_overlap_mean"], float)
        # 契约要的是「真正的 float」，不是 Decimal / numpy 标量。
        self.assertIs(type(item["rho_mean"]), float)
        self.assertIs(type(item["top_overlap_mean"]), float)

    def test_input_rows_are_not_mutated(self):
        rows = [_ladder_row(2, 0.5, 3), _ladder_row(1, None, None)]
        snapshot = [dict(row) for row in rows]
        rs.ladder(rows)
        self.assertEqual(rows, snapshot)


if __name__ == "__main__":
    unittest.main()
