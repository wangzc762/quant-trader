"""对账逻辑：该报的报、不该报的不报。

误报比漏报更糟 —— 一堆假警报会把真问题埋掉，用久了就没人看了。
所以这里的重点是几个「正常但看着像异常」的场景必须保持安静。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

import backend.mysql_db as mdb
from backend.engine import reconcile as rc


def _tx(tid, date, ttype, code, qty, price, name=""):
    return {"id": tid, "purchase_date": date, "module": "手动", "trans_type": ttype,
            "stock_code": code, "stock_name": name, "quantity": qty,
            "price": price, "amount": round(price * qty, 2)}


def _hold(code, qty, avg_cost, name=""):
    return {"id": 1, "module": "手动", "stock_code": code, "stock_name": name,
            "count": qty, "avg_cost": avg_cost,
            "cost_amount": round(avg_cost * qty, 2)}


class ReconcileTest(unittest.TestCase):

    def setUp(self):
        self._orig = (mdb.get_transactions, mdb.get_holdings)

    def tearDown(self):
        mdb.get_transactions, mdb.get_holdings = self._orig

    def _run(self, txs, holds):
        mdb.get_transactions = lambda *a, **k: txs
        mdb.get_holdings = lambda *a, **k: holds
        return rc.reconcile()

    def _types(self, r, level=None):
        return sorted(i["type"] for i in r["issues"]
                      if level is None or i["level"] == level)

    # ── 不该报的场景（防误报）────────────────────────────────

    def test_clean_position_no_issues(self):
        r = self._run([_tx(1, "2026-07-01", "buy", "510880", 200, 3.25)],
                      [_hold("510880", 200, 3.25)])
        self.assertEqual(r["issues"], [], f"干净数据不该报任何问题: {r['issues']}")

    def test_closed_position_pnl_is_not_an_error(self):
        """已清仓标的买卖金额不等 = 已实现盈亏，不是不一致。"""
        r = self._run([_tx(1, "2026-06-01", "buy", "510210", 1000, 1.02),
                       _tx(2, "2026-07-01", "sell", "510210", 1000, 0.959)],
                      [])
        self.assertEqual(r["issues"], [], f"清仓盈亏不该报错: {r['issues']}")
        self.assertEqual(r["realized_total"], -61.0)
        self.assertEqual(r["realized_count"], 1)

    def test_partial_sell_cost_basis_not_flagged(self):
        """部分卖出后成本基础有口径歧义（移动加权/先进先出），不该报。"""
        r = self._run([_tx(1, "2026-06-01", "buy", "512690", 1000, 0.40),
                       _tx(2, "2026-06-10", "buy", "512690", 1000, 0.50),
                       _tx(3, "2026-07-01", "sell", "512690", 1000, 0.60)],
                      [_hold("512690", 1000, 0.45)])
        self.assertNotIn("成本额与买入额不符", self._types(r))

    def test_two_different_buys_same_day_not_duplicate(self):
        """同日两笔买入但份数/金额不同 —— 正常加仓，不是重复录入。"""
        r = self._run([_tx(1, "2026-07-01", "buy", "159611", 500, 1.07),
                       _tx(2, "2026-07-01", "buy", "159611", 300, 1.08)],
                      [_hold("159611", 800, 1.073750)])
        self.assertNotIn("疑似重复录入", self._types(r))

    # ── 该报的场景 ──────────────────────────────────────────

    def test_oversell_is_error(self):
        """卖出超过持有：A股不能做空，必然是记录错了。"""
        r = self._run([_tx(1, "2026-06-26", "buy", "512480", 300, 2.7657),
                       _tx(2, "2026-07-20", "sell", "512480", 600, 1.099)],
                      [])
        self.assertIn("卖出超过持有", self._types(r, "error"))
        self.assertIn("净持仓与流水不符", self._types(r, "error"))
        # 数据不一致时算不出已实现盈亏，必须点出来而不是默默给个错数
        self.assertIn("512480", r["realized_unknown"])
        self.assertEqual(r["realized_count"], 0)

    def test_quantity_mismatch_is_error(self):
        r = self._run([_tx(1, "2026-07-01", "buy", "510880", 200, 3.25)],
                      [_hold("510880", 300, 3.25)])
        self.assertIn("净持仓与流水不符", self._types(r, "error"))

    def test_amount_arithmetic_error(self):
        """单价 × 份数 ≠ 金额，这条记录本身就敲错了。"""
        bad = _tx(1, "2026-07-01", "buy", "510880", 200, 3.25)
        bad["amount"] = 999.99
        r = self._run([bad], [_hold("510880", 200, 3.25)])
        self.assertIn("金额与单价份数不符", self._types(r, "error"))

    def test_identical_same_day_trades_flagged_as_warning(self):
        """同日同向、份数金额完全相同 —— 提示确认，不下断言（可能是真的两笔）。"""
        r = self._run([_tx(1, "2026-07-20", "buy", "159352", 600, 1.2487),
                       _tx(2, "2026-07-20", "buy", "159352", 600, 1.2487)],
                      [_hold("159352", 1200, 1.2487)])
        self.assertIn("疑似重复录入", self._types(r, "warn"))
        self.assertEqual(self._types(r, "error"), [], "这只是待确认，不该算错误")

    def test_holding_without_transactions(self):
        r = self._run([], [_hold("600519", 100, 1400.0)])
        self.assertIn("持仓没有对应流水", self._types(r, "warn"))

    def test_holding_internal_inconsistency(self):
        """持仓表自己都对不上：成本价 × 份数 ≠ 成本额。"""
        h = _hold("510880", 200, 3.25)
        h["cost_amount"] = 1234.56
        r = self._run([_tx(1, "2026-07-01", "buy", "510880", 200, 3.25)], [h])
        self.assertIn("持仓表内部不一致", self._types(r, "warn"))

    # ── 健壮性 ──────────────────────────────────────────────

    def test_empty_data(self):
        r = self._run([], [])
        self.assertTrue(r["ok"])
        self.assertEqual((r["issues"], r["rows"], r["realized_total"]), ([], [], 0))

    def test_code_normalisation(self):
        """流水里带后缀/不足 6 位时也要能和持仓对上。"""
        r = self._run([_tx(1, "2026-07-01", "buy", "510880.SH", 200, 3.25)],
                      [_hold("510880", 200, 3.25)])
        self.assertEqual(r["issues"], [], f"代码格式不同不该被当成两只: {r['issues']}")
        self.assertEqual(len(r["rows"]), 1)

    def test_db_failure_is_reported_not_crashed(self):
        def boom(*a, **k):
            raise RuntimeError("MySQL 连不上")
        mdb.get_transactions = boom
        mdb.get_holdings = boom
        r = rc.reconcile()
        self.assertFalse(r["ok"])
        self.assertIn("MySQL", r["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
