"""因子目录必须覆盖引擎真正会投票的因子。

为什么需要这组用例
------------------
「策略工坊 → 应用到选股」用自定义权重时，`compose_score()` 只按**因子名**取
权重：`weights.get(name, 0)`。目录里没有的因子拿不到权重，等于被静默关掉。

2026-10-21 体检发现：引擎已经在投 10 个因子（含「ETF份额变化」「筹码分布」），
而 `FACTOR_CATALOG` 只有 8 个 —— 用户一开自定义权重，这两个因子就悄悄失效；
内置路径的权重表又是另一份抄来的副本，两边会各自漂移。
"""
import re
import unittest
from pathlib import Path

from backend.engine.factor_composer import FACTOR_CATALOG, builtin_weights

_ROOT = Path(__file__).resolve().parents[1]          # backend/
_FACTOR_MODULES = (
    "engine/qbot_strategies.py",
    "engine/fund_flow.py",
)
# chip_signal.py 仍会计算「筹码分布」，但该因子 2026-11 起已退出评分口径
# （目录里没有它），所以不再扫描这个模块。
_NAME_RE = re.compile(r'"name"\s*:\s*"([^"]+)"')
# qbot_strategies 里不走 "name" 字面量，而是 _sig("因子名", vote, ...)
_SIG_RE = re.compile(r'_sig\(\s*"([^"]+)"')


class FactorCatalogCoverageTest(unittest.TestCase):
    def _emitted_names(self) -> set:
        emitted = set()
        for rel in _FACTOR_MODULES:
            src = (_ROOT / rel).read_text(encoding="utf-8")
            emitted |= set(_NAME_RE.findall(src))
            emitted |= set(_SIG_RE.findall(src))
        return {n for n in emitted if n and not n.startswith("model:")}

    def test_every_emitted_factor_is_in_catalog(self):
        catalog = {f["name"] for f in FACTOR_CATALOG}
        missing = sorted(self._emitted_names() - catalog)
        self.assertEqual(missing, [],
                         f"这些因子会参与投票但不在 FACTOR_CATALOG 里：{missing}")

    def test_scan_actually_finds_the_core_factors(self):
        """防止扫描失效变成永远通过的空断言。"""
        found = self._emitted_names()
        for name in ("布林线均值回归", "均线/EMA", "主力资金流",
                     "ETF份额变化"):
            self.assertIn(name, found, f"扫描没抓到 {name}，守卫形同虚设")

    def test_keys_and_names_are_unique(self):
        keys = [f["key"] for f in FACTOR_CATALOG]
        names = [f["name"] for f in FACTOR_CATALOG]
        self.assertEqual(len(keys), len(set(keys)), "因子 key 重复")
        self.assertEqual(len(names), len(set(names)), "因子名重复")

    def test_each_entry_is_displayable(self):
        for f in FACTOR_CATALOG:
            self.assertTrue(f.get("name"), f)
            self.assertTrue(f.get("key"), f)
            self.assertIsInstance(f.get("default_weight"), (int, float), f)
            self.assertTrue(f.get("description"), f)

    def test_builtin_weights_cover_catalog(self):
        weights = builtin_weights()
        self.assertEqual(set(weights), {f["name"] for f in FACTOR_CATALOG})
        self.assertAlmostEqual(weights["布林线均值回归"], 1.1)
        self.assertAlmostEqual(weights["ETF份额变化"], 1.0)


class CombineVotesUsesCatalogTest(unittest.TestCase):
    """内置组合必须和目录同源：否则目录改了、选股还按老权重算。"""

    def test_votes_follow_catalog_defaults(self):
        from backend.engine.qbot_strategies import _combine_votes
        signals = [{"name": "布林线均值回归", "vote": 1.0},
                   {"name": "ETF份额变化", "vote": -1.0}]
        weights = builtin_weights()
        total = weights["布林线均值回归"] + weights["ETF份额变化"]
        raw = (weights["布林线均值回归"] * 1.0 + weights["ETF份额变化"] * -1.0) / total
        self.assertAlmostEqual(_combine_votes(signals), 0.5 + raw * 0.35)

    def test_unknown_factor_falls_back_to_equal_weight(self):
        from backend.engine.qbot_strategies import _combine_votes
        self.assertAlmostEqual(_combine_votes([{"name": "新因子", "vote": 1.0}]),
                               0.5 + 0.35)


class CustomWeightsMergeTest(unittest.TestCase):
    """用户自定义权重必须补齐目录里没写的因子（否则新因子被静默关掉）。

    生产事故：2026-10-21 配置里只有 9 项、缺「筹码分布」，
    `compose_score` 按 `weights.get(name, 0)` 取权重 → 筹码权重恒 0。
    """

    def _weights(self, saved):
        from unittest import mock
        from backend.engine import qbot_strategies
        cfg = {"screening": {"factor_weights": saved}}
        with mock.patch("backend.config.get_config", return_value=cfg):
            return qbot_strategies._get_custom_weights()

    def test_missing_factor_gets_default_weight(self):
        out = self._weights({"布林线均值回归": 2.0})
        self.assertAlmostEqual(out["布林线均值回归"], 2.0, "用户改过的必须保留")
        self.assertAlmostEqual(out["ETF份额变化"], 1.0, "没写的因子要用默认权重")
        self.assertEqual(set(out), set(builtin_weights()))

    def test_explicit_zero_still_disables(self):
        out = self._weights({"ETF份额变化": 0, "布林线均值回归": 1.0})
        self.assertEqual(out["ETF份额变化"], 0.0, "显式 0 是「关掉」，不能被默认值覆盖")

    def test_negative_weight_preserved(self):
        out = self._weights({"RSI/StochRSI": -1.3})
        self.assertAlmostEqual(out["RSI/StochRSI"], -1.3)

    def test_unknown_name_is_ignored(self):
        out = self._weights({"momentum": 0.8, "布林线均值回归": 1.0})
        self.assertNotIn("momentum", out)
        self.assertAlmostEqual(out["布林线均值回归"], 1.0)

    def test_empty_or_all_zero_means_no_custom(self):
        self.assertIsNone(self._weights({}))
        self.assertIsNone(self._weights({"ETF份额变化": 0}))
        self.assertIsNone(self._weights({"momentum": 1.0}), "全是未知因子 → 回到内置路径")

    def test_bad_value_does_not_break(self):
        out = self._weights({"布林线均值回归": "abc", "均线/EMA": 1.2})
        self.assertAlmostEqual(out["均线/EMA"], 1.2)
        self.assertAlmostEqual(out["布林线均值回归"], 1.1, "坏值按默认权重处理")


if __name__ == "__main__":
    unittest.main()
