"""实盘成交 MySQL 集成测试（隔离数据库，不连生产）。

验证「SQL 行锁 + 单事务原子性」这一组行为 —— 单纯 mock 不算证明，这里全部
跑在独立 MySQL 8 容器上（与生产彻底隔离）。

运行方式（需先准备好隔离 MySQL 并对齐 backend/mysql/docker 内 schema 与
backend/migrations/20260908_01_trade_idempotency.sql）：

    $env:QT_INTEGRATION = "1"
    python -m unittest discover -s backend/tests/integration -v

连接参数默认指向本地测试容器（127.0.0.1:33306 root/qt_test_root_pw），
可用 QT_MYSQL_TEST_HOST/PORT/USER/PASSWORD/DATABASE 覆盖。

注意：本文件默认被 unittest discover 跳过（QT_INTEGRATION 未设置时），
避免在无隔离库的环境误连生产数据库。
"""
import os
import threading
import unittest

import pymysql

_RUN = os.getenv("QT_INTEGRATION") == "1"

if _RUN:
    # 必须先于 backend.mysql_db 首次连接设置环境
    os.environ.setdefault("MYSQL_HOST", "127.0.0.1")
    os.environ.setdefault("MYSQL_PORT", os.getenv("QT_MYSQL_TEST_PORT", "33306"))
    os.environ.setdefault("MYSQL_USER", os.getenv("QT_MYSQL_TEST_USER", "root"))
    os.environ.setdefault("MYSQL_PASSWORD", os.getenv("QT_MYSQL_TEST_PASSWORD", "qt_test_root_pw"))
    os.environ.setdefault("MYSQL_DATABASE", os.getenv("QT_MYSQL_TEST_DATABASE", "home"))

    from backend import mysql_db
    from backend.engine import real_account as ra

INITIAL_CASH = 50_000.0


def _raw_conn():
    import pymysql as _pm
    return _pm.connect(
        host=os.getenv("MYSQL_HOST", "127.0.0.1"),
        port=int(os.getenv("MYSQL_PORT", "33306")),
        user=os.getenv("MYSQL_USER", "root"),
        password=os.getenv("MYSQL_PASSWORD", "qt_test_root_pw"),
        database=os.getenv("MYSQL_DATABASE", "home"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


@unittest.skipUnless(_RUN, "隔离集成测试需要 QT_INTEGRATION=1（默认跳过，防误连生产）")
class RealTradeIntegrationTest(unittest.TestCase):
    """每个用例从干净账本开始：清空持仓/流水/幂等表，重置账户汇总。"""

    def setUp(self):
        with _raw_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM holdings")
                cur.execute("DELETE FROM transactions")
                cur.execute("DELETE FROM trade_idempotency")
                cur.execute(
                    "UPDATE account_summary SET total_investment=%s, available_cash=%s, "
                    "total_current_value=0, total_profit_loss=0, profit_pct=0 WHERE id=1",
                    (INITIAL_CASH, INITIAL_CASH))
        self._reset_idem_cache()

    @staticmethod
    def _reset_idem_cache():
        ra._has_idem_table = None

    # ── 只读断言辅助 ────────────────────────────────────────────

    def _cash(self) -> float:
        s = mysql_db.get_account_summary() or {}
        return float(s.get("available_cash") or 0)

    def _holdings(self, code: str, module: str = "手动") -> dict:
        for h in mysql_db.get_holdings():
            if h.get("stock_code") == code and h.get("module") == module:
                return h
        return {}

    def _tx_count(self, code: str = None, trans_type: str = None) -> int:
        with _raw_conn() as conn:
            with conn.cursor() as cur:
                sql, params = "SELECT COUNT(*) AS n FROM transactions WHERE 1=1", []
                if code:
                    sql += " AND stock_code=%s"; params.append(code)
                if trans_type:
                    sql += " AND trans_type=%s"; params.append(trans_type)
                cur.execute(sql, tuple(params))
                return int(cur.fetchone()["n"])

    def _idem_count(self) -> int:
        with _raw_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM trade_idempotency")
                return int(cur.fetchone()["n"])

    # ── 基础原子性 ──────────────────────────────────────────────

    def test_buy_writes_everything_consistently(self):
        resp = ra.trade_buy("512690", 200, 1.2345)
        self.assertFalse(resp["idempotent"])
        self.assertEqual(resp["amount"], 246.90)     # 1.2345×200=246.90
        h = self._holdings("512690")
        self.assertEqual(int(h["count"]), 200)
        self.assertAlmostEqual(float(h["avg_cost"]), 1.2345, places=4)
        self.assertAlmostEqual(float(h["cost_amount"]), 246.90, places=2)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 246.90, places=2)
        self.assertEqual(self._tx_count("512690", "buy"), 1)
        s = mysql_db.get_account_summary()
        self.assertAlmostEqual(float(s["total_current_value"]), 246.90, places=2)

    def test_buy_twice_averages_cost(self):
        ra.trade_buy("600519", 100, 100.0)
        ra.trade_buy("600519", 100, 200.0)
        h = self._holdings("600519")
        self.assertEqual(int(h["count"]), 200)
        self.assertAlmostEqual(float(h["avg_cost"]), 150.0, places=4)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 10000 - 20000, places=2)

    def test_insufficient_cash_rolls_back(self):
        with self.assertRaises(ra.TradeError) as ctx:
            ra.trade_buy("600519", 100, 1000.0)   # 100000 > 50000
        self.assertIn("可用资金不足", str(ctx.exception))
        self.assertEqual(self._holdings("600519"), {})
        self.assertEqual(self._tx_count(), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH, places=2)

    def test_sell_insufficient_holdings_no_writes(self):
        with self.assertRaises(ra.TradeError):
            ra.trade_sell("600519", 100, 10.0)
        self.assertEqual(self._tx_count(), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH, places=2)

    def test_sell_full_and_partial(self):
        ra.trade_buy("512480", 500, 2.0, purchase_date="2026-01-05")
        with self.assertRaises(ra.TradeError):
            ra.trade_sell("512480", 600, 2.0)     # 超卖拒绝
        ra.trade_sell("512480", 200, 2.5)
        h = self._holdings("512480")
        self.assertEqual(int(h["count"]), 300)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 1000 + 500, places=2)
        ra.trade_sell("512480", 300, 2.5)         # 清仓删除行
        self.assertEqual(self._holdings("512480"), {})
        self.assertEqual(self._tx_count("512480", "sell"), 2)

    def test_purchase_date_history_and_future_rejected(self):
        ra.trade_buy("000001", 100, 10.0, purchase_date="2026-01-05")
        with _raw_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT purchase_date FROM transactions WHERE stock_code='000001'")
                self.assertEqual(str(cur.fetchone()["purchase_date"]), "2026-01-05")
        from datetime import date, timedelta
        future = (date.today() + timedelta(days=3)).isoformat()
        with self.assertRaises(ra.TradeError):
            ra.trade_buy("000001", 100, 10.0, purchase_date=future)
        with self.assertRaises(ra.TradeError):
            ra.trade_buy("000001", 100, 10.0, purchase_date="2026/01/05")

    # ── 故障注入：全量回滚 ──────────────────────────────────────

    def test_rollback_when_transaction_insert_fails(self):
        real_fn = ra._insert_transaction

        def boom(cur, purchase_date, trans_type, code, amount, price, quantity):
            raise RuntimeError("注入：流水写入失败")
        ra._insert_transaction = boom
        try:
            with self.assertRaises(ra.TradeError):
                ra.trade_buy("512690", 100, 1.0)
        finally:
            ra._insert_transaction = real_fn
        # 持仓、现金、汇总、幂等全部回滚
        self.assertEqual(self._holdings("512690"), {})
        self.assertEqual(self._tx_count(), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH, places=2)
        self.assertEqual(self._idem_count(), 0)

    def test_rollback_when_summary_recalc_crashes_after_cash_update(self):
        real_fn = ra._recalc_summary

        def boom(cur):
            raise RuntimeError("注入：汇总更新失败")
        ra._recalc_summary = boom
        try:
            with self.assertRaises(ra.TradeError):
                ra.trade_buy("512690", 100, 2.0)
        finally:
            ra._recalc_summary = real_fn
        self.assertEqual(self._holdings("512690"), {})
        self.assertEqual(self._tx_count(), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH, places=2)
        self.assertEqual(self._idem_count(), 0)

    def test_rollback_when_idempotency_record_fails(self):
        real_fn = ra._finish_idempotency

        def boom(*args, **kwargs):
            raise RuntimeError("注入：幂等记录失败")
        ra._finish_idempotency = boom
        try:
            with self.assertRaises(ra.TradeError):
                ra.trade_buy("512690", 100, 2.0, idempotency_key="k-rollback")
        finally:
            ra._finish_idempotency = real_fn
        self.assertEqual(self._holdings("512690"), {})
        self.assertEqual(self._tx_count(), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH, places=2)
        self.assertEqual(self._idem_count(), 0)

    # ── 并发：不透支 / 不超卖 / 守恒 ────────────────────────────

    def test_concurrent_buys_no_overdraft(self):
        # 200 手 × 1000 元 = 200000 > 50000：最多成交 50 手
        n_threads, qty, price = 20, 100, 10.0
        barrier = threading.Barrier(n_threads)
        results = []

        def worker(i):
            barrier.wait()
            try:
                ra.trade_buy("512690", qty, price, idempotency_key=f"buy-{i}")
                results.append("ok")
            except ra.TradeError:
                results.append("fail")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads: t.start()
        for t in threads: t.join()

        ok = results.count("ok")
        self.assertGreater(ok, 0)
        self.assertEqual(results.count("fail"), n_threads - ok)
        h = self._holdings("512690")
        self.assertEqual(int(h["count"]), ok * qty)
        cash = self._cash()
        self.assertGreaterEqual(cash, -1e-6)
        self.assertAlmostEqual(cash, INITIAL_CASH - ok * qty * price, places=2)

    def test_concurrent_sells_no_oversell(self):
        ra.trade_buy("512480", 500, 2.0)
        n_threads, qty = 8, 100
        barrier = threading.Barrier(n_threads)
        results = []

        def worker(i):
            barrier.wait()
            try:
                ra.trade_sell("512480", qty, 2.0, idempotency_key=f"sell-{i}")
                results.append("ok")
            except ra.TradeError:
                results.append("fail")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads: t.start()
        for t in threads: t.join()

        ok = results.count("ok")
        self.assertEqual(ok, 5)                     # 500 股 → 恰好 5 笔成功
        h = self._holdings("512480")
        self.assertEqual(int(h.get("count") or 0), 0)
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 1000 + ok * 200, places=2)

    def test_concurrent_withdraw_and_trade_conservation(self):
        # 初始 50000：买入 1000 元 与 出金 40000 并发 —— 两者各自都小于余额，
        # 无论先后都成功，但共享账户行锁保证两条记录一致、不互相覆盖。
        barrier = threading.Barrier(2)
        outcomes = {}

        def buy_worker():
            barrier.wait()
            try:
                ra.trade_buy("512690", 100, 10.0)
                outcomes["buy"] = "ok"
            except ra.TradeError:
                outcomes["buy"] = "fail"

        def withdraw_worker():
            barrier.wait()
            try:
                mysql_db.withdraw_cash(40000.0)
                outcomes["withdraw"] = "ok"
            except ValueError:
                outcomes["withdraw"] = "fail"

        threads = [threading.Thread(target=buy_worker), threading.Thread(target=withdraw_worker)]
        for t in threads: t.start()
        for t in threads: t.join()

        self.assertEqual(outcomes, {"buy": "ok", "withdraw": "ok"})
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 1000 - 40000, places=2)
        s = mysql_db.get_account_summary() or {}
        self.assertAlmostEqual(float(s["total_investment"]), 10000, places=2)
        self.assertAlmostEqual(float(s["total_current_value"]), 1000, places=2)
        self.assertEqual(int(self._holdings("512690")["count"]), 100)

    def test_withdraw_racing_buy_mutually_exclusive(self):
        # 初始 50000：买入 5000 元 与 出金 48000 元并发 —— 出金在买入前成功则
        # 买入失败（剩 2000 不够 5000）；买入先成功则出金失败（剩 45000 < 48000）。
        # 恰好一个成功，现金永不透支。
        barrier = threading.Barrier(2)
        pending = {}

        def buy_worker():
            barrier.wait()
            try:
                ra.trade_buy("512690", 100, 50.0)
                pending["buy"] = "ok"
            except ra.TradeError:
                pending["buy"] = "fail"

        def withdraw_worker():
            barrier.wait()
            try:
                mysql_db.withdraw_cash(48000.0)
                pending["withdraw"] = "ok"
            except ValueError:
                pending["withdraw"] = "fail"

        threads = [threading.Thread(target=buy_worker), threading.Thread(target=withdraw_worker)]
        for t in threads: t.start()
        for t in threads: t.join()

        self.assertNotEqual(pending["buy"], pending["withdraw"],
                            "买入与出金竞争时只能有一个成功，且至少一个成功")
        cash = self._cash()
        self.assertGreaterEqual(cash, -1e-6)
        if pending["buy"] == "ok":
            self.assertAlmostEqual(cash, 45000, places=2)
            self.assertEqual(int(self._holdings("512690")["count"]), 100)
        else:
            self.assertAlmostEqual(cash, 2000, places=2)
            self.assertEqual(self._holdings("512690"), {})

    # ── 幂等 ────────────────────────────────────────────────────

    def test_idempotent_replay_and_conflict(self):
        r1 = ra.trade_buy("512690", 100, 1.0, idempotency_key="k1")
        r2 = ra.trade_buy("512690", 100, 1.0, idempotency_key="k1")
        self.assertTrue(r2["idempotent"])
        self.assertEqual(r1["amount"], r2["amount"])
        h = self._holdings("512690")
        self.assertEqual(int(h["count"]), 100)      # 只记一次
        self.assertEqual(self._tx_count(), 1)
        self.assertEqual(self._idem_count(), 1)
        # 同键异参 → 冲突，且无新写入
        with self.assertRaises(ra.TradeConflictError):
            ra.trade_buy("512690", 200, 1.0, idempotency_key="k1")
        self.assertEqual(int(self._holdings("512690")["count"]), 100)
        self.assertEqual(self._tx_count(), 1)
        self.assertEqual(self._idem_count(), 1)

    def test_concurrent_same_key_same_payload(self):
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            try:
                r = ra.trade_buy("512690", 100, 1.0, idempotency_key="same")
                results.append(r)
            except ra.TradeError as e:
                results.append(e)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(len([r for r in results if isinstance(r, dict)]), 2)
        self.assertEqual(int(self._holdings("512690")["count"]), 100)  # 只有一手
        self.assertEqual(self._tx_count(), 1)
        self.assertEqual(self._idem_count(), 1)

    def test_no_key_has_no_dedup(self):
        ra.trade_buy("512690", 100, 1.0)
        ra.trade_buy("512690", 100, 1.0)
        self.assertEqual(int(self._holdings("512690")["count"]), 200)  # 无键：不承诺去重
        self.assertEqual(self._tx_count(), 2)

    # ── 多模块持仓隔离 ──────────────────────────────────────────

    def test_multi_module_holdings_isolation(self):
        with _raw_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO holdings (module,stock_code,stock_name,count,avg_cost,"
                    "cost_amount,current_price,current_amount) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    ("ETF", "512690", "酒ETF", 50, 1.0, 50.0, 1.0, 50.0))
        ra.trade_buy("512690", 100, 1.5)
        ra.trade_sell("512690", 30, 1.6)
        h_manual = self._holdings("512690", "手动")
        h_etf = self._holdings("512690", "ETF")
        self.assertEqual(int(h_manual["count"]), 70)
        self.assertEqual(int(h_etf["count"]), 50)      # 其他模块行不受影响
        self.assertAlmostEqual(self._cash(), INITIAL_CASH - 150 + 48, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)