"""价格可用性守卫：行情「有代码、没有价格」必须显式降级，不能伪装成 no_candidates。

2026-11-23（周一，交易日）实盘事故：`_fetch_spot_data()` 返回 2995 条（平时
5213）「有代码、没有价格」的快照，第一道门槛「价格有效」把 2995 条全部刷成 0
→ filtered.empty → 落库 result_status=no_candidates。下游只会把这个词读成
「市场今天没有票达标」：pre_market_real 状态 skipped、日报 succeeded，整件事
完全静默 —— 一个状态码同时承载了「市场没有票」和「行情快照坏了」两种语义。

`run_screening` 现在的契约：
1. 价格整列不可用（全 None/NaN/0/负数/非数值，或 price 列缺失）→ 记 error、
   等 1.5s、重试一次，重试结果替换 df；
2. 重试仍不可用 → 落 result_status="degraded" 的文档（message 含「重试」）、
   再记一条 error、返回 []（return_result=True 时返回该 doc），且 **不抛异常**
   （抛异常会把盘前任务变成 failed，而这里要的是「成功但显式降级」）；
3. 价格可用 → 行为与改动前一致：`_fetch_spot_data` 只调 1 次、不 sleep、
   不产生 degraded 文档。
4. 多轮批次（`run_multi_round_screening`）里，若最终没有候选且至少一轮 degraded，
   聚合文档也必须是 degraded，message 说明「N 轮中有 M 轮行情异常」，不得退化成
   no_candidates（否则体检只看最终文档就又会静默一天）。

全程不连 MongoDB/MySQL/行情源：数据库、账户、成交额快照、宽度、告警、落库
全部打桩；正常路径的测试用「成交额全 0」让漏斗在打分之前就走到合法零候选。
"""
import unittest
from contextlib import ExitStack
from unittest import mock

import pandas as pd

from backend.engine import screener

CFG = {
    "screening": {
        "enabled": True,
        "instrument_types": ["stock"],
        "min_amount": 5e7,
        "min_pct_chg": -8.0,
        "max_pct_chg": 8.0,
        "min_volume_ratio": 1.2,
        "top_n": 3,
    }
}


def _priced_frame():
    """正常行情：3 只票价格有效。

    成交额故意全 0：这样整条路径在打分之前就走到 no_candidates，测试完全不碰
    K 线、打分、LLM、舆情 —— 但「价格有效」这道门槛确实跑过了（3 条）。
    """
    return pd.DataFrame({
        "code": ["600001", "600002", "600003"],
        "name": ["测试银行一", "测试银行二", "测试银行三"],
        "price": [10.0, 11.0, 12.0],
        "pct_chg": [1.0, 1.0, 1.0],
        "amount": [0.0, 0.0, 0.0],
    })


def _unpriced_frame():
    """2026-11-23 事故快照的形状：有代码、没有价格（price 整列 None）。"""
    frame = _priced_frame()
    frame["price"] = [None, None, None]
    return frame


def _price_column_missing_frame():
    return _priced_frame().drop(columns=["price"])


class ScreeningPriceGuardUnitTest(unittest.TestCase):
    """`_price_column_usable` 的判定口径：只有「整列废了」才算不可用。"""

    def test_none_and_empty_are_unusable(self):
        self.assertFalse(screener._price_column_usable(None))
        self.assertFalse(screener._price_column_usable(pd.DataFrame()))

    def test_missing_price_column_is_unusable(self):
        frame = pd.DataFrame({"code": ["600001"], "amount": [1e9]})
        self.assertFalse(screener._price_column_usable(frame))

    def test_all_invalid_values_are_unusable(self):
        cases = [
            [None, None, None],                       # 11-23 的形状
            [float("nan"), float("nan")],             # 整列 NaN
            [0, 0.0, "0"],                            # 整列 0
            [-1.0, -2.0],                             # 负数
            ["--", "", "abc"],                        # 非数值
            [float("inf"), float("inf")],             # _to_float 不把 inf 变 None
        ]
        for values in cases:
            frame = pd.DataFrame({"price": values})
            self.assertFalse(screener._price_column_usable(frame), values)

    def test_one_valid_price_makes_the_column_usable(self):
        frame = pd.DataFrame({"price": [None, 0.0, 12.34]})
        self.assertTrue(screener._price_column_usable(frame))

    def test_partial_damage_is_not_whole_column_damage(self):
        # 部分缺失/停牌是「价格有效」门槛的职责（逐行过滤 + gate_funnel）；
        # 守卫若也做部分判定，正常行情里一两只无价票就会触发重试与降级。
        frame = pd.DataFrame({"price": [10.0, None, 0.0]})
        self.assertTrue(screener._price_column_usable(frame))


def _guard_run(fetches, *, save=True, return_result=True, cfg=None):
    """跑一次 `run_screening`，桩掉所有外部依赖；返回 (result, saved, fetch, sleep)。

    抽成模块级函数是为了让「重试抛异常」那组用例复用它，而不是继承
    整组用例（继承会把父类 8 个用例再跑一遍）。
    """
    saved = []
    with ExitStack() as stack:
        stack.enter_context(
            mock.patch("backend.config.get_config", return_value=cfg or CFG))
        # 不连 Mongo：db=None 时 _insert_screening_doc 自己返回 None，这里照样桩掉
        stack.enter_context(mock.patch("backend.db.get_db", return_value=None))
        fetch = stack.enter_context(
            mock.patch.object(screener, "_fetch_spot_data", side_effect=fetches))
        stack.enter_context(mock.patch.object(
            screener, "_load_account_context",
            return_value=screener.AccountContext("sim", False, error="测试桩")))
        stack.enter_context(
            mock.patch.object(screener, "_save_universe_amounts", return_value=0))
        stack.enter_context(mock.patch.object(
            screener, "_backfill_amount_from_bars", side_effect=lambda df: df))
        stack.enter_context(
            mock.patch.object(screener, "_record_breadth", return_value=None))
        stack.enter_context(
            mock.patch.object(screener, "_alert_no_candidates", return_value=None))
        stack.enter_context(
            mock.patch.object(screener, "_resolve_no_candidates", return_value=None))
        stack.enter_context(mock.patch.object(
            screener, "_insert_screening_doc",
            side_effect=lambda doc, strict=False: saved.append(doc) or "id"))
        # 守卫里的等待绝不能真的睡；打桩在本模块的 `_sleep` 上，这样别的
        # 重试（Mongo/HTTP 退避）不会把 `call_count` 记进来。
        sleep = stack.enter_context(mock.patch.object(screener, "_sleep"))
        result = screener.run_screening(
            mode="sim", save=save, return_result=return_result)
    return result, saved, fetch, sleep


class ScreeningPriceGuardRetryTest(unittest.TestCase):
    """`run_screening` 的守卫：不可用 → sleep(1.5) + 重试 1 次 → 显式降级。"""

    def _run(self, fetches, *, save=True, return_result=True, cfg=None):
        return _guard_run(fetches, save=save, return_result=return_result, cfg=cfg)

    def test_retry_success_resumes_normally(self):
        result, saved, fetch, sleep = self._run([_unpriced_frame(), _priced_frame()])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        # 重试成功后继续走正常漏斗：成交额 0 砍光 → 合法零候选，不是 degraded
        self.assertEqual(result["result_status"], "no_candidates")
        self.assertEqual([d["result_status"] for d in saved], ["no_candidates"])
        self.assertEqual(saved[0]["conditions"]["gate_funnel"][0],
                         {"gate": "价格有效", "remaining": 3})

    def test_both_fetches_unpriced_degrades(self):
        with self.assertLogs(screener.logger, level="ERROR") as logs:
            result, saved, fetch, sleep = self._run(
                [_unpriced_frame(), _unpriced_frame()], return_result=False)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(result, [])
        self.assertEqual(len(saved), 1)
        doc = saved[0]
        self.assertEqual(doc["result_status"], "degraded")
        self.assertIn("重试", doc["result_message"])
        self.assertEqual(doc["candidates"], [])
        self.assertEqual(doc["analysis_type"], "single")
        self.assertEqual(doc["conditions"]["universe_rows"], 3)
        self.assertEqual(doc["conditions"]["gate_funnel"],
                         [{"gate": "价格有效", "remaining": 0}])
        self.assertEqual(doc["save_status"], "saved")
        self.assertTrue(any("价格整列不可用" in line for line in logs.output),
                        logs.output)

    def test_priced_first_fetch_never_retries(self):
        result, saved, fetch, sleep = self._run([_priced_frame()])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(sleep.call_count, 0)
        self.assertEqual(result["result_status"], "no_candidates")
        self.assertEqual([d["result_status"] for d in saved], ["no_candidates"])

    def test_missing_price_column_degrades(self):
        result, saved, fetch, _ = self._run(
            [_price_column_missing_frame(), _price_column_missing_frame()],
            return_result=False)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result, [])
        self.assertEqual(saved[0]["result_status"], "degraded")
        self.assertIn("重试", saved[0]["result_message"])

    def test_degraded_returns_doc_when_return_result(self):
        doc, saved, _, _ = self._run(
            [_unpriced_frame(), _unpriced_frame()], return_result=True)
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc["result_status"], "degraded")
        self.assertEqual(saved[0]["result_status"], "degraded")

    def test_degraded_returns_empty_list_by_default(self):
        result, saved, _, _ = self._run(
            [_unpriced_frame(), _unpriced_frame()], return_result=False)
        self.assertEqual(result, [])
        self.assertEqual(saved[0]["result_status"], "degraded")

    def test_retry_sleeps_exactly_once_for_1_5s(self):
        _, _, _, sleep = self._run([_unpriced_frame(), _priced_frame()])
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args_list, [mock.call(1.5)])

    def test_retry_returning_nothing_keeps_first_universe_rows(self):
        result, saved, fetch, _ = self._run([_unpriced_frame(), None],
                                           return_result=False)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result, [])
        doc = saved[0]
        self.assertEqual(doc["result_status"], "degraded")
        # 重试没拿到数据 ≠ 第一次没看到行：universe_rows 保留 3 条证据
        self.assertEqual(doc["conditions"]["universe_rows"], 3)


class ScreeningPriceGuardMultiRoundTest(unittest.TestCase):
    """多轮批次：只要有一轮价格降级、且最终没有候选，聚合文档必须 degraded。

    `run_screening` 本身被打桩成返回状态文档，因此这里测的是「轮次 → 聚合文档」的
    归因逻辑：degraded 计入 empty_rounds，但单独计数，最终结果不能被 no_candidates
    吞掉。
    """

    @staticmethod
    def _round_doc(status):
        return {"candidates": [], "result_status": status,
                "result_message": f"stub-{status}"}

    def _run(self, side_effect, *, rounds=3):
        saved = []
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch("backend.config.get_config", return_value=CFG))
            stack.enter_context(mock.patch("backend.db.get_db", return_value=None))
            run = stack.enter_context(
                mock.patch.object(screener, "run_screening", side_effect=side_effect))
            stack.enter_context(mock.patch.object(
                screener, "_load_account_context",
                return_value=screener.AccountContext("sim", False, error="测试桩")))
            stack.enter_context(mock.patch.object(
                screener, "_current_regime",
                return_value={"regime": "neutral", "allow_buy_broad": True}))
            for name, value in (("_get_max_position_pct", 0.2),
                                ("_get_max_stocks", 5),
                                ("_get_deploy_cash_pct", 0.5),
                                ("_get_lot_size", 100),
                                ("_get_cap_scale", 1.0)):
                stack.enter_context(
                    mock.patch.object(screener, name, return_value=value))
            stack.enter_context(mock.patch.object(
                screener, "_insert_screening_doc",
                side_effect=lambda doc, strict=False: saved.append(doc) or "id"))
            doc = screener.run_multi_round_screening(mode="sim", rounds=rounds)
        return doc, saved, run

    def test_all_rounds_degraded_is_not_no_candidates(self):
        doc, saved, run = self._run([self._round_doc("degraded")] * 3)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(doc["result_status"], "degraded")
        self.assertIn("3 轮中有 3 轮行情异常", doc["result_message"])
        self.assertEqual(doc["analysis_type"], "multi_round")
        self.assertEqual(saved[0]["result_status"], "degraded")
        self.assertEqual(saved[0]["save_status"], "saved")
        self.assertEqual(doc["conditions"]["degraded_rounds"], 3)
        self.assertEqual(doc["comparison"]["degraded_rounds"], 3)
        self.assertEqual(doc["degraded_rounds"], 3)

    def test_one_degraded_among_empty_rounds_degrades(self):
        # 旧行为：empty_rounds >= rounds 会落 no_candidates，把「行情坏」说成
        # 「市场没有票达标」—— 这正是 2026-11-23 的静默面。
        doc, _, _ = self._run([
            self._round_doc("no_candidates"),
            self._round_doc("degraded"),
            self._round_doc("no_candidates"),
        ])
        self.assertEqual(doc["result_status"], "degraded")
        self.assertIn("3 轮中有 1 轮行情异常", doc["result_message"])

    def test_mixed_degraded_and_failed_rounds_degrade(self):
        doc, _, _ = self._run([
            self._round_doc("degraded"),
            RuntimeError("行情源超时"),
            RuntimeError("行情源超时"),
        ])
        self.assertEqual(doc["result_status"], "degraded")
        self.assertIn("3 轮中有 1 轮行情异常", doc["result_message"])
        self.assertIn("2 轮失败", doc["result_message"])

    def test_all_rounds_empty_without_degradation_stays_no_candidates(self):
        doc, _, run = self._run([self._round_doc("no_candidates")] * 3)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(doc["result_status"], "no_candidates")
        self.assertIn("合法零候选", doc["result_message"])
        self.assertNotIn("degraded_rounds", doc)
        self.assertNotIn("degraded_rounds", doc["conditions"])


class ScreeningPriceGuardRetryFailureTest(unittest.TestCase):
    """重试自己炸了也别让盘前任务变 failed：按第一次快照降级。"""

    def test_retry_exception_degrades_instead_of_raising(self):
        with self.assertLogs(screener.logger, level="WARNING") as warn_logs:
            result, saved, fetch, sleep = _guard_run(
                [_unpriced_frame(), RuntimeError("行情源 DNS 失败")])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(result["result_status"], "degraded")
        # 重试失败后仍用第一次的快照计数，不能变成 0
        self.assertEqual(result["conditions"]["universe_rows"], 3)
        self.assertTrue(any("重试失败" in line for line in warn_logs.output))
        self.assertEqual([d["result_status"] for d in saved], ["degraded"])


if __name__ == "__main__":
    unittest.main()
