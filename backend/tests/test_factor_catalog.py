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
    "engine/chip_signal.py",
)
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
                     "ETF份额变化", "筹码分布"):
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


if __name__ == "__main__":
    unittest.main()
