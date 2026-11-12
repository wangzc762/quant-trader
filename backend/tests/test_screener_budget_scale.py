"""选股单标上限的大盘系数开关（`screener_cap_includes_regime_scale`）回归测试。

只测 `_allocate` 与它的配置读取辅助函数，不连 Mongo/行情/网络：
- 默认关闭时 `cap_scale=None`，分配结果与改动前完全一致，摘要里没有 cap_scale；
- 打开后单标上限 = 总资产 × max_position_pct × 系数，摘要带 cap_scale；
- 0 / 负数按 0 处理，>1 不裁剪；ctx_ok=False 路径不受影响。
"""
import unittest
from unittest.mock import patch

from backend.engine.screener import (_allocate, _config_bool, _get_cap_scale,
                                    _money_rule_text)


_UNSET = object()

# 默认账户：8000 总资产 × 20% = 1600 元单标上限；现金 10000 全可用。
_BASE = dict(ctx_ok=True, available_cash=10_000.0, total_assets=8_000.0,
             held_by_code={}, max_position_pct=0.2, max_stocks=5,
             deploy_cash_pct=1.0, lot_size=100)


def _item(code="600000", price=10.0, lot_size=100, held_mv=0.0,
          held=False, blocked=False, note=""):
    """按 `_allocate` 实际读取的键构造 prepared item（不是完整筛选行）。"""
    return {
        "code": code, "price": price,
        "lot_amount": price * lot_size if price > 0 else 0.0,
        "lot_size": lot_size, "quantity": 0,
        "_is_held": held, "_pre_blocked": blocked,
        "held_mv": held_mv, "allocation_note": note,
    }


def _run(items, **overrides):
    """调用 `_allocate`；`cap_scale` 不传 = 走参数的默认 None。"""
    cap_scale = overrides.pop("cap_scale", _UNSET)
    kwargs = dict(_BASE)
    kwargs.update(overrides)
    if cap_scale is not _UNSET:
        kwargs["cap_scale"] = cap_scale
    return _allocate(items, **kwargs)


class AllocateDefaultTest(unittest.TestCase):
    def test_default_none_matches_omitted_and_has_no_key(self):
        """不传 cap_scale 与显式传 None 的结果（含副作用）逐项一致。"""
        items_a = [_item(code="600000", price=10.0)]
        items_b = [_item(code="600000", price=10.0)]
        summary_a = _run(items_a)
        summary_b = _run(items_b, cap_scale=None)
        self.assertEqual(summary_a, summary_b)
        self.assertEqual(items_a, items_b)      # quantity/note/_max_qty/_addable 全等
        self.assertNotIn("cap_scale", summary_a)
        # 默认口径仍是 1600 元上限：100 股一手买得起
        self.assertEqual(items_a[0]["quantity"], 100)
        self.assertEqual(summary_a["budget_remaining"], 9_000.0)

    def test_half_scale_cuts_the_only_affordable_lot(self):
        """total=8000、pct=0.2、price=10：默认 1600→100 股，半仓 800→0 股。"""
        items = [_item(price=10.0)]
        _run(items)
        self.assertEqual(items[0]["quantity"], 100)

        items = [_item(price=10.0)]
        summary = _run(items, cap_scale=0.5)
        # 半仓后单标上限 800 元 < 一手 1000 元：一手都买不了。任务描述里的
        # 「100→0 或 200→100」在这组输入下实际就是 100→0（按一手取整）。
        self.assertEqual(items[0]["quantity"], 0)
        self.assertEqual(items[0]["allocation_note"], "一手金额超过单标总仓位上限")
        self.assertEqual(summary["cap_scale"], 0.5)

    def test_half_scale_halves_affordable_lots(self):
        """price=8（一手 800 元）：默认 1600//800=2 手→200 股，半仓 800//800=1 手→100 股。"""
        items = [_item(price=8.0)]
        _run(items)
        self.assertEqual(items[0]["quantity"], 200)

        items = [_item(price=8.0)]
        _run(items, cap_scale=0.5)
        self.assertEqual(items[0]["quantity"], 100)

    def test_summary_carries_effective_cap_scale(self):
        summary = _run([_item(price=10.0)], cap_scale=0.5)
        self.assertIn("cap_scale", summary)
        self.assertEqual(summary["cap_scale"], 0.5)
        # 预算口径不受系数影响（deploy_cash_pct / budget_total 保持原样）
        self.assertEqual(summary["deploy_budget"], 10_000.0)
        self.assertEqual(summary["budget_remaining"], 10_000.0)

    def test_zero_scale_blocks_every_symbol_with_one_lot_note(self):
        items = [_item(code=f"60000{i}", price=price)
                 for i, price in enumerate((10.0, 20.0, 50.0))]
        summary = _run(items, cap_scale=0)
        for it in items:
            self.assertEqual(it["quantity"], 0)
            self.assertEqual(it["allocation_note"], "一手金额超过单标总仓位上限")
        self.assertEqual(summary["cap_scale"], 0.0)

    def test_negative_scale_is_treated_as_zero(self):
        items = [_item(price=10.0)]
        summary = _run(items, cap_scale=-1.0)
        self.assertEqual(items[0]["quantity"], 0)
        self.assertEqual(items[0]["allocation_note"], "一手金额超过单标总仓位上限")
        self.assertEqual(summary["cap_scale"], 0.0)

    def test_scale_above_one_is_not_clipped(self):
        """>1 允许放大：1600 × 2 = 3200 元 → 300 股（预算 10000 足够 3 手）。"""
        items = [_item(price=10.0)]
        summary = _run(items, cap_scale=2.0)
        self.assertEqual(items[0]["quantity"], 300)
        self.assertEqual(summary["cap_scale"], 2.0)

    def test_ctx_not_ok_path_is_unaffected(self):
        """ctx_ok=False：数量清零、原有 note 不动；系数只被摘要带出。"""
        items = [_item(price=10.0, note="账户读取失败")]
        summary = _run(items, ctx_ok=False, cap_scale=0.5)
        self.assertEqual(items[0]["quantity"], 0)
        self.assertEqual(items[0]["allocation_note"], "账户读取失败")
        self.assertEqual(summary, {
            "deploy_budget": 10_000.0, "budget_remaining": 10_000.0,
            "held_count": 0, "new_slots": 0, "max_stocks": 5,
            "cap_scale": 0.5,
        })

        # 默认关闭时该路径的摘要与改动前一致（没有 cap_scale 键）
        plain = _run([_item(price=10.0, note="账户读取失败")], ctx_ok=False)
        self.assertNotIn("cap_scale", plain)


class ConfigSwitchTest(unittest.TestCase):
    """配置解析：YAML 里字符串 "false"/"0" 不能被 bool() 当成真。"""

    def test_config_bool_truthiness(self):
        cases = [
            (None, False), ("false", False), ("FALSE", False), (" 0 ", False),
            (False, False), (0, False), ("", False),
            ("true", True), ("TRUE", True), (" 1 ", True), (True, True),
            (1, True), ("yes", True), (2, True),
        ]
        for raw, expected in cases:
            self.assertIs(_config_bool(raw), expected, msg=repr(raw))

    @patch("backend.config.get_config")
    def test_switch_off_returns_none(self, mock_get_config):
        for raw in (False, "false", "0", 0, None):
            mock_get_config.return_value = {"screener_cap_includes_regime_scale": raw}
            self.assertIsNone(_get_cap_scale(), msg=repr(raw))
        mock_get_config.return_value = {}       # 键缺失 = 默认关闭
        self.assertIsNone(_get_cap_scale())

    @patch("backend.engine.risk.RiskEngine")
    @patch("backend.config.get_config")
    def test_switch_can_live_in_screening_section(self, mock_get_config, mock_engine_cls):
        mock_get_config.return_value = {
            "screening": {"screener_cap_includes_regime_scale": True}}
        mock_engine_cls.return_value.market_position_scale.return_value = 0.5
        self.assertEqual(_get_cap_scale(), 0.5)

    @patch("backend.engine.risk.RiskEngine")
    @patch("backend.config.get_config")
    def test_top_level_switch_wins_over_screening_section(self, mock_get_config,
                                                          mock_engine_cls):
        mock_get_config.return_value = {
            "screener_cap_includes_regime_scale": False,
            "screening": {"screener_cap_includes_regime_scale": True}}
        self.assertIsNone(_get_cap_scale())     # 顶层明确关，不再看 screening
        mock_engine_cls.assert_not_called()

    @patch("backend.engine.risk.RiskEngine")
    @patch("backend.config.get_config")
    def test_switch_on_uses_risk_scale(self, mock_get_config, mock_engine_cls):
        mock_get_config.return_value = {"screener_cap_includes_regime_scale": "true"}
        mock_engine_cls.return_value.market_position_scale.return_value = 0.5
        self.assertEqual(_get_cap_scale(), 0.5)

    @patch("backend.engine.risk.RiskEngine")
    @patch("backend.config.get_config")
    def test_risk_scale_failure_falls_back_to_one(self, mock_get_config, mock_engine_cls):
        mock_get_config.return_value = {"screener_cap_includes_regime_scale": True}
        mock_engine_cls.return_value.market_position_scale.side_effect = RuntimeError("boom")
        with self.assertLogs("backend.engine.screener", level="WARNING"):
            self.assertEqual(_get_cap_scale(), 1.0)

    @patch("backend.config.get_config", side_effect=RuntimeError("no config"))
    def test_config_read_failure_returns_none(self, _mock_get_config):
        with self.assertLogs("backend.engine.screener", level="WARNING"):
            self.assertIsNone(_get_cap_scale())


if __name__ == "__main__":
    unittest.main()


class MoneyRuleTextTest(unittest.TestCase):
    """口径说明文本必须写出折算后的真实上限。

    选股按总资产×max_position_pct 发名额、下单再乘大盘系数；说明里只写未折算
    的数，用户会看到「上限 1,120 元」而实际只下 560 元（线上账户 2026-11 的
    口径矛盾）。
    """

    def _text(self, **overrides):
        kwargs = dict(total_assets=8_000.0, available_cash=10_000.0,
                      deploy_cash_pct=1.0, max_position_pct=0.2, max_stocks=5,
                      lot_size=100, held_count=0, new_slots=5,
                      deploy_budget=10_000.0)
        kwargs.update(overrides)
        return _money_rule_text(**kwargs)

    def test_default_has_no_scaled_clause(self):
        text = self._text()
        self.assertIn("1600.00", text)
        self.assertNotIn("折算", text)

    def test_half_scale_reports_both_numbers(self):
        text = self._text(cap_scale=0.5)
        self.assertIn("1600.00", text, "未折算的原上限仍要写，便于对账")
        self.assertIn("×0.50", text)
        self.assertIn("800.00", text, "实际单标上限")
        self.assertIn("screener_cap_includes_regime_scale", text)

    def test_zero_scale_is_reported_as_zero_cap(self):
        text = self._text(cap_scale=0.0)
        self.assertIn("×0.00", text)
        self.assertIn("0.00 元", text)
