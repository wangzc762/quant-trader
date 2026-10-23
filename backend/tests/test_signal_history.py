"""分析要看得见自己上次说过什么。

实测 112 对相邻分析信号里有 13 次买卖直接反转（11.6%），6 次在 3 小时内 ——
最短 16 分钟从「买入 置信0.7」翻成「卖出 置信0.85」。日线和因子盘中几乎
不变，那不是行情变了，是每次独立作答的方差。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest
from datetime import datetime, timedelta

from backend.engine import signal_history as sh


def _row(action, hours_ago=1, conf=0.7, reasoning="技术面转弱"):
    ts = (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return {"stock_code": "512690", "action": action, "confidence": conf,
            "reasoning": reasoning, "created_at": ts}


class FilterTest(unittest.TestCase):
    """历史里只能有模型自己的结论。"""

    def test_mechanical_excluded(self):
        """止盈止损是机械规则，混进去会让模型以为自己上次说过卖出。"""
        self.assertFalse(sh._is_analysis("止盈触发：成本 ¥1.51，现价 ¥1.92"))
        self.assertFalse(sh._is_analysis("止损触发：跌破 ATR 线"))

    def test_broken_runs_excluded(self):
        """「分析异常」是报错时落的占位记录，不是结论。"""
        self.assertFalse(sh._is_analysis("分析异常: No module named 'tradingagents'"))

    def test_real_analysis_kept(self):
        self.assertTrue(sh._is_analysis("[快速分析] 技术评分 0.72，因子多数看多"))


class RecentTest(unittest.TestCase):

    def _with(self, rows):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda limit=100, stock_code=None, mode=None: rows
        try:
            return sh.recent("512690")
        finally:
            storage.list_signals = real

    def test_filters_and_orders(self):
        got = self._with([_row("买入", 1), _row("卖出", 5, reasoning="止盈触发：x"),
                          _row("持有", 30)])
        self.assertEqual([g["结论"] for g in got], ["买入", "持有"],
                         "机械信号该被剔除，其余保持原顺序")

    def test_too_old_dropped(self):
        got = self._with([_row("买入", hours_ago=24 * (sh.MAX_AGE_DAYS + 5))])
        self.assertEqual(got, [], "半个月前的结论没有参考价值")

    def test_limit(self):
        got = self._with([_row("持有", i + 1) for i in range(20)])
        self.assertLessEqual(len(got), sh.LOOKBACK)


class ReversalNoteTest(unittest.TestCase):
    """反转只标注不拦截 —— 真反转必须允许，但要让人看见。"""

    def _note(self, prev_action, now_action, hours=16):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda limit=100, stock_code=None, mode=None: [
            _row(prev_action, hours_ago=hours)]
        try:
            return sh.reversal_note("512690", now_action)
        finally:
            storage.list_signals = real

    def test_buy_after_sell_flagged(self):
        n = self._note("卖出", "买入")
        self.assertIn("反转", n)
        self.assertIn("卖出", n)
        self.assertIn("16 小时前", n)

    def test_sell_after_buy_flagged(self):
        self.assertIn("反转", self._note("买入", "卖出"))

    def test_hold_is_not_reversal(self):
        """持有→买入不是反转，标出来只会变成噪音。"""
        self.assertEqual(self._note("持有", "买入"), "")
        self.assertEqual(self._note("买入", "持有"), "")

    def test_same_action_not_flagged(self):
        self.assertEqual(self._note("买入", "买入"), "")

    def test_no_history_no_note(self):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda **kw: []
        try:
            self.assertEqual(sh.reversal_note("512690", "买入"), "")
        finally:
            storage.list_signals = real


class DivergenceTest(unittest.TestCase):
    """结论与八因子背离时必须可见。

    实测 2026-08-06：三只标的评分 0.483/0.557/0.585 全被深度分析判「买入」，
    理由写「均线多头排列」而实际空头排列、「MACD正值」而实际信号分歧、
    「RSI接近超卖」而实际在健康区间 —— 深度分析走 TradingAgents-CN，
    它自己取数，我们的因子对它不可见。
    """

    def test_the_three_real_cases_are_all_flagged(self):
        """2026-08-06 实际发生的三例，一个都不能漏。"""
        for score in (0.483, 0.557, 0.585):
            n = sh.divergence_note("买入", score)
            self.assertIn("未达买入线", n, f"评分 {score} 的买入该被标出来")
            self.assertIn(f"{score:.3f}", n)

    def test_sell_above_line_flagged(self):
        self.assertIn("高于卖出线", sh.divergence_note("卖出", 0.72))

    def test_consistent_not_flagged(self):
        self.assertEqual(sh.divergence_note("买入", 0.72), "")
        self.assertEqual(sh.divergence_note("卖出", 0.30), "")

    def test_thresholds_match_the_written_rule(self):
        """判据必须和 analyze_stock_fast 的 prompt 里那条规则一致，
        否则就是又编了一套阈值。"""
        self.assertEqual(sh.BUY_MIN, 0.6)
        self.assertEqual(sh.SELL_MAX, 0.4)

    def test_hold_never_flagged(self):
        """持有本来就该在中性区，标它只是噪音。"""
        self.assertEqual(sh.divergence_note("持有", 0.483), "")

    def test_missing_score_is_silent(self):
        """取不到因子时别硬标 —— 数据缺失不是背离。"""
        self.assertEqual(sh.divergence_note("买入", None), "")
        self.assertEqual(sh.divergence_note("买入", "n/a"), "")


class EnforceFloorTest(unittest.TestCase):
    """因子不支持就把买入降级为持有。

    软办法试过了：把因子和历史摆到模型面前、要求冲突时说明理由。实测
    （2026-08-06 159352 评分 0.483）它确实照做，但说的是「之前的空头信号
    已被扭转」而均线仍是空头排列，还编了一条系统里根本没有的「北向资金流入」。
    更多上下文换来的是更像样的说辞，不是更好的判断。
    """

    def test_low_score_buy_downgraded(self):
        act, note = sh.enforce_floor("买入", 0.483)
        self.assertEqual(act, "持有")
        self.assertIn("自动降级", note)
        self.assertIn("0.483", note)

    def test_the_three_real_cases(self):
        for s in (0.483, 0.557, 0.585):
            self.assertEqual(sh.enforce_floor("买入", s)[0], "持有",
                             f"评分 {s} 的买入该被降级")

    def test_high_score_buy_kept(self):
        act, note = sh.enforce_floor("买入", 0.72)
        self.assertEqual(act, "买入")
        self.assertEqual(note, "")

    def test_sell_never_downgraded(self):
        """卖出不降级 —— 拦住卖出会把人锁在下跌里。买错了少赚，卖不掉是真亏。"""
        for s in (0.9, 0.72, 0.5, 0.1, None):
            self.assertEqual(sh.enforce_floor("卖出", s)[0], "卖出",
                             f"评分 {s} 时卖出被拦了")

    def test_hold_untouched(self):
        self.assertEqual(sh.enforce_floor("持有", 0.1)[0], "持有")

    def test_missing_score_keeps_action(self):
        """取不到因子时不降级 —— 数据缺失不该变成交易禁令。"""
        self.assertEqual(sh.enforce_floor("买入", None)[0], "买入")
        self.assertEqual(sh.enforce_floor("买入", "n/a")[0], "买入")

    def test_exactly_at_line_kept(self):
        self.assertEqual(sh.enforce_floor("买入", sh.BUY_MIN)[0], "买入")


class EnforceCeilingTest(unittest.TestCase):
    """评分越线、模型却判「持有」时，机械升级为「买入」—— enforce_floor 的对称。

    踩过：2026-08-12 510880 评分 0.607（越过买入线）、理由写「技术信号偏多」，
    结论仍是持有；512690 同样越线仍持有。连续 4 个交易日 5 只标的全部持有，
    软约束（prompt 规则）对模型无效。
    """

    def _up(self, action, score, news_score=0.55, headlines=None):
        return sh.enforce_ceiling(action, score,
                                  news_score=news_score, headlines=headlines)

    def test_over_line_hold_upgraded(self):
        act, note = self._up("持有", 0.607)
        self.assertEqual(act, "买入")
        self.assertIn("自动升级", note)
        self.assertIn("0.607", note)

    def test_exactly_at_line_upgraded(self):
        self.assertEqual(self._up("持有", sh.BUY_MIN)[0], "买入")

    def test_below_line_never_upgraded(self):
        for s in (0.599, 0.57, 0.483, 0.3):
            self.assertEqual(self._up("持有", s)[0], "持有",
                             f"评分 {s} 不该被升级")

    def test_buy_untouched(self):
        act, note = self._up("买入", 0.72)
        self.assertEqual(act, "买入")
        self.assertEqual(note, "")

    def test_sell_never_upgraded(self):
        """卖出绝不升级 —— 拦住卖出会把人锁在下跌里。"""
        for s in (0.9, 0.72, 0.1, None):
            self.assertEqual(self._up("卖出", s)[0], "卖出",
                             f"评分 {s} 时卖出被动了")

    def test_bearish_news_blocks_upgrade(self):
        """新闻面有实质利空时不机械升级 —— 升级不是无条件硬推。"""
        self.assertEqual(self._up("持有", 0.72, news_score=0.3)[0], "持有",
                         "新闻情绪分过低不该升级")

    def test_hard_negative_headline_blocks_upgrade(self):
        for t in ("公司被证监会立案调查", "年报造假被罚", "重大违约公告"):
            act, _ = self._up("持有", 0.72,
                              headlines=[{"title": t}])
            self.assertEqual(act, "持有", f"标题含硬利空（{t}）不该升级")

    def test_neutral_headline_allows_upgrade(self):
        act, _ = self._up("持有", 0.72,
                          headlines=[{"title": "机构：行业景气度回升"}])
        self.assertEqual(act, "买入")

    def test_missing_news_skips_news_check(self):
        """新闻取不到时不因此拦住升级 —— 数据缺失不该变成永远持有。"""
        act, _ = self._up("持有", 0.72, news_score=None, headlines=[])
        self.assertEqual(act, "买入")

    def test_missing_score_keeps_hold(self):
        self.assertEqual(self._up("持有", None)[0], "持有")


class UpgradeConfidenceTest(unittest.TestCase):
    """升级为买入时置信度要抬过风控门槛，否则升级会被 min_confidence 拦截。"""

    def test_low_confidence_bumped_above_gate(self):
        self.assertGreaterEqual(sh.upgrade_confidence(0.60, 0.65), 0.65)
        self.assertLessEqual(sh.upgrade_confidence(0.60, 0.65), 1.0)

    def test_high_confidence_kept(self):
        """模型自己给的把握足够时不动它。"""
        self.assertEqual(sh.upgrade_confidence(0.80, 0.65), 0.80)

    def test_gate_plus_buffer(self):
        self.assertAlmostEqual(sh.upgrade_confidence(0.5, 0.65), 0.70)

    def test_missing_values_use_defaults(self):
        self.assertGreaterEqual(sh.upgrade_confidence(None, 0.65), 0.65)
        self.assertGreaterEqual(sh.upgrade_confidence(0.5, None), 0.65)

    def test_clamped_at_one(self):
        self.assertLessEqual(sh.upgrade_confidence(0.99, 0.99), 1.0)


class BuyConfidenceGuardTest(unittest.TestCase):
    """评分过线的买入置信度保底。

    实测：复盘校准让模型诚实压低置信度（512890 评分 0.637 判买入只给
    0.55），随后被 min_confidence 拦截 —— 校准的诚实反而把规则支持的
    买入废掉。评分过线的买入机械抬到门槛之上。
    """

    def test_over_line_buy_bumped(self):
        conf, note = sh.buy_confidence_guard("买入", 0.637, 0.55, 0.65)
        self.assertGreaterEqual(conf, 0.65)
        self.assertIn("已过买入线", note)

    def test_under_line_buy_untouched(self):
        """评分没过的买入不动 —— 那本来就该被拦。"""
        conf, note = sh.buy_confidence_guard("买入", 0.55, 0.55, 0.65)
        self.assertEqual(conf, 0.55)
        self.assertEqual(note, "")

    def test_high_conf_untouched(self):
        conf, note = sh.buy_confidence_guard("买入", 0.7, 0.8, 0.65)
        self.assertEqual(conf, 0.8)
        self.assertEqual(note, "")

    def test_sell_and_hold_untouched(self):
        self.assertEqual(sh.buy_confidence_guard("卖出", 0.7, 0.9, 0.65)[0], 0.9)
        self.assertEqual(sh.buy_confidence_guard("持有", 0.7, 0.5, 0.65)[0], 0.5)

    def test_missing_score_untouched(self):
        self.assertEqual(sh.buy_confidence_guard("买入", None, 0.55, 0.65)[0], 0.55)


class EnumToleranceTest(unittest.TestCase):
    """踩过的坑：str(Action.HOLD) 是 'Action.HOLD'，与「持有」永不相等。

    enforce_ceiling 在生产环境因此沉默过 —— 所有接受动作参数的函数
    必须同时容忍字符串和 Action 枚举。
    """

    def test_action_str_normalizes_enum(self):
        from backend.models import Action
        self.assertEqual(sh._action_str(Action.HOLD), "持有")
        self.assertEqual(sh._action_str(Action.BUY), "买入")
        self.assertEqual(sh._action_str("持有"), "持有")

    def test_ceiling_accepts_enum(self):
        from backend.models import Action
        act, note = sh.enforce_ceiling(Action.HOLD, 0.72)
        self.assertEqual(act, "买入")
        self.assertIn("自动升级", note)

    def test_floor_accepts_enum(self):
        from backend.models import Action
        self.assertEqual(sh.enforce_floor(Action.BUY, 0.5)[0], "持有")

    def test_buy_guard_accepts_enum(self):
        from backend.models import Action
        conf, note = sh.buy_confidence_guard(Action.BUY, 0.7, 0.55, 0.65)
        self.assertGreaterEqual(conf, 0.65)
        self.assertIn("已过买入线", note)


class PromptRuleTest(unittest.TestCase):

    def test_rule_demands_explanation(self):
        """规则必须要求说清「什么变了」，否则等于没约束。"""
        self.assertIn("什么变了", sh.PROMPT_RULE)
        self.assertIn("沿用上次结论", sh.PROMPT_RULE)

    def test_rule_only_covers_direct_reversal(self):
        """规则只能管「买入↔卖出」，不能管「持有↔买入」。

        踩过：第一版写成「与最近一次不一致时都要解释」，结果把防反复做成了
        锁死 —— 持有→买入是评分渐变越线，本来就没有戏剧性的「什么变了」，
        模型永远说不出来就永远持有。实测 510880 评分升到 0.607（越过买入线）、
        理由里写着「技术信号偏多」，结论仍是持有，依据是「历史结论显示近期
        以持有为主」。连续 4 个交易日 5 只标的全部持有。
        """
        self.assertIn("持有", sh.PROMPT_RULE)
        self.assertIn("不算反转", sh.PROMPT_RULE)
        self.assertIn("不需要额外理由", sh.PROMPT_RULE)

    def test_rule_matches_reversal_note_scope(self):
        """prompt 的口径必须和 reversal_note 的代码口径一致 ——
        代码里早就只管买卖互转了，文字却写成了「任何变化」。"""
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda **kw: [_row("持有", 20)]
        try:
            self.assertEqual(sh.reversal_note("512690", "买入"), "",
                             "持有→买入在代码里就不是反转，prompt 也不该当成反转")
        finally:
            storage.list_signals = real


class CeilingNoteHonestyTest(unittest.TestCase):
    """升级理由不能把「没取到新闻」写成「无重大利空」。

    2026-10-23 审计：`enforce_ceiling` 在 news_score=None 时跳过新闻检查（合理，
    否则 ETF 几乎没有新闻、升级路径等于废掉），但理由里照样写「新闻面无重大
    利空」—— 一句没验证过的断言被写进信号理由，还进了邮件。
    """

    def test_missing_news_note_admits_no_confirmation(self):
        act, note = sh.enforce_ceiling("持有", 0.72, news_score=None)
        self.assertEqual(act, "买入")
        self.assertNotIn("无重大利空", note)
        self.assertIn("没有新闻确认", note)

    def test_known_news_note_quotes_the_score(self):
        act, note = sh.enforce_ceiling("持有", 0.72, news_score=0.62)
        self.assertEqual(act, "买入")
        self.assertIn("0.62", note)
        self.assertIn("无重大利空", note)

    def test_unparseable_news_is_treated_as_missing(self):
        act, note = sh.enforce_ceiling("持有", 0.72, news_score="n/a")
        self.assertEqual(act, "买入")
        self.assertIn("没有新闻确认", note)


if __name__ == "__main__":
    unittest.main(verbosity=2)
