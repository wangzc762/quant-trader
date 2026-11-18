# -*- coding: utf-8 -*-
"""``analysis.deep_budget_pct_of_nav``：把深度分析日预算按总资产折算。

为什么需要这组测试
------------------
换算公式本身在 :mod:`backend.engine.deep_budget`（``budget_from_nav`` /
``tokens_for_yuan``）里有单测；这里管的是**调度器怎么用它**，而这三件事
恰恰是最容易悄悄改坏、又最难从日志里看出来的：

1. **没配这个旋钮时一个字节都不能变**。既有用例会逐项断言 ``deep_limits``
   的键集合/值/日志行（``test_pre_market_deep_budget.py`` /
   ``test_scheduler_deep_gate.py``）。所以 ``_merge_nav_limit(None)`` 必须
   原样返回**同一个对象**，而不是顺手 ``dict()`` 一份 —— 多一个 ``nav_budget``
   键就会让「未配置」和「配置了」在下游长得不一样。
2. **脏配置一律降级，绝不抛异常**。配置是字符串（``"0.5"``）、布尔、负数、
   总资产读不到（``None`` / ``0`` / 非数）时都按「未配置」处理；部署里装着
   旧版 ``deep_budget``（没有那两个函数）时同样如此。盘前分析的主路径不能
   因为一个新旋钮而整体失败。
3. **取小**：配置上限是硬上限，资产折算只能把它压低，永远不能放宽。

``_nav_budget`` / ``_merge_nav_limit`` 都是模块级纯函数（不碰库、不读配置），
所以可以逐条钉住；最后一组 class 才真跑 ``_run_pre_market_impl``，确认这两个
函数真的被接进了预算初始化，而不是只有单测绿的孤儿代码。
"""
import os
import sys
import unittest
from contextlib import ExitStack
from unittest import mock

import backend.engine
from backend import scheduler
from backend.engine import deep_budget as deep_budget_mod
from backend.models import Action, Signal

# 另一个 worker 在同一个 PR 里给 deep_budget 加了这两个函数。为了让本模块
# 在「函数还没合进来」的分支上也能跑（而不是 ImportError/AttributeError），
# 依赖真实公式的用例统一跳过，其余用例用替身。
_HAS_NAV_FUNCS = (
    callable(getattr(deep_budget_mod, "budget_from_nav", None))
    and callable(getattr(deep_budget_mod, "tokens_for_yuan", None))
)

NAV_CFG = {"deep_budget_pct_of_nav": 0.5}
NAV = {"pct": 0.5, "yuan": 0.1116, "tokens": 55_800}


def _patch_nav_functions(yuan=0.1116, tokens=55_800):
    """把 ``deep_budget`` 的两个换算函数换成固定返回值（包属性级别）。

    ``create=True``：分支上可能还没有这两个名字；本组用例不该依赖它们存在。
    """
    return (
        mock.patch.object(deep_budget_mod, "budget_from_nav",
                          return_value=yuan, create=True),
        mock.patch.object(deep_budget_mod, "tokens_for_yuan",
                          return_value=tokens, create=True),
    )


class SchedulerNavBudgetHelperTest(unittest.TestCase):
    """``_nav_budget``：从配置 + 总资产到 ``{pct, yuan, tokens}`` 的纯换算。"""

    # ── 正常路径 ────────────────────────────────────────────────────
    @unittest.skipUnless(_HAS_NAV_FUNCS,
                         "deep_budget 尚未提供按资产折算函数")
    def test_real_formula_gives_expected_numbers(self):
        """5582.36 元 × 0.5%/年 ÷ 250 天 → 0.1116 元/天 → 55800 token。

        单价取环境变量（``QT_PRICE_IN_PER_MTOK``）的默认 2.0；显式钉住，
        避免开发机上的环境变量把这个期望值带偏。
        """
        with mock.patch.dict(os.environ, {"QT_PRICE_IN_PER_MTOK": "2.0"},
                             clear=False):
            got = scheduler._nav_budget(NAV_CFG, 5582.36)

        self.assertEqual(got, {"pct": 0.5, "yuan": 0.1116, "tokens": 55_800})
        self.assertIsInstance(got["pct"], float)
        self.assertIsInstance(got["yuan"], float)
        self.assertIsInstance(got["tokens"], int)
        self.assertAlmostEqual(got["yuan"], 0.1116, places=4)

    def test_passes_assets_and_pct_to_the_budget_module(self):
        budget, tokens = _patch_nav_functions()
        with budget as budget_fn, tokens as tokens_fn:
            got = scheduler._nav_budget({"deep_budget_pct_of_nav": 0.5}, 5582.36)

        budget_fn.assert_called_once_with(5582.36, 0.5)
        tokens_fn.assert_called_once_with(0.1116)
        self.assertEqual(got, NAV)

    def test_int_pct_is_a_valid_number(self):
        budget, tokens = _patch_nav_functions()
        with budget, tokens:
            got = scheduler._nav_budget({"deep_budget_pct_of_nav": 1}, 10_000)
        self.assertEqual(got["pct"], 1.0)
        self.assertIsInstance(got["pct"], float)

    # ── 配置缺失/脏值：一律 None ────────────────────────────────────
    def test_missing_pct_returns_none(self):
        self.assertIsNone(scheduler._nav_budget({}, 10_000))
        self.assertIsNone(
            scheduler._nav_budget({"deep_budget_pct_of_nav": None}, 10_000))

    def test_zero_or_negative_pct_returns_none(self):
        for pct in (0, 0.0, -0.5, -1):
            with self.subTest(pct=pct):
                self.assertIsNone(
                    scheduler._nav_budget({"deep_budget_pct_of_nav": pct},
                                          10_000))

    def test_string_pct_is_not_a_number(self):
        """``"0.5"`` 是配置写错，不是「帮我转一下」。

        与 :func:`deep_budget.budget_from_nav` 的口径一致：总资产与年化比例
        来自账户接口和部署配置，字符串几乎总是单位或格式填错了，静默强转
        只会让预算悄悄算错。
        """
        budget, tokens = _patch_nav_functions()
        with budget as budget_fn, tokens:
            self.assertIsNone(
                scheduler._nav_budget({"deep_budget_pct_of_nav": "0.5"},
                                     10_000))
        budget_fn.assert_not_called()

    def test_bool_pct_returns_none(self):
        self.assertIsNone(
            scheduler._nav_budget({"deep_budget_pct_of_nav": True}, 10_000))

    def test_non_dict_analysis_config_returns_none(self):
        for cfg in (None, [], "analysis", 3):
            with self.subTest(cfg=cfg):
                self.assertIsNone(scheduler._nav_budget(cfg, 10_000))

    @unittest.skipUnless(_HAS_NAV_FUNCS,
                         "deep_budget 尚未提供按资产折算函数")
    def test_pct_above_module_cap_is_rejected(self):
        """101%/年 超过 ``NAV_PCT_MAX``：由预算模块拒绝，这里如实跟随。"""
        self.assertIsNone(
            scheduler._nav_budget({"deep_budget_pct_of_nav": 101}, 10_000))

    # ── 总资产缺失/脏值：一律 None ──────────────────────────────────
    def test_unreadable_total_assets_returns_none(self):
        for nav in (None, 0, 0.0, -1, -5582.36, "5582.36", True,
                    float("nan"), float("inf"), 10 ** 400):
            with self.subTest(total_assets=nav):
                self.assertIsNone(scheduler._nav_budget(NAV_CFG, nav))

    # ── 预算模块缺失/异常：一律 None，且只留 debug ─────────────────
    def test_missing_budget_from_nav_returns_none(self):
        with mock.patch.object(deep_budget_mod, "budget_from_nav", None,
                               create=True):
            with self.assertLogs("backend.scheduler", level="DEBUG") as logs:
                self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))
        self.assertTrue(any("budget_from_nav" in line for line in logs.output),
                        logs.output)

    def test_missing_tokens_for_yuan_returns_none(self):
        with mock.patch.object(deep_budget_mod, "tokens_for_yuan", None,
                               create=True):
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_import_prefers_package_attribute_over_sys_modules(self):
        """``from backend.engine import deep_budget`` 取的是**包属性**。

        本仓库大量使用 ``from backend import x``，让「替换模块」有个坑：只
        ``patch.dict(sys.modules, ...)`` 不生效。这里故意让两个替身返回不同
        值，钉住真正被用到的那个，避免以后有人改错 patch 目标还以为覆盖到了。
        """
        pkg_fake = mock.Mock()
        pkg_fake.budget_from_nav.return_value = 0.1116
        pkg_fake.tokens_for_yuan.return_value = 55_800
        module_fake = mock.Mock()
        module_fake.budget_from_nav.return_value = 1.0
        module_fake.tokens_for_yuan.return_value = 1

        with mock.patch.dict(sys.modules,
                             {"backend.engine.deep_budget": module_fake}), \
             mock.patch.object(backend.engine, "deep_budget", pkg_fake):
            got = scheduler._nav_budget(NAV_CFG, 5582.36)

        self.assertEqual(got, NAV)

    def test_module_without_the_functions_returns_none(self):
        """旧版模块：没有 ``budget_from_nav`` 属性 → 当作未配置。"""
        fake = mock.Mock(spec=["tokens_for_yuan"])
        with mock.patch.object(backend.engine, "deep_budget", fake,
                               create=True):
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_budget_function_exception_returns_none(self):
        budget, tokens = _patch_nav_functions()
        with budget as budget_fn, tokens:
            budget_fn.side_effect = RuntimeError("boom")
            with self.assertLogs("backend.scheduler", level="DEBUG") as logs:
                self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))
        self.assertTrue(any("boom" in line for line in logs.output), logs.output)

    def test_tokens_function_exception_returns_none(self):
        budget, tokens = _patch_nav_functions()
        with budget, tokens as tokens_fn:
            tokens_fn.side_effect = RuntimeError("price broken")
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_budget_module_returning_none_returns_none(self):
        budget, tokens = _patch_nav_functions(yuan=None)
        with budget, tokens:
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_tokens_module_returning_none_returns_none(self):
        budget, tokens = _patch_nav_functions(tokens=None)
        with budget, tokens:
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_negative_tokens_returns_none(self):
        """两个换算函数都是纯算术、不该返回负数；真返回了就当算不出来。"""
        budget, tokens = _patch_nav_functions(tokens=-1)
        with budget, tokens:
            self.assertIsNone(scheduler._nav_budget(NAV_CFG, 10_000))

    def test_zero_yuan_and_zero_tokens_are_preserved(self):
        """0 元预算是**有效结果**（不是 None）：下游要靠它喊 WARNING。"""
        budget, tokens = _patch_nav_functions(yuan=0.0, tokens=0)
        with budget, tokens:
            got = scheduler._nav_budget(NAV_CFG, 10_000)
        self.assertEqual(got, {"pct": 0.5, "yuan": 0.0, "tokens": 0})

    def test_does_not_throw_for_any_silly_input(self):
        """兜底：任意脏配置都不能把盘前分析带崩（只允许返回 None/dict）。"""
        budget, tokens = _patch_nav_functions()
        silly = [None, {}, [], "x", 0, -1, 1e308, True, {"a": 1}]
        with budget, tokens:
            for cfg in silly:
                for nav in silly:
                    with self.subTest(cfg=cfg, nav=nav):
                        got = scheduler._nav_budget(cfg, nav)
                        if got is not None:
                            self.assertEqual(set(got),
                                             {"pct", "yuan", "tokens"})


class SchedulerNavBudgetMergeTest(unittest.TestCase):
    """``_merge_nav_limit``：与配置上限取小，且未配置时**零变化**。"""

    def test_unconfigured_returns_the_same_object(self):
        limits = {"token_limit": 600_000, "call_limit": 5}
        self.assertIs(scheduler._merge_nav_limit(limits, None), limits)
        self.assertIs(scheduler._merge_nav_limit(limits, {}), limits)
        # 同一个对象意味着连键顺序都没动；再多一个 nav_budget 键都是回归。
        self.assertEqual(limits, {"token_limit": 600_000, "call_limit": 5})

    def test_unlimited_config_adopts_the_nav_limit(self):
        got = scheduler._merge_nav_limit({"token_limit": 0, "call_limit": 0},
                                         NAV)
        self.assertEqual(got, {"token_limit": 55_800, "call_limit": 0,
                               "nav_budget": NAV})
        self.assertIs(got["nav_budget"], NAV)

    def test_takes_the_smaller_of_both_limits(self):
        cases = [
            (600_000, 55_800),   # 配置更宽 → 用资产折算
            (10_000, 10_000),    # 配置更紧 → 用配置
            (55_800, 55_800),    # 相等
        ]
        for configured, expected in cases:
            with self.subTest(configured=configured):
                got = scheduler._merge_nav_limit(
                    {"token_limit": configured, "call_limit": 0}, NAV)
                self.assertEqual(got["token_limit"], expected)

    def test_does_not_mutate_the_input(self):
        limits = {"token_limit": 600_000, "call_limit": 5}
        got = scheduler._merge_nav_limit(limits, NAV)
        self.assertEqual(limits, {"token_limit": 600_000, "call_limit": 5})
        self.assertIsNot(got, limits)

    def test_keeps_other_keys(self):
        limits = {"token_limit": 0, "call_limit": 3, "future_key": "kept"}
        got = scheduler._merge_nav_limit(limits, NAV)
        self.assertEqual(got["call_limit"], 3)
        self.assertEqual(got["future_key"], "kept")

    def test_missing_token_limit_means_unlimited(self):
        got = scheduler._merge_nav_limit({"call_limit": 1}, NAV)
        self.assertEqual(got["token_limit"], 55_800)

    def test_string_token_limit_is_treated_as_unlimited(self):
        """``read_limits`` 只产出 int；脏值别让合并抛异常。"""
        got = scheduler._merge_nav_limit({"token_limit": "abc"}, NAV)
        self.assertEqual(got["token_limit"], 55_800)

    def test_zero_nav_tokens_is_clamped_to_one(self):
        """资产折算为 0 时夹到 1，而不是落 0。

        下游 ``deep_budget.allow(..., token_limit=0)`` 的语义是「不限」—— 把
        「今天一分钱都没有」原样落成 0 等于**放开**闸门，方向正好相反。夹成 1
        之后闸门保持启用：第一只跑完 ``used_tokens >= 1``，当天不再放行。
        """
        zero = {"pct": 0.5, "yuan": 0.0, "tokens": 0}
        got = scheduler._merge_nav_limit({"token_limit": 0, "call_limit": 0},
                                         zero)
        self.assertEqual(got["token_limit"], 1)
        self.assertIs(got["nav_budget"], zero)


class SchedulerNavBudgetWiringTest(unittest.TestCase):
    """真跑 ``_run_pre_market_impl("real", manual=True)``：折算值真的进闸门。"""

    CODE = "600000"

    # ── 脚手架 ──────────────────────────────────────────────────────
    def _run(self, analysis_cfg, *, total_assets=5582.36,
             yuan=0.1116, tokens=55_800):
        """跑一轮盘前；返回 ``{"summary", "deep", "fast", "reserve", "logs"}``。

        Args:
            analysis_cfg: 写进 ``cfg["analysis"]`` 的配置片段。
            total_assets: ``account_equity`` 的返回值 —— 传 0 可以模拟
                「账户总资产读不到」，此时折算必须整体回退，配置上限原样保留。
            yuan / tokens: 两个换算函数的替身返回值。
        """
        cfg = {
            "sim": {},
            "real": {},
            "screening": {"analyze_parallel": 1, "deep_analyze_limit": 5},
            "analysis": dict(analysis_cfg),
        }

        def fake_signal(code, instrument_type=None):
            # 全部 HOLD：不触发下单、可卖数量、卖出冲突回写与邮件正文分支。
            return Signal(
                stock_code=code,
                action=Action.HOLD,
                confidence=0.6,
                risk_score=0.2,
                reasoning="nav-budget wiring",
            )

        deep = mock.Mock(side_effect=fake_signal, name="analyze_stock")
        fast = mock.Mock(side_effect=fake_signal, name="analyze_stock_fast")
        spend = mock.Mock(return_value={"tokens": 0, "calls": 0, "failed": 0},
                          name="_deep_spend_today")
        budget_fn = mock.Mock(return_value=yuan, name="budget_from_nav")
        tokens_fn = mock.Mock(return_value=tokens, name="tokens_for_yuan")

        with ExitStack() as stack:
            # 限额仍走真实环境变量路径；0 = 不限，正好让「取小」由 nav 决定。
            stack.enter_context(mock.patch.dict(
                os.environ,
                {"QT_DEEP_DAILY_TOKEN_BUDGET": "0",
                 "QT_DEEP_DAILY_CALL_LIMIT": "0",
                 "QT_PRICE_IN_PER_MTOK": "2.0"},
                clear=False))
            stack.enter_context(mock.patch("backend.scheduler.get_config",
                                           return_value=cfg))
            stack.enter_context(mock.patch(
                "backend.config.get_watch_codes", return_value=[self.CODE]))
            stack.enter_context(mock.patch(
                "backend.mysql_db.get_holdings", return_value=[]))
            stack.enter_context(mock.patch(
                "backend.mysql_db.get_account_summary",
                return_value={"available_cash": 5582.36}))
            stack.enter_context(mock.patch(
                "backend.mysql_db.account_equity", return_value=total_assets))
            stack.enter_context(mock.patch(
                "backend.engine.screener.run_screening", return_value=[self.CODE]))
            stack.enter_context(mock.patch(
                "backend.engine.screener.get_latest_screening",
                return_value={"candidates": [{
                    "code": self.CODE,
                    "name": "浦发银行",
                    "instrument_type": "stock",
                    "price": 7.0,
                    "score": 80,
                }]}))
            stack.enter_context(mock.patch(
                "backend.engine.progress.start_task", return_value="task-1"))
            stack.enter_context(mock.patch(
                "backend.engine.progress.update_step"))
            stack.enter_context(mock.patch(
                "backend.engine.progress.update_total"))
            finish_task = stack.enter_context(mock.patch(
                "backend.engine.progress.finish_task"))
            fail_task = stack.enter_context(mock.patch(
                "backend.engine.progress.fail_task"))
            stack.enter_context(mock.patch(
                "backend.engine.analysis_logger.ensure_attached"))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock", deep))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock_fast", fast))
            risk_cls = stack.enter_context(
                mock.patch("backend.engine.risk.RiskEngine"))
            paper_cls = stack.enter_context(
                mock.patch("backend.engine.paper.PaperEngine"))
            stack.enter_context(mock.patch(
                "backend.storage.list_positions", return_value=[]))
            stack.enter_context(mock.patch(
                "backend.storage.save_signal", return_value=1))
            stack.enter_context(mock.patch("backend.ws.broadcast"))
            stack.enter_context(mock.patch(
                "backend.scheduler._resolve_stock_name", return_value=""))
            stack.enter_context(mock.patch(
                "backend.scheduler._send_daily_email"))
            stack.enter_context(mock.patch(
                "backend.scheduler._deep_spend_today", spend))
            stack.enter_context(mock.patch(
                "backend.engine.news_sentiment.prewarm", return_value={}))
            # 预留值/限额来源不动真实 Mongo 查询：直接给 120000（生产默认），
            # 这样 token_limit=55800 时第一只就会因 headroom 降级。
            reserve = stack.enter_context(mock.patch(
                "backend.scheduler._resolve_deep_reserve",
                return_value=120_000))
            stack.enter_context(mock.patch.object(
                deep_budget_mod, "budget_from_nav", budget_fn, create=True))
            stack.enter_context(mock.patch.object(
                deep_budget_mod, "tokens_for_yuan", tokens_fn, create=True))

            risk = risk_cls.return_value
            risk.generate_stop_signals.return_value = []
            risk.generate_stop_signals_real.return_value = []
            risk.check_signal.return_value = (True, "")
            risk.check_signal_real.return_value = (True, "")
            risk.stop_scan = {}
            paper_cls.return_value.t1_unlock.return_value = None

            logs = stack.enter_context(
                self.assertLogs("backend.scheduler", level="INFO"))
            summary = scheduler._run_pre_market_impl("real", manual=True)

        return {
            "summary": summary,
            "deep": deep,
            "fast": fast,
            "spend": spend,
            "reserve": reserve,
            "budget_fn": budget_fn,
            "tokens_fn": tokens_fn,
            "finish": finish_task,
            "fail": fail_task,
            "logs": logs.output,
        }

    # ── 配了 pct：折算值覆盖「不限」，并压到单只预留之下 ────────────
    def test_nav_limit_replaces_unlimited_config(self):
        out = self._run(NAV_CFG)
        merged = out["reserve"].call_args.args[1]

        self.assertEqual(out["reserve"].call_args.args[0],
                         {"deep_budget_pct_of_nav": 0.5})
        self.assertEqual(merged["token_limit"], 55_800)
        self.assertEqual(merged["call_limit"], 0)
        self.assertEqual(merged["nav_budget"],
                         {"pct": 0.5, "yuan": 0.1116, "tokens": 55_800})
        out["budget_fn"].assert_called_once_with(5582.36, 0.5)
        out["tokens_fn"].assert_called_once_with(0.1116)

        # 限额真的进了闸门：55800 < 单只预留 120000，唯一一只被降级。
        self.assertEqual(out["summary"]["deep_budget_skips"], 1)
        out["deep"].assert_not_called()
        out["fast"].assert_called_once_with(self.CODE, instrument_type="stock")

        nav_lines = [line for line in out["logs"] if "按资产折算" in line]
        self.assertEqual(len(nav_lines), 1, out["logs"])
        self.assertIn("5582.36", nav_lines[0])
        self.assertIn("0.50%", nav_lines[0])
        self.assertIn("0.1116", nav_lines[0])
        self.assertIn("55800", nav_lines[0])
        # 合并后的限额也出现在「今日已用/限额」那行，不是只活在 nav 日志里。
        self.assertTrue(any("今日已用" in line and "55800" in line
                            for line in out["logs"]), out["logs"])

    def test_configured_limit_is_kept_when_smaller(self):
        """配置上限比资产折算更紧时，取小的结果就是配置值。"""
        with mock.patch("backend.engine.deep_budget.read_limits",
                        return_value={"token_limit": 30_000, "call_limit": 0}):
            out = self._run(NAV_CFG)
        self.assertEqual(out["reserve"].call_args.args[1]["token_limit"], 30_000)

    # ── 没配 pct：deep_limits 必须与改动前完全一致 ──────────────────
    def test_unconfigured_leaves_limits_untouched(self):
        out = self._run({})
        limits = out["reserve"].call_args.args[1]

        self.assertEqual(limits, {"token_limit": 0, "call_limit": 0})
        self.assertNotIn("nav_budget", limits)
        self.assertFalse(any("按资产折算" in line for line in out["logs"]),
                         out["logs"])
        # 0 = 不限：预算闸门不读账、第一只照常深析。
        out["spend"].assert_not_called()
        out["deep"].assert_called_once_with(self.CODE, instrument_type="stock")
        out["fast"].assert_not_called()
        self.assertEqual(out["summary"]["deep_budget_skips"], 0)
        out["finish"].assert_called_once()
        out["fail"].assert_not_called()

    # ── 配了 pct 但总资产读不到：回退到配置限额（同样是零变化） ──────
    def test_unreadable_assets_falls_back_to_configured_limit(self):
        out = self._run(NAV_CFG, total_assets=0.0)
        limits = out["reserve"].call_args.args[1]

        self.assertEqual(limits, {"token_limit": 0, "call_limit": 0})
        self.assertNotIn("nav_budget", limits)
        self.assertFalse(any("按资产折算" in line for line in out["logs"]),
                         out["logs"])
        out["deep"].assert_called_once_with(self.CODE, instrument_type="stock")

    # ── 折算为 0：闸门夹到 1 + WARNING 必须喊 ──────────────────────
    def test_zero_nav_tokens_warns(self):
        """资产折算为 0 元时：闸门拿到 1（不是 0），并打出「额度为 0」WARNING。

        落 0 会被下游当成「不限」，所以 ``_merge_nav_limit`` 夹到 1；这里同时
        钉住「WARNING 真的打了」，让运维看得见「今天其实一分钱额度都没有」。
        """
        out = self._run(NAV_CFG, yuan=0.0, tokens=0)

        limits = out["reserve"].call_args.args[1]
        self.assertEqual(limits["token_limit"], 1)
        self.assertEqual(limits["nav_budget"]["tokens"], 0)
        warnings = [line for line in out["logs"]
                    if "按资产折算的日额度为 0" in line]
        self.assertEqual(len(warnings), 1, out["logs"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
