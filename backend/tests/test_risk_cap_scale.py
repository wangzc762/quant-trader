"""下单侧不再重复折算大盘系数（`screener_cap_includes_regime_scale`）的回归测试。

背景：选股侧 `_allocate_deploy_budget` 在开关打开时已经把大盘档位系数折进单标
上限（cap = 总资产 × max_position_pct × 系数），而下单侧
`RiskEngine.calc_buy_quantity_real` 原来**无条件**再乘一次
`market_position_scale()` —— 同一个系数乘两次，中性档就是 0.5 × 0.5 = 0.25：
选股按 800 元发名额、下单只给 400 元，一半额度凭空消失。

本文件只测 `calc_buy_quantity_real` 与它的配置读取辅助函数：
- 不连 MySQL：打桩 `backend.mysql_db.account_equity`；
- 不连 Mongo：打桩 `backend.config.get_config`（配置入口与 screener 同一个）；
- 不碰行情：ATR 用例打桩 `backend.engine.qbot_strategies.calc_atr`。

注意两个打桩目标不是一回事：`RiskEngine.__init__` 用的是 risk.py 模块级
`from backend.config import get_config`，所以构造引擎要打 `backend.engine.risk.get_config`；
而开关的读取函数是**函数内 import**，所以算数量时要打 `backend.config.get_config`。
"""
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from backend.engine import risk as risk_mod
from backend.engine.risk import RiskEngine

# 账户 10 万总资产 × 单标 20% = 未折算上限 2 万元；中性档系数 0.5 → 1 万元。
_TOTAL_ASSETS = 100_000.0
_PRICE = 10.0
_LOT = 100
_SCALE = 0.5

# 构造引擎用的最小配置：只取内存字典，不读 YAML / Mongo。
_RISK_CFG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5, "min_confidence": 0.5,
        "max_daily_loss_pct": 0.05, "stop_loss_pct": 0.05,
        "take_profit_pct": 0.15,
    },
    "matching": {},
}


@contextmanager
def _stubbed_env(*, config=None, config_error=None, scale=_SCALE,
                 total_assets=_TOTAL_ASSETS, atr=None):
    """打桩外部依赖；yield 出 `market_position_scale` 的 mock 以便断言调用次数。"""
    patches = [
        patch("backend.mysql_db.account_equity", return_value=total_assets),
        patch.object(RiskEngine, "market_position_scale", return_value=scale),
    ]
    if config_error is not None:
        patches.append(patch("backend.config.get_config", side_effect=config_error))
    else:
        patches.append(patch("backend.config.get_config", return_value=config or {}))
    if atr is not None:
        patches.append(patch("backend.engine.qbot_strategies.calc_atr",
                             return_value=atr))
    started = [p.start() for p in patches]
    try:
        yield started[1]                    # market_position_scale 的 mock
    finally:
        for p in reversed(patches):
            p.stop()


def _engine(position_mode="pct"):
    """构造 RiskEngine（配置走内存字典，避免读 YAML/Mongo 影响确定性）。"""
    with patch("backend.engine.risk.get_config", return_value=_RISK_CFG):
        eng = RiskEngine()
    eng.position_mode = position_mode
    eng.max_position_pct = 0.2
    eng.atr_risk_pct = 0.01
    eng.regime_position_scale = True
    return eng


class RiskCapScaleQuantityTest(unittest.TestCase):
    """百分比模式：开关关闭与改动前逐项一致，打开时不重复折算。"""

    def setUp(self):
        risk_mod._CAP_SCALE_WARNED.clear()
        self.eng = _engine("pct")

    def _qty(self, config, holdings=None):
        with _stubbed_env(config=config) as scale_mock:
            qty = self.eng.calc_buy_quantity_real(
                "600519", _PRICE, holdings or [],
                {"available_cash": 200_000.0})
        return qty, scale_mock

    def test_switch_off_matches_pre_change_quantity(self):
        """关闭（默认）：10 万 × 20% × 0.5 = 1 万 → 1000 股，系数照乘一次。"""
        qty, scale_mock = self._qty({})
        self.assertEqual(qty, int(_TOTAL_ASSETS * 0.2 * _SCALE / _PRICE / _LOT) * _LOT)
        self.assertEqual(qty, 1_000)
        scale_mock.assert_called_once_with()

    def test_switch_on_does_not_fold_the_scale_again(self):
        """打开：选股侧已按 1 万发名额，下单侧按未折算的 2 万算，不再乘 0.5。

        双重折算的错值是 500 股（2 万 × 0.5 × 0.5 = 5000 元）；只折一次的
        终值由选股侧的 cap 决定：min(2000, 1000) = 1000 股。
        """
        qty, scale_mock = self._qty({"screener_cap_includes_regime_scale": True})
        self.assertEqual(qty, 2_000)
        self.assertNotEqual(qty, 500, "又乘了一次 0.5（0.25 那个 bug）")
        scale_mock.assert_not_called()
        # 选股侧 cap（已折一次）与下单侧额度取小 = 只折一次的结果
        screener_cap_qty = int(_TOTAL_ASSETS * 0.2 * _SCALE / _PRICE / _LOT) * _LOT
        self.assertEqual(min(qty, screener_cap_qty), 1_000)

    def test_switch_off_and_on_differ_by_exactly_one_scale(self):
        """两边的差额必须正好是那一次 0.5（1 万元 = 1000 股），不是 3/4 或 1/4。"""
        off_qty, _ = self._qty({})
        on_qty, _ = self._qty({"screener_cap_includes_regime_scale": True})
        self.assertEqual(on_qty - off_qty, 1_000)

    def test_real_screener_allocation_is_not_cut_in_half_again(self):
        """端到端：真实 `_allocate`（cap_scale=0.5）发的名额，下单侧不能再砍一半。"""
        from backend.engine.screener import _allocate
        items = [{
            "code": "600519", "price": _PRICE, "lot_amount": _PRICE * _LOT,
            "lot_size": _LOT, "quantity": 0, "_is_held": False,
            "_pre_blocked": False, "held_mv": 0.0, "allocation_note": "",
        }]
        _allocate(items, ctx_ok=True, available_cash=200_000.0,
                  total_assets=_TOTAL_ASSETS, held_by_code={},
                  max_position_pct=0.2, max_stocks=5, deploy_cash_pct=1.0,
                  lot_size=_LOT, cap_scale=_SCALE)
        plan_qty = items[0]["quantity"]
        self.assertEqual(plan_qty, 1_000, "选股侧已按 1 万上限发 1000 股")
        qty, _ = self._qty({"screener_cap_includes_regime_scale": True})
        self.assertEqual(min(qty, plan_qty), plan_qty,
                         "下单侧把选股名额又砍了一半（0.25 那个 bug）")


class RiskCapScaleConfigTest(unittest.TestCase):
    """配置解析与选股侧等价：字符串、嵌套段、顶层优先、异常按关闭。"""

    def setUp(self):
        risk_mod._CAP_SCALE_WARNED.clear()
        self.eng = _engine("pct")

    def _qty(self, config=None, *, config_error=None):
        with _stubbed_env(config=config, config_error=config_error) as scale_mock:
            qty = self.eng.calc_buy_quantity_real(
                "600519", _PRICE, [], {"available_cash": 200_000.0})
        return qty, scale_mock

    def test_string_true_enables_the_switch(self):
        qty, scale_mock = self._qty(
            {"screener_cap_includes_regime_scale": "true"})
        self.assertEqual(qty, 2_000)
        scale_mock.assert_not_called()

    def test_string_false_keeps_the_switch_off(self):
        qty, scale_mock = self._qty(
            {"screener_cap_includes_regime_scale": "false"})
        self.assertEqual(qty, 1_000)
        scale_mock.assert_called_once_with()

    def test_switch_can_live_in_screening_section(self):
        qty, _ = self._qty(
            {"screening": {"screener_cap_includes_regime_scale": True}})
        self.assertEqual(qty, 2_000)

    def test_top_level_switch_wins_over_screening_section(self):
        qty, _ = self._qty({
            "screener_cap_includes_regime_scale": False,
            "screening": {"screener_cap_includes_regime_scale": True}})
        self.assertEqual(qty, 1_000)

    def test_config_read_failure_falls_back_to_off(self):
        """读配置抛异常 → 按关闭处理（照常乘系数），不崩，并 warning 一次。"""
        with self.assertLogs("backend.engine.risk", level="WARNING") as cm:
            qty, scale_mock = self._qty(config_error=RuntimeError("no config"))
        self.assertEqual(qty, 1_000)
        scale_mock.assert_called_once_with()
        self.assertEqual(len(cm.records), 1)
        self.assertIn("screener_cap_includes_regime_scale",
                      cm.records[0].getMessage())

    def test_config_failure_warns_only_once_per_process(self):
        """`calc_buy_quantity_real` 每轮都跑：同一个问题不能每次都刷日志。"""
        with self.assertLogs("backend.engine.risk", level="WARNING") as cm:
            for _ in range(3):
                qty, _ = self._qty(config_error=RuntimeError("boom"))
                self.assertEqual(qty, 1_000)
        self.assertEqual(len(cm.records), 1, "同一个问题只该 warning 一次")

    def test_unparsable_string_is_handled_like_screener(self):
        """"yes" 这类字符串与选股侧同口径走 bool()（= 真），并只提示一次。"""
        with self.assertLogs("backend.engine.risk", level="WARNING") as cm:
            qty, _ = self._qty({"screener_cap_includes_regime_scale": "yes"})
        self.assertEqual(qty, 2_000)
        self.assertEqual(len(cm.records), 1)

    def test_config_bool_matches_screener_implementation(self):
        """逐值比对 screener 的同名函数：两边解析一旦漂移就又是 0.25 那个 bug。"""
        from backend.engine.screener import _config_bool as screener_config_bool
        cases = [None, False, True, 0, 1, 2, 0.0, 0.5, "", " ", "false", "FALSE",
                 " 0 ", "true", "TRUE", " 1 ", "yes", "off", [], {}]
        for raw in cases:
            self.assertIs(risk_mod._config_bool(raw), screener_config_bool(raw),
                          msg=repr(raw))


class RiskCapScaleAtrTest(unittest.TestCase):
    """ATR 模式：开关打开时 `risk_amount` 与 `max_by_pct` 里的 scale 都取 1.0。"""

    def setUp(self):
        risk_mod._CAP_SCALE_WARNED.clear()
        self.eng = _engine("atr")

    def _qty(self, config, atr=0.5):
        with _stubbed_env(config=config, atr=atr) as scale_mock:
            qty = self.eng.calc_buy_quantity_real(
                "600519", _PRICE, [], {"available_cash": 200_000.0})
        return qty, scale_mock

    def test_atr_switch_off_keeps_the_half_scale(self):
        """风险额 10 万 × 1% × 0.5 = 500 元 / ATR 0.5 = 1000 股，上限同为 1000。"""
        qty, scale_mock = self._qty({})
        self.assertEqual(qty, 1_000)
        scale_mock.assert_called_once_with()

    def test_atr_switch_on_treats_scale_as_one(self):
        """风险额 10 万 × 1% = 1000 元 / 0.5 = 2000 股，上限 2 万 → 2000 股。

        若这里还乘 0.5，两条路径都会算成 1000 股 —— 正是要修的双重折算。
        """
        qty, scale_mock = self._qty(
            {"screener_cap_includes_regime_scale": True})
        self.assertEqual(qty, 2_000)
        scale_mock.assert_not_called()


class RiskCapScaleHoldingTest(unittest.TestCase):
    """已有底仓时 `already` 扣减照旧：扣的是市值，与是否折算系数无关。"""

    def setUp(self):
        risk_mod._CAP_SCALE_WARNED.clear()
        self.eng = _engine("pct")
        # 底仓 500 股 × 成本 10 元 = 5000 元市值
        self.holdings = [{"stock_code": "600519", "count": 500, "avg_cost": 10.0}]

    def _qty(self, config):
        with _stubbed_env(config=config) as scale_mock:
            qty = self.eng.calc_buy_quantity_real(
                "600519", _PRICE, self.holdings, {"available_cash": 200_000.0})
        return qty, scale_mock

    def test_existing_position_is_deducted_after_the_scale_decision(self):
        """关闭：1 万 − 5000 = 5000 → 500 股；打开：2 万 − 5000 = 1.5 万 → 1500 股。"""
        off_qty, _ = self._qty({})
        on_qty, _ = self._qty({"screener_cap_includes_regime_scale": True})
        self.assertEqual(off_qty, 500)
        self.assertEqual(on_qty, 1_500)
        self.assertEqual(on_qty - off_qty, 1_000,
                         "差额应等于少乘的那一次 0.5（1 万元）")

    def test_existing_position_larger_than_cap_returns_zero(self):
        """底仓市值已超上限时仍返回 0，不会因为开关打开就买得进去。"""
        holdings = [{"stock_code": "600519", "count": 5_000, "avg_cost": 10.0}]
        with _stubbed_env(config={"screener_cap_includes_regime_scale": True}):
            qty = self.eng.calc_buy_quantity_real(
                "600519", _PRICE, holdings, {"available_cash": 200_000.0})
        self.assertEqual(qty, 0)


class RiskCapScaleMarketScaleTest(unittest.TestCase):
    """`market_position_scale()` 本身的语义不变（其他调用点还在用）。"""

    def setUp(self):
        risk_mod._CAP_SCALE_WARNED.clear()

    def test_regime_position_scale_false_still_returns_one(self):
        eng = _engine("pct")
        eng.regime_position_scale = False
        self.assertEqual(eng.market_position_scale(), 1.0)

    def test_regime_position_scale_true_reads_market_regime(self):
        eng = _engine("pct")
        eng.regime_position_scale = True
        with patch("backend.engine.market_regime.get_regime",
                   return_value={"position_scale": 0.5}):
            self.assertEqual(eng.market_position_scale(), 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
