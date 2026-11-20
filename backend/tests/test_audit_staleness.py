"""生产体检的「日线陈旧」视图：口径、键位、渲染。

背景（2026-11-20 线上实测）：``bar_store.staleness()`` 给出 777 只池子里有 495
只的日线停在「最新交易日」之前（63.7%，最旧到 2026-09-10）。可体检报告里那行
「日线」只报「最新日期 + 覆盖只数」—— 覆盖数是满的，因为池子里**还有一根**
当天的 K 线就够了。于是技术分是在两周前的帧上算出来的，却照样进排名、照样被
深析挑走，而看报表的人看不出任何异常。

这个文件钉住新加的那一行「日线陈旧」：

1. 口径：``summarize_staleness`` 只从 ``bar_store.staleness()`` 的读数里取
   ``symbols`` / ``stale_count`` / ``stale_ratio`` / ``last_trading_day`` /
   ``oldest_day``；``available`` 为假、空池子、占比缺失/脏值、取数抛异常 ——
   一律 ``None``（整行不出现，不拿 0% 冒充「都新鲜」）。``oldest_day`` 取
   ``oldest`` 列表里 ``last`` 的最小值，列表空 / 全脏时是空串；
2. 门槛：陈旧率**超过** :data:`audit_production.STALE_RATIO_WARN`（0.20）才出行，
   正好 0.20 不出（「20% 以内是正常抖动」这条口径是开区间）；
3. 键位：``staleness`` 只在传了读数时追加，位置在 ``pairs`` 之后（最末尾）——
   没传就一个键都不加，既有 8 个契约键逐字节不变；
4. 渲染：``日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20｜最旧 2026-09-10）``
   （``oldest_day`` 为空时省略「｜最旧 …」），整行 <=100 字符，且排在**所有既有
   行之后**。

全部在进程内跑：``bar_store.staleness`` 一律打桩，不连 Mongo、不读写文件。
"""

from __future__ import annotations

import unicodedata
import unittest
from unittest import mock

from backend.engine import bar_store
from backend.scripts import audit_production as m

#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致：新键只准往后挂。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]

#: 线上那一行的原样文本：数字全部来自 2026-11-20 的实测读数。
EXPECTED_LINE = ("日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20｜"
                 "最旧 2026-09-10）")


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _raw(**overrides):
    """``bar_store.staleness()`` 的线上读数（键序与那边一致）。"""
    raw = {
        "available": True,
        "symbols": 777,
        "last_trading_day": "2026-11-20",
        "stale_count": 495,
        "stale_ratio": 0.637,
        "oldest": [
            {"code": "515440", "last": "2026-09-10"},
            {"code": "300118", "last": "2026-11-05"},
        ],
    }
    raw.update(overrides)
    return raw


def _view(**overrides):
    """走一遍 ``summarize_staleness`` 的视图（夹具保证它非 None）。"""
    view = m.summarize_staleness(_raw(**overrides))
    assert view is not None, "夹具应当是可用读数"
    return view


def _line(**overrides):
    return m.staleness_line({"staleness": _view(**overrides)})


def _build(**overrides):
    """一份全绿的 ``build_report`` 入参（抄自 ``test_audit_deep_dormant``）。"""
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


def _display_width(text: str) -> int:
    """终端显示宽度（与 ``test_audit_funnel`` 同一口径）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


# ── 视图 ───────────────────────────────────────────────────────────────────

class AuditStalenessSummarize(unittest.TestCase):
    """``summarize_staleness``：取不到就是 None，取到了按固定键序。"""

    def test_calls_bar_store_when_no_argument(self):
        with mock.patch.object(bar_store, "staleness",
                               return_value=_raw()) as stub:
            view = m.summarize_staleness()
        stub.assert_called_once_with()
        self.assertEqual(view, {
            "symbols": 777,
            "stale_count": 495,
            "stale_ratio": 0.637,
            "last_trading_day": "2026-11-20",
            "oldest_day": "2026-09-10",
        })

    def test_returns_none_when_bar_store_raises(self):
        # ① 取数抛异常（Mongo 挂了 / 聚合失败）：一行展示不配拖垮体检。
        with mock.patch.object(bar_store, "staleness",
                               side_effect=RuntimeError("mongo down")):
            self.assertIsNone(m.summarize_staleness())

    def test_returns_none_when_unavailable(self):
        # ② bar_store 自己说「不可用」时也是没有读数。
        self.assertIsNone(m.summarize_staleness({"available": False}))

    def test_returns_none_when_symbols_zero(self):
        # ③ 空池子没有「占比」可言：0/0 不能渲染成 0.0%。
        self.assertIsNone(m.summarize_staleness(_raw(symbols=0)))
        self.assertIsNone(m.summarize_staleness(_raw(symbols=0, stale_count=0)))

    def test_returns_none_when_symbols_missing(self):
        raw = _raw()
        raw.pop("symbols")
        self.assertIsNone(m.summarize_staleness(raw))

    def test_returns_none_when_ratio_missing_or_dirty(self):
        for ratio in (None, "0.637", True, float("nan")):
            with self.subTest(stale_ratio=ratio):
                self.assertIsNone(m.summarize_staleness(_raw(stale_ratio=ratio)))

    def test_returns_none_for_non_mapping(self):
        for junk in ("stale", [], 3):
            with self.subTest(payload=junk):
                self.assertIsNone(m.summarize_staleness(junk))

    def test_key_order_is_contract(self):
        self.assertEqual(
            list(_view()),
            ["symbols", "stale_count", "stale_ratio",
             "last_trading_day", "oldest_day"])

    def test_oldest_day_is_the_earliest(self):
        # oldest 是库给出的前 8 条（按陈旧程度），顺序不是时间序：自己取最小。
        view = _view(oldest=[
            {"code": "300118", "last": "2026-11-05"},
            {"code": "515440", "last": "2026-09-10"},
            {"code": "000001", "last": "2026-10-21"},
        ])
        self.assertEqual(view["oldest_day"], "2026-09-10")

    def test_oldest_ignores_dirty_entries(self):
        view = _view(oldest=[
            {"code": "a"},                       # 缺 last
            {"code": "b", "last": "   "},        # 空白
            {"code": "c", "last": "2026-08-31"},
            "junk",                              # 不是映射
            None,
        ])
        self.assertEqual(view["oldest_day"], "2026-08-31")

    def test_oldest_missing_is_empty_string(self):
        self.assertEqual(_view(oldest=[])["oldest_day"], "")
        raw = _raw()
        raw.pop("oldest")
        view = m.summarize_staleness(raw)
        self.assertIsNotNone(view)
        self.assertEqual(view["oldest_day"], "")

    def test_ratio_is_passed_through(self):
        # 不在视图里重算 / 四舍五入：bar_store 已经给到三位小数，够渲染了。
        self.assertEqual(_view(stale_ratio=0.637)["stale_ratio"], 0.637)
        self.assertEqual(_view(stale_ratio=0.5)["stale_ratio"], 0.5)

    def test_last_trading_day_missing_is_empty_string(self):
        view = _view(last_trading_day=None)
        self.assertEqual(view["last_trading_day"], "")


# ── 渲染 ───────────────────────────────────────────────────────────────────

class AuditStalenessLine(unittest.TestCase):
    """``staleness_line``：门槛、精确文本、缺段、行宽。"""

    def test_exact_text(self):
        # ④ 线上读数 → 逐字节精确的一行（全角括号 / 全角竖线 / 两个空格）。
        self.assertEqual(_line(), EXPECTED_LINE)

    def test_below_threshold_is_empty(self):
        # ⑤ 10% 的陈旧是刷新节奏的正常抖动：整行不出现。
        self.assertEqual(_line(stale_ratio=0.10, stale_count=78), "")

    def test_threshold_is_strict(self):
        # 门槛是「超过 20%」：正好 0.20 不出，0.201 才出。
        self.assertEqual(_line(stale_ratio=0.20, stale_count=155), "")
        self.assertIn("20.1%", _line(stale_ratio=0.201, stale_count=156))

    def test_missing_oldest_omits_last_segment(self):
        # ⑥ oldest 为空：最后一段整段省略，其余三项照旧。
        self.assertEqual(
            _line(oldest=[]),
            "日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20）")

    def test_missing_view_is_empty(self):
        for report in (None, {}, {"staleness": None}, {"staleness": "junk"},
                       {"staleness": {}}):
            with self.subTest(report=report):
                self.assertEqual(m.staleness_line(report), "")

    def test_missing_required_fields_is_empty(self):
        # 只数 / 总数、占比、最新交易日：缺一项就不硬凑一行读数。
        for block in (
            {"stale_ratio": 0.637, "stale_count": 495,
             "last_trading_day": "2026-11-20"},               # 缺 symbols
            {"stale_ratio": 0.637, "symbols": 0, "stale_count": 495,
             "last_trading_day": "2026-11-20"},               # symbols=0
            {"symbols": 777, "stale_count": 495,
             "last_trading_day": "2026-11-20"},               # 缺 ratio
            {"stale_ratio": 0.637, "symbols": 777,
             "stale_count": 495},                             # 缺最新交易日
        ):
            with self.subTest(block=block):
                self.assertEqual(m.staleness_line({"staleness": block}), "")

    def test_line_width_within_limit(self):
        # ⑦ 示例行本来就短；脏日期被 _clip_line 按**字符数**截到 <=100，且保留
        # 前三项。这里的「行宽」与 ``_clip_line`` / 报表末尾的 ``line[:LINE_WIDTH]``
        # 同口径（``len()``）：中文按一字符算，不按终端列。
        self.assertLessEqual(len(EXPECTED_LINE), m.LINE_WIDTH)
        dirty = _line(last_trading_day="9" * 120)
        self.assertEqual(len(dirty), m.LINE_WIDTH)
        self.assertTrue(dirty.startswith("日线陈旧：495/777 只（63.7%｜最新交易日 "))
        self.assertTrue(dirty.endswith("…"))

    def test_display_width_of_sample_line(self):
        # 示例行在终端里也不折行：52 个字符里有 14 个全角字，共 66 列。
        self.assertLessEqual(_display_width(EXPECTED_LINE), 100)


# ── 键位 ───────────────────────────────────────────────────────────────────

class AuditStalenessBuildReport(unittest.TestCase):
    """``build_report``：``staleness`` 永远追加在最后，不传就一个键都不加。"""

    def test_key_is_appended_last(self):
        # ⑧ 新键在所有既有键之后（这里既有键里已经有 pairs）。
        report = _build(staleness=_view(), pairs={"n": 3, "comparable": 0})
        keys = list(report)
        self.assertEqual(keys[-1], "staleness")
        self.assertLess(keys.index("pairs"), keys.index("staleness"))
        self.assertEqual(keys[:8], CONTRACT_KEYS)

    def test_payload_is_the_view(self):
        view = _view()
        self.assertEqual(_build(staleness=view)["staleness"], view)

    def test_key_absent_when_not_given(self):
        report = _build()
        self.assertNotIn("staleness", report)
        self.assertEqual(list(report), CONTRACT_KEYS)

    def test_none_keeps_existing_keys(self):
        report = _build(staleness=None)
        self.assertNotIn("staleness", report)
        self.assertEqual(list(report), CONTRACT_KEYS)


# ── 报表 ───────────────────────────────────────────────────────────────────

class AuditStalenessFormat(unittest.TestCase):
    """``format_report``：该行排在所有既有行之后，没有读数时一个字都不多。"""

    def test_line_is_after_every_existing_line(self):
        # ⑨ pairs 是目前最后一个会渲染的旁注：它必须在「日线陈旧」前面。
        report = _build(staleness=_view(), pairs={"n": 3, "comparable": 0})
        lines = m.format_report(report).splitlines()
        self.assertEqual(lines[-1], EXPECTED_LINE)
        self.assertEqual(
            [line for line in lines[:-1] if line.startswith("配对：")],
            ["配对：3/10 次（暂无可比样本）"])

    def test_report_without_view_has_no_line(self):
        text = m.format_report(_build())
        self.assertNotIn("日线陈旧", text)

    def test_report_with_low_ratio_is_byte_identical(self):
        # 没超门槛时读数虽然挂了键，渲染结果也与「没有这块」逐字节一致。
        quiet = m.summarize_staleness(_raw(stale_ratio=0.10, stale_count=78))
        self.assertEqual(m.format_report(_build(staleness=quiet)),
                         m.format_report(_build()))

    def test_failed_fetch_adds_neither_line_nor_warning(self):
        # 取数失败 → 视图 None → 整行不出现、告警条数不变（rc 只由告警决定）。
        with mock.patch.object(bar_store, "staleness",
                               side_effect=RuntimeError("mongo down")):
            view = m.summarize_staleness()
        baseline = _build()
        report = _build(staleness=view)
        self.assertIsNone(view)
        self.assertEqual(report["warnings"], baseline["warnings"])
        self.assertNotIn("日线陈旧", m.format_report(report))
        self.assertEqual(m.format_report(report), m.format_report(baseline))


if __name__ == "__main__":
    unittest.main(verbosity=2)
