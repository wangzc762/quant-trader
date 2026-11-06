"""回测大盘闸门（`config["market_regime"]`）：把生产的风控接进回测。

背景：生产买入链路有两道大盘闸门 ——
`risk.py::_check_market_regime`（防御档 `allow_buy=False`，只放行宽基/策略型
ETF 且半仓）与 `risk.py::market_position_scale`（中性档 0.5、未知档也 0.5），
在 risk.py 的四处 sizing 里乘进 `total_assets * max_position_pct`。回测里原本
一处都没有：每天照样按 0.60 线满仓买入，于是 ytd 窗口 −24.85%、19 笔里 13 笔
止损 —— 生产在防御档根本不会开新仓。

开关默认关闭。打开后（`BacktestEngine._simulate_day` 第 4 段）：
- 用**决策日** D 调 `regime_as_of(D)`（D 收盘定、D+1 开盘成交，不能拿执行日
  的档位）；同一天多只候选只问一次（按日期缓存）。
- 防御档：个股/行业 ETF 跳过（`blocked_buys` 逐只计数），宽基/策略型 ETF
  放行但仓位乘 0.5；其余档位允许买入、仓位乘 position_scale。
- 系数随 `pending_buys` 的 `position_scale` 带到 `_execute_buy`，只乘一次
  `max_by_pct`；现金不足回退那段不重复乘。
- 评分、0.60 买入线、排序、top_n/ETF 配额都不动，也不从更低名次回填。
- `regime_as_of` 导入失败/抛异常 → 当日按「无闸门」放行（scale=1.0），只把
  `regime_errors` +1，回测照常跑完。

口径（`metrics["market_regime"]`，只有开关打开时才出现）：
- `regime_days`：实际问过 regime_as_of 的决策日计数（按日期去重），四键
  （进攻/中性/防御/未知）恒在且含 0。「未知」是 market_regime 自己的真实档位
  （指数数据不足），不是「没算」；取档失败的日子只进 `regime_errors`，不落桶。
- `blocked_buys`：决策时被闸门拦下的候选只数（逐只，不是天数）。
- `scaled_buys`：真正成交且 position_scale < 1.0 的买入笔数（取不到价/现金
  不足没成交的不算）。
- `regime_errors`：取档失败 + 防御档 ETF 分类失败的次数（同一天只计一次）。

全部打桩，不联网、不连库：`evaluate_symbol` / `get_open_price` /
`get_close_price` / `extract_features` / `bar_store` 全部 mock；`regime_as_of`
与 `_classify_etf` 打的是**模块属性**（实现里是运行时惰性 import，所以 patch
`backend.engine.market_regime.regime_as_of` 这类模块属性才会生效）。fixture
写法与 `test_backtest_candidate_days.py` 一致。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

# 引擎初始化 / 卖出印花税都会读全局配置。打桩掉，避免测试去读 config.yaml、
# 更避免 get_db() 去连 MongoDB。
APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003, "commission_min": 5.0,
        "stamp_duty_rate": 0.001, "lot_size": 100,
    },
}

# 最小 universe：三只个股。止损/止盈放宽到 50%，价格不动时不会误触发平仓，
# 成交只取决于打桩的分数与大盘闸门。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}


def _cfg(**overrides) -> dict:
    """BASE_CFG 的深拷贝改法：risk_overrides / universe 不共享可变对象。"""
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


def _score_map(mapping: dict):
    """evaluate_symbol 的打桩：按代码给分；未列出的代码给 0.4（不过线）。"""

    def fake_eval(code, instrument_type=None, *, as_of_date=None):
        return {"score": mapping.get(str(code), 0.4), "signals": [],
                "evaluable": True}

    return fake_eval


def _regime(name: str, **overrides) -> dict:
    """构造 regime_as_of 的返回值，键与 market_regime 的契约一致。"""
    data = {
        "regime": name,
        "allow_buy": name != "防御",
        "position_scale": {"进攻": 1.0, "中性": 0.5, "防御": 0.5, "未知": 0.5}[name],
        "allow_buy_broad": True,
        "reason": f"test-{name}",
        "source": "test",
        "date": "2026-01-05",
        "close": 4000.0,
        "ma20": 4050.0,
        "ma60": 4100.0,
        "drawdown_pct": -3.0,
        "degraded": name == "未知",
        "breadth": None,
    }
    data.update(overrides)
    return data


DEFENSE = _regime("防御")
NEUTRAL = _regime("中性")
ATTACK = _regime("进攻")
UNKNOWN = _regime("未知")


class _RegimeEngineCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features（会真去拉 K 线）、K 线库快照。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 读基准 K 线；_data_snapshot 读
            # daily_bars 集合。都返回 None/空：不联网、不连库，也不影响断言。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self, eval_fn, *, open_price=10.0, close_price=10.0):
        """打桩评分与行情价格，返回一个可直接 with 的 ExitStack。"""
        stack = ExitStack()
        # evaluate_symbol 在 backtest 模块里是转发函数，patch 这个名字生效。
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=eval_fn))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", return_value=open_price))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", return_value=close_price))
        return stack

    def _patch_regime(self, target):
        """patch market_regime 的模块属性。

        `create=True`：market_regime 的 `regime_as_of` 由另一个 worker 加，测试
        不能依赖它此刻已经落地；实现里是运行时 `from ... import regime_as_of`，
        取的就是模块属性，所以这样打桩在函数上线前后都生效。
        """
        return mock.patch("backend.engine.market_regime.regime_as_of",
                          target, create=True)

    def _patch_classify_etf(self, fn):
        """patch 选股引擎的 ETF 分类（实现里同样是运行时惰性 import）。"""
        return mock.patch("backend.engine.screener._classify_etf",
                          side_effect=fn)

    def _buys(self, eng):
        return [o for o in eng.orders if o["action"] == "买入"]


class DefaultOffTest(_RegimeEngineCase):
    """默认关闭：一次 regime_as_of 都不调，metrics 里没有这个键。"""

    def test_default_off_never_queries_regime_and_adds_no_key(self):
        eng = self._engine()
        self.assertFalse(eng.market_regime, "缺省必须是关闭")

        # 会抛异常的桩：一旦被调用，spy 会记下来 —— 即使实现把异常吞掉，
        # 下面的 assert_not_called 也会失败。用 assert_not_called 而不是让异常
        # 冒出来，是因为实现本来就该兜住异常（兜住 ≠ 允许调用）。
        spy = mock.Mock(side_effect=AssertionError(
            "market_regime 关闭时不允许调用 regime_as_of"))

        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(spy):
            eng._simulate_day("2026-01-05")     # 收盘决策
            eng._simulate_day("2026-01-06")     # 次日开盘成交

        spy.assert_not_called()
        self.assertEqual(eng._regime_cache, {})
        self.assertEqual(eng.blocked_buys, 0)
        self.assertEqual(eng.regime_errors, 0)
        self.assertEqual(list(eng.regime_days.values()), [0, 0, 0, 0])

        buys = self._buys(eng)
        self.assertEqual(len(buys), 1)
        # 满仓：100_000 × 0.2 / 10 / 100 × 100 = 2000 股，没打折
        self.assertEqual(buys[0]["quantity"], 2000)
        self.assertEqual(eng.pending_buys, [])

        metrics = eng._build_result("done")["metrics"]
        self.assertNotIn("market_regime", metrics)
        # 错误路径同样不能凭空多键
        self.assertNotIn("market_regime",
                         eng._build_result("error", "boom")["metrics"])


class DefenseStocksTest(_RegimeEngineCase):
    """防御档 + 个股：不产生买入单，blocked_buys 逐只计数。"""

    def test_defense_blocks_individual_stocks(self):
        eng = self._engine(market_regime=True, record_candidates=True)

        with self._patches(_score_map({"600519": 0.9, "000858": 0.8,
                                       "601318": 0.7})), \
                self._patch_regime(mock.Mock(return_value=DEFENSE)), \
                self._patch_classify_etf(lambda code: "etf_sector"):
            eng._simulate_day("2026-01-05")
            self.assertEqual(eng.pending_buys, [], "防御档不该给个股排队买单")
            self.assertEqual(eng.blocked_buys, 3, "三只过线候选都被拦下")
            self.assertEqual(eng.regime_days,
                             {"进攻": 0, "中性": 0, "防御": 1, "未知": 0})

            eng._simulate_day("2026-01-06")

        self.assertEqual(self._buys(eng), [], "次日开盘也买不到任何个股")
        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["market_regime"], {
            "enabled": True,
            "regime_days": {"进攻": 0, "中性": 0, "防御": 2, "未知": 0},
            "blocked_buys": 6,          # 两个决策日 × 3 只
            "scaled_buys": 0,
            "regime_errors": 0,
        })
        # 拦下留痕不发明新 reason：passed>0 且 buyable==0 走既有 no_slot
        rows = metrics["candidate_days"]
        self.assertEqual([r["reason"] for r in rows], ["no_slot", "no_slot"])
        self.assertEqual(metrics["candidate_reasons"]["no_slot"], 2)

    def test_classifier_failure_blocks_and_counts_error(self):
        """分类器挂了 → 保守按非宽基（防御档不放行），异常进 regime_errors。"""
        eng = self._engine(market_regime=True,
                           universe=["600519"], top_n=1)

        def boom(code):
            raise RuntimeError("screener 不可用")

        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=DEFENSE)), \
                self._patch_classify_etf(boom):
            eng._simulate_day("2026-01-05")

        self.assertEqual(eng.pending_buys, [])
        self.assertEqual(eng.blocked_buys, 1)
        self.assertEqual(eng.regime_errors, 1)
        self.assertEqual(eng._build_result("done")["metrics"]["market_regime"]
                         ["regime_errors"], 1)


class DefenseBroadEtfTest(_RegimeEngineCase):
    """防御档 + 宽基 ETF：允许买入，但成交股数约为满仓的一半。"""

    def test_defense_allows_broad_etf_at_half_size(self):
        eng = self._engine(market_regime=True,
                           universe=["510300", "600519"])

        def classify(code):
            return "etf_broad" if code == "510300" else "etf_sector"

        with self._patches(_score_map({"510300": 0.9, "600519": 0.8})), \
                self._patch_regime(mock.Mock(return_value=DEFENSE)), \
                self._patch_classify_etf(classify):
            eng._simulate_day("2026-01-05")
            self.assertEqual([b["code"] for b in eng.pending_buys], ["510300"])
            self.assertEqual(eng.pending_buys[0]["position_scale"], 0.5)
            self.assertEqual(eng.blocked_buys, 1, "个股仍被拦下")

            eng._simulate_day("2026-01-06")

        buys = self._buys(eng)
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["code"], "510300")
        # 满仓 2000 股 × 0.5 = 1000 股
        self.assertEqual(buys[0]["quantity"], 1000)
        self.assertEqual(eng.scaled_buys, 1)
        metrics = eng._build_result("done")["metrics"]["market_regime"]
        self.assertEqual(metrics["scaled_buys"], 1)
        self.assertEqual(metrics["regime_days"],
                         {"进攻": 0, "中性": 0, "防御": 2, "未知": 0})


class NeutralTest(_RegimeEngineCase):
    """中性档 + 个股：允许买入，但股数减半（position_scale=0.5）。"""

    def test_neutral_halves_individual_stock_position(self):
        eng = self._engine(market_regime=True, universe=["600519"], top_n=1)

        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=NEUTRAL)):
            eng._simulate_day("2026-01-05")
            self.assertEqual([b["code"] for b in eng.pending_buys], ["600519"])
            self.assertEqual(eng.pending_buys[0]["position_scale"], 0.5)
            eng._simulate_day("2026-01-06")

        buys = self._buys(eng)
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["quantity"], 1000)     # 满仓 2000 的一半
        self.assertEqual(eng.blocked_buys, 0)
        self.assertEqual(eng.scaled_buys, 1)
        metrics = eng._build_result("done")["metrics"]["market_regime"]
        self.assertEqual(metrics["regime_days"],
                         {"进攻": 0, "中性": 1, "防御": 0, "未知": 0})


class AttackTest(_RegimeEngineCase):
    """进攻档：与关闭时同样满仓，不算 scaled_buys。"""

    def test_attack_keeps_full_position(self):
        eng = self._engine(market_regime=True, universe=["600519"], top_n=1)

        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=ATTACK)):
            eng._simulate_day("2026-01-05")
            self.assertEqual(eng.pending_buys[0]["position_scale"], 1.0)
            eng._simulate_day("2026-01-06")

        self.assertEqual(self._buys(eng)[0]["quantity"], 2000)
        self.assertEqual(eng.scaled_buys, 0)
        self.assertEqual(eng.blocked_buys, 0)


class UnknownRegimeTest(_RegimeEngineCase):
    """未知档（指数数据不足）：按契约放行，但只给半仓。"""

    def test_unknown_regime_halves_position_and_counts_bucket(self):
        eng = self._engine(market_regime=True, universe=["600519"], top_n=1)

        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=UNKNOWN)):
            eng._simulate_day("2026-01-05")
            eng._simulate_day("2026-01-06")

        self.assertEqual(self._buys(eng)[0]["quantity"], 1000)
        metrics = eng._build_result("done")["metrics"]["market_regime"]
        self.assertEqual(metrics["regime_days"],
                         {"进攻": 0, "中性": 0, "防御": 0, "未知": 1})


class RegimeErrorTest(_RegimeEngineCase):
    """regime_as_of 抛异常：放行（scale=1.0），错误计数，回测照常跑完。"""

    def test_regime_exception_releases_gate_and_is_counted_once_per_day(self):
        eng = self._engine(market_regime=True,
                           universe=["600519", "000858"], top_n=2)

        def boom(*args, **kwargs):
            raise RuntimeError("index bars missing")

        with self._patches(_score_map({"600519": 0.9, "000858": 0.8})), \
                self._patch_regime(boom):
            eng._simulate_day("2026-01-05")
            # 失败按日期缓存：同一天两只候选也只算一次错误，且两只都放行
            self.assertEqual(eng.regime_errors, 1)
            self.assertEqual([b["code"] for b in eng.pending_buys],
                             ["600519", "000858"])
            self.assertEqual([b["position_scale"] for b in eng.pending_buys],
                             [1.0, 1.0])

            eng._simulate_day("2026-01-06")

        buys = self._buys(eng)
        self.assertEqual(len(buys), 2, "闸门失败不能拦买入")
        self.assertEqual(buys[0]["quantity"], 2000, "scale 必须是 1.0（满仓）")
        self.assertEqual(eng.blocked_buys, 0)
        self.assertEqual(eng.scaled_buys, 0)

        result = eng._build_result("done")
        self.assertEqual(result["status"], "done", "回测必须照常跑完")
        metrics = result["metrics"]["market_regime"]
        self.assertEqual(metrics["regime_errors"], 1)
        self.assertEqual(metrics["regime_days"],
                         {"进攻": 0, "中性": 0, "防御": 0, "未知": 0},
                         "取档失败的日子不落任何档位桶")


class OneCallPerDayTest(_RegimeEngineCase):
    """一天只调一次 regime_as_of：三只候选不能变成三次。"""

    def test_one_regime_call_per_decision_day(self):
        eng = self._engine(market_regime=True, record_candidates=True)
        spy = mock.Mock(return_value=NEUTRAL)

        with self._patches(_score_map({"600519": 0.9, "000858": 0.8,
                                       "601318": 0.7})), \
                self._patch_regime(spy):
            eng._simulate_day("2026-01-05")

        spy.assert_called_once_with("2026-01-05")
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(eng.regime_days,
                         {"进攻": 0, "中性": 1, "防御": 0, "未知": 0})
        self.assertEqual(len(eng.pending_buys), 3)
        self.assertEqual([b["position_scale"] for b in eng.pending_buys],
                         [0.5, 0.5, 0.5])


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
