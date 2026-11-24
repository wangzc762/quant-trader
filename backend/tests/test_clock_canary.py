"""时钟相关的金丝雀：确认「窗口锚点」跟着时钟走，且显式参数优先。

第 7 轮把时钟拨快一年跑全量，8968 条里只有 5 条依赖「今天」。修复那 5 条时要有
一个东西防止回归 —— 不然下一个写测试的人还会踩同一个坑。这个文件做两件事：

1. 测 :mod:`backend.tests._clock` 自己的行为（固定日期类、pin 恢复、嵌套）；
2. 用「时钟被拨到未来」这一场景，钉住体检里 7 天窗口的口径：
   锚点必须跟随 ``_beijing_today()``，而**显式传进来的 ``today`` 必须优先**。

第 2 条不是形式主义：`summarize_failures` 的签名允许两种取「今天」的方式，
一旦某个调用方图省事改成写死的日期，窗口就会悄悄错位 —— 这个用例会当场红。
"""

from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest import mock

from backend.scripts import audit_production as ap
from backend.tests import _clock


def _fail_row(created_at: str, *, code: str = "600519") -> dict:
    return {
        "stock_code": code,
        "action": "持有",
        "confidence": 0.0,
        "created_at": created_at,
        "mode": "real",
        "reasoning": "分析异常: CUSTOM_OPENAI_API 未配置",
    }


class FixedDateTest(unittest.TestCase):
    def test_today_is_frozen(self):
        fake = _clock.fixed_date(date(2026, 11, 4))
        self.assertEqual(fake.today(), date(2026, 11, 4))
        self.assertEqual(fake.today(), fake.today())

    def test_is_a_date_subclass(self):
        fake = _clock.fixed_date(date(2026, 11, 4))
        self.assertTrue(issubclass(fake, date))
        self.assertIsInstance(fake(2026, 1, 1), date)

    def test_rejects_non_date(self):
        with self.assertRaises(TypeError):
            _clock.fixed_date("2026-11-04")  # type: ignore[arg-type]


class PinTest(unittest.TestCase):
    def test_pin_swaps_and_restores(self):
        original = ap.date
        with _clock.pin(ap, date(2026, 11, 4)):
            self.assertIsNot(ap.date, original)
            self.assertEqual(ap.date.today(), date(2026, 11, 4))
        self.assertIs(ap.date, original)
        self.assertNotEqual(ap.date.today(), date(2026, 11, 4))

    def test_pin_restores_on_exception(self):
        original = ap.date
        with self.assertRaises(RuntimeError):
            with _clock.pin(ap, date(2026, 11, 4)):
                raise RuntimeError("boom")
        self.assertIs(ap.date, original)

    def test_nested_pins_restore_in_order(self):
        original = ap.date
        with _clock.pin(ap, date(2026, 11, 4)):
            outer = ap.date
            with _clock.pin(ap, date(2027, 1, 1)):
                self.assertEqual(ap.date.today(), date(2027, 1, 1))
            self.assertIs(ap.date, outer)
            self.assertEqual(ap.date.today(), date(2026, 11, 4))
        self.assertIs(ap.date, original)

    def test_pin_rejects_module_without_date(self):
        class Bare:
            pass

        with self.assertRaises(AttributeError):
            with _clock.pin(Bare(), date(2026, 11, 4)):
                pass


class FailuresWindowFollowsClockTest(unittest.TestCase):
    """体检的 7 天窗口：锚点必须跟着时钟，显式 today 必须优先。"""

    ROWS = [_fail_row("2026-11-20 09:00:00"), _fail_row("2026-11-21 09:00:00")]

    def _patch_today(self, day):
        return mock.patch.object(ap, "_beijing_today", return_value=day)

    def test_window_moves_with_the_clock(self):
        with self._patch_today(date(2026, 11, 24)):
            near = ap.summarize_failures(self.ROWS)
        self.assertEqual(near["total"], 2)
        self.assertEqual(near["failures"], 2)
        self.assertEqual(near["ratio"], 100.0)

        later = date(2026, 11, 24) + timedelta(days=365)
        with self._patch_today(later):
            far = ap.summarize_failures(self.ROWS)
        self.assertEqual(far["total"], 0)
        self.assertEqual(far["failures"], 0)
        self.assertIsNone(far["ratio"], "窗口里没有样本时应是 None 而不是 0.0")

    def test_explicit_today_wins_over_clock(self):
        with self._patch_today(date(2027, 11, 24)):
            with_today = ap.summarize_failures(self.ROWS, today="2026-11-24")
        self.assertEqual(with_today["total"], 2, "显式 today 必须压过时钟")

    def test_window_is_relative_not_absolute(self):
        """同样的行，锚点不同 → 计数不同；这是窗口相对性的直接证据。

        窗口是「含首尾的 7 个自然日」：锚点 11-24 时两行都在（11-18…11-24）；
        锚点 11-27 时窗口是 11-21…11-27，最早那行（11-20）掉出去；
        锚点 12-02 时两行都掉出去。
        """
        base = date(2026, 11, 24)
        counts = []
        for offset in (0, 3, 8):
            with self._patch_today(base + timedelta(days=offset)):
                counts.append(ap.summarize_failures(self.ROWS)["total"])
        self.assertEqual(counts, [2, 1, 0])


if __name__ == "__main__":
    unittest.main()
