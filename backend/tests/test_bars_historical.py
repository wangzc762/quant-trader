"""历史日期读库短路 + RSRS 闭式滚动回归（backend/engine/qbot_strategies.py）。

这组用例锁两件事：

1. 传**过去的** `as_of_date` 时，库里只要覆盖到那天（`db_last >= as_of_date`）
   就直接吃库、绝不联网。`factor_ic` 会按「标的×采样日」调用两三万次，每次
   联网约 20ms，是 IC 计算里最大的一笔开销。
2. `_rsrs_signal` 的滚动斜率改成前缀和闭式解后，必须与原 `np.polyfit` 版
   **逐点一致**（浮点误差 ≤ 1e-9），阈值 / 投票 / 描述文案一概不变。

注：`_pull` 是 `_fetch_daily_bars` 内部的闭包，没法在模块层打桩（`qs._pull`
不存在）。这里改为给它的两个联网叶子（`stock_zh_a_hist` 与
`_fetch_daily_bars_baostock`）装桩，「联网就抛 AssertionError」的效果等价。
"""
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from backend.engine import bar_store
from backend.engine import qbot_strategies as qs

_SYMBOL = "600519"

# _pull 内部把 AkShare 的中文列 rename 成英文列；桩要按真实返回形态构造。
_AK_COLUMNS = {
    "date": "日期",
    "open": "开盘",
    "high": "最高",
    "low": "最低",
    "close": "收盘",
    "volume": "成交量",
    "amount": "成交额",
}


def _make_bars(dates, *, base: float = 100.0, seed: int = 7) -> pd.DataFrame:
    """按给定日期造一段 OHLCV（日期完全由调用方控制，便于构造「库比 as_of 新」）。"""
    n = len(dates)
    rng = np.random.default_rng(seed)
    close = base * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * 1.01
    low = np.minimum(open_, close) * 0.99
    volume = np.full(n, 1.0e5)
    date_strs = pd.to_datetime(list(dates)).strftime("%Y-%m-%d").tolist()
    return pd.DataFrame({
        "date": date_strs,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "amount": volume * close,
    })


def _as_akshare_frame(df: pd.DataFrame) -> pd.DataFrame:
    """内部英文列 → AkShare 中文列（`_pull` 里会再 rename 回来）。"""
    out = df.rename(columns={v: k for k, v in _AK_COLUMNS.items()})
    out.attrs["source"] = "em"
    return out


class HistoricalBarsShortCircuitTest(unittest.TestCase):
    """as_of_date 早于库里最新一根时：直接吃库，一个联网请求都不许发。"""

    def setUp(self):
        qs._bars_cache.clear()
        self.addCleanup(qs._bars_cache.clear)
        self.addCleanup(setattr, qs, "_ak_consecutive_fails", qs._ak_consecutive_fails)
        qs._ak_consecutive_fails = 0

    def _patch_db(self, df: pd.DataFrame) -> None:
        p = mock.patch.object(bar_store, "load_bars", return_value=df)
        p.start()
        self.addCleanup(p.stop)

    def _forbid_network(self) -> list:
        """把联网叶子换成「调用即 AssertionError」，并记录调用参数。"""
        calls = []

        def boom(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("历史日期不该联网")

        for target in (
            mock.patch.object(qs, "_fetch_daily_bars_baostock", side_effect=boom),
            mock.patch("backend.engine.akshare_client.stock_zh_a_hist", side_effect=boom),
        ):
            target.start()
            self.addCleanup(target.stop)
        return calls

    def test_historical_date_never_hits_network(self):
        # 库里的最新一根（10-31）比查询日（10-21）晚 —— 典型的回放场景
        dates = pd.date_range("2026-04-15", periods=200, freq="D")
        db = _make_bars(dates, base=1500.0)
        self.assertGreater(str(db["date"].iloc[-1]), "2026-10-21")
        self._patch_db(db)
        calls = self._forbid_network()
        # 把新鲜度判据压成「永远不新鲜」：这正是任务里描述的故障形态 ——
        # is_fresh 不认历史日期。此时必须由「历史日期直接吃库」这条短路兜住，
        # 否则会走到联网桩直接抛 AssertionError。
        p = mock.patch.object(bar_store, "is_fresh", return_value=False)
        p.start()
        self.addCleanup(p.stop)

        out = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2026-10-21")

        self.assertIsNotNone(out)
        self.assertGreater(len(out), 0)
        self.assertLessEqual(str(out["date"].iloc[-1]), "2026-10-21")
        self.assertEqual(str(out["date"].iloc[-1]), "2026-10-21")
        self.assertEqual(calls, [])

    def test_newer_as_of_date_still_fetches(self):
        # 查询日晚于库（11-30 > 库存 10-01）：必须联网补，且只补一次
        full = _make_bars(pd.date_range("2026-03-16", periods=257, freq="D"),
                          base=1500.0)
        db = full[full["date"] <= "2026-10-01"].reset_index(drop=True)
        self.assertEqual(len(db), 200)
        fresh = full[full["date"] >= "2026-09-26"].reset_index(drop=True)
        self._patch_db(db)

        pulls = []

        def fake_hist(**kwargs):
            pulls.append(kwargs)
            return _as_akshare_frame(fresh)

        p = mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                       side_effect=fake_hist)
        p.start()
        self.addCleanup(p.stop)
        for name, value in (("stored_src", None), ("save_bars", 0)):
            p = mock.patch.object(bar_store, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

        out = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2026-11-30")

        # _pull 的真实返回是 (df, source)，df 里必须重新出现英文列 —— 桩返回的
        # 是 AkShare 原始中文列，正好把 `_pull` 的 rename/normalize 也走一遍。
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0]["symbol"], _SYMBOL)
        self.assertIsNotNone(out)
        self.assertLessEqual(str(out["date"].iloc[-1]), "2026-11-30")
        self.assertEqual(str(out["date"].iloc[-1]), "2026-11-27")
        self.assertEqual(len(out), 180)


def _polyfit_slopes(high, low, n: int = 18) -> list:
    """改前的实现：逐窗口 np.polyfit，作为逐点对照。"""
    slopes = []
    for i in range(n, len(high) + 1):
        x = np.asarray(low[i - n:i], dtype=float)
        y = np.asarray(high[i - n:i], dtype=float)
        if np.std(x) == 0:
            continue
        slopes.append(float(np.polyfit(x, y, 1)[0]))
    return slopes


def _rsrs_reference(high, low) -> dict:
    """改前的 `_rsrs_signal` 主体（阈值/投票/文案原样复刻）。"""
    slopes = _polyfit_slopes(high, low)
    if len(slopes) < 30:
        return {"vote": 0, "value": None, "reason": "RSRS 样本不足"}
    arr = np.array(slopes[-60:])
    z = (arr[-1] - arr.mean()) / (arr.std() or 1)
    if z > 0.7:
        return {"vote": 0.8, "value": round(float(z), 2), "reason": "RSRS 斜率标准分偏强"}
    if z < -0.7:
        return {"vote": -0.8, "value": round(float(z), 2), "reason": "RSRS 斜率标准分偏弱"}
    return {"vote": 0, "value": round(float(z), 2), "reason": "RSRS 择时中性"}


class RsrsClosedFormTest(unittest.TestCase):
    """前缀和闭式 beta 必须与逐窗口 polyfit 逐点一致（≤1e-9）。"""

    def test_rsrs_closed_form_matches_polyfit(self):
        df = _make_bars(pd.date_range("2026-06-01", periods=120, freq="D"),
                        base=100.0, seed=20261021)
        high, low = df["high"].values, df["low"].values

        ref_slopes = _polyfit_slopes(high, low)
        got_slopes = qs._rsrs_beta(high, low)
        self.assertGreater(len(got_slopes), 30)
        self.assertEqual(len(got_slopes), len(ref_slopes))
        for got, want in zip(got_slopes, ref_slopes):
            self.assertAlmostEqual(float(got), want, places=9)

        ref = _rsrs_reference(high, low)
        got = qs._rsrs_signal(df)
        self.assertAlmostEqual(got["value"], ref["value"], places=9)
        self.assertEqual(got["vote"], ref["vote"])
        self.assertGreaterEqual(got["vote"], -1)
        self.assertLessEqual(got["vote"], 1)
        self.assertTrue(str(got["reason"]).strip())
        self.assertTrue(str(got["name"]).strip())

    def test_rsrs_short_history_is_neutral(self):
        df = _make_bars(pd.date_range("2026-06-01", periods=30, freq="D"), seed=3)
        res = qs._rsrs_signal(df)
        self.assertEqual(res["vote"], 0)
        # 原实现是 `_sig("RSRS择时", 0, "RSRS 样本不足")`，不传 value ⇒ None。
        # 按原行为锁死：None 表示「没算」，0 会被误读成「算出来中枢」。
        self.assertIsNone(res["value"])
        self.assertIn("样本不足", res["reason"])


if __name__ == "__main__":
    unittest.main()
