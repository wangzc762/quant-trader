"""生产体检的「日线」一行换成滞后分布口径：双形态、门槛、告警、降级。

背景（2026-11-23）：原来的那一行只在 ``stale_ratio > STALE_RATIO_WARN``（0.20）
时出现，可 ``stale_ratio`` 是二值统计（「日线是否等于最后结算日」）。在
「最旧优先」轮换下它恒在 60% 上下，涨跌只反映今天轮到了谁 —— 线上 91% 的
时间都在超标，等于没有信息量。实测滞后分布是**中位 1 天、p90 4 天、最长 6 天**：
池子并没有大面积烂掉，只是轮换慢。

这个文件钉住新口径（``report["staleness"]`` 的滞后三键由 bar_store 提供）：

1. 有滞后三键（``lag_median`` / ``lag_p90`` / ``lag_max``，都是非负 int）时走
   滞后口径：只在 ``lag_max > LAG_WARN_DAYS``（10 个交易日 ≈ 两周没轮到）时
   出行，**不**回退比例口径；
2. 三键缺一 / 脏一个（负数、字符串、bool、``6.7``）时逐字节退回今天的比例
   口径 —— 老库降级、老夹具、既有断言都靠这条；
3. 告警：有滞后三键且超门槛才进 ``warnings``（文案精确），否则一条都不加；
   没有三键时维持今天「陈旧率只展示、不告警」的行为（警告条数与 rc 不变）；
4. 键位：``summarize_staleness`` 三键齐全时把它们追加在既有的五键之后，残缺
   时五键逐字节不变，滞后键一个都不漏进报表。

全部纯函数：不连库、不读写文件、``bar_store`` 一次都不 import。
"""

from __future__ import annotations

import unittest

from backend.scripts import audit_production as m

#: 线上读数（2026-11-20 实测）去掉滞后三键：今天的比例口径。
BASE_BLOCK = {
    "symbols": 777,
    "stale_count": 495,
    "stale_ratio": 0.637,
    "last_trading_day": "2026-11-20",
    "oldest_day": "2026-09-10",
}

#: 今天的旧行：逐字节基准（改动它就是改契约）。
OLD_LINE = ("日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20｜"
            "最旧 2026-09-10）")
#: 旧行省略「最旧」段：``oldest_day`` 缺失时的形态。
OLD_LINE_NO_OLDEST = "日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20）"

#: 新行的精确文本（``lag_max=11`` 才出行；括号里是最后结算日）。
LAG_LINE = "日线滞后：中位 1 天｜p90 4 天｜最长 11 天（相对 2026-11-20）"
#: 新告警的精确文本。
LAG_WARNING = "日线滞后：最长 11 个交易日没有更新（中位 1 天）"


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _block(**overrides):
    """``report["staleness"]`` 的一块读数；默认带线上滞后三键。"""
    block = dict(BASE_BLOCK, lag_median=1, lag_p90=4, lag_max=6)
    block.update(overrides)
    return block


def _line(**overrides):
    return m.staleness_line({"staleness": _block(**overrides)})


def _warning(**overrides):
    return m.staleness_warning({"staleness": _block(**overrides)})


def _raw(**overrides):
    """``bar_store.staleness()`` 的线上读数（含滞后三键）。"""
    raw = {
        "available": True,
        "symbols": 777,
        "last_trading_day": "2026-11-20",
        "stale_count": 495,
        "stale_ratio": 0.637,
        "lag_median": 1,
        "lag_p90": 4,
        "lag_max": 6,
        "oldest": [
            {"code": "515440", "last": "2026-09-10"},
            {"code": "300118", "last": "2026-11-05"},
        ],
    }
    raw.update(overrides)
    return raw


def _view(**overrides):
    view = m.summarize_staleness(_raw(**overrides))
    assert view is not None, "夹具应当是可用读数"
    return view


def _build(**overrides):
    """一份全绿的 ``build_report`` 入参（抄自 ``test_audit_staleness``）。"""
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-14",
        "bars_codes": ["a", "b"],
        "account": {"total_investment": 5893.06, "available_cash": 5582.36,
                    "total_current_value": 0.0},
        "holdings": [],
        "regime": {"regime": "防御"},
        "today": "2026-11-20",
        "budget": 1116.47,
    }
    kwargs.update(overrides)
    return m.build_report(**kwargs)


# ── 渲染：滞后口径 ─────────────────────────────────────────────────────────

class AuditStalenessLagLine(unittest.TestCase):
    """``staleness_line`` 的滞后形态：门槛、精确文本、缺段、行宽。"""

    def test_lag_max_six_renders_nothing(self):
        # ① 实测最长 6 天：池子只是轮得慢，不占一行。比例还挂在 63.7% 也不许
        # 回退 —— 否则新读数「最长 6 天」配旧行「六成陈旧」自相矛盾。
        self.assertEqual(_line(lag_max=6), "")

    def test_lag_max_ten_is_below_threshold(self):
        # ② 边界：门槛是「超过 10」，正好 10 天（两周）仍算轮得慢，不出行。
        self.assertEqual(_line(lag_max=10), "")

    def test_lag_max_eleven_renders_exact_text(self):
        # ③ 11 天 = 超过两周没轮到：出行，且逐字节精确（全角竖线 / 全角括号）。
        self.assertEqual(_line(lag_max=11), LAG_LINE)

    def test_zero_lags_render_nothing(self):
        # ④ 三键都在但都是 0：「一点都不滞后」也不该出行（顺带钉住「缺省 0」
        # 不会被当成「没读到」）。
        self.assertEqual(_line(lag_median=0, lag_p90=0, lag_max=0), "")

    def test_missing_last_trading_day_omits_relative_segment(self):
        # ⑤ 最后结算日为空：括号段整段省略，前面三个数照旧。
        self.assertEqual(
            _line(lag_max=11, last_trading_day=""),
            "日线滞后：中位 1 天｜p90 4 天｜最长 11 天")
        self.assertEqual(
            _line(lag_max=11, last_trading_day="   "),
            "日线滞后：中位 1 天｜p90 4 天｜最长 11 天")

    def test_lag_basis_wins_over_last_trading_day(self):
        # ⑥ 滞后相对的是「最后结算日」，而 last_trading_day 是「今天」。
        # 两者差一天时，括号里必须写基准日，否则「相对 11-24 最长 6 天」
        # 和「相对 11-23 算出的 6 天」自相矛盾。
        self.assertEqual(
            _line(lag_max=11, lag_basis="2026-11-23",
                  last_trading_day="2026-11-24"),
            "日线滞后：中位 1 天｜p90 4 天｜最长 11 天（相对 2026-11-23）")

    def test_lag_branch_ignores_ratio(self):
        # ⑥ 判定顺序：有滞后三键就只认 lag_max —— 陈旧率 0（或干脆缺失）也要出
        # 行。比例口径只在三键缺席时兜底。
        self.assertEqual(_line(lag_max=11, stale_ratio=0.0), LAG_LINE)
        broken = _block(lag_max=11)
        broken.pop("stale_ratio")
        self.assertEqual(m.staleness_line({"staleness": broken}), LAG_LINE)

    def test_partial_lag_keys_fall_back_to_ratio(self):
        # ⑦ 残缺（只有一个 / 两个键）→ 退回旧行逻辑，逐字节等于今天。
        for missing in m.LAG_KEYS:
            block = _block(lag_max=11)
            block.pop(missing)
            with self.subTest(missing=missing):
                self.assertEqual(m.staleness_line({"staleness": block}), OLD_LINE)
        only_median = dict(BASE_BLOCK, lag_median=1)
        self.assertEqual(m.staleness_line({"staleness": only_median}), OLD_LINE)

    def test_dirty_lag_values_fall_back_to_ratio(self):
        # ⑧ 脏值（负数 / 字符串 / bool / 带小数 / None）→ 三键整组作废，退回旧行。
        # 特别是 6.7：截断成 6 会被洗成「一点都不滞后」，必须拒绝。
        for dirty in (-1, "6", True, 6.7, None, float("nan")):
            block = _block(lag_max=11)
            block["lag_p90"] = dirty
            with self.subTest(lag_p90=dirty):
                self.assertEqual(m.staleness_line({"staleness": block}), OLD_LINE)

    def test_no_lag_keys_is_byte_identical_to_today(self):
        # ⑨ 完全没有滞后键：今天的两种形态逐字节不变（老库 / 老夹具）。
        self.assertEqual(
            m.staleness_line({"staleness": dict(BASE_BLOCK)}), OLD_LINE)
        no_oldest = dict(BASE_BLOCK)
        no_oldest.pop("oldest_day")
        self.assertEqual(
            m.staleness_line({"staleness": no_oldest}), OLD_LINE_NO_OLDEST)

    def test_missing_block_is_empty(self):
        # ⑩ 没有这一块 / 类型不对：与「没到门槛」一样，一个字都不出。
        for report in (None, {}, {"staleness": None}, {"staleness": "junk"},
                       {"staleness": {}}):
            with self.subTest(report=report):
                self.assertEqual(m.staleness_line(report), "")

    def test_line_width_within_limit(self):
        # ⑪ 行宽 <= LINE_WIDTH（``len()`` 口径，与 ``_clip_line`` / 报表末尾的
        # ``line[:LINE_WIDTH]`` 一致）。脏日期超长时只截尾巴，前面三个数保留。
        self.assertLessEqual(len(LAG_LINE), m.LINE_WIDTH)
        self.assertLessEqual(len(OLD_LINE), m.LINE_WIDTH)
        dirty = _line(lag_max=11, last_trading_day="9" * 120)
        self.assertEqual(len(dirty), m.LINE_WIDTH)
        self.assertTrue(dirty.startswith("日线滞后：中位 1 天｜p90 4 天｜最长 11 天"))
        self.assertTrue(dirty.endswith("…"))


# ── 告警 ───────────────────────────────────────────────────────────────────

class AuditStalenessLagWarning(unittest.TestCase):
    """``staleness_warning`` / ``collect_warnings``：只在真滞后时进 warnings。"""

    def test_warning_when_over_threshold(self):
        # ⑫ 12 天没更新 → 进入告警（rc 由 warnings 决定，所以文案要精确）。
        self.assertEqual(_warning(lag_max=12),
                         "日线滞后：最长 12 个交易日没有更新（中位 1 天）")
        self.assertEqual(_warning(lag_max=11), LAG_WARNING)

    def test_no_warning_at_or_below_threshold(self):
        # ⑬ 6 天（实测最长）/ 正好 10 天：都不告警。
        self.assertEqual(_warning(lag_max=6), "")
        self.assertEqual(_warning(lag_max=10), "")

    def test_no_warning_without_lag_keys_keeps_ratio_silent(self):
        # ⑭ 没有滞后三键：维持今天的「陈旧率只展示、不告警」。63.7% 也不许
        # 凭空多一条 —— 老库降级时警告条数与 rc 必须逐字节不变。
        self.assertEqual(
            m.staleness_warning({"staleness": dict(BASE_BLOCK)}), "")
        self.assertEqual(
            m.collect_warnings(report={"staleness": dict(BASE_BLOCK)},
                               equity_rows=None),
            [])

    def test_no_warning_for_partial_or_dirty_lag(self):
        # ⑮ 残缺 / 脏值：同样一声不吭（半套读数不配改变退出码）。
        for missing in m.LAG_KEYS:
            block = _block(lag_max=12)
            block.pop(missing)
            with self.subTest(missing=missing):
                self.assertEqual(m.staleness_warning({"staleness": block}), "")
        for dirty in (-1, "12", True, 12.5):
            block = _block(lag_max=12)
            block["lag_max"] = dirty
            with self.subTest(lag_max=dirty):
                self.assertEqual(m.staleness_warning({"staleness": block}), "")

    def test_collect_warnings_appends_lag_warning_last(self):
        # ⑯ 既有告警原序在前，滞后告警追加在最后；不过滤、不改写既有条目。
        got = m.collect_warnings(
            report={"warnings": ["日线过期 3 天", "空仓"],
                    "staleness": _block(lag_max=12)},
            equity_rows=None)
        self.assertEqual(got, [
            "日线过期 3 天",
            "空仓",
            "日线滞后：最长 12 个交易日没有更新（中位 1 天）",
        ])

    def test_collect_warnings_unchanged_without_lag(self):
        # ⑰ 没有滞后三键：同一个 report 的告警列表逐项不变（比例 63.7% 也不加）。
        got = m.collect_warnings(
            report={"warnings": ["日线过期 3 天"],
                    "staleness": dict(BASE_BLOCK)},
            equity_rows=None)
        self.assertEqual(got, ["日线过期 3 天"])


# ── 键位 / 报表 ────────────────────────────────────────────────────────────

class AuditStalenessLagBuildReport(unittest.TestCase):
    """``summarize_staleness`` 透传滞后三键：齐全才加、残缺一个都不加。"""

    def test_lag_triplet_is_appended_after_five_keys(self):
        # ⑱ 键序是契约：五个老键在前，滞后三键按 LAG_KEYS 顺序追加。
        view = _view()
        self.assertEqual(
            list(view),
            ["symbols", "stale_count", "stale_ratio", "last_trading_day",
             "oldest_day", *m.LAG_KEYS])
        self.assertEqual((view["lag_median"], view["lag_p90"], view["lag_max"]),
                         (1, 4, 6))

    def test_partial_lag_keys_are_not_passed_through(self):
        # ⑲ 只有一个 / 两个键：不透传 —— 报表里不会出现半套读数。
        for missing in m.LAG_KEYS:
            raw = _raw()
            raw.pop(missing)
            with self.subTest(missing=missing):
                view = m.summarize_staleness(raw)
                self.assertIsNotNone(view)
                self.assertEqual(list(view), [
                    "symbols", "stale_count", "stale_ratio",
                    "last_trading_day", "oldest_day"])

    def test_dirty_lag_keys_are_not_passed_through(self):
        # ⑳ 脏值同上：字符串 / 负数都不进报表。
        for dirty in ("6", -6):
            with self.subTest(lag_max=dirty):
                view = _view(lag_max=dirty)
                self.assertNotIn("lag_max", view)
                self.assertNotIn("lag_median", view)


class AuditStalenessLagFormat(unittest.TestCase):
    """``format_report``：新行压在最末，没到门槛时整份输出逐字节不变。"""

    def test_lag_line_is_the_last_line(self):
        # ㉑ ⑨ 的续：滞后行排在所有既有行之后，且用的是新文案。
        lines = m.format_report(_build(staleness=_view(lag_max=11))).splitlines()
        self.assertEqual(lines[-1], LAG_LINE)

    def test_report_without_lag_keys_is_byte_identical(self):
        # ㉒ 降级路径：低陈旧率 + 没有滞后三键 → 与「没有这块」逐字节相同。
        raw = _raw(stale_ratio=0.10, stale_count=78)
        for key in m.LAG_KEYS:
            raw.pop(key)
        quiet = m.summarize_staleness(raw)
        self.assertIsNotNone(quiet)
        self.assertEqual(list(quiet), [
            "symbols", "stale_count", "stale_ratio", "last_trading_day",
            "oldest_day"])
        self.assertEqual(m.format_report(_build(staleness=quiet)),
                         m.format_report(_build()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
