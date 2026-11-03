"""落库候选 dict 必须原样带上数据可用性两键（qbot_evaluable / data_gap）。

背景：选股结果 DataFrame 已写回 `qbot_evaluable`（False = 本轮因 K 线不足没有
真正复核）与 `data_gap`（缺的是什么，当前为 "bars"）。但「DataFrame → 落库候选
dict」是一段白名单构造（`_build_screening_doc`），少写一行这两键就会从
`/api/screening` 里静默消失 —— 页面于是把「没数据」显示成正常结果。

这里钉住四件事（每条都只断言契约，不耦合资金分配的具体数值）：
1. 显式 `qbot_evaluable=False` / `data_gap="bars"` 的行，构造后两键原样保留，
   并且通过 `get_latest_screening` 原样返回给前端；
2. 旧快照没有这两列 → 输出 True / None（升级不能把存量结果打成「没数据」）；
3. NaN / 空串 / "nan" 被归一成 None，且 `qbot_evaluable` 仍是 True；
4. `qbot_evaluable=False` 不改变候选 dict 的其余字段（只断言存在性与等值，
   `can_buy` / `buyable` 的取值属于资金分配口径，不在这里钉）。
"""

import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import (
    _build_screening_doc,
    _candidate_gap_fields,
)


def _frame(rows) -> pd.DataFrame:
    """最小行情表：只保留候选 dict 会读到的列，按需覆盖两列数据可用性。"""
    base = {
        "name": "测试标的",
        "_itype": "stock",
        "price": 10.0,
        "pct_chg": 1.0,
        "amount": 2_000_000_000.0,
        "score": 0.6,
        "qbot_strategy_score": 0.65,
    }
    records = []
    for extra in rows:
        item = dict(base)
        item.update(extra)
        records.append(item)
    return pd.DataFrame(records)


def _doc(rows) -> dict:
    """与 run_screening 落库前同一构造点：DataFrame → candidates 列表。"""
    df = _frame(rows)
    return _build_screening_doc(df, list(df["code"]), "sim")


class _FakeColl:
    def __init__(self, doc):
        self._doc = doc

    def find_one(self, *a, **kw):
        return self._doc


class _FakeDB:
    def __init__(self, doc):
        self._doc = doc

    def __getitem__(self, name):
        return _FakeColl(self._doc)


class ExplicitGapFieldsTest(unittest.TestCase):
    def test_false_and_bars_survive_candidate_construction(self):
        """显式 False/"bars" 必须原样进候选 dict（不能因白名单构造丢掉）。"""
        doc = _doc([{"code": "600000", "qbot_evaluable": False, "data_gap": "bars"}])
        cand = doc["candidates"][0]
        self.assertIsInstance(cand["qbot_evaluable"], bool)
        self.assertFalse(cand["qbot_evaluable"])
        self.assertEqual(cand["data_gap"], "bars")
        # False 的只数要进 summary，页面才知道「为什么候选变少了」
        self.assertEqual(doc["summary"]["qbot_unevaluable"], 1)

    def test_api_returns_the_same_values(self):
        """读库接口不能二次丢字段：API 返回的候选要与落库的一致。"""
        doc = _doc([{"code": "600000", "qbot_evaluable": False, "data_gap": "bars"}])
        with mock.patch("backend.db.get_db", return_value=_FakeDB(doc)), \
                mock.patch.object(screener, "_current_cash", return_value=(None, None)):
            result = screener.get_latest_screening("sim")
        cand = result["candidates"][0]
        self.assertFalse(cand["qbot_evaluable"])
        self.assertEqual(cand["data_gap"], "bars")
        self.assertEqual(result["summary"]["qbot_unevaluable"], 1)


class OldSnapshotCompatTest(unittest.TestCase):
    def test_missing_columns_default_to_true_none(self):
        """旧快照没有这两列：按 True / None 兼容，不把存量结果打成不可评估。"""
        doc = _doc([{"code": "600001"}])  # 不含 qbot_evaluable / data_gap
        cand = doc["candidates"][0]
        self.assertIs(cand["qbot_evaluable"], True)
        self.assertIsNone(cand["data_gap"])
        self.assertEqual(doc["summary"]["qbot_unevaluable"], 0)


class NormalizationTest(unittest.TestCase):
    def test_nan_blank_and_nan_string_become_none(self):
        """NaN / 空串 / 字符串 "nan" 统一归一成 None；qbot_evaluable 仍为 True。"""
        doc = _doc([
            {"code": "600002", "qbot_evaluable": float("nan"), "data_gap": float("nan")},
            {"code": "600003", "qbot_evaluable": None, "data_gap": ""},
            {"code": "600004", "qbot_evaluable": True, "data_gap": "nan"},
            {"code": "600005", "qbot_evaluable": True, "data_gap": "   "},
            {"code": "600006", "qbot_evaluable": True, "data_gap": "bars"},
        ])
        by_code = {c["code"]: c for c in doc["candidates"]}
        for code in ("600002", "600003", "600004", "600005"):
            self.assertTrue(by_code[code]["qbot_evaluable"], code)
            self.assertIsNone(by_code[code]["data_gap"], code)
        self.assertEqual(by_code["600006"]["data_gap"], "bars")

        # 纯函数本身也是同一口径（构造点就是调它）
        self.assertEqual(
            _candidate_gap_fields({"qbot_evaluable": float("nan"), "data_gap": ""}),
            {"qbot_evaluable": True, "data_gap": None},
        )


class SchemaStabilityTest(unittest.TestCase):
    def test_unevaluable_flag_does_not_drop_other_fields(self):
        """qbot_evaluable=False 只影响可评估性，不改变候选 dict 的其余字段。"""
        doc = _doc([
            {"code": "600007", "qbot_evaluable": False, "data_gap": "bars"},
            {"code": "600008", "qbot_evaluable": True, "data_gap": None},
        ])
        bad, good = doc["candidates"][0], doc["candidates"][1]
        # 同一套白名单构造：两边键集合必须一致（缺一列会两边一起缺）
        self.assertEqual(set(bad), set(good))
        for key in ("code", "name", "price", "pct_chg", "amount", "score",
                    "qbot_strategy_score", "qbot_factor_coverage",
                    "recommend_amount", "recommend_quantity", "can_buy",
                    "recommend_reason", "detail", "buyable",
                    "qbot_evaluable", "data_gap"):
            self.assertIn(key, bad)
        # 只比较与数据可用性无关、且两只标的取值相同的既有字段，
        # 不断言 can_buy / buyable 的取值（那是资金分配口径，不在这里钉）
        for key in ("price", "pct_chg", "amount", "score",
                    "qbot_strategy_score", "qbot_factor_coverage"):
            self.assertEqual(bad[key], good[key], key)


if __name__ == "__main__":
    unittest.main(verbosity=2)
