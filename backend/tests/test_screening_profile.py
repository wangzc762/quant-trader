"""`backend.scripts.screening_profile` 的离线单测。

不连库、不联网、不碰真实选股：`run_screening` 与 `install_stage_probes`
在 CLI 用例里都被替换成桩；探针用例用 `types.ModuleType` 造一个假 screener。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from backend.scripts import screening_profile as sp

TARGETS = (
    "_fetch_spot_data",
    "_prewarm_qbot_review",
    "_apply_qbot_strategy_scores",
    "_apply_llm_news_assessment",
)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    """跑一次 CLI，返回 (退出码, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = sp.main(argv)
    return code, out.getvalue(), err.getvalue()


def _fake_screener(**overrides):
    """造一个只含四个探针目标的假 screener 模块，并记录调用参数。"""
    module = types.ModuleType("backend.engine.screener")
    calls: list[tuple[str, tuple, dict]] = []

    def _fetch_spot_data(enabled_types=None):
        calls.append(("_fetch_spot_data", (enabled_types,), {}))
        return {"spot": True}

    def _prewarm_qbot_review(pending):
        calls.append(("_prewarm_qbot_review", (pending,), {}))
        return None

    def _apply_qbot_strategy_scores(df, max_rows):
        calls.append(("_apply_qbot_strategy_scores", (df, max_rows), {}))
        return {"scored": len(df)}

    def _apply_llm_news_assessment(df):
        calls.append(("_apply_llm_news_assessment", (df,), {}))
        return df

    for name, func in (
        ("_fetch_spot_data", _fetch_spot_data),
        ("_prewarm_qbot_review", _prewarm_qbot_review),
        ("_apply_qbot_strategy_scores", _apply_qbot_strategy_scores),
        ("_apply_llm_news_assessment", _apply_llm_news_assessment),
    ):
        setattr(module, name, overrides.get(name, func))
    module.calls = calls
    return module


class _StubInstall:
    """`install_stage_probes` 的替身：返回带 `.stages` 的 restore，并记录是否被调用。"""

    def __init__(self, stages: dict[str, float] | None = None):
        self.stages = {"run_screening": 2.0} if stages is None else stages
        self.restored = 0

    def __call__(self, *args, **kwargs):
        restore = self

        def _restore() -> None:
            restore.restored += 1

        _restore.stages = self.stages
        _restore.wrapped = TARGETS
        return _restore


class StageTests(unittest.TestCase):
    def test_stage_records_elapsed_and_accumulates(self):
        stages: dict[str, float] = {}
        with sp.Stage("fetch", stages) as stage:
            time.sleep(0.005)
        self.assertGreaterEqual(stage.seconds, 0.004)
        self.assertAlmostEqual(stages["fetch"], stage.seconds)

        with sp.Stage("fetch", stages):
            time.sleep(0.005)
        # 同名阶段累加，而不是覆盖成最后一次的耗时。
        self.assertGreaterEqual(stages["fetch"], 0.008)
        self.assertEqual(set(stages), {"fetch"})

    def test_stage_uses_own_sink_when_omitted(self):
        with sp.Stage("solo") as stage:
            pass
        self.assertEqual(stage.stages, {"solo": stage.seconds})
        self.assertIsInstance(stage.started_at, float)
        self.assertIsInstance(stage.ended_at, float)

    def test_stage_records_exception_and_reraises(self):
        stages: dict[str, float] = {}
        with self.assertRaises(ValueError):
            with sp.Stage("boom", stages) as stage:
                raise ValueError("炸了")
        self.assertIsInstance(stage.exception, ValueError)
        self.assertIn("boom", stages)
        self.assertGreaterEqual(stages["boom"], 0.0)

    def test_stage_rejects_reentry(self):
        stage = sp.Stage("once")
        with stage:
            with self.assertRaises(RuntimeError):
                stage.__enter__()


class FormatStagesTests(unittest.TestCase):
    def test_sorted_desc_with_shares_and_total(self):
        lines = sp.format_stages({"fast": 1.0, "slow": 3.0, "mid": 2.0})
        self.assertEqual(lines[0], "slow=3.0s (50.0%)")
        self.assertEqual(lines[1], "mid=2.0s (33.3%)")
        self.assertEqual(lines[2], "fast=1.0s (16.7%)")
        self.assertEqual(lines[-1], "TOTAL=6.0s")
        self.assertEqual(len(lines), 4)

    def test_empty_and_bad_values(self):
        self.assertEqual(sp.format_stages({}), ["TOTAL=0.0s"])
        self.assertEqual(sp.format_stages(None), ["TOTAL=0.0s"])
        lines = sp.format_stages({
            "ok": 1.0,
            "nan": float("nan"),
            "inf": float("inf"),
            "neg": -1.0,
            "flag": True,
            "text": "abc",
            "numeric_text": "1.5",
        })
        # 坏值被丢弃；数字字符串按秒数接受；百分比合计 100%。
        self.assertEqual(lines, ["numeric_text=1.5s (60.0%)", "ok=1.0s (40.0%)", "TOTAL=2.5s"])

    def test_duplicate_names_accumulate(self):
        stages: dict[str, float] = {}
        with sp.Stage("dup", stages):
            time.sleep(0.004)
        with sp.Stage("dup", stages):
            time.sleep(0.004)
        lines = sp.format_stages(stages)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("dup="))
        self.assertTrue(lines[0].endswith("(100.0%)"))
        self.assertEqual(lines[1], f"TOTAL={stages['dup']:.1f}s")

    def test_share_denominator_is_stage_sum(self):
        # 阶段合计 2s，即便 wall clock 是 10s，占比也按 2s 算。
        lines = sp.format_stages({"half": 1.0, "other": 1.0})
        self.assertIn("half=1.0s (50.0%)", lines)


class BuildReportTests(unittest.TestCase):
    def test_shape_and_values(self):
        report = sp.build_report(
            {"fetch": 1.0, "score": 3.0},
            result={"candidates": 9, "buyable": 2, "top_score": 88.25},
            elapsed=7.5,
        )
        self.assertEqual(set(report), {"elapsed_s", "stages", "candidates", "buyable", "top_score"})
        self.assertEqual(report["elapsed_s"], 7.5)
        self.assertEqual([row["name"] for row in report["stages"]], ["score", "fetch"])
        self.assertEqual(report["stages"][0]["seconds"], 3.0)
        self.assertEqual(report["stages"][0]["share"], 0.75)
        self.assertEqual(report["stages"][1]["share"], 0.25)
        self.assertEqual(report["candidates"], 9)
        self.assertEqual(report["buyable"], 2)
        self.assertEqual(report["top_score"], 88.25)
        # 必须能直接 json.dump。
        json.dumps(report)

    def test_empty_inputs_do_not_raise(self):
        report = sp.build_report({})
        self.assertEqual(report, {
            "elapsed_s": 0.0,
            "stages": [],
            "candidates": None,
            "buyable": None,
            "top_score": None,
        })
        report = sp.build_report(None, result=None, elapsed=None)
        self.assertEqual(report["elapsed_s"], 0.0)
        self.assertIsNone(report["candidates"])

    def test_invalid_elapsed_falls_back_to_stage_sum(self):
        report = sp.build_report({"a": 2.0, "b": 1.0}, elapsed=float("nan"))
        self.assertEqual(report["elapsed_s"], 3.0)
        report = sp.build_report({"a": 2.0}, elapsed=-5.0)
        self.assertEqual(report["elapsed_s"], 2.0)


class SummarizeResultTests(unittest.TestCase):
    def test_flat_dict(self):
        self.assertEqual(
            sp.summarize_result({"candidates": 12, "buyable": 3, "top_score": 91.5}),
            {"candidates": 12, "buyable": 3, "top_score": 91.5},
        )

    def test_object_with_nested_summary(self):
        result = SimpleNamespace(
            candidates=[{"score": 70}, {"score": 81.5}],
            summary=SimpleNamespace(total_count=5, buy_count=2, top_score=93.0),
        )
        summary = sp.summarize_result(result)
        self.assertEqual(summary["candidates"], 2)     # 列表长度优先于 total_count
        self.assertEqual(summary["buyable"], 2)        # 优先 buyable→buyable_count→buy_count
        self.assertEqual(summary["top_score"], 93.0)   # summary 里的显式分数优先于行内分数

    def test_candidates_list_without_counts(self):
        summary = sp.summarize_result({
            "candidates": [{"score": 50.0}, {"qbot_strategy_score": 72.0}],
        })
        self.assertEqual(summary["candidates"], 2)
        self.assertIsNone(summary["buyable"])
        self.assertEqual(summary["top_score"], 72.0)
        self.assertEqual(sp.summarize_result([{"a": 1}, {"a": 2}]),
                         {"candidates": 2, "buyable": None, "top_score": None})

    def test_missing_fields_and_hostile_objects(self):
        self.assertEqual(sp.summarize_result({}),
                         {"candidates": None, "buyable": None, "top_score": None})
        self.assertEqual(sp.summarize_result(None),
                         {"candidates": None, "buyable": None, "top_score": None})

        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError(f"不许读 {name}")

        # 任何字段异常都只能让该项变 None，不能让体检报告整体失败。
        self.assertEqual(sp.summarize_result(Hostile()),
                         {"candidates": None, "buyable": None, "top_score": None})


class InstallProbesTests(unittest.TestCase):
    def test_wraps_all_targets_and_preserves_behaviour(self):
        module = _fake_screener()
        originals = {name: getattr(module, name) for name in TARGETS}
        restore = sp.install_stage_probes(module)
        try:
            for name in TARGETS:
                wrapper = getattr(module, name)
                self.assertIsNot(wrapper, originals[name])
                self.assertEqual(wrapper.__name__, name)
                self.assertIs(wrapper.__wrapped__, originals[name])

            df = [{"code": "600000"}]
            self.assertEqual(module._fetch_spot_data(enabled_types=("stock",)), {"spot": True})
            self.assertIsNone(module._prewarm_qbot_review(["600000"]))
            # 参数原样转发、返回值原样返回：同一个 df 对象、同一个结果对象。
            self.assertEqual(module._apply_qbot_strategy_scores(df, 7), {"scored": 1})
            self.assertIs(module._apply_llm_news_assessment(df), df)
            self.assertEqual(module.calls, [
                ("_fetch_spot_data", (("stock",),), {}),
                ("_prewarm_qbot_review", (["600000"],), {}),
                ("_apply_qbot_strategy_scores", (df, 7), {}),
                ("_apply_llm_news_assessment", (df,), {}),
            ])

            self.assertEqual(set(restore.wrapped), set(TARGETS))
            self.assertEqual(set(restore.stages), set(TARGETS))
            for name in TARGETS:
                self.assertGreaterEqual(restore.stages[name], 0.0)
        finally:
            restore()
        for name in TARGETS:
            self.assertIs(getattr(module, name), originals[name])

    def test_exception_propagates_and_is_still_timed(self):
        def _boom(df):
            raise ValueError("评分炸了")

        module = _fake_screener(_apply_llm_news_assessment=_boom)
        restore = sp.install_stage_probes(module)
        try:
            with self.assertRaisesRegex(ValueError, "评分炸了"):
                module._apply_llm_news_assessment({"a": 1})
            self.assertIn("_apply_llm_news_assessment", restore.stages)
        finally:
            restore()

    def test_restore_is_idempotent_and_does_not_clobber(self):
        module = _fake_screener()
        original = module._fetch_spot_data
        restore = sp.install_stage_probes(module)
        restore()
        restore()                      # 重复调用无副作用、不抛
        self.assertIs(module._fetch_spot_data, original)

        restore2 = sp.install_stage_probes(module)
        sentinel = lambda df: "别人后装的"  # noqa: E731
        module._fetch_spot_data = sentinel
        restore2()
        # 期间被人改过的属性不覆盖；其余目标正常还原。
        self.assertIs(module._fetch_spot_data, sentinel)
        self.assertEqual(module._apply_llm_news_assessment.__name__, "_apply_llm_news_assessment")

    def test_missing_targets_are_skipped(self):
        module = types.ModuleType("backend.engine.screener")
        module._fetch_spot_data = lambda enabled_types=None: None
        restore = sp.install_stage_probes(module)
        self.assertEqual(restore.wrapped, ("_fetch_spot_data",))
        restore()

    def test_default_import_uses_screener_module(self):
        module = _fake_screener()
        with mock.patch.dict(sys.modules, {"backend.engine.screener": module}):
            restore = sp.install_stage_probes()
            try:
                self.assertEqual(set(restore.wrapped), set(TARGETS))
                self.assertEqual(module._fetch_spot_data.__name__, "_fetch_spot_data")
            finally:
                restore()
        self.assertEqual(module._fetch_spot_data.__name__, "_fetch_spot_data")

    def test_rejects_non_mutable_sink(self):
        with self.assertRaises(TypeError):
            sp.install_stage_probes(_fake_screener(), stages=[])


class CliTests(unittest.TestCase):
    def test_json_report_with_mocked_run_screening(self):
        install = _StubInstall({"run_screening": 2.0, "_fetch_spot_data": 1.0})
        result = {"candidates": [{"score": 66.0}], "buyable": 1, "top_score": 66.0}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "profile.json")
            with mock.patch.object(sp, "install_stage_probes", install), \
                    mock.patch.object(sp, "run_screening", return_value=result) as run:
                code, out, err = _run_cli(["--scenario", "sim", "--json", path])
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            run.assert_called_once_with("sim", save=False, return_result=True)
            self.assertEqual(install.restored, 1)   # finally 里一定 restore
            self.assertIn("run_screening=2.0s", out)
            self.assertIn("TOTAL=3.0s", out)
            self.assertIn("总耗时=", out)

            with open(path, encoding="utf-8") as handle:
                report = json.load(handle)
        self.assertEqual(set(report), {"elapsed_s", "stages", "candidates", "buyable", "top_score"})
        self.assertEqual([row["name"] for row in report["stages"]], ["run_screening", "_fetch_spot_data"])
        self.assertEqual(report["candidates"], 1)
        self.assertEqual(report["buyable"], 1)
        self.assertEqual(report["top_score"], 66.0)

    def test_quiet_suppresses_stdout(self):
        install = _StubInstall()
        with mock.patch.object(sp, "install_stage_probes", install), \
                mock.patch.object(sp, "run_screening", return_value={}):
            code, out, err = _run_cli(["--scenario", "real", "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_exception_returns_2_with_one_stderr_line(self):
        install = _StubInstall()
        with mock.patch.object(sp, "install_stage_probes", install), \
                mock.patch.object(sp, "run_screening", side_effect=ValueError("行情挂了")):
            code, out, err = _run_cli(["--scenario", "sim"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("错误：", err)
        self.assertIn("ValueError", err)
        self.assertIn("行情挂了", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(install.restored, 1)

    def test_json_write_failure_returns_2(self):
        install = _StubInstall()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "no_such_dir", "profile.json")
            with mock.patch.object(sp, "install_stage_probes", install), \
                    mock.patch.object(sp, "run_screening", return_value={}):
                code, out, err = _run_cli(["--json", path])
        self.assertEqual(code, 2)
        self.assertIn("错误：", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_rejects_unknown_scenario(self):
        with self.assertRaises(SystemExit) as raised:
            _run_cli(["--scenario", "paper"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
