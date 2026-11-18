"""防御档宽基/策略 ETF 豁免：类型取值 + 「谁拦的」回归。

复现 2026-11-10 生产事故：510880（红利ETF）/ 510720 都是 etf_strategy，
一手 340.2 / 102.2 元，账户现金 5582.36 元完全买得起，落库行
regime_blocked=False，但 can_buy=False、recommend_quantity=0，reason 却写
「防御档暂停新开仓（只有宽基/策略 ETF 可买）」——理由与类型自相矛盾。

根因：候选帧的标的类型列叫 `_itype`（screener.py 建帧时写入），只有落库文档
才有 `instrument_type`。分配阶段读的是 `row.get("instrument_type")`，恒为
None → `str(None or "")` 不在放行集合 → 防御档下所有候选都被当成「类型不明」
拦下；落库前又用文档行（有 instrument_type）重算，才得到 regime_blocked=False。

本文件钉住四件事：
1. `_row_type` 先读 `_itype`、再退 `instrument_type`，NaN/None/空串都算缺失；
2. `_blocked_by_regime` 类型缺失时用 `code` 兜底识别；仍判不出时按拦处理
   （宁可少买，不误放行）；
3. 端到端：只带 `_itype` 的候选在防御档下不再被误拦（含 11-10 真实数字），
   而行业 ETF / 个股仍然被拦；
4. 上一阶段裸的 `can_buy=False` 不再无条件继承，但 signal_conflict、
   qbot_evaluable=False、data_gap 这三类「说得出原因」的拦截仍然生效。
"""

import unittest
from datetime import datetime
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import (
    AccountContext,
    _attach_recommendations,
    _blocked_by_regime,
    _build_multi_round_doc,
)

REGIME_NOTE = "防御档暂停新开仓（只有宽基/策略 ETF 可买）"
GAP_NOTE = "K线数据不足，本轮不参与推荐（data_gap=bars）"


# ── 夹具 ─────────────────────────────────────────────────────────────

def _ctx(**kw) -> AccountContext:
    base = dict(mode="sim", ok=True, available_cash=100_000.0,
                total_assets=100_000.0, market_value=0.0, holdings=[],
                held_count=0)
    base.update(kw)
    return AccountContext(**base)


def _row(code, price, score=0.8, itype=None, **extra):
    """候选帧行：类型列只写 `_itype`，不写 instrument_type（与真实帧一致）。"""
    row = {"code": code, "name": code, "price": price, "score": score,
           "recommend_quantity": 0, "recommend_amount": 0.0, "detail": {}}
    if itype is not None:
        row["_itype"] = itype
    row.update(extra)
    return row


def _alloc(df, ctx=None, *, regime_allow_broad=True, **kw):
    params = dict(max_position_pct=0.2, max_stocks=5, deploy_cash_pct=0.7,
                  lot_size=100, regime_allow_broad=regime_allow_broad)
    params.update(kw)
    return _attach_recommendations(df, ctx or _ctx(), **params)


def _by_code(out) -> dict:
    return {r["code"]: r for _, r in out.iterrows()}


class RowTypeTest(unittest.TestCase):
    """候选帧 `_itype` 与文档行 `instrument_type` 的统一取值。"""

    def test_prefers_itype_over_instrument_type(self):
        row = {"_itype": "etf_strategy", "instrument_type": "stock"}
        self.assertEqual(screener._row_type(row), "etf_strategy")

    def test_falls_back_to_document_instrument_type(self):
        self.assertEqual(screener._row_type({"instrument_type": "etf_broad"}),
                         "etf_broad")

    def test_missing_sentinels_are_treated_as_empty(self):
        # NaN/None/''/'nan' 都是「没有类型」，必须继续往下一列找；否则
        # str(nan) == 'nan' 会被当成一个未知类型（11-10 的另一种触发方式）。
        for bad in (float("nan"), None, "", "nan", " NaN "):
            with self.subTest(value=bad):
                self.assertEqual(
                    screener._row_type({"_itype": bad,
                                        "instrument_type": "etf_strategy"}),
                    "etf_strategy")

    def test_all_missing_returns_empty(self):
        self.assertEqual(screener._row_type({}), "")
        self.assertEqual(screener._row_type({"_itype": float("nan")}), "")
        self.assertEqual(screener._row_type(None), "")

    def test_pandas_series_and_na(self):
        series = pd.Series({"_itype": pd.NA, "instrument_type": "etf_broad"})
        self.assertEqual(screener._row_type(series), "etf_broad")
        self.assertEqual(
            screener._row_type(pd.Series({"_itype": "etf_sector"})),
            "etf_sector")


class BlockedByRegimeTest(unittest.TestCase):
    """`_blocked_by_regime`：类型可判时按类型，判不出时保守拦截。"""

    def test_type_missing_and_no_code_is_conservatively_blocked(self):
        # 没有类型、也没有代码可兜底 → 判不出。防御档宁可少买也不误放行，
        # 所以这里写死为 True（与修复前对「类型缺失」的最终处理一致）。
        self.assertTrue(_blocked_by_regime(float("nan"), True))
        self.assertTrue(_blocked_by_regime(None, True))
        self.assertTrue(_blocked_by_regime("", True))

    def test_code_fallback_allows_broad_and_strategy(self):
        # 510880 红利ETF（_STRATEGY_ETF）、510300 沪深300（_BROAD_ETF）。
        self.assertFalse(_blocked_by_regime(float("nan"), True, code="510880"))
        self.assertFalse(_blocked_by_regime(None, True, code="510300"))
        self.assertFalse(_blocked_by_regime("", True, code="510880"))

    def test_code_fallback_blocks_sector_and_stock(self):
        # 512800 银行ETF → etf_sector；600519 个股 → 非放行类型。
        self.assertTrue(_blocked_by_regime(float("nan"), True, code="512800"))
        self.assertTrue(_blocked_by_regime(None, True, code="600519"))

    def test_unknown_code_still_blocks(self):
        # 代码表与名称都认不出 → _classify_etf 兜底 etf_sector → 防御档拦。
        self.assertTrue(_blocked_by_regime(None, True, code="159999"))

    def test_classifier_failure_fails_closed(self):
        with mock.patch.object(screener, "_classify_etf",
                               side_effect=RuntimeError("分类器坏了")):
            self.assertTrue(_blocked_by_regime(None, True, code="510880"))

    def test_explicit_types_unchanged(self):
        self.assertFalse(_blocked_by_regime("etf_broad", True))
        self.assertFalse(_blocked_by_regime("etf_strategy", True))
        self.assertTrue(_blocked_by_regime("etf_sector", True))
        self.assertTrue(_blocked_by_regime("stock", True))

    def test_allow_buy_broad_false_keeps_legacy_semantics(self):
        # allow_buy_broad=False 是「不放宽」，不是「全放行」：防御档豁免根本
        # 不生效，因此谁都不因这一条被拦（真正的拦截在上游冲突/数据检查）。
        for itype in (None, float("nan"), "", "stock", "etf_sector"):
            with self.subTest(itype=itype):
                self.assertFalse(_blocked_by_regime(itype, False))
                self.assertFalse(
                    _blocked_by_regime(itype, False, code="510880"))


class DefenseExemptionEndToEndTest(unittest.TestCase):
    """分配阶段端到端：只带 `_itype` 的候选在防御档下的放行/拦截。"""

    def test_real_1110_strategy_etfs_get_funded(self):
        """11-10 真实矛盾：etf_strategy × 防御档 → 应可买，而不是「防御档拦」。"""
        df = pd.DataFrame([
            _row("510880", 3.402, score=0.90, itype="etf_strategy",
                 qbot_strategy_score=0.609, name="红利ETF"),
            _row("510720", 1.022, score=0.85, itype="etf_strategy",
                 qbot_strategy_score=0.636, name="红利低波ETF"),
        ])
        ctx = _ctx(available_cash=5582.36, total_assets=5582.36)
        out = _by_code(_alloc(df, ctx, max_position_pct=0.2, max_stocks=5))

        for code in ("510880", "510720"):
            row = out[code]
            self.assertTrue(bool(row["can_buy"]),
                            f"{code} 应可买，实际 reason={row['recommend_reason']}")
            self.assertNotIn(REGIME_NOTE, row["recommend_reason"])
            self.assertGreater(int(row["recommend_quantity"]), 0)

        # 单标上限 = 5582.36 × 20% = 1116.47 元；一手 340.2 / 102.2 元。
        self.assertEqual(out["510880"]["recommend_quantity"], 300)   # 3 手
        self.assertEqual(out["510880"]["recommend_amount"], 1020.6)
        self.assertEqual(out["510720"]["recommend_quantity"], 1000)  # 10 手
        self.assertEqual(out["510720"]["recommend_amount"], 1022.0)
        total = sum(float(r["recommend_amount"]) for r in out.values())
        self.assertLessEqual(total, 5582.36 * 0.7 + 0.01)

    def test_nan_itype_falls_back_to_code_and_is_funded(self):
        """_itype=NaN、无 instrument_type、can_buy 缺失：按 code 识别为策略 ETF。"""
        df = pd.DataFrame([
            _row("510880", 3.402, score=0.9, itype=float("nan")),
        ])
        out = _by_code(_alloc(df))
        row = out["510880"]
        self.assertTrue(bool(row["can_buy"]))
        self.assertNotIn(REGIME_NOTE, row["recommend_reason"])
        self.assertGreater(int(row["recommend_quantity"]), 0)

    def test_nan_instrument_type_without_itype_falls_back_to_code(self):
        """文档式行：instrument_type=NaN、没有 _itype，也要能按代码识别。"""
        df = pd.DataFrame([
            _row("510880", 3.402, score=0.9,
                 instrument_type=float("nan")),
        ])
        row = _by_code(_alloc(df))["510880"]
        self.assertTrue(bool(row["can_buy"]))
        self.assertNotIn(REGIME_NOTE, row["recommend_reason"])
        self.assertGreater(int(row["recommend_quantity"]), 0)

    def test_document_style_instrument_type_still_works(self):
        """落库/文档行只有 instrument_type：走 _row_type 的第二优先级。"""
        df = pd.DataFrame([
            _row("510300", 4.0, score=0.9, instrument_type="etf_broad"),
            _row("600001", 10.0, score=0.8, instrument_type="stock"),
        ])
        out = _by_code(_alloc(df))
        self.assertGreater(int(out["510300"]["recommend_quantity"]), 0)
        self.assertEqual(int(out["600001"]["recommend_quantity"]), 0)
        self.assertIn(REGIME_NOTE, out["600001"]["recommend_reason"])

    def test_sector_etf_is_still_blocked(self):
        """负控：行业/主题 ETF 在防御档仍被拦（不能因为修复而放松）。"""
        df = pd.DataFrame([
            _row("512800", 1.0, score=0.9, itype="etf_sector"),
        ])
        row = _by_code(_alloc(df))["512800"]
        self.assertFalse(bool(row["can_buy"]))
        self.assertEqual(int(row["recommend_quantity"]), 0)
        self.assertIn(REGIME_NOTE, row["recommend_reason"])

    def test_unknown_type_and_code_is_still_blocked(self):
        """类型缺失且代码认不出：维持保守拦截，并写清是防御档拦的。"""
        df = pd.DataFrame([
            _row("159999", 1.0, score=0.9, itype=float("nan")),
        ])
        row = _by_code(_alloc(df))["159999"]
        self.assertFalse(bool(row["can_buy"]))
        self.assertIn(REGIME_NOTE, row["recommend_reason"])

    def test_non_defense_regime_does_not_block_by_type(self):
        """allow_buy_broad=False：不因类型豁免被拦，谁都可以参与分配。"""
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock",
                 can_buy=False),
        ])
        row = _by_code(_alloc(df, regime_allow_broad=False))["600001"]
        self.assertTrue(bool(row["can_buy"]))
        self.assertNotIn(REGIME_NOTE, row["recommend_reason"])

    def test_multi_round_itype_only_row_is_funded(self):
        """多轮路径（~1428）同样只带 `_itype`：不应被防御档误拦。"""
        cand = _row("510880", 3.402, score=0.9, itype="etf_strategy",
                    can_buy=True, qbot_strategy_score=0.9,
                    news_sentiment_score=0.5, factor_scores={})
        snapshots = [
            {"candidates": [dict(cand)], "round_index": i,
             "screened_at": datetime.now()}
            for i in (1, 2, 3)
        ]
        doc = _build_multi_round_doc(
            "sim", 3, snapshots, _ctx(),
            max_position_pct=0.2, max_stocks=5, deploy_cash_pct=0.7,
            lot_size=100, failed_rounds=[], regime_allow_broad=True)
        row = doc["candidates"][0]
        self.assertTrue(bool(row["can_buy"]),
                        f"多轮策略 ETF 应可买，实际 reason={row['recommend_reason']}")
        self.assertNotIn(REGIME_NOTE, row["recommend_reason"])
        self.assertGreater(int(row["recommend_quantity"]), 0)

    def test_multi_round_sector_etf_is_still_blocked(self):
        cand = _row("512800", 1.0, score=0.9, itype="etf_sector",
                    can_buy=True, qbot_strategy_score=0.9,
                    news_sentiment_score=0.5, factor_scores={})
        snapshots = [
            {"candidates": [dict(cand)], "round_index": i,
             "screened_at": datetime.now()}
            for i in (1, 2, 3)
        ]
        doc = _build_multi_round_doc(
            "sim", 3, snapshots, _ctx(),
            max_position_pct=0.2, max_stocks=5, deploy_cash_pct=0.7,
            lot_size=100, failed_rounds=[], regime_allow_broad=True)
        row = doc["candidates"][0]
        self.assertFalse(bool(row["can_buy"]))
        self.assertIn(REGIME_NOTE, row["recommend_reason"])


class InheritedCanBuyTest(unittest.TestCase):
    """上一阶段 can_buy=False 的继承规则：有原因才拦，没原因重新评估。"""

    def test_bare_can_buy_false_is_reevaluated(self):
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock", can_buy=False),
        ])
        out = _alloc(df, regime_allow_broad=False)
        row = _by_code(out)["600001"]
        self.assertTrue(bool(row["can_buy"]))
        self.assertGreater(int(row["recommend_quantity"]), 0)
        self.assertNotIn("风控拦截", row["recommend_reason"])
        self.assertNotIn(REGIME_NOTE, row["recommend_reason"])

    def test_bare_can_buy_false_is_traceable_in_detail(self):
        """重新评估要留下痕迹，便于回溯「上一阶段为什么判过不可买」。"""
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock", can_buy=False),
        ])
        row = _by_code(_alloc(df, regime_allow_broad=False))["600001"]
        self.assertIn("上一阶段已判定不可买（原因未知）",
                      str(row["detail"].get("pre_stage_note") or ""))

    def test_signal_conflict_still_blocks(self):
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock", can_buy=False,
                 recommend_reason="近期出现高置信卖出信号，本次选股降级为观察。",
                 detail={"signal_conflict": {"action": "卖出",
                                             "policy": "recent_sell_blocks_buy"}}),
        ])
        row = _by_code(_alloc(df, regime_allow_broad=False))["600001"]
        self.assertFalse(bool(row["can_buy"]))
        self.assertEqual(int(row["recommend_quantity"]), 0)
        self.assertIn("降级为观察", row["recommend_reason"])

    def test_qbot_unevaluable_still_blocks(self):
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock",
                 qbot_evaluable=False, data_gap="bars"),
        ])
        row = _by_code(_alloc(df, regime_allow_broad=False))["600001"]
        self.assertFalse(bool(row["can_buy"]))
        self.assertEqual(int(row["recommend_quantity"]), 0)
        self.assertIn(GAP_NOTE, row["recommend_reason"])

    def test_data_gap_alone_still_blocks(self):
        """只写了 data_gap、没有 qbot_evaluable 的历史行也必须拦。"""
        df = pd.DataFrame([
            _row("600001", 10.0, score=0.9, itype="stock", data_gap="bars"),
        ])
        row = _by_code(_alloc(df, regime_allow_broad=False))["600001"]
        self.assertFalse(bool(row["can_buy"]))
        self.assertEqual(int(row["recommend_quantity"]), 0)
        self.assertIn("K线数据不足", row["recommend_reason"])
        self.assertIn("data_gap=bars", row["recommend_reason"])

    def test_regime_note_differs_from_conflict_note(self):
        """「谁拦的」可区分：防御档与信号冲突各自写自己的原因。"""
        df = pd.DataFrame([
            # 个股：防御档拦（没有信号冲突，reason 应为防御档文案）
            _row("600001", 10.0, score=0.9, itype="stock", can_buy=False),
            # 宽基 + 信号冲突：防御档放行，只有冲突拦
            _row("510300", 4.0, score=0.8, itype="etf_broad", can_buy=False,
                 detail={"signal_conflict": {"action": "卖出"}}),
        ])
        out = _by_code(_alloc(df))
        self.assertIn(REGIME_NOTE, out["600001"]["recommend_reason"])
        self.assertIn("风控拦截", out["510300"]["recommend_reason"])
        self.assertNotIn(REGIME_NOTE, out["510300"]["recommend_reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
