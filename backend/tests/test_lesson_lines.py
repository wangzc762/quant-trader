"""复盘「几句结论」：把分块数字翻成人话。

背景（2026-10-26）：复盘卡上已经有按动作/类型/档位/成交状态/风控拦截的分块，
但读者面对一堆数字仍然要自己下结论。lessons 只保留「下一步该看什么」的判断，
测试要保证：坏消息不会被写成好消息、旧数据缺陷会被点出来、条目不会无限多。
"""
import unittest

from backend.engine.signal_review import _lesson_lines


def _result(**over):
    base = {
        "analyzed": 100,
        "skipped": 0,
        "overall": {
            "buy": {"n": 0, "hit_rate": None, "avg_ret_pct": None},
            "sell": {"n": 0, "hit_rate": None, "avg_ret_pct": None},
            "hold": {"n": 0, "avg_ret_pct": None},
        },
        "by_type": {},
        "execution": {},
        "blocked": {"n": 0, "by_action": {}, "correct_rate": None},
    }
    base.update(over)
    return base


class LessonLinesTest(unittest.TestCase):

    def test_empty_result_has_no_lessons(self):
        self.assertEqual(_lesson_lines(_result()), [])

    def test_missing_bars_come_first(self):
        out = _lesson_lines(_result(missing=12, skipped=12))
        self.assertEqual(out[0]["tone"], "warn")
        self.assertIn("缺 K 线", out[0]["text"])
        self.assertIn("12", out[0]["text"])

    def test_pending_signals_are_not_a_data_defect(self):
        # 最近几天发的信号本来就没走满 5 个交易日 —— 要说「等数据齐」，
        # 不能说「缺 K 线」，否则看板上会长期挂一条假的数据缺陷。
        out = _lesson_lines(_result(pending=30, missing=0, skipped=30))
        self.assertEqual(out[0]["tone"], "info")
        self.assertIn("还没走满 5 个交易日", out[0]["text"])
        self.assertNotIn("缺 K 线", out[0]["text"])

    def test_old_snapshot_without_split_still_warns(self):
        # 旧快照只有 skipped 没有 missing/pending：按数据缺陷处理，别静默。
        out = _lesson_lines(_result(skipped=8))
        self.assertEqual(out[0]["tone"], "warn")
        self.assertIn("8", out[0]["text"])

    def test_bad_buy_hit_rate_is_not_dressed_up(self):
        # 命中率不到一半时必须说「没显出边际」，不能只说「平均收益是正的」。
        out = _lesson_lines(_result(overall={
            "buy": {"n": 20, "hit_rate": 0.35, "avg_ret_pct": 1.2},
            "sell": {"n": 0}, "hold": {"n": 0},
        }))
        buy = [l for l in out if "买入信号" in l["text"]][0]
        self.assertEqual(buy["tone"], "warn")
        self.assertIn("没显出边际", buy["text"])

    def test_good_buy_is_marked_ok(self):
        out = _lesson_lines(_result(overall={
            "buy": {"n": 9, "hit_rate": 0.67, "avg_ret_pct": 2.5},
            "sell": {"n": 0}, "hold": {"n": 0},
        }))
        buy = [l for l in out if "买入信号" in l["text"]][0]
        self.assertEqual(buy["tone"], "ok")

    def test_blocked_reports_both_directions(self):
        # 买入被拦要同时说「躲过下跌」和「错过上涨」，否则正负一抵就成了 0。
        blocked = {
            "n": 5, "correct_rate": 0.4,
            "avoided_loss_pct": -6.5, "missed_upside_pct": 3.2,
            "by_action": {
                "买入": {"n": 3, "correct_rate": 0.333, "avg_ret_pct": -0.8},
                "卖出": {"n": 2, "correct_rate": 0.5, "avg_ret_pct": 1.1},
            },
        }
        out = _lesson_lines(_result(blocked=blocked))
        line = [l for l in out if "风控共拦下" in l["text"]][0]
        self.assertEqual(line["tone"], "warn")
        self.assertIn("躲过下跌 6.5%", line["text"])
        self.assertIn("错过上涨 3.2%", line["text"])
        self.assertIn("卖出被拦 2 条", line["text"])

    def test_positive_avg_sell_is_called_early(self):
        # 卖出命中率过半、但平均收益为正：说明涨的那几次幅度更大，止损偏早。
        out = _lesson_lines(_result(overall={
            "buy": {"n": 0}, "sell": {"n": 21, "hit_rate": 0.524,
                                      "avg_ret_pct": 0.7},
            "hold": {"n": 0},
        }))
        line = [l for l in out if "卖出信号" in l["text"]][0]
        self.assertIn("止损偏早", line["text"])

    def test_unknown_type_high_share_is_called_out(self):
        out = _lesson_lines(_result(by_type={
            "类型未知": {"n": 40, "hit_rate": 0.4},
            "行业ETF": {"n": 5, "hit_rate": 0.6},
        }))
        line = [l for l in out if "没有标的类型" in l["text"]][0]
        self.assertEqual(line["tone"], "warn")

    def test_unexecuted_caveat_is_kept(self):
        out = _lesson_lines(_result(execution={"unexecuted": 24}))
        self.assertTrue(any("从未真实成交" in l["text"] for l in out))

    def test_more_than_five_lessons_is_truncated(self):
        out = _lesson_lines(_result(
            skipped=5,
            blocked={"n": 6, "correct_rate": 0.9, "by_action": {
                "买入": {"n": 6, "correct_rate": 0.9}}},
            overall={"buy": {"n": 9, "hit_rate": 0.7, "avg_ret_pct": 2.0},
                     "sell": {"n": 9, "hit_rate": 0.55, "avg_ret_pct": -1.0},
                     "hold": {"n": 9, "avg_ret_pct": 0.3}},
            by_type={"类型未知": {"n": 40}},
            execution={"unexecuted": 24},
        ))
        self.assertLessEqual(len(out), 5)
        self.assertTrue(all(set(l) == {"tone", "text"} for l in out))


if __name__ == "__main__":
    unittest.main(verbosity=2)
