"""大盘择时：三档判定，以及换源时的数据校验。

校验那部分是重点 —— 指数直接决定「今天开不开仓」，坏数据拦不住就是真事故。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import time
import unittest
from unittest import mock

from backend.engine import market_regime as mr


def _bars(closes, start_day=1):
    """按收盘价序列造 K 线，日期递增。"""
    out = []
    for i, c in enumerate(closes):
        d = f"2026-{(start_day + i) // 28 + 1:02d}-{(start_day + i) % 28 + 1:02d}"
        out.append({"date": d, "open": c, "high": c * 1.01,
                    "low": c * 0.99, "close": c})
    return out


class SanityCheckTest(unittest.TestCase):
    """换源拿到的数据校验 —— 这一步拦不住，坏数据会直接决定开不开仓。"""

    def test_rejects_empty(self):
        self.assertFalse(mr._sane([], None))
        self.assertFalse(mr._sane([{"close": None}], None))

    def test_rejects_absurd_values(self):
        self.assertFalse(mr._sane(_bars([4000, -1, 4000]), None), "负数指数")
        self.assertFalse(mr._sane(_bars([4000, 999999, 4000]), None), "越界指数")

    def test_rejects_impossible_jump(self):
        """A股指数不会单日跳 25% —— 出现就是数据错了。"""
        self.assertFalse(mr._sane(_bars([4000, 5000]), None))
        self.assertTrue(mr._sane(_bars([4000, 4100, 4050]), None), "正常波动应通过")

    def test_rejects_drift_from_known(self):
        """和库里已知收盘价差太多 —— 宁可不用，也不能拿它决定开不开仓。"""
        self.assertFalse(mr._sane(_bars([4000, 4010, 4020]), known_close=3000))
        self.assertTrue(mr._sane(_bars([4000, 4010, 4020]), known_close=4000))

    def test_accepts_normal(self):
        self.assertTrue(mr._sane(_bars([4000 + i for i in range(30)]), 4029))


class RegimeTest(unittest.TestCase):

    def setUp(self):
        mr._cache = None
        self._load = mr._load_bars
        self._breadth = mr._breadth
        mr._breadth = lambda: None     # 隔离真实市场宽度数据

    def tearDown(self):
        mr._load_bars = self._load
        mr._breadth = self._breadth
        mr._cache = None

    def _run(self, closes):
        mr._cache = None
        mr._load_bars = lambda: (_bars(closes), "测试")
        return mr.get_regime(force=True)

    def test_uptrend_is_offensive(self):
        """稳步上涨：收盘 > MA20 > MA60，应放行满仓。"""
        r = self._run([3000 + i * 8 for i in range(90)])
        self.assertEqual(r["regime"], "进攻")
        self.assertTrue(r["allow_buy"])
        self.assertEqual(r["position_scale"], 1.0)

    def test_downtrend_is_defensive(self):
        """持续下跌：跌破两条均线，禁止新开仓（宽基指数 ETF 例外，半仓）。"""
        r = self._run([4000 - i * 8 for i in range(90)])
        self.assertEqual(r["regime"], "防御")
        self.assertFalse(r["allow_buy"], "大盘转熊必须停开仓")
        self.assertTrue(r["allow_buy_broad"], "防御档仍放行宽基指数 ETF")
        self.assertEqual(r["position_scale"], 0.5)

    def test_deep_drawdown_is_defensive(self):
        """先涨后急跌：即便还没跌破均线，深回撤也要转防御。"""
        closes = [3000 + i * 20 for i in range(70)] + [4400 - i * 60 for i in range(20)]
        r = self._run(closes)
        self.assertEqual(r["regime"], "防御")
        self.assertFalse(r["allow_buy"])

    def test_extreme_breadth_overrides_broad_exception(self):
        """市场宽度极差时 scale=0：此时还放行宽基/策略 ETF 就是「放行但买 0 股」。

        2026-10-27 复核：`allow_buy_broad` 原本只看 regime 是不是「防御」，
        而宽度极差那条分支正好把 regime 改成防御、scale 改成 0 ——
        风控会放行，仓位却算出来 0 股，信号上是一条看得见、执行不了的买入。
        """
        mr._breadth = lambda: 0.10
        r = self._run([3000 + i * 8 for i in range(90)])   # 本应是「进攻」
        self.assertEqual(r["regime"], "防御")
        self.assertEqual(r["position_scale"], 0.0)
        self.assertFalse(r["allow_buy_broad"])

    def test_insufficient_data_does_not_block(self):
        """数据不够时放行 —— 数据缺失不该变成交易禁令。"""
        r = self._run([3000 + i for i in range(10)])
        self.assertEqual(r["regime"], "未知")
        self.assertTrue(r["allow_buy"], "取不到数据不能拦住交易")
        self.assertEqual(r["position_scale"], 0.5)

    def test_insufficient_data_does_not_grant_full_size(self):
        """放行 ≠ 满仓：判断不了大盘时仓位必须降到中性档。

        原实现 allow_buy=True 且 position_scale=1.0，于是「指数源挂了」这件事
        会让唯一的择时闸门以「满仓」的方式失效。
        """
        r = self._run([3000 + i for i in range(10)])
        self.assertTrue(r["degraded"])
        self.assertLess(r["position_scale"], 1.0)
        self.assertIn("仓位", r["reason"])

    def test_no_index_data_at_all_still_capped(self):
        r = self._run([])
        self.assertEqual(r["regime"], "未知")
        self.assertEqual(r["position_scale"], 0.5)
        self.assertTrue(r["degraded"])

    def test_reason_is_explanatory(self):
        r = self._run([4000 - i * 8 for i in range(90)])
        self.assertIn("沪深300", r["reason"])
        self.assertIn("MA20", r["reason"])


class StaleSourceTest(unittest.TestCase):
    """指数源全挂时沿用过期库存 —— 结论可以给，但必须自曝其短。

    过期三天的库存算出来的「防御」和今天真实的大盘是两件事。原来的实现只
    打一行 info，`degraded` 仍是 False，看门狗与前端都看不见。
    """

    def setUp(self):
        mr._cache = None
        mr._degraded_warned = False
        mr._stale_warned = False
        self._load = mr._load_bars
        self._breadth = mr._breadth
        mr._breadth = lambda: None

    def tearDown(self):
        mr._load_bars = self._load
        mr._breadth = self._breadth
        mr._cache = None
        mr._stale_warned = False

    def test_stale_source_marks_degraded(self):
        mr._load_bars = lambda: (_bars([4000 - i * 8 for i in range(90)]), "库存(过期)")
        r = mr.get_regime(force=True)
        self.assertTrue(r["degraded"], "过期库存必须标记 degraded")
        self.assertTrue(r["stale"])
        self.assertIn("过期库存", r["reason"])
        # 档位本身不改：数据坏了就乱改闸门比不改更危险
        self.assertEqual(r["regime"], "防御")
        self.assertFalse(r["allow_buy"])

    def test_fresh_source_is_not_degraded(self):
        mr._load_bars = lambda: (_bars([4000 - i * 8 for i in range(90)]), "新浪")
        r = mr.get_regime(force=True)
        self.assertFalse(r["degraded"])
        self.assertNotIn("stale", r)

    def test_stale_warning_only_once(self):
        mr._load_bars = lambda: (_bars([4000 - i * 8 for i in range(90)]), "库存(过期)")
        with self.assertLogs("backend.engine.market_regime", level="WARNING") as cm:
            mr.get_regime(force=True)
            mr._cache = None
            mr.get_regime(force=True)
        hits = [line for line in cm.output if "过期指数库存" in line]
        self.assertEqual(len(hits), 1, f"应只提醒一次，实际 {len(hits)} 次")


class BreadthTest(unittest.TestCase):
    """市场宽度只降级不升级：普跌时即便指数走好也要压档或防御。"""

    def setUp(self):
        mr._cache = None
        self._load = mr._load_bars
        self._breadth = mr._breadth
        mr._load_bars = lambda: (_bars([3000 + i * 8 for i in range(90)]), "测试")

    def tearDown(self):
        mr._load_bars = self._load
        mr._breadth = self._breadth
        mr._cache = None

    def test_extreme_breadth_forces_defense(self):
        """上涨标的不到 20% —— 指数在涨也必须暂停开仓。"""
        mr._breadth = lambda: 0.15
        r = mr.get_regime(force=True)
        self.assertEqual(r["regime"], "防御")
        self.assertFalse(r["allow_buy"])

    def test_weak_breadth_caps_at_neutral(self):
        mr._breadth = lambda: 0.30
        r = mr.get_regime(force=True)
        self.assertEqual(r["regime"], "中性")
        self.assertEqual(r["position_scale"], 0.5)

    def test_healthy_breadth_no_downgrade(self):
        mr._breadth = lambda: 0.60
        r = mr.get_regime(force=True)
        self.assertEqual(r["regime"], "进攻")


class BreadthSampleGuardTest(unittest.TestCase):
    """`_breadth()` 必须拒绝残缺样本写出的宽度值。

    2026-10-21 生产里 `breadth=1.0`（100% 上涨）来自几十条的残缺样本；
    如果方向相反（全跌 → 0.0），大盘择时会直接判「防御」并停掉所有新开仓。
    """

    def setUp(self):
        mr._cache = None

    def _read(self, doc):
        class _Coll:
            def find_one(self, *_a, **_k):
                return doc

        class _Db:
            def __getitem__(self, _n):
                return _Coll()

        with mock.patch("backend.db.get_db", return_value=_Db()):
            return mr._breadth()

    def test_small_sample_is_rejected(self):
        self.assertIsNone(self._read({"breadth": 0.0, "rows": 3,
                                      "at": time.time()}))

    def test_missing_rows_is_rejected(self):
        # 旧文档没有 rows 字段：无法判断样本大小，宁可不采信
        self.assertIsNone(self._read({"breadth": 0.1, "at": time.time()}))

    def test_credible_sample_is_accepted(self):
        got = self._read({"breadth": 0.42, "rows": 1700, "at": time.time()})
        self.assertAlmostEqual(got, 0.42)

    def test_stale_sample_is_rejected(self):
        self.assertIsNone(self._read({"breadth": 0.42, "rows": 1700,
                                      "at": time.time() - 3 * 86400}))


class RiskIntegrationTest(unittest.TestCase):
    """风控接线：防御档拦买入，但绝不能拦卖出和止损。"""

    def setUp(self):
        self._get = mr.get_regime

    def tearDown(self):
        mr.get_regime = self._get

    def _engine(self):
        from backend.engine.risk import RiskEngine
        return RiskEngine()

    def test_defensive_blocks_buy(self):
        from backend.models import Action, Signal
        mr.get_regime = lambda force=False: {
            "regime": "防御", "allow_buy": False, "position_scale": 0.0,
            "reason": "跌破均线"}
        sig = Signal(stock_code="600519", action=Action.BUY, confidence=0.9,
                     risk_score=0.3, reasoning="测试")
        ok, why = self._engine().check_signal(sig, "sim")
        self.assertFalse(ok)
        self.assertIn("大盘防御", why)

    def test_defensive_allows_sell(self):
        """大盘转熊时更要能卖 —— 拦住卖出会把人锁在下跌里。"""
        from backend.models import Action, Signal
        mr.get_regime = lambda force=False: {
            "regime": "防御", "allow_buy": False, "position_scale": 0.0,
            "reason": "跌破均线"}
        sig = Signal(stock_code="600519", action=Action.SELL, confidence=0.9,
                     risk_score=0.3, reasoning="测试")
        ok, why = self._engine().check_signal(sig, "sim")
        self.assertNotIn("大盘", str(why or ""), "卖出不该被大盘状态拦下")

    def test_regime_failure_does_not_block(self):
        def boom(force=False):
            raise RuntimeError("指数源全挂")
        mr.get_regime = boom
        ok, why = self._engine()._check_market_regime()
        self.assertTrue(ok, "择时模块出错不该变成交易禁令")


class IndexHistoryRetentionTest(unittest.TestCase):
    """指数历史必须全量落库 —— 回测基准要回溯到 2023 甚至更早。

    旧实现只存 `rows[-500:]`，于是 `IDX000300` 的库内历史从 2024-08-06 才开始；
    回测跑 2023-11→2026-10 时基准第一根被当成窗口起点，把「2.2 年的指数」和
    「3 年的策略」相减，超额收益整个失真。这里钉住「取回多少就存多少」。
    """

    def test_full_history_is_persisted_not_just_last_500(self):
        rows = _bars([3000 + i for i in range(600)])
        saved = {}

        def _save(code, df, src="em"):
            saved["code"], saved["n"], saved["src"] = code, len(df), src
            return len(df)

        with mock.patch.object(mr, "_from_sina", return_value=(rows, "sina")), \
             mock.patch.object(mr, "_from_tx", side_effect=RuntimeError("no tx")), \
             mock.patch.object(mr, "_from_em", side_effect=RuntimeError("no em")), \
             mock.patch("backend.engine.bar_store.load_bars", return_value=None), \
             mock.patch("backend.engine.bar_store.save_bars", side_effect=_save):
            got, src = mr._load_bars()

        self.assertEqual(len(got), 600)
        self.assertEqual(src, "新浪")
        self.assertEqual(saved.get("n"), 600, "600 根都要落库，不能只留最近 500 根")
        self.assertEqual(saved.get("code"), mr.BAR_KEY)


if __name__ == "__main__":
    unittest.main(verbosity=2)
