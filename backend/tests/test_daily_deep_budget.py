"""日报里的「深度分析预算」一行。

背景：深度分析单次约 11 万 token / 350s，日预算闸门
（``backend.engine.deep_budget`` 的 ``read_limits`` / ``spend_today`` /
``allow``）已经在盘前生效，但「今天用了多少、还剩多少」此前只存在于
``/api/llm/usage`` 和容器日志里。日报是每天唯一会被认真读的产物，所以把同一
份账本渲染成一行挂进正文与 ``summary.data_quality.deep_budget``；取不到账时
只降级成「暂时不可读」，绝不把日报翻成 partial。

本文件全部是纯函数 + mock：不连 Mongo、不发网络。跑法：

    python -X utf8 -m unittest backend.tests.test_daily_deep_budget -v
"""
import unittest
from unittest import mock

from backend import job_defs


def _budget(limit=600_000, used=264_498, remaining=None, calls=11,
            allow=True, unavailable=False) -> dict:
    """一份正常的预算块；默认「限额 60 万、已用 264,498（11 次调用）」。"""
    if remaining is None and not unavailable and limit and used is not None:
        remaining = max(0, limit - used)
    return {"limit_tokens": limit, "used_tokens": used,
            "remaining_tokens": remaining, "calls": calls,
            "allow": allow, "unavailable": unavailable}


class FormatDeepBudgetTest(unittest.TestCase):
    """``format_deep_budget``：四种形态的文案（纯函数，不碰 IO）。"""

    def test_limited_budget_renders_used_limit_remaining_and_calls(self):
        text = job_defs.format_deep_budget(_budget())
        self.assertEqual(
            text,
            "深度分析预算：已用 264,498 / 600,000 token（剩余 335,502），"
            "今日 11 次调用")
        # 带标题的那一段复用同一份数字，避免两处口径漂移。
        section = job_defs.deep_budget_section(_budget())
        self.assertTrue(section.startswith("深度分析预算（今日）\n"), section)
        self.assertIn("已用 264,498 / 600,000 token（剩余 335,502）", section)
        self.assertIn("今日 11 次调用", section)

    def test_unlimited_budget_says_unset(self):
        # deep_budget 里 0 = 不限，remaining 为 None。
        text = job_defs.format_deep_budget(_budget(limit=0, remaining=None))
        self.assertEqual(
            text,
            "深度分析预算：未设限（今日已用 264,498 token，11 次调用）")

    def test_zero_usage_says_not_used_yet(self):
        text = job_defs.format_deep_budget(_budget(used=0, calls=0))
        self.assertEqual(
            text, "深度分析预算：今日尚未使用（限额 600,000 token）")

    def test_near_limit_appends_warning(self):
        # 正好 90%（540,000 / 600,000）就必须告警。
        at_line = job_defs.format_deep_budget(_budget(used=540_000))
        self.assertTrue(at_line.endswith("　⚠ 接近上限"), at_line)
        # 差一个 token 不告警，避免「见黄就报」。
        below = job_defs.format_deep_budget(_budget(used=539_999))
        self.assertNotIn("⚠", below)
        # 用尽/超额同样告警：≥ 90% 含 100%。
        over = job_defs.format_deep_budget(
            _budget(used=600_000, remaining=0))
        self.assertTrue(over.endswith("　⚠ 接近上限"), over)

    def test_unavailable_budget_degrades_without_raising(self):
        with mock.patch("backend.engine.deep_budget.read_limits",
                        side_effect=RuntimeError("mongo down")):
            with self.assertLogs("backend.job_defs", level="WARNING") as logs:
                budget = job_defs._deep_budget_for_report()
                text = job_defs.format_deep_budget(budget)
        self.assertEqual(budget["unavailable"], True)
        self.assertEqual(budget["reason"], "mongo down")
        self.assertEqual(text, "深度分析预算：暂时不可读（mongo down）")
        self.assertTrue(any("深度分析预算取数失败" in line
                            for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
