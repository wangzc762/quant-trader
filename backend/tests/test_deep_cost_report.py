"""``backend.scripts.deep_cost_report`` 的单测：不连 Mongo、不读真实集合。

覆盖三层：

1. 纯函数：``summarize_docs`` / ``estimate_cost`` / ``model_warnings`` /
   ``render``（空输入、跨天、排序、平票、分位、金额边界、三种告警）；
2. CLI 契约：``--days`` 越界 / 非数字、``--price-*`` 非法、``--json`` 路径
   缺失、``--quiet``、``--scene`` 过滤、环境变量覆盖；
3. 故障路径：``get_db()`` 返回 None / 抛异常 / 读库抛异常，都必须返回 2、
   打 ``[fatal]``、且**不**出现 traceback。

CLI 一律 ``mock.patch("backend.db.get_db")``（脚本把连接延迟到 ``main()``），
并把 ``_now`` 钉在 ``NOW``，避免窗口随真实时间漂移导致测试过期。

跑法：``python -X utf8 -m unittest backend.tests.test_deep_cost_report -v``
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from backend.scripts import deep_cost_report as report

# 固定「现在」：2026-11-04 12:00 北京时间。窗口下界 = 2026-10-28 12:00。
NOW = datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc)
DEFAULT_CREATED = "2026-11-04T03:00:00.000+00:00"   # 北京时间 11-04 11:00


def _doc(scene="deep_signal", model="deepseek-v4.1-flash",
         prompt=100_000, completion=11_000, latency=350_000, ok=True,
         created_at=DEFAULT_CREATED, token_source=None, total_tokens=None):
    """一条 ``token_usage`` 文档，字段名与 ``llm_usage.record()`` 一致。"""
    doc = {
        "scene": scene,
        "model": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "latency_ms": latency,
        "ok": ok,
        "created_at": created_at,
    }
    if total_tokens is not None:
        doc["total_tokens"] = total_tokens
    if token_source is not None:
        doc["token_source"] = token_source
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
        docs = list(self.docs)
        # 复刻 Mongo 的等值过滤（脚本只按 scene 做等值条件）。
        scene = query.get("scene")
        if scene is not None:
            docs = [doc for doc in docs
                    if isinstance(doc, dict) and doc.get("scene") == scene]
        return docs


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


def _db(docs=None, error=None):
    return _FakeDB(_FakeCollection(docs, error=error))


def _run_cli(argv, *, db=None, env=None, get_db_error=None):
    """跑一次 ``main(argv)``，返回 ``(退出码, stdout, stderr)``。

    价格环境变量默认清空（用 ``env`` 显式注入），否则开发机上的
    ``QT_PRICE_*`` 会让金额断言随机失败。
    """
    out, err = io.StringIO(), io.StringIO()
    clean_env = {key: value for key, value in os.environ.items()
                 if key not in report._PRICE_ENV_KEYS}
    clean_env.update(env or {})
    db_kwargs = ({"side_effect": get_db_error} if get_db_error is not None
                 else {"return_value": db})
    with mock.patch.dict(os.environ, clean_env, clear=True), \
            mock.patch.object(report, "_now", return_value=NOW), \
            mock.patch("backend.db.get_db", **db_kwargs), \
            redirect_stdout(out), redirect_stderr(err):
        code = report.main(argv)
    return code, out.getvalue(), err.getvalue()


# ── summarize_docs ─────────────────────────────────────────────────────────

class SummarizeDocsTest(unittest.TestCase):
    def test_empty_input_returns_zero_totals(self):
        result = report.summarize_docs([])
        self.assertEqual(result["total"], {
            "calls": 0, "ok": 0, "failed": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "tokens": 0,
            "latency_p50": None, "latency_p90": None,
        })
        self.assertEqual(result["by_day"], [])
        self.assertEqual(result["by_model"], [])
        self.assertEqual(result["by_scene"], [])

    def test_non_dict_elements_are_skipped(self):
        result = report.summarize_docs([None, "x", 1, ["a"]])
        self.assertEqual(result["total"]["calls"], 0)

    def test_single_doc_totals(self):
        result = report.summarize_docs([_doc()])
        total = result["total"]
        self.assertEqual(total["calls"], 1)
        self.assertEqual(total["ok"], 1)
        self.assertEqual(total["failed"], 0)
        self.assertEqual(total["prompt_tokens"], 100_000)
        self.assertEqual(total["completion_tokens"], 11_000)
        self.assertEqual(total["tokens"], 111_000)
        # 单样本：p50 与 p90 都退化成该值，而不是 None / 0。
        self.assertEqual(total["latency_p50"], 350_000.0)
        self.assertEqual(total["latency_p90"], 350_000.0)

    def test_failed_call_counted_and_still_billed(self):
        result = report.summarize_docs(
            [_doc(ok=False, completion=0, latency=300_000)])
        self.assertEqual(result["total"]["failed"], 1)
        self.assertEqual(result["total"]["ok"], 0)
        self.assertEqual(result["total"]["tokens"], 100_000)

    def test_by_day_sorted_ascending(self):
        docs = [
            _doc(created_at="2026-11-04T03:00:00Z", prompt=300, completion=0),
            _doc(created_at="2026-11-02T03:00:00Z", prompt=100, completion=0),
            _doc(created_at="2026-11-03T03:00:00Z", prompt=200, completion=0),
        ]
        by_day = report.summarize_docs(docs)["by_day"]
        self.assertEqual([row["date"] for row in by_day],
                         ["2026-11-02", "2026-11-03", "2026-11-04"])
        self.assertEqual([row["tokens"] for row in by_day], [100, 200, 300])

    def test_by_day_uses_beijing_calendar_day(self):
        # UTC 11-03 20:30 = 北京 11-04 04:30，必须落到 11-04。
        docs = [_doc(created_at="2026-11-03T20:30:00Z", prompt=10)]
        by_day = report.summarize_docs(docs)["by_day"]
        self.assertEqual([row["date"] for row in by_day], ["2026-11-04"])

    def test_unparsable_timestamp_skips_by_day_only(self):
        docs = [_doc(created_at="not-a-time", prompt=500, completion=0)]
        result = report.summarize_docs(docs)
        self.assertEqual(result["total"]["tokens"], 500)
        self.assertEqual(result["by_day"], [])
        self.assertEqual(result["by_model"][0]["tokens"], 500)

    def test_by_model_sorted_by_tokens_desc(self):
        docs = [
            _doc(model="b", prompt=100, completion=0),
            _doc(model="a", prompt=300, completion=0),
            _doc(model="c", prompt=50, completion=0),
        ]
        by_model = report.summarize_docs(docs)["by_model"]
        self.assertEqual([row["model"] for row in by_model], ["a", "b", "c"])

    def test_by_model_ties_sorted_by_model_name(self):
        docs = [
            _doc(model="z", prompt=100, completion=0),
            _doc(model="a", prompt=100, completion=0),
        ]
        by_model = report.summarize_docs(docs)["by_model"]
        self.assertEqual([row["model"] for row in by_model], ["a", "z"])

    def test_missing_model_and_scene_use_unknown_group(self):
        docs = [{"prompt_tokens": 10, "completion_tokens": 0,
                 "latency_ms": 5, "ok": True, "created_at": DEFAULT_CREATED}]
        result = report.summarize_docs(docs)
        self.assertEqual(result["by_model"][0]["model"], "(unknown)")
        self.assertEqual(result["by_scene"][0]["scene"], "(unknown)")

    def test_by_scene_sorted_by_tokens_desc(self):
        docs = [
            _doc(scene="s2", prompt=100, completion=0),
            _doc(scene="s1", prompt=500, completion=0),
            _doc(scene="s3", prompt=50, completion=0),
        ]
        by_scene = report.summarize_docs(docs)["by_scene"]
        self.assertEqual([row["scene"] for row in by_scene], ["s1", "s2", "s3"])

    def test_negative_tokens_clamped_to_zero(self):
        result = report.summarize_docs([_doc(prompt=-5, completion=7)])
        self.assertEqual(result["total"]["prompt_tokens"], 0)
        self.assertEqual(result["total"]["completion_tokens"], 7)
        self.assertEqual(result["total"]["tokens"], 7)

    def test_total_tokens_only_doc_counts_as_prompt_side(self):
        doc = {"total_tokens": 5000, "latency_ms": 10, "ok": True,
               "scene": "deep_signal", "model": "m",
               "created_at": DEFAULT_CREATED}
        result = report.summarize_docs([doc])
        self.assertEqual(result["total"]["prompt_tokens"], 5000)
        self.assertEqual(result["total"]["tokens"], 5000)
        # 5000 × 2.0 / 1e6 = 0.01（全部按输入侧，保守下界）。
        self.assertEqual(result["by_model"][0]["cost"], 0.01)

    def test_prices_only_change_cost(self):
        docs = [_doc(prompt=1_000_000, completion=0)]
        cheap = report.summarize_docs(docs, price_in=1.0, price_out=0.0)
        normal = report.summarize_docs(docs)
        self.assertEqual(cheap["by_model"][0]["cost"], 1.0)
        self.assertEqual(normal["by_model"][0]["cost"], 2.0)
        self.assertEqual(cheap["total"]["tokens"], normal["total"]["tokens"])
        self.assertEqual(normal["by_model"][0]["cost"], 2.0)


# ── estimate_cost ──────────────────────────────────────────────────────────

class EstimateCostTest(unittest.TestCase):
    def test_zero_tokens_cost_nothing(self):
        self.assertEqual(report.estimate_cost(0, 0, 2.0, 8.0), 0.0)

    def test_million_tokens_at_unit_price(self):
        self.assertEqual(report.estimate_cost(1_000_000, 0, 2.0, 8.0), 2.0)
        self.assertEqual(report.estimate_cost(0, 1_000_000, 2.0, 8.0), 8.0)
        self.assertEqual(report.estimate_cost(1_000_000, 1_000_000, 2.0, 8.0),
                         10.0)

    def test_negative_price_side_counts_as_zero(self):
        # 输入单价为负 → 输入侧按 0；输出侧照常计费。
        self.assertEqual(report.estimate_cost(1_000_000, 1_000_000, -2.0, 8.0),
                         8.0)
        self.assertEqual(report.estimate_cost(1_000_000, 1_000_000, 2.0, -8.0),
                         2.0)
        self.assertEqual(report.estimate_cost(10, 10, -1.0, -1.0), 0.0)

    def test_negative_tokens_count_as_zero(self):
        self.assertEqual(report.estimate_cost(-100, 0, 2.0, 8.0), 0.0)
        self.assertEqual(report.estimate_cost(-100, -100, 2.0, 8.0), 0.0)

    def test_fractional_units(self):
        # 500 token × 2 元/M = 0.001；250 token × 8 元/M = 0.002。
        self.assertAlmostEqual(
            report.estimate_cost(500, 250, 2.0, 8.0), 0.003, places=12)
        self.assertAlmostEqual(
            report.estimate_cost(1, 1, 0.5, 0.25), 0.00000075, places=12)


# ── 分位 ───────────────────────────────────────────────────────────────────

class PercentileTest(unittest.TestCase):
    def test_even_sample_p50_is_midpoint(self):
        result = report.summarize_docs(
            [_doc(latency=100), _doc(latency=200)])
        self.assertEqual(result["total"]["latency_p50"], 150.0)
        self.assertEqual(result["total"]["latency_p90"], 190.0)

    def test_p90_interpolates(self):
        result = report.summarize_docs(
            [_doc(latency=300), _doc(latency=100), _doc(latency=200)])
        self.assertEqual(result["total"]["latency_p50"], 200.0)
        self.assertEqual(result["total"]["latency_p90"], 280.0)

    def test_single_sample_is_itself(self):
        result = report.summarize_docs([_doc(latency=1234)])
        self.assertEqual(result["total"]["latency_p50"], 1234.0)
        self.assertEqual(result["total"]["latency_p90"], 1234.0)

    def test_bad_latencies_are_ignored(self):
        docs = [_doc(latency=None), _doc(latency="abc"), _doc(latency=float("nan")),
                _doc(latency=-5), _doc(latency=True)]
        self.assertIsNone(report.summarize_docs(docs)["total"]["latency_p50"])

    def test_no_latency_samples_is_none_not_zero(self):
        docs = [{"prompt_tokens": 10, "completion_tokens": 0, "ok": True,
                 "created_at": DEFAULT_CREATED}]
        result = report.summarize_docs(docs)
        self.assertIsNone(result["total"]["latency_p50"])
        self.assertIsNone(result["total"]["latency_p90"])


# ── model_warnings ─────────────────────────────────────────────────────────

class ModelWarningsTest(unittest.TestCase):
    def test_deep_recorded_as_quick_model_warns(self):
        warnings = report.model_warnings(
            [_doc(model="deepseek-v4.1-flash")], "deepseek-v4.1-flash",
            "deepseek-reasoner")
        self.assertEqual(len(warnings), 1)
        self.assertIn("deep_signal 记成了快速模型", warnings[0])
        self.assertIn("deepseek-v4.1-flash", warnings[0])

    def test_no_warning_when_deep_and_quick_share_a_name(self):
        # 生产实测：opencode 下 deep 与 quick 都是 deepseek-v4.1-flash，
        # 这时「deep 记成 quick」没有成本后果，报警只会制造噪音。
        warnings = report.model_warnings(
            [_doc(model="deepseek-v4.1-flash")], "deepseek-v4.1-flash",
            "deepseek-v4.1-flash")
        self.assertEqual(warnings, [])

    def test_unknown_deep_model_skips_rule_one(self):
        warnings = report.model_warnings(
            [_doc(model="deepseek-v4.1-flash")], "deepseek-v4.1-flash")
        self.assertEqual(warnings, [])

    def test_no_warning_when_deep_model_differs(self):
        warnings = report.model_warnings(
            [_doc(model="deepseek-reasoner")], "deepseek-v4.1-flash")
        self.assertEqual(warnings, [])

    def test_quick_scene_with_quick_model_is_not_a_problem(self):
        # 快速分析用快速模型是正常的：① 只针对 deep_signal。
        docs = [_doc(scene="quick_analysis", model="deepseek-v4.1-flash")]
        self.assertEqual(
            report.model_warnings(docs, "deepseek-v4.1-flash"), [])

    def test_mixed_models_in_same_scene_warns(self):
        docs = [_doc(scene="quick_analysis", model="model-a"),
                _doc(scene="quick_analysis", model="model-b")]
        warnings = report.model_warnings(docs, "unrelated")
        self.assertEqual(len(warnings), 1)
        self.assertIn("scene 'quick_analysis' 混用了 2 个模型", warnings[0])

    def test_single_model_scene_no_mixing_warning(self):
        docs = [_doc(scene="quick_analysis", model="model-a"),
                _doc(scene="quick_analysis", model="model-a")]
        self.assertEqual(report.model_warnings(docs, "unrelated"), [])

    def test_estimate_share_at_threshold_warns(self):
        docs = [_doc(token_source="estimate") for _ in range(3)]
        warnings = report.model_warnings(docs, "unrelated")
        self.assertEqual(len(warnings), 1)
        self.assertIn("token_source='estimate' 占 3/3", warnings[0])

    def test_estimate_share_below_threshold_no_warning(self):
        docs = [_doc(token_source="estimate"),
                _doc(token_source="provider"),
                _doc(token_source="provider")]
        self.assertEqual(report.model_warnings(docs, "unrelated"), [])

    def test_estimate_high_share_but_small_sample_no_warning(self):
        docs = [_doc(token_source="estimate") for _ in range(2)]
        self.assertEqual(report.model_warnings(docs, "unrelated"), [])

    def test_empty_docs_no_warnings(self):
        self.assertEqual(report.model_warnings([], "qm"), [])
        self.assertEqual(report.model_warnings(None, "qm"), [])

    def test_warning_order_is_1_2_3(self):
        docs = [
            _doc(scene="deep_signal", model="deepseek-v4.1-flash",
                 token_source="estimate"),
            _doc(scene="deep_signal", model="deepseek-reasoner",
                 token_source="estimate"),
            _doc(scene="quick_analysis", model="deepseek-chat",
                 token_source="provider"),
        ]
        warnings = report.model_warnings(docs, "deepseek-v4.1-flash",
                                         "deepseek-reasoner")
        self.assertEqual(len(warnings), 3)
        self.assertIn("deep_signal 记成了快速模型", warnings[0])
        self.assertIn("混用了", warnings[1])
        self.assertIn("estimate", warnings[2])


# ── render ─────────────────────────────────────────────────────────────────

class DeepCostRenderTest(unittest.TestCase):
    def _report(self, docs=None):
        result = report.summarize_docs(docs if docs is not None else [_doc()])
        result["days"] = 7
        result["scene"] = "deep_signal"
        return result

    def test_render_contains_key_fields(self):
        text = report.render(self._report(),
                             prices={"in": 2.0, "out": 8.0},
                             warnings=["w1"])
        self.assertIn("最近 7 天", text)
        self.assertIn("scene=deep_signal", text)
        self.assertIn("调用：1 次（成功 1 / 失败 0）", text)
        self.assertIn("111,000", text)
        self.assertIn("¥0.2880", text)
        self.assertIn("p50 350,000 ms", text)
        self.assertIn("p90 350,000 ms", text)
        self.assertIn("按天", text)
        self.assertIn("按模型", text)
        self.assertIn("告警：", text)
        self.assertIn("w1", text)

    def test_render_empty_report(self):
        text = report.render(self._report([]),
                             prices={"in": 2.0, "out": 8.0}, warnings=[])
        self.assertIn("调用：0 次", text)
        self.assertIn("（无记录）", text)
        self.assertIn("p50 —", text)
        self.assertIn("告警：无", text)
        self.assertIn("窗口内没有记录", text)

    def test_render_lists_each_warning(self):
        text = report.render(self._report(),
                             prices={"in": 2.0, "out": 8.0},
                             warnings=["第一条", "第二条"])
        self.assertIn("  - 第一条", text)
        self.assertIn("  - 第二条", text)
        self.assertNotIn("告警：无", text)

    def test_render_uses_given_prices(self):
        docs = [_doc(prompt=1_000_000, completion=0, latency=1)]
        text = report.render(self._report(docs),
                             prices={"in": 1.5, "out": 8.0}, warnings=[])
        self.assertIn("¥1.5000", text)
        self.assertIn("输入 1.50 元/百万 token", text)


# ── CLI ────────────────────────────────────────────────────────────────────

class CliArgumentTest(unittest.TestCase):
    def test_help_lists_all_options(self):
        text = report._build_parser().format_help()
        for option in ("--days", "--scene", "--price-in", "--price-out",
                       "--quick-model", "--json", "--quiet"):
            self.assertIn(option, text)
        self.assertIn("deep_cost_report", text)

    def test_days_out_of_range_returns_2(self):
        for value in ("0", "366", "-1"):
            code, out, err = _run_cli(["--days", value])
            self.assertEqual(code, 2, value)
            self.assertIn("[fatal]", err)
            self.assertIn("--days", err)
            self.assertEqual(out, "")

    def test_non_numeric_days_returns_2(self):
        code, out, err = _run_cli(["--days", "abc"])
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertEqual(out, "")

    def test_non_numeric_price_returns_2(self):
        for argv in (["--price-in", "abc"], ["--price-out", "nan"],
                     ["--price-in", "-1"]):
            code, _, err = _run_cli(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("[fatal]", err)

    def test_json_missing_directory_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing", "cost.json")
            code, out, err = _run_cli(["--json", path], db=_db([]))
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertIn("目录不存在", err)
        self.assertEqual(out, "")

    def test_unknown_option_returns_2(self):
        code, _, err = _run_cli(["--nope"])
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)


class CliMongoFailureTest(unittest.TestCase):
    def test_get_db_none_returns_2_without_traceback(self):
        code, out, err = _run_cli(["--days", "3"])
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertIn("Mongo", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(out, "")

    def test_get_db_exception_returns_2_without_traceback(self):
        code, _, err = _run_cli([], get_db_error=RuntimeError("boom-connect"))
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertIn("boom-connect", err)
        self.assertNotIn("Traceback", err)

    def test_read_failure_returns_2_without_traceback(self):
        code, _, err = _run_cli([], db=_db(error=RuntimeError("boom-read")))
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertIn("boom-read", err)
        self.assertNotIn("Traceback", err)


class CliReportTest(unittest.TestCase):
    def test_empty_window_exits_zero(self):
        code, out, _ = _run_cli([], db=_db([]))
        self.assertEqual(code, 0)
        self.assertIn("调用：0 次", out)
        self.assertIn("告警：无", out)

    def test_default_scene_filters_other_scenes(self):
        docs = [_doc(),
                _doc(scene="quick_analysis", model="deepseek-chat",
                     prompt=1000, completion=100)]
        code, out, _ = _run_cli([], db=_db(docs))
        self.assertEqual(code, 0)
        self.assertIn("调用：1 次", out)
        self.assertIn("111,000", out)

    def test_scene_option_selects_other_scene(self):
        docs = [_doc(),
                _doc(scene="quick_analysis", model="deepseek-chat",
                     prompt=1000, completion=100)]
        code, out, _ = _run_cli(["--scene", "quick_analysis"], db=_db(docs))
        self.assertEqual(code, 0)
        self.assertIn("scene=quick_analysis", out)
        self.assertIn("调用：1 次", out)
        self.assertIn("1,100", out)

    def test_empty_scene_means_all_scenes(self):
        docs = [_doc(),
                _doc(scene="quick_analysis", model="deepseek-chat",
                     prompt=1000, completion=100)]
        code, out, _ = _run_cli(["--scene", ""], db=_db(docs))
        self.assertEqual(code, 0)
        self.assertIn("调用：2 次", out)

    def test_quiet_prints_single_line(self):
        code, out, _ = _run_cli(["--quiet"], db=_db([_doc()]))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("次调用", out)
        self.assertIn("111,000 token", out)
        self.assertNotIn("按天", out)

    def test_query_contains_window_and_scene(self):
        collection = _FakeCollection([])
        _run_cli(["--days", "3"], db=_FakeDB(collection))
        self.assertEqual(collection.queries[0][0]["scene"], "deep_signal")
        self.assertIn("$or", collection.queries[0][0])
        self.assertEqual(collection.queries[0][1]["_id"], 0)

    def test_quick_model_flag_controls_warning(self):
        docs = [_doc(model="deepseek-v4.1-flash")]
        code, out, _ = _run_cli([], db=_db(docs))
        self.assertEqual(code, 0)
        self.assertIn("deep_signal 记成了快速模型", out)

        code, out, _ = _run_cli(["--quick-model", "other-model"], db=_db(docs))
        self.assertEqual(code, 0)
        self.assertNotIn("deep_signal 记成了快速模型", out)
        self.assertIn("告警：无", out)


class CliJsonTest(unittest.TestCase):
    def _load(self, argv, docs, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cost.json")
            code, out, err = _run_cli(list(argv) + ["--json", path],
                                      db=_db(docs), env=env)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        return code, out, err, payload

    def test_json_structure(self):
        # 用 reasoner 记账：本用例只验证结构，不想叠加 ① 号告警。
        code, out, _, payload = self._load([], [_doc(model="deepseek-reasoner")])
        self.assertEqual(code, 0)
        for key in ("generated_at", "days", "scene", "quick_model", "prices",
                    "window", "total", "by_day", "by_model", "by_scene",
                    "warnings"):
            self.assertIn(key, payload)
        self.assertEqual(payload["days"], 7)
        self.assertEqual(payload["scene"], "deep_signal")
        self.assertEqual(payload["quick_model"], "deepseek-v4.1-flash")
        self.assertEqual(payload["prices"]["in"], 2.0)
        self.assertEqual(payload["prices"]["out"], 8.0)
        self.assertEqual(payload["total"]["calls"], 1)
        self.assertEqual(payload["total"]["tokens"], 111_000)
        self.assertEqual(payload["by_day"][0]["date"], "2026-11-04")
        self.assertEqual(payload["by_day"][0]["cost"], 0.288)
        self.assertEqual(payload["by_model"][0]["model"], "deepseek-reasoner")
        self.assertEqual(payload["warnings"], [])
        self.assertIn("since", payload["window"])
        self.assertIn("until", payload["window"])
        self.assertIn("JSON 已写入", out)

    def test_json_carries_warnings(self):
        code, _, _, payload = self._load([], [_doc()])
        self.assertEqual(code, 0)
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertIn("记成了快速模型", payload["warnings"][0])

    def test_json_written_before_text(self):
        # 写 JSON 失败时不应先打半张报表 —— 这里用合法路径验证正常路径。
        code, out, _, _ = self._load([], [])
        self.assertEqual(code, 0)
        self.assertIn("JSON 已写入", out)

    def test_env_price_override(self):
        code, _, err, payload = self._load(
            [], [_doc(prompt=1_000_000, completion=0)],
            env={report.PRICE_IN_ENV: "3.5"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["prices"]["in"], 3.5)
        self.assertEqual(payload["by_model"][0]["cost"], 3.5)
        self.assertNotIn("[warn]", err)

    def test_cli_price_beats_env(self):
        code, _, _, payload = self._load(
            ["--price-in", "1.0"], [_doc(prompt=1_000_000, completion=0)],
            env={report.PRICE_IN_ENV: "9.0"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["prices"]["in"], 1.0)
        self.assertEqual(payload["by_model"][0]["cost"], 1.0)

    def test_invalid_env_falls_back_with_warning(self):
        code, _, err, payload = self._load(
            [], [_doc()], env={report.PRICE_IN_ENV: "abc"})
        self.assertEqual(code, 0)
        self.assertIn("[warn]", err)
        self.assertEqual(payload["prices"]["in"], 2.0)

    def test_scene_filter_reflected_in_json(self):
        docs = [_doc(),
                _doc(scene="quick_analysis", model="deepseek-chat")]
        code, _, _, payload = self._load(["--scene", "quick_analysis"], docs)
        self.assertEqual(code, 0)
        self.assertEqual(payload["scene"], "quick_analysis")
        self.assertEqual(payload["total"]["calls"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
