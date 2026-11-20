"""``backend/research/holding_cost.py`` 的单元测试。

全部用假行情 + 假筛选文档，不连 Mongo、不读真库、不依赖系统日期；
``series_for`` 就是普通 dict 的 ``.get``。TestCase 类名统一
``HoldingCost*``，避免触发 ``backend/tests/test_suite_integrity.py`` 的
跨模块重名检查。
"""
from __future__ import annotations

import unittest

from backend.research import holding_cost as hc

DAYS = (
    "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
    "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13",
    "2026-11-16", "2026-11-17", "2026-11-18",
)

# 3 天 × 3 只票用的固定行情（13 个交易日，够 10 日周期走完）。
AAA = [200, 210, 220, 230, 240, 250, 260, 270, 280, 290, 300, 310, 320]
BBB = [90, 93, 96, 99, 102, 105, 108, 111, 114, 117, 120, 123, 126]
CCC = [40, 38, 36, 34, 32, 30, 28, 26, 24, 22, 20, 18, 16]
INDEX = [4000, 4050, 4100, 4150, 4200, 4250, 4300, 4350, 4400, 4450,
         4500, 4550, 4600]

TOP_CODES = ("AAA", "BBB", "CCC")
AFFORDABLE_CODES = ("BBB", "CCC")  # AAA 一手 2 万，超过 5 万 × 20% 的上限


def _pct(later: float, now: float) -> float:
    """按定义算单笔前向收益（百分数，取整到 6 位，与模块同口径）。"""
    return round((later / now - 1.0) * 100.0, 6)


def _mean(values) -> float:
    return sum(values) / len(values)


def _series(values) -> dict:
    """把收盘价列表按 ``DAYS`` 前 N 天铺成 ``{date: close}``。"""
    assert len(values) <= len(DAYS)
    return {day: float(value) for day, value in zip(DAYS, values)}


def _doc(day, *rows) -> dict:
    return {
        "date": day,
        "candidates": [{"code": code, "score": score} for code, score in rows],
    }


def _daily(prices, codes, entry: int, horizon: int) -> float:
    """当日组合收益：入选标的的等权均值。"""
    return _mean([_pct(prices[code][entry + horizon], prices[code][entry])
                  for code in codes])


def _group(mean, win, n) -> dict:
    return {"mean": mean, "win": win, "n": n}


def _market() -> dict:
    """3 天 × 3 只票：AAA 贵且涨（买不起），BBB 中价，CCC 便宜且跌。"""
    return {
        "AAA": _series(AAA),
        "BBB": _series(BBB),
        "CCC": _series(CCC),
        hc.INDEX_CODE: _series(INDEX),
    }


def _documents(days=DAYS[:3], rows=(("AAA", 0.94), ("BBB", 0.82),
                                    ("CCC", 0.61))) -> list[dict]:
    return [_doc(day, *rows) for day in days]


def _empty_payload() -> dict:
    return {
        "days": 0,
        "affordable_days": 0,
        "horizons": {
            horizon: {
                "affordable": _group(None, None, 0),
                "top": _group(None, None, 0),
                "index": _group(None, None, 0),
            }
            for horizon in (1, 5, 10)
        },
    }


class HoldingCostPickAffordableTest(unittest.TestCase):
    """``pick_affordable``：排序、一手门槛、缺价、候选不足。"""

    def test_orders_by_score_descending_and_keeps_top_n(self):
        candidates = [{"code": f"S{i}", "score": score} for i, score in
                      enumerate([0.5, 0.9, 0.7, 0.3, 0.8, 0.95])]
        picked = hc.pick_affordable(candidates, lambda code: 10.0, cap=1e9)
        # 降序前 5：S5 .95 / S1 .9 / S4 .8 / S2 .7 / S0 .5；S3 .3 被 TOP_N 挤掉
        self.assertEqual([row["code"] for row in picked],
                         ["S5", "S1", "S4", "S2", "S0"])
        self.assertEqual([row["score"] for row in picked],
                         [0.95, 0.9, 0.8, 0.7, 0.5])
        self.assertEqual(set(picked[0]), {"code", "score"})

    def test_exact_cap_boundary_counts_as_affordable(self):
        candidates = [{"code": "EDGE", "score": 0.9},
                      {"code": "OVER", "score": 0.8},
                      {"code": "CHEAP", "score": 0.7}]
        prices = {"EDGE": 100.0, "OVER": 100.01, "CHEAP": 99.99}
        picked = hc.pick_affordable(candidates, prices.get, cap=10000.0)
        # 100 × 100 = 10000 恰好等于上限 → 买得起；10001 > 10000 → 买不起
        self.assertEqual([row["code"] for row in picked], ["EDGE", "CHEAP"])

    def test_missing_bad_or_raising_price_is_dropped(self):
        values = {"NONE": None, "ZERO": 0.0, "NAN": float("nan"),
                  "BOOM": 12.0, "OK": 10.0}

        def price_of(code):
            if code == "BOOM":
                raise RuntimeError("取价失败")
            return values[code]

        candidates = [{"code": code, "score": 0.9 - index * 0.01}
                      for index, code in enumerate(values)]
        picked = hc.pick_affordable(candidates, price_of, cap=1000)
        self.assertEqual([row["code"] for row in picked], ["OK"])

    def test_fewer_candidates_than_top_n_returns_all(self):
        candidates = [{"code": "A", "score": 0.2}, {"code": "B", "score": 0.3}]
        picked = hc.pick_affordable(candidates, lambda code: 5.0, cap=1000)
        self.assertEqual([row["code"] for row in picked], ["B", "A"])

    def test_unaffordable_name_keeps_its_top_n_slot(self):
        candidates = [{"code": f"S{i}", "score": 1.0 - i / 100} for i in range(6)]
        prices = {f"S{i}": 200.0 for i in range(5)}  # 一手 2 万 > 上限 1 万
        prices["S5"] = 1.0  # 第 6 名便宜，但名额已定，不能顶上来
        picked = hc.pick_affordable(candidates, prices.get, cap=10000)
        self.assertEqual(picked, [])

    def test_equal_scores_keep_input_order(self):
        candidates = [{"code": "B", "score": 0.5},
                      {"code": "A", "score": 0.5},
                      {"code": "C", "score": 0.5}]
        picked = hc.pick_affordable(candidates, lambda code: 1.0, cap=1000)
        self.assertEqual([row["code"] for row in picked], ["B", "A", "C"])

    def test_dirty_candidates_never_raise(self):
        empty_generator = (row for row in [])
        for bad in (None, [], "ABC", 42, empty_generator,
                    {"code": "A", "score": 0.9}):
            self.assertEqual(
                hc.pick_affordable(bad, lambda code: 10.0, cap=1000), [])
        rows = [
            None, "A", 3,
            {"code": None, "score": 0.9},
            {"code": "", "score": 0.9},
            {"code": "A"},
            {"code": "B", "score": "abc"},
            {"code": "C", "score": None},
            {"code": "D", "score": True},
            {"score": 0.9},
        ]
        self.assertEqual(hc.pick_affordable(rows, lambda code: 1.0, cap=1000), [])
        # 数值文本的 score 认（落库偶尔会写成 "0.8"），"abc" 不认
        numeric_text = [{"code": "TXT", "score": "0.8"}]
        picked = hc.pick_affordable(numeric_text, lambda code: 1.0, cap=1000)
        self.assertEqual(picked, [{"code": "TXT", "score": 0.8}])
        # price_of 不可调用 → 一只都买不起，但不炸
        self.assertEqual(
            hc.pick_affordable([{"code": "A", "score": 0.9}], None, cap=1000), [])


class HoldingCostSummarizeTest(unittest.TestCase):
    """``summarize``：三周期口径、买得起 vs 前 N、缺数据、脏输入。"""

    def test_three_horizons_are_hand_checkable(self):
        result = hc.summarize(_documents(), _market().get, cash=50000)
        self.assertEqual(result["days"], 3)
        self.assertEqual(result["affordable_days"], 3)
        self.assertEqual(sorted(result["horizons"]), [1, 5, 10])

        expected = {
            1: {"affordable": -1.02, "top": 0.91, "index": 1.23},
            5: {"affordable": -5.11, "top": 4.54, "index": 6.17},
            10: {"affordable": -10.22, "top": 9.08, "index": 12.35},
        }
        prices = {"AAA": AAA, "BBB": BBB, "CCC": CCC}
        for horizon in (1, 5, 10):
            group = result["horizons"][horizon]
            top = _mean([_daily(prices, TOP_CODES, entry, horizon)
                         for entry in (0, 1, 2)])
            affordable = _mean([_daily(prices, AFFORDABLE_CODES, entry, horizon)
                                for entry in (0, 1, 2)])
            index = _mean([_pct(INDEX[entry + horizon], INDEX[entry])
                           for entry in (0, 1, 2)])
            self.assertEqual(group["top"],
                             _group(round(top, 2), 100.0, 3))
            self.assertEqual(group["affordable"],
                             _group(round(affordable, 2), 0.0, 3))
            self.assertEqual(group["index"],
                             _group(round(index, 2), 100.0, 3))
            self.assertEqual(group["top"]["mean"], expected[horizon]["top"])
            self.assertEqual(group["affordable"]["mean"],
                             expected[horizon]["affordable"])
            self.assertEqual(group["index"]["mean"],
                             expected[horizon]["index"])

    def test_affordable_basket_differs_from_top_n(self):
        result = hc.summarize(_documents(), _market().get, cash=50000)
        for horizon in (1, 5, 10):
            group = result["horizons"][horizon]
            # 贵票 AAA 涨得最好但买不起；便宜的 CCC 一路跌 → 两组符号相反
            self.assertLess(group["affordable"]["mean"], 0.0)
            self.assertGreater(group["top"]["mean"], 0.0)
        self.assertEqual(result["horizons"][1]["affordable"]["win"], 0.0)
        self.assertEqual(result["horizons"][1]["top"]["win"], 100.0)

    def test_horizon_longer_than_remaining_days_is_dropped(self):
        prices = {"A": _series([10, 11, 12, 13, 14, 15, 16])}  # 只有 7 天
        documents = [_doc(day, ("A", 0.9)) for day in DAYS[:3]]
        result = hc.summarize(documents, prices.get, cash=100000)
        self.assertEqual(result["horizons"][1]["top"]["n"], 3)
        # 第 3 天（11-04）往后只剩 4 个交易日 → 5 日周期少一条观测
        self.assertEqual(result["horizons"][5]["top"]["n"], 2)
        self.assertEqual(result["horizons"][5]["top"]["mean"],
                         round(_mean([_pct(15, 10), _pct(16, 11)]), 2))
        # 10 日周期一条都走不完 → n=0、mean=None（不是 0）
        self.assertEqual(result["horizons"][10]["top"], _group(None, None, 0))
        self.assertEqual(result["horizons"][10]["affordable"],
                         _group(None, None, 0))

    def test_missing_index_leaves_stock_groups_intact(self):
        market = _market()
        del market[hc.INDEX_CODE]
        result = hc.summarize(_documents(), market.get, cash=50000)
        for horizon in (1, 5, 10):
            self.assertEqual(result["horizons"][horizon]["index"],
                             _group(None, None, 0))
            self.assertEqual(result["horizons"][horizon]["top"]["n"], 3)
            self.assertIsNotNone(result["horizons"][horizon]["top"]["mean"])
            self.assertEqual(result["horizons"][horizon]["affordable"]["n"], 3)

    def test_index_uses_its_own_series(self):
        prices = {
            "A": _series([100, 100, 100, 100]),
            hc.INDEX_CODE: _series([4000, 4400, 4840, 5324]),
        }
        documents = [_doc(DAYS[0], ("A", 0.9)), _doc(DAYS[1], ("A", 0.9))]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        self.assertEqual(result["horizons"][1]["index"],
                         _group(10.0, 100.0, 2))
        # 个股全是 0%，指数是 10% —— 指数没有拿个股平均冒充
        self.assertEqual(result["horizons"][1]["top"], _group(0.0, 0.0, 2))

    def test_portfolio_mean_is_mean_of_daily_means(self):
        prices = {
            "S1": _series([100, 110, 110]),
            "S2": _series([10, 10, 10]),
            "S3": _series([10, 10, 10]),
        }
        documents = [
            _doc(DAYS[0], ("S1", 0.9)),
            _doc(DAYS[1], ("S1", 0.9), ("S2", 0.8), ("S3", 0.7)),
        ]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        # 两天的组合收益是 +10% 与 0% → 均值 5%；
        # 若把所有个股收益混在一起平均会得到 2.5%
        self.assertEqual(result["horizons"][1]["top"], _group(5.0, 50.0, 2))

    def test_win_is_share_of_positive_days_in_percent(self):
        prices = {"A": _series([100, 110, 104.5, 104.5])}
        documents = [_doc(day, ("A", 0.9)) for day in DAYS[:3]]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        # +10% / -5% / 0% → 均值 1.67%，胜率 1/3 = 33.3%（0% 不算赢）
        self.assertEqual(result["horizons"][1]["top"], _group(1.67, 33.3, 3))

    def test_cash_cap_boundary_uses_cap_ratio(self):
        prices = {
            "EDGE": _series([200, 200, 200]),
            "OVER": _series([200.01, 200.01, 200.01]),
        }
        # 10 万 × 20% = 2 万；EDGE 一手 20000 恰好等于上限 → 买得起
        edge = hc.summarize([_doc(DAYS[0], ("EDGE", 0.9))], prices.get,
                            cash=100000, horizons=(1,))
        self.assertEqual(edge["affordable_days"], 1)
        self.assertEqual(edge["horizons"][1]["affordable"],
                         _group(_pct(200, 200), 0.0, 1))
        over = hc.summarize([_doc(DAYS[0], ("OVER", 0.9))], prices.get,
                            cash=100000, horizons=(1,))
        self.assertEqual(over["affordable_days"], 0)
        self.assertEqual(over["horizons"][1]["affordable"], _group(None, None, 0))
        # cash 缺失 / 非法 → 一只都买不起，但 days 照常
        broke = hc.summarize([_doc(DAYS[0], ("EDGE", 0.9))], prices.get,
                             horizons=(1,))
        self.assertEqual(broke["days"], 1)
        self.assertEqual(broke["affordable_days"], 0)

    def test_empty_documents_returns_zero_shape(self):
        expected = _empty_payload()
        for empty in ([], (), None, "abc", 42, {"date": DAYS[0]}):
            self.assertEqual(hc.summarize(empty, lambda code: {}, cash=50000),
                             expected)

    def test_dirty_documents_never_raise(self):
        prices = {"A": _series([10, 11, 12, 13])}
        dirty = [
            None,
            "not a document",
            42,
            {"date": None, "candidates": [{"code": "A", "score": 0.9}]},
            {"date": "2026/11/02", "candidates": [{"code": "A", "score": 0.9}]},
            {"date": "2026-02-30", "candidates": [{"code": "A", "score": 0.9}]},
            {"date": 20261102, "candidates": [{"code": "A", "score": 0.9}]},
            {"date": DAYS[0], "candidates": None},
            {"date": DAYS[0], "candidates": "A"},
            {"date": DAYS[0], "candidates": {"code": "A", "score": 0.9}},
            {"date": DAYS[0],
             "candidates": [None, "A", 3, {"code": ""}, {"code": "A"}]},
            {"date": DAYS[1], "candidates": [{"code": "A", "score": "abc"}]},
        ]
        result = hc.summarize(dirty, prices.get, cash=50000)
        self.assertEqual(result["days"], 0)
        self.assertEqual(result["affordable_days"], 0)
        self.assertEqual(result, _empty_payload())
        # 脏文档不影响后面一份正常文档；第一份没有可用候选也不排除同日后一份
        mixed = dirty + [_doc(DAYS[1], ("A", 0.9))]
        mixed_result = hc.summarize(mixed, prices.get, cash=50000,
                                    horizons=(1,))
        self.assertEqual(mixed_result["days"], 1)
        self.assertEqual(mixed_result["affordable_days"], 1)
        self.assertEqual(mixed_result["horizons"][1]["top"]["n"], 1)

    def test_duplicate_date_keeps_first_document(self):
        prices = {
            "FIRST": _series([10, 11, 12]),
            "SECOND": _series([10, 20, 30]),
            hc.INDEX_CODE: _series([100, 100, 100]),
        }
        documents = [
            _doc(DAYS[0], ("FIRST", 0.9)),
            _doc(DAYS[0], ("SECOND", 0.8)),
        ]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        self.assertEqual(result["days"], 1)
        # 用到 FIRST（+10%）而不是 SECOND（+100%）
        self.assertEqual(result["horizons"][1]["top"], _group(10.0, 100.0, 1))

    def test_series_for_errors_count_as_missing_data(self):
        def boom(code):
            raise RuntimeError("数据库炸了")

        documents = [_doc(DAYS[0], ("A", 0.9))]
        result = hc.summarize(documents, boom, cash=50000)
        self.assertEqual(result["days"], 1)
        self.assertEqual(result["affordable_days"], 0)
        self.assertEqual(result, {
            "days": 1,
            "affordable_days": 0,
            "horizons": {
                horizon: {
                    "affordable": _group(None, None, 0),
                    "top": _group(None, None, 0),
                    "index": _group(None, None, 0),
                }
                for horizon in (1, 5, 10)
            },
        })
        # series_for 不可调用同样不炸
        self.assertEqual(
            hc.summarize(documents, None, cash=50000)["horizons"][1]["top"],
            _group(None, None, 0))

    def test_horizons_are_normalised_and_keys_are_int(self):
        prices = {"A": _series([10, 11, 12, 13, 14, 15, 16])}
        documents = [_doc(DAYS[0], ("A", 0.9))]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=[5, 1, 5, "3", 0, -2, 1.5])
        self.assertEqual(list(result["horizons"]), [1, 3, 5])
        for key in result["horizons"]:
            self.assertIsInstance(key, int)
        single = hc.summarize(documents, prices.get, cash=100000, horizons=5)
        self.assertEqual(list(single["horizons"]), [5])
        self.assertEqual(list(hc.summarize(documents, prices.get,
                                           cash=100000,
                                           horizons=())["horizons"]), [])

    def test_datetime_text_date_is_truncated(self):
        prices = {"A": _series([10, 11, 12])}
        documents = [{"date": "2026-11-02T15:00:00",
                      "candidates": [{"code": "A", "score": 0.9}]}]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        self.assertEqual(result["days"], 1)
        self.assertEqual(result["horizons"][1]["top"], _group(10.0, 100.0, 1))

    def test_forward_return_skips_missing_trading_days(self):
        # 行情缺 11-03：1 日周期用「之后第一个可用交易日」11-04 的收盘
        prices = {"A": {DAYS[0]: 10.0, DAYS[2]: 12.0, DAYS[3]: 13.0}}
        documents = [_doc(DAYS[0], ("A", 0.9)),
                     _doc(DAYS[1], ("A", 0.9))]
        result = hc.summarize(documents, prices.get, cash=100000,
                              horizons=(1,))
        self.assertEqual(result["days"], 2)
        # 11-02 → 11-04：+20%；11-03 没有入场价 → 该日不算可买、也没有观测
        self.assertEqual(result["horizons"][1]["top"], _group(20.0, 100.0, 1))
        self.assertEqual(result["affordable_days"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
