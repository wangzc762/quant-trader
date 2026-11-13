"""评分链路的前视偏差（look-ahead）不变量。

背景：回测 / 选股把「截至 `as_of` 的 K 线」交给
`qbot_strategies.evaluate_symbol`，再用 `trailing_return` 算 20 日动量排序。
这条链路上任何一处把 `as_of` 之后的 K 线混进窗口都**不会抛错**：它只会给出
一个漂亮但无法复现的分数，而回测曲线看起来反而更好。类似的坑已经踩过
（`_cached_frame_for` 的窗口覆盖守卫、`trailing_return` 的 `date <= date_str`
过滤，都是事后补的），所以这里把「未来行不参与今天的分」钉成用例：
以后谁改坏了截断逻辑，这里的断言必须立刻红。

三条不变量（另加边界用例，以及两条「整帧带未来行」的读路径）：

- A（正向）：`as_of` 之后的行整体 ×10、再追加更多未来行，`evaluate_symbol`
  返回的 (score, evaluable, data_gap, signals) 必须与原始帧逐位相同。
  其中「`_bars_cache` 里带着未来行」单独再钉一条：`prefetch_bars` 之后回测
  走的就是 `_cached_frame_for` 的截断，而不是 `_fetch_daily_bars` 的库过滤。
- B（正向）：`trailing_return(code, as_of, 20)` 同样不受未来行影响（缓存路径
  与只读库路径口径一致）。
- C（负控）：把 `as_of` 当日及之前的行改掉，分数或信号**必须**变。没有这一条，
  A/B 的「不变」可能只是打桩没接到评分链路上，测试会永远绿。

边界：`as_of` 早于帧首日 → `evaluable=False` / `data_gap="bars"`（上市日短路，
连库都不读），绝不能拿未来行算出一个分；`as_of` 等于帧末日 → 正常可评估。

全程 unittest、不连 Mongo、不联网：K 线只为 `bar_store.load_bars`（或
`_bars_cache`）提供一份内存帧，资金流因子与自定义权重固定成「不参与」。
日期是固定的 2024-06-28 与工作日序列，不读 `datetime.now()`。
"""
from __future__ import annotations

import contextlib
import math
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs

_CODE = "600519"
_AS_OF = "2024-06-28"        # 固定历史日期：帧末、也是全部用例的评分日
_PERIODS = 120               # ~120 个连续工作日：足够所有因子窗口（最长 26 日）
_FUTURE_PERIODS = 20         # as_of 之后接的「正常行情」根数
_EXTRA_FUTURE_PERIODS = 10   # 在污染过的未来段之后再追加的根数
# 会被信号计算读取的数值列（`date` 不参与缩放）。
_VALUE_COLS = ("open", "high", "low", "close", "volume", "amount")
# 空窗文案与 `_evaluate_symbol_uncached` 一致，改文案必须同步改这里。
_GAP_SUMMARY = "历史K线不足，暂按中性处理"


def _base_frame(periods: int = _PERIODS, end: str = _AS_OF) -> pd.DataFrame:
    """造 `periods` 个连续工作日的确定性 OHLCV，最后一天恰为 `end`。

    列名与 `_fetch_daily_bars` 落库后的帧一致：`date/open/high/low/close/
    volume/amount`（因子层实际读的是前五列，量与额是真实帧里也有的列）。
    值用 `math.sin/cos` 做固定波形，不用随机数、不读时钟 —— 每次运行都
    逐位相同，评分结果才能做**精确**相等断言。
    """
    days = pd.bdate_range(end=end, periods=periods)
    rows = []
    for i, day in enumerate(days):
        close = 20.0 + 0.05 * i + 0.6 * math.sin(i / 6.0)
        open_ = close - 0.15 * math.cos(i / 5.0)
        high = max(open_, close) + 0.30 + 0.05 * math.sin(i / 3.0)
        low = min(open_, close) - 0.30 - 0.05 * math.cos(i / 4.0)
        rows.append({
            "date": day.strftime("%Y-%m-%d"),
            "open": round(open_, 4),
            "high": round(high, 4),
            "low": round(low, 4),
            "close": round(close, 4),
            "volume": 1000 + 10 * i,
            "amount": 100000 + 1000 * i,
        })
    return pd.DataFrame(rows)


def _previous_bday(date_str: str) -> str:
    """`date_str` 的前一个工作日（用来构造「早于帧首日」的 as_of）。"""
    return (pd.Timestamp(date_str) - pd.offsets.BDay(1)).strftime("%Y-%m-%d")


def _append_future(frame: pd.DataFrame, *, periods: int,
                   scale: float) -> pd.DataFrame:
    """在帧尾接 `periods` 根严格晚于帧末日的假行情，价格按 `scale` 放大。

    只追加、不改已有行：`date` 依次取帧末日之后的工作日，量价都从最后一根
    按 `scale` 外推，保证这段数据看起来「像真的上涨」而不是明显的脏值 ——
    若评分链路真的漏进未来行，分数和信号会一起变得面目全非，断言一定抓得到。
    """
    last = frame.iloc[-1]
    days = pd.bdate_range(start=str(frame["date"].iloc[-1]),
                          periods=periods + 1)[1:]
    rows = []
    for i, day in enumerate(days):
        k = scale * (1.0 + 0.01 * i)
        rows.append({
            "date": day.strftime("%Y-%m-%d"),
            "open": round(float(last["open"]) * k, 4),
            "high": round(float(last["high"]) * k, 4),
            "low": round(float(last["low"]) * k, 4),
            "close": round(float(last["close"]) * k, 4),
            "volume": float(last["volume"]) * k,
            "amount": float(last["amount"]) * k,
        })
    tail = pd.DataFrame(rows, columns=list(frame.columns))
    return pd.concat([frame, tail], ignore_index=True)


def _scale_after(frame: pd.DataFrame, first_row: int, factor: float) -> pd.DataFrame:
    """把第 `first_row` 行（含）之后的量价列乘以 `factor`；`date` 列不动。"""
    out = frame.copy()
    idx = out.index[first_row:]
    for col in _VALUE_COLS:
        out.loc[idx, col] = out.loc[idx, col].astype(float) * factor
    return out


def _frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """三份帧：原始（止于 as_of）、接正常未来段、未来段 ×10 且再追加。

    - `base`：120 个工作日，末日 == `_AS_OF`；
    - `future`：`base` + 20 根正常外推的未来行情；
    - `tainted`：把 `future` 里 as_of 之后的行整体 ×10（真实存在的未来行被
      污染），再追加 10 根同样 ×10 的行情。
    """
    base = _base_frame()
    future = _append_future(base, periods=_FUTURE_PERIODS, scale=1.0)
    tainted = _scale_after(future, len(base), 10.0)
    tainted = _append_future(tainted, periods=_EXTRA_FUTURE_PERIODS, scale=10.0)
    return base, future, tainted


@contextlib.contextmanager
def _bar_source(frame: pd.DataFrame, *, fresh: bool = False):
    """把 K 线源钉在内存帧上：只走 `bar_store.load_bars`，不联网、不读库。

    产物是 `load_bars` 的 mock，用例可以据此断言「这条路径到底有没有读库」。
    `bars_offline` 也打桩成 True 作为兜底：任何意外走到「库不覆盖 as_of」
    的路径都会止步于离线分支，不会真的去联网。

    `fresh` 选择 `_fetch_daily_bars` 里两条各自过滤的读库分支：
    False → 历史重放分支（qbot_strategies.py:1261），True → 「库已新鲜」
    分支（:1247）。两条都写了 `date <= as_of`，也都要被钉住。
    """
    load = mock.Mock(return_value=frame, name="bar_store.load_bars")
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(qs.bar_store, "load_bars", load))
        stack.enter_context(mock.patch.object(
            qs.bar_store, "first_date",
            return_value=str(frame["date"].iloc[0])))
        stack.enter_context(mock.patch.object(
            qs.bar_store, "is_fresh", return_value=fresh))
        stack.enter_context(mock.patch.object(qs, "bars_offline", return_value=True))
        # 资金流因子与自定义权重与本用例无关：固定成不参与，避免读库/读配置。
        stack.enter_context(mock.patch(
            "backend.engine.fund_flow.fund_flow_signal", return_value=None))
        stack.enter_context(mock.patch.object(
            qs, "_get_custom_weights", return_value=None))
        yield load


def _evaluate(frame: pd.DataFrame, as_of: str = _AS_OF, *, fresh: bool = False):
    """清空缓存后用给定帧跑一次 `evaluate_symbol`，返回 (结果, load_bars 桩)。

    必须先 `reset_runtime_caches()`：`evaluate_symbol` 按
    (代码, 口径, 日期) 缓存，同一 as_of 两次调用若不清缓存，第二次会直接
    命中第一次写下的条目，本用例就退化成「自己跟自己相等」。
    `_first_bar_dates` 是另一张按 symbol 的进程级缓存，也一并清掉，否则会
    残留上一条用例的「最早日线」。
    """
    qs.reset_runtime_caches()
    qs._first_bar_dates.clear()
    with _bar_source(frame, fresh=fresh) as load:
        result = qs.evaluate_symbol(_CODE, "stock", as_of_date=as_of)
    return result, load


def _fingerprint(result: dict) -> tuple:
    """评分结果里「只该由 as_of 及之前的数据决定」的四项。

    精确相等（不是近似）：同一份 as_of 之前的数据必须算出逐位相同的结果。
    `summary` / `coverage` 都由这四项派生，不重复断言。
    """
    return (result["score"], result["evaluable"],
            result["data_gap"], result["signals"])


class NoLookaheadScoreTest(unittest.TestCase):
    """不变量 A：as_of 之后的 K 线怎么改，都不许影响当天的评分。"""

    def setUp(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def tearDown(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def test_future_rows_and_extra_bars_do_not_change_score(self):
        """原始帧 vs 未来段正常外推 vs 未来段 ×10 再追加：四元组逐位相同。"""
        base, future, tainted = _frames()
        original, _ = _evaluate(base)
        # 前置条件：这一帧确实算得出分，不是空窗兜底的 0.5 —— 否则「不变」
        # 毫无意义（空窗结果永远一样）。
        self.assertIs(original["evaluable"], True,
                      "基准帧必须可评估，否则本用例证明不了任何事")
        self.assertIsNone(original["data_gap"])
        self.assertGreaterEqual(len(original["signals"]), 7,
                                "基准帧应当算满 7 个核心价格因子")
        expected = _fingerprint(original)

        for label, frame in (("as_of 之后接正常行情", future),
                             ("未来行 ×10 并追加更多未来行", tainted)):
            with self.subTest(case=label):
                result, load = _evaluate(frame)
                self.assertEqual(_fingerprint(result), expected,
                                 "as_of 之后的行混进了评分")
                self.assertEqual(load.call_count, 1,
                                 "整帧（含未来行）应当只读一次库")

        # 前提自证：这一跑的帧在 as_of 之后真的还有行，且那几行确实是「另一个
        # 世界」的行情（×10），不是被 NaN/零值糊弄过去的假未来段。
        self.assertEqual(int(tainted[list(_VALUE_COLS)].isna().sum().sum()), 0)
        self.assertGreater(float(tainted["close"].iloc[-1]),
                           5.0 * float(base["close"].iloc[-1]))
        cached_df = qs._bars_cache[_CODE][0]
        self.assertGreater(str(cached_df["date"].iloc[-1]), _AS_OF,
                           "缓存帧里必须真的存在 as_of 之后的行")

    def test_fresh_cache_branch_also_filters_future_rows(self):
        """「库已新鲜」分支（:1247）同样只取 `date <= as_of`，不许整帧下发。"""
        base, _, tainted = _frames()
        expected, _ = _evaluate(base)
        expected_fp = _fingerprint(expected)

        result, load = _evaluate(tainted, fresh=True)

        self.assertEqual(_fingerprint(result), expected_fp,
                         "is_fresh 为真的读库分支没有按 as_of 过滤未来行")
        self.assertEqual(load.call_count, 1)
        self.assertGreater(str(qs._bars_cache[_CODE][0]["date"].iloc[-1]), _AS_OF,
                           "该分支应当把整帧写进缓存（供后续 as_of 复用）")

    def test_cached_frame_with_future_rows_truncates_before_scoring(self):
        """`_bars_cache` 里带着未来行（prefetch 之后的常态）也不能影响评分。"""
        base, _, tainted = _frames()
        expected, _ = _evaluate(base)
        expected_fp = _fingerprint(expected)
        self.assertGreater(str(tainted["date"].iloc[-1]), _AS_OF,
                           "缓存帧的末日必须晚于 as_of，否则本用例没造出未来行")

        # 模拟 `prefetch_bars` 之后的状态：缓存里就是一份含未来行的整帧。
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()
        qs._bars_cache[_CODE] = (tainted, time.time())
        with mock.patch.object(
                qs.bar_store, "load_bars",
                side_effect=AssertionError("命中缓存后不该再读库")), \
                mock.patch.object(qs, "bars_offline", return_value=True), \
                mock.patch("backend.engine.fund_flow.fund_flow_signal",
                           return_value=None), \
                mock.patch.object(qs, "_get_custom_weights", return_value=None):
            result = qs.evaluate_symbol(_CODE, "stock", as_of_date=_AS_OF)

        self.assertEqual(_fingerprint(result), expected_fp,
                         "`_cached_frame_for` 没有把 as_of 之后的行截掉")
        self.assertEqual(len(qs._bars_cache[_CODE][0]), len(tainted),
                         "评分不得修改缓存帧本身")


class NoLookaheadTrailingReturnTest(unittest.TestCase):
    """不变量 B：`trailing_return` 只取 `date <= date_str` 的 K 线。"""

    def setUp(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def tearDown(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def test_future_rows_do_not_change_trailing_return(self):
        """20 日动量在「未来行 ×10 + 追加未来行」前后完全相等。"""
        base, _, tainted = _frames()
        days = 20
        expected = base["close"].iloc[-1] / base["close"].iloc[-(days + 1)] - 1.0
        # 自证：若不走 `date <= date_str` 过滤、直接拿整帧最后 20 根，结果会
        # 变成另一个数 —— 否则「不变」可能只是未来行恰好没影响力矩。
        naive = tainted["close"].iloc[-1] / tainted["close"].iloc[-(days + 1)] - 1.0
        self.assertNotAlmostEqual(naive, expected, places=3,
                                  msg="污染后的未来段没有实质改变动量，用例无效")

        # ① 缓存路径：回测 prefetch 之后 `_bars_cache` 里就是整帧，走这条。
        qs._bars_cache[_CODE] = (base, time.time())
        got_base = qs.trailing_return(_CODE, _AS_OF, days)
        self.assertIsNotNone(got_base, "21 根以上应当算得出 20 日动量")
        self.assertAlmostEqual(got_base, expected, places=12,
                               msg="口径：close[-1] / close[-(days+1)] - 1")

        qs._bars_cache[_CODE] = (tainted, time.time())
        got_tainted = qs.trailing_return(_CODE, _AS_OF, days)
        self.assertEqual(got_base, got_tainted,
                         "未来行 ×10 改变了 20 日动量：窗口混进了 as_of 之后的行")

        # ② 只读库路径（缓存冷时）：同一口径，同样不能被未来行影响。
        qs._bars_cache.pop(_CODE, None)
        qs._dates_cache.pop(_CODE, None)
        with mock.patch.object(qs.bar_store, "load_bars", return_value=tainted):
            got_db = qs.trailing_return(_CODE, _AS_OF, days)
        self.assertEqual(got_base, got_db,
                         "只读库那条路径的动量口径与缓存路径不一致")


class NoLookaheadNegativeControlTest(unittest.TestCase):
    """不变量 C（负控）：改掉 as_of 当日及之前的行，评分必须变。"""

    def setUp(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def tearDown(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def test_mutating_rows_on_or_before_as_of_changes_score(self):
        """负控：若改历史行也不变分，说明本文件的桩根本没接到评分链路上。"""
        base = _base_frame()
        original, _ = _evaluate(base)

        # 只动 as_of 当日及之前的最后 5 行（都 <= as_of，绝不含未来行）。
        mutated = base.copy()
        tail_idx = mutated.index[-5:]
        self.assertLessEqual(str(mutated.loc[tail_idx[-1], "date"]), _AS_OF)
        for col in _VALUE_COLS:
            mutated.loc[tail_idx, col] = mutated.loc[tail_idx, col].astype(float) * 10.0

        altered, _ = _evaluate(mutated)
        self.assertTrue(
            altered["score"] != original["score"]
            or altered["signals"] != original["signals"],
            "负控失败：改掉 as_of 当日及之前 5 行的价格，评分与信号一点没变 —— "
            "本文件的打桩可能根本没接到评分链路上，A/B 的「不变」不可信",
        )
        # 被改的确实是历史行，帧本身没有未来行。
        self.assertEqual(str(mutated["date"].iloc[-1]), _AS_OF)


class NoLookaheadBoundaryTest(unittest.TestCase):
    """as_of 与帧窗口的边界：只有落在覆盖区间内才允许算分。"""

    def setUp(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def tearDown(self):
        qs.reset_runtime_caches()
        qs._first_bar_dates.clear()

    def test_as_of_before_frame_start_reports_gap(self):
        """as_of 早于帧首日：上市日短路 → evaluable=False，绝不拿未来行算分。"""
        frame = _base_frame()
        before = _previous_bday(str(frame["date"].iloc[0]))
        misses_before = qs.offline_misses()

        result, load = _evaluate(frame, as_of=before)

        self.assertIs(result["evaluable"], False)
        self.assertEqual(result["data_gap"], "bars")
        self.assertEqual(result["score"], 0.5)
        self.assertEqual(result["signals"], [])
        self.assertEqual(result["summary"], _GAP_SUMMARY)
        # 上市日短路发生在读库之前：连库都不该读，更不该走联网/离线兜底。
        load.assert_not_called()
        self.assertEqual(qs.offline_misses(), misses_before,
                         "as_of 早于帧首日时不该走到「库不覆盖」的兜底分支")

    def test_as_of_equal_to_last_frame_date_is_evaluable(self):
        """as_of == 帧末日：正常评估，缓存帧的末日就是 as_of，没有「明天」。"""
        frame = _base_frame()
        self.assertEqual(str(frame["date"].iloc[-1]), _AS_OF)

        result, load = _evaluate(frame, _AS_OF)

        self.assertIs(result["evaluable"], True)
        self.assertIsNone(result["data_gap"])
        self.assertGreaterEqual(len(result["signals"]), 7)
        self.assertEqual(load.call_count, 1, "冷缓存下应当读一次库")
        self.assertEqual(str(qs._bars_cache[_CODE][0]["date"].iloc[-1]), _AS_OF,
                         "缓存帧里不该出现 as_of 之后的行")


if __name__ == "__main__":
    unittest.main(verbosity=2)
