"""``backend/engine/regime_streak.py`` 的回归测试。

为什么这组用例值得存在：这一层是日报「闸门已关 N 天」的唯一口径来源，
压段、排序、坏行处理只要偏一天，日报就会每天安静地错。这里刻意把
**真实读数**（930 个交易日、防御 385 / 中性 272 / 进攻 273、最长防御 52 天
止于 2026-11-06、最长进攻 45 天）做成夹具，任何人改实现都会先撞上这组数字；
日期本身用工作日序列合成（只关心顺序与条数，不依赖真实行情文件）。
"""
import unittest
from datetime import date, timedelta

from backend.engine import regime_streak as streak

#: 空段的固定形状（没有某个类型的段时返回它，而不是 None）。
EMPTY_BLOCK = {"regime": "", "days": 0, "start_day": "", "end_day": ""}


def _row(day: str, regime: str) -> dict:
    """构造一行最简逐日输入。"""
    return {"day": day, "regime": regime}


def _block(regime: str, days: int, start_day: str, end_day: str) -> dict:
    """构造期望的段结构，避免用例里到处写四键字面量。"""
    return {
        "regime": regime,
        "days": days,
        "start_day": start_day,
        "end_day": end_day,
    }


#: 真实读数的段形状（顺序即时间顺序）。各档天数之和必须是 930：
#: 中性 272 / 防御 385 / 进攻 273，最长防御 52（末段）、最长进攻 45。
_REAL_SEGMENTS = (
    ("中性", 30), ("防御", 50), ("进攻", 20), ("中性", 40), ("防御", 45),
    ("进攻", 45), ("中性", 35), ("防御", 50), ("进攻", 30), ("中性", 40),
    ("防御", 43), ("进攻", 35), ("中性", 42), ("防御", 47), ("进攻", 40),
    ("中性", 45), ("防御", 48), ("进攻", 43), ("中性", 20), ("进攻", 20),
    ("中性", 20), ("防御", 50), ("进攻", 40), ("防御", 52),
)


def _weekdays_back(count: int, last: date = date(2026, 11, 6)) -> list[date]:
    """从 ``last`` 往回数 ``count`` 个工作日，返回升序列表。

    用工作日而不是自然日，是为了让夹具的「交易日」语义不被周末打断；
    本模块只按行顺序压段，日期是否真实开市并不影响断言。
    """
    days: list[date] = []
    cursor = last
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _real_rows() -> list[dict]:
    """按真实读数构造 930 行；最后一行固定是 2026-11-06 的防御。"""
    total = sum(count for _, count in _REAL_SEGMENTS)
    days = _weekdays_back(total)
    rows: list[dict] = []
    index = 0
    for regime, count in _REAL_SEGMENTS:
        for _ in range(count):
            rows.append(_row(days[index].isoformat(), regime))
            index += 1
    return rows


class RegimeStreakTest(unittest.TestCase):
    """``streaks()``：排序、压段、坏行跳过。"""

    def test_empty_list_returns_empty_list(self):
        self.assertEqual(streak.streaks([]), [])

    def test_none_input_returns_empty_list(self):
        self.assertEqual(streak.streaks(None), [])

    def test_non_iterable_input_returns_empty_list(self):
        # 上游偶尔把 None/数字直接透传下来，不能在这里抛 TypeError。
        self.assertEqual(streak.streaks(42), [])

    def test_string_input_is_not_treated_as_rows(self):
        # 字符串可迭代，但字符不是映射行，应全部跳过而不是崩。
        self.assertEqual(streak.streaks("2026-11-06"), [])

    def test_single_row_is_single_day_block(self):
        self.assertEqual(
            streak.streaks([_row("2026-11-06", "中性")]),
            [_block("中性", 1, "2026-11-06", "2026-11-06")],
        )

    def test_same_regime_merges_into_one_block(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "防御"),
        ]
        self.assertEqual(
            streak.streaks(rows),
            [_block("防御", 3, "2026-11-02", "2026-11-04")],
        )

    def test_alternating_regimes_split_into_blocks(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "中性"),
            _row("2026-11-04", "进攻"),
            _row("2026-11-05", "进攻"),
        ]
        self.assertEqual(
            streak.streaks(rows),
            [
                _block("防御", 1, "2026-11-02", "2026-11-02"),
                _block("中性", 1, "2026-11-03", "2026-11-03"),
                _block("进攻", 2, "2026-11-04", "2026-11-05"),
            ],
        )

    def test_unsorted_input_is_sorted_before_merging(self):
        # 乱序但仍是同一天段：排序后必须合成一段，start/end 不能反。
        rows = [
            _row("2026-11-05", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "防御"),
        ]
        self.assertEqual(
            streak.streaks(rows),
            [_block("防御", 3, "2026-11-03", "2026-11-05")],
        )

    def test_out_of_order_rows_do_not_create_extra_blocks(self):
        rows = [
            _row("2026-11-06", "进攻"),
            _row("2026-11-03", "防御"),
            _row("2026-11-05", "进攻"),
            _row("2026-11-04", "防御"),
        ]
        self.assertEqual(
            streak.streaks(rows),
            [
                _block("防御", 2, "2026-11-03", "2026-11-04"),
                _block("进攻", 2, "2026-11-05", "2026-11-06"),
            ],
        )

    def test_bad_day_rows_are_skipped_without_raising(self):
        bad_rows = [
            {"regime": "防御"},                    # 缺 day
            {"day": None, "regime": "防御"},        # 非字符串
            {"day": 20261106, "regime": "防御"},    # 非字符串
            {"day": "2026-1-6", "regime": "防御"},  # 非零填充
            {"day": "2026-02-30", "regime": "防御"},  # 不存在的日期
            {"day": "2026-11-06 ", "regime": "防御"},  # 尾随空格
            {"day": "2026/11/06", "regime": "防御"},   # 分隔符不对
            {"day": "", "regime": "防御"},
            {"day": True, "regime": "防御"},
        ]
        self.assertEqual(streak.streaks(bad_rows), [])

    def test_good_rows_survive_bad_rows(self):
        rows = [
            _row("2026-11-02", "防御"),
            {"day": "2026-02-30", "regime": "防御"},
            None,
            _row("2026-11-03", "防御"),
        ]
        self.assertEqual(
            streak.streaks(rows),
            [_block("防御", 2, "2026-11-02", "2026-11-03")],
        )

    def test_non_mapping_rows_are_skipped(self):
        rows = [None, 42, "2026-11-06", ["2026-11-06"], _row("2026-11-06", "中性")]
        self.assertEqual(
            streak.streaks(rows),
            [_block("中性", 1, "2026-11-06", "2026-11-06")],
        )

    def test_missing_regime_is_empty_string_block(self):
        # 档位缺失仍算一个有效交易日（天数要对得上日线），但不能算进三档。
        self.assertEqual(
            streak.streaks([{"day": "2026-11-06"}]),
            [_block("", 1, "2026-11-06", "2026-11-06")],
        )

    def test_non_string_regime_is_empty_string(self):
        self.assertEqual(
            streak.streaks([{"day": "2026-11-06", "regime": None}]),
            [_block("", 1, "2026-11-06", "2026-11-06")],
        )

    def test_duplicate_days_are_kept_not_deduplicated(self):
        # 本模块不替上游去重：同一天两行就算两天，这是有意的口径。
        rows = [_row("2026-11-06", "防御"), _row("2026-11-06", "防御")]
        self.assertEqual(
            streak.streaks(rows),
            [_block("防御", 2, "2026-11-06", "2026-11-06")],
        )

    def test_block_key_order_is_fixed(self):
        block = streak.streaks([_row("2026-11-06", "防御")])[0]
        self.assertEqual(list(block), ["regime", "days", "start_day", "end_day"])

    def test_input_rows_are_not_mutated(self):
        rows = [_row("2026-11-06", "防御"), _row("2026-11-05", "中性")]
        snapshot = [dict(row) for row in rows]
        streak.streaks(rows)
        self.assertEqual(rows, snapshot)

    def test_returned_blocks_are_independent_copies(self):
        rows = [_row("2026-11-02", "防御"), _row("2026-11-03", "防御")]
        first = streak.streaks(rows)
        first[0]["days"] = 99
        self.assertEqual(streak.streaks(rows)[0]["days"], 2)


class RegimeStreakCurrentTest(unittest.TestCase):
    """``current()``：永远给最后交易日所在段的完整结构。"""

    def test_empty_input_returns_empty_block(self):
        self.assertEqual(streak.current([]), dict(EMPTY_BLOCK))

    def test_none_input_returns_empty_block(self):
        self.assertEqual(streak.current(None), dict(EMPTY_BLOCK))

    def test_single_day_is_current(self):
        self.assertEqual(
            streak.current([_row("2026-11-06", "进攻")]),
            _block("进攻", 1, "2026-11-06", "2026-11-06"),
        )

    def test_current_uses_latest_day_not_input_order(self):
        rows = [
            _row("2026-11-06", "中性"),
            _row("2026-11-04", "防御"),
            _row("2026-11-05", "中性"),
        ]
        self.assertEqual(
            streak.current(rows),
            _block("中性", 2, "2026-11-05", "2026-11-06"),
        )

    def test_current_is_last_segment_even_if_shorter(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "防御"),
            _row("2026-11-05", "进攻"),
            _row("2026-11-06", "进攻"),
        ]
        self.assertEqual(
            streak.current(rows),
            _block("进攻", 2, "2026-11-05", "2026-11-06"),
        )

    def test_current_returns_fresh_dict(self):
        rows = [_row("2026-11-06", "防御")]
        first = streak.current(rows)
        first["days"] = 99
        self.assertEqual(streak.current(rows)["days"], 1)


class RegimeStreakSummarizeTest(unittest.TestCase):
    """``summarize()``：键序、计数、占比、最长段。"""

    def test_empty_summary_has_full_structure(self):
        self.assertEqual(streak.summarize([]), {
            "days": 0,
            "counts": {"防御": 0, "中性": 0, "进攻": 0},
            "shares": {"防御": 0.0, "中性": 0.0, "进攻": 0.0},
            "current": dict(EMPTY_BLOCK),
            "longest_defense": dict(EMPTY_BLOCK),
            "longest_allow": dict(EMPTY_BLOCK),
        })

    def test_top_level_key_order_is_fixed(self):
        summary = streak.summarize([])
        self.assertEqual(
            list(summary),
            ["days", "counts", "shares", "current",
             "longest_defense", "longest_allow"],
        )

    def test_counts_always_has_three_keys_in_order(self):
        summary = streak.summarize([_row("2026-11-06", "防御")])
        self.assertEqual(list(summary["counts"]), ["防御", "中性", "进攻"])
        self.assertEqual(summary["counts"]["中性"], 0)
        self.assertEqual(summary["counts"]["进攻"], 0)

    def test_days_counts_only_valid_rows(self):
        rows = [
            _row("2026-11-02", "防御"),
            {"day": "2026-02-30", "regime": "防御"},
            _row("2026-11-03", "中性"),
        ]
        self.assertEqual(streak.summarize(rows)["days"], 2)

    def test_shares_round_to_three_decimals(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "中性"),
        ]
        shares = streak.summarize(rows)["shares"]
        self.assertEqual(shares, {"防御": 0.667, "中性": 0.333, "进攻": 0.0})

    def test_shares_of_one_third(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "中性"),
            _row("2026-11-04", "进攻"),
        ]
        self.assertEqual(
            streak.summarize(rows)["shares"],
            {"防御": 0.333, "中性": 0.333, "进攻": 0.333},
        )

    def test_current_matches_current_function(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "中性"),
            _row("2026-11-04", "中性"),
        ]
        summary = streak.summarize(rows)
        self.assertEqual(summary["current"], streak.current(rows))

    def test_longest_defense_is_maximum_not_last(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "中性"),
            _row("2026-11-05", "防御"),
        ]
        self.assertEqual(
            streak.summarize(rows)["longest_defense"],
            _block("防御", 2, "2026-11-02", "2026-11-03"),
        )

    def test_longest_defense_tie_takes_earliest(self):
        rows = [
            _row("2026-11-02", "防御"),
            _row("2026-11-03", "防御"),
            _row("2026-11-04", "中性"),
            _row("2026-11-05", "防御"),
            _row("2026-11-06", "防御"),
        ]
        self.assertEqual(
            streak.summarize(rows)["longest_defense"]["start_day"],
            "2026-11-02",
        )

    def test_longest_allow_covers_neutral_and_attack(self):
        rows = [
            _row("2026-11-02", "中性"),
            _row("2026-11-03", "进攻"),
            _row("2026-11-04", "进攻"),
            _row("2026-11-05", "防御"),
        ]
        self.assertEqual(
            streak.summarize(rows)["longest_allow"],
            _block("进攻", 2, "2026-11-03", "2026-11-04"),
        )

    def test_unknown_regime_counts_as_allow_but_not_in_counts(self):
        rows = [
            _row("2026-11-02", "未知"),
            _row("2026-11-03", "未知"),
            _row("2026-11-04", "防御"),
        ]
        summary = streak.summarize(rows)
        self.assertEqual(summary["days"], 3)
        self.assertEqual(summary["counts"]["防御"], 1)
        self.assertEqual(summary["counts"]["中性"], 0)
        self.assertEqual(summary["longest_allow"]["regime"], "未知")
        self.assertEqual(summary["longest_allow"]["days"], 2)

    def test_all_defense_has_empty_longest_allow(self):
        rows = [_row("2026-11-02", "防御"), _row("2026-11-03", "防御")]
        summary = streak.summarize(rows)
        self.assertEqual(summary["longest_defense"], _block("防御", 2, "2026-11-02", "2026-11-03"))
        self.assertEqual(summary["longest_allow"], dict(EMPTY_BLOCK))

    def test_all_same_regime_is_one_block(self):
        rows = [_row(f"2026-11-0{day}", "中性") for day in range(2, 7)]
        self.assertEqual(
            streak.streaks(rows),
            [_block("中性", 5, "2026-11-02", "2026-11-06")],
        )


class RegimeStreakRealReadoutTest(unittest.TestCase):
    """真实读数夹具：930 个交易日 / 385 / 272 / 273 / 52 天。"""

    def test_segment_fixture_sums_to_930_days(self):
        self.assertEqual(sum(count for _, count in _REAL_SEGMENTS), 930)

    def test_counts_match_real_readout(self):
        summary = streak.summarize(_real_rows())
        self.assertEqual(summary["days"], 930)
        self.assertEqual(summary["counts"], {"防御": 385, "中性": 272, "进攻": 273})

    def test_shares_match_real_readout(self):
        self.assertEqual(
            streak.summarize(_real_rows())["shares"],
            {"防御": 0.414, "中性": 0.292, "进攻": 0.294},
        )

    def test_longest_defense_is_52_days_ending_2026_11_06(self):
        longest = streak.summarize(_real_rows())["longest_defense"]
        self.assertEqual(longest["regime"], "防御")
        self.assertEqual(longest["days"], 52)
        self.assertEqual(longest["end_day"], "2026-11-06")

    def test_current_is_the_ongoing_52_day_defense(self):
        current = streak.summarize(_real_rows())["current"]
        self.assertEqual(current["regime"], "防御")
        self.assertEqual(current["days"], 52)
        self.assertEqual(current["end_day"], "2026-11-06")

    def test_longest_allow_is_45_day_attack(self):
        longest = streak.summarize(_real_rows())["longest_allow"]
        self.assertEqual(longest["regime"], "进攻")
        self.assertEqual(longest["days"], 45)

    def test_format_line_matches_real_readout(self):
        self.assertEqual(
            streak.format_line(streak.summarize(_real_rows())),
            "闸门：已关 52 天（历史最长防御 52 天）",
        )


class RegimeStreakFormatLineTest(unittest.TestCase):
    """``format_line()``：两种状态与「结构损坏时返回空串」。"""

    def _summary(self, *, current, longest_defense, days=100):
        return {
            "days": days,
            "counts": {"防御": 0, "中性": 0, "进攻": 0},
            "shares": {"防御": 0.0, "中性": 0.0, "进攻": 0.0},
            "current": current,
            "longest_defense": longest_defense,
            "longest_allow": dict(EMPTY_BLOCK),
        }

    def test_defense_current_says_closed(self):
        line = streak.format_line(self._summary(
            current=_block("防御", 52, "2026-09-01", "2026-11-06"),
            longest_defense=_block("防御", 52, "2026-09-01", "2026-11-06"),
        ))
        self.assertEqual(line, "闸门：已关 52 天（历史最长防御 52 天）")

    def test_attack_current_says_open(self):
        line = streak.format_line(self._summary(
            current=_block("进攻", 3, "2026-11-04", "2026-11-06"),
            longest_defense=_block("防御", 52, "2026-09-01", "2026-11-06"),
        ))
        self.assertEqual(line, "闸门：已开 3 天（历史最长防御 52 天）")

    def test_neutral_current_says_open(self):
        line = streak.format_line(self._summary(
            current=_block("中性", 1, "2026-11-06", "2026-11-06"),
            longest_defense=_block("防御", 1, "2026-11-05", "2026-11-05"),
        ))
        self.assertEqual(line, "闸门：已开 1 天（历史最长防御 1 天）")

    def test_unknown_current_says_open(self):
        # 「已关/已开」只看 current.regime 是否等于「防御」，不看别的键。
        line = streak.format_line(self._summary(
            current=_block("未知", 2, "2026-11-05", "2026-11-06"),
            longest_defense=_block("防御", 0, "", ""),
        ))
        self.assertEqual(line, "闸门：已开 2 天（历史最长防御 0 天）")

    def test_zero_longest_defense_is_valid_not_damaged(self):
        line = streak.format_line(self._summary(
            current=_block("进攻", 3, "2026-11-04", "2026-11-06"),
            longest_defense=dict(EMPTY_BLOCK),
        ))
        self.assertEqual(line, "闸门：已开 3 天（历史最长防御 0 天）")

    def test_none_summary_returns_empty_string(self):
        self.assertEqual(streak.format_line(None), "")

    def test_non_mapping_summary_returns_empty_string(self):
        self.assertEqual(streak.format_line(["not", "a", "mapping"]), "")

    def test_zero_days_returns_empty_string(self):
        self.assertEqual(streak.format_line(streak.summarize([])), "")

    def test_missing_current_returns_empty_string(self):
        self.assertEqual(streak.format_line({"days": 10}), "")

    def test_current_not_mapping_returns_empty_string(self):
        self.assertEqual(
            streak.format_line({"days": 10, "current": "防御",
                                "longest_defense": dict(EMPTY_BLOCK)}),
            "",
        )

    def test_empty_current_regime_returns_empty_string(self):
        self.assertEqual(
            streak.format_line(self._summary(
                current=_block("", 5, "2026-11-02", "2026-11-06"),
                longest_defense=dict(EMPTY_BLOCK),
            )),
            "",
        )

    def test_zero_current_days_returns_empty_string(self):
        self.assertEqual(
            streak.format_line(self._summary(
                current=_block("防御", 0, "", ""),
                longest_defense=dict(EMPTY_BLOCK),
            )),
            "",
        )

    def test_missing_longest_defense_returns_empty_string(self):
        self.assertEqual(
            streak.format_line({
                "days": 10,
                "current": _block("防御", 2, "2026-11-05", "2026-11-06"),
            }),
            "",
        )

    def test_non_int_longest_days_returns_empty_string(self):
        self.assertEqual(
            streak.format_line(self._summary(
                current=_block("防御", 2, "2026-11-05", "2026-11-06"),
                longest_defense={"regime": "防御", "days": "52",
                                 "start_day": "", "end_day": ""},
            )),
            "",
        )

    def test_negative_longest_days_returns_empty_string(self):
        self.assertEqual(
            streak.format_line(self._summary(
                current=_block("防御", 2, "2026-11-05", "2026-11-06"),
                longest_defense={"regime": "防御", "days": -1,
                                 "start_day": "", "end_day": ""},
            )),
            "",
        )

    def test_bool_days_is_not_a_valid_count(self):
        # bool 是 int 的子类，True 不能当成「1 天」混过去。
        self.assertEqual(
            streak.format_line({
                "days": True,
                "current": _block("防御", 2, "2026-11-05", "2026-11-06"),
                "longest_defense": dict(EMPTY_BLOCK),
            }),
            "",
        )


if __name__ == "__main__":
    unittest.main()
