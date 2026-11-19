"""``backend.scripts.context_ab`` 的单测。

约束（重要）
------------
* **不连 Mongo / MySQL，不读真实 ``data/quant.db``**：``storage.list_signals`` 一律
  用 ``mock.patch.object`` 打桩。``backend/tests/__init__.py`` 已经把
  ``QUANT_DB_PATH`` 指到临时目录，这里再打桩是双保险。
* 引擎函数两种调法都覆盖：

  - ``ContextAbCli*Test``：整只打桩 ``rt._engine``，验证窗口裁剪、参数透传、
    输出形状和各条错误路径——这些**不该**依赖引擎是否写完，所以假引擎按契约实现；
  - ``ContextAbCliRealEngineTest``：真调 ``backend.engine.context_ab``，把 diffs
    从真实 ``summarize`` / ``format_report`` 灌一遍。引擎文件此刻还不存在时整类
    ``skip``（并行 worker 未完成；不为让 import 成功去创建那个文件）。

* 类名统一 ``ContextAbCli`` 前缀：``test_suite_integrity`` 要求 TestCase 类名全仓唯一。
"""
import contextlib
import io
import json
import unittest
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from unittest import mock

from backend import storage
from backend.scripts import context_ab as rt

#: 固定时钟：整条流程只采样一次，断言 generated_at 时逐字节可复现。
FIXED_NOW = datetime(2026, 11, 19, 18, 30, 0, tzinfo=rt.SHANGHAI)

#: 假引擎 / 真引擎共用的两点 diffs（字段与引擎契约一致）。
DIFFS = [
    {"day": "2026-11-19", "n_on": 12, "n_off": 11,
     "on_share": 58.3, "off_share": 54.5, "diff": 3.8},
    {"day": "2026-11-18", "n_on": 9, "n_off": 10,
     "on_share": 55.6, "off_share": 60.0, "diff": -4.4},
]


# ── 夹具 ────────────────────────────────────────────────────────────────────

def _day_list(count, *, end="2026-11-19"):
    """截止 ``end`` 的连续自然日（升序），用来造跨多天的信号行。"""
    last = date.fromisoformat(end)
    return [(last - timedelta(days=offset)).isoformat()
            for offset in range(count - 1, -1, -1)]


def _row(day, *, code="600000", action="持有", raw_action="持有",
         market_context=True, row_id=1):
    """一条贴近 ``signals`` 表形状的信号行（``created_at`` 是 TEXT）。"""
    return {
        "id": row_id,
        "stock_code": code,
        "action": action,
        "raw_action": raw_action,
        "created_at": f"{day} 08:52:00",
        "mode": "fast",
        "market_context": market_context,
    }


def _rows(days, *, per_day=1):
    """按天展开信号行（同一天多行时换代码，模拟真实候选批次）。"""
    rows = []
    for day in days:
        for index in range(per_day):
            rows.append(_row(day, code=f"{600000 + index}", row_id=len(rows) + 1))
    return rows


class _FakeEngine:
    """按契约实现的假引擎：记录每次调用，返回预设的 diffs / 汇总 / 版面。

    ``missing`` 里的入口会被设成 ``None``（模拟引擎只写了一半），用来验证
    ``_require_engine`` 的报错；``*_error`` 用来验证异常都转成 rc=1。
    """

    def __init__(self, *, diffs=None, skipped_days=0, summary=None,
                 text="上下文 A/B 报告正文", missing=(), diff_result=None,
                 summarize_error=None, format_error=None):
        self.diffs = list(DIFFS if diffs is None else diffs)
        self.skipped_days = skipped_days
        self.summary = ({"ready_days": 22, "on_days": 26, "off_days": 26}
                        if summary is None else summary)
        self.text = text
        self.diff_result = diff_result
        self.summarize_error = summarize_error
        self.format_error = format_error
        self.diff_calls = []
        self.summarize_calls = []
        self.format_calls = []
        for name in missing:
            setattr(self, name, None)

    def _diff(self, metric, rows, field):
        self.diff_calls.append(
            {"metric": metric, "rows": list(rows), "field": field})
        if self.diff_result is not None:
            return self.diff_result
        return self.diffs, self.skipped_days

    def hold_share_diff(self, rows, *, field="action"):
        return self._diff("hold", rows, field)

    def buy_share_diff(self, rows, *, field="action"):
        return self._diff("buy", rows, field)

    def summarize(self, diffs, skipped_days, **kwargs):
        self.summarize_calls.append(
            {"diffs": list(diffs), "skipped_days": skipped_days,
             "kwargs": kwargs})
        if self.summarize_error is not None:
            raise self.summarize_error
        # 非 Mapping 原样返回：CLI 的「没返回字典」分支要能看见它
        if not isinstance(self.summary, Mapping):
            return self.summary
        return dict(self.summary)

    def format_report(self, diffs, summary):
        self.format_calls.append({"diffs": diffs, "summary": summary})
        if self.format_error is not None:
            raise self.format_error
        return self.text


def _invoke(argv, *, rows=(), engine=None, engine_error=None, load_error=None,
            now=FIXED_NOW, now_callable=None, seen=None):
    """跑一次 ``rt.main``：打桩取数 / 引擎 / 时钟，收集 ``(rc, stdout, stderr)``。"""
    seen = {} if seen is None else seen
    engine = _FakeEngine() if engine is None else engine
    clock = now_callable if now_callable is not None else (lambda: now)

    def _engine_hook():
        seen["engine_calls"] = seen.get("engine_calls", 0) + 1
        if engine_error is not None:
            raise engine_error
        return engine

    def _list_signals(limit=100, **kwargs):
        seen["limit"] = limit
        seen["list_calls"] = seen.get("list_calls", 0) + 1
        seen["list_kwargs"] = kwargs
        if load_error is not None:
            raise load_error
        return list(rows)

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(storage, "list_signals", _list_signals), \
            mock.patch.object(rt, "_engine", _engine_hook), \
            mock.patch.object(rt, "_now", clock), \
            contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = rt.main(list(argv))
    return code, out.getvalue(), err.getvalue()


# ── 参数解析 / 退出码 2 ────────────────────────────────────────────────────

class ContextAbCliParserTest(unittest.TestCase):
    """参数解析：默认值、--help、各种 rc=2 都不读库、不碰引擎。"""

    def test_defaults(self):
        args = rt.build_parser().parse_args([])
        self.assertEqual(args.days, 30)
        self.assertEqual(args.metric, "hold")
        self.assertEqual(args.field, "action")
        self.assertFalse(args.json)

    def test_days_one_is_accepted(self):
        code, out, err = _invoke(["--days", "1"], rows=_rows(_day_list(3)))
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())

    def test_help_exits_zero(self):
        code, out, err = _invoke(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("context_ab", out)
        self.assertIn("--metric", out)
        self.assertEqual(err, "")

    def test_days_zero_exits_two_without_reading_storage(self):
        seen = {}
        code, out, err = _invoke(["--days", "0"], seen=seen)
        self.assertEqual(code, 2)
        self.assertIn("--days", err)
        self.assertIn("用法错误", err)
        self.assertEqual(out, "")
        self.assertNotIn("list_calls", seen)
        self.assertNotIn("engine_calls", seen)

    def test_days_negative_exits_two(self):
        code, _, err = _invoke(["--days", "-5"])
        self.assertEqual(code, 2)
        self.assertIn("--days", err)

    def test_days_not_a_number_exits_two(self):
        code, out, err = _invoke(["--days", "abc"])
        self.assertEqual(code, 2)
        self.assertIn("--days", err)
        self.assertIn("invalid int", err)
        self.assertEqual(out, "")

    def test_unknown_metric_exits_two(self):
        code, _, err = _invoke(["--metric", "volume"])
        self.assertEqual(code, 2)
        self.assertIn("--metric", err)

    def test_unknown_field_exits_two(self):
        code, _, err = _invoke(["--field", "arm"])
        self.assertEqual(code, 2)
        self.assertIn("--field", err)

    def test_unknown_flag_exits_two(self):
        code, _, err = _invoke(["--nope"])
        self.assertEqual(code, 2)
        self.assertIn("--nope", err)

    def test_usage_line_goes_to_stderr(self):
        _, out, err = _invoke(["--days", "0"])
        self.assertEqual(out, "")
        self.assertIn("usage:", err)


# ── 窗口裁剪 / 取数条数 ────────────────────────────────────────────────────

class ContextAbCliWindowTest(unittest.TestCase):
    """只保留最近 N 个**有信号的自然日**；扫描条数 ``max(500, days*40)``。"""

    def test_default_limit_is_30_days_times_40(self):
        seen = {}
        code, _, err = _invoke([], seen=seen)
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["list_calls"], 1)
        self.assertEqual(seen["limit"], 1200)

    def test_limit_has_500_floor(self):
        for days, expected in (("3", 500), ("10", 500), ("12", 500),
                               ("13", 520), ("40", 1600)):
            seen = {}
            code, _, err = _invoke(["--days", days], seen=seen)
            self.assertEqual(code, 0, err)
            self.assertEqual(seen["limit"], expected, days)

    def test_default_window_keeps_last_thirty_signal_days(self):
        days = _day_list(35)
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=_rows(days), engine=engine)
        self.assertEqual(code, 0, err)
        kept = {row["created_at"][:10] for row in engine.diff_calls[0]["rows"]}
        self.assertEqual(len(kept), 30)
        self.assertEqual(kept, set(days[-30:]))

    def test_narrow_window_keeps_latest_distinct_days(self):
        days = ["2026-11-01", "2026-11-02", "2026-11-05",
                "2026-11-09", "2026-11-18", "2026-11-19"]
        engine = _FakeEngine()
        code, _, err = _invoke(["--days", "5"], rows=_rows(days), engine=engine)
        self.assertEqual(code, 0, err)
        kept = {row["created_at"][:10] for row in engine.diff_calls[0]["rows"]}
        self.assertEqual(kept, set(days[-5:]))

    def test_window_counts_distinct_days_not_rows(self):
        # 同一天 30 行，--days 2 只按「2 个自然日」算，不是「2 行」。
        rows = _rows(_day_list(4), per_day=30)
        engine = _FakeEngine()
        code, _, err = _invoke(["--days", "2"], rows=rows, engine=engine)
        self.assertEqual(code, 0, err)
        kept = engine.diff_calls[0]["rows"]
        self.assertEqual(len(kept), 60)
        self.assertEqual({row["created_at"][:10] for row in kept},
                         set(_day_list(4)[-2:]))

    def test_rows_without_usable_day_are_dropped(self):
        rows = [
            _row("2026-11-19"),
            {"id": 2, "created_at": ""},
            {"id": 3, "created_at": None},
            {"id": 4},
            {"id": 5, "created_at": "not-a-date"},
            "不是字典",
            None,
        ]
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=rows, engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(engine.diff_calls[0]["rows"]), 1)

    def test_kept_rows_stay_in_input_order(self):
        days = ["2026-11-19", "2026-11-18", "2026-11-17"]
        rows = _rows(days)
        engine = _FakeEngine()
        code, _, err = _invoke(["--days", "2"], rows=rows, engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual([row["created_at"][:10]
                          for row in engine.diff_calls[0]["rows"]],
                         ["2026-11-19", "2026-11-18"])

    def test_rows_passed_to_engine_carry_day(self):
        # signals 行只有 created_at；引擎按 row["day"] 分组，CLI 必须补上。
        days = _day_list(3)
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=_rows(days), engine=engine)
        self.assertEqual(code, 0, err)
        passed = engine.diff_calls[0]["rows"]
        self.assertEqual([row["day"] for row in passed], days)
        self.assertEqual({row["created_at"][:10] for row in passed}, set(days))

    def test_engine_rows_copy_does_not_mutate_input(self):
        rows = _rows(_day_list(2))
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=rows, engine=engine)
        self.assertEqual(code, 0, err)
        self.assertNotIn("day", rows[0])

    def test_rows_with_day_only_are_kept(self):
        rows = [{"id": 1, "day": "2026-11-19", "market_context": True,
                 "action": "持有"},
                {"id": 2, "day": "2026-11-18", "market_context": False,
                 "action": "买入"}]
        engine = _FakeEngine()
        code, _, err = _invoke(["--days", "1"], rows=rows, engine=engine)
        self.assertEqual(code, 0, err)
        passed = engine.diff_calls[0]["rows"]
        self.assertEqual([row["day"] for row in passed], ["2026-11-19"])


        seen = {}
        code, out, err = _invoke([], rows=[], engine_error=RuntimeError("不该 import"),
                                 seen=seen)
        self.assertEqual(code, 0, err)
        self.assertIn(rt.EMPTY_TEXT, out)
        self.assertNotIn("engine_calls", seen)
        self.assertEqual(seen["limit"], 1200)

    def test_rows_all_undated_never_import_engine(self):
        rows = [{"id": 1, "created_at": "???"}, {"id": 2}]
        seen = {}
        code, out, err = _invoke([], rows=rows,
                                 engine_error=RuntimeError("不该 import"), seen=seen)
        self.assertEqual(code, 0, err)
        self.assertIn(rt.EMPTY_TEXT, out)
        self.assertNotIn("engine_calls", seen)


# ── 口径 / 字段透传 / 引擎调用参数 ─────────────────────────────────────────

class ContextAbCliMetricFieldTest(unittest.TestCase):
    """``--metric`` 选函数、``--field`` 透传、diffs / skipped_days 原样交接。"""

    def test_default_uses_hold(self):
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual([call["metric"] for call in engine.diff_calls], ["hold"])
        self.assertEqual(engine.diff_calls[0]["field"], "action")

    def test_metric_buy_uses_buy(self):
        engine = _FakeEngine()
        code, _, err = _invoke(["--metric", "buy"], rows=_rows(_day_list(3)),
                               engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual([call["metric"] for call in engine.diff_calls], ["buy"])
        self.assertEqual(engine.format_calls[0]["summary"]["metric"], "buy")

    def test_field_raw_action_is_forwarded(self):
        engine = _FakeEngine()
        code, _, err = _invoke(["--field", "raw_action"], rows=_rows(_day_list(3)),
                               engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(engine.diff_calls[0]["field"], "raw_action")

    def test_summarize_receives_diffs_and_skipped_days(self):
        engine = _FakeEngine(skipped_days=4)
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(engine.summarize_calls), 1)
        call = engine.summarize_calls[0]
        self.assertEqual(call["diffs"], DIFFS)
        self.assertEqual(call["skipped_days"], 4)

    def test_format_report_receives_diffs_and_summary(self):
        engine = _FakeEngine()
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0, err)
        call = engine.format_calls[0]
        self.assertEqual(call["diffs"], DIFFS)
        self.assertEqual(call["summary"]["ready_days"], 22)
        self.assertEqual(call["summary"]["metric"], "hold")

    def test_only_selected_diff_function_is_required(self):
        # 引擎还没写 buy_share_diff 时，--metric hold 仍应能跑。
        engine = _FakeEngine(missing=("buy_share_diff",))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(engine.diff_calls), 1)

    def test_missing_selected_diff_function_exits_one(self):
        engine = _FakeEngine(missing=("hold_share_diff",))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("hold_share_diff", err)
        self.assertEqual(engine.diff_calls, [])


# ── 文本输出 ───────────────────────────────────────────────────────────────

class ContextAbCliTextTest(unittest.TestCase):
    """默认模式：正文来自引擎的 ``format_report``，CLI 只负责透传。"""

    def test_text_comes_from_format_report(self):
        engine = _FakeEngine(text="日期        持有差\n2026-11-19  +3.8")
        code, out, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), engine.text)
        self.assertEqual(err, "")

    def test_text_keeps_blank_lines(self):
        engine = _FakeEngine(text="头\n\n尾\n")
        code, out, _ = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(out, "头\n\n尾\n")

    def test_empty_diffs_prints_hint_and_skips_report(self):
        engine = _FakeEngine(diffs=[])
        code, out, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0)
        self.assertIn(rt.EMPTY_TEXT, out)
        self.assertEqual(engine.format_calls, [])
        self.assertEqual(engine.summarize_calls, [])

    def test_empty_diffs_hint_echoes_window_and_metric(self):
        engine = _FakeEngine(diffs=[])
        code, out, _ = _invoke(["--days", "7", "--metric", "buy"],
                               rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("最近 7 个有信号的自然日", out)
        self.assertIn("买入占比", out)

    def test_success_has_no_empty_hint(self):
        code, out, _ = _invoke([], rows=_rows(_day_list(3)))
        self.assertEqual(code, 0)
        self.assertNotIn(rt.EMPTY_TEXT, out)

    def test_diffs_empty_is_not_an_error(self):
        engine = _FakeEngine(diffs=[])
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")


# ── JSON 输出 ──────────────────────────────────────────────────────────────

class ContextAbCliJsonTest(unittest.TestCase):
    """``--json``：键序固定、points 原样、summary 补 metric、stdout 纯 JSON。"""

    def _payload(self, argv=(), **kwargs):
        seen = {}
        code, out, err = _invoke(["--json", *argv], seen=seen, **kwargs)
        self.assertEqual(code, 0, err)
        return json.loads(out), out, seen

    def test_key_order_is_fixed(self):
        payload, _, _ = self._payload(rows=_rows(_day_list(3)))
        self.assertEqual(list(payload),
                         ["generated_at", "days", "metric", "field",
                          "summary", "points"])

    def test_generated_at_is_beijing_seconds(self):
        payload, _, _ = self._payload(rows=_rows(_day_list(3)))
        self.assertEqual(payload["generated_at"], "2026-11-19T18:30:00+08:00")

    def test_clock_is_sampled_once(self):
        clock = mock.Mock(return_value=FIXED_NOW)
        payload, _, _ = self._payload(rows=_rows(_day_list(4)),
                                      now_callable=clock)
        self.assertEqual(clock.call_count, 1)
        self.assertEqual(payload["generated_at"], "2026-11-19T18:30:00+08:00")

    def test_window_metric_field_are_echoed(self):
        payload, _, seen = self._payload(
            ["--days", "6", "--metric", "buy", "--field", "raw_action"],
            rows=_rows(_day_list(3)))
        self.assertEqual(payload["days"], 6)
        self.assertEqual(payload["metric"], "buy")
        self.assertEqual(payload["field"], "raw_action")
        self.assertEqual(seen["limit"], 500)

    def test_points_are_diffs_verbatim(self):
        payload, _, _ = self._payload(rows=_rows(_day_list(3)))
        self.assertEqual(payload["points"], DIFFS)

    def test_summary_is_engine_summary_plus_metric(self):
        engine = _FakeEngine(summary={"ready_days": 22, "mean_diff": 1.25})
        payload, _, _ = self._payload(rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(payload["summary"],
                         {"ready_days": 22, "mean_diff": 1.25, "metric": "hold"})

    def test_summary_metric_follows_flag(self):
        engine = _FakeEngine(summary={})
        payload, _, _ = self._payload(["--metric", "buy"],
                                      rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(payload["summary"], {"metric": "buy"})

    def test_stdout_is_pure_json(self):
        _, out, err = _invoke(["--json"], rows=_rows(_day_list(3)))
        self.assertEqual(err, "")
        self.assertNotIn(rt.EMPTY_TEXT, out)
        json.loads(out)          # 整段就是合法 JSON，没有前置提示行

    def test_empty_data_still_returns_full_skeleton(self):
        payload, out, _ = self._payload(rows=[], engine_error=RuntimeError("不该 import"))
        self.assertEqual(list(payload),
                         ["generated_at", "days", "metric", "field",
                          "summary", "points"])
        self.assertEqual(payload["points"], [])
        # 「没数据」不能把汇总的键也吃掉：下游按 summary["days"] 读会 KeyError
        self.assertEqual(list(payload["summary"]),
                         ["metric", "days", "skipped_days", "mean_diff",
                          "ci_low", "ci_high", "positive_days", "ready",
                          "verdict"])
        self.assertEqual(payload["summary"]["days"], 0)
        self.assertFalse(payload["summary"]["ready"])
        self.assertIn("样本不足", payload["summary"]["verdict"])
        self.assertEqual(payload["generated_at"], "2026-11-19T18:30:00+08:00")
        json.loads(out)

    def test_empty_report_prefers_engine_summary_schema(self):
        engine = _FakeEngine(diffs=[], summary={"days": 0, "ready": False,
                                               "verdict": "引擎口径"})
        payload, _, _ = self._payload(["--json"], rows=_rows(_day_list(3)),
                                      engine=engine)
        self.assertEqual(payload["summary"],
                         {"days": 0, "ready": False, "verdict": "引擎口径",
                          "metric": "hold"})
        self.assertEqual(engine.summarize_calls[0]["diffs"], [])

    def test_empty_data_hint_goes_to_stderr(self):
        code, out, err = _invoke(["--json"], rows=[])
        self.assertEqual(code, 0)
        self.assertIn(rt.EMPTY_TEXT, err)
        self.assertNotIn(rt.EMPTY_TEXT, out)

    def test_empty_diffs_writes_empty_points(self):
        engine = _FakeEngine(diffs=[])
        payload, _, _ = self._payload(rows=_rows(_day_list(3)), engine=engine)
        self.assertEqual(payload["points"], [])


# ── 错误路径（rc=1，stderr 一行原因，不抛栈） ─────────────────────────────

class ContextAbCliErrorTest(unittest.TestCase):
    """读数据 / 引擎 / 计算 / 汇总 / 渲染 / 序列化失败：rc=1，stderr 说明原因。"""

    def assert_failure(self, code, err, *needles):
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("上下文 A/B：", err)
        for needle in needles:
            self.assertIn(needle, err)

    def test_storage_error_exits_one(self):
        engine = _FakeEngine()
        code, out, err = _invoke([], load_error=RuntimeError("database is locked"),
                                 engine=engine)
        self.assert_failure(code, err, "读取信号失败", "database is locked")
        self.assertEqual(out, "")
        self.assertEqual(engine.diff_calls, [])

    def test_engine_import_error_exits_one(self):
        code, out, err = _invoke([], rows=_rows(_day_list(3)),
                                 engine_error=ImportError("No module named context_ab"))
        self.assert_failure(code, err, "引擎模块不可用", "context_ab")
        self.assertEqual(out, "")

    def test_missing_engine_entry_exits_one(self):
        engine = _FakeEngine(missing=("summarize",))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "引擎缺少", "summarize")

    def test_diff_error_exits_one(self):
        engine = _FakeEngine()
        engine.hold_share_diff = mock.Mock(side_effect=ValueError("行里没有 action"))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "计算 A/B 差异失败", "行里没有 action")

    def test_diff_result_shape_error_exits_one(self):
        engine = _FakeEngine(diff_result=("a", "b", "c"))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "计算 A/B 差异失败", "二元组")

    def test_diff_result_non_list_diffs_exits_one(self):
        engine = _FakeEngine(diff_result=("不是列表", 0))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "计算 A/B 差异失败", "diffs 不是列表")

    def test_summarize_error_exits_one(self):
        engine = _FakeEngine(summarize_error=ValueError("样本不足"))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "汇总失败", "样本不足")

    def test_summarize_non_mapping_exits_one(self):
        engine = _FakeEngine(summary=["不是字典"])
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "汇总失败", "字典")

    def test_format_error_exits_one(self):
        engine = _FakeEngine(format_error=ValueError("版面炸了"))
        code, _, err = _invoke([], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "渲染报告失败", "版面炸了")

    def test_json_serialization_error_exits_one(self):
        engine = _FakeEngine(summary={"bad": object()})
        code, _, err = _invoke(["--json"], rows=_rows(_day_list(3)), engine=engine)
        self.assert_failure(code, err, "JSON 序列化失败")

    def test_error_path_does_not_break_streams(self):
        # 异常信息里带中文：重定向到 StringIO 时也必须完整落盘（不被编码吞掉）。
        code, _, err = _invoke([], load_error=RuntimeError("连接被重置：远端关闭"))
        self.assert_failure(code, err, "连接被重置：远端关闭")


# ── 真调引擎（引擎没落地时整类 skip） ─────────────────────────────────────

def _load_real_engine():
    """尝试 import 并行 worker 的引擎；不存在 / 还没写全就返回 None。"""
    try:
        from backend.engine import context_ab
    except Exception:            # noqa: BLE001 - ImportError / 语法错误都算「没落地」
        return None
    return context_ab


_REAL_ENGINE = _load_real_engine()


def _real_diffs(count=26, *, end="2026-11-19"):
    """给真 ``summarize`` / ``format_report`` 的 diffs（字段按引擎契约）。"""
    diffs = []
    for index, day in enumerate(_day_list(count, end=end)):
        on_share = round(52.0 + (index % 5) * 1.7, 1)
        off_share = round(54.0 + (index % 3) * 1.1, 1)
        diffs.append({
            "day": day,
            "n_on": 10 + index % 4,
            "n_off": 9 + index % 3,
            "on_share": on_share,
            "off_share": off_share,
            "diff": round(on_share - off_share, 1),
        })
    return diffs


@unittest.skipIf(_REAL_ENGINE is None,
                 "backend/engine/context_ab.py 还没落地（并行 worker 未完成）")
class ContextAbCliRealEngineTest(unittest.TestCase):
    """真调引擎：diffs 灌进真的 ``summarize`` / ``format_report``。

    只把 ``*_share_diff`` 打桩（它的分臂口径归引擎自己的测试，且需要真实
    ``market_context`` 分布）；``summarize`` / ``format_report`` 在需要抓参数时
    用 spy 包一层，其余用例直接调真的。
    """

    def _engine(self):
        return _REAL_ENGINE

    def test_text_report_is_real_format_report_output(self):
        engine = self._engine()
        diffs = _real_diffs()
        calls = {}
        real_summarize, real_format = engine.summarize, engine.format_report

        def summarize(diffs_arg, skipped_days, *args, **kwargs):
            summary = real_summarize(diffs_arg, skipped_days, *args, **kwargs)
            calls["summary"] = summary
            calls["summarize_args"] = (list(diffs_arg), skipped_days)
            return summary

        def format_report(diffs_arg, summary):
            text = real_format(diffs_arg, summary)
            calls["text"] = text
            calls["format_summary"] = summary
            return text

        with mock.patch.object(engine, "hold_share_diff",
                               return_value=(diffs, 3)), \
                mock.patch.object(engine, "summarize", summarize), \
                mock.patch.object(engine, "format_report", format_report):
            code, out, err = _invoke([], rows=_rows(_day_list(len(diffs))),
                                     engine=engine)

        self.assertEqual(code, 0, err)
        self.assertEqual(calls["summarize_args"], (diffs, 3))
        self.assertTrue(calls["text"].strip())
        self.assertEqual(out.strip(), calls["text"].strip())
        # CLI 补的 metric 会进版面（引擎按它选「持有占比 / 买入占比」标题）
        self.assertEqual(calls["format_summary"],
                         {**calls["summary"], "metric": "hold"})

    def test_real_summarize_and_json_points_roundtrip(self):
        engine = self._engine()
        diffs = _real_diffs()
        captured = {}
        real_summarize = engine.summarize

        def summarize(diffs_arg, skipped_days, *args, **kwargs):
            summary = real_summarize(diffs_arg, skipped_days, *args, **kwargs)
            captured["summary"] = summary
            return summary

        with mock.patch.object(engine, "hold_share_diff",
                               return_value=(diffs, 2)), \
                mock.patch.object(engine, "summarize", summarize):
            code, out, err = _invoke(["--json"],
                                     rows=_rows(_day_list(len(diffs))),
                                     engine=engine)

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["points"], diffs)
        self.assertEqual(payload["summary"]["metric"], "hold")
        self.assertEqual(set(payload["summary"]),
                         set(captured["summary"]) | {"metric"})

    def test_real_engine_gets_ready_days_so_hint_says_twenty(self):
        """正式读数是 20 天：`ready_days` 必须传 READY_DAYS，否则提示写成 10 天。"""
        engine = self._engine()
        self.assertEqual(engine.READY_DAYS, 20)
        captured = {}
        real_summarize = engine.summarize

        def summarize(diffs_arg, skipped_days, *args, **kwargs):
            summary = real_summarize(diffs_arg, skipped_days, *args, **kwargs)
            captured["kwargs"] = kwargs
            captured["summary"] = summary
            return summary

        with mock.patch.object(engine, "hold_share_diff",
                               return_value=([], 0)), \
                mock.patch.object(engine, "summarize", summarize):
            code, out, err = _invoke(["--json"], rows=_rows(_day_list(2)),
                                     engine=engine)

        self.assertEqual(code, 0, err)
        self.assertEqual(captured["kwargs"].get("ready_days"), 20)
        payload = json.loads(out)
        self.assertIn("20 天", payload["summary"]["verdict"])

    def test_real_format_report_end_to_end(self):
        engine = self._engine()
        diffs = _real_diffs()
        with mock.patch.object(engine, "hold_share_diff",
                               return_value=(diffs, 0)):
            code, out, err = _invoke([], rows=_rows(_day_list(len(diffs))),
                                     engine=engine)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())
        self.assertNotIn(rt.EMPTY_TEXT, out)

    def test_real_engine_buy_metric_with_raw_action(self):
        engine = self._engine()
        diffs = _real_diffs()
        with mock.patch.object(engine, "buy_share_diff",
                               return_value=(diffs, 1)):
            code, out, err = _invoke(
                ["--metric", "buy", "--field", "raw_action", "--json"],
                rows=_rows(_day_list(len(diffs))), engine=engine)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["metric"], "buy")
        self.assertEqual(payload["field"], "raw_action")
        self.assertEqual(payload["points"], diffs)

    def test_real_hold_diff_on_storage_shaped_rows(self):
        """不桩 diff：真引擎吃 storage 形状的行（只有 created_at）也要出点。"""
        engine = self._engine()
        days = _day_list(4)
        rows = _rows(days, per_day=2)          # 每天一条 on、一条 off
        for index, row in enumerate(rows):
            row["market_context"] = index % 2 == 0
            row["action"] = "持有" if index % 2 == 0 else "买入"
        code, out, err = _invoke(["--days", "4", "--json"], rows=rows,
                                 engine=engine)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual([point["day"] for point in payload["points"]], days)
        first = payload["points"][0]
        self.assertEqual((first["n_on"], first["n_off"]), (1, 1))
        self.assertEqual(first["diff"], 100.0)

    def test_real_engine_surface_matches_contract(self):
        engine = self._engine()
        for name in ("arm_of", "action_of", "day_arm_counts", "hold_share_diff",
                     "buy_share_diff", "summarize", "format_report"):
            self.assertTrue(callable(getattr(engine, name, None)), name)
        self.assertEqual(engine.MIN_DAYS, 10)
        self.assertEqual(engine.READY_DAYS, 20)


if __name__ == "__main__":
    unittest.main()
