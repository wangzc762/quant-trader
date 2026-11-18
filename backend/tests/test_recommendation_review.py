"""``backend.scripts.recommendation_review`` 的单测：纯函数 + CLI 退出码。

不连 Mongo、不读行情库、不联网：所有取数入口（``load_documents`` /
``load_index`` / ``build_bar_loader``）都在 ``_invoke()`` 里打桩，fixture 全部
是内存里的 dict 与 ``[{"date": ..., "close": ...}]`` 形状的「伪 K 线」。

类名统一 ``RecommendationReview`` 前缀 —— ``backend/tests/test_suite_integrity.py``
要求全仓库 TestCase 类名唯一，这样不会和别的模块撞名。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from backend.scripts import recommendation_review as rr

try:  # pandas 只在「真 DataFrame」那条用例里用；装不上就跳过它
    import pandas as pd
except Exception:  # pragma: no cover - 环境里一定有 pandas，兜底而已
    pd = None


# ── fixture 工具 ─────────────────────────────────────────────────────────────

def _weekdays(start: date, count: int) -> list[str]:
    """从 ``start`` 起取 ``count`` 个工作日（ISO 字符串，升序）。"""
    days: list[str] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


#: 40 个工作日：2026-06-01（周一）起，足够覆盖 20 日持有期。
DAYS = _weekdays(date(2026, 6, 1), 40)


def _frame(pairs) -> list[dict]:
    """``[(day, close), ...]`` → 伪 K 线行（形状与 ``load_bars`` 的列对齐）。"""
    return [{"date": day, "close": price} for day, price in pairs]


def _index(days=None) -> list[dict]:
    """指数伪 K 线：第 i 天收盘 100 + i，收益好算。"""
    days = days or DAYS
    return [{"date": day, "close": 100.0 + i} for i, day in enumerate(days)]


def _row(code, can_buy=True, **extra) -> dict:
    """一条候选行：键名照 ``screener.py`` 落库的形状。"""
    row = {"code": code, "can_buy": can_buy, "buyable": True,
           "regime_blocked": False, "score": 0.5}
    row.update(extra)
    return row


def _doc(day, rows, **extra) -> dict:
    """一份筛选文档：``date`` 是文档日，``candidates`` 是候选列表。"""
    doc = {"_id": f"doc-{day}", "date": day,
           "screened_at": datetime(2026, 6, 1, 8, 52), "candidates": rows}
    doc.update(extra)
    return doc


def _world():
    """一天四只候选：A/B 可买且有完整 K 线，C 完全缺 K 线，D 非可买只有入场价。

    期望（以 ``DAYS[0]`` 为文档日）：
    - A：5 日 +10%，10 日 +20%，20 日 +30%
    - B：5 日 +20%，10 日 +10%，20 日 0%
    - 可买 / 池子 5 日均为 (0.10 + 0.20) / 2 = 15%
    - 指数：5 日 +5%，10 日 +10%，20 日 +20%
    - C 计入「缺价」1 次；D 计入「未来数据不足」3 次（三个周期各一次）
    """
    days = DAYS
    docs = [_doc(days[0], [
        _row("A"),
        _row("B"),
        _row("C"),
        _row("D", can_buy=False),
    ])]
    bars = {
        "A": _frame([(days[0], 10.0), (days[5], 11.0),
                     (days[10], 12.0), (days[20], 13.0)]),
        "B": _frame([(days[0], 20.0), (days[5], 24.0),
                     (days[10], 22.0), (days[20], 20.0)]),
        "D": _frame([(days[0], 30.0)]),
    }
    return docs, bars


def _flat_world(count: int = 6):
    """``count`` 份文档，每份一只价格不变的标的（任何周期都是 0%）。"""
    flat = _frame([(day, 10.0) for day in DAYS])
    docs = [_doc(DAYS[i], [_row("AAA")]) for i in range(count)]
    return docs, {"AAA": flat}


class _Seen(dict):
    """记录打桩入口收到的关键字参数（用来验证参数透传）。"""


def _invoke(argv, *, docs=(), bars=None, index=None, documents_error=None,
            index_error=None, seen=None):
    """打桩跑一次 ``main``，返回 ``(rc, stdout, stderr)``。"""
    seen = seen if seen is not None else _Seen()

    def _load_documents(start=None, end=None, limit=None,
                        collection=rr.COLLECTION):
        seen["documents"] = {"start": start, "end": end, "limit": limit,
                             "collection": collection}
        if documents_error is not None:
            raise documents_error
        return list(docs)

    def _load_index(start=None):
        seen["index"] = {"start": start}
        if index_error is not None:
            raise index_error
        return index

    def _build_bar_loader(start=None):
        seen["loader"] = {"start": start}
        table = bars if bars is not None else {}
        return lambda code: table.get(code)

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(rr, "load_documents", _load_documents), \
            mock.patch.object(rr, "load_index", _load_index), \
            mock.patch.object(rr, "build_bar_loader", _build_bar_loader), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rr.main(argv)
    return code, out.getvalue(), err.getvalue()


def _capture(argv):
    """不打桩跑一次 ``main``（用于参数校验 / ``--help``；这些路径不碰库）。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rr.main(argv)
    return code, out.getvalue(), err.getvalue()


def _assert_within_width(case, text, limit=rr.LINE_WIDTH):
    """逐行断言显示宽度不超过 ``limit`` 列。"""
    for line in text.splitlines():
        case.assertLessEqual(rr.display_width(line), limit, f"超宽：{line!r}")


# ── 文本工具 ────────────────────────────────────────────────────────────────

class RecommendationReviewTextTest(unittest.TestCase):
    """显示宽度、百分比渲染、文档日归一化。"""

    def test_display_width_counts_wide_chars(self):
        self.assertEqual(rr.display_width("abc"), 3)
        self.assertEqual(rr.display_width("审计"), 4)
        self.assertEqual(rr.display_width("a审"), 3)
        self.assertEqual(rr.display_width(""), 0)
        self.assertEqual(rr.display_width(12), 2)

    def test_pct_and_cell_render_missing_values(self):
        self.assertEqual(rr._pct(None), "n/a")
        self.assertEqual(rr._pct(0.0123), "+1.23")
        self.assertEqual(rr._pct(-0.5, digits=1), "-50.0")
        self.assertEqual(rr._ret_cell({"ret": None, "n": 0}), "n/a")
        self.assertEqual(rr._ret_cell({"ret": 0.01, "n": 3}), "+1.00(3)")
        self.assertEqual(rr._ret_cell({"ret": 0.01, "n": 3},
                                      with_count=False), "+1.00")

    def test_round_normalizes_negative_zero(self):
        self.assertFalse(str(rr._round(-0.0000001)).startswith("-"))
        self.assertEqual(str(rr._round(-0.0000001)), "0.0")
        self.assertIsNone(rr._round(None))

    def test_doc_day_falls_back_to_screened_at(self):
        self.assertEqual(rr._doc_day({"date": "2026-06-25"}), "2026-06-25")
        self.assertEqual(rr._doc_day({"date": "坏日期",
                                      "screened_at": datetime(2026, 6, 2, 8, 52)}),
                         "2026-06-02")
        self.assertEqual(rr._doc_day({"screened_at": date(2026, 6, 3)}), "2026-06-03")
        self.assertIsNone(rr._doc_day({}))
        self.assertIsNone(rr._doc_day({"date": 20260625}))


# ── forward_return ──────────────────────────────────────────────────────────

class RecommendationReviewForwardReturnTest(unittest.TestCase):
    """``forward_return`` 的下标 / 边界 / 坏值行为。"""

    def test_basic_math(self):
        closes = [100.0, 110.0, 121.0]
        self.assertAlmostEqual(rr.forward_return(closes, 0, 1), 0.10)
        self.assertAlmostEqual(rr.forward_return(closes, 0, 2), 0.21)
        self.assertAlmostEqual(rr.forward_return(closes, 1, 1), 0.10)
        self.assertEqual(rr.forward_return([5.0, 5.0], 0, 1), 0.0)

    def test_rejects_out_of_range_indices(self):
        closes = [10.0, 11.0, 12.0]
        self.assertIsNone(rr.forward_return(closes, 0, 3))    # 出场 = 第 3 根不存在
        self.assertIsNone(rr.forward_return(closes, 0, 9))    # n 远超序列
        self.assertIsNone(rr.forward_return(closes, 3, 1))    # entry 越界
        self.assertIsNone(rr.forward_return(closes, 2, 1))    # 最后一根没有未来
        self.assertIsNone(rr.forward_return(closes, -1, 1))   # 负下标
        self.assertIsNone(rr.forward_return(closes, 0, 0))    # n 必须 >= 1
        self.assertIsNone(rr.forward_return(closes, 0, -5))
        self.assertIsNone(rr.forward_return([], 0, 1))

    def test_rejects_non_numeric_and_nan(self):
        self.assertIsNone(rr.forward_return([10.0, float("nan")], 0, 1))
        self.assertIsNone(rr.forward_return([float("nan"), 10.0], 0, 1))
        self.assertIsNone(rr.forward_return([10.0, None], 0, 1))
        self.assertIsNone(rr.forward_return([0.0, 10.0], 0, 1))    # 除以 0
        self.assertIsNone(rr.forward_return([10.0, -1.0], 0, 1))   # 负价
        self.assertIsNone(rr.forward_return([10.0, "x"], 0, 1))
        self.assertIsNone(rr.forward_return([10.0, 11.0], "abc", 1))
        self.assertIsNone(rr.forward_return([10.0, 11.0], True, 1))  # 布尔不是下标
        self.assertIsNone(rr.forward_return(None, 0, 1))
        # 数字字符串按宽容口径接受（JSON 往返后下标可能变成字符串）
        self.assertAlmostEqual(rr.forward_return([10.0, 11.0], "0", 1), 0.1)


# ── horizons 解析 ───────────────────────────────────────────────────────────

class RecommendationReviewHorizonTest(unittest.TestCase):
    """``--horizons`` 的严格解析与内部宽容归一。"""

    def test_parse_accepts_and_normalizes(self):
        self.assertEqual(rr.parse_horizons("5,10,20"), [5, 10, 20])
        self.assertEqual(rr.parse_horizons("20,5,10,5"), [5, 10, 20])
        self.assertEqual(rr.parse_horizons(" 3 "), [3])
        self.assertEqual(rr.parse_horizons([10, 5]), [5, 10])
        self.assertEqual(rr.parse_horizons((1,)), [1])

    def test_parse_rejects_invalid(self):
        for bad in ("0", "-5", "5,x", "", "5,,10", ",", "5,,", None, object()):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rr.parse_horizons(bad)

    def test_normalize_is_lenient(self):
        self.assertEqual(rr._normalize_horizons("5,10,x,0"), [5, 10])
        self.assertEqual(rr._normalize_horizons([7, None, -1, "8"]), [7, 8])
        self.assertEqual(rr._normalize_horizons(None), [])
        self.assertEqual(rr._normalize_horizons(""), [])


# ── K 线形状归一 ────────────────────────────────────────────────────────────

class RecommendationReviewSeriesTest(unittest.TestCase):
    """``_series`` 认哪些输入、怎么排序、空输入怎么处理。"""

    def test_rows_are_sorted_and_bad_dates_dropped(self):
        rows = [("2026-06-03", 3.0), ("2026-06-01", 1.0), ("坏日期", 9.0),
                ("2026-06-02", 2.0)]
        dates, closes = rr._series([{"date": d, "close": c} for d, c in rows])
        self.assertEqual(dates, ["2026-06-01", "2026-06-02", "2026-06-03"])
        self.assertEqual(closes, [1.0, 2.0, 3.0])
        self.assertEqual(rr._series([("2026-06-02", 2.0), ("2026-06-01", 1.0)])[0],
                         ["2026-06-01", "2026-06-02"])

    def test_none_and_junk_are_none(self):
        self.assertIsNone(rr._series(None))
        self.assertIsNone(rr._series([]))
        self.assertIsNone(rr._series([{"date": "坏日期", "close": 1.0}]))
        self.assertIsNone(rr._series("2026-06-01"))
        self.assertIsNone(rr._series(42))

    def test_row_without_close_keeps_date_but_has_no_price(self):
        # 缺价的行不能把日期从交易日历里抹掉，否则「第 n 个交易日」会整体错位。
        dates, closes = rr._series([{"date": DAYS[0]}])
        self.assertEqual(dates, [DAYS[0]])
        self.assertEqual(closes, [None])

    @unittest.skipIf(pd is None, "pandas 不可用")
    def test_dataframe_is_supported(self):
        frame = pd.DataFrame(_frame([(DAYS[1], 2.0), (DAYS[0], 1.0)]))
        dates, closes = rr._series(frame)
        self.assertEqual(dates, [DAYS[0], DAYS[1]])
        self.assertEqual(closes, [1.0, 2.0])

        self.assertIsNone(rr._series(pd.DataFrame({"date": [], "close": []})))
        self.assertIsNone(rr._series(pd.DataFrame({"date": [DAYS[0]]})))
        self.assertIsNone(rr._series(pd.DataFrame({"close": [1.0]})))


# ── review_documents ────────────────────────────────────────────────────────

class RecommendationReviewReviewDocumentsTest(unittest.TestCase):
    """逐日复盘的收益、跳过计数、同日去重。"""

    def test_matches_hand_computed_returns(self):
        docs, bars = _world()
        result = rr.review_documents(docs, bars, _index(), [5, 10, 20])
        self.assertEqual(set(result), {"rows", "skipped"})
        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        self.assertEqual(row["day"], DAYS[0])
        self.assertEqual(row["candidates"], 4)
        self.assertEqual(row["can_buy"], 3)          # A/B/C 都标了可买
        self.assertEqual(row["buyable"], 4)
        self.assertEqual(row["regime_blocked"], 0)

        can_buy, pool, index = (row["groups"][key] for key in rr.GROUP_KEYS)
        self.assertAlmostEqual(can_buy[5]["ret"], 0.15)
        self.assertAlmostEqual(can_buy[10]["ret"], 0.15)
        self.assertAlmostEqual(can_buy[20]["ret"], 0.15)
        self.assertEqual(can_buy[5]["n"], 2)
        self.assertAlmostEqual(pool[5]["ret"], 0.15)
        self.assertAlmostEqual(pool[20]["ret"], 0.15)
        self.assertEqual(pool[5]["n"], 2)            # D 没有 5 日后价格，不算进来
        self.assertAlmostEqual(index[5]["ret"], 0.05)
        self.assertAlmostEqual(index[10]["ret"], 0.10)
        self.assertAlmostEqual(index[20]["ret"], 0.20)
        self.assertEqual(index[5]["n"], 1)
        self.assertEqual(set(result["skipped"]), set(rr.SKIP_KEYS))

    def test_skips_missing_entry_price(self):
        docs, bars = _world()
        skipped = rr.review_documents(docs, bars, _index(), [5])["skipped"]
        self.assertEqual(skipped["missing_price"], 1)   # C 完全没 K 线
        self.assertEqual(skipped["no_candidates"], 0)
        self.assertEqual(skipped["not_trading_day"], 0)

    def test_skips_short_future(self):
        docs, bars = _world()
        skipped = rr.review_documents(docs, bars, _index(), [5, 10, 20])["skipped"]
        self.assertEqual(skipped["short_future"], 3)    # D × 三个周期

    def test_short_calendar_yields_no_returns(self):
        # 日历只有 8 天，20 日周期的出场日不存在 → 未来数据不足，不是 0 收益。
        short = DAYS[:8]
        docs = [_doc(short[0], [_row("A")])]
        bars = {"A": _frame([(day, 10.0 + i) for i, day in enumerate(short)])}
        result = rr.review_documents(docs, bars, _index(short), [20])
        row = result["rows"][0]
        self.assertIsNone(row["groups"]["can_buy"][20]["ret"])
        self.assertIsNone(row["groups"]["pool"][20]["ret"])
        self.assertEqual(row["groups"]["pool"][20]["n"], 0)
        self.assertEqual(result["skipped"]["short_future"], 1)
        self.assertIsNone(row["groups"]["index"][20]["ret"])     # 指数同样不够长

    def test_dedupes_same_day_keeping_last(self):
        docs = [
            _doc(DAYS[0], [_row("MISSING")]),          # 先到的那份被丢掉
            _doc(DAYS[0], [_row("A")]),
        ]
        _, bars = _world()
        result = rr.review_documents(docs, bars, _index(), [5])
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["candidates"], 1)
        self.assertEqual(result["skipped"]["missing_price"], 0)

    def test_counts_off_calendar_and_empty_documents(self):
        docs = [
            {"date": "2026-06-06", "candidates": [_row("A")]},   # 周六，不在日历
            {"candidates": [_row("A")]},                          # 没有日期
            _doc(DAYS[1], []),                                    # 空候选池
            "不是文档",
        ]
        result = rr.review_documents(docs, {}, _index(), [5])
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["skipped"]["not_trading_day"], 1)
        self.assertEqual(result["skipped"]["no_date"], 2)     # 无日期的 dict + 字符串
        self.assertEqual(result["skipped"]["no_candidates"], 1)

    def test_missing_index_returns_nothing(self):
        docs, bars = _world()
        for index in (None, [], "x"):
            with self.subTest(index=index):
                result = rr.review_documents(docs, bars, index, [5])
                self.assertEqual(result["rows"], [])
                self.assertEqual(result["skipped"]["missing_price"], 0)

    def test_empty_horizons_returns_no_rows(self):
        docs, bars = _world()
        result = rr.review_documents(docs, bars, _index(), [])
        self.assertEqual(result["rows"], [])

    def test_bars_may_be_callable_and_raise(self):
        docs = [_doc(DAYS[0], [_row("A"), _row("B")])]

        def loader(code):
            if code == "A":
                return _frame([(DAYS[0], 10.0), (DAYS[5], 11.0)])
            raise RuntimeError("K 线库炸了")

        result = rr.review_documents(docs, loader, _index(), [5])
        row = result["rows"][0]
        self.assertEqual(row["groups"]["pool"][5]["n"], 1)
        self.assertEqual(result["skipped"]["missing_price"], 1)


# ── summarize ───────────────────────────────────────────────────────────────

def _summary_row(day, *, can_buy=None, pool=None, index=None, n=2) -> dict:
    """手搓一行，只带 5 日周期（汇总逻辑与数据来源无关）。"""
    def cell(value, count):
        return {5: {"ret": value, "n": count}}
    return {"day": day, "groups": {"can_buy": cell(can_buy, n),
                                   "pool": cell(pool, n),
                                   "index": cell(index, 1)}}


class RecommendationReviewSummaryTest(unittest.TestCase):
    """汇总的均值 / 胜率 / 独立块提示 / 配对差值。"""

    def test_mean_win_rate_and_blocks(self):
        rows = [_summary_row(f"d{i}", can_buy=0.01, pool=0.02, index=0.0)
                for i in range(5)]
        summary = rr.summarize(rows, [5])
        self.assertEqual(summary["horizons"], [5])
        self.assertAlmostEqual(summary["groups"]["can_buy"][5]["mean"], 0.01)
        self.assertEqual(summary["groups"]["can_buy"][5]["win_rate"], 1.0)
        self.assertEqual(summary["groups"]["can_buy"][5]["days"], 5)
        self.assertEqual(summary["groups"]["can_buy"][5]["obs"], 10)
        self.assertAlmostEqual(summary["groups"]["index"][5]["mean"], 0.0)
        self.assertEqual(summary["groups"]["index"][5]["win_rate"], 0.0)
        self.assertEqual(summary["overlap"],
                         {"valid_days": 5, "block": 5, "blocks": 1})

    def test_blocks_floor_and_missing_values_excluded(self):
        rows = [_summary_row(f"d{i}", can_buy=0.01, pool=0.01, index=0.0)
                for i in range(9)]
        rows.append(_summary_row("d9", can_buy=None, pool=None, index=None))
        summary = rr.summarize(rows, [5])
        self.assertEqual(summary["overlap"]["valid_days"], 9)
        self.assertEqual(summary["overlap"]["blocks"], 1)      # 9 // 5
        self.assertEqual(summary["groups"]["pool"][5]["days"], 9)
        self.assertEqual(summary["groups"]["pool"][5]["obs"], 18)

    def test_zero_return_counts_as_loss(self):
        rows = [_summary_row("a", can_buy=0.1, pool=0.1, index=0.0),
                _summary_row("b", can_buy=0.0, pool=0.0, index=0.0)]
        summary = rr.summarize(rows, [5])
        self.assertEqual(summary["groups"]["can_buy"][5]["win_rate"], 0.5)
        self.assertAlmostEqual(summary["groups"]["can_buy"][5]["mean"], 0.05)

    def test_comparisons_use_paired_differences(self):
        rows = [
            _summary_row("a", can_buy=0.10, pool=0.05, index=0.01),
            _summary_row("b", can_buy=0.20, pool=0.15, index=0.02),
            _summary_row("c", can_buy=None, pool=0.30, index=0.03),  # 只有一侧 → 不配对
        ]
        summary = rr.summarize(rows, [5])
        pair = summary["comparisons"]["can_buy_minus_pool"][5]
        self.assertAlmostEqual(pair["mean"], 0.05)     # (0.05 + 0.05) / 2
        self.assertEqual(pair["days"], 2)
        self.assertEqual(pair["win_rate"], 1.0)
        other = summary["comparisons"]["pool_minus_index"][5]
        self.assertEqual(other["days"], 3)
        self.assertAlmostEqual(other["mean"], (0.04 + 0.13 + 0.27) / 3, places=5)

    def test_empty_rows_produce_empty_stats(self):
        summary = rr.summarize([], [5, 10])
        self.assertEqual(summary["horizons"], [5, 10])
        for key in rr.GROUP_KEYS:
            for horizon in (5, 10):
                cell = summary["groups"][key][horizon]
                self.assertIsNone(cell["mean"])
                self.assertIsNone(cell["win_rate"])
                self.assertEqual(cell["days"], 0)
        self.assertEqual(summary["overlap"], {"valid_days": 0, "block": 5, "blocks": 0})


# ── 渲染 ────────────────────────────────────────────────────────────────────

class RecommendationReviewFormatTest(unittest.TestCase):
    """明细表 / 汇总表 / 总报表的宽度与关键提示。"""

    def test_table_lists_three_groups_and_stays_within_width(self):
        docs, bars = _world()
        rows = rr.review_documents(docs, bars, _index(), [5, 10, 20])["rows"]
        text = rr.format_table(rows)
        self.assertIn("日期", text)
        for label in rr.GROUP_LABELS.values():
            self.assertIn(label, text)
        self.assertIn("5日", text)
        self.assertIn("+15.00(2)", text)
        _assert_within_width(self, text)

    def test_table_renders_na_for_missing_cells(self):
        rows = [{"day": DAYS[0],
                 "groups": {key: {5: {"ret": None, "n": 0}}
                            for key in rr.GROUP_KEYS}}]
        text = rr.format_table(rows)
        self.assertIn("n/a", text)
        self.assertNotIn("(0)", text)
        _assert_within_width(self, text)

    def test_empty_table_is_one_line(self):
        self.assertEqual(rr.format_table([]), rr.EMPTY_TEXT)
        self.assertEqual(rr.format_table(None), rr.EMPTY_TEXT)
        self.assertEqual(rr.format_summary({}), rr.EMPTY_TEXT)

    def test_summary_prints_independent_block_hint(self):
        rows = [_summary_row(f"d{i}", can_buy=0.01, pool=0.0, index=-0.01)
                for i in range(12)]
        summary = rr.summarize(rows, [5])
        text = rr.format_summary(summary)
        self.assertIn("≈ 2 个独立 5 日块", text)      # 12 // 5
        self.assertIn("12 个有效文档 / 5", text)
        self.assertIn("can_buy − 池子", text)
        self.assertIn("池子 − 指数", text)
        _assert_within_width(self, text)

    def test_report_contains_all_sections(self):
        docs, bars = _world()
        rows = rr.review_documents(docs, bars, _index(), [5, 10, 20])["rows"]
        summary = rr.summarize(rows, [5, 10, 20])
        payload = rr.build_payload(rows=rows, summary=summary,
                                   skipped=rr.review_documents(
                                       docs, bars, _index(), [5, 10, 20])["skipped"],
                                   horizons=[5, 10, 20], documents=1,
                                   start=DAYS[0], end=DAYS[0])
        text = rr.format_report(payload)
        self.assertIn(rr.TABLE_TITLE, text)
        self.assertIn(rr.SUMMARY_TITLE, text)
        self.assertIn("缺价 1", text)
        self.assertIn("未来数据不足 3", text)
        _assert_within_width(self, text)


# ── CLI ─────────────────────────────────────────────────────────────────────

class RecommendationReviewCliTest(unittest.TestCase):
    """``main()`` 的退出码、参数透传、JSON 稳定性。"""

    def test_help_returns_zero(self):
        code, out, _err = _capture(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage:", out)
        self.assertIn("--horizons", out)

    def test_invalid_arguments_return_two_without_touching_db(self):
        cases = [
            ["--start", "2026-13-01"],
            ["--end", "not-a-date"],
            ["--start", "2026-07-10", "--end", "2026-07-01"],
            ["--horizons", "0"],
            ["--horizons", "5,x"],
            ["--horizons", ""],
            ["--limit", "0"],
            ["--limit", "-3"],
            ["--limit", "abc"],
            ["--bogus"],
        ]
        bomb = mock.Mock(side_effect=AssertionError("参数非法时不该连库"))
        for argv in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(rr, "load_documents", bomb), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rr.main(argv), 2)
        bomb.assert_not_called()

    def test_empty_documents_return_one(self):
        code, out, err = _invoke([], docs=[])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有", err)
        self.assertIn(rr.COLLECTION, err)

    def test_collection_failure_degrades_to_one(self):
        code, _out, err = _invoke([], documents_error=RuntimeError("mongo 挂了"))
        self.assertEqual(code, 1)
        self.assertIn("mongo 挂了", err)

    def test_missing_index_returns_one(self):
        docs, bars = _world()
        code, _out, err = _invoke([], docs=docs, bars=bars, index=None)
        self.assertEqual(code, 1)
        self.assertIn(rr.INDEX_KEY, err)

    def test_index_failure_returns_one(self):
        docs, bars = _world()
        code, _out, err = _invoke([], docs=docs, bars=bars,
                                  index_error=RuntimeError("k 线库没开"))
        self.assertEqual(code, 1)
        self.assertIn("k 线库没开", err)

    def test_no_usable_document_returns_one(self):
        docs, _bars = _world()
        code, _out, err = _invoke([], docs=docs, bars={}, index=_index())
        self.assertEqual(code, 1)
        self.assertIn("没有一份算出收益", err)
        self.assertIn("缺价", err)

    def test_success_prints_report(self):
        docs, bars = _world()
        code, out, err = _invoke([], docs=docs, bars=bars, index=_index())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("逐日明细", out)
        self.assertIn("独立 5 日块", out)
        _assert_within_width(self, out)

    def test_limit_keeps_latest_documents(self):
        docs, bars = _flat_world(6)
        code, out, _err = _invoke(["--limit", "2", "--json"], docs=docs,
                                  bars=bars, index=_index())
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["documents"], 2)
        self.assertEqual([row["day"] for row in payload["rows"]],
                         [DAYS[4], DAYS[5]])
        # 全部可用：20 日周期在 DAYS[5] 上也够（5 + 20 < 40）
        self.assertEqual(payload["usable_documents"], 2)

    def test_limit_larger_than_documents_is_harmless(self):
        docs, bars = _flat_world(3)
        payload = json.loads(_invoke(["--limit", "99", "--json"], docs=docs,
                                     bars=bars, index=_index())[1])
        self.assertEqual(payload["documents"], 3)

    def test_window_is_forwarded_to_collection(self):
        docs, bars = _flat_world(5)
        seen = _Seen()
        code, _out, _err = _invoke(
            ["--start", "2026-06-02", "--end", "2026-06-30", "--horizons", "5"],
            docs=docs, bars=bars, index=_index(), seen=seen)
        self.assertEqual(code, 0)
        self.assertEqual(seen["documents"]["start"], "2026-06-02")
        self.assertEqual(seen["documents"]["end"], "2026-06-30")
        self.assertEqual(seen["documents"]["collection"], rr.COLLECTION)
        self.assertEqual(seen["index"]["start"], "2026-06-02")
        self.assertEqual(seen["loader"]["start"], "2026-06-02")

    def test_bar_window_starts_at_earliest_document(self):
        # 不给 --start 时，日线只从最早的文档日往后拉，不为每只标的拉全历史。
        docs, bars = _flat_world(4)
        docs = docs[1:]                       # 最早的文档日是 DAYS[1]
        seen = _Seen()
        code, _out, _err = _invoke(["--horizons", "5"], docs=docs, bars=bars,
                                   index=_index(), seen=seen)
        self.assertEqual(code, 0)
        self.assertIsNone(seen["documents"]["start"])
        self.assertEqual(seen["index"]["start"], DAYS[1])
        self.assertEqual(seen["loader"]["start"], DAYS[1])

    def test_json_key_order_is_stable(self):
        docs, bars = _world()
        payload = json.loads(_invoke(["--json"], docs=docs, bars=bars,
                                     index=_index())[1])
        self.assertEqual(list(payload),
                         ["start", "end", "horizons", "documents",
                          "usable_documents", "rows", "summary", "skipped"])
        self.assertEqual(list(payload["rows"][0]),
                         ["day", "candidates", "can_buy", "buyable",
                          "regime_blocked", "groups"])
        self.assertEqual(list(payload["summary"]),
                         ["horizons", "groups", "comparisons", "overlap"])
        self.assertEqual(list(payload["skipped"]), list(rr.SKIP_KEYS))
        self.assertEqual(payload["horizons"], [5, 10, 20])
        self.assertEqual(payload["documents"], 1)

    def test_json_horizons_subset_shrinks_columns(self):
        docs, bars = _world()
        out = _invoke(["--horizons", "5", "--json"], docs=docs, bars=bars,
                      index=_index())[1]
        payload = json.loads(out)
        self.assertEqual(payload["horizons"], [5])
        self.assertEqual(list(payload["rows"][0]["groups"]["pool"]), ["5"])

    def test_two_runs_are_byte_identical(self):
        docs, bars = _world()
        first = _invoke(["--json"], docs=docs, bars=bars, index=_index())[1]
        second = _invoke(["--json"], docs=docs, bars=bars, index=_index())[1]
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("\n"))
        self.assertNotIn("NaN", first)
        text_first = _invoke([], docs=docs, bars=bars, index=_index())[1]
        text_second = _invoke([], docs=docs, bars=bars, index=_index())[1]
        self.assertEqual(text_first, text_second)

        text_first = _invoke([], docs=docs, bars=bars, index=_index())[1]
        text_second = _invoke([], docs=docs, bars=bars, index=_index())[1]
        self.assertEqual(text_first, text_second)


# ── 按标的类型分组（--group-by instrument_type）─────────────────────────────

#: 加 ``--group-by`` **之前**默认报表的逐字节快照（``_world()`` + 无参数运行，
#: 含 ``print`` 追加的收尾换行）。默认输出必须逐字节不变，所以这里用整段
#: golden 文本守着 —— 改渲染逻辑时这张表要跟着一起改，不许悄悄变了。
GOLDEN_REPORT_TEXT = (
    '生产推荐复盘 - ~ -\n'
    '文档 1 份，可用 1 份\n'
    '跳过：缺价 1、未来数据不足 3、非交易日 0、无日期 0、无候选 0\n'
    '（缺价按标的计，未来数据不足按标的×周期计；跳过的样本不进均值）\n'
    '逐日明细（收益单位 %，括号内为该周期有效样本数；n/a = 数据不足）\n'
    '日期        口径           5日          10日          20日\n'
    '2026-06-01  可买     +15.00(2)     +15.00(2)     +15.00(2)\n'
    '            池子     +15.00(2)     +15.00(2)     +15.00(2)\n'
    '            指数         +5.00        +10.00        +20.00\n'
    '汇总（均值 = 逐日等权收益的均值，胜率 = 收益 > 0 的天数占比；单位 %）\n'
    '口径              5日 均值     胜率   10日 均值     胜率   20日 均值     胜率\n'
    '可买                +15.00   +100.0      +15.00   +100.0      +15.00   +100.0\n'
    '池子                +15.00   +100.0      +15.00   +100.0      +15.00   +100.0\n'
    '指数                 +5.00   +100.0      +10.00   +100.0      +20.00   +100.0\n'
    '样本天数             5日 1      10日 1      20日 1\n'
    '对比（逐日配对差值，只有两侧都有值的日子才配对；单位 %）\n'
    'can_buy − 池子       +0.00     +0.0       +0.00     +0.0       +0.00     +0.0\n'
    '池子 − 指数         +10.00   +100.0       +5.00   +100.0       -5.00     +0.0\n'
    '提示：日观测是重叠窗口，≈ 0 个独立 5 日块（1 个有效文档 / 5）。\n'
)

#: 同上，默认 ``--json`` 输出的 sha256（键序、浮点格式、跳过计数全都锁住）。
GOLDEN_JSON_SHA256 = "f3996e2cf950e68b95ad575ef7077e373f31b08e0ab91f2069113f17d2bb89ac"

#: 3 天 × 每天 2–3 只不同类型候选：``(文档日下标, code, 类型, can_buy, 5/10/20 日价)``。
#: 入场价一律 10.0，所以出场价减 10 再除以 10 就是该周期的收益率。
TYPED_SPECS = (
    (0, "A", "stock", True, 11.0, 12.0, 13.0),        # +10% / +20% / +30%
    (0, "B", "etf_broad", True, 12.0, 13.0, 14.0),    # +20% / +30% / +40%
    (0, "C", "stock", False, 9.0, 8.0, 7.0),          # -10% / -20% / -30%
    (1, "D", "stock", True, 13.0, 14.0, 15.0),        # +30% / +40% / +50%
    (1, "E", "etf_sector", True, 11.0, 11.0, 11.0),   # +10% / +10% / +10%
    (1, "I", None, False, 12.0, 13.0, 14.0),          # 缺字段 → unknown
    (2, "F", "etf_strategy", True, 11.0, 12.0, 13.0),  # +10% / +20% / +30%
    (2, "G", "etf_broad", True, 14.0, 15.0, 16.0),    # +40% / +50% / +60%
    (2, "H", "nan", True, 10.0, 10.0, 10.0),          # "nan" → unknown，0%
)


def _typed_world():
    """3 天、每天 2–3 只不同类型的候选（价位见 ``TYPED_SPECS``）。

    手算的 5 日期望：

    - ``can_buy``：stock = (10% + 30%) / 2 = **20%**（C 非可买，不进）；
      etf_broad = (20% + 40%) / 2 = **30%**；etf_sector = **10%**；
      etf_strategy = **10%**；unknown = **0%**（只有 H）
    - ``pool``：stock 先按日等权 —— 第 0 天 (10% − 10%) / 2 = 0%，第 1 天 30%，
      所以 (0% + 30%) / 2 = **15%**、胜率 **50%**（直接摊平会得到 10%）；
      unknown = (20% + 0%) / 2 = **10%**、胜率 **50%**（I 只在池子里）
    """
    bars, per_day = {}, {}
    for day_idx, code, tkey, can_buy, price5, price10, price20 in TYPED_SPECS:
        extra = {} if tkey is None else {"instrument_type": tkey}
        per_day.setdefault(day_idx, []).append(
            _row(code, can_buy=can_buy, **extra))
        bars[code] = _frame([
            (DAYS[day_idx], 10.0),
            (DAYS[day_idx + 5], price5),
            (DAYS[day_idx + 10], price10),
            (DAYS[day_idx + 20], price20),
        ])
    docs = [_doc(DAYS[i], rows) for i, rows in sorted(per_day.items())]
    return docs, bars


def _typed_by_type(horizons=(5, 10, 20)):
    """跑一遍 ``_typed_world()``，返回 ``(rows, summarize_by_type 结果)``。"""
    docs, bars = _typed_world()
    periods = list(horizons)
    rows = rr.review_documents(docs, bars, _index(), periods,
                               group_by="instrument_type")["rows"]
    return rows, rr.summarize_by_type(rows, periods)


class ReviewGroupTypeTest(unittest.TestCase):
    """类型归一化、按日聚合的数值、缺样本的 ``unknown`` 兜底。"""

    def test_instrument_type_normalizes_to_fixed_keys(self):
        self.assertEqual(rr._instrument_type({"instrument_type": "stock"}), "stock")
        self.assertEqual(rr._instrument_type({"instrument_type": " ETF_Broad "}),
                         "etf_broad")
        self.assertEqual(rr._instrument_type({"instrument_type": "etf_sector"}),
                         "etf_sector")
        self.assertEqual(rr._instrument_type({"instrument_type": "etf_strategy"}),
                         "etf_strategy")
        self.assertEqual(rr._instrument_type({"instrument_type": "unknown"}),
                         "unknown")

        for raw in (None, "", "   ", "nan", "NaN", float("nan"), 3, "reits",
                    "etf", True):
            with self.subTest(raw=raw):
                self.assertEqual(
                    rr._instrument_type({"instrument_type": raw}), "unknown")
        self.assertEqual(rr._instrument_type({}), "unknown")
        self.assertEqual(rr._instrument_type({"instrument_type": ["stock"]}),
                         "unknown")
        self.assertEqual(rr._instrument_type(None), "unknown")

    def test_daily_type_means_match_hand_computed_values(self):
        _rows, by_type = _typed_by_type()
        self.assertEqual(list(by_type), list(rr.TYPED_GROUP_KEYS))
        can_buy, pool = by_type["can_buy"], by_type["pool"]
        for name in rr.TYPED_GROUP_KEYS:
            self.assertEqual(list(by_type[name]), list(rr.TYPE_KEYS))

        # can_buy：每天同类先等权，再对天取均值。
        self.assertAlmostEqual(can_buy["stock"][5]["mean"], 0.20)
        self.assertEqual(can_buy["stock"][5]["win_rate"], 1.0)
        self.assertEqual(can_buy["stock"][5]["days"], 2)
        self.assertEqual(can_buy["stock"][5]["obs"], 2)
        self.assertAlmostEqual(can_buy["etf_broad"][5]["mean"], 0.30)
        self.assertEqual(can_buy["etf_broad"][5]["days"], 2)    # B + G
        self.assertAlmostEqual(can_buy["etf_sector"][5]["mean"], 0.10)
        self.assertEqual(can_buy["etf_sector"][5]["obs"], 1)
        self.assertAlmostEqual(can_buy["etf_strategy"][5]["mean"], 0.10)
        self.assertAlmostEqual(can_buy["unknown"][5]["mean"], 0.0)
        self.assertEqual(can_buy["unknown"][5]["days"], 1)      # 只有 H
        self.assertEqual(can_buy["unknown"][5]["win_rate"], 0.0)

        # 池子：第 0 天两只 stock 先等权（0%），再和 30% 平均 → 15% / 50%。
        self.assertAlmostEqual(pool["stock"][5]["mean"], 0.15)
        self.assertEqual(pool["stock"][5]["win_rate"], 0.5)
        self.assertEqual(pool["stock"][5]["days"], 2)
        self.assertEqual(pool["stock"][5]["obs"], 3)           # C 只在池子里
        self.assertAlmostEqual(pool["unknown"][5]["mean"], 0.10)
        self.assertEqual(pool["unknown"][5]["win_rate"], 0.5)
        self.assertEqual(pool["unknown"][5]["days"], 2)
        self.assertEqual(pool["unknown"][5]["obs"], 2)         # I + H

        # 10 / 20 日同样只换价位，抽查 stock 与 etf_broad。
        self.assertAlmostEqual(can_buy["stock"][10]["mean"], 0.30)   # (20+40)/2
        self.assertAlmostEqual(can_buy["stock"][20]["mean"], 0.40)   # (30+50)/2
        self.assertAlmostEqual(pool["stock"][10]["mean"], 0.20)      # (0+40)/2
        self.assertAlmostEqual(pool["stock"][20]["mean"], 0.25)      # (0+50)/2
        self.assertAlmostEqual(can_buy["etf_broad"][20]["mean"], 0.50)

    def test_by_type_is_only_attached_when_requested(self):
        docs, bars = _typed_world()
        plain = rr.review_documents(docs, bars, _index(), [5])
        self.assertNotIn("by_type", plain["rows"][0])
        typed = rr.review_documents(docs, bars, _index(), [5],
                                    group_by="instrument_type")
        row = typed["rows"][0]
        self.assertIn("by_type", row)
        self.assertEqual(set(row["by_type"]), set(rr.TYPED_GROUP_KEYS))
        for name in rr.TYPED_GROUP_KEYS:
            self.assertEqual(list(row["by_type"][name]), list(rr.TYPE_KEYS))
            self.assertEqual(list(row["by_type"][name]["stock"]), [5])
        # 未知 group_by 只是不分组，不抛错。
        self.assertNotIn("by_type", rr.review_documents(
            docs, bars, _index(), [5], group_by="sector")["rows"][0])

    def test_type_without_samples_keeps_row_with_na(self):
        docs = [_doc(DAYS[0], [_row("A", instrument_type="stock"),
                              _row("B", instrument_type="etf_broad")])]
        bars = {
            "A": _frame([(DAYS[0], 10.0), (DAYS[5], 11.0)]),
            "B": _frame([(DAYS[0], 10.0), (DAYS[5], 12.0)]),
        }
        rows = rr.review_documents(docs, bars, _index(), [5],
                                   group_by="instrument_type")["rows"]
        by_type = rr.summarize_by_type(rows, [5])
        for tkey in ("etf_sector", "etf_strategy", "unknown"):
            cell = by_type["can_buy"][tkey][5]
            self.assertIsNone(cell["mean"])
            self.assertIsNone(cell["win_rate"])
            self.assertEqual(cell["days"], 0)
            self.assertEqual(cell["obs"], 0)

        text = rr.format_by_type(by_type, [5])
        line = next(item for item in text.splitlines()
                    if item.startswith("etf_sector"))
        self.assertEqual(line.split(), ["etf_sector", "0", "n/a", "n/a"])
        self.assertIn("unknown", text)
        # 顺序固定：即使没有样本，类型行也按 TYPE_KEYS 排。
        positions = [text.index(key) for key in rr.TYPE_KEYS]
        self.assertEqual(positions, sorted(positions))

    def test_missing_one_horizon_only_that_cell_is_na(self):
        # 只有 5 日价位：10/20 日该格必须是 n/a，5 日那两格照常有值。
        docs = [_doc(DAYS[0], [_row("A", instrument_type="stock")])]
        bars = {"A": _frame([(DAYS[0], 10.0), (DAYS[5], 11.0)])}
        rows = rr.review_documents(docs, bars, _index(), [5, 10, 20],
                                   group_by="instrument_type")["rows"]
        by_type = rr.summarize_by_type(rows, [5, 10, 20])
        self.assertAlmostEqual(by_type["can_buy"]["stock"][5]["mean"], 0.10)
        for horizon in (10, 20):
            cell = by_type["can_buy"]["stock"][horizon]
            self.assertIsNone(cell["mean"])
            self.assertIsNone(cell["win_rate"])
            self.assertEqual(cell["days"], 0)

        text = rr.format_by_type(by_type, [5, 10, 20])
        line = next(item for item in text.splitlines()
                    if item.startswith("stock"))
        self.assertEqual(line.split(), ["stock", "1", "+10.00", "+100.0",
                                        "n/a", "n/a", "n/a", "n/a"])
        _assert_within_width(self, text)

    def test_empty_input_yields_zeroed_cells(self):
        summary = rr.summarize_by_type([], [5, 10])
        for name in rr.TYPED_GROUP_KEYS:
            for tkey in rr.TYPE_KEYS:
                for horizon in (5, 10):
                    cell = summary[name][tkey][horizon]
                    self.assertIsNone(cell["mean"])
                    self.assertIsNone(cell["win_rate"])
                    self.assertEqual(cell["days"], 0)
        self.assertEqual(rr.summarize_by_type(None, [5])["pool"]["stock"][5]["days"], 0)


class ReviewGroupFormatTest(unittest.TestCase):
    """分组表的排版：两块标题、类型顺序、n/a、列宽、报表挂载。"""

    def test_table_has_two_blocks_and_fixed_type_order(self):
        _rows, by_type = _typed_by_type()
        text = rr.format_by_type(by_type, [5, 10, 20])
        self.assertTrue(text.startswith("按类型分组（can_buy）"))
        self.assertIn("按类型分组（pool）", text)
        for tkey in rr.TYPE_KEYS:
            self.assertEqual(text.count(tkey), 2, f"{tkey} 应各占一行（两块）")
        _assert_within_width(self, text)

        can_buy_block, pool_block = text.split("按类型分组（pool）")
        can_buy_stock = next(item for item in can_buy_block.splitlines()
                             if item.startswith("stock"))
        self.assertEqual(can_buy_stock.split()[:4],
                         ["stock", "2", "+20.00", "+100.0"])
        pool_stock = next(item for item in pool_block.splitlines()
                          if item.startswith("stock"))
        self.assertEqual(pool_stock.split()[:4],
                         ["stock", "2", "+15.00", "+50.0"])
        # 只有 5 日一个周期时列数收敛到 4 个单元格。
        text5 = rr.format_by_type(by_type, [5])
        self.assertNotIn("10日", text5)
        _assert_within_width(self, text5)

    def test_report_includes_group_section_only_when_requested(self):
        docs, bars = _typed_world()
        rows = rr.review_documents(docs, bars, _index(), [5],
                                   group_by="instrument_type")["rows"]
        summary = rr.summarize(rows, [5])
        skipped = rr.review_documents(docs, bars, _index(), [5])["skipped"]
        plain = rr.build_payload(rows=rows, summary=summary, skipped=skipped,
                                 horizons=[5], documents=3,
                                 start=DAYS[0], end=DAYS[2])
        typed = rr.build_payload(rows=rows, summary=summary, skipped=skipped,
                                 horizons=[5], documents=3,
                                 start=DAYS[0], end=DAYS[2],
                                 by_type=rr.summarize_by_type(rows, [5]))
        self.assertNotIn("by_type", plain)
        self.assertNotIn("按类型分组", rr.format_report(plain))
        report = rr.format_report(typed)
        self.assertIn("按类型分组（can_buy）", report)
        self.assertIn("按类型分组（pool）", report)
        _assert_within_width(self, report)

    def test_string_horizon_keys_are_tolerated(self):
        # JSON 往返后周期键会变成字符串；渲染不能因此整行变 n/a。
        by_type = json.loads(json.dumps({
            "can_buy": {"stock": {5: {"mean": 0.0123, "win_rate": 1.0,
                                      "days": 1, "obs": 1}}},
        }))
        text = rr.format_by_type(by_type, [5])
        self.assertIn("+1.23", text)
        self.assertIn("+100.0", text)

    def test_format_by_type_tolerates_empty_input(self):
        self.assertEqual(rr.format_by_type(None, [5]), "")
        self.assertEqual(rr.format_by_type({}, [5]), "")
        self.assertEqual(rr.format_by_type({"can_buy": {}}, []), "")


class ReviewGroupCliTest(unittest.TestCase):
    """``--group-by`` 的参数校验、JSON 结构、文本输出。"""

    def test_json_without_group_by_has_no_by_type(self):
        docs, bars = _typed_world()
        payload = json.loads(_invoke(["--json"], docs=docs, bars=bars,
                                     index=_index())[1])
        self.assertNotIn("by_type", payload)
        self.assertNotIn("by_type", payload["rows"][0])

    def test_json_with_group_by_adds_by_type(self):
        docs, bars = _typed_world()
        code, out, err = _invoke(["--group-by", "instrument_type", "--json"],
                                 docs=docs, bars=bars, index=_index())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(list(payload)[-1], "by_type")     # 新增键排在最后
        by_type = payload["by_type"]
        self.assertEqual(list(by_type), list(rr.TYPED_GROUP_KEYS))
        for name in rr.TYPED_GROUP_KEYS:
            self.assertEqual(list(by_type[name]), list(rr.TYPE_KEYS))
            for tkey in rr.TYPE_KEYS:
                self.assertEqual(list(by_type[name][tkey]), ["5", "10", "20"])
                self.assertEqual(set(by_type[name][tkey]["5"]),
                                 {"mean", "win_rate", "days", "obs"})
        self.assertAlmostEqual(by_type["pool"]["stock"]["5"]["mean"], 0.15)
        self.assertAlmostEqual(by_type["can_buy"]["unknown"]["5"]["mean"], 0.0)
        self.assertEqual(by_type["can_buy"]["etf_sector"]["5"]["days"], 1)

    def test_group_by_respects_horizon_subset(self):
        docs, bars = _typed_world()
        payload = json.loads(_invoke(
            ["--group-by", "instrument_type", "--horizons", "10", "--json"],
            docs=docs, bars=bars, index=_index())[1])
        self.assertEqual(list(payload["by_type"]["pool"]["stock"]), ["10"])
        self.assertAlmostEqual(
            payload["by_type"]["pool"]["stock"]["10"]["mean"], 0.20)

    def test_text_output_prints_both_group_blocks(self):
        docs, bars = _typed_world()
        code, out, err = _invoke(["--group-by", "instrument_type"],
                                 docs=docs, bars=bars, index=_index())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("按类型分组（can_buy）", out)
        self.assertIn("按类型分组（pool）", out)
        self.assertIn("etf_strategy", out)
        _assert_within_width(self, out)

    def test_group_by_none_matches_default(self):
        docs, bars = _typed_world()
        default = _invoke([], docs=docs, bars=bars, index=_index())[1]
        explicit = _invoke(["--group-by", "none"], docs=docs, bars=bars,
                           index=_index())[1]
        self.assertEqual(default, explicit)
        self.assertNotIn("按类型分组", explicit)

    def test_invalid_group_by_returns_two(self):
        for bad in (["--group-by", "sector"], ["--group-by", ""],
                    ["--group-by"]):
            with self.subTest(argv=bad):
                code, out, _err = _capture(bad)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")


class ReviewGroupDefaultOutputTest(unittest.TestCase):
    """默认输出（不带 ``--group-by``）必须与加功能之前逐字节相同。"""

    def test_default_text_report_matches_golden(self):
        docs, bars = _world()
        code, out, err = _invoke([], docs=docs, bars=bars, index=_index())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, GOLDEN_REPORT_TEXT)

    def test_default_json_matches_golden_hash(self):
        docs, bars = _world()
        out = _invoke(["--json"], docs=docs, bars=bars, index=_index())[1]
        self.assertEqual(hashlib.sha256(out.encode("utf-8")).hexdigest(),
                         GOLDEN_JSON_SHA256)

    def test_default_json_key_sets_are_still_the_old_ones(self):
        docs, bars = _world()
        payload = json.loads(_invoke(["--json"], docs=docs, bars=bars,
                                     index=_index())[1])
        self.assertEqual(list(payload),
                         ["start", "end", "horizons", "documents",
                          "usable_documents", "rows", "summary", "skipped"])
        self.assertEqual(list(payload["rows"][0]),
                         ["day", "candidates", "can_buy", "buyable",
                          "regime_blocked", "groups"])
        self.assertEqual(list(payload["summary"]),
                         ["horizons", "groups", "comparisons", "overlap"])


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
