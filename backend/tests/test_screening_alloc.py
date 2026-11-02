"""B/C/D/E/F 修复的确定性回归测试（屏蔽行情/LLM/Mongo/MySQL 外网调用）。

覆盖：
- C：统一账户上下文、预算/单标上限/新开仓名额口径、读取失败降级、跨模块持仓聚合；
- D：统一评分口径稳定重排、信号冲突先于资金分配并重新分配、组合不变量；
- B：多轮最终结果统一分配（不机械平均、并集不超预算、观察标的零资金、全部失败显式化）；
- E：历史快照与当前现金分离，历史记录不被实时账户改写；
- F：保存失败不伪装成功、任务失败态、重复启动保护。
"""
import unittest
from datetime import datetime
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import (
    AccountContext, ScreeningInvariantError, ScreeningSaveError,
    _attach_recommendations, _build_multi_round_doc, _load_account_context,
    _merge_ai_multi_round_review, _insert_screening_doc, get_latest_screening,
)


def _ctx(**kw) -> AccountContext:
    base = dict(mode="sim", ok=True, available_cash=100_000.0,
                total_assets=100_000.0, market_value=0.0, holdings=[], held_count=0)
    base.update(kw)
    return AccountContext(**base)


def _row(code, price, score=0.8, qty=0, amount=0.0, can_buy=None, detail=None,
         name="", **extra):
    """can_buy 默认 None = 不在行里出现（选股新行本来就没有该字段）。"""
    row = {"code": code, "name": name or code, "price": price, "score": score,
           "recommend_quantity": qty, "recommend_amount": amount,
           "detail": detail or {}}
    if can_buy is not None:
        row["can_buy"] = can_buy
    row.update(extra)
    return row


def _df(codes: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(codes)


class _FakeMySqlCur:
    """模拟 mysql_db.get_conn 的双查询（summary → holdings）。"""

    def __init__(self, summary=None, holdings=None, fail_on=0):
        self.summary = summary
        self.holdings = holdings or []
        self.n = 0
        self.fail_on = fail_on   # 第几次 execute 抛异常（1=账户查询, 2=持仓查询）

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *args):
        self.n += 1
        if self.fail_on and self.n == self.fail_on:
            raise RuntimeError("注入：MySQL 查询中断")

    def fetchone(self):
        return self.summary

    def fetchall(self):
        return self.holdings


class _FakeMySqlConn:
    def __init__(self, cur):
        self.cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self.cur


class AccountContextTest(unittest.TestCase):

    def test_real_context_aggregates_modules_and_assets(self):
        summary = {"available_cash": 12345.0, "total_current_value": 54321.0}
        holdings = [
            {"stock_code": "512690", "module": "手动", "count": 100,
             "current_amount": 1000.0},
            {"stock_code": "512690", "module": "ETF", "count": 50,
             "current_amount": 500.0},
            {"stock_code": "600519", "module": "手动", "count": 10,
             "current_amount": 15000.0},
        ]
        with mock.patch("backend.mysql_db.get_conn",
                        return_value=_FakeMySqlConn(
                            _FakeMySqlCur(summary, holdings))):
            ctx = _load_account_context("real")
        self.assertTrue(ctx.ok)
        self.assertEqual(ctx.available_cash, 12345.0)
        self.assertEqual(ctx.total_assets, 66666.0)          # 现金 + 市值，不重复加
        self.assertEqual(ctx.market_value, 54321.0)
        by_code = {h["code"]: h for h in ctx.holdings}
        self.assertEqual(by_code["512690"]["quantity"], 150)  # 跨模块组合口径汇总
        self.assertEqual(by_code["512690"]["market_value"], 1500.0)
        self.assertEqual(ctx.held_count, 2)

    def test_real_context_connection_failure_degrades(self):
        """P1-2：连接失败 → ok=False，绝不能当空仓继续分配。"""
        with mock.patch("backend.mysql_db.get_conn",
                        side_effect=RuntimeError("MySQL 断开")):
            ctx = _load_account_context("real")
        self.assertFalse(ctx.ok)
        self.assertIn("读取实盘账户/持仓失败", ctx.error)

    def test_real_context_holdings_query_failure_degrades(self):
        """P1-2：持仓查询中途失败 → ok=False（此前 get_holdings 吞异常返回 []，
        会把有持仓的账户当成空仓、绕过仓位限制 —— 故障注入复现点）。"""
        cur = _FakeMySqlCur({"available_cash": 1000.0, "total_current_value": 500.0},
                            fail_on=2)
        with mock.patch("backend.mysql_db.get_conn",
                        return_value=_FakeMySqlConn(cur)):
            ctx = _load_account_context("real")
        self.assertFalse(ctx.ok)
        self.assertIn("读取实盘账户/持仓失败", ctx.error)

    def test_real_context_missing_summary_degrades(self):
        with mock.patch("backend.mysql_db.get_conn",
                        return_value=_FakeMySqlConn(_FakeMySqlCur(summary=None))):
            ctx = _load_account_context("real")
        self.assertFalse(ctx.ok)
        self.assertIn("account_summary 为空", ctx.error)

    def test_sim_context_falls_back_to_cost_when_quotes_fail(self):
        with mock.patch("backend.storage.get_account",
                        return_value={"cash": 5000.0, "initial_cash": 10000.0}), \
             mock.patch("backend.storage.list_positions",
                        return_value=[{"stock_code": "512690", "quantity": 100,
                                       "cost_price": 10.0}]), \
             mock.patch("backend.engine.portfolio.get_portfolio",
                        side_effect=RuntimeError("行情源断")):
            ctx = _load_account_context("sim")
        self.assertTrue(ctx.ok)                               # 现金是权威值，仍算可读
        self.assertEqual(ctx.total_assets, 6000.0)            # 5000 + 100×10（成本口径）
        self.assertEqual(ctx.held_count, 1)

    def test_sim_context_no_account_is_degraded(self):
        with mock.patch("backend.storage.get_account", return_value={}):
            ctx = _load_account_context("sim")
        self.assertFalse(ctx.ok)


class AllocationCapiTest(unittest.TestCase):
    """C：预算、单标总上限（按总资产）、新开仓名额、读取失败降级。"""

    def test_budget_and_position_cap(self):
        # 现金 10 万、总资产 10 万；预算 70% = 7 万；
        # 单标总持仓上限 = 总资产 × 20% = 2 万 → 价格 10 元/手 1000 元 → 单标最多 20 手
        df = _df([_row("600001", 10.0, score=0.9),
                  _row("600002", 10.0, score=0.8),
                  _row("600003", 10.0, score=0.7)])
        out = _attach_recommendations(df, _ctx(), max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        by_code = {r["code"]: r for _, r in out.iterrows()}
        self.assertEqual(by_code["600001"]["recommend_quantity"], 2000)   # 单标上限 20 手
        self.assertEqual(by_code["600001"]["recommend_amount"], 20000.0)
        self.assertEqual(by_code["600002"]["recommend_quantity"], 2000)
        self.assertEqual(by_code["600002"]["recommend_amount"], 20000.0)
        self.assertEqual(by_code["600003"]["recommend_quantity"], 2000)
        self.assertEqual(by_code["600003"]["recommend_amount"], 20000.0)
        total = sum(float(r["recommend_amount"]) for _, r in out.iterrows())
        self.assertLessEqual(total, 70000.0 + 0.01)                       # 不超本轮预算

    def test_held_stock_addable_only_above_cap(self):
        # 已持有 A：市值 1.9 万（先加到单标上限 2.98 万 → 可加 1 万）；
        # B：市值 3 万（已超上限 2.98 万 → 不加仓）
        holdings = [{"code": "600001", "quantity": 1900, "market_value": 19000.0},
                    {"code": "600002", "quantity": 3000, "market_value": 30000.0}]
        ctx = _ctx(holdings=holdings, held_count=2, market_value=49000.0,
                   total_assets=149000.0)      # 现金 10 万 + 持仓 4.9 万 → 上限 2.98 万
        df = _df([_row("600001", 10.0, score=0.9),
                  _row("600002", 10.0, score=0.8),
                  _row("600003", 10.0, score=0.7)])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        by_code = {r["code"]: r for _, r in out.iterrows()}
        self.assertEqual(by_code["600001"]["recommend_quantity"], 1000)     # 可加 1 万
        self.assertTrue(by_code["600001"]["_is_held"])
        self.assertEqual(by_code["600002"]["recommend_quantity"], 0)       # 超配不加仓
        self.assertIn("已占仓位达到单标总上限", by_code["600002"]["recommend_reason"])
        self.assertEqual(by_code["600003"]["recommend_quantity"], 2900)    # 新标的按上限

    def test_new_slots_limited_by_all_held_count(self):
        # 已持有 2 只（非候选），最多 3 只 → 只剩 1 个新开仓名额
        holdings = [{"code": "ZZZ1", "quantity": 100, "market_value": 3000.0},
                    {"code": "ZZZ2", "quantity": 100, "market_value": 3000.0}]
        ctx = _ctx(holdings=holdings, held_count=2, market_value=6000.0,
                   total_assets=106000.0)
        df = _df([_row("600001", 10.0, score=.9), _row("600002", 10.0, score=.8),
                  _row("600003", 10.0, score=.7), _row("600004", 10.0, score=.6)])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=3, deploy_cash_pct=0.7, lot_size=100)
        buys = {r["code"]: r for _, r in out.iterrows() if r["can_buy"]}
        self.assertEqual(len(buys), 1)
        self.assertEqual(list(buys)[0], "600001")           # 只有评分最高的得分名额
        blocked = {r["code"]: r for _, r in out.iterrows() if not r["can_buy"]}
        # 名额是被评分最高的 600001 本轮占掉的，不能说成「已持有 2 只达到上限」
        self.assertIn("本轮新开仓名额已排满", blocked["600002"]["recommend_reason"])

    def test_slot_message_distinguishes_held_from_round(self):
        # 已持有 3 只、最多 3 只：名额确实是被持仓占满的
        holdings = [{"code": f"ZZZ{i}", "quantity": 100, "market_value": 3000.0}
                    for i in (1, 2, 3)]
        ctx = _ctx(holdings=holdings, held_count=3, market_value=9000.0,
                   total_assets=109000.0)
        df = _df([_row("600001", 10.0, score=.9)])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=3, deploy_cash_pct=0.7, lot_size=100)
        row = out.iloc[0]
        self.assertEqual(row["recommend_quantity"], 0)
        self.assertIn("达到最多持仓数上限", row["recommend_reason"])

    def test_defense_regime_skips_budget_for_blocked_types(self):
        # 防御档：个股/行业 ETF 注定被风控拦下，名额和预算要让给宽基/策略 ETF
        ctx = _ctx(total_assets=100_000.0)
        df = _df([
            _row("600001", 10.0, score=0.90, instrument_type="stock"),
            _row("512800", 1.0, score=0.85, instrument_type="etf_sector"),
            _row("510300", 4.0, score=0.80, instrument_type="etf_broad"),
        ])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=1, deploy_cash_pct=0.7,
                                      lot_size=100, regime_allow_broad=True)
        by_code = {r["code"]: r for _, r in out.iterrows()}
        self.assertEqual(by_code["600001"]["recommend_quantity"], 0)
        self.assertIn("防御档", by_code["600001"]["recommend_reason"])
        self.assertEqual(by_code["512800"]["recommend_quantity"], 0)
        self.assertGreater(by_code["510300"]["recommend_quantity"], 0)

    def test_non_defense_regime_keeps_allocation(self):
        # 非防御档（allow_broad=False）不该预先踢掉个股
        ctx = _ctx(total_assets=100_000.0)
        df = _df([_row("600001", 10.0, score=0.9, instrument_type="stock")])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=1, deploy_cash_pct=0.7,
                                      lot_size=100, regime_allow_broad=False)
        self.assertGreater(out.iloc[0]["recommend_quantity"], 0)

    def test_context_failure_degrades_entire_pool(self):
        ctx = AccountContext("sim", False, error="MySQL 不可用")
        df = _df([_row("600001", 10.0, score=0.9), _row("600002", 10.0, score=0.8)])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        for _, r in out.iterrows():
            self.assertFalse(r["can_buy"])
            self.assertEqual(r["recommend_quantity"], 0)
            self.assertEqual(r["recommend_amount"], 0)
            self.assertIn("账户数据读取失败", r["recommend_reason"])

    def test_no_mechanical_lot_text_uses_assets_cap(self):
        ctx = _ctx(total_assets=500000.0)
        df = _df([_row("600001", 10.0, score=0.9)])
        out = _attach_recommendations(df, ctx, max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        rule = out.iloc[0]["detail"]["money_rule"]
        self.assertIn("单标总持仓上限", rule)
        self.assertIn("按总资产", rule)


class RankingAndConflictTest(unittest.TestCase):
    """D：可比评分重排 + 冲突先于资金分配。"""

    def test_finalize_scores_reorders_by_news(self):
        df = pd.DataFrame([
            {"code": "A", "_factor_score": 0.8, "qbot_strategy_score": 0.2,
             "news_sentiment_score": 0.6, "price": 10.0},
            {"code": "B", "_factor_score": 0.5, "qbot_strategy_score": 0.8,
             "news_sentiment_score": 0.9, "price": 10.0},
        ])
        out = screener._finalize_comparable_scores(df)
        # 2026-10-22 起口径：技术分 50% + 因子 25% + 相对强度 20% + 新闻 5%，
        # 且「过不过买入线」优先于综合分（B 技术分 0.8 ≥ 0.6，A 只有 0.2）。
        # B: 0.50*0.8 + 0.25*0.5 + 0.20*0.5 + 0.05*0.9 = 0.40+0.125+0.10+0.045
        # A: 0.50*0.2 + 0.25*0.8 + 0.20*0.5 + 0.05*0.6 = 0.10+0.20+0.10+0.03
        self.assertEqual(list(out["code"]), ["B", "A"])
        self.assertAlmostEqual(out.iloc[0]["score"], 0.67, places=6)
        self.assertAlmostEqual(out.iloc[1]["score"], 0.43, places=6)
        self.assertTrue(bool(out.iloc[0]["_buyable"]))
        self.assertFalse(bool(out.iloc[1]["_buyable"]))

    def _conflict_map_for(self, codes: list[str]):
        def fake_list_signals(limit=300, mode=None, **kw):
            return [{"stock_code": c, "action": "卖出", "passed_risk": True,
                     "confidence": 0.9, "created_at": datetime.now().isoformat(),
                     "id": i} for i, c in enumerate(codes)]
        return fake_list_signals

    def test_conflict_before_allocation_frees_budget(self):
        df = _df([_row("600001", 10.0, score=0.9), _row("600002", 10.0, score=0.8)])
        with mock.patch("backend.storage.list_signals",
                        self._conflict_map_for(["600001"])):
            df2 = screener._apply_recent_signal_conflicts(df, "sim")
        self.assertFalse(df2.iloc[0]["can_buy"])            # 冲突标的前置清零
        out = _attach_recommendations(df2, _ctx(), max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        by_code = {r["code"]: r for _, r in out.iterrows()}
        self.assertFalse(by_code["600001"]["can_buy"])
        self.assertEqual(by_code["600001"]["recommend_amount"], 0)
        self.assertIn("降级为观察", by_code["600001"]["recommend_reason"])
        # 释放的额度按同样约束分给其他合格标的（单标上限 20 手 = 2000 股）
        self.assertEqual(by_code["600002"]["recommend_quantity"], 2000)
        self.assertEqual(by_code["600002"]["recommend_amount"], 20000.0)

    def test_all_conflicted_yields_zero_buy(self):
        df = _df([_row("600001", 10.0, score=0.9), _row("600002", 10.0, score=0.8)])
        with mock.patch("backend.storage.list_signals",
                        self._conflict_map_for(["600001", "600002"])):
            df2 = screener._apply_recent_signal_conflicts(df, "sim")
        out = _attach_recommendations(df2, _ctx(), max_position_pct=0.2,
                                      max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
        self.assertEqual(sum(bool(r["can_buy"]) for _, r in out.iterrows()), 0)
        self.assertEqual(sum(float(r["recommend_amount"]) for _, r in out.iterrows()), 0)

    def test_invariants_catch_amount_mismatch(self):
        doc = {"candidates": [_row("600001", 10.0, qty=100, amount=1234.0, can_buy=True)]}
        with self.assertRaises(ScreeningInvariantError):
            screener._check_screening_invariants(doc, _ctx(), 0.2, 5, 0.7, 100)

    def test_invariants_catch_budget_overflow(self):
        doc = {"candidates": [{"code": "600001", "price": 10.0, "can_buy": True,
                               "recommend_quantity": 8000, "recommend_amount": 80000.0}]}
        with self.assertRaises(ScreeningInvariantError):
            screener._check_screening_invariants(doc, _ctx(available_cash=100000.0),
                                                 0.2, 5, 0.7, 100)   # 预算 7 万 < 8 万

    def test_invariants_pass_healthy_doc(self):
        doc = {"candidates": [
            {"code": "600001", "price": 10.0, "can_buy": True,
             "recommend_quantity": 100, "recommend_amount": 1000.0},
            {"code": "600002", "price": 10.0, "can_buy": False,
             "recommend_quantity": 0, "recommend_amount": 0.0},
        ]}
        screener._check_screening_invariants(doc, _ctx(), 0.2, 5, 0.7, 100)  # 不抛


def _snap(cands: list[dict], round_index: int, screened_at=None) -> dict:
    return {"candidates": cands, "round_index": round_index,
            "screened_at": screened_at or datetime.now()}


class MultiRoundAllocationTest(unittest.TestCase):
    """B：多轮统一分配。"""

    def setUp(self):
        self.no_ai = mock.patch.object(screener, "_llm_multi_round_review",
                                       return_value=None)
        self.no_ai.start()
        self.addCleanup(self.no_ai.stop)

    def _ctx(self, **kw):
        return _ctx(**kw)

    def test_no_mechanical_average_of_quantities(self):
        # 第 1 轮建议 100 股、第 2 轮建议 200 股：最终必须是统一分配的结果，
        # 绝不能机械平均成 150 股
        snapshots = [
            _snap([_row("600001", 10.0, score=0.9, qty=100, amount=1000.0,
                        can_buy=True, name="A")], 1),
            _snap([_row("600001", 10.0, score=0.9, qty=200, amount=2000.0,
                        can_buy=True, name="A")], 2),
        ]
        doc = _build_multi_round_doc("sim", 2, snapshots, self._ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[])
        cand = doc["candidates"][0]
        # 统一分配：单标上限 2 万 / 价格 10 = 2000 股（20 手），不是机械平均 150 股
        self.assertEqual(cand["recommend_quantity"], 2000)
        self.assertEqual(cand["recommend_amount"], 20000.0)  # = 价格 × 最终数量
        self.assertNotEqual(cand["recommend_quantity"], 150)
        # 逐轮金额只留在 multi_round 比较证据里
        self.assertEqual(cand["multi_round"]["avg_recommend_quantity"], 150)
        self.assertEqual(cand["multi_round"]["avg_recommend_amount"], 1500.0)
        self.assertEqual(doc["summary"]["total_recommend_amount"], 20000.0)

    def test_union_of_round_different_codes_within_budget(self):
        snapshots = [
            _snap([_row("600001", 10.0, score=0.9),
                   _row("600002", 10.0, score=0.8),
                   _row("600003", 10.0, score=0.7)], 1),
            _snap([_row("600002", 10.0, score=0.8),
                   _row("600003", 10.0, score=0.7),
                   _row("600001", 10.0, score=0.9)], 2),
            _snap([_row("600001", 10.0, score=0.9),
                   _row("600002", 10.0, score=0.8),
                   _row("600003", 10.0, score=0.7)], 3),
        ]
        doc = _build_multi_round_doc("sim", 3, snapshots, self._ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[])
        codes = {c["code"]: c for c in doc["candidates"]}
        self.assertEqual(set(codes), {"600001", "600002", "600003"})
        total = sum(float(c["recommend_amount"]) for c in doc["candidates"])
        self.assertLessEqual(total, 70000.0 + 0.01)
        for c in doc["candidates"]:
            self.assertEqual(c["recommend_amount"],
                             round(c["recommend_quantity"] * c["price"], 2))

    def test_observation_codes_get_zero(self):
        # A：3/3 轮出现、排名靠前 → 优先买入（可分配）；
        # Y：3/3 轮出现但排名靠后、qbot=0 → 重点观察（程序许可，可分配）；
        # B：只出现 1/3 轮 → 稳定分 0.55 → 谨慎观察 → 数量金额恒为零
        def cand(code, score, qbot):
            return _row(code, 10.0, score=score, can_buy=True,
                        qbot_strategy_score=qbot, news_sentiment_score=0.5,
                        factor_scores={})
        snapshots = [
            _snap([cand("600001", .9, .9), cand("600002", .7, .66),
                   cand("600003", .6, .0)], 1),
            _snap([cand("600004", .8, .0), cand("600001", .9, .9),
                   cand("600002", .7, .66), cand("600003", .6, .0)], 2),
            _snap([cand("600001", .9, .9), cand("600002", .7, .66),
                   cand("600003", .6, .0)], 3),
        ]
        doc = _build_multi_round_doc("sim", 3, snapshots, self._ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[])
        by_code = {c["code"]: c for c in doc["candidates"]}
        # A：优先买入 → 有分配
        self.assertEqual(by_code["600001"]["multi_round"]["decision"], "优先买入")
        self.assertTrue(by_code["600001"]["can_buy"])
        self.assertGreater(by_code["600001"]["recommend_quantity"], 0)
        # Y：技术分 0.66 过线 → 可分配（多轮标签不参与「能不能买」）
        self.assertTrue(by_code["600002"]["can_buy"])
        self.assertGreater(by_code["600002"]["recommend_quantity"], 0)
        # Z：技术分 0.0 → 明确低于买入线，不给资金，且原因写清楚
        self.assertFalse(by_code["600003"]["can_buy"])
        self.assertEqual(by_code["600003"]["recommend_quantity"], 0)
        self.assertIn("未达买入线", by_code["600003"]["recommend_reason"]
                      + str(by_code["600003"].get("detail") or ""))
        # B：谨慎观察 → 数量金额恒为零，且原因明确
        self.assertEqual(by_code["600004"]["multi_round"]["decision"], "谨慎观察")
        self.assertFalse(by_code["600004"]["can_buy"])
        self.assertEqual(by_code["600004"]["recommend_quantity"], 0)
        self.assertEqual(by_code["600004"]["recommend_amount"], 0)
        self.assertIn("谨慎观察", by_code["600004"]["recommend_reason"])

    def test_all_rounds_failed_is_explicit(self):
        doc = _build_multi_round_doc("sim", 3, [], self._ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[1, 2, 3])
        self.assertEqual(doc["result_status"], "all_rounds_failed")
        self.assertEqual(doc["candidates"], [])
        self.assertIn("失败", doc["result_message"])

    def test_ai_cannot_override_program_block(self):
        rows = [_row("600001", 10.0, score=.9, can_buy=False,
                     detail={"signal_conflict": {"action": "卖出"}}),
                _row("600002", 10.0, score=.8, can_buy=True)]
        for r in rows:
            r["multi_round"] = {"decision": "重点观察", "reason": "程序判定",
                                "ai_decision": None, "ai_reason": None}
        comparison = {"conclusion": "多轮结果有可观察候选"}
        ai = {
            "ai_summary": "总结",
            "candidate_reviews": [
                {"code": "600001", "ai_decision": "优先买入", "ai_reason": "很看好"},
                {"code": "600002", "ai_decision": "重点观察", "ai_reason": "还行"},
            ],
        }
        out, vetoed = _merge_ai_multi_round_review(comparison, rows, ai)
        self.assertTrue(out["ai_reviewed"])
        self.assertEqual(rows[0]["multi_round"]["ai_decision"], "冲突观察")
        self.assertIn("不建议直接买入", rows[0]["multi_round"]["ai_reason"])
        self.assertEqual(rows[0]["recommend_amount"], 0)     # 数量金额保持零
        self.assertFalse(rows[0]["can_buy"])
        self.assertNotIn("600001", vetoed)                   # 程序已否决，不算 AI 新否决

    def test_ai_cannot_convert_unfunded_to_buy(self):
        rows = [_row("600001", 10.0, score=.9, can_buy=False)]
        rows[0]["multi_round"] = {"decision": "谨慎观察", "reason": "资金约束",
                                  "ai_decision": None, "ai_reason": None}
        ai = {"candidate_reviews": [{"code": "600001", "ai_decision": "优先买入",
                                     "ai_reason": "强烈推荐"}]}
        _, vetoed = _merge_ai_multi_round_review({"conclusion": ""}, rows, ai)
        self.assertEqual(rows[0]["multi_round"]["ai_decision"], "谨慎观察")
        self.assertIn("未放行买入", rows[0]["multi_round"]["ai_reason"])
        self.assertEqual(vetoed, set())

    def test_ai_veto_zeroes_buy_and_frees_budget_for_others(self):
        """P1-3：AI 否决后执行字段清零，释放额度按同一约束重新分配。"""
        from backend.engine.screener import _reallocate_after_veto
        rows = [
            _row("600001", 10.0, score=.9, qty=2000, amount=20000.0, can_buy=True),
            _row("600002", 10.0, score=.8, qty=1000, amount=10000.0, can_buy=True),
        ]
        for r in rows:
            r["multi_round"] = {"decision": "优先买入", "reason": "多轮稳定",
                                "ai_decision": None, "ai_reason": None}
        ai = {"candidate_reviews": [{"code": "600001", "ai_decision": "暂不采用",
                                     "ai_reason": "基本面转弱"}]}
        comparison, vetoed = _merge_ai_multi_round_review(
            {"conclusion": "多轮结果存在稳定候选"}, rows, ai)
        self.assertEqual(vetoed, {"600001"})
        self.assertFalse(rows[0]["can_buy"])
        self.assertEqual(rows[0]["recommend_quantity"], 0)
        self.assertEqual(rows[0]["recommend_amount"], 0)
        self.assertIn("已取消本标的买入建议", rows[0]["recommend_reason"])
        self.assertTrue(rows[0]["multi_round"]["ai_vetoed"])

        out = _reallocate_after_veto(rows, _ctx(), vetoed,
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100)
        by_code = {r["code"]: r for r in out}
        # 被否决标的一律零分配
        self.assertFalse(by_code["600001"]["can_buy"])
        self.assertEqual(by_code["600001"]["recommend_quantity"], 0)
        self.assertEqual(by_code["600001"]["recommend_amount"], 0)
        # 释放的额度按同一预算/上限约束吸收：600002 补到单标上限 2000 股
        self.assertTrue(by_code["600002"]["can_buy"])
        self.assertEqual(by_code["600002"]["recommend_quantity"], 2000)
        self.assertEqual(by_code["600002"]["recommend_amount"], 20000.0)
        self.assertIn("AI 复核后重新分配", by_code["600002"]["recommend_reason"])
        # 复核后文档仍满足组合不变量
        doc = {"candidates": out}
        screener._check_screening_invariants(doc, _ctx(), 0.2, 5, 0.7, 100)

    def test_ai_veto_syncs_top_conclusion(self):
        """P2-3：AI 否决后，顶部 stable_codes / 执行顺序不再包含被否决标的。"""
        from backend.engine.screener import _multi_round_conclusion
        rows = [
            _row("600001", 10.0, score=.9, qty=2000, amount=20000.0, can_buy=True),
            _row("600002", 10.0, score=.8, qty=1000, amount=10000.0, can_buy=True),
        ]
        for r in rows:
            r["multi_round"] = {"decision": "优先买入", "reason": "多轮稳定",
                                "ai_decision": None, "ai_reason": None}
        ai = {
            "ai_summary": "综合结论",
            "execution_order": ["600001", "600002"],   # AI 原样列了两个
            "candidate_reviews": [
                {"code": "600001", "ai_decision": "暂不采用", "ai_reason": "基本面转弱"},
                {"code": "600002", "ai_decision": "优先买入", "ai_reason": "趋势完好"},
            ],
        }
        comparison, vetoed = _merge_ai_multi_round_review(
            {"conclusion": "程序结论"}, rows, ai)
        self.assertEqual(vetoed, {"600001"})
        # 执行顺序只保留最终可买的标的
        self.assertEqual(comparison["execution_order"], ["600002"])
        # 顶部结论分组以最终可执行状态为准：600001 不进 stable，归入观察组
        final = _multi_round_conclusion(rows, 3, 3)
        self.assertNotIn("600001", final["stable_codes"])
        self.assertNotIn("600001", final["watch_codes"])
        self.assertIn("600001", final["cautious_codes"])
        self.assertIn("600002", final["stable_codes"])
        # 分组后文本与分组一致：有 stable 时 lead 文案能体现
        self.assertTrue(final["stable_codes"])


class _FakeFindOne:
    def __init__(self, doc):
        self.doc = doc

    def sort(self, *a, **k):
        return self


class _FakeScreeningDB:
    """模拟 MongoDB screening_results 的 find_one 语义。"""

    def __init__(self, doc=None):
        self.doc = doc
        self.inserted = []

    def __getitem__(self, name):
        if name == "screening_results":
            return self
        raise KeyError(name)

    def find_one(self, query, sort=None, projection=None):
        return self.doc

    def insert_one(self, doc):
        self.inserted.append(doc)
        return type("R", (), {"inserted_id": "objid-1"})()


class HistorySnapshotTest(unittest.TestCase):
    """E：历史快照不被实时账户改写，当前现金独立字段。"""

    def _doc(self, avail=10000.0):
        return {
            "screened_at": datetime(2026, 9, 1, 8, 0, 0),
            "date": "2026-09-01", "mode": "real", "total": 1,
            "analysis_type": "single",
            "candidates": [_row("600001", 10.0, qty=100, amount=1000.0,
                                can_buy=True, available_cash=avail)],
            "summary": {"available_cash": avail,
                        "total_recommend_amount": 1000.0,
                        "remaining_cash": avail - 1000.0,
                        "usage_pct": 10.0, "buy_count": 1, "total_count": 1,
                        "snapshot": True},
        }

    def test_latest_keeps_snapshot_and_reports_current_cash(self):
        fake = _FakeScreeningDB(self._doc(avail=10000.0))
        with mock.patch("backend.db.get_db", return_value=fake), \
             mock.patch("backend.mysql_db.get_account_summary",
                        return_value={"available_cash": 321.0,
                                      "update_time": "2026-09-08 10:00:00"}):
            result = get_latest_screening("real")
        # 快照不被实时账户改写
        self.assertEqual(result["summary"]["available_cash"], 10000.0)
        self.assertEqual(result["candidates"][0]["available_cash"], 10000.0)
        self.assertEqual(result["summary"]["remaining_cash"], 9000.0)
        self.assertEqual(result["summary"]["usage_pct"], 10.0)
        # 当前现金单独字段
        self.assertEqual(result["current_cash"], 321.0)
        self.assertEqual(result["current_cash_at"], "2026-09-08 10:00:00")

    def test_old_doc_without_summary_reports_compat_without_fabrication(self):
        doc = self._doc(avail=10000.0)
        del doc["summary"]
        fake = _FakeScreeningDB(doc)
        with mock.patch("backend.db.get_db", return_value=fake), \
             mock.patch("backend.mysql_db.get_account_summary",
                        return_value={"available_cash": 777.0}):
            result = get_latest_screening("real")
        # 兼容换算来自候选携带的生成时数据，属于落库内容而非实时覆盖
        self.assertEqual(result["summary"]["available_cash"], 10000.0)
        self.assertTrue(result["summary"].get("snapshot"))
        self.assertEqual(result["current_cash"], 777.0)

    def test_history_result_missing_db_is_empty(self):
        with mock.patch("backend.db.get_db", return_value=None):
            result = get_latest_screening("sim")
        self.assertEqual(result, {"candidates": [], "summary": {}})


class TaskTruthTest(unittest.TestCase):
    """F：保存失败不伪装成功、任务失败态、重复启动保护。"""

    def test_data_error_raises_not_empty_result(self):
        """行情断开：抛 ScreeningDataError，绝不当成空结果。"""
        from backend.engine.screener import ScreeningDataError, run_screening
        with mock.patch.object(screener, "_fetch_spot_data", return_value=None), \
             mock.patch("backend.config.get_config",
                        return_value={"screening": {"enabled": True}}):
            with self.assertRaises(ScreeningDataError):
                run_screening("sim", return_result=True)

    def test_legit_zero_candidates_is_explicit_doc(self):
        """筛选条件下合法零候选：返回明确状态文档，不伪装成功、不抛异常。"""
        from backend.engine.screener import run_screening
        import pandas as pd
        df = pd.DataFrame([
            {"code": "600001", "name": "X", "price": 10.0, "pct_chg": 5.0,
             "amount": 1000.0, "vol_ratio": 0.1, "pe": 20.0, "pb": 2.0,
             "total_mv": 1e9},
        ])
        # 零候选文档自 2026-10-19 起会被落库（这正是那次事故的修复点），
        # 而本用例只关心返回值语义 —— 必须掐掉写入，否则每跑一次测试套件
        # 都会往生产的 screening_results 里塞两条夹具数据。
        with mock.patch.object(screener, "_fetch_spot_data", return_value=df), \
             mock.patch.object(screener, "_load_account_context", return_value=_ctx()), \
             mock.patch.object(screener, "_insert_screening_doc",
                               return_value="test-not-persisted"), \
             mock.patch("backend.config.get_config",
                        return_value={"screening": {"enabled": True,
                                                    "min_amount": 50_000_000}}):
            doc = run_screening("sim", return_result=True)
            self.assertEqual(doc["result_status"], "no_candidates")
            self.assertEqual(doc["candidates"], [])
            self.assertIn("零候选", doc["result_message"])
            codes = run_screening("sim", return_result=False)
        self.assertEqual(codes, [])

    def test_strict_insert_raises_when_mongo_down(self):
        with mock.patch("backend.db.get_db", return_value=None):
            with self.assertRaises(ScreeningSaveError):
                _insert_screening_doc({"candidates": []}, strict=True)
            self.assertIsNone(_insert_screening_doc({"candidates": []}))

    def test_strict_insert_ok_returns_id(self):
        fake = _FakeScreeningDB()
        with mock.patch("backend.db.get_db", return_value=fake):
            self.assertEqual(_insert_screening_doc({"a": 1}, strict=True),
                             "objid-1")
            self.assertEqual(len(fake.inserted), 1)

    def test_fail_task_marks_error_and_clears(self):
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        try:
            progress.start_task("screen-sim", "screening", "sim", 1, "go")
            self.assertTrue(progress.screen_task_busy("sim"))
            self.assertFalse(progress.screen_task_busy("real"))
            progress.fail_task("选股失败", task_id="screen-sim", mode="sim")
            self.assertIn("error", [t.status for t in progress._history.get("sim", [])])
            self.assertIsNone(progress.get_current("sim"))
            self.assertFalse(progress.screen_task_busy("sim"))
        finally:
            progress._tasks.clear()
            progress._history.clear()

    def test_cross_mode_tasks_are_isolated(self):
        """P1：模拟与实盘任务互相隔离 —— 不覆盖进度、不误结束。

        评审复现场景：
        - 实盘选股运行时启动模拟选股：两者并存，模拟任务不覆盖实盘进度；
        - 实盘任务结束：只结束实盘槽位，仍在运行的模拟任务保持 running。
        """
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        try:
            self.assertIsNotNone(progress.start_task(
                "screen-real", "screening", "real", 1, "实盘选股开始"))
            # 实盘运行中启动模拟选股：允许并存（各自模式独立槽位）
            self.assertIsNotNone(progress.start_task(
                "screen-sim", "screening", "sim", 1, "模拟选股开始"))
            # 各自进度独立：更新实盘步骤不影响模拟任务
            progress.update_step("全市场选股", "done", "实盘 8 只", "+8 只", mode="real")
            sim = progress.get_current("sim")
            real = progress.get_current("real")
            self.assertEqual(sim["message"], "模拟选股开始")
            self.assertEqual(real["message"], "实盘 8 只")
            self.assertEqual(len(sim["steps"]), 0)
            # 实盘任务结束：只释放实盘槽位，模拟任务保持运行
            progress.finish_task("实盘选股完成", task_id="screen-real", mode="real")
            self.assertIsNone(progress.get_current("real"))
            still = progress.get_current("sim")
            self.assertIsNotNone(still)
            self.assertEqual(still["task_id"], "screen-sim")
            self.assertEqual(still["status"], "running")
            self.assertTrue(progress.screen_task_busy("sim"))
            # 模拟任务随后正常结束
            progress.finish_task("模拟选股完成", task_id="screen-sim", mode="sim")
            self.assertIsNone(progress.get_current("sim"))
        finally:
            progress._tasks.clear()
            progress._history.clear()

    def test_cross_mode_done_broadcast_does_not_touch_other_mode(self):
        """P1：跨模式结束事件的广播只携带被结束模式的任务快照。"""
        from unittest import mock as _mock
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        messages = []
        real_broadcast = None
        try:
            import backend.ws as ws_mod
            real_broadcast = ws_mod.broadcast
            ws_mod.broadcast = lambda msg: messages.append(msg)
            progress.start_task("screen-sim", "screening", "sim", 1, "a")
            progress.start_task("screen-real", "screening", "real", 1, "b")
            progress.finish_task("实盘完成", task_id="screen-real", mode="real")
            last = messages[-1]
            self.assertEqual(last["data"]["mode"], "real")
            self.assertEqual(last["data"]["status"], "done")
            self.assertEqual(last["data"]["task_id"], "screen-real")
            # 模拟任务的 broadcasting 记录仍在（最后一条是实盘的，但模拟任务未结束）
            sim_data = [m["data"] for m in messages
                        if m["data"] and m["data"].get("mode") == "sim"]
            self.assertTrue(sim_data)
            self.assertEqual(sim_data[-1]["status"], "running")
        finally:
            progress._tasks.clear()
            progress._history.clear()
            if real_broadcast is not None:
                import backend.ws as ws_mod
                ws_mod.broadcast = real_broadcast

    def test_start_task_atomic_occupies_slot(self):
        """P2-1：并发启动同 (stage, mode) 只有一个能拿到槽位（检查+登记原子）。"""
        import threading
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        try:
            barrier = threading.Barrier(2)
            results = []

            def worker():
                barrier.wait()
                results.append(progress.start_task(
                    "s1", "screening", "sim", 1, "a") is not None)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertEqual(sorted(results), [False, True])
            self.assertEqual(progress.get_current("sim")["task_id"], "s1")
        finally:
            progress._tasks.clear()
            progress._history.clear()

    def test_screen_and_deep_exclusive_same_mode(self):
        """P1：普通选股 → 深度选股 → 普通选股（同模式）只允许第一个。

        任务槽位按模式统一互斥，任何 stage 组合都不能互相覆盖进度。
        """
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        try:
            self.assertIsNotNone(progress.start_task(
                "normal-1", "screening", "sim", 1, "普通选股"))
            # 深度选股：同一模式 → 拒绝
            self.assertIsNone(progress.start_task(
                "deep-1", "screen-deep", "sim", 3, "深度选股"))
            # 再次普通选股：仍然拒绝
            self.assertIsNone(progress.start_task(
                "normal-2", "screening", "sim", 1, "普通选股再触发"))
            # 不同模式互不影响
            self.assertIsNotNone(progress.start_task(
                "normal-real", "screening", "real", 1, "实盘选股"))
            self.assertEqual(progress.get_current("real")["task_id"], "normal-real")
        finally:
            progress._tasks.clear()
            progress._history.clear()

    def test_finish_broadcasts_done_snapshot_not_null(self):
        """P2：任务完成/失败时广播已结束任务的快照，而不是 data:null。

        前端收不到 done/error 会导致完成通知与实时历史更新失效。
        """
        from unittest import mock as _mock
        from backend.engine import progress
        progress._current = None
        progress._history.clear()
        messages = []
        real_broadcast = None
        try:
            import backend.ws as ws_mod
            real_broadcast = ws_mod.broadcast
            ws_mod.broadcast = lambda msg: messages.append(msg)
            progress.start_task("screen-sim", "screening", "sim", 1, "go")
            progress.finish_task("选股完成", task_id="screen-sim", mode="sim")
            self.assertEqual(len(messages), 2)             # start + done
            done = messages[-1]
            self.assertIsNotNone(done["data"])
            self.assertEqual(done["data"]["status"], "done")
            self.assertEqual(done["data"]["task_id"], "screen-sim")
            self.assertIsNone(progress.get_current("sim")) # 槽位已释放
            # 失败路径同样广播 error 快照
            progress.start_task("deep-sim", "screen-deep", "sim", 3, "go2")
            progress.fail_task("失败了", task_id="deep-sim", mode="sim")
            last = messages[-1]
            self.assertIsNotNone(last["data"])
            self.assertEqual(last["data"]["status"], "error")
            self.assertEqual(last["data"]["task_id"], "deep-sim")
        finally:
            progress._tasks.clear()
            progress._history.clear()
            if real_broadcast is not None:
                import backend.ws as ws_mod
                ws_mod.broadcast = real_broadcast

    def test_finish_with_task_id_does_not_clear_newer_task(self):
        from backend.engine import progress
        progress._tasks.clear()
        progress._history.clear()
        try:
            # 跨模式任务可并存；旧任务（sim）收尾不得误清新任务（real）
            self.assertIsNotNone(
                progress.start_task("old", "screening", "sim", 1, "a"))
            self.assertIsNotNone(
                progress.start_task("new", "analyzing", "real", 1, "b"))
            progress.finish_task("旧任务收尾", task_id="old", mode="sim")
            cur = progress.get_current("real")
            self.assertIsNotNone(cur)              # 旧任务收尾不误清新任务
            self.assertEqual(cur["task_id"], "new")
            progress.finish_task("新任务完成", task_id="new", mode="real")
            self.assertIsNone(progress.get_current("real"))
        finally:
            progress._tasks.clear()
            progress._history.clear()

    def test_multi_round_all_empty_is_not_failure(self):
        """P2-2：每轮都合法零候选 → no_candidates，不是 all_rounds_failed。"""
        from backend.engine.screener import _build_multi_round_doc
        doc = _build_multi_round_doc("sim", 3, [], _ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[], empty_rounds=3)
        self.assertEqual(doc["result_status"], "no_candidates")
        self.assertIn("零候选", doc["result_message"])
        self.assertEqual(doc["comparison"]["empty_rounds"], 3)

    def test_multi_round_mixed_failure_still_failed(self):
        """P2-2：有轮次真的失败时仍是 all_rounds_failed（不把失败洗白成零候选）。"""
        from backend.engine.screener import _build_multi_round_doc
        doc = _build_multi_round_doc("sim", 3, [], _ctx(),
                                     max_position_pct=0.2, max_stocks=5,
                                     deploy_cash_pct=0.7, lot_size=100,
                                     failed_rounds=[1], empty_rounds=2)
        self.assertEqual(doc["result_status"], "all_rounds_failed")
        self.assertIn("1/3 轮失败", doc["result_message"])

    def test_deep_run_all_empty_rounds_saved_as_no_candidates(self):
        """P2-2：run_multi_round_screening 全部合法零候选 → 保存 no_candidates 文档。"""
        from backend.engine.screener import run_multi_round_screening

        def _empty_round(mode="sim", save=True, return_result=False, **kw):
            doc = screener._empty_doc(mode, "no_candidates", "零候选")
            if return_result:
                return doc
            return []
        fake = _FakeScreeningDB()
        with mock.patch.object(screener, "run_screening", side_effect=_empty_round), \
             mock.patch.object(screener, "_load_account_context", return_value=_ctx()), \
             mock.patch("backend.db.get_db", return_value=fake):
            doc = run_multi_round_screening("sim", rounds=3)
        self.assertEqual(doc["result_status"], "no_candidates")
        self.assertEqual(doc["total"], 0)
        self.assertEqual(len(fake.inserted), 1)
        self.assertEqual(fake.inserted[0].get("result_status"), "no_candidates")
        self.assertEqual(doc["valid_rounds"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)