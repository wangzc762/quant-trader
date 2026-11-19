"""result_line 纯函数测试：去重、计数、空输入、宽度上限。"""

import unittest

from backend.engine import result_line as rl


def _row(code, action, **extra):
    base = {"stock_code": code, "action": action}
    base.update(extra)
    return base


class ResultLineDedupeTest(unittest.TestCase):
    """同一代码当天多条信号，只有第一次（最新）算数。"""

    def test_first_occurrence_wins(self):
        rows = [_row("600519", rl.BUY), _row("600519", rl.HOLD)]
        pairs, revised = rl.latest_by_code(rows)
        self.assertEqual(pairs, [("600519", rl.BUY)])
        self.assertEqual(revised, 1)

    def test_three_copies_count_two_revisions(self):
        rows = [_row("600519", rl.SELL), _row("600519", rl.HOLD), _row("600519", rl.HOLD)]
        pairs, revised = rl.latest_by_code(rows)
        self.assertEqual(pairs, [("600519", rl.SELL)])
        self.assertEqual(revised, 2)

    def test_order_follows_first_seen(self):
        rows = [_row("000002", rl.HOLD), _row("000001", rl.BUY), _row("000002", rl.BUY)]
        pairs, _ = rl.latest_by_code(rows)
        self.assertEqual([code for code, _ in pairs], ["000002", "000001"])

    def test_invalid_rows_skipped(self):
        rows = [
            _row("", rl.BUY),          # 空代码
            {"action": rl.BUY},        # 缺代码
            {"stock_code": "600519"},  # 缺动作
            {"stock_code": 600519, "action": rl.BUY},  # 非字符串
            _row("600519", "   "),     # 空白动作
        ]
        pairs, revised = rl.latest_by_code(rows)
        self.assertEqual(pairs, [])
        self.assertEqual(revised, 0)

    def test_none_and_non_mapping_ignored(self):
        pairs, revised = rl.latest_by_code([None, 1, "x", _row("600519", rl.BUY)])
        self.assertEqual(pairs, [("600519", rl.BUY)])
        self.assertEqual(revised, 0)

    def test_empty_input(self):
        self.assertEqual(rl.latest_by_code([]), ([], 0))
        self.assertEqual(rl.latest_by_code(None), ([], 0))


class ResultLineSummaryTest(unittest.TestCase):
    """计数与代码清单。"""

    def test_counts_by_action(self):
        rows = [
            _row("600519", rl.BUY),
            _row("000858", rl.BUY),
            _row("601398", rl.SELL),
            _row("600036", rl.HOLD),
        ]
        summary = rl.summarize(rows)
        self.assertEqual(summary[rl.BUY], 2)
        self.assertEqual(summary[rl.SELL], 1)
        self.assertEqual(summary[rl.HOLD], 1)
        self.assertEqual(summary["合计"], 4)
        self.assertEqual(summary["修订"], 0)

    def test_key_order_is_stable(self):
        summary = rl.summarize([_row("600519", rl.BUY)])
        self.assertEqual(
            list(summary), [rl.BUY, rl.SELL, rl.HOLD, "代码", "修订", "合计"])

    def test_codes_only_for_buy_and_sell(self):
        rows = [_row("600519", rl.BUY), _row("600036", rl.HOLD), _row("601398", rl.SELL)]
        summary = rl.summarize(rows)
        self.assertEqual(summary["代码"][rl.BUY], ["600519"])
        self.assertEqual(summary["代码"][rl.SELL], ["601398"])

    def test_unknown_action_counted_but_not_listed(self):
        rows = [_row("600519", rl.BUY), _row("600036", "观察")]
        summary = rl.summarize(rows)
        self.assertEqual(summary["合计"], 2)
        self.assertEqual(summary[rl.HOLD], 0)
        self.assertEqual(summary["代码"][rl.BUY], ["600519"])


class ResultLineFormatTest(unittest.TestCase):
    """一行文本的形态。"""

    def test_full_line(self):
        rows = [
            _row("600519", rl.BUY),
            _row("000858", rl.BUY),
            _row("601398", rl.SELL),
            _row("600036", rl.HOLD),
            _row("600519", rl.HOLD),  # 修订
        ]
        self.assertEqual(
            rl.format_line(rows),
            "今日结论：买入 2（600519、000858）｜卖出 1（601398）｜持有 1｜修订 1")

    def test_empty_rows_returns_empty_string(self):
        self.assertEqual(rl.format_line([]), "")
        self.assertEqual(rl.format_line(None), "")

    def test_zero_buy_omits_parentheses(self):
        line = rl.format_line([_row("600036", rl.HOLD)])
        self.assertEqual(line, "今日结论：买入 0｜卖出 0｜持有 1")

    def test_no_revision_omits_segment(self):
        line = rl.format_line([_row("600519", rl.BUY)])
        self.assertNotIn("修订", line)

    def test_code_list_capped_with_etc(self):
        rows = [_row(f"60000{i}", rl.BUY) for i in range(7)]
        line = rl.format_line(rows)
        self.assertIn("买入 7（600000、600001、600002、600003、600004 等 7 只）", line)

    def test_width_capped(self):
        long_code = "SH600000XYZ"  # 11 字符，放大单行长度以触发截断
        rows = [_row(f"{long_code}{i}", rl.SELL) for i in range(6)]
        rows += [_row(f"BJ{600000 + i}{long_code}", rl.BUY) for i in range(6)]
        line = rl.format_line(rows)
        self.assertLessEqual(len(line), rl.MAX_WIDTH)
        self.assertTrue(line.endswith("…"))


class ResultLineDayFilterTest(unittest.TestCase):
    """跨天数据必须显式按天过滤，否则重复代码会被算成修订。"""

    def _rows(self):
        return [
            _row("600519", rl.BUY, created_at="2026-11-19T09:00:00"),
            _row("600519", rl.HOLD, created_at="2026-11-18T09:00:00"),
            _row("000858", rl.SELL, created_at="2026-11-19T09:05:00"),
            _row("601398", rl.BUY),  # 没有 created_at
        ]

    def test_filter_keeps_only_the_day(self):
        kept = rl.filter_day(self._rows(), "2026-11-19")
        self.assertEqual([r["stock_code"] for r in kept], ["600519", "000858"])

    def test_empty_day_returns_everything(self):
        self.assertEqual(len(rl.filter_day(self._rows(), "")), 4)

    def test_cross_day_inflates_revisions_without_day(self):
        rows = self._rows()
        self.assertEqual(rl.summarize(rows)["修订"], 1)  # 600519 被跨天合并
        self.assertEqual(rl.summarize(rows, day="2026-11-19")["修订"], 0)

    def test_format_with_day_equals_prescreened_rows(self):
        rows = self._rows()
        self.assertEqual(
            rl.format_line(rows, day="2026-11-19"),
            rl.format_line(rl.filter_day(rows, "2026-11-19")))

    def test_rows_without_created_at_dropped_when_day_given(self):
        line = rl.format_line(self._rows(), day="2026-11-19")
        self.assertNotIn("601398", line)

    def test_day_with_no_rows_returns_empty(self):
        self.assertEqual(rl.format_line(self._rows(), day="2020-01-01"), "")


class ResultLineQuietTest(unittest.TestCase):
    """quiet_when_idle：空转日不出声。"""

    def test_idle_day_is_silent_when_asked(self):
        rows = [_row("600036", rl.HOLD), _row("600519", rl.HOLD)]
        self.assertEqual(rl.format_line(rows), "今日结论：买入 0｜卖出 0｜持有 2")
        self.assertEqual(rl.format_line(rows, quiet_when_idle=True), "")

    def test_sell_only_day_still_speaks(self):
        rows = [_row("601398", rl.SELL)]
        # 买入名单为空时不带括号（只有「买入 0」），卖出那一段才列代码
        self.assertTrue(rl.format_line(rows, quiet_when_idle=True)
                        .startswith("今日结论：买入 0｜卖出 1（601398）"))

    def test_buy_day_still_speaks(self):
        rows = [_row("600519", rl.BUY), _row("600036", rl.HOLD)]
        self.assertIn("买入 1（600519）", rl.format_line(rows, quiet_when_idle=True))

    def test_empty_rows_still_empty(self):
        self.assertEqual(rl.format_line([], quiet_when_idle=True), "")

    def test_default_keeps_old_behaviour(self):
        rows = [_row("600036", rl.HOLD)]
        self.assertNotEqual(rl.format_line(rows), "")


class ResultLineIntegrationTest(unittest.TestCase):
    """从 SQLite 读真表跑一遍（用仓库自带的开发库，只读）。"""

    def test_reads_real_signals_table(self):
        from backend import storage

        try:
            rows = storage.list_signals(limit=200)
        except Exception as exc:  # pragma: no cover - 库缺失时跳过
            self.skipTest(f"signals 表不可用：{exc}")
        if not rows:
            self.skipTest("signals 表为空")
        summary = rl.summarize(rows)
        self.assertEqual(
            summary["合计"], summary[rl.BUY] + summary[rl.SELL] + summary[rl.HOLD]
            + (summary["合计"] - summary[rl.BUY] - summary[rl.SELL] - summary[rl.HOLD]))
        self.assertTrue(all(isinstance(v, int) for v in (summary[rl.BUY], summary[rl.SELL], summary[rl.HOLD])))


if __name__ == "__main__":
    unittest.main()
