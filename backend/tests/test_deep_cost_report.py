"""``backend.scripts.deep_cost_report`` 的单测：不连 Mongo、不读真实集合。

覆盖四层：

1. 纯函数：``summarize_docs`` / ``estimate_cost`` / ``model_warnings`` /
   ``render``（空输入、跨天、排序、平票、分位、金额边界、三种告警）；
2. CLI 契约：``--days`` 越界 / 非数字、``--price-*`` 非法、``--json`` 路径
   缺失、``--quiet``、``--scene`` 过滤、环境变量覆盖；
3. 故障路径：``get_db()`` 返回 None / 抛异常 / 读库抛异常，都必须返回 2、
   打 ``[fatal]``、且**不**出现 traceback；
4. 多 scene 口径：``--scene all`` 汇总五个 scene、``--scene a,b`` 多选、
   未知 scene 退 0 条但退出码仍是 0、``scene_breakdown`` 的排序与空输入、
   单价 0 / 负数按 0 计，以及**默认路径（不传 ``--scene``）逐字节不变**的
   快照（``DEFAULT_OUTPUT_SNAPSHOT``，改动前抓的真实输出）。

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

# 计价口径的唯一来源：脚本把单价与金额都委托给它（一致性由
# test_deep_cost_report_price 专门钉住）。
from backend.engine import deep_budget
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


# 台账里现有的五个 scene（顺序只用于遍历，断言一律按报表自己的排序）。
SCENES = ("deep_signal", "news_assess", "candidate_review",
          "email_digest", "ab_fast_quick")


def _five_scene_docs():
    """五个 scene 各一条，token / 金额 / 占比都能手算。

    合计：token = 1,000,000 + 500,000 + 250,000 + 125,000 + 100,000
    = **1,975,000**；金额 = 2.0 + 1.0 + 0.5 + 1.0 + 0.2 = **4.7** 元
    （news_assess 只有 125,000 输出 token × 8 元/M = 1.0）。
    """
    return [
        _doc(scene="deep_signal", model="deepseek-reasoner",
             prompt=1_000_000, completion=0, latency=300_000,
             token_source="provider"),
        _doc(scene="candidate_review", model="deepseek-chat",
             prompt=500_000, completion=0, latency=200_000,
             token_source="provider"),
        _doc(scene="email_digest", model="deepseek-chat",
             prompt=250_000, completion=0, latency=100_000,
             token_source="estimate"),
        _doc(scene="news_assess", model="deepseek-chat",
             prompt=0, completion=125_000, latency=50_000,
             token_source="provider"),
        _doc(scene="ab_fast_quick", model="deepseek-chat",
             prompt=100_000, completion=0, latency=10_000,
             token_source="provider"),
    ]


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
        # 复刻 Mongo 的 scene 条件：等值（单选）与 $in（多选）两种。
        scene = query.get("scene")
        if isinstance(scene, dict) and "$in" in scene:
            allowed = set(scene["$in"])
            docs = [doc for doc in docs
                    if isinstance(doc, dict) and doc.get("scene") in allowed]
        elif scene is not None:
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

    def test_sub_cent_amounts_round_like_deep_budget(self):
        # 500 token × 2 元/M + 250 token × 8 元/M = 0.003 元。deep_budget 按分
        # 舍入（0.0），脚本现在走同一条代码路径，所以也必须是 0.0 —— 以前这里
        # 断言的是「全精度 0.003」，两套口径统一后该精度不再存在（见
        # test_deep_cost_report_price 的逐位相等断言）。
        self.assertEqual(
            report.estimate_cost(500, 250, 2.0, 8.0),
            deep_budget.estimate_cost(500, 250, price_in=2.0, price_out=8.0))
        self.assertEqual(report.estimate_cost(500, 250, 2.0, 8.0), 0.0)
        # 够一分钱的零头照常保留，且仍与 deep_budget 一致。
        self.assertEqual(report.estimate_cost(1_000_000, 0, 0.5, 0.25), 0.5)
        self.assertEqual(
            report.estimate_cost(12_345, 6_789, 2.0, 8.0),
            deep_budget.estimate_cost(12_345, 6_789, price_in=2.0,
                                      price_out=8.0))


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
        # 金额与 deep_budget 同口径（按分舍入）：0.288 元 → 0.29，展示补到 4 位。
        self.assertIn("¥0.2900", text)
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
        # 值跟着 deep_budget 的舍入走（0.288 → 0.29），键名与结构不变。
        self.assertEqual(payload["by_day"][0]["cost"],
                         deep_budget.estimate_cost(100_000, 11_000,
                                                   price_in=2.0, price_out=8.0))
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
            env={deep_budget.PRICE_IN_ENV: "3.5"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["prices"]["in"], 3.5)
        self.assertEqual(payload["by_model"][0]["cost"], 3.5)
        self.assertNotIn("[warn]", err)

    def test_cli_price_beats_env(self):
        code, _, _, payload = self._load(
            ["--price-in", "1.0"], [_doc(prompt=1_000_000, completion=0)],
            env={deep_budget.PRICE_IN_ENV: "9.0"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["prices"]["in"], 1.0)
        self.assertEqual(payload["by_model"][0]["cost"], 1.0)

    def test_invalid_env_falls_back_with_warning(self):
        code, _, err, payload = self._load(
            [], [_doc()], env={deep_budget.PRICE_IN_ENV: "abc"})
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


# ── scene_breakdown / estimate_share ───────────────────────────────────────

class SceneBreakdownTest(unittest.TestCase):
    def test_empty_input_returns_empty_dict(self):
        self.assertEqual(report.scene_breakdown([]), {})
        self.assertEqual(report.scene_breakdown(None), {})
        self.assertEqual(report.scene_breakdown([None, "x", 1, ["a"]]), {})

    def test_five_scene_totals_hand_computed(self):
        result = report.scene_breakdown(_five_scene_docs())
        # tokens 降序；news_assess 与 ab_fast_quick 不并列，无需平票规则。
        self.assertEqual(list(result), ["deep_signal", "candidate_review",
                                        "email_digest", "news_assess",
                                        "ab_fast_quick"])
        self.assertEqual(result["deep_signal"],
                         {"n": 1, "tokens": 1_000_000, "cost": 2.0,
                          "p50_ms": 300_000.0})
        self.assertEqual(result["news_assess"],
                         {"n": 1, "tokens": 125_000, "cost": 1.0,
                          "p50_ms": 50_000.0})
        self.assertEqual(result["ab_fast_quick"],
                         {"n": 1, "tokens": 100_000, "cost": 0.2,
                          "p50_ms": 10_000.0})
        self.assertEqual(sum(row["n"] for row in result.values()), 5)
        self.assertEqual(sum(row["tokens"] for row in result.values()), 1_975_000)
        self.assertAlmostEqual(sum(row["cost"] for row in result.values()),
                               4.7, places=6)

    def test_sort_is_tokens_desc_then_scene_name_asc(self):
        docs = [
            _doc(scene="zeta", prompt=100, completion=0),
            _doc(scene="alpha", prompt=100, completion=0),
            _doc(scene="beta", prompt=900, completion=0),
        ]
        self.assertEqual(list(report.scene_breakdown(docs)),
                         ["beta", "alpha", "zeta"])

    def test_p50_is_per_scene(self):
        docs = [
            _doc(scene="s", latency=100),
            _doc(scene="s", latency=200),
            _doc(scene="s", latency=300),
            _doc(scene="t", latency=None),
        ]
        result = report.scene_breakdown(docs)
        self.assertEqual(result["s"]["p50_ms"], 200.0)
        # 没有样本是 None，不是 0 —— 「没测到」和「0 ms」必须能区分。
        self.assertIsNone(result["t"]["p50_ms"])

    def test_missing_scene_uses_unknown_group(self):
        result = report.scene_breakdown(
            [{"prompt_tokens": 10, "completion_tokens": 0}])
        self.assertEqual(list(result), ["(unknown)"])
        self.assertEqual(result["(unknown)"]["tokens"], 10)

    def test_zero_prices_cost_zero(self):
        result = report.scene_breakdown(_five_scene_docs(),
                                        price_in=0.0, price_out=0.0)
        self.assertEqual({row["cost"] for row in result.values()}, {0.0})
        self.assertEqual(sum(row["tokens"] for row in result.values()), 1_975_000)

    def test_negative_prices_treated_as_zero(self):
        for price_in, price_out in ((-2.0, -8.0), (-1.0, 0.0), (0.0, -8.0)):
            result = report.scene_breakdown(_five_scene_docs(),
                                            price_in=price_in,
                                            price_out=price_out)
            self.assertEqual({row["cost"] for row in result.values()}, {0.0},
                             (price_in, price_out))

    def test_output_side_price_zero_keeps_completion_tokens(self):
        # 输入 2 元、输出 0 元：news_assess 只有输出 token，金额必须是 0。
        result = report.scene_breakdown(_five_scene_docs(),
                                        price_in=2.0, price_out=0.0)
        self.assertEqual(result["news_assess"],
                         {"n": 1, "tokens": 125_000, "cost": 0.0,
                          "p50_ms": 50_000.0})
        self.assertEqual(result["deep_signal"]["cost"], 2.0)


class EstimateShareTest(unittest.TestCase):
    def test_counts_and_shares(self):
        docs = [
            _doc(scene="deep_signal", prompt=100, completion=0,
                 token_source="estimate"),
            _doc(scene="news_assess", prompt=300, completion=0,
                 token_source="provider"),
        ]
        self.assertEqual(report.estimate_share(docs), {
            "calls": 2, "estimated_calls": 1, "tokens": 400,
            "estimated_tokens": 100, "call_share": 0.5, "token_share": 0.25,
        })

    def test_empty_input_shares_are_none(self):
        result = report.estimate_share([])
        self.assertEqual(result["calls"], 0)
        self.assertEqual(result["estimated_calls"], 0)
        self.assertIsNone(result["call_share"])
        self.assertIsNone(result["token_share"])

    def test_missing_token_source_is_not_estimate(self):
        result = report.estimate_share([_doc()])
        self.assertEqual(result["estimated_calls"], 0)
        self.assertEqual(result["call_share"], 0.0)


class SummarizeDocsSceneFilterTest(unittest.TestCase):
    def test_no_scene_argument_still_means_all(self):
        self.assertEqual(report.summarize_docs(_five_scene_docs())["total"]["calls"], 5)
        self.assertEqual(report.summarize_docs(_five_scene_docs(),
                                               scene=None)["total"]["calls"], 5)

    def test_single_scene_filter(self):
        result = report.summarize_docs(_five_scene_docs(), scene="news_assess")
        self.assertEqual(result["total"]["calls"], 1)
        self.assertEqual(result["total"]["tokens"], 125_000)
        self.assertEqual(result["total"]["completion_tokens"], 125_000)
        self.assertEqual([row["scene"] for row in result["by_scene"]],
                         ["news_assess"])

    def test_multi_scene_string_and_list_agree(self):
        docs = _five_scene_docs()
        one = report.summarize_docs(docs, scene="news_assess,email_digest")
        two = report.summarize_docs(docs, scene=["news_assess", "email_digest"])
        self.assertEqual(one, two)
        self.assertEqual(one["total"]["calls"], 2)
        self.assertEqual(one["total"]["tokens"], 375_000)

    def test_all_and_empty_mean_no_filter(self):
        docs = _five_scene_docs()
        for value in ("all", "ALL", " all ", "", None, ["all"],
                      "deep_signal,all"):
            self.assertEqual(
                report.summarize_docs(docs, scene=value)["total"]["calls"], 5,
                value)

    def test_unknown_scene_yields_empty_report(self):
        result = report.summarize_docs(_five_scene_docs(), scene="nope")
        self.assertEqual(result["total"]["calls"], 0)
        self.assertEqual(result["total"]["tokens"], 0)
        self.assertEqual(result["by_day"], [])
        self.assertEqual(result["by_model"], [])
        self.assertEqual(result["by_scene"], [])

    def test_filter_applies_before_aggregation(self):
        result = report.summarize_docs(_five_scene_docs(), scene="email_digest")
        self.assertEqual(result["total"]["calls"], 1)
        self.assertEqual(result["total"]["tokens"], 250_000)
        self.assertEqual([row["model"] for row in result["by_model"]],
                         ["deepseek-chat"])
        self.assertEqual([row["date"] for row in result["by_day"]],
                         ["2026-11-04"])


# ── CLI：--scene all / 逗号多选 / 未知 scene ────────────────────────────────

def _run_json(argv, docs, env=None):
    """跑一次带 ``--json`` 的 CLI，返回 ``(退出码, stdout, stderr, payload)``。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cost.json")
        code, out, err = _run_cli(list(argv) + ["--json", path],
                                  db=_db(docs), env=env)
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    return code, out, err, payload


class SceneAllCliTest(unittest.TestCase):
    def test_all_aggregates_five_scenes(self):
        code, out, err = _run_cli(
            ["--scene", "all", "--deep-model", "deepseek-reasoner"],
            db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("全部 scene", out)
        self.assertIn("调用：5 次（成功 5 / 失败 0）", out)
        self.assertIn("Token：1,975,000（输入 1,850,000 / 输出 125,000）", out)
        self.assertIn("金额：¥4.7000", out)
        # 每个 scene 都出现在表里，且金额按 --price-in/--price-out 折算。
        table = out[out.index("按 scene（"):]
        for line in ("deep_signal", "candidate_review", "email_digest",
                     "news_assess", "ab_fast_quick"):
            self.assertIn(line, table)
        self.assertIn("¥2.0000", table)      # deep_signal 1,000,000 × 2 元/M
        self.assertIn("¥1.0000", table)      # candidate_review 500,000 × 2
        self.assertIn("¥0.5000", table)      # email_digest 250,000 × 2
        self.assertIn("¥0.2000", table)      # ab_fast_quick 100,000 × 2
        self.assertIn("合计：5 次 / 1,975,000 token / ¥4.7000", table)
        self.assertEqual(err.count("[warn]"), 0)     # 五个都是已知 scene

    def test_all_uses_no_scene_condition_in_query(self):
        collection = _FakeCollection([])
        _run_cli(["--scene", "all"], db=_FakeDB(collection))
        self.assertNotIn("scene", collection.queries[0][0])

    def test_all_quiet_prints_totals_for_every_scene(self):
        code, out, _ = _run_cli(["--scene", "all", "--quiet"],
                                db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("全部 scene", out)
        self.assertIn("5 次调用", out)
        self.assertIn("1,975,000 token", out)
        self.assertIn("¥4.7000", out)

    def test_all_json_scenes_breakdown(self):
        code, _, _, payload = _run_json(
            ["--scene", "all", "--deep-model", "deepseek-reasoner"],
            _five_scene_docs())
        self.assertEqual(code, 0)
        scenes = payload["scenes"]
        self.assertEqual(list(scenes), ["deep_signal", "candidate_review",
                                       "email_digest", "news_assess",
                                       "ab_fast_quick"])
        self.assertEqual(scenes["deep_signal"],
                         {"n": 1, "tokens": 1_000_000, "cost": 2.0,
                          "p50_ms": 300_000.0})
        self.assertEqual(sum(row["n"] for row in scenes.values()), 5)
        self.assertEqual(sum(row["tokens"] for row in scenes.values()),
                         1_975_000)
        self.assertAlmostEqual(sum(row["cost"] for row in scenes.values()),
                               4.7, places=6)
        # --scene all 等价于「不过滤」：既有 scene 键为 null。
        self.assertIsNone(payload["scene"])
        # 既有键一个不少（新增 scenes 不能顶掉旧结构）。
        for key in ("generated_at", "days", "quick_model", "deep_model",
                    "prices", "window", "total", "by_day", "by_model",
                    "by_scene", "warnings"):
            self.assertIn(key, payload)
        self.assertEqual(payload["total"]["tokens"], 1_975_000)

    def test_all_with_no_docs_renders_empty_table(self):
        code, out, err = _run_cli(["--scene", "all"], db=_db([]))
        self.assertEqual(code, 0)
        self.assertIn("调用：0 次", out)
        self.assertIn("按 scene（", out)
        self.assertIn("（无记录）", out)
        # 没显式改口径（all 之外的 0 条才提示），这里不该有 0 条告警。
        self.assertNotIn("过滤后 0 条", err)


class SceneMultiSelectCliTest(unittest.TestCase):
    def test_two_scenes_only(self):
        code, out, _ = _run_cli(["--scene", "news_assess,email_digest"],
                                db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("scene=news_assess,email_digest", out)
        self.assertIn("调用：2 次", out)
        self.assertIn("375,000", out)        # 125,000 + 250,000
        self.assertIn("¥1.5000", out)        # 1.0 + 0.5
        for other in ("deep_signal", "candidate_review", "ab_fast_quick"):
            self.assertNotIn(other, out)
        # 多选不打印「按 scene」对齐表（那是 --scene all 的专属视图）。
        self.assertNotIn("按 scene（", out)

    def test_query_uses_in_operator(self):
        collection = _FakeCollection([])
        _run_cli(["--scene", "news_assess,email_digest"],
                 db=_FakeDB(collection))
        self.assertEqual(collection.queries[0][0]["scene"],
                         {"$in": ["news_assess", "email_digest"]})

    def test_whitespace_and_duplicates_are_normalized(self):
        code, out, _ = _run_cli(
            ["--scene", " news_assess , email_digest ,,news_assess "],
            db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("调用：2 次", out)
        self.assertIn("scene=news_assess,email_digest", out)

    def test_three_scenes_sum(self):
        code, out, _ = _run_cli(
            ["--scene", "deep_signal,candidate_review,email_digest"],
            db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("调用：3 次", out)
        self.assertIn("1,750,000", out)      # 1,000,000 + 500,000 + 250,000
        self.assertIn("¥3.5000", out)        # 2.0 + 1.0 + 0.5


class UnknownSceneCliTest(unittest.TestCase):
    def test_unknown_scene_is_zero_rows_with_exit_zero(self):
        code, out, err = _run_cli(["--scene", "brand_new_scene"],
                                  db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("scene=brand_new_scene", out)
        self.assertIn("调用：0 次", out)
        self.assertIn("告警：无", out)
        # stderr 只有提示，没有栈。
        self.assertNotIn("Traceback", err)
        self.assertNotIn("[fatal]", err)
        self.assertIn("[warn]", err)
        self.assertIn("brand_new_scene", err)
        self.assertIn("不在已知 scene 列表里", err)
        self.assertIn("过滤后 0 条", err)

    def test_unknown_scene_json_has_empty_scenes(self):
        code, _, _, payload = _run_json(["--scene", "brand_new_scene"],
                                        _five_scene_docs())
        self.assertEqual(code, 0)
        self.assertEqual(payload["scenes"], {})
        self.assertEqual(payload["total"]["calls"], 0)
        self.assertEqual(payload["by_scene"], [])

    def test_known_scene_with_no_data_still_exit_zero(self):
        # ab_fast_quick 是已知 scene，但窗口里只有 deep_signal：0 条 + 提示。
        code, out, err = _run_cli(["--scene", "ab_fast_quick"],
                                  db=_db([_doc()]))
        self.assertEqual(code, 0)
        self.assertIn("调用：0 次", out)
        self.assertIn("过滤后 0 条", err)
        self.assertNotIn("不在已知 scene 列表里", err)

    def test_default_scene_with_empty_window_has_no_zero_row_warning(self):
        # 默认口径没变：空窗口是正常结论，不该额外打「过滤后 0 条」。
        code, _, err = _run_cli([], db=_db([]))
        self.assertEqual(code, 0)
        self.assertNotIn("过滤后 0 条", err)

    def test_help_mentions_all_and_comma(self):
        text = report._build_parser().format_help()
        self.assertIn("all", text)
        self.assertIn("逗号", text)


class ScenePriceCliTest(unittest.TestCase):
    def test_zero_prices_render_zero_cost_and_dash_shares(self):
        code, out, _ = _run_cli(
            ["--scene", "all", "--price-in", "0", "--price-out", "0"],
            db=_db(_five_scene_docs()))
        self.assertEqual(code, 0)
        self.assertIn("金额：¥0.0000", out)
        self.assertIn("100.0%", out)          # token 占比仍算得出来
        table = out[out.index("按 scene（"):]
        self.assertIn("—", table)             # 金额分母为 0 → 占比打「—」

    def test_zero_prices_json_cost_zero(self):
        code, _, _, payload = _run_json(
            ["--scene", "all", "--price-in", "0", "--price-out", "0"],
            _five_scene_docs())
        self.assertEqual(code, 0)
        self.assertEqual({row["cost"] for row in payload["scenes"].values()},
                         {0.0})
        self.assertEqual(payload["total"]["tokens"], 1_975_000)


# ── 默认路径逐字节不变 ─────────────────────────────────────────────────────

def _snapshot_docs():
    """快照用的三条 deep_signal 记录（默认口径，不掺别的 scene）。"""
    return [
        _doc(scene="deep_signal", model="deepseek-reasoner", prompt=100_000,
             completion=11_000, latency=350_000, ok=True,
             created_at="2026-11-04T03:00:00.000+00:00",
             token_source="provider"),
        _doc(scene="deep_signal", model="deepseek-reasoner", prompt=80_000,
             completion=9_000, latency=120_000, ok=False,
             created_at="2026-11-03T20:30:00.000+00:00",
             token_source="estimate"),
        _doc(scene="deep_signal", model="deepseek-reasoner", prompt=60_000,
             completion=5_000, latency=None, ok=True,
             created_at="2026-11-02T03:00:00.000+00:00",
             token_source="estimate"),
    ]


# 改动**前**（--scene all 尚未实现时）跑出来的真实 stdout，原样冻结。
# 任何 render 改动只要碰到默认路径，这个断言就会红。
DEFAULT_OUTPUT_SNAPSHOT = """\
深度分析成本报表（最近 7 天，scene=deep_signal）
调用：3 次（成功 2 / 失败 1）
Token：265,000（输入 240,000 / 输出 25,000）
金额：¥0.6800（输入 2.00 元/百万 token、输出 8.00 元/百万 token，估算）
延迟：p50 235,000 ms / p90 327,000 ms
按天（北京时间）：
  2026-11-02  1 次  65,000 token  ¥0.1600
  2026-11-04  2 次  200,000 token  ¥0.5200
按模型：
  deepseek-reasoner  3 次  265,000 token  ¥0.6800
按 scene：
  deep_signal  3 次  265,000 token  ¥0.6800
告警：
  - token_source='estimate' 占 2/3（66.7%）：token 是按字符估算的，金额只能当量级参考，不能当账单。
"""


class DefaultPathSnapshotTest(unittest.TestCase):
    def test_default_output_is_byte_identical(self):
        code, out, err = _run_cli(["--deep-model", "deepseek-reasoner"],
                                  db=_db(_snapshot_docs()))
        self.assertEqual(code, 0)
        self.assertEqual(out, DEFAULT_OUTPUT_SNAPSHOT)
        self.assertNotIn("全部 scene", out)
        self.assertNotIn("按 scene（", out)
        self.assertNotIn("estimate 来源", out)
        self.assertNotIn("Traceback", err)

    def test_explicit_deep_signal_matches_default(self):
        docs = _snapshot_docs()
        _, implicit, _ = _run_cli(["--deep-model", "deepseek-reasoner"],
                                  db=_db(docs))
        _, explicit, _ = _run_cli(
            ["--scene", "deep_signal", "--deep-model", "deepseek-reasoner"],
            db=_db(docs))
        self.assertEqual(explicit, implicit)

    def test_default_json_shape_only_gains_scenes(self):
        code, _, _, payload = _run_json(["--deep-model", "deepseek-reasoner"],
                                        _snapshot_docs())
        self.assertEqual(code, 0)
        # 新增键：scenes（内容即按 scene 聚合）。既有键一字不改。
        self.assertEqual(list(payload["scenes"]), ["deep_signal"])
        self.assertEqual(payload["scenes"]["deep_signal"]["tokens"], 265_000)
        self.assertEqual(payload["scene"], "deep_signal")
        self.assertEqual(payload["total"]["calls"], 3)
        self.assertEqual([row["date"] for row in payload["by_day"]],
                         ["2026-11-02", "2026-11-04"])


# ── render：--scene all 的对齐小表 ─────────────────────────────────────────

class SceneAllRenderTest(unittest.TestCase):
    def _render(self, docs):
        data = report.summarize_docs(docs)
        data["days"] = 7
        data["scene"] = None
        data["scenes"] = report.scene_breakdown(docs)
        data["estimate"] = report.estimate_share(docs)
        return report.render(data, prices={"in": 2.0, "out": 8.0},
                             warnings=[])

    def _table_block(self, text):
        lines = text.splitlines()
        start = lines.index("按 scene（占比看结构，金额列同口径）：") + 1
        block = []
        for line in lines[start:]:
            if line.startswith("合计："):
                break
            block.append(line)
        return block

    def test_all_prints_aligned_scene_table(self):
        block = self._table_block(self._render(_five_scene_docs()))
        self.assertEqual(len(block), 7)          # 表头 + 5 行 + 合计
        widths = {report._disp_width(line) for line in block}
        self.assertEqual(len(widths), 1, block)  # 每行展示宽度一致 = 列对齐
        self.assertTrue(block[0].strip().startswith("scene"))
        self.assertIn("合计", block[-1])

    def test_all_rows_sorted_by_tokens_desc(self):
        block = self._table_block(self._render(_five_scene_docs()))
        joined = "\n".join(block)
        order = ["deep_signal", "candidate_review", "email_digest",
                 "news_assess", "ab_fast_quick"]
        positions = [joined.index(name) for name in order]
        self.assertEqual(positions, sorted(positions))

    def test_all_shows_shares_and_total(self):
        text = self._render(_five_scene_docs())
        self.assertIn("50.6%", text)             # 1,000,000 / 1,975,000
        self.assertIn("25.3%", text)             # 500,000 / 1,975,000
        self.assertIn("42.6%", text)             # 2.0 / 4.7
        self.assertIn("合计：5 次 / 1,975,000 token / ¥4.7000", text)
        self.assertIn("5 个 scene", text)

    def test_all_marks_estimate_share(self):
        text = self._render(_five_scene_docs())
        self.assertIn("estimate 来源：1/5 条（20.0%）", text)
        self.assertIn("token 250,000 / 1,975,000（12.7%）", text)

    def test_all_without_estimate_docs(self):
        docs = [_doc(scene="deep_signal", prompt=10, completion=0,
                     token_source="provider")]
        text = self._render(docs)
        self.assertIn("estimate 来源：无（token 全部来自 provider 计数）", text)

    def test_all_empty_report(self):
        text = self._render([])
        self.assertIn("全部 scene", text)
        self.assertIn("（无记录）", text)
        self.assertIn("estimate 来源：窗口内无记录", text)

    def test_all_scene_string_also_renders_table(self):
        # 库内调用可以直接传 scene="all"。
        data = report.summarize_docs(_five_scene_docs())
        data["days"] = 7
        data["scene"] = "all"
        data["scenes"] = report.scene_breakdown(_five_scene_docs())
        text = report.render(data, prices={"in": 2.0, "out": 8.0},
                             warnings=[])
        self.assertIn("按 scene（", text)

    def test_scene_table_falls_back_to_by_scene(self):
        # 没有 scenes 键时退回 by_scene（p50 打「—」），不崩。
        data = report.summarize_docs(_five_scene_docs())
        data["days"] = 7
        data["scene"] = None
        text = report.render(data, prices={"in": 2.0, "out": 8.0},
                             warnings=[])
        self.assertIn("deep_signal", text)
        self.assertIn("—", text)

    def test_single_scene_keeps_old_list_format(self):
        data = report.summarize_docs([_doc()])
        data["days"] = 7
        data["scene"] = "deep_signal"
        text = report.render(data, prices={"in": 2.0, "out": 8.0},
                             warnings=[])
        self.assertIn("按 scene：", text)
        self.assertNotIn("按 scene（", text)
        self.assertNotIn("全部 scene", text)
        self.assertNotIn("estimate 来源", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
