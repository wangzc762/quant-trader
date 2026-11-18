"""regime_gap：把「防御」换算成「离恢复买入还差多少」。

`market_regime` 只给 allow_buy 这个二值结论；日报/体检要回答的是「还差几个
点」。这批用例盯三件事：

1. 口径与 `_judge()` 同构 —— 均线要「双破」才算拦（只破一根不拦），回撤严格
   `< 10`（等于 10.00 不算过），宽度 `< 20%` 才拦；
2. 今天的真实数字能算出唯一一行结论（见 `test_today_line` 的逐位推导）；
3. 坏输入只降级、不抛异常 —— 这是解释器，不是第二道闸门。

不连 Mongo / 不联网：只调纯函数 `resume_conditions()` 与 `gap_numbers()`。
"""
import re
import unittest

from backend.engine.regime_gap import gap_numbers, resume_conditions


def _today(**over) -> dict:
    """今天（2026-11-18）实测的那份 regime dict，键与 get_regime() 一致。

    close=3976.46 / ma20=4051.00 / ma60=4327.93 / drawdown_pct=15.86 /
    breadth=None：沪深300 同时跌破 MA20 与 MA60，距 60 日高点回撤 15.86%，
    宽度没有快照。
    """
    r = {"regime": "防御", "allow_buy": False, "position_scale": 0.5,
         "allow_buy_broad": True, "reason": "沪深300 同时跌破 MA20 与 MA60",
         "source": "库存", "date": "2026-11-18",
         "close": 3976.46, "ma20": 4051.00, "ma60": 4327.93,
         "drawdown_pct": 15.86, "degraded": False, "breadth": None}
    r.update(over)
    return r


def _fits(**over) -> dict:
    """三条都满足的「防御档」：用来只打破其中一项，让 line 只反映一个缺口。

    close=4020 > MA20=4000 > MA60=3900、回撤 5%、宽度 45% —— 判定上这不该是
    防御档，但 `blocked` 只看 `regime`/`allow_buy`，正是用来隔离单项的夹具。
    """
    r = {"regime": "防御", "allow_buy": False, "close": 4020.0,
         "ma20": 4000.0, "ma60": 3900.0, "drawdown_pct": 5.0,
         "breadth": 0.45}
    r.update(over)
    return r


def _cond(result: dict, key: str) -> dict:
    """按 key 取一条条件；没有就断言失败（而不是 KeyError 带偏 traceback）。"""
    for c in result["conditions"]:
        if c["key"] == key:
            return c
    raise AssertionError(f"conditions 里没有 {key}：{result['conditions']}")


class RegimeGapTodayTest(unittest.TestCase):
    """今天这组真实数字：line 与三条 detail 都必须逐字对得上。"""

    def test_today_line(self):
        """离买入还差：均线 +1.87%、回撤 +6.96%。

        逐位算（都保留 6 位小数，便于日后对账）：
          均线  min(MA20, MA60) = 4051.00（MA20 更近）
                4051.00 - 3976.46 = 74.54；74.54 / 3976.46 * 100 = 1.874532% → +1.87
          回撤  dd = 0.1586 → high60 = 3976.46 / 0.8414 = 4726.004279
                close_needed = 0.9 * 4726.004279 = 4253.403851
                (4253.403851 - 3976.46) / 3976.46 * 100 = 6.964583% → +6.96
          宽度  breadth=None → 不阻断，不进 line

        关于「+6.97」：那是用**未舍入**的真实 60 日高点（≈4726.2）算出来的。
        `_judge()` 把 drawdown_pct 舍到两位，用 15.86 反推的高点只有
        4726.0043，缺口就落到 6.9646。两位小数的 dd 每差 0.01pp 缺口差约
        0.013pp（15.85→+6.95，15.86→+6.96，15.87→+6.98），**+6.97 在
        任何两位小数的 dd 上都取不到** —— 所以这里写死实际输出 +6.96。要把
        +6.97 变成可算的，只能让上游把未舍入的 high60 一起带出来。
        """
        got = resume_conditions(_today())
        self.assertIs(got["blocked"], True)
        self.assertEqual(got["line"], "离买入还差：均线 +1.87%、回撤 +6.96%")
        self.assertEqual([c["key"] for c in got["conditions"]],
                         ["ma", "drawdown", "breadth"])
        self.assertEqual([c["ok"] for c in got["conditions"]],
                         [False, False, True])

    def test_today_ma_detail(self):
        """均线未满足：给出目标价与还差几个点。"""
        got = resume_conditions(_today())
        ma = _cond(got, "ma")
        self.assertIs(ma["ok"], False)
        self.assertEqual(ma["label"], "均线")
        self.assertEqual(ma["detail"], "收盘 3976.46，需站上 4051.00（+1.87%）")

    def test_today_drawdown_detail(self):
        """回撤未满足：两条等价路径都要给（收盘涨上去 / 高点跌下来）。"""
        got = resume_conditions(_today())
        dd = _cond(got, "drawdown")
        self.assertIs(dd["ok"], False)
        self.assertEqual(dd["label"], "回撤")
        self.assertEqual(
            dd["detail"],
            "回撤 15.86%，需低于 10%：收盘 ≥4253.40（+6.96%）"
            "或 60 日高点回落到 ≤4418.29")
        # 4418.29 = 3976.46 / 0.9：高点回落到这里，回撤恰好 10%。
        self.assertAlmostEqual(3976.46 / 0.9, 4418.2889, places=3)

    def test_today_breadth_unknown_does_not_block(self):
        """breadth=None：ok，且不进 line。"""
        got = resume_conditions(_today())
        b = _cond(got, "breadth")
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "市场宽度未知（不阻断）")
        self.assertNotIn("宽度", got["line"])


class RegimeGapBlockedTest(unittest.TestCase):
    """blocked 只看 regime/allow_buy 两个字段；conditions 永远三条。"""

    def test_all_conditions_ok_not_blocked(self):
        got = resume_conditions({
            "regime": "进攻", "allow_buy": True, "close": 4200.0,
            "ma20": 4100.0, "ma60": 4000.0, "drawdown_pct": 5.0,
            "breadth": 0.4})
        self.assertIs(got["blocked"], False)
        self.assertEqual(got["line"], "")
        self.assertEqual([c["ok"] for c in got["conditions"]], [True, True, True])
        self.assertEqual(_cond(got, "ma")["detail"], "已站上 MA20 与 MA60")
        self.assertEqual(_cond(got, "drawdown")["detail"], "回撤 5.00%（<10%）")
        self.assertEqual(_cond(got, "breadth")["detail"], "宽度 40%（≥20%）")

    def test_neutral_keeps_three_conditions(self):
        """中性档 blocked=False，但调用方仍要能展示三条条件。"""
        got = resume_conditions({
            "regime": "中性", "allow_buy": True, "close": 4100.0,
            "ma20": 4050.0, "ma60": 4200.0, "drawdown_pct": 8.0,
            "breadth": None})
        self.assertIs(got["blocked"], False)
        self.assertEqual(got["line"], "")
        self.assertEqual(len(got["conditions"]), 3)
        # 只破 MA60（收盘 > MA20，收盘 < MA60）：均线闸不拦。
        self.assertIs(_cond(got, "ma")["ok"], True)
        self.assertEqual(_cond(got, "ma")["detail"], "已站上 MA20 4050.00")

    def test_line_empty_when_not_blocked(self):
        """未满足项存在，但 blocked=False → line 必须为空（不吓唬调用方）。"""
        got = resume_conditions({
            "regime": "进攻", "allow_buy": True, "close": 3000.0,
            "ma20": 4051.0, "ma60": 4327.93, "drawdown_pct": 25.0,
            "breadth": 0.05})
        self.assertIs(got["blocked"], False)
        self.assertEqual([c["ok"] for c in got["conditions"]],
                         [False, False, False])
        self.assertEqual(got["line"], "")

    def test_blocked_with_all_ok_keeps_line_empty(self):
        """防御档但三条都满足（宽度刚恢复等）：没有缺口就不编一句话。"""
        got = resume_conditions({
            "regime": "防御", "allow_buy": False, "close": 4200.0,
            "ma20": 4100.0, "ma60": 4000.0, "drawdown_pct": 5.0,
            "breadth": 0.45})
        self.assertIs(got["blocked"], True)
        self.assertEqual(got["line"], "")
        self.assertEqual([c["ok"] for c in got["conditions"]], [True, True, True])

    def test_allow_buy_false_alone_blocks(self):
        """allow_buy is False 本身就够拦（不必等 regime 写成「防御」）。"""
        got = resume_conditions(_today(regime="中性", allow_buy=False))
        self.assertIs(got["blocked"], True)
        self.assertTrue(got["line"].startswith("离买入还差："))

    def test_unknown_regime_not_blocked(self):
        """「未知」档（指数数据不足）放行，与 market_regime 的 allow_buy=True 一致。"""
        got = resume_conditions(_today(regime="未知", allow_buy=True))
        self.assertIs(got["blocked"], False)
        self.assertEqual(got["line"], "")

    def test_missing_block_fields_not_blocked(self):
        """两个字段都缺：不猜成「禁止」，conditions 照样三条。"""
        got = resume_conditions({"close": 3976.46, "ma20": 4051.0,
                                 "ma60": 4327.93, "drawdown_pct": 15.86})
        self.assertIs(got["blocked"], False)
        self.assertEqual(got["line"], "")
        self.assertEqual(len(got["conditions"]), 3)

    def test_line_order_is_ma_then_drawdown_then_breadth(self):
        """三项全破时顺序固定：均线 → 回撤 → 宽度。

        逐位算：均线 (4051.00-3000)/3000*100 = 35.0333 → +35.03；
        回撤 dd=0.25 → high60 = 3000/0.75 = 4000，close_needed = 3600，
        (3600-3000)/3000*100 = 20.0000 → +20.00；宽度 0.10 → 10%，差 10pp。
        """
        got = resume_conditions({
            "regime": "防御", "allow_buy": False, "close": 3000.0,
            "ma20": 4051.0, "ma60": 4327.93, "drawdown_pct": 25.0,
            "breadth": 0.10})
        line = got["line"]
        self.assertEqual(line, "离买入还差：均线 +35.03%、回撤 +20.00%、宽度 10pp")
        self.assertLess(line.index("均线"), line.index("回撤"))
        self.assertLess(line.index("回撤"), line.index("宽度"))


class RegimeGapMaTest(unittest.TestCase):
    """均线闸：只有「双破」才拦，与 _judge() 的第一/第二条分支同构。"""

    def test_only_ma60_broken_is_ok(self):
        got = resume_conditions(_today(close=4100.0, drawdown_pct=12.0,
                                       breadth=0.45))
        ma = _cond(got, "ma")
        self.assertIs(ma["ok"], True)
        self.assertEqual(ma["detail"], "已站上 MA20 4051.00")
        # 只剩回撤一项欠着。
        self.assertEqual(got["line"], "离买入还差：回撤 +2.27%")
    def test_both_broken_uses_nearer_ma(self):
        """目标价取 min(MA20, MA60)：站上更近的那根就够。"""
        far = resume_conditions(_today(ma20=4327.93, ma60=4051.00))
        near = resume_conditions(_today())
        self.assertEqual(_cond(near, "ma")["detail"],
                         "收盘 3976.46，需站上 4051.00（+1.87%）")
        # 两根互换后目标仍是 4051.00 —— 与「哪根是 MA20」无关。
        self.assertEqual(_cond(far, "ma")["detail"],
                         "收盘 3976.46，需站上 4051.00（+1.87%）")

    def test_standing_on_ma60_only_is_not_reported_as_ma20(self):
        """只站上 MA60（MA20 还在头上）：ok，但文案不许写「已站上 MA20」。"""
        got = resume_conditions({
            "regime": "防御", "allow_buy": False, "close": 4000.0,
            "ma20": 4200.0, "ma60": 3900.0, "drawdown_pct": 5.0,
            "breadth": 0.45})
        ma = _cond(got, "ma")
        self.assertIs(ma["ok"], True)
        self.assertEqual(ma["detail"], "已站上 MA60 3900.00，仍在 MA20 4200.00 下方")
        self.assertNotIn("已站上 MA20", ma["detail"])


class RegimeGapDrawdownTest(unittest.TestCase):
    """回撤闸：严格 < 10%，反推高点不能除零、不能出 inf。"""

    def test_exactly_ten_percent_is_not_ok(self):
        """10.00% 不算过 —— 判定里是 `drawdown >= 0.10` 即防御。"""
        got = resume_conditions({
            "regime": "防御", "allow_buy": False, "close": 4000.0,
            "ma20": 3950.0, "ma60": 3900.0, "drawdown_pct": 10.0,
            "breadth": 0.45})
        dd = _cond(got, "drawdown")
        self.assertIs(dd["ok"], False)
        self.assertEqual(
            dd["detail"],
            "回撤 10.00%，已到上限：需 60 日高点回落到 ≤4444.44（收盘再涨不再改善）")
        # 边界上要等的是「高点回落」，不是收盘再涨：不能把 +0.00% 写进日报，
        # 那会被读成「已经满足了」。
        self.assertEqual(got["line"], "离买入还差：回撤 已到上限")

    def test_just_below_ten_percent_is_ok(self):
        got = resume_conditions(_today(drawdown_pct=9.99))
        dd = _cond(got, "drawdown")
        self.assertIs(dd["ok"], True)
        self.assertEqual(dd["detail"], "回撤 9.99%（<10%）")

    def test_anomaly_does_not_emit_inf(self):
        """dd >= 100% 反推高点会除零/得 inf：判异常、给短标签，绝不吐 inf%。"""
        got = resume_conditions(_fits(drawdown_pct=150.0))
        dd = _cond(got, "drawdown")
        self.assertIs(dd["ok"], False)
        self.assertEqual(dd["detail"], "回撤数据异常")
        self.assertEqual(got["line"], "离买入还差：回撤 数据异常")
        for text in (dd["detail"], got["line"]):
            self.assertNotIn("inf", text.lower())
            self.assertNotIn("nan", text.lower())

    def test_dd_exactly_one_hundred_no_zero_division(self):
        """dd == 100% 是 ZeroDivisionError 的临界点，不能冒出去。"""
        got = resume_conditions(_fits(drawdown_pct=100.0))
        self.assertIs(_cond(got, "drawdown")["ok"], False)
        self.assertEqual(_cond(got, "drawdown")["detail"], "回撤数据异常")

    def test_negative_drawdown_not_blocking(self):
        """收盘高于 60 日高点（数据不自洽）按不阻断处理，不据此关闸。"""
        got = resume_conditions(_fits(drawdown_pct=-1.5))
        dd = _cond(got, "drawdown")
        self.assertIs(dd["ok"], True)
        self.assertIn("异常", dd["detail"])
        self.assertEqual(got["line"], "")


class RegimeGapBreadthTest(unittest.TestCase):
    """宽度闸：小数口径（0.45）与百分数口径（45）都要认。"""

    def _breadth(self, b):
        # 用「三条都满足」的夹具，line 里出现的缺口只可能来自宽度。
        got = resume_conditions(_fits(breadth=b))
        return _cond(got, "breadth"), got

    def test_decimal_low(self):
        b, got = self._breadth(0.12)
        self.assertIs(b["ok"], False)
        self.assertEqual(b["detail"], "宽度 12%，需 ≥20%")
        self.assertEqual(got["line"], "离买入还差：宽度 8pp")

    def test_decimal_ok(self):
        b, got = self._breadth(0.45)
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "宽度 45%（≥20%）")
        self.assertNotIn("宽度", got["line"])

    def test_percent_scale_ok(self):
        """25 是百分数口径（25%），不是小数口径的 2500%。"""
        b, _ = self._breadth(25.0)
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "宽度 25%（≥20%）")

    def test_percent_scale_one_point_two_is_one_percent(self):
        """1.2 > 1.0 → 按百分数口径 = 1.2%，远低于 20% → 不满足。

        这一条容易踩：只有当上游给的是 0~1 的小数时才乘 100。把 1.2 当成
        「120%」会把它读成满足，从而在宽度极差的日子里报「只差均线」。
        """
        b, got = self._breadth(1.2)
        self.assertIs(b["ok"], False)
        self.assertEqual(b["detail"], "宽度 1%，需 ≥20%")
        self.assertEqual(got["line"], "离买入还差：宽度 19pp")

    def test_boundary_twenty_is_ok(self):
        """判定里是 `breadth < 0.20` 才降档，20% 整不算差。"""
        b, _ = self._breadth(0.20)
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "宽度 20%（≥20%）")

    def test_none_is_ok(self):
        """None = 没有宽度快照：ok、不进 line，文案与「数据缺失」区分开。"""
        b, got = self._breadth(None)
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "市场宽度未知（不阻断）")
        self.assertEqual(got["line"], "")
        self.assertNotIn("宽度", got["line"])

    def test_non_numeric_is_missing_not_unknown(self):
        """有值但不是数：写「数据缺失」，别写成「市场没数据」。"""
        b, _ = self._breadth("abc")
        self.assertIs(b["ok"], True)
        self.assertEqual(b["detail"], "数据缺失（不阻断）")


class RegimeGapRobustnessTest(unittest.TestCase):
    """坏输入只降级、不抛异常；对外形状固定。"""

    def test_missing_numbers_do_not_raise(self):
        got = resume_conditions({"regime": "防御", "allow_buy": False})
        self.assertIs(got["blocked"], True)
        self.assertEqual([c["ok"] for c in got["conditions"]], [True, True, True])
        self.assertEqual([c["detail"] for c in got["conditions"]],
                         ["数据缺失（不阻断）", "数据缺失（不阻断）",
                          "市场宽度未知（不阻断）"])
        self.assertEqual(got["line"], "")

    def test_nan_inf_and_strings_do_not_raise(self):
        got = resume_conditions({
            "regime": "防御", "allow_buy": False,
            "close": float("nan"), "ma20": float("inf"),
            "ma60": "4327.93", "drawdown_pct": None, "breadth": "?"})
        self.assertEqual([c["ok"] for c in got["conditions"]], [True, True, True])
        for c in got["conditions"]:
            self.assertNotIn("nan", c["detail"].lower())
            self.assertNotIn("inf", c["detail"].lower())

    def test_zero_or_negative_close_no_zero_division(self):
        """close=0 会让 gap 公式除零，必须先按「缺失」拦掉。"""
        for close in (0, -1.0):
            got = resume_conditions(_today(close=close))
            self.assertIs(_cond(got, "ma")["ok"], True)
            self.assertEqual(_cond(got, "ma")["detail"], "数据缺失（不阻断）")
            self.assertIs(_cond(got, "drawdown")["ok"], True)

    def test_non_dict_input_does_not_raise(self):
        for bad in (None, "防御", [], 42):
            got = resume_conditions(bad)
            self.assertIs(got["blocked"], False)
            self.assertEqual(got["line"], "")
            self.assertEqual(len(got["conditions"]), 3)

    def test_bool_is_not_a_number(self):
        """bool 是 int 的子类；True 出现在 close/breadth 里只能是上游写错。"""
        got = resume_conditions(_today(close=True, breadth=True))
        self.assertEqual(_cond(got, "ma")["detail"], "数据缺失（不阻断）")
        self.assertEqual(_cond(got, "breadth")["detail"], "数据缺失（不阻断）")

    def test_condition_shape_is_fixed(self):
        """每条条件恰好四个键，顶层恰好三个键 —— 调用方按固定形状取值。"""
        got = resume_conditions(_today())
        self.assertEqual(set(got), {"blocked", "conditions", "line"})
        self.assertEqual([c["key"] for c in got["conditions"]],
                         ["ma", "drawdown", "breadth"])
        self.assertEqual([c["label"] for c in got["conditions"]],
                         ["均线", "回撤", "市场宽度"])
        for c in got["conditions"]:
            self.assertEqual(set(c), {"key", "label", "ok", "detail"})
            self.assertIsInstance(c["ok"], bool)
            self.assertIsInstance(c["detail"], str)

    def test_details_never_contain_nan_inf_or_unrounded_numbers(self):
        """detail 里的数字一律两位小数，且不出现 nan/inf 字样。"""
        got = resume_conditions(_today())
        for c in got["conditions"]:
            self.assertNotIn("nan", c["detail"].lower())
            self.assertNotIn("inf", c["detail"].lower())
            for num in re.findall(r"[-+]?\d+\.\d+", c["detail"]):
                self.assertRegex(num, r"^[-+]?\d+\.\d{2}$",
                                 f"{c['key']} 的 {num} 不是两位小数")

    def test_huge_int_does_not_raise(self):
        """`float(10**400)` 抛 OverflowError：解释器宁可说「数据缺失」也不能炸。

        留痕（`_gap_history_append`）与日报都直接吃这个函数的输出，上游真塞进
        一个超大整数时，异常会一路冒到「今天没有留痕」而不是「数字不可用」。
        """
        got = resume_conditions(_today(close=10 ** 400, ma20=10 ** 400,
                                       ma60=10 ** 400, drawdown_pct=10 ** 400,
                                       breadth=10 ** 400))
        self.assertIs(got["blocked"], True)
        self.assertEqual([c["ok"] for c in got["conditions"]], [True, True, True])
        self.assertEqual(got["line"], "")


class RegimeGapNumbersTest(unittest.TestCase):
    """`gap_numbers()`：三个带符号数字；键序、None 口径、真值 0 都是契约。

    与文字接口共用同一套阈值，但不共用返回值：这里只给数，缺失一律 None
    （**不拿 0 顶替**），且调用它不能改变 `resume_conditions()` 的任何输出。
    真值逐位计算见各用例注释。
    """

    KEYS = ["ma_gap_pct", "dd_gap_pp", "breadth_gap_pp"]

    def test_keys_and_order(self):
        """恰好三个键，顺序固定 —— 时间序列按位置解包也不会错。"""
        got = gap_numbers(_today())
        self.assertEqual(list(got), self.KEYS)
        self.assertEqual(set(got), set(self.KEYS))
        self.assertEqual(len(got), 3)
        for key, value in got.items():
            self.assertTrue(value is None or isinstance(value, float),
                            f"{key} 既不是 float 也不是 None：{value!r}")

    def test_today_ma_gap(self):
        """今天：min(4051.00, 4327.93) - 3976.46 = 74.54 → /3976.46*100 = 1.874532。"""
        got = gap_numbers(_today())
        self.assertAlmostEqual(got["ma_gap_pct"], 1.8745, places=3)
        # 与 line 里的「均线 +1.87%」同源：同一份 dict 不许出两套口径。
        self.assertEqual(round(got["ma_gap_pct"], 2), 1.87)

    def test_today_dd_gap(self):
        """dd_gap_pp = 15.86 - 10 = 5.86pp。

        注意别和 line 里的「回撤 +6.96%」混了：那个是收盘价缺口（%），这里
        是回撤百分点（pp），两个数本来就不同。
        """
        got = gap_numbers(_today())
        self.assertAlmostEqual(got["dd_gap_pp"], 5.86, places=6)
        self.assertEqual(round(got["dd_gap_pp"], 2), 5.86)

    def test_today_breadth_gap_is_none(self):
        """今天没有宽度快照：None，不是 0，也不是 -20。"""
        self.assertIsNone(gap_numbers(_today())["breadth_gap_pp"])

    def test_zero_ma_gap_is_zero_not_none(self):
        """close 恰好等于更近的那根均线：必须给 0.0，而不是 None。

        两种情况分别让 close 等于 min(MA20, MA60) 的两个来源。
        """
        for over in ({"close": 4051.00}, {"close": 3900.00, "ma20": 4000.00,
                                          "ma60": 3900.00}):
            with self.subTest(over=over):
                got = gap_numbers(_today(**over))["ma_gap_pct"]
                self.assertIsNotNone(got)
                self.assertIsInstance(got, float)
                self.assertEqual(got, 0.0)

    def test_ma_gap_negative_when_above_both(self):
        """_fits()：close=4020 站在两根均线上方 → 负值 = 已高出多少。"""
        got = gap_numbers(_fits())["ma_gap_pct"]
        self.assertAlmostEqual(got, -2.9851, places=3)
        self.assertLess(got, 0.0)

    def test_ma_gap_uses_nearer_ma(self):
        """目标永远是 min(MA20, MA60)，与哪根叫 MA20 无关。"""
        near = gap_numbers(_today())["ma_gap_pct"]
        far = gap_numbers(_today(ma20=4327.93, ma60=4051.00))["ma_gap_pct"]
        self.assertAlmostEqual(near, far, places=12)
        self.assertAlmostEqual(far, 1.8745, places=3)

    def test_ma_gap_none_when_any_input_missing(self):
        """close/ma20/ma60 缺一个就是 None —— 不能拿 0 顶替。"""
        for over in ({"close": None}, {"ma20": None}, {"ma60": None},
                     {"close": 0}, {"close": -1.0}):
            with self.subTest(over=over):
                self.assertIsNone(gap_numbers(_today(**over))["ma_gap_pct"])
        # 三个字段整块缺失（历史回放的裁剪 dict）也一样。
        self.assertIsNone(gap_numbers({"regime": "防御"})["ma_gap_pct"])

    def test_ma_gap_none_for_non_finite_or_non_numeric(self):
        """NaN/inf/非数字字符串/bool/list 全按缺失（bool 是 int 子类，_num 专门挡）。"""
        for over in ({"close": float("nan")}, {"close": float("inf")},
                     {"ma20": float("nan")}, {"ma60": float("-inf")},
                     {"ma20": "abc"}, {"ma20": True}, {"close": []}):
            with self.subTest(over=over):
                self.assertIsNone(gap_numbers(_today(**over))["ma_gap_pct"])

    def test_ma_gap_accepts_numeric_strings_like_resume_conditions(self):
        """上游偶尔把数写成字符串：`_num` 认，这里就认（与文字接口同源）。"""
        got = gap_numbers(_today(ma20="4051.00"))["ma_gap_pct"]
        self.assertAlmostEqual(got, 1.8745, places=3)

    def test_breadth_decimal_and_percent_scales_agree(self):
        """0.45 与 45 是同一件事 → 都是 20 - 45 = -25.0。"""
        for breadth in (0.45, 45, 45.0):
            with self.subTest(breadth=breadth):
                self.assertEqual(gap_numbers(_fits(breadth=breadth))["breadth_gap_pp"],
                                 -25.0)

    def test_breadth_zero_point_twelve_gap(self):
        """0.12 → 12% → 还差 8pp（正数）。"""
        self.assertEqual(gap_numbers(_fits(breadth=0.12))["breadth_gap_pp"], 8.0)

    def test_breadth_one_point_two_is_percent_scale(self):
        """1.2 > 1.0 → 按百分数口径 = 1.2%（不是 120%）→ 缺口 20 - 1.2 = 18.8pp。

        若误当小数口径（×100 = 120%），这里会得到 -100，日报也会把极差的
        宽度读成「宽度很好」，所以这条必须钉死。
        """
        got = gap_numbers(_fits(breadth=1.2))["breadth_gap_pp"]
        self.assertAlmostEqual(got, 18.8, places=6)
        self.assertGreater(got, 18.0)

    def test_breadth_boundary_one_and_twenty(self):
        """1.0 是小数口径上界（100% → -80.0）；0.20 恰在阈值上 → 0.0。"""
        self.assertEqual(gap_numbers(_fits(breadth=1.0))["breadth_gap_pp"], -80.0)
        at_limit = gap_numbers(_fits(breadth=0.20))["breadth_gap_pp"]
        self.assertIsNotNone(at_limit)
        self.assertEqual(at_limit, 0.0)

    def test_breadth_none_and_bad_values(self):
        """None / 非数字字符串 / True / False / NaN / inf 一律 None。"""
        for breadth in (None, "x", True, False, float("nan"), float("inf")):
            with self.subTest(breadth=breadth):
                self.assertIsNone(gap_numbers(_fits(breadth=breadth))["breadth_gap_pp"])

    def test_dd_gap_matrix(self):
        """0→-10、5→-5、9.99→-0.01、10→0、99.9→+89.9；-1/100/150/非数→None。"""
        for dd, want in ((0, -10.0), (5, -5.0), (9.99, -0.01), (10, 0.0),
                         (99.9, 89.9), (99.99, 89.99)):
            with self.subTest(drawdown_pct=dd):
                got = gap_numbers(_today(drawdown_pct=dd))["dd_gap_pp"]
                self.assertIsNotNone(got)
                self.assertAlmostEqual(got, want, places=6)
        # dd < 0（收盘高于 60 日高点）与 dd >= 100（反推高点会除零）都不自洽。
        for dd in (-1, -0.01, 100, 100.5, 150, "abc", None, float("nan"),
                   float("inf"), True):
            with self.subTest(drawdown_pct=dd):
                self.assertIsNone(gap_numbers(_today(drawdown_pct=dd))["dd_gap_pp"])

    def test_dd_gap_does_not_need_close(self):
        """close 缺失时 dd_gap_pp 仍给数 —— 口径只依赖 drawdown_pct。

        与文字接口刻意不同的一处：`_drawdown_condition()` 要反推 60 日高点，
        缺 close 只能写「数据缺失」；这里只是 dd - 10，不需要 close，时间序列
        不该因为少一个收盘价就整段断掉。这也是与 `resume_conditions()` 唯一的
        已知「同 dict 不同 None 判断」的地方。
        """
        got = gap_numbers({"drawdown_pct": 15.86})
        self.assertAlmostEqual(got["dd_gap_pp"], 5.86, places=6)
        self.assertIsNone(got["ma_gap_pct"])

    def test_non_dict_input_gives_three_nones(self):
        """非 dict：三个键都在、全是 None（形状不随输入变）。"""
        for bad in (None, "防御", [], 42, 3.14, ({"close": 1.0},)):
            with self.subTest(regime=bad):
                got = gap_numbers(bad)
                self.assertEqual(list(got), self.KEYS)
                self.assertEqual(got, {"ma_gap_pct": None, "dd_gap_pp": None,
                                       "breadth_gap_pp": None})

    def test_huge_int_does_not_raise(self):
        """10**400 转 float 会抛 OverflowError：必须降级成 None，不能冒出去。"""
        got = gap_numbers(_today(close=10 ** 400, ma20=10 ** 400,
                                 drawdown_pct=10 ** 400,
                                 breadth=10 ** 400))
        self.assertEqual(got, {"ma_gap_pct": None, "dd_gap_pp": None,
                               "breadth_gap_pp": None})

    def test_no_shared_state_between_calls(self):
        """每次返回新的 dict：改上一次的结果不影响下一次调用。"""
        first = gap_numbers(_today())
        first["ma_gap_pct"] = 999.0
        self.assertAlmostEqual(gap_numbers(_today())["ma_gap_pct"], 1.8745,
                               places=3)

    def test_does_not_mutate_input(self):
        """只读：调用前后 regime dict 逐键相等、键数不变。"""
        regime = _today()
        before = dict(regime)
        gap_numbers(regime)
        self.assertEqual(regime, before)
        self.assertEqual(len(regime), len(before))

    def test_numbers_agree_with_text_gaps(self):
        """数值接口与文字短标签同源：同一个 dict 不允许两套口径。"""
        regime = _today(drawdown_pct=25.0, breadth=0.10)
        line = resume_conditions(regime)["line"]
        nums = gap_numbers(regime)
        self.assertIn(f"均线 {nums['ma_gap_pct']:+.2f}%", line)
        self.assertEqual(nums["breadth_gap_pp"], 10.0)
        self.assertIn("宽度 10pp", line)

    def test_gap_numbers_does_not_change_resume_conditions_output(self):
        """回归：先取文字结论 → 反复调 `gap_numbers` → 文字逐字节不变。"""
        regime = _today()
        before = resume_conditions(regime)
        for _ in range(3):
            gap_numbers(regime)
            gap_numbers(_fits(breadth=1.2))
        after = resume_conditions(regime)

        self.assertEqual(before, after)
        self.assertEqual(after["line"], "离买入还差：均线 +1.87%、回撤 +6.96%")
        self.assertEqual(
            [c["detail"] for c in after["conditions"]],
            ["收盘 3976.46，需站上 4051.00（+1.87%）",
             "回撤 15.86%，需低于 10%：收盘 ≥4253.40（+6.96%）"
             "或 60 日高点回落到 ≤4418.29",
             "市场宽度未知（不阻断）"])
        self.assertEqual([c["key"] for c in after["conditions"]],
                         ["ma", "drawdown", "breadth"])
        self.assertEqual([c["ok"] for c in after["conditions"]],
                         [False, False, True])


if __name__ == "__main__":
    unittest.main(verbosity=2)
