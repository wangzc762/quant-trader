"""生产体检的「筛选异常态」视图：口径、键位、渲染。

背景（2026-11-23 线上实测）：行情快照「有代码没价格」，筛选把 2,995 条全部刷
掉，落库文档 ``result_status="no_candidates"`` —— 与「市场确实没票达标」共用
同一个状态码。于是盘前任务照常 ``skipped``、日报照常 ``succeeded``、没有任何
告警，一整天零信号却完全静默。筛选侧后来给「行情源整列价格为空（已重试 1 次）」
单独发了 ``degraded``，这个文件钉住体检侧把它说出来的那一行：

1. 口径：``summarize_screening_status`` 只看**最新一份**文档（``date`` 降序，
   同一天取 ``screened_at`` 最新）；``degraded`` / ``all_rounds_failed`` 才算
   异常态，``ok`` / ``no_candidates`` / ``partial_failed`` 都是流程跑完后的
   合法结论 —— 正常日返回 ``None``，一个字段都不多；
2. 键位：``screening_status`` 只在非 ``None`` 时追加，位置在 ``staleness``
   之后（最末尾）—— 不出现时既有 8 个契约键逐字节不变；
3. 渲染：``选股：2026-11-23 行情异常（…｜候选 0）`` 紧跟「可执行」一行，
   整行按**显示列** <=100（中文/全角符号算 2 列，不是 ``len()``）；
4. 告警：异常态同时进 ``warnings``（``选股异常：<date> <status>（<message>）``）
   —— 体检 rc 只由 warnings 决定，不进 warning 就等于又静默一天。

全部在进程内跑：``main`` 的取数函数与影子/净值旁路一律打桩，不连 Mongo、
不连 MySQL、不读写文件。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import types
import unicodedata
import unittest
from datetime import date, timedelta
from unittest import mock

from backend.scripts import audit_production as m

#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致：新键只准往后挂。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]

#: 筛选侧 ``degraded`` 文档的原文（screener ``_empty_doc`` 的 message）。
DEGRADED_MESSAGE = "行情源返回的整列价格为空（已重试 1 次）"

#: 线上那一行/那条告警的精确文本。
EXPECTED_LINE = ("选股：2026-11-23 行情异常（行情源返回的整列价格为空"
                 "（已重试 1 次）｜候选 0）")
EXPECTED_WARNING = ("选股异常：2026-11-23 degraded（行情源返回的整列价格为空"
                    "（已重试 1 次））")


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _cand(code="600000", price=10.0, tech=0.70):
    """一只候选：字段名与 screener 落库的 candidates 行一致。"""
    return {"code": code, "name": f"测试{code}", "price": price,
            "qbot_strategy_score": tech, "instrument_type": "stock"}


def _doc(day="2026-11-23", *, status="degraded", message=DEGRADED_MESSAGE,
         screened_at="2026-11-23 09:31:00", candidates=None, **overrides):
    """一条 screening_results 轻量投影（字段与 ``load_screening_docs`` 对齐）。"""
    doc = {
        "date": day,
        "screened_at": screened_at,
        "result_status": status,
        "result_message": message,
        "candidates": [] if candidates is None else candidates,
    }
    doc.update(overrides)
    return doc


def _view(**overrides):
    """走一遍 ``summarize_screening_status`` 的视图（夹具保证它非 None）。"""
    view = m.summarize_screening_status([_doc(**overrides)])
    assert view is not None, "夹具应当是异常态"
    return view


def _build(**overrides):
    """一份 ``build_report`` 入参（抄自 ``test_audit_contract._build``）。"""
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-14",
        "bars_codes": ["a", "b"],
        "account": {"total_investment": 5893.06, "available_cash": 5582.36,
                    "total_current_value": 0.0},
        "holdings": [],
        "regime": {"regime": "防御"},
        "today": "2026-11-23",
        "budget": 1116.47,
    }
    kwargs.update(overrides)
    return m.build_report(**kwargs)


def _render(**overrides):
    return m.format_report(_build(**overrides))


def _display_width(text: str) -> int:
    """终端显示宽度（与 ``test_audit_staleness`` 同一口径）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _equity_rows():
    """12 行「现金不变」的健康净值序列，避免旁路凭空多出告警。"""
    today = date.today()
    return [{"record_date": (today - timedelta(days=offset)).isoformat(),
             "total_assets": 10000.0, "available_cash": 5000.0,
             "market_value": 5000.0, "holdings_count": 1}
            for offset in range(11, -1, -1)]


@contextlib.contextmanager
def _stubbed(docs=(), *, newest=None, codes=2, account=None, holdings=(),
             regime=None):
    """把 ``main`` 的全部取数 + 影子/净值旁路打桩（一条也不连库）。"""
    account = {"total_investment": 10000.0, "available_cash": 5000.0,
               "total_current_value": 5000.0} if account is None else account
    shadow_mod = mock.Mock()
    shadow_mod.DEFAULT_WINDOWS = (20, 60)
    shadow_mod._compute = mock.Mock(
        return_value={"days": 60, "basket_mean": 1.0, "strategy_ret": 4.0,
                      "excess": 3.0, "invest": 0.65})
    mysql_mod = mock.Mock()
    mysql_mod.get_daily_equity = mock.Mock(return_value=_equity_rows())
    modules = {"backend.scripts.shadow_benchmark": shadow_mod,
               "backend.mysql_db": mysql_mod}
    shim = mock.Mock()
    shim.import_module = mock.Mock(side_effect=lambda name: modules[name])
    stubs = {
        "load_screening_docs": mock.Mock(return_value=list(docs)),
        "load_bars_state": mock.Mock(return_value=(newest, codes)),
        "load_account_state": mock.Mock(return_value=(account, list(holdings))),
        "load_regime": mock.Mock(return_value=regime or {}),
        "summarize_staleness": mock.Mock(return_value=None),
        "load_signal_rows": mock.Mock(return_value=None),
        "load_track_state": mock.Mock(return_value=None),
        "load_pairs": mock.Mock(return_value=([], None)),
        "load_equity_trading_dates": mock.Mock(return_value=None),
    }
    with mock.patch.multiple(m, **stubs), \
            mock.patch.object(m, "importlib", shim, create=True):
        yield


def _run_main(argv):
    """跑 main，收走 stdout/stderr，返回 (rc, out, err)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ── 视图 ───────────────────────────────────────────────────────────────────

class AuditScreeningStatusSummarize(unittest.TestCase):
    """``summarize_screening_status``：只认异常态，只取最新一份。"""

    def test_degraded_latest_returns_view(self):
        # ① 背景里的那一份文档 → 固定键序的视图。
        view = _view()
        self.assertEqual(view, {
            "date": "2026-11-23",
            "status": "degraded",
            "message": DEGRADED_MESSAGE,
            "candidates": 0,
        })
        self.assertEqual(list(view), ["date", "status", "message", "candidates"])

    def test_all_rounds_failed_is_abnormal(self):
        # ② 每一轮都失败也是「零候选无从解释」，不能只报 degraded。
        view = _view(status="all_rounds_failed",
                     message="多轮选股没有获得有效候选（3 轮零候选）")
        self.assertEqual(view["status"], "all_rounds_failed")

    def test_normal_statuses_are_none(self):
        # ③ 流程跑完后的合法结论：正常日一个字段都不多。
        for status in ("ok", "no_candidates", "partial_failed", "disabled"):
            with self.subTest(result_status=status):
                self.assertIsNone(
                    m.summarize_screening_status([_doc(status=status)]))

    def test_no_docs_is_none(self):
        # ④ 没有筛选文档（或形状不对）→ None，且不抛。
        for rows in (None, [], (), "junk", b"junk", 3, {"date": "2026-11-23"}):
            with self.subTest(rows=rows):
                self.assertIsNone(m.summarize_screening_status(rows))

    def test_non_mapping_rows_are_skipped(self):
        # ⑤ 投影列表里混了脏值：只跳过脏行，不丢整份文档。
        rows = ["junk", None, _doc(), 7]
        self.assertEqual(m.summarize_screening_status(rows)["status"], "degraded")

    def test_same_day_prefers_latest_screened_at(self):
        # ⑥ 同一天两份：取 screened_at 较新的那份（两个方向都要钉）。
        older_bad = _doc(screened_at="2026-11-23 09:30:00")
        older_ok = _doc(screened_at="2026-11-23 09:30:00", status="ok")
        newer_ok = _doc(screened_at="2026-11-23 09:40:00", status="ok")
        newer_bad = _doc(screened_at="2026-11-23 09:40:00")
        self.assertIsNone(m.summarize_screening_status([older_bad, newer_ok]))
        self.assertEqual(
            m.summarize_screening_status([older_ok, newer_bad])["status"],
            "degraded")
        # 顺序无关：max 比的是 (date, screened_at) 键，不是列表位置。
        self.assertEqual(
            m.summarize_screening_status([newer_bad, older_ok])["status"],
            "degraded")

    def test_latest_day_wins(self):
        # ⑦ 按 date 降序取最新：后一天恢复正常 → 不报旧异常。
        old_bad = _doc(day="2026-11-22", screened_at="2026-11-22 09:31:00")
        new_ok = _doc(day="2026-11-23", screened_at="2026-11-23 09:31:00",
                      status="no_candidates")
        new_bad = _doc(day="2026-11-23", screened_at="2026-11-23 09:31:00")
        self.assertIsNone(m.summarize_screening_status([old_bad, new_ok]))
        self.assertIsNone(m.summarize_screening_status([new_ok, old_bad]))
        view = m.summarize_screening_status([old_bad, new_bad])
        self.assertEqual(view["date"], "2026-11-23")

    def test_missing_message_is_empty_string(self):
        # ⑧ 老文档 / 降级路径没写 message：视图仍成立，原因留空。
        for message in (None, "", "   ", 123):
            with self.subTest(message=message):
                self.assertEqual(_view(message=message)["message"], "")

    def test_candidates_count_only_mappings(self):
        # ⑨ 与 summarize_screening 同口径：只数 Mapping 条目。
        view = _view(candidates=[_cand(), _cand("000001"), "junk", None])
        self.assertEqual(view["candidates"], 2)

    def test_date_falls_back_to_screened_at(self):
        # ⑩ date 缺失的老文档用 screened_at 的日期，不因此丢掉异常态。
        doc = _doc(screened_at="2026-11-21 09:31:00")
        doc.pop("date")
        view = m.summarize_screening_status([doc])
        self.assertEqual(view["date"], "2026-11-21")

    def test_undated_doc_never_beats_a_dated_one(self):
        # ⑪ 读不出日期的文档排最后，不抢「最新」。
        undated = _doc(day=None, screened_at=None, status="ok")
        self.assertEqual(
            m.summarize_screening_status([undated, _doc()])["date"], "2026-11-23")


# ── 渲染 ───────────────────────────────────────────────────────────────────

class AuditScreeningStatusLine(unittest.TestCase):
    """``screening_status_line``：精确文本、缺段、显示列宽。"""

    def test_exact_text(self):
        # ⑫ 线上读数 → 逐字节精确的一行（全角括号 / 全角竖线）。
        self.assertEqual(m.screening_status_line({"screening_status": _view()}),
                         EXPECTED_LINE)

    def test_all_rounds_failed_label(self):
        view = _view(status="all_rounds_failed", message="3 轮零候选")
        self.assertEqual(
            m.screening_status_line({"screening_status": view}),
            "选股：2026-11-23 选股失败（3 轮零候选｜候选 0）")

    def test_missing_message_omits_parentheses(self):
        # ⑬ message 为空：只留状态与候选数，不印空括号。
        view = _view(message=None)
        self.assertEqual(m.screening_status_line({"screening_status": view}),
                         "选股：2026-11-23 行情异常（候选 0）")

    def test_missing_view_is_empty(self):
        for report in (None, {}, {"screening_status": None},
                       {"screening_status": "junk"}, {"screening_status": {}}):
            with self.subTest(report=report):
                self.assertEqual(m.screening_status_line(report), "")

    def test_unknown_status_falls_back_to_generic_label(self):
        # ⑭ 将来新增异常态但忘了加标签：不把英文码直接印给用户。
        report = {"screening_status": {"date": "2026-11-23",
                                       "status": "mystery", "candidates": 3}}
        self.assertEqual(m.screening_status_line(report),
                         "选股：2026-11-23 异常（候选 3）")

    def test_width_is_measured_in_display_columns(self):
        # ⑮ 长 message：字符数与显示列都 <= 100，且截断用 … 收尾。
        view = _view(message="行情源" * 60)
        line = m.screening_status_line({"screening_status": view})
        self.assertLessEqual(len(line), m.LINE_WIDTH)
        self.assertLessEqual(_display_width(line), m.LINE_WIDTH)
        self.assertTrue(line.endswith("…"))

    def test_sample_line_fits_in_terminal(self):
        # 示例行 46 字符 / 76 列：终端里不折行。
        self.assertEqual(len(EXPECTED_LINE), 46)
        self.assertLessEqual(_display_width(EXPECTED_LINE), 100)


# ── 键位与告警 ─────────────────────────────────────────────────────────────

class AuditScreeningStatusBuildReport(unittest.TestCase):
    """``build_report``：异常态才挂键、永远最后、同时进 warnings。"""

    def test_key_is_appended_last(self):
        # ⑯ 即使 pairs / staleness 都在，新键仍排最后。
        report = _build(screening_docs=[_doc()],
                        pairs={"n": 3, "comparable": 0},
                        staleness={"symbols": 777, "stale_count": 0,
                                   "stale_ratio": 0.0,
                                   "last_trading_day": "2026-11-23",
                                   "oldest_day": ""})
        keys = list(report)
        self.assertEqual(keys[:8], CONTRACT_KEYS)
        self.assertEqual(keys[-1], "screening_status")
        self.assertLess(keys.index("staleness"), keys.index("screening_status"))

    def test_payload_is_the_view(self):
        report = _build(screening_docs=[_doc()])
        self.assertEqual(report["screening_status"], _view())

    def test_warning_is_added_in_order(self):
        # ⑰ 异常态同时进 warnings（rc 由它顶成 1）；位置紧跟在「没可执行买点」后。
        report = _build(screening_docs=[_doc()])
        self.assertEqual(report["warnings"], [
            "日线过期 9 天",
            "最近 1 天没有可执行买点",
            EXPECTED_WARNING,
            "空仓",
        ])

    def test_normal_status_adds_neither_key_nor_warning(self):
        # ⑱ ok / no_candidates：无键、无告警、文本逐字节等于「显式关掉视图」。
        for status in ("ok", "no_candidates", "partial_failed"):
            with self.subTest(result_status=status):
                doc = _doc(status=status)
                report = _build(screening_docs=[doc])
                quiet = _build(screening_docs=[doc], screening_status_rows=[])
                self.assertNotIn("screening_status", report)
                self.assertEqual(list(report), CONTRACT_KEYS)
                self.assertEqual(report["warnings"], quiet["warnings"])
                self.assertFalse(
                    any(w.startswith("选股异常") for w in report["warnings"]))
                self.assertEqual(m.format_report(report),
                                 m.format_report(quiet))

    def test_no_docs_adds_no_key(self):
        # ⑲ 没有筛选文档：不挂键、不抛、既有输出不变。
        report = _build()
        self.assertNotIn("screening_status", report)
        self.assertEqual(list(report), CONTRACT_KEYS)

    def test_injectable_rows_override_the_loaded_docs(self):
        # ⑳ 取数可注入：显式给行时不再看 screening_docs（反之亦然）。
        injected = _build(screening_docs=[],
                          screening_status_rows=[_doc()])
        self.assertEqual(injected["screening_status"]["status"], "degraded")
        suppressed = _build(screening_docs=[_doc()],
                            screening_status_rows=[])
        self.assertNotIn("screening_status", suppressed)


# ── 报表 ───────────────────────────────────────────────────────────────────

class AuditScreeningStatusFormat(unittest.TestCase):
    """``format_report``：该行紧跟「可执行」，正常日一个字都不多。"""

    def test_line_sits_right_after_executable(self):
        # ㉑ 它解释的是上一行「现状 0 天」：插在「可执行」与「账户」之间。
        lines = m.format_report(_build(screening_docs=[_doc()])).splitlines()
        index = lines.index(EXPECTED_LINE)
        self.assertTrue(lines[index - 1].startswith("可执行"))
        self.assertTrue(lines[index + 1].startswith("账户"))

    def test_normal_day_has_no_line(self):
        text = _render(screening_docs=[_doc(status="no_candidates")])
        self.assertNotIn("选股：", text)
        self.assertNotIn("选股异常", text)

    def test_normal_day_text_is_byte_identical(self):
        doc = _doc(status="ok")
        self.assertEqual(_render(screening_docs=[doc]),
                         _render(screening_docs=[doc], screening_status_rows=[]))

    def test_report_lines_stay_within_display_width(self):
        # ㉒ 脏 message 也不能把报表撑出 100 列。
        report = _build(screening_docs=[_doc(message="行情源" * 60)])
        for line in m.format_report(report).splitlines():
            self.assertLessEqual(_display_width(line), m.LINE_WIDTH, line)
            self.assertLessEqual(len(line), m.LINE_WIDTH, line)


# ── CLI / --json ───────────────────────────────────────────────────────────

class AuditScreeningStatusJson(unittest.TestCase):
    """``main --json``：键出现、可解析；JSON 的键序由既有的 sort_keys 决定。"""

    def test_json_contains_screening_status(self):
        # ㉓ --json 端到端：异常态既在 payload 里，也把 rc 顶成 1。
        with _stubbed(docs=[_doc()], newest="2026-11-23",
                      regime={"regime": "防御"}):
            rc, out, err = _run_main(["--json"])
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["screening_status"], _view())
        self.assertIn('"screening_status"', out)
        self.assertTrue(any(w.startswith("选股异常")
                            for w in payload["warnings"]))

    def test_json_report_order_puts_it_last(self):
        # ㉔ report dict 的插入序（--json 序列化前的契约）里它是最后一个键。
        report = _build(screening_docs=[_doc()])
        self.assertEqual(list(report)[-1], "screening_status")

    def test_json_normal_day_has_no_key(self):
        with _stubbed(docs=[_doc(status="no_candidates")],
                      newest="2026-11-23"):
            rc, out, _ = _run_main(["--json"])
        self.assertEqual(rc, 1)             # 仍会因「没有可执行买点 / 空仓」告警
        self.assertNotIn("screening_status", json.loads(out))


# ── 取数投影 ───────────────────────────────────────────────────────────────

class AuditScreeningStatusLoader(unittest.TestCase):
    """``load_screening_docs`` 的投影必须带上 ``result_message``。"""

    def test_projection_requests_result_message(self):
        # ㉕ 投影漏了 result_message，视图就只能报英文码 —— 这里钉住取数契约。
        fake_db = types.ModuleType("backend.db")
        collection = mock.Mock()
        cursor = mock.Mock()
        cursor.sort.return_value = [{"date": "2026-11-23",
                                     "result_status": "degraded",
                                     "result_message": DEGRADED_MESSAGE}]
        collection.find.return_value = cursor
        fake_db.get_db = mock.Mock(return_value={"screening_results": collection})
        with mock.patch.dict(sys.modules, {"backend.db": fake_db}):
            rows = m.load_screening_docs(days=7, today=date(2026, 11, 23))
        projection = collection.find.call_args[0][1]
        self.assertEqual(projection.get("result_message"), 1)
        self.assertEqual(projection.get("result_status"), 1)
        self.assertEqual(rows[0]["result_message"], DEGRADED_MESSAGE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
