"""「筹码分布」退出评分口径（2026-11）。

背景
----
- `chip_ingest.py:148`：ETF 不是股票，没有筹码分布；ETF 日线库里也没有换手率，
  于是每天都是「标的 63 / 算出 2 / 跳过 61」。
- `chip_signal()` 要月检 IC 通过才投票，而生产 `chip_signal_meta` 根本不存在，
  所以该因子永远返回 None —— 评分里从未真正投过票。
- 生产 Mongo 的 `screening.factor_weights` 只有 9 项、没有「筹码分布」，
  `FACTOR_CATALOG` 却有 10 项，两边已经不一致。

决定：把「筹码分布」从**评分口径**摘掉。股票筹码的计算与页面展示保留
（chip_ingest / chip_ic / chip_signal 与前端本轮都不动）。

这组用例锁住三件事：
1. 因子目录里没有 chip 条目，内置权重自然也不含它；
2. `evaluate_symbol` 不再产生「筹码分布」信号，也不再把它记进 optional_missing；
3. `compose_score` 收到「含筹码分布」的旧权重表时不报错、也不改变其它因子的打分
   （它按因子名查询，权重表里多出来的未知键天然被忽略）。
"""
import inspect
import unittest
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs
from backend.engine.factor_composer import (
    FACTOR_CATALOG,
    builtin_weights,
    compose_score,
)

_CHIP_NAME = "筹码分布"
_CHIP_KEY = "chip"


def _bars(n: int = 60) -> pd.DataFrame:
    """确定性合成 K 线：缓慢上行，长度够 35 根的指标前置窗口。"""
    idx = pd.date_range("2026-06-01", periods=n, freq="D")
    close = pd.Series([10 + i * 0.05 for i in range(n)], index=idx)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in idx],
        "open": close - 0.02, "high": close + 0.1, "low": close - 0.1,
        "close": close, "volume": 1e6, "amount": 1e7,
    })


class ChipOutOfCatalogTest(unittest.TestCase):
    """评分口径 = FACTOR_CATALOG；目录里不能再有「筹码分布」。"""

    def test_catalog_has_no_chip_entry(self):
        by_key = [f for f in FACTOR_CATALOG if f.get("key") == _CHIP_KEY]
        by_name = [f for f in FACTOR_CATALOG if f.get("name") == _CHIP_NAME]
        self.assertEqual(by_key, [], "FACTOR_CATALOG 里还有 key=chip 的条目")
        self.assertEqual(by_name, [], "FACTOR_CATALOG 里还有「筹码分布」条目")

    def test_catalog_is_nine_factors(self):
        # 摘掉筹码后是 9 项（原来是 10 项）。数量写死是为了让「又加回来」当场失败；
        # 以后真新增因子时连同这条断言一起改成新数量即可。
        self.assertEqual(len(FACTOR_CATALOG), 9,
                         f"因子目录应为 9 项，实际 {[f['name'] for f in FACTOR_CATALOG]}")

    def test_builtin_weights_exclude_chip(self):
        weights = builtin_weights()
        self.assertNotIn(_CHIP_NAME, weights)
        self.assertEqual(len(weights), len(FACTOR_CATALOG),
                         "内置权重条数必须与目录一致（否则说明有抄来的副本）")
        self.assertEqual(set(weights), {f["name"] for f in FACTOR_CATALOG})


class EvaluateSymbolExcludesChipTest(unittest.TestCase):
    """选股评分不再调用 chip_signal，信号列表里也就没有「筹码分布」。"""

    def _eval(self) -> dict:
        # 全部 mock：不联网、不读 K 线库、不读 Mongo 配置。
        # 资金流/份额也置空，让信号集只由七个纯价格因子决定。
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=_bars()), \
             mock.patch.object(qs, "_get_custom_weights", return_value=None), \
             mock.patch("backend.engine.fund_flow.fund_flow_signal", return_value=None), \
             mock.patch("backend.engine.fund_flow.etf_share_signal", return_value=None):
            return qs.evaluate_symbol("510050", "etf_broad", as_of_date="2026-07-30")

    def test_signals_have_no_chip(self):
        result = self._eval()
        names = [s["name"] for s in result["signals"]]
        self.assertTrue(names, "合成 K 线下七个价格因子至少该出信号")
        self.assertNotIn(_CHIP_NAME, names)
        self.assertNotIn(_CHIP_NAME, result["optional_missing"])
        self.assertNotIn(_CHIP_NAME, result["summary"])

    def test_source_does_not_call_chip_signal(self):
        """静态守卫：调用点若被恢复，这里先失败（不依赖运行期数据）。"""
        src = inspect.getsource(qs.evaluate_symbol)
        self.assertNotIn("chip_signal", src)

    def test_optional_factor_names_exclude_chip(self):
        self.assertNotIn(_CHIP_NAME, qs.OPTIONAL_FACTOR_NAMES)
        self.assertEqual(len(qs.OPTIONAL_FACTOR_NAMES), 2,
                         "可选因子只剩「主力资金流」「ETF份额变化」两项")


class ComposeScoreIgnoresChipWeightTest(unittest.TestCase):
    """旧权重表里残留的「筹码分布」键不能报错，也不能影响别的因子。"""

    def test_stale_chip_weight_is_tolerated(self):
        signals = [
            {"name": "布林线均值回归", "vote": 1.0},
            {"name": "均线/EMA", "vote": -0.5},
        ]
        base = {"布林线均值回归": 1.1, "均线/EMA": 1.0}
        stale = {**base, _CHIP_NAME: 1.0}          # 老配置/老预设里残留的筹码权重

        # 手算：compose_score 只对「实际出现」的因子归一化，
        # raw = (1.1×1.0 + 1.0×-0.5) / (1.1 + 1.0) = 0.6/2.1
        raw = (1.1 * 1.0 + 1.0 * -0.5) / (1.1 + 1.0)
        expected = 0.5 + raw * 0.35

        self.assertAlmostEqual(compose_score(signals, base), expected, places=9)
        self.assertAlmostEqual(compose_score(signals, stale), expected, places=9,
                               msg="权重表里多出的未知键不应改变其它因子的打分")

    def test_chip_weight_only_keeps_neutral(self):
        """权重表只剩筹码一项、信号里也没有筹码 → 无有效权重，回中性 0.5。"""
        signals = [{"name": "布林线均值回归", "vote": 1.0}]
        self.assertEqual(compose_score(signals, {_CHIP_NAME: 1.0}), 0.5)


class StaleChipConfigIgnoredTest(unittest.TestCase):
    """老配置里残留的「筹码分布」权重：告警 + 忽略，其它因子照常。"""

    def test_stale_chip_key_in_config_is_ignored(self):
        cfg = {"screening": {"factor_weights": {
            "布林线均值回归": 2.0,
            _CHIP_NAME: 1.0,
        }}}
        with mock.patch("backend.config.get_config", return_value=cfg), \
             self.assertLogs(qs.logger, level="WARNING") as logs:
            out = qs._get_custom_weights()
        self.assertNotIn(_CHIP_NAME, out)
        self.assertAlmostEqual(out["布林线均值回归"], 2.0, msg="用户的其它权重必须保留")
        self.assertEqual(set(out), set(builtin_weights()))
        self.assertTrue(any(_CHIP_NAME in line for line in logs.output),
                        "残留的筹码权重应当留一条告警，而不是静默消失")


if __name__ == "__main__":
    unittest.main(verbosity=2)
