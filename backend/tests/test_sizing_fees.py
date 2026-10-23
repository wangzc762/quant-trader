"""仓位计算必须把手续费算进现金（2026-10-23）。

`calc_buy_quantity` 按「可用现金 / 价格」取整到手，但下单时实际扣的是
`amount + commission`。满仓的最后一笔会算出「金额刚好等于现金」的数量，
台账写「可执行」，`PaperEngine.place_order` 再以「资金不足」拒掉 —— 记为
可执行却根本没成交，事后统计全是假的。
"""

import unittest
from unittest.mock import patch

from backend.engine.risk import RiskEngine


class FeeAwareSizingTest(unittest.TestCase):
    def setUp(self):
        self.engine = RiskEngine()
        self.engine.max_position_pct = 1.0
        self.engine.position_mode = "pct"
        self.engine.commission_rate = 0.0003
        self.engine.commission_min = 5.0

    def _size(self, cash, price):
        with patch("backend.engine.risk.storage.get_account",
                   return_value={"cash": float(cash)}), \
             patch.object(self.engine, "market_position_scale", return_value=1.0), \
             patch.object(self.engine, "_calc_total_assets", return_value=float(cash)), \
             patch.object(self.engine, "_get_position", return_value=None):
            return self.engine.calc_buy_quantity("510880", price)

    def test_reserves_commission_when_cash_is_exactly_enough(self):
        # 现金 1000、价 1.0：1000 股要 1000 元 + 5 元手续费，只买得起 900 股
        self.assertEqual(self._size(1000, 1.0), 900)

    def test_plenty_of_cash_not_shrunk_unnecessarily(self):
        # 现金 10 万、价 1.0：100000 股要 100000 元，手续费 30 元会让它买不起
        self.assertEqual(self._size(100000, 1.0), 99900)

    def test_fee_rate_dominates_for_large_orders(self):
        # 现金 1000 万、价 2.0：满仓 500 万股要再付 3000 元佣金，退到 4,998,500 股
        self.assertEqual(self._size(10_000_000, 2.0), 4_998_500)

    def test_zero_cash_returns_zero(self):
        self.assertEqual(self._size(0, 1.0), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
