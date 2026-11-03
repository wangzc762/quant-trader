"""`evaluate_symbol` 的进程内 TTL 缓存（backend/engine/qbot_strategies.py）。

背景：一次「AI 分析」里，选股先算一遍 7 个因子，分析链路又原样算一遍；回测同一天
也会被多轮任务反复调用同一批标的。结果只由 (代码, 口径, 日期) 决定，同一进程内
没有理由算两次。

这组用例锁住四件事：
1. 同参数两次只计算 1 次，且每次拿到的都是独立副本 —— 调用方就地改 dict 不能污染缓存；
2. `as_of_date` 不同必须各算一遍（回测按天重放，拿错一天就是偷看未来）；
3. `clear_eval_cache()` 之后必须重算；
4. TTL 归零 / 为负后同参数必须重算（缓存必须真的会过期，而不是只写不失效）。
"""
import copy
import unittest
from unittest import mock

from backend.engine import qbot_strategies as qs

_DEFAULT_PAYLOAD = {
    "score": 0.6,
    "summary": "均线/EMA 给出偏多信号",
    "signals": [{"name": "均线/EMA", "vote": 1.0, "value": 1.0, "desc": "x"}],
    "coverage": 1.0,
    "missing_factors": [],
    "optional_missing": [],
    "model_extensions": list(qs.MODEL_STRATEGIES),
}


class EvaluateSymbolCacheTest(unittest.TestCase):
    """缓存键 = (6 位代码, 口径, 日期)，命中返回深拷贝。"""

    def setUp(self):
        qs.clear_eval_cache()
        self.addCleanup(qs.clear_eval_cache)
        self.addCleanup(setattr, qs, "_EVAL_CACHE_TTL", qs._EVAL_CACHE_TTL)

    def _patch_uncached(self) -> list:
        """把未缓存实现替换成计数器桩，返回它收到的调用参数列表。"""
        calls = []

        def stub(code, instrument_type=None, *, as_of_date=None):
            calls.append((code, instrument_type, as_of_date))
            return copy.deepcopy(_DEFAULT_PAYLOAD)

        p = mock.patch.object(qs, "_evaluate_symbol_uncached", side_effect=stub)
        p.start()
        self.addCleanup(p.stop)
        return calls

    def test_same_args_computed_once_and_each_caller_gets_a_copy(self):
        calls = self._patch_uncached()

        first = qs.evaluate_symbol("600000")
        second = qs.evaluate_symbol("600000")

        self.assertEqual(len(calls), 1, "同参数第二次必须是缓存命中，不能再算一遍")
        self.assertEqual(first, second)
        self.assertIsNot(first, second, "两次调用不能返回同一个 dict 对象")

        # 就地改「命中」拿到的那份：缓存里那份必须毫发无损
        second["score"] = -1.0
        second["signals"].append({"name": "伪造的信号", "vote": 0.0})
        second["missing_factors"].append("Aroon趋势")
        third = qs.evaluate_symbol("600000")
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(third["score"], 0.6)
        self.assertEqual([s["name"] for s in third["signals"]], ["均线/EMA"])
        self.assertEqual(third["missing_factors"], [])

        # 首次（未命中）返回的那份同样不能反过来把缓存改脏
        first["signals"].clear()
        fourth = qs.evaluate_symbol("600000")
        self.assertEqual([s["name"] for s in fourth["signals"]], ["均线/EMA"])

    def test_different_as_of_date_recomputes(self):
        calls = self._patch_uncached()

        qs.evaluate_symbol("600000", as_of_date="2026-07-30")
        qs.evaluate_symbol("600000", as_of_date="2026-07-31")

        self.assertEqual(len(calls), 2, "不同日期不能用同一份缓存")
        self.assertEqual([c[2] for c in calls], ["2026-07-30", "2026-07-31"])

    def test_clear_eval_cache_forces_recompute(self):
        calls = self._patch_uncached()

        qs.evaluate_symbol("600000")
        qs.clear_eval_cache()
        qs.evaluate_symbol("600000")

        self.assertEqual(len(calls), 2, "clear_eval_cache() 之后必须重算")

    def test_zero_or_negative_ttl_expires_immediately(self):
        calls = self._patch_uncached()

        qs.evaluate_symbol("600000")
        with mock.patch.object(qs, "_EVAL_CACHE_TTL", 0.0):
            qs.evaluate_symbol("600000")
        with mock.patch.object(qs, "_EVAL_CACHE_TTL", -1.0):
            qs.evaluate_symbol("600000")

        self.assertEqual(len(calls), 3, "TTL 归零/为负时缓存条目必须已经失效")

    def test_code_is_normalized_and_instrument_type_separates_entries(self):
        calls = self._patch_uncached()

        qs.evaluate_symbol("600000.SH")
        qs.evaluate_symbol("600000")
        self.assertEqual(len(calls), 1, "600000.SH 与 600000 是同一个标的，应共用缓存")

        qs.evaluate_symbol("600000", "etf_broad")
        self.assertEqual(len(calls), 2, "同一代码的不同口径必须分开算")

    def test_cache_is_bounded_and_evicted_entries_recompute(self):
        """回测按「代码×日期」铺开会攒到十万条，必须有硬上限。"""
        calls = self._patch_uncached()
        with mock.patch.object(qs, "_EVAL_CACHE_MAX", 3):
            for code in ("600001", "600002", "600003", "600004"):
                qs.evaluate_symbol(code)
            self.assertLessEqual(len(qs._EVAL_CACHE), 3, "条目数不得超过上限")

            # 被淘汰的标的必须重新计算，而不是返回一份「幽灵缓存」
            before = len(calls)
            qs.evaluate_symbol("600001")
            self.assertEqual(len(calls), before + 1)

    def test_overflow_clears_but_keeps_newest(self):
        """超上限时整表清空，但刚算出来的这条要留下（否则每次超限都白算一遍）。"""
        calls = self._patch_uncached()
        with mock.patch.object(qs, "_EVAL_CACHE_MAX", 2):
            qs.evaluate_symbol("600001")
            qs.evaluate_symbol("600002")
            qs.evaluate_symbol("600003")
            self.assertEqual(len(qs._EVAL_CACHE), 1, "清表后只应留下刚写入的那条")
            self.assertIn(("600003", "", ""), qs._EVAL_CACHE)

            before = len(calls)
            qs.evaluate_symbol("600003")  # 刚写入的这条应当命中
            self.assertEqual(len(calls), before)
            qs.evaluate_symbol("600001")  # 被清掉的必须重算
            self.assertEqual(len(calls), before + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
