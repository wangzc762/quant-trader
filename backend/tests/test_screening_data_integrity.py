"""2026-10-19 盘前选股事故回归：行情口径、分页完整性、零候选可见性、
快速分析重试、邮件覆盖范围。

事故事实（生产实测，10-12~10-16）：
- real 模式盘前选股连续 5 个交易日 0 候选：新浪 ETF 行情在 09:00 交易日
  翻转后把当日「成交额」整列置 0，而流动性门槛是 `成交额 >= 5000 万`，
  于是整个市场 100% 被砍掉，还被归类成「合法零候选」；
- 分页源被限流时会静默返回残缺市场（实测全量 1706 条 → 盘前 858 条 →
  限流后 5 条），全部被当成「完整的全市场」；
- 零候选既不落库也不告警，连续 5 个交易日无人发现；
- 同期 000858 连续 4 天「分析异常: 快速分析失败: 模型未返回有效交易决策」；
- 邮件只说「今日无买卖信号」，看不出结论只覆盖 2 只自选股。
"""
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd


def _sina_row(i: int) -> dict:
    return {"code": f"51{i:04d}", "name": f"ETF{i}", "trade": "1.0",
            "changepercent": "0.1", "amount": "1000000", "settlement": "1.0"}


class AmountBackfillTest(unittest.TestCase):
    """修复 1：当日成交额为 0/缺失时，用上一交易日已定稿成交额兜底。"""

    def setUp(self):
        """单测不许读生产 Mongo。

        `_backfill_amount_from_bars` 有两个数据来源：bar_store 的定稿成交额、
        以及每次选股落库的 `universe_amounts` 快照。两者都打桩成空，需要数据
        的用例自己再 patch（内层 patch 覆盖外层），否则容器里跑测试会读到当天
        真实的快照数据，用例时绿时红。
        """
        from backend.engine import bar_store, screener
        for p in (patch.object(bar_store, "latest_settled_amounts",
                               return_value={}),
                  patch.object(screener, "_latest_universe_amounts",
                               return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def _df(self):
        return pd.DataFrame({
            "code": ["510050", "588000", "159915"],
            "name": ["50ETF", "科创50", "创业板"],
            "price": [3.0, 1.0, 2.0],
            "pct_chg": [0.1, -0.2, 0.3],
            "amount": [0.0, float("nan"), 9.0e8],
        })

    def test_zero_and_missing_fall_back_to_previous_session(self):
        from backend.engine import bar_store, screener
        with patch.object(bar_store, "latest_settled_amounts",
                          return_value={"510050": 5.4e9, "588000": 3.1e8}):
            out = screener._backfill_amount_from_bars(self._df())
        by_code = out.set_index("code")
        self.assertEqual(by_code.loc["510050", "amount"], 5.4e9)
        self.assertEqual(by_code.loc["588000", "amount"], 3.1e8)
        self.assertTrue(bool(by_code.loc["510050", "amount_is_proxy"]))
        self.assertTrue(bool(by_code.loc["588000", "amount_is_proxy"]))

    def test_backfilled_rows_carry_the_previous_session_kind(self):
        """口径必须可区分：上一交易日成交额 ≠ 市值/份额代理。"""
        from backend.engine import bar_store, screener
        with patch.object(bar_store, "latest_settled_amounts",
                          return_value={"510050": 5.4e9, "588000": 3.1e8}):
            out = screener._backfill_amount_from_bars(self._df())
        by_code = out.set_index("code")
        self.assertEqual(by_code.loc["510050", "amount_proxy_kind"],
                         "prev_settled_amount")
        self.assertEqual(by_code.loc["159915", "amount_proxy_kind"], "")

    def test_source_level_market_cap_fallback_keeps_its_own_kind(self):
        """源侧已经用市值顶过的行，不能被标成「上一交易日成交额」。"""
        from backend.engine import bar_store, screener
        df = self._df()
        df["amount_is_proxy"] = [True, False, False]
        df["amount_proxy_kind"] = ["market_cap", "", ""]
        with patch.object(bar_store, "latest_settled_amounts",
                          return_value={"588000": 3.1e8}):
            out = screener._backfill_amount_from_bars(df)
        by_code = out.set_index("code")
        self.assertEqual(by_code.loc["588000", "amount_proxy_kind"],
                         "prev_settled_amount")
        self.assertEqual(by_code.loc["510050", "amount_proxy_kind"], "market_cap")

    def test_recommend_reason_says_which_amount_it_used(self):
        """推荐理由不能把「市值顶替成交额」和「昨日成交额兜底」说成一回事。"""
        from backend.engine import screener
        prev = screener._recommend_reason(
            {"amount": 6.0e8, "amount_is_proxy": True,
             "amount_proxy_kind": "prev_settled_amount"}, 1, 0.8, True, 1.0, 1.0)
        self.assertIn("上一交易日成交额", prev)
        cap = screener._recommend_reason(
            {"amount": 6.0e8, "amount_is_proxy": True,
             "amount_proxy_kind": "market_cap"}, 1, 0.8, True, 1.0, 1.0)
        self.assertIn("规模/份额", cap)
        real = screener._recommend_reason(
            {"amount": 6.0e8, "amount_is_proxy": False}, 1, 0.8, True, 1.0, 1.0)
        self.assertIn("成交额充足", real)

    def test_etf_spot_normalizer_labels_the_source_fallback(self):
        """`_normalize_etf_spot` 用「流通市值」补 NaN 时要标 market_cap。"""
        from backend.engine import screener
        df = pd.DataFrame({
            "代码": ["510050"], "名称": ["50ETF"], "最新价": ["3.0"],
            "涨跌幅": ["0.1"], "成交额": [float("nan")],
            "流通市值": [5.0e9],
        })
        out = screener._normalize_etf_spot(df)
        row = out.iloc[0]
        self.assertTrue(bool(row["amount_is_proxy"]))
        self.assertEqual(row["amount_proxy_kind"], "market_cap")

    def test_real_amount_is_untouched_and_not_marked(self):
        """同一批里既有兜底行也有真实行情行：真实行不得被改写或标记。"""
        from backend.engine import bar_store, screener
        with patch.object(bar_store, "latest_settled_amounts",
                          return_value={"510050": 5.4e9, "588000": 3.1e8}):
            out = screener._backfill_amount_from_bars(self._df())
        row = out.set_index("code").loc["159915"]
        self.assertEqual(row["amount"], 9.0e8)
        self.assertFalse(bool(row["amount_is_proxy"]))

    def test_no_history_does_not_invent_numbers(self):
        from backend.engine import bar_store, screener
        with patch.object(bar_store, "latest_settled_amounts", return_value={}):
            out = screener._backfill_amount_from_bars(self._df())
        self.assertEqual(out.set_index("code").loc["510050", "amount"], 0.0)

    def test_backfill_keeps_liquidity_gate_alive(self):
        """事故核心：成交额归零时门槛会把全市场砍光，兜底后必须还有标的能过。"""
        from backend.engine import bar_store, screener
        df = self._df()
        df["amount"] = 0.0
        with patch.object(bar_store, "latest_settled_amounts",
                          return_value={"510050": 5.4e9, "588000": 3.1e8}):
            out = screener._backfill_amount_from_bars(df)
        self.assertEqual(int((out["amount"] >= 5e7).sum()), 2)


class SinaPaginationTest(unittest.TestCase):
    """修复 2：分页完整性 —— 可疑空页重试，掐断判定为失败而不是残缺市场。"""

    def test_full_page_then_empty_is_truncation(self):
        from backend.engine import etf_spot

        def fake(page, **kw):
            return [_sina_row(i) for i in range(100)] if page == 1 else []

        with patch.object(etf_spot, "_sina_page", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "掐断"):
                etf_spot.sina_spot()

    def test_normal_final_partial_page_is_not_truncation(self):
        from backend.engine import etf_spot

        def fake(page, **kw):
            return [_sina_row(i) for i in range(5)] if page == 1 else []

        with patch.object(etf_spot, "_sina_page", side_effect=fake) as page:
            out = etf_spot.sina_spot()
        self.assertEqual(len(out), 5)
        # 上一页不满页 → 空页就是列表结束，不得要求重试（事故前这里多打两次请求）
        self.assertFalse(page.call_args_list[1].kwargs.get("retry_empty"))

    def test_suspicious_empty_page_is_retried(self):
        from backend.engine import etf_spot
        seq = {"n": 0}

        class _Resp:
            def __init__(self, payload):
                self._p = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._p

        def fake_get(url, params=None, timeout=None):
            seq["n"] += 1
            if seq["n"] == 2:            # 第一页首次为空，重试后拿到数据
                return _Resp([_sina_row(1)])
            return _Resp([])

        with patch.object(etf_spot.requests, "get", side_effect=fake_get), \
                patch.object(etf_spot.time, "sleep"):
            out = etf_spot.sina_spot()
        self.assertEqual(len(out), 1)
        self.assertGreaterEqual(seq["n"], 2)


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs
        self.updates = []

    def find_one(self, query):
        return self.docs.get(query.get("_id"))

    def update_one(self, query, update, upsert=False):
        self.updates.append((query, update, upsert))
        return SimpleNamespace(modified_count=1)


class _FakeDB:
    def __init__(self, docs=None):
        self.coll = _FakeCollection(docs or {})

    def __getitem__(self, name):
        return self.coll


class UniverseHighWaterTest(unittest.TestCase):
    """修复 2 的第二道闸：条数明显少于历史高水位 → 判定截断，换源。"""

    def test_throttled_partial_listing_is_rejected(self):
        from backend.engine import screener
        db = _FakeDB({"etf_universe:sina": {"_id": "etf_universe:sina", "max_rows": 1706}})
        with patch("backend.db.get_db", return_value=db):
            self.assertFalse(screener._universe_plausible(5, "sina"))
            self.assertFalse(screener._universe_plausible(858, "sina"))

    def test_full_listing_is_accepted_and_raises_the_mark(self):
        from backend.engine import screener
        db = _FakeDB({"etf_universe:sina": {"_id": "etf_universe:sina", "max_rows": 1000}})
        with patch("backend.db.get_db", return_value=db):
            self.assertTrue(screener._universe_plausible(1706, "sina"))
        self.assertTrue(db.coll.updates, "新高水位必须写回")

    def test_marks_are_per_source(self):
        """不同源的全集大小不同，混用会互相误杀。"""
        from backend.engine import screener
        db = _FakeDB({"etf_universe:sina": {"_id": "etf_universe:sina", "max_rows": 1706}})
        with patch("backend.db.get_db", return_value=db):
            self.assertTrue(screener._universe_plausible(200, "tencent"))

    def test_without_db_does_not_block(self):
        from backend.engine import screener
        with patch("backend.db.get_db", return_value=None):
            self.assertTrue(screener._universe_plausible(3, "sina"))


class ZeroCandidateVisibilityTest(unittest.TestCase):
    """修复 3：零候选必须落库 + 告警，不再静默。"""

    def _stub_df(self):
        return pd.DataFrame({
            "code": ["510050", "510300"],
            "name": ["50ETF", "300ETF"],
            "price": [3.0, 4.0],
            "pct_chg": [0.1, -0.2],
            "amount": [0.0, 0.0],
        })

    def test_no_candidates_is_persisted_and_alerted(self):
        from backend.engine import bar_store, screener
        saved, emitted = [], []

        with patch.object(screener, "_fetch_spot_data", return_value=self._stub_df()), \
                patch.object(screener, "_load_account_context",
                             return_value=SimpleNamespace(available_cash=0.0,
                                                          total_assets=0.0)), \
                patch.object(screener, "_insert_screening_doc",
                             side_effect=lambda doc, strict=False: saved.append(doc) or "id"), \
                patch.object(bar_store, "latest_settled_amounts", return_value={}), \
                patch("backend.db.get_db", return_value=None), \
                patch("backend.config.get_config",
                      return_value={"screening": {"instrument_types": ["etf_broad", "etf_sector"],
                                                  "min_amount": 5e7, "enabled": True}}), \
                patch("backend.alerts.emit", side_effect=lambda alerts: emitted.extend(alerts)):
            doc = screener.run_screening(mode="real", save=True, return_result=True)

        self.assertEqual(doc["result_status"], "no_candidates")
        self.assertEqual(doc["save_status"], "saved")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["result_status"], "no_candidates")
        # 逐级剩余必须写进文档：只盯着「零候选」分不清是没机会还是行情坏了
        funnel = {g["gate"]: g["remaining"] for g in doc["conditions"]["gate_funnel"]}
        self.assertEqual(funnel.get("成交额≥5e+07"), 0)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].key, "screening:no_candidates:real")
        self.assertEqual(emitted[0].severity, "warning")
        self.assertIn("成交额≥5e+07:0", emitted[0].detail)

    def test_alert_is_rising_edge_and_resolved_on_success(self):
        from backend.engine import screener
        emitted, resolved = [], []
        with patch("backend.alerts.emit", side_effect=lambda a: emitted.extend(a)), \
                patch("backend.alerts.resolve", side_effect=lambda keys: resolved.extend(keys)):
            screener._alert_no_candidates("sim", [("成交额≥5e+07", 0)], 100)
            screener._resolve_no_candidates("sim")
        self.assertEqual(emitted[0].key, "screening:no_candidates:sim")
        self.assertEqual(resolved, ["screening:no_candidates:sim"])


class QuickAnalysisRetryTest(unittest.TestCase):
    """修复 4：一次 LLM 抖动不等于这只标的今天没有结论。"""

    def _llm(self, reply):
        class _L:
            def __init__(self, model, **kw):
                self.model = model

            def invoke(self, prompt):
                return SimpleNamespace(content=reply(self.model))
        return _L

    @staticmethod
    def _patch_llm(factory):
        # analyst.py 里是函数内局部导入（`from langchain_openai import ChatOpenAI`），
        # 所以只能整模块替换 sys.modules；这样本地没装 langchain_openai 也能跑。
        mod = types.ModuleType("langchain_openai")
        mod.ChatOpenAI = factory
        return patch.dict(sys.modules, {"langchain_openai": mod})

    def test_empty_first_response_is_retried(self):
        from backend.engine import analyst
        calls = []

        def reply(model):
            calls.append(model)
            return "" if len(calls) == 1 else '{"action": "持有", "confidence": 0.5}'

        cfg = {"quick_model": "m1", "base_url": "u", "api_key": "k"}
        with self._patch_llm(self._llm(reply)), patch("time.sleep"):
            decision, model, err = analyst._invoke_quick_llm("p", cfg)
        self.assertEqual(decision.get("action"), "持有")
        self.assertEqual(model, "m1")
        self.assertEqual(err, "")
        self.assertEqual(len(calls), 2)

    def test_garbage_first_response_is_retried(self):
        from backend.engine import analyst
        calls = []

        def reply(model):
            calls.append(model)
            return "抱歉，我无法判断。" if len(calls) == 1 else '{"action": "卖出"}'

        cfg = {"quick_model": "m1", "base_url": "u", "api_key": "k"}
        with self._patch_llm(self._llm(reply)), patch("time.sleep"):
            decision, model, err = analyst._invoke_quick_llm("p", cfg)
        self.assertEqual(decision.get("action"), "卖出")
        self.assertEqual(len(calls), 2)

    def test_second_model_is_used_before_giving_up(self):
        from backend.engine import analyst
        calls = []

        def reply(model):
            calls.append(model)
            return '{"action": "持有"}' if model == "m2" else ""

        cfg = {"quick_model": "m1", "quick_model2": "m2",
               "base_url": "u", "api_key": "k"}
        with self._patch_llm(self._llm(reply)), patch("time.sleep"):
            decision, model, err = analyst._invoke_quick_llm("p", cfg)
        self.assertEqual(model, "m2")
        self.assertEqual(calls, ["m1", "m1", "m2"])

    def test_all_attempts_failing_still_reports_analysis_failure(self):
        from backend.engine import analyst
        cfg = {"quick_model": "m1", "base_url": "u", "api_key": "k"}
        with self._patch_llm(self._llm(lambda m: "")), patch("time.sleep"):
            decision, model, err = analyst._invoke_quick_llm("p", cfg)
        self.assertIsNone(decision)
        self.assertTrue(err)


class EmailScopeTest(unittest.TestCase):
    """修复 5：邮件必须写清「本次有没有做全市场选股」。"""

    def test_no_scope_keeps_old_behaviour(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "sim", "模拟", "today")
        self.assertIn("今日无买卖信号", html)
        self.assertNotIn("未做全市场选股", html)

    def test_screened_run_has_no_banner(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "real", "实盘", "today",
                              {"screened": True, "queued": 15})
        self.assertNotIn("未做全市场选股", html)

    def test_watchlist_only_run_states_its_scope(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "sim", "模拟", "today",
                              {"screened": False, "queued": 2})
        self.assertIn("未做全市场选股", html)
        self.assertIn("<b>2</b> 只标的", html)
        self.assertIn("今日无买卖信号", html)

    def test_llm_prompt_is_told_the_scope(self):
        from backend.engine.email_sender import _scope_prompt_line
        self.assertEqual(_scope_prompt_line(None), "")
        self.assertEqual(_scope_prompt_line({"screened": True, "queued": 15}), "")
        line = _scope_prompt_line({"screened": False, "queued": 2})
        self.assertIn("没有做全市场选股", line)
        self.assertIn("2 只标的", line)

    def test_send_analysis_email_accepts_scope(self):
        from backend.engine import email_sender
        with patch.object(email_sender, "is_enabled", return_value=True), \
                patch.object(email_sender, "_cfg", return_value={
                    "sender": "s", "password": "p", "receiver": "r"}), \
                patch.object(email_sender, "_smtp_send") as smtp:
            email_sender.send_analysis_email(
                [{"stock_code": "600519", "action": "持有", "reasoning": "综合评分" * 10}],
                "sim", {"screened": False, "queued": 2})
        self.assertIn("未做全市场选股", smtp.call_args.kwargs["html"])

    def test_deep_limit_is_disclosed_when_fewer_analysed(self):
        """选出 15 只、只分析 5 只：邮件必须写出来，否则像全市场只有 5 只。"""
        from backend.engine.email_sender import _scope_banner, _scope_prompt_line
        scope = {"screened": True, "queued": 5, "candidates": 15, "deep_limit": 5}
        banner = _scope_banner(scope)
        self.assertIn("<b>15</b> 只候选", banner)
        self.assertIn("前 <b>5</b> 只", banner)
        self.assertIn("只深度分析了前 5 只", _scope_prompt_line(scope))

    def test_no_deep_limit_line_when_all_analysed(self):
        from backend.engine.email_sender import _scope_banner
        self.assertEqual(
            _scope_banner({"screened": True, "queued": 15,
                           "candidates": 15, "deep_limit": 15}), "")
        self.assertEqual(
            _scope_banner({"screened": True, "queued": 15,
                           "candidates": 15, "deep_limit": 0}), "")


class GateLedgerTest(unittest.TestCase):
    """配了但跑不起来的门槛必须留痕，不能看起来像已经筛过。"""

    def _df(self, with_vol_ratio: bool, values=None):
        codes = [f"51005{i}" for i in range(len(values))] if values else ["510050"]
        cols = {
            "code": codes,
            "name": ["50ETF"] * len(codes),
            "price": [3.0] * len(codes),
            "pct_chg": [0.1] * len(codes),
            "amount": [8.0e8] * len(codes),
        }
        if with_vol_ratio:
            cols["vol_ratio"] = values if values is not None else [None]
        return pd.DataFrame(cols)

    def _run(self, df):
        from backend.engine import bar_store, screener
        saved = []
        ctx = screener.AccountContext(mode="real", ok=False)
        with patch.object(screener, "_fetch_spot_data", return_value=df), \
                patch.object(screener, "_load_account_context", return_value=ctx), \
                patch.object(screener, "_insert_screening_doc",
                             side_effect=lambda doc, strict=False: saved.append(doc) or "id"), \
                patch.object(bar_store, "latest_settled_amounts", return_value={}), \
                patch.object(screener, "_latest_universe_amounts", return_value={}), \
                patch.object(screener, "_apply_llm_news_assessment", side_effect=lambda d: d), \
                patch.object(screener, "_apply_recent_signal_conflicts", side_effect=lambda d, m: d), \
                patch("backend.db.get_db", return_value=None), \
                patch("backend.config.get_config",
                      return_value={"screening": {"instrument_types": ["etf_broad"],
                                                  "min_amount": 5e7, "enabled": True,
                                                  "top_n": 1}}):
            doc = screener.run_screening(mode="real", save=True, return_result=True)
        return doc, saved

    def test_missing_vol_ratio_is_recorded_as_skipped(self):
        doc, saved = self._run(self._df(with_vol_ratio=False))
        self.assertTrue(saved)
        cond = saved[0]["conditions"]
        skipped = [g["gate"] for g in cond["skipped_gates"]]
        self.assertTrue(any("量比" in g for g in skipped))
        applied = [g["gate"] for g in cond["gate_funnel"]]
        self.assertFalse(any("量比" in g for g in applied))

    def test_all_nan_vol_ratio_is_recorded_as_skipped(self):
        doc, saved = self._run(self._df(with_vol_ratio=True))
        skipped = [g["gate"] for g in saved[0]["conditions"]["skipped_gates"]]
        self.assertTrue(any("量比" in g for g in skipped))

    def test_all_zero_vol_ratio_does_not_zero_the_pool(self):
        """字段在、整列是 0（源刚翻新交易日）：量比没有意义，不能拿来清零候选。"""
        doc, saved = self._run(self._df(with_vol_ratio=True, values=[0.0]))
        self.assertEqual(saved[0]["total"], 1)
        cond = saved[0]["conditions"]
        self.assertTrue(any("量比" in g["gate"] for g in cond["skipped_gates"]))
        self.assertFalse(any("量比" in g["gate"] for g in cond["gate_funnel"]))

    def test_usable_vol_ratio_is_applied(self):
        doc, saved = self._run(self._df(with_vol_ratio=True, values=[2.0]))
        cond = saved[0]["conditions"]
        funnel = {g["gate"]: g["remaining"] for g in cond["gate_funnel"]}
        self.assertEqual(funnel.get("量比≥1.2"), 1)
        self.assertEqual(cond["skipped_gates"], [])

    def test_mostly_zero_vol_ratio_is_skipped(self):
        doc, saved = self._run(
            self._df(with_vol_ratio=True, values=[0.0, 0.0, 0.0, 1.8]))
        cond = saved[0]["conditions"]
        self.assertTrue(any("量比" in g["gate"] for g in cond["skipped_gates"]))
        self.assertGreater(saved[0]["total"], 0)

    def test_success_doc_carries_the_gate_funnel(self):
        """正常出候选时也要记条件 —— 以前只有零候选分支才记。"""
        doc, saved = self._run(self._df(with_vol_ratio=False))
        funnel = {g["gate"]: g["remaining"] for g in saved[0]["conditions"]["gate_funnel"]}
        self.assertIn("价格有效", funnel)
        self.assertIn("成交额≥5e+07", funnel)
        self.assertEqual(funnel["成交额≥5e+07"], 1)
        self.assertEqual(saved[0]["total"], 1)


class QuietSignalsTest(unittest.TestCase):
    """「无买卖信号」时不能把持有/被降级的观点一起吞掉。"""

    def test_downgraded_sell_is_disclosed(self):
        from backend.engine.email_sender import _template_html
        sigs = [{"stock_code": "511130", "action": "持有",
                 "reasoning": "［自动降级］该标的无持仓，卖出建议降级为持有"}]
        html = _template_html([], sigs, "real", "实盘", "today")
        self.assertIn("今日无买卖信号", html)
        self.assertIn("511130", html)
        self.assertIn("没有该持仓", html)

    def test_plain_hold_is_listed_as_observation(self):
        from backend.engine.email_sender import _template_html
        sigs = [{"stock_code": "600519", "action": "持有",
                 "reasoning": "技术综合评分 0.47，位于中性区间"}]
        html = _template_html([], sigs, "sim", "模拟", "today")
        self.assertIn("600519", html)
        self.assertIn("未到买卖点", html)

    def test_no_signals_at_all_has_no_section(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "sim", "模拟", "today")
        self.assertIn("今日无买卖信号", html)
        self.assertNotIn("观察记录", html)

    def test_code_is_escaped(self):
        from backend.engine.email_sender import _quiet_signals_html
        html = _quiet_signals_html([{"stock_code": "<script>x</script>",
                                     "action": "持有", "reasoning": ""}])
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)


class UniverseSnapshotTest(unittest.TestCase):
    """成交额兜底的第二个来源：上一交易日的全市场成交额快照。

    K 线库只覆盖关注名单 + 历次候选（几百只），ETF 选股池有 1600+ 只。
    真实事故里行情源把整列成交额置 0，只靠 K 线兜底，ETF 池仍会被清空。
    """

    def _df(self, amounts):
        return pd.DataFrame({
            "code": ["510050", "588000", "159915", "511090"],
            "name": ["50ETF", "科创50", "创业板", "国债ETF"],
            "price": [3.0, 1.0, 2.0, 100.0],
            "pct_chg": [0.1, -0.2, 0.3, 0.0],
            "amount": amounts,
        })

    def test_zero_amounts_do_not_overwrite_snapshot(self):
        from backend.engine import screener
        df = self._df([0.0, 0.0, 0.0, 0.0])
        with patch.object(screener, "UNIVERSE_SNAPSHOT_MIN_ROWS", 1):
            self.assertEqual(screener._save_universe_amounts(df), 0)

    def test_healthy_fetch_is_saved(self):
        from backend.engine import screener
        saved = {}

        class _Coll:
            def update_one(self, flt, update, upsert=False):
                saved[flt["_id"]] = update["$set"]

        class _DB:
            def __getitem__(self, name):
                return _Coll()

        df = self._df([1e8, 2e8, 3e8, 1.5e8])
        with patch.object(screener, "UNIVERSE_SNAPSHOT_MIN_ROWS", 1), \
             patch("backend.db.get_db", return_value=_DB()):
            n = screener._save_universe_amounts(df, day="2026-10-20")
        self.assertEqual(n, 4)
        self.assertEqual(saved["2026-10-20"]["rows"], 4)
        self.assertAlmostEqual(saved["2026-10-20"]["amounts"]["511090"], 1.5e8)

    def test_backfill_uses_snapshot_when_bars_are_missing(self):
        from backend.engine import screener
        df = self._df([0.0, 0.0, 0.0, 0.0])
        with patch("backend.engine.bar_store.latest_settled_amounts",
                   return_value={}), \
             patch.object(screener, "_latest_universe_amounts",
                          return_value={"510050": 5.2e8, "511090": 9.1e8}):
            out = screener._backfill_amount_from_bars(df)
        got = dict(zip(out["code"], out["amount"]))
        self.assertAlmostEqual(got["510050"], 5.2e8)
        self.assertAlmostEqual(got["511090"], 9.1e8)
        # 快照里没有的标的不会被凭空造数
        self.assertEqual(got["588000"], 0.0)
        kinds = dict(zip(out["code"], out["amount_proxy_kind"]))
        self.assertEqual(kinds["510050"], "prev_settled_amount")
        self.assertEqual(kinds["588000"], "")

    def test_bars_take_precedence_over_snapshot(self):
        from backend.engine import screener
        df = self._df([0.0, 0.0, 0.0, 0.0])
        with patch("backend.engine.bar_store.latest_settled_amounts",
                   return_value={"510050": 6.0e8}), \
             patch.object(screener, "_latest_universe_amounts",
                          return_value={"510050": 1.0e8}):
            out = screener._backfill_amount_from_bars(df)
        got = dict(zip(out["code"], out["amount"]))
        self.assertAlmostEqual(got["510050"], 6.0e8)

    def test_no_db_means_empty_snapshot(self):
        from backend.engine import screener
        with patch("backend.db.get_db", return_value=None):
            self.assertEqual(screener._latest_universe_amounts(), {})


class BreadthGuardTest(unittest.TestCase):
    """市场宽度只能写可信样本。

    2026-10-21 生产 `market_meta._id="breadth"` 被写成 1.0（100% 上涨），
    来源是残缺样本（分页被限流后只剩几十条，或测试夹具的 3 只全涨）。
    这个值会进大盘择时：<0.20 直接判「防御」并停掉新开仓。
    """

    class _FakeColl:
        def __init__(self):
            self.written = []

        def update_one(self, flt, update, upsert=False):
            self.written.append((flt, update))

        def find(self, *_a, **_k):
            return []

    class _FakeDb:
        def __init__(self, coll):
            self._coll = coll

        def __getitem__(self, _name):
            return self._coll

    def _record(self, n_rows: int, reference: int, pct: float = 0.1):
        from backend.engine import screener
        # 测试包在导入时把 `_record_breadth` 换成了空实现（防止夹具写生产
        # Mongo），这里要验的正是它本身，所以取原始引用。
        record = getattr(screener, "_record_breadth_original", screener._record_breadth)
        coll = self._FakeColl()
        db = self._FakeDb(coll)
        df = pd.DataFrame({"code": [f"51{i:04d}" for i in range(n_rows)],
                           "pct_chg": [pct] * n_rows})
        with patch.object(screener, "_universe_reference_rows",
                          return_value=reference), \
             patch("backend.db.get_db", return_value=db):
            record(df)
        return coll.written

    def test_truncated_sample_is_not_recorded(self):
        self.assertEqual(self._record(5, reference=1700), [])

    def test_sample_below_absolute_floor_is_not_recorded(self):
        self.assertEqual(self._record(120, reference=0), [])

    def test_credible_sample_is_recorded_with_rows(self):
        written = self._record(900, reference=1700)
        self.assertEqual(len(written), 1)
        _flt, update = written[0]
        self.assertAlmostEqual(update["$set"]["breadth"], 1.0)
        self.assertEqual(update["$set"]["rows"], 900)

    def test_relative_floor_uses_history(self):
        # 历史全量 1700 → 至少 850 条；800 条仍算残缺
        self.assertEqual(self._record(800, reference=1700), [])

    def test_missing_pct_column_is_ignored(self):
        from backend.engine import screener
        with patch("backend.db.get_db", return_value=None):
            screener._record_breadth(pd.DataFrame({"code": ["510050"]}))


class ValuationDistributionTest(unittest.TestCase):
    """`valuation_distribution` 的说法要诚实：ETF 没有 PE/PB，不能报「无有效值」。

    2026-10-21 生产实测：样本 1645 只全是 ETF，接口返回
    `{"pe": "无有效值", "pb": "无有效值"}` —— 看起来像数据链断了，实际是
    标的类型天然没有这两个字段。
    """

    def _run(self, df, types, basic=None):
        from backend.engine import screener
        cfg = {"screening": {"instrument_types": types}}
        with patch("backend.config.get_config", return_value=cfg), \
                patch.object(screener, "_fetch_spot_data", return_value=df), \
                patch.object(screener, "_basic_valuation", return_value=basic or {}) as basic_mock:
            out = screener.valuation_distribution()
        return out, basic_mock

    def test_etf_universe_says_not_applicable(self):
        df = pd.DataFrame({"代码": ["511090", "511130"], "名称": ["国债ETF", "国债ETF2"],
                           "最新价": [100.0, 101.0], "涨跌幅": [0.1, 0.2]})
        out, basic_mock = self._run(df, ["etf_sector", "etf_broad"])
        self.assertEqual(out["样本"], 2)
        self.assertEqual(out["标的类型"], ["etf_broad", "etf_sector"])
        self.assertEqual(out["估值来源"], "不适用（ETF 无 PE/PB）")
        self.assertIn("ETF 没有 PE/PB", str(out["pe"]))
        self.assertIn("ETF 没有 PE/PB", str(out["pb"]))
        # ETF 池不该为了一个用不上的字段去拉全市场估值
        basic_mock.assert_not_called()

    def test_stock_quotes_still_report_quantiles(self):
        df = pd.DataFrame({"代码": ["600519", "000858", "600036"], "名称": ["茅台", "五粮液", "招行"],
                           "最新价": [1500.0, 130.0, 35.0], "涨跌幅": [0.1, 0.2, 0.3],
                           "市盈率-动态": [20.0, 30.0, 10.0],
                           "市净率": [8.0, 5.0, 1.2]})
        out, _ = self._run(df, ["stock"])
        self.assertEqual(out["样本"], 3)
        self.assertEqual(out["估值来源"], "实时行情")
        self.assertEqual(out["pe"]["有效"], 3)
        self.assertAlmostEqual(out["pe"]["中位"], 20.0)


class EmailRegimeTest(unittest.TestCase):
    """邮件必须写清大盘状态：防御档会拦掉所有买入，不能只说「无信号」。"""

    REGIME_DEFENSE = {"regime": "防御", "reason": "沪深300 跌破 MA20 与 MA60，暂停新开仓",
                      "allow_buy": False, "degraded": False}

    def test_defensive_regime_explains_blocked_buys(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "real", "实盘", "today",
                              {"screened": True, "queued": 15}, self.REGIME_DEFENSE)
        self.assertIn("大盘状态：防御", html)
        self.assertIn("所有新开仓都会被风控拦下", html)
        self.assertIn("不是个股没机会", html)

    def test_unknown_regime_says_filter_is_off(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "real", "实盘", "today", None,
                              {"regime": "未知", "reason": "指数数据不足",
                               "degraded": True})
        self.assertIn("大盘状态：未知", html)
        self.assertIn("没有做大盘过滤", html)

    def test_without_regime_no_banner(self):
        from backend.engine.email_sender import _template_html
        html = _template_html([], [], "sim", "模拟", "today")
        self.assertNotIn("大盘状态", html)

    def test_llm_prompt_is_told_to_attribute_blocked_buys_to_the_market(self):
        from backend.engine.email_sender import _regime_prompt_line
        self.assertEqual(_regime_prompt_line(None), "")
        line = _regime_prompt_line(self.REGIME_DEFENSE)
        self.assertIn("防御", line)
        self.assertIn("大盘层面", line)


if __name__ == "__main__":
    unittest.main()