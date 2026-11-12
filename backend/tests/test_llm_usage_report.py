"""``backend.scripts.llm_usage_report`` 的单测：不连 Mongo、不读真实集合。

全部用假的数据库对象 + 内存文档，覆盖纯函数（解析 / 聚合 / 渲染）与 CLI
（退出码、``--scene`` / ``--json`` / ``--quiet``、连接失败）。CLI 一侧统一
``mock.patch("backend.db.get_db")``，因为脚本把连接延迟到 ``main()`` 里。

跑法：``python -X utf8 -m unittest backend.tests.test_llm_usage_report -v``
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.scripts import llm_usage_report as report

# 固定「现在」：窗口边界、排序、时间窗展示都要能被精确钉住。
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


def _sections(**values):
    """六段全零、再按需覆盖：``prompt_sections`` 的规范形状。"""
    sections = {key: 0 for key in report.PROMPT_SECTION_KEYS}
    sections.update(values)
    return sections


def _doc(scene="quick_analysis", latency=800, prompt_chars=2000,
         out_chars=400, prompt_tokens=None, out_tokens=None, ok=True,
         error=None, created_at="2026-11-03T09:00:00.000+00:00",
         sections=None, model="deepseek-chat", token_source=None,
         stages=None):
    """一条 ``token_usage`` 文档，字段名与 ``llm_usage.record()`` 写入的一致。

    ``token_source`` / ``stages`` 同为 ``None`` 时**不写**这两个键：``record()``
    只在传了 ``usage`` / ``stages`` 时才写，旧文档就是缺字段的形状。
    """
    doc = {
        "model": model,
        "scene": scene,
        "latency_ms": latency,
        "prompt_chars": prompt_chars,
        "completion_chars": out_chars,
        "ok": ok,
        "error": error,
        "created_at": created_at,
    }
    if prompt_tokens is not None:
        doc["prompt_tokens"] = prompt_tokens
    if out_tokens is not None:
        doc["completion_tokens"] = out_tokens
        doc["total_tokens"] = (prompt_tokens or 0) + out_tokens
    if sections is not None:
        doc["prompt_sections"] = sections
    if token_source is not None:
        doc["token_source"] = token_source
    if stages is not None:
        doc["stages"] = stages
    return doc


class _FakeCollection:
    """只实现 ``find(query, projection=...)``；记录 query 供断言。"""

    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.queries = []

    def find(self, query, projection=None):
        self.queries.append((query, projection))
        if self.error is not None:
            raise self.error
        return list(self.docs)


class _FakeDB:
    """``db[COLL]`` 的最小实现；记录访问过的集合名。"""

    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


def _run_cli(argv, db=None):
    """跑一次 ``main(argv)``，返回 ``(退出码, stdout, stderr)``。

    ``_now`` 也一起钉住：脚本的窗口右端点是 ``datetime.now()``，而这里的夹具
    用的是固定日期 ``NOW``。不钉住的话，测试会在「夹具日期滑出 7 天窗口」的那天
    集体变成 0 条记录（2026-11-12 就是这样炸的：夹具 11-03、窗口从 11-05 起算）。
    """
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("backend.db.get_db", return_value=db), \
            mock.patch.object(report, "_now", return_value=NOW), \
            redirect_stdout(out), redirect_stderr(err):
        code = report.main(argv)
    return code, out.getvalue(), err.getvalue()


class LlmUsageParseTsTest(unittest.TestCase):
    def test_iso_with_offset_is_normalized_to_utc(self):
        ts = report._parse_ts("2026-11-03T08:00:00+08:00")
        self.assertEqual(ts, datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(ts.tzinfo, timezone.utc)

    def test_z_suffix_and_milliseconds(self):
        ts = report._parse_ts("2026-11-03T00:00:00.500Z")
        self.assertEqual(ts, datetime(2026, 11, 3, 0, 0, 0, 500000,
                                      tzinfo=timezone.utc))

    def test_naive_values_are_read_as_utc(self):
        expected = datetime(2026, 11, 3, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(report._parse_ts(datetime(2026, 11, 3, 8, 0)), expected)
        self.assertEqual(report._parse_ts("2026-11-03T08:00:00"), expected)
        # 空格分隔（Mongo 里历史文档出现过）同样能认。
        self.assertEqual(report._parse_ts("2026-11-03 08:00:00"), expected)

    def test_aware_datetime_is_converted(self):
        shanghai = datetime(2026, 11, 3, 8, 0, tzinfo=report.SHANGHAI)
        self.assertEqual(report._parse_ts(shanghai),
                         datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc))

    def test_bad_values_return_none(self):
        for value in (None, "", "   ", "not-a-time", "2026-13-01T00:00:00",
                      {}, [], 123, True):
            self.assertIsNone(report._parse_ts(value), repr(value))


class LlmUsageLoadDocsTest(unittest.TestCase):
    def test_window_lower_bound_is_inclusive(self):
        since = NOW - timedelta(days=7)
        collection = _FakeCollection([
            _doc(scene="inside", created_at="2026-11-01T00:00:00.000+00:00"),
            _doc(scene="at_boundary", created_at=since.isoformat()),
            _doc(scene="too_old",
                 created_at=(since - timedelta(seconds=1)).isoformat()),
        ])
        docs = report.load_docs(_FakeDB(collection), days=7, now=NOW)
        self.assertEqual([doc["scene"] for doc in docs],
                         ["inside", "at_boundary"])

    def test_mixed_timestamp_types_and_bad_values(self):
        collection = _FakeCollection([
            _doc(scene="string", created_at="2026-11-02T00:00:00.000+00:00"),
            _doc(scene="datetime",
                 created_at=datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)),
            _doc(scene="garbage", created_at="garbage"),
            _doc(scene="missing", created_at=None),
        ])
        docs = report.load_docs(_FakeDB(collection), days=7, now=NOW)
        # 倒序；脏时间戳被丢弃（不伪装成「最近」）。
        self.assertEqual([doc["scene"] for doc in docs],
                         ["datetime", "string"])

    def test_none_db_raises_instead_of_looking_empty(self):
        with self.assertRaises(RuntimeError):
            report.load_docs(None, days=7, now=NOW)

    def test_query_pushes_both_bound_types_and_projection(self):
        collection = _FakeCollection([])
        report.load_docs(_FakeDB(collection), days=3, now=NOW)
        query, projection = collection.queries[0]
        since = NOW - timedelta(days=3)
        self.assertEqual(query["$or"][0]["created_at"]["$gte"],
                         since.isoformat(timespec="milliseconds"))
        self.assertEqual(query["$or"][1]["created_at"]["$gte"], since)
        self.assertEqual(projection["_id"], 0)
        self.assertEqual(projection["prompt_sections"], 1)

    def test_days_are_clamped_to_one(self):
        collection = _FakeCollection([])
        report.load_docs(_FakeDB(collection), days=0, now=NOW)
        since = NOW - timedelta(days=1)
        self.assertEqual(collection.queries[0][0]["$or"][1]["created_at"]["$gte"],
                         since)

    def test_uses_token_usage_collection(self):
        db = _FakeDB(_FakeCollection([]))
        report.load_docs(db, days=1, now=NOW)
        self.assertEqual(db.names, ["token_usage"])


class LlmUsageSceneDetailTest(unittest.TestCase):
    def test_single_scene_aggregate(self):
        docs = [
            _doc(latency=100, prompt_chars=1600, out_chars=160,
                 prompt_tokens=1000, out_tokens=100),
            _doc(latency=300, prompt_chars=1600, out_chars=320,
                 prompt_tokens=1000, out_tokens=200),
        ]
        row, = report.scene_detail(docs)
        self.assertEqual(row["scene"], "quick_analysis")
        self.assertEqual((row["n"], row["ok"], row["fail"]), (2, 2, 0))
        self.assertEqual(row["avg_latency_ms"], 200.0)
        self.assertEqual(row["p50_latency_ms"], 200.0)
        self.assertEqual(row["p90_latency_ms"], 280.0)
        self.assertEqual(row["avg_prompt_chars"], 1600.0)
        self.assertEqual(row["avg_output_chars"], 240.0)
        self.assertEqual(row["prompt_tokens"], 2000)
        self.assertEqual(row["output_tokens"], 300)
        self.assertEqual(row["sections_share"], {})

    def test_failure_counting_ok_false_or_error(self):
        docs = [
            _doc(ok=False, error=None),
            _doc(ok=True, error="TimeoutError: boom"),
            _doc(ok=True, error="   "),
            _doc(ok=False, error="bad request"),
        ]
        row, = report.scene_detail(docs)
        # 仅空白格的 error 不算失败（否则日志里一个空格就把成功率拉下去）。
        self.assertEqual((row["n"], row["ok"], row["fail"]), (4, 1, 3))

    def test_missing_ok_field_is_not_a_failure(self):
        doc = _doc()
        doc.pop("ok")
        row, = report.scene_detail([doc])
        self.assertEqual(row["fail"], 0)

    def test_percentiles_even_sample(self):
        docs = [_doc(latency=value) for value in (100, 200, 300, 400)]
        row, = report.scene_detail(docs)
        self.assertEqual(row["avg_latency_ms"], 250.0)
        self.assertEqual(row["p50_latency_ms"], 250.0)
        self.assertEqual(row["p90_latency_ms"], 370.0)

    def test_single_sample_all_percentiles_equal(self):
        row, = report.scene_detail([_doc(latency=250)])
        self.assertEqual(row["p50_latency_ms"], 250.0)
        self.assertEqual(row["p90_latency_ms"], 250.0)

    def test_empty_latency_samples_are_none(self):
        docs = [_doc(latency=None), _doc(latency="n/a")]
        row, = report.scene_detail(docs)
        for key in ("avg_latency_ms", "p50_latency_ms", "p90_latency_ms"):
            self.assertIsNone(row[key], key)

    def test_sections_missing_is_empty_dict(self):
        explicit_none = _doc()
        explicit_none["prompt_sections"] = None
        docs = [_doc(), _doc(sections={}), explicit_none]
        row, = report.scene_detail(docs)
        self.assertEqual(row["sections_share"], {})

    def test_sections_share_is_mean_of_per_doc_ratios(self):
        docs = [
            _doc(prompt_chars=100,
                 sections=_sections(system=50, tech=10, history=40)),
            _doc(prompt_chars=300,
                 sections=_sections(system=30, tech=90, history=180)),
        ]
        row, = report.scene_detail(docs)
        self.assertEqual(set(row["sections_share"]),
                         set(report.PROMPT_SECTION_KEYS))
        # system: (0.5 + 0.1) / 2，不是 (50+30)/(100+300) 的 0.2。
        self.assertEqual(row["sections_share"]["system"], 0.3)
        self.assertEqual(row["sections_share"]["tech"], 0.2)
        self.assertEqual(row["sections_share"]["history"], 0.5)
        self.assertEqual(row["sections_share"]["news"], 0.0)

    def test_prompt_chars_zero_cannot_share(self):
        docs = [_doc(prompt_chars=0,
                     sections=_sections(system=50, tech=50))]
        row, = report.scene_detail(docs)
        self.assertEqual(row["sections_share"], {})

    def test_rows_sorted_by_count_desc_then_name(self):
        docs = [_doc(scene="b")] + [_doc(scene="a") for _ in range(2)]
        self.assertEqual([row["scene"] for row in report.scene_detail(docs)],
                         ["a", "b"])

    def test_empty_scene_goes_to_unknown(self):
        row, = report.scene_detail([_doc(scene="")])
        self.assertEqual(row["scene"], "(unknown)")

    def test_empty_input_is_empty_list(self):
        self.assertEqual(report.scene_detail([]), [])


class LlmUsageSectionsTest(unittest.TestCase):
    def test_missing_sections_is_empty_dict(self):
        docs = [_doc(), _doc(sections={}), _doc(sections=None)]
        self.assertEqual(report.sections_share(docs), {})

    def test_avg_chars_and_share(self):
        docs = [
            _doc(prompt_chars=100,
                 sections=_sections(system=50, tech=10, history=40)),
            _doc(prompt_chars=300,
                 sections=_sections(system=30, tech=90, history=180)),
        ]
        out = report.sections_share(docs)
        self.assertEqual(set(out), set(report.PROMPT_SECTION_KEYS))
        self.assertEqual(out["system"], {"avg_chars": 40.0, "share": 0.3})
        self.assertEqual(out["history"], {"avg_chars": 110.0, "share": 0.5})

    def test_docs_without_sections_do_not_dilute(self):
        docs = [
            _doc(prompt_chars=100, sections=_sections(system=50, tech=50)),
            _doc(prompt_chars=1000),          # 没有 prompt_sections
        ]
        self.assertEqual(report.sections_share(docs)["system"]["share"], 0.5)


class LlmUsageHelperTest(unittest.TestCase):
    def test_percentile_empty_and_single(self):
        self.assertIsNone(report._percentile([], 0.5))
        self.assertEqual(report._percentile([7], 0.9), 7.0)

    def test_mean_of_empty_is_none(self):
        self.assertIsNone(report._mean([]))
        self.assertEqual(report._mean([1, 2]), 1.5)

    def test_clamp_days(self):
        self.assertEqual(report._clamp_days(0), 1)
        self.assertEqual(report._clamp_days(-5), 1)
        self.assertEqual(report._clamp_days(7), 7)
        self.assertEqual(report._clamp_days(9999), 365)
        self.assertEqual(report._clamp_days("abc"), report.DEFAULT_DAYS)
        self.assertEqual(report._clamp_days(None), report.DEFAULT_DAYS)

    def test_totals_deep_signal_share(self):
        docs = [
            _doc(scene="quick_analysis", prompt_tokens=300, out_tokens=30),
            _doc(scene="deep_signal", prompt_tokens=100, out_tokens=10),
        ]
        summary = report.totals(docs)
        self.assertEqual(summary["n"], 2)
        self.assertEqual(summary["total_tokens"], 440)
        self.assertEqual(summary["deep"]["n"], 1)
        self.assertEqual(summary["deep"]["prompt_tokens"], 100)
        self.assertEqual(summary["deep"]["prompt_share"], 0.25)

    def test_totals_without_deep_signal(self):
        summary = report.totals([_doc()])
        self.assertIsNone(summary["deep"])
        self.assertEqual(summary["by_scene"], {"quick_analysis": 1})

    def test_totals_empty(self):
        summary = report.totals([])
        self.assertEqual(summary["n"], 0)
        self.assertIsNone(summary["avg_latency_ms"])
        self.assertIsNone(summary["deep"])


class LlmUsageDeepSignalTest(unittest.TestCase):
    """``deep_signal_section``：深度分析唯一的可见痕迹。

    直接喂 list，不连 Mongo；所有断言都钉住「格式契约」（键名、排序、
    截断、封顶），因为报表 / 下游 JSON 消费方都依赖这套键。
    """

    def test_empty_docs_keeps_shape(self):
        expected = {
            "count": 0,
            "ok": 0,
            "failed": 0,
            "failure_rate_pct": None,
            "error_kinds": [],
            "latency_p50_ms": None,
            "latency_p90_ms": None,
            "failures": [],
        }
        self.assertEqual(report.deep_signal_section([]), expected)
        # 防御性：None / 非 dict 元素不该抛，也不该造出记录。
        self.assertEqual(report.deep_signal_section(None), expected)
        self.assertEqual(report.deep_signal_section([None, "x", 1]), expected)

    def test_other_scenes_are_ignored(self):
        docs = [_doc(scene="quick_analysis"), _doc(scene="fast_quick"),
                _doc(scene="")]
        self.assertEqual(report.deep_signal_section(docs)["count"], 0)

    def test_single_success(self):
        section = report.deep_signal_section(
            [_doc(scene="deep_signal", latency=1200)])
        self.assertEqual(section["count"], 1)
        self.assertEqual(section["ok"], 1)
        self.assertEqual(section["failed"], 0)
        # n>0 时失败率是 0.0（不是 None）；None 只留给「没有调用」。
        self.assertEqual(section["failure_rate_pct"], 0.0)
        self.assertEqual(section["latency_p50_ms"], 1200.0)
        self.assertEqual(section["latency_p90_ms"], 1200.0)
        self.assertEqual(section["error_kinds"], [])
        self.assertEqual(section["failures"], [])

    def test_mixed_failure_rate_rounds_to_one_decimal(self):
        docs = [
            _doc(scene="deep_signal"),
            _doc(scene="deep_signal", ok=False, error="RuntimeError: boom"),
            _doc(scene="deep_signal", ok=False, error="RuntimeError: again"),
        ]
        section = report.deep_signal_section(docs)
        self.assertEqual((section["count"], section["ok"], section["failed"]),
                         (3, 1, 2))
        self.assertEqual(section["failure_rate_pct"], 66.7)

    def test_error_kinds_grouped_count_desc(self):
        docs = [_doc(scene="deep_signal", ok=False, error=error)
                for error in ("RuntimeError: boom", "RuntimeError: boom",
                              "RuntimeError: boom", "TimeoutError: t")]
        section = report.deep_signal_section(docs)
        self.assertEqual(section["failed"], 4)
        self.assertEqual(section["error_kinds"], [
            {"kind": "RuntimeError", "count": 3},
            {"kind": "TimeoutError", "count": 1},
        ])

    def test_error_kinds_ties_sorted_by_kind_ascending(self):
        docs = [_doc(scene="deep_signal", ok=False, error=error)
                for error in ("ZError: z", "AError: a", "MError: m")]
        kinds = [item["kind"]
                 for item in report.deep_signal_section(docs)["error_kinds"]]
        self.assertEqual(kinds, ["AError", "MError", "ZError"])

    def test_error_without_colon_truncated_to_40_chars(self):
        long_error = "x" * 50
        docs = [_doc(scene="deep_signal", ok=False, error=long_error)]
        kinds = report.deep_signal_section(docs)["error_kinds"]
        self.assertEqual(kinds, [{"kind": "x" * 40, "count": 1}])
        self.assertEqual(len(kinds[0]["kind"]), report.ERROR_KIND_MAX_CHARS)

    def test_error_kind_takes_first_colon_segment(self):
        docs = [_doc(scene="deep_signal", ok=False,
                     error="ValueError: bad: nested")]
        self.assertEqual(report.deep_signal_section(docs)["error_kinds"],
                         [{"kind": "ValueError", "count": 1}])

    def test_failure_without_error_text_has_no_kind(self):
        docs = [_doc(scene="deep_signal", ok=False, error=None),
                _doc(scene="deep_signal", ok=False, error="   ")]
        section = report.deep_signal_section(docs)
        self.assertEqual((section["count"], section["ok"], section["failed"]),
                         (2, 0, 2))
        # 没有 error 文本就不造 "" 分组，但失败明细仍然列出这两条。
        self.assertEqual(section["error_kinds"], [])
        self.assertEqual([item["error"] for item in section["failures"]],
                         ["", ""])

    def test_latency_percentiles_hand_computed(self):
        # 升序 [100, 200, 300, 400, 1000]：
        # p50 位置 (5-1)*0.5 = 2 → 300；p90 位置 3.6 → 400 + 600*0.6 = 760。
        docs = [_doc(scene="deep_signal", latency=value)
                for value in (1000, 100, 400, 300, 200)]
        section = report.deep_signal_section(docs)
        self.assertEqual(section["latency_p50_ms"], 300.0)
        self.assertEqual(section["latency_p90_ms"], 760.0)

    def test_latency_samples_include_failed_calls(self):
        docs = [_doc(scene="deep_signal", latency=100),
                _doc(scene="deep_signal", latency=300, ok=False,
                     error="TimeoutError: t")]
        # 失败调用的延迟也是这个 scene 的真实延迟，不能被剔掉。
        self.assertEqual(report.deep_signal_section(docs)["latency_p50_ms"],
                         200.0)

    def test_failures_capped_at_ten_newest_ascending(self):
        base = datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)
        docs = [
            _doc(scene="deep_signal", ok=False,
                 error=f"RuntimeError: e{index}",
                 created_at=(base + timedelta(minutes=index)).isoformat(
                     timespec="milliseconds"))
            for index in range(12)
        ]
        # 输入顺序故意打乱，排序必须由函数自己保证。
        section = report.deep_signal_section(list(reversed(docs)))
        items = section["failures"]
        self.assertEqual(len(items), 10)
        self.assertEqual([item["ts"] for item in items],
                         sorted(item["ts"] for item in items))
        # 封顶取最近的 10 条：e2 ~ e11，再按 ts 升序。
        self.assertEqual([item["error"] for item in items],
                         [f"RuntimeError: e{index}" for index in range(2, 12)])
        self.assertEqual(items[0]["model"], "deepseek-chat")


class LlmUsageTokenSourceMixTest(unittest.TestCase):
    """``token_source_mix``：token 数到底来自真实回传还是字符估算。"""

    def test_empty_input_is_empty_dict(self):
        self.assertEqual(report.token_source_mix([]), {})
        # 防御性：None / 非 dict 元素不该抛，也不该造出某个 scene 的 0 行。
        self.assertEqual(report.token_source_mix(None), {})
        self.assertEqual(report.token_source_mix([None, "x", 1]), {})

    def test_counts_by_scene_and_source(self):
        docs = [
            _doc(scene="deep_signal", token_source="estimate"),
            _doc(scene="deep_signal", token_source="estimate"),
            _doc(scene="deep_signal", token_source="provider"),
        ]
        self.assertEqual(report.token_source_mix(docs),
                         {"deep_signal": {"estimate": 2, "provider": 1}})

    def test_missing_or_blank_source_is_unknown(self):
        # record() 只在传了 usage / stages 时才写这个字段：旧文档就是缺键。
        docs = [_doc(scene="a"), _doc(scene="a", token_source=""),
                _doc(scene="a", token_source="   ")]
        self.assertEqual(report.token_source_mix(docs), {"a": {"unknown": 3}})

    def test_empty_scene_name_goes_to_unknown_group(self):
        docs = [_doc(scene="", token_source="estimate")]
        self.assertEqual(report.token_source_mix(docs),
                         {"(unknown)": {"estimate": 1}})

    def test_scene_names_ascending(self):
        docs = [_doc(scene=name, token_source="estimate")
                for name in ("z_scene", "a_scene", "m_scene")]
        self.assertEqual(list(report.token_source_mix(docs)),
                         ["a_scene", "m_scene", "z_scene"])

    def test_sources_count_desc_then_name(self):
        docs = [_doc(scene="s", token_source=source) for source in
                ("provider:meter", "unknown", "estimate", "estimate")]
        # estimate 2 次在前；并列的 provider:meter / unknown 按名字升序。
        self.assertEqual(list(report.token_source_mix(docs)["s"]),
                         ["estimate", "provider:meter", "unknown"])


class LlmUsageStageSharesTest(unittest.TestCase):
    """``stage_shares``：深度分析 data / agents / signal 三段各占多少。"""

    def test_empty_and_no_stages_is_empty_dict(self):
        self.assertEqual(report.stage_shares([]), {})
        self.assertEqual(report.stage_shares(None), {})
        # 只有 deep_signal 才写 stages，别的 scene 没这个字段是正常的。
        self.assertEqual(report.stage_shares([_doc(), _doc(scene="fast_quick")]),
                         {})

    def test_p50_and_share_hand_computed(self):
        docs = [
            _doc(scene="deep_signal",
                 stages={"data_ms": 100, "agents_ms": 800, "signal_ms": 100}),
            _doc(scene="deep_signal",
                 stages={"data_ms": 300, "agents_ms": 600, "signal_ms": 100}),
            _doc(scene="deep_signal",
                 stages={"data_ms": 200, "agents_ms": 900, "signal_ms": 0}),
        ]
        row = report.stage_shares(docs)["deep_signal"]
        # 升序后取中位：data [100,200,300]→200，agents [600,800,900]→800，
        # signal [0,100,100]→100；合计 1100。
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["data_ms"], {"p50": 200.0, "share_pct": 18.2})
        self.assertEqual(row["agents_ms"], {"p50": 800.0, "share_pct": 72.7})
        self.assertEqual(row["signal_ms"], {"p50": 100.0, "share_pct": 9.1})

    def test_shares_add_up_to_hundred(self):
        docs = [_doc(scene="deep_signal",
                     stages={"data_ms": 100, "agents_ms": 100,
                             "signal_ms": 100}) for _ in range(3)]
        row = report.stage_shares(docs)["deep_signal"]
        # 33.3 × 3 = 99.9，只差各自的四舍五入。
        self.assertAlmostEqual(sum(row[key]["share_pct"]
                                   for key in report.STAGE_KEYS),
                               100.0, delta=0.2)

    def test_zero_stages_do_not_divide(self):
        docs = [_doc(scene="deep_signal",
                     stages={"data_ms": 0, "agents_ms": 0, "signal_ms": 0})]
        row = report.stage_shares(docs)["deep_signal"]
        self.assertEqual(row["n"], 1)
        for key in report.STAGE_KEYS:
            self.assertEqual(row[key], {"p50": 0.0, "share_pct": 0.0}, key)

    def test_partial_or_invalid_stages_are_skipped(self):
        docs = [
            _doc(scene="deep_signal",
                 stages={"data_ms": 100, "agents_ms": 100}),        # 缺 signal
            _doc(scene="deep_signal",
                 stages={"data_ms": 100, "agents_ms": 100,
                         "signal_ms": None}),                        # 该段没测到
            _doc(scene="deep_signal",
                 stages={"data_ms": 100, "agents_ms": 100,
                         "signal_ms": -1}),                          # 负数
            _doc(scene="deep_signal",
                 stages={"data_ms": True, "agents_ms": 100,
                         "signal_ms": 1}),                           # bool
            _doc(scene="deep_signal",
                 stages={"data_ms": "100", "agents_ms": 100,
                         "signal_ms": 1}),                           # 字符串
            _doc(scene="deep_signal", stages="nope"),                # 不是 dict
            _doc(scene="deep_signal"),                               # 没有字段
        ]
        self.assertEqual(report.stage_shares(docs), {})

    def test_answer_n_counts_only_valid_records(self):
        docs = [
            _doc(scene="deep_signal",
                 stages={"data_ms": 100, "agents_ms": 900, "signal_ms": 0}),
            _doc(scene="deep_signal", stages={"data_ms": 100}),   # 不完整：跳过
            _doc(scene="deep_signal",
                 stages={"data_ms": 300, "agents_ms": 700, "signal_ms": 0}),
        ]
        row = report.stage_shares(docs)["deep_signal"]
        self.assertEqual(row["n"], 2)
        self.assertEqual(row["data_ms"]["p50"], 200.0)     # (100, 300) → 200
        self.assertEqual(row["agents_ms"]["p50"], 800.0)
        self.assertEqual(row["data_ms"]["share_pct"], 20.0)
        self.assertEqual(row["agents_ms"]["share_pct"], 80.0)

    def test_scene_names_ascending(self):
        stages = {"data_ms": 1, "agents_ms": 1, "signal_ms": 1}
        docs = [_doc(scene=name, stages=stages)
                for name in ("z_scene", "a_scene")]
        self.assertEqual(list(report.stage_shares(docs)),
                         ["a_scene", "z_scene"])


class LlmUsageEstimateWarningTest(unittest.TestCase):
    """``estimate_warning``：estimate 占比过高的判定门槛。"""

    def test_empty_mix_is_none(self):
        self.assertIsNone(report.estimate_warning({}))
        self.assertIsNone(report.estimate_warning(None))

    def test_two_records_never_warn(self):
        # 2/2 = 100%，但样本只有 2 条：只是「样本太少」，不是口径问题。
        self.assertIsNone(report.estimate_warning({"s": {"estimate": 2}}))

    def test_three_records_two_estimates_warn(self):
        warning = report.estimate_warning(
            {"deep_signal": {"estimate": 2, "provider": 1}})
        self.assertIsNotNone(warning)
        self.assertIn("告警", warning)
        self.assertIn("scene=deep_signal", warning)
        self.assertIn("66.7%", warning)      # 2/3，保留 1 位小数

    def test_exactly_half_warns(self):
        warning = report.estimate_warning({"s": {"estimate": 3, "provider": 3}})
        self.assertIn("50.0%", warning)

    def test_below_half_does_not_warn(self):
        self.assertIsNone(report.estimate_warning(
            {"s": {"estimate": 1, "provider": 2}}))

    def test_provider_prefix_is_not_estimate(self):
        # provider:meter 是真实用量，不能因为名字里带 "estimate" 之外的词就误判。
        self.assertIsNone(report.estimate_warning({"s": {"provider:meter": 3}}))
        self.assertIsNone(report.estimate_warning(
            {"s": {"estimate": 1, "provider:meter": 2}}))

    def test_unknown_is_not_estimate(self):
        # 旧文档「没声明」≠「声明了是估算」，否则历史数据会整体误报。
        self.assertIsNone(report.estimate_warning(
            {"s": {"unknown": 4, "estimate": 1}}))

    def test_multiple_scenes_sorted_by_ratio(self):
        warning = report.estimate_warning(
            {"b": {"estimate": 2, "provider": 2}, "a": {"estimate": 3}})
        self.assertLess(warning.index("scene=a"), warning.index("scene=b"))


class LlmUsageRenderTest(unittest.TestCase):
    def _summary(self, docs, scene_filter=""):
        summary = report.totals(docs)
        summary["window"] = {
            "days": 7,
            "since": "2026-10-27T20:00:00+08:00",
            "until": "2026-11-03T20:00:00+08:00",
        }
        summary["scene_filter"] = scene_filter
        return summary

    def test_contains_required_fields(self):
        docs = [_doc(prompt_chars=100, prompt_tokens=1000, out_tokens=100,
                     sections=_sections(system=60, tech=20, news=5,
                                        fund=5, position=5, history=5))]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7)
        text = "\n".join(lines)
        self.assertIn("token_usage 最近 7 天", text)
        self.assertIn("2026-10-27 20:00 ~ 2026-11-03 20:00", text)
        self.assertIn("总调用 1 次：成功 1 / 失败 0（成功率 100.0%）", text)
        self.assertIn("prompt 1,000 / output 100 / 合计 1,100", text)
        row = next(line for line in lines if line.startswith("quick_analysis"))
        # 六段里只列最大的两段。
        self.assertIn("system 60.0%", row)
        self.assertIn("tech 20.0%", row)
        self.assertNotIn("news", row)
        self.assertIn("分段占比（全体有 prompt_sections 的记录）", text)

    def test_note_when_no_deep_signal(self):
        lines = report.render(self._summary([_doc()]), [], {}, 7)
        self.assertIn(report.DEEP_MISSING_NOTE, lines)

    def test_deep_signal_block_and_caveat(self):
        docs = [_doc(scene="deep_signal", prompt_tokens=100, out_tokens=10),
                _doc(prompt_tokens=300, out_tokens=30)]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7)
        self.assertTrue(any("深度分析（deep_signal）：1 次" in line
                            for line in lines))
        self.assertTrue(any("占窗口 prompt token 的 25.0%" in line
                            for line in lines))
        self.assertTrue(any("占比是下限" in line for line in lines))
        self.assertNotIn(report.DEEP_MISSING_NOTE, lines)

    def test_deep_signal_call_lines(self):
        docs = [_doc(scene="deep_signal", latency=100),
                _doc(scene="deep_signal", latency=300, ok=False,
                     error="RuntimeError: boom")]
        section = report.deep_signal_section(docs)
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7,
                              deep_signal=section)
        text = "\n".join(lines)
        # 升序 [100, 300]：p50 = 200，p90 = 100 + 200*0.9 = 280。
        self.assertIn("n=2 ok=1 failed=1 p50=200.0ms p90=280.0ms", text)
        self.assertIn("失败原因 Top3：RuntimeError 1", text)

    def test_deep_signal_top3_only(self):
        docs = [_doc(scene="deep_signal", ok=False, error=f"E{index}Error: x")
                for index in range(4)]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7,
                              deep_signal=report.deep_signal_section(docs))
        reasons = next(line for line in lines if "失败原因 Top3" in line)
        # 4 种各 1 次：按 kind 升序取前 3 个，第 4 个不出现。
        self.assertIn("E0Error 1 / E1Error 1 / E2Error 1", reasons)
        self.assertNotIn("E3Error", reasons)

    def test_deep_signal_zero_note(self):
        docs = [_doc()]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7,
                              deep_signal=report.deep_signal_section(docs))
        self.assertIn(report.DEEP_ZERO_NOTE, lines)

    def test_render_without_deep_signal_arg_falls_back_to_summary(self):
        # 旧调用方只传 4 个位置参数：计数仍要正确，不抛异常。
        docs = [_doc(scene="deep_signal")]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7)
        self.assertTrue(any("n=1 ok=1 failed=0" in line for line in lines))

    def test_empty_window_renders_zero(self):
        lines = report.render(self._summary([]), [], {}, 7)
        self.assertIn("总调用 0 次：成功 0 / 失败 0（成功率 —）", lines)
        self.assertTrue(any("没有匹配的调用记录" in line for line in lines))
        self.assertEqual(lines[-1], "分段占比：窗口内没有带 prompt_sections 的记录")

    def test_scene_filter_is_named_in_title(self):
        docs = [_doc(scene="quick_analysis")]
        lines = report.render(self._summary(docs, scene_filter="quick_analysis"),
                              report.scene_detail(docs),
                              report.sections_share(docs), 7)
        self.assertTrue(any("只列 scene=quick_analysis" in line
                            for line in lines))
        # 空分段要说清是哪一层为空，别让人以为整个窗口都没记分段。
        self.assertIn("分段占比：scene=quick_analysis 中没有带 prompt_sections 的记录",
                      lines)

    def test_scenes_without_sections_show_dash(self):
        docs = [_doc()]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7)
        row = next(line for line in lines if line.startswith("quick_analysis"))
        self.assertTrue(row.rstrip().endswith("—"))

    def test_unknown_scene_row_is_labelled(self):
        docs = [_doc(scene="")]
        lines = report.render(self._summary(docs), report.scene_detail(docs),
                              report.sections_share(docs), 7)
        self.assertTrue(any(line.startswith("(unknown)") for line in lines))


class LlmUsageNewSectionsRenderTest(unittest.TestCase):
    """文本报表新增的两段与末尾告警行。"""

    def _summary(self, docs, scene_filter=""):
        summary = report.totals(docs)
        summary["window"] = {
            "days": 7,
            "since": "2026-10-27T20:00:00+08:00",
            "until": "2026-11-03T20:00:00+08:00",
        }
        summary["scene_filter"] = scene_filter
        return summary

    def _render(self, docs, **kwargs):
        return report.render(self._summary(docs), report.scene_detail(docs),
                             report.sections_share(docs), 7,
                             deep_signal=report.deep_signal_section(docs),
                             **kwargs)

    def test_token_source_and_stage_sections(self):
        stages = {"data_ms": 600, "agents_ms": 300, "signal_ms": 100}
        docs = [_doc(scene="deep_signal", token_source="estimate",
                     stages=stages) for _ in range(3)]
        mix = report.token_source_mix(docs)
        lines = self._render(docs, token_source_mix=mix,
                             stage_shares=report.stage_shares(docs),
                             estimate_warning=report.estimate_warning(mix))
        text = "\n".join(lines)
        self.assertIn("token_source 分布", text)
        self.assertIn("  deep_signal  estimate=3 provider=0 other=0", text)
        self.assertIn("阶段占比", text)
        self.assertIn("data 60.0% / agents 30.0% / signal 10.0%", text)
        self.assertIn("n=3", text)
        # 告警必须落在最后一行，且只在这份数据下出现。
        self.assertTrue(lines[-1].startswith("告警："))
        self.assertIn("100.0%", lines[-1])

    def test_dash_when_no_token_source_or_stages(self):
        lines = self._render([], token_source_mix=report.token_source_mix([]),
                             stage_shares=report.stage_shares([]),
                             estimate_warning=None)
        text = "\n".join(lines)
        self.assertIn("token_source 分布", text)
        self.assertIn("阶段占比", text)
        # 两块都没有数据：各打一行 "-" 占位，不编造逐 scene 的 0 行。
        self.assertEqual(text.count("\n  -"), 2)
        self.assertNotIn("告警", text)

    def test_old_callers_without_new_kwargs_get_dashes(self):
        # 兼容只传 4 个位置参数的旧调用方：不抛异常，两块打 "-"。
        lines = report.render(self._summary([_doc()]),
                              report.scene_detail([_doc()]), {}, 7)
        text = "\n".join(lines)
        self.assertIn("token_source 分布", text)
        self.assertIn("阶段占比", text)
        self.assertNotIn("告警", text)

    def test_no_warning_means_no_alert_word(self):
        docs = [_doc(token_source="provider") for _ in range(3)]
        mix = report.token_source_mix(docs)
        self.assertIsNone(report.estimate_warning(mix))
        text = "\n".join(self._render(
            docs, token_source_mix=mix,
            stage_shares=report.stage_shares(docs),
            estimate_warning=report.estimate_warning(mix)))
        self.assertIn("  quick_analysis  estimate=0 provider=3 other=0", text)
        self.assertNotIn("告警", text)


class LlmUsageReportCliTest(unittest.TestCase):
    def test_empty_database_exits_zero(self):
        code, out, err = _run_cli([], db=_FakeDB(_FakeCollection([])))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("总调用 0 次", out)
        self.assertIn(report.DEEP_MISSING_NOTE, out)

    def test_scene_filter_keeps_window_totals(self):
        docs = [_doc(scene="quick_analysis"), _doc(scene="fast_quick")]
        code, out, _ = _run_cli(["--scene", "quick_analysis"],
                                db=_FakeDB(_FakeCollection(docs)))
        self.assertEqual(code, 0)
        self.assertIn("总调用 2 次", out)          # 总览仍是整个窗口
        self.assertEqual(len([line for line in out.splitlines()
                              if line.startswith("quick_analysis")]), 1)
        self.assertFalse(any(line.startswith("fast_quick")
                             for line in out.splitlines()))

    def test_scene_filter_with_no_match_still_exits_zero(self):
        docs = [_doc(scene="quick_analysis")]
        code, out, _ = _run_cli(["--scene", "deep_signal"],
                                db=_FakeDB(_FakeCollection(docs)))
        self.assertEqual(code, 0)
        self.assertIn("（窗口内没有匹配的调用记录）", out)
        self.assertIn(report.DEEP_MISSING_NOTE, out)

    def test_quiet_prints_exactly_one_line(self):
        docs = [_doc(scene="deep_signal", prompt_tokens=1000, out_tokens=100)]
        code, out, _ = _run_cli(["--quiet"],
                                db=_FakeDB(_FakeCollection(docs)))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("token_usage 近 7 天：1 次调用", out)
        self.assertIn("deep_signal 1 次（prompt token 占 100.0%）", out)

    def test_json_payload_structure(self):
        docs = [_doc(prompt_tokens=1000, out_tokens=100,
                     sections=_sections(system=50, tech=50)),
                _doc(scene="fast_quick", prompt_tokens=100, out_tokens=10)]
        docs.append(_doc(scene="fast_quick", prompt_tokens=100, out_tokens=10))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, out, _ = _run_cli(["--days", "30", "--json", path],
                                    db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            self.assertIn(f"JSON 已写入 {path}", out)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["days"], 30)
        self.assertEqual(payload["window"]["days"], 30)
        self.assertIsNone(payload["scene_filter"])
        self.assertEqual(payload["summary"]["n"], 3)
        self.assertEqual(payload["summary"]["total_tokens"], 1320)
        self.assertIsNone(payload["summary"]["deep"])
        # 明细按调用量降序：fast_quick 两条在前。
        self.assertEqual([row["scene"] for row in payload["scenes"]],
                         ["fast_quick", "quick_analysis"])
        self.assertEqual(payload["scenes"][0]["n"], 2)
        quick = next(row for row in payload["scenes"]
                     if row["scene"] == "quick_analysis")
        self.assertEqual(quick["prompt_tokens"], 1000)
        self.assertEqual(set(payload["sections"]["system"]),
                         {"avg_chars", "share"})
        self.assertIn("since", payload["window"])
        self.assertIn("generated_at", payload)

    def test_json_with_scene_filter(self):
        docs = [_doc(scene="quick_analysis"), _doc(scene="fast_quick")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, _, _ = _run_cli(["--scene", "fast_quick", "--json", path],
                                  db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["scene_filter"], "fast_quick")
        self.assertEqual([row["scene"] for row in payload["scenes"]],
                         ["fast_quick"])
        self.assertEqual(payload["summary"]["n"], 2)   # 总览不受过滤影响

    def test_days_are_clamped_in_json(self):
        for given, expected in (("0", 1), ("9999", 365)):
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "usage.json")
                code, _, _ = _run_cli(["--days", given, "--json", path],
                                      db=_FakeDB(_FakeCollection([])))
                self.assertEqual(code, 0)
                with open(path, encoding="utf-8") as handle:
                    payload = json.load(handle)
            self.assertEqual(payload["days"], expected, given)
            self.assertEqual(payload["window"]["days"], expected, given)

    def test_json_write_failure_exits_two_with_clean_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing-dir", "usage.json")
            code, out, err = _run_cli(["--json", path],
                                      db=_FakeDB(_FakeCollection([])))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("--json", err)

    def test_connection_failure_exits_two(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("backend.db.get_db",
                        side_effect=RuntimeError("mongo down")), \
                redirect_stdout(out), redirect_stderr(err):
            code = report.main([])
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("连接 Mongo 失败", lines[0])

    def test_get_db_none_exits_two(self):
        code, out, err = _run_cli([], db=None)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("MongoDB 不可用", err)

    def test_read_failure_exits_two(self):
        collection = _FakeCollection(error=RuntimeError("boom"))
        code, out, err = _run_cli([], db=_FakeDB(collection))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("token_usage", err)

    def test_no_deep_signal_note_in_cli(self):
        code, out, _ = _run_cli([], db=_FakeDB(_FakeCollection([_doc()])))
        self.assertEqual(code, 0)
        self.assertIn("注意：窗口内没有 deep_signal 记录", out)

    def test_deep_signal_present_suppresses_note(self):
        docs = [_doc(scene="deep_signal", prompt_tokens=100, out_tokens=10)]
        code, out, _ = _run_cli([], db=_FakeDB(_FakeCollection(docs)))
        self.assertEqual(code, 0)
        self.assertIn("深度分析（deep_signal）：1 次", out)
        self.assertNotIn(report.DEEP_MISSING_NOTE, out)

    def test_deep_only_prints_only_the_section(self):
        docs = [_doc(scene="deep_signal", latency=100),
                _doc(scene="deep_signal", latency=300, ok=False,
                     error="RuntimeError: boom"),
                _doc(scene="quick_analysis")]
        code, out, _ = _run_cli(["--deep-only"],
                                db=_FakeDB(_FakeCollection(docs)))
        self.assertEqual(code, 0)
        self.assertIn("n=2 ok=1 failed=1", out)
        self.assertIn("失败原因 Top3：RuntimeError 1", out)
        # 「只看该段」：总览与 scene 明细都不打印。
        self.assertNotIn("总调用", out)
        self.assertNotIn("quick_analysis", out)

    def test_deep_only_without_records_exits_zero(self):
        code, out, _ = _run_cli(["--deep-only"],
                                db=_FakeDB(_FakeCollection([_doc()])))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), report.DEEP_ZERO_NOTE)

    def test_deep_only_still_writes_json(self):
        docs = [_doc(scene="deep_signal", latency=100)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, out, _ = _run_cli(["--deep-only", "--json", path],
                                    db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["deep_signal"]["count"], 1)
        self.assertNotIn("总调用", out)

    def test_json_includes_deep_signal_key(self):
        docs = [_doc(scene="deep_signal", latency=100),
                _doc(scene="deep_signal", latency=300, ok=False,
                     error="TimeoutError: t"),
                _doc(scene="quick_analysis")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, _, _ = _run_cli(["--json", path],
                                  db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["summary"]["n"], 3)      # 总览不受影响
        section = payload["deep_signal"]
        self.assertEqual((section["count"], section["ok"], section["failed"]),
                         (2, 1, 1))
        self.assertEqual(section["failure_rate_pct"], 50.0)
        self.assertEqual(section["error_kinds"],
                         [{"kind": "TimeoutError", "count": 1}])
        self.assertEqual(section["latency_p50_ms"], 200.0)
        self.assertEqual(section["failures"][0]["error"], "TimeoutError: t")
        self.assertEqual(section["failures"][0]["model"], "deepseek-chat")

    def test_json_deep_signal_ignores_scene_filter(self):
        docs = [_doc(scene="deep_signal", latency=100),
                _doc(scene="quick_analysis")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, _, _ = _run_cli(
                ["--scene", "quick_analysis", "--json", path],
                db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        # 明细被 --scene 过滤，但「深度分析有没有跑」仍是整个窗口的结论。
        self.assertEqual([row["scene"] for row in payload["scenes"]],
                         ["quick_analysis"])
        self.assertEqual(payload["deep_signal"]["count"], 1)


class LlmUsageNewBlocksCliTest(unittest.TestCase):
    """新三块在 CLI 文本 / ``--json`` / ``--deep-only`` 下的契约。"""

    def test_projection_requests_new_fields(self):
        collection = _FakeCollection([])
        report.load_docs(_FakeDB(collection), days=7, now=NOW)
        projection = collection.queries[0][1]
        self.assertEqual(projection["token_source"], 1)
        self.assertEqual(projection["stages"], 1)

    def test_json_and_text_include_new_blocks(self):
        stages = {"data_ms": 600, "agents_ms": 300, "signal_ms": 100}
        docs = [_doc(scene="deep_signal", token_source="estimate",
                     stages=stages) for _ in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, out, _ = _run_cli(["--json", path],
                                    db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["token_source_mix"],
                         {"deep_signal": {"estimate": 3}})
        self.assertEqual(list(payload["stage_shares"]), ["deep_signal"])
        row = payload["stage_shares"]["deep_signal"]
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["data_ms"], {"p50": 600.0, "share_pct": 60.0})
        self.assertEqual(row["agents_ms"], {"p50": 300.0, "share_pct": 30.0})
        self.assertEqual(row["signal_ms"], {"p50": 100.0, "share_pct": 10.0})
        self.assertIn("告警", payload["estimate_warning"])
        self.assertIn("token_source 分布", out)
        self.assertIn("阶段占比", out)
        self.assertIn(payload["estimate_warning"], out)

    def test_no_new_data_renders_dashes_and_no_alert(self):
        docs = [_doc(token_source="provider") for _ in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, out, _ = _run_cli(["--json", path],
                                    db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["token_source_mix"],
                         {"quick_analysis": {"provider": 3}})
        self.assertEqual(payload["stage_shares"], {})
        self.assertIsNone(payload["estimate_warning"])
        self.assertIn("  quick_analysis  estimate=0 provider=3 other=0", out)
        self.assertIn("  -", out)                 # 阶段占比没有数据
        self.assertNotIn("告警", out)

    def test_deep_only_json_still_has_new_blocks(self):
        stages = {"data_ms": 600, "agents_ms": 300, "signal_ms": 100}
        docs = [_doc(scene="deep_signal", token_source="estimate",
                     stages=stages) for _ in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, out, _ = _run_cli(["--deep-only", "--json", path],
                                    db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        # --deep-only 的文本仍只有深度分析段，但这三块照常写进 JSON。
        self.assertEqual(payload["token_source_mix"],
                         {"deep_signal": {"estimate": 3}})
        self.assertEqual(payload["stage_shares"]["deep_signal"]["n"], 3)
        self.assertIn("告警", payload["estimate_warning"])
        self.assertIn("n=3 ok=3 failed=0", out)
        self.assertNotIn("token_source 分布", out)
        self.assertNotIn("阶段占比", out)
        self.assertNotIn("告警", out)

    def test_scene_filter_narrows_new_blocks(self):
        docs = [_doc(scene="a", token_source="estimate"),
                _doc(scene="b", token_source="provider")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.json")
            code, _, _ = _run_cli(["--scene", "a", "--json", path],
                                  db=_FakeDB(_FakeCollection(docs)))
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["token_source_mix"],
                         {"a": {"estimate": 1}})
        self.assertEqual(payload["stage_shares"], {})
        # 1 条样本 < 门槛 3：告警不出现。
        self.assertIsNone(payload["estimate_warning"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
