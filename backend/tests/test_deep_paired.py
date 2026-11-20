# -*- coding: utf-8 -*-
"""backend.scripts.deep_paired 的离线测试。

全部用例都做了三层隔离，不连库、不联网、不 sleep：
* analyst.analyze_stock_fast / analyze_stock 换成 Mock；
* deep_budget 的五个函数换成 Mock（真实 spend_today 会碰 Mongo）；
* backend.engine.pair_compare 作为假模块注入 sys.modules。

重点钉住「绝不写信号表」：源码里不允许出现写库函数名，也不允许 import
持久化层。
"""

from __future__ import annotations

import ast
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from backend.models import Action, Signal
from backend.scripts import deep_paired


SHANGHAI = timezone(timedelta(hours=8))

FAKE_SIDE_KEYS = ("action", "confidence", "raw_action", "raw_confidence", "error")
FAKE_PAIR_KEYS = (
    "code",
    "day",
    "fast_action",
    "fast_confidence",
    "fast_raw_action",
    "fast_raw_confidence",
    "deep_action",
    "deep_confidence",
    "deep_raw_action",
    "deep_raw_confidence",
    "agree_action",
    "agree_raw_action",
    "delta_confidence",
    "fast_seconds",
    "deep_seconds",
    "fast_error",
    "deep_error",
)


def _action_text(value):
    if value is None:
        return None
    action = getattr(value, "action", value)
    return getattr(action, "value", action)


def _make_fake_pair_compare():
    """最小可用的 pair_compare 替身，键序与同事的真实模块一致。"""
    module = types.ModuleType("backend.engine.pair_compare")
    module.PAIR_KEYS = FAKE_PAIR_KEYS

    def normalise_side(value):
        if isinstance(value, Exception):
            return {
                "action": None,
                "confidence": None,
                "raw_action": None,
                "raw_confidence": None,
                "error": "{}: {}".format(type(value).__name__, value),
            }
        if value is None:
            return dict.fromkeys(FAKE_SIDE_KEYS)
        return {
            "action": _action_text(getattr(value, "action", None)),
            "confidence": getattr(value, "confidence", None),
            "raw_action": _action_text(getattr(value, "raw_action", None)),
            "raw_confidence": getattr(value, "raw_confidence", None),
            "error": getattr(value, "error", None),
        }

    def agree(left, right):
        if left is None or right is None:
            return None
        return left == right

    def pair_record(
        code,
        day,
        fast,
        deep,
        *,
        fast_seconds=None,
        deep_seconds=None,
    ):
        left = normalise_side(fast)
        right = normalise_side(deep)
        delta = None
        if left["confidence"] is not None and right["confidence"] is not None:
            delta = round(right["confidence"] - left["confidence"], 4)
        record = {
            "code": code,
            "day": day,
            "fast_action": left["action"],
            "fast_confidence": left["confidence"],
            "fast_raw_action": left["raw_action"],
            "fast_raw_confidence": left["raw_confidence"],
            "deep_action": right["action"],
            "deep_confidence": right["confidence"],
            "deep_raw_action": right["raw_action"],
            "deep_raw_confidence": right["raw_confidence"],
            "agree_action": agree(left["action"], right["action"]),
            "agree_raw_action": agree(left["raw_action"], right["raw_action"]),
            "delta_confidence": delta,
            "fast_seconds": fast_seconds,
            "deep_seconds": deep_seconds,
            "fast_error": left["error"],
            "deep_error": right["error"],
        }
        assert tuple(record) == FAKE_PAIR_KEYS
        return record

    def summarize(pairs):
        items = list(pairs)
        comparable = [
            row
            for row in items
            if row.get("fast_action") is not None
            and row.get("deep_action") is not None
        ]
        both = len(comparable)
        agree_count = sum(
            1 for row in comparable if row.get("agree_action") is True
        )
        agree_raw = sum(
            1 for row in comparable if row.get("agree_raw_action") is True
        )
        deltas = [
            row["delta_confidence"]
            for row in items
            if isinstance(row.get("delta_confidence"), (int, float))
        ]
        matrix = {}
        for row in comparable:
            key = "{}->{}".format(row["fast_action"], row["deep_action"])
            matrix[key] = matrix.get(key, 0) + 1
        codes = []
        for row in items:
            code = row.get("code")
            if code is not None and code not in codes:
                codes.append(code)
        return {
            "pairs": len(items),
            "with_both": both,
            "agree_action": agree_count,
            "agree_raw_action": agree_raw,
            "agreement_rate": (agree_count / both) if both else None,
            "mean_delta_confidence": (
                round(sum(deltas) / len(deltas), 4) if deltas else None
            ),
            "matrix": matrix,
            "codes": codes,
        }

    def format_table(summary):
        return [
            "配对 {} 条（可比 {} 条）".format(
                summary.get("pairs", 0),
                summary.get("with_both", 0),
            ),
            "动作一致 {}/{}".format(
                summary.get("agree_action", 0),
                summary.get("with_both", 0),
            ),
            "平均置信度差 n/a",
            "动作矩阵：无",
        ]

    module.normalise_side = normalise_side
    module.pair_record = pair_record
    module.summarize = summarize
    module.format_table = format_table
    return module


def _run_cli(argv):
    """直接调 main，返回 (rc, stdout, stderr)，不启动子进程。"""
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        rc = deep_paired.main(argv)
    return rc, stdout.getvalue(), stderr.getvalue()


class DeepPairedBaseTest(unittest.TestCase):
    """公共夹具：临时目录、假 pair_compare、全量 Mock 掉的外部依赖。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "deep_paired.jsonl"

        self.fake_pair_compare = _make_fake_pair_compare()
        self.fast = mock.Mock(
            name="analyze_stock_fast",
            side_effect=self._make_signal,
        )
        self.deep = mock.Mock(
            name="analyze_stock",
            side_effect=self._make_signal,
        )

        self.limits = {"token_limit": 0, "call_limit": 10}
        self.spend = {
            "tokens": 0,
            "calls": 0,
            "failed": 0,
            "unavailable": False,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
        }
        self.decision = {
            "allow": True,
            "reason": None,
            "tokens_left": None,
            "calls_left": 10,
        }
        self.read_limits = mock.Mock(
            name="read_limits",
            return_value=self.limits,
        )
        self.spend_today = mock.Mock(
            name="spend_today",
            return_value=self.spend,
        )
        self.allow = mock.Mock(
            name="allow",
            return_value=self.decision,
        )
        self.reserve_from_history = mock.Mock(
            name="reserve_from_history",
            return_value=120000,
        )
        self.runs_left = mock.Mock(name="runs_left", return_value=3)

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            mock.patch.dict(
                sys.modules,
                {"backend.engine.pair_compare": self.fake_pair_compare},
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.analyst.analyze_stock_fast",
                self.fast,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.analyst.analyze_stock",
                self.deep,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.deep_budget.read_limits",
                self.read_limits,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.deep_budget.spend_today",
                self.spend_today,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.deep_budget.allow",
                self.allow,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.deep_budget.reserve_from_history",
                self.reserve_from_history,
            )
        )
        self.stack.enter_context(
            mock.patch(
                "backend.engine.deep_budget.runs_left",
                self.runs_left,
            )
        )

    @staticmethod
    def _make_signal(code="688772", analysis_date=None):
        return Signal(
            stock_code=code,
            action=Action.BUY,
            confidence=0.66,
            risk_score=0.2,
            reasoning="配对测试",
        )

    def run_main(self, *argv, out=None):
        target = Path(out) if out is not None else self.out
        args = ["--out", str(target)] + list(argv)
        return _run_cli(args)


class DeepPairedDryRunTest(DeepPairedBaseTest):
    def test_dry_run_calls_no_model_and_writes_no_file(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--dry-run",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assertIn("688772", out)
        self.assertIn("688518", out)
        self.assertIn("2026-11-20", out)
        self.assertIn(str(self.out), out)
        self.assertIn("reserve", out)
        self.assertIn("runs_left", out)
        self.reserve_from_history.assert_called_once_with()
        self.runs_left.assert_called_once_with(self.spend, self.limits, 120000)

    def test_dry_run_reports_denied_budget_but_stays_rc0(self):
        self.allow.return_value = {
            "allow": False,
            "reason": "token_budget_exhausted",
            "tokens_left": 0,
            "calls_left": 10,
        }
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--dry-run",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertIn("token_budget_exhausted", out)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(self.out.exists())


class DeepPairedDryRunJsonTest(DeepPairedBaseTest):
    def test_dry_run_json_keeps_contract_keys_and_writes_no_file(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--dry-run",
            "--day",
            "2026-11-20",
            "--json",
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        for key in ("day", "codes", "records", "summary"):
            self.assertIn(key, payload)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["day"], "2026-11-20")
        self.assertEqual(payload["codes"], ["688772"])
        self.assertEqual(payload["records"], [])
        self.assertFalse(self.out.exists())


class DeepPairedBudgetGateTest(DeepPairedBaseTest):
    def test_denied_budget_exits_3_and_calls_no_model(self):
        self.allow.return_value = {
            "allow": False,
            "reason": "call_budget_exhausted",
            "tokens_left": 0,
            "calls_left": 0,
        }
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 3)
        self.assertEqual(out, "")
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertIn("预算不允许深度分析", err)
        self.assertIn("call_budget_exhausted", err)
        self.assertFalse(self.out.exists())


    def test_insufficient_headroom_exits_3_and_calls_no_model(self):
        # allow 说「允许」（今日总花费远低于限额），但按单次预留算余量不足 1 次：
        # 这种情况下真跑会中途撞日限额，工具应当 fail-closed。
        self.runs_left.return_value = 0
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 3)
        self.assertEqual(out, "")
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertIn("单次预留", err)
        self.assertFalse(self.out.exists())


class DeepPairedArgsTest(DeepPairedBaseTest):
    def test_empty_codes_exits_2(self):
        rc, out, err = self.run_main("--codes", "")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes", err)
        self.fast.assert_not_called()

    def test_missing_codes_exits_2(self):
        rc, out, err = _run_cli(["--dry-run"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes", err)

    def test_bad_day_exits_2(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-13-40",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--day", err)
        self.fast.assert_not_called()


class DeepPairedMaxCodesTest(DeepPairedBaseTest):
    def test_max_codes_one_only_runs_first_and_warns(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--max-codes",
            "1",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.fast.call_count, 1)
        self.assertEqual(self.fast.call_args.args[0], "688772")
        self.assertEqual(self.deep.call_count, 1)
        self.assertEqual(self.deep.call_args.args[0], "688772")
        self.assertIn("只跑前 1 只", err)
        lines = self.out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["code"], "688772")
        self.assertEqual(record["fast_action"], "买入")
        self.assertIn("配对 1 条", out)


class DeepPairedCodeParsingTest(DeepPairedBaseTest):
    def test_codes_are_deduped_and_keep_order(self):
        rc, out, err = self.run_main(
            "--codes",
            " 688772,688518,688772 ",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0] for call in self.fast.call_args_list],
            ["688772", "688518"],
        )
        lines = self.out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["code"] for line in lines],
            ["688772", "688518"],
        )


class DeepPairedErrorTest(DeepPairedBaseTest):
    def test_fast_error_is_recorded_and_deep_still_runs(self):
        self.fast.side_effect = RuntimeError("fast boom")
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.deep.call_count, 1)
        record = json.loads(self.out.read_text(encoding="utf-8").splitlines()[0])
        self.assertIn("fast boom", record["fast_error"])
        self.assertIsNone(record["deep_error"])
        self.assertEqual(record["deep_action"], "买入")
        self.assertIn("fast boom", err)

    def test_deep_error_is_recorded_and_fast_result_kept(self):
        self.deep.side_effect = ValueError("deep boom")
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.fast.call_count, 1)
        record = json.loads(self.out.read_text(encoding="utf-8").splitlines()[0])
        self.assertIsNone(record["fast_error"])
        self.assertIn("deep boom", record["deep_error"])
        self.assertEqual(record["fast_action"], "买入")
        self.assertIn("deep boom", err)


class DeepPairedJsonlAppendTest(DeepPairedBaseTest):
    def test_two_runs_append_two_parseable_utf8_lines(self):
        first_rc, _, first_err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        second_rc, _, second_err = self.run_main(
            "--codes",
            "688518",
            "--day",
            "2026-11-20",
        )
        self.assertEqual((first_rc, second_rc), (0, 0))
        self.assertEqual((first_err, second_err), ("", ""))
        raw = self.out.read_bytes()
        self.assertIn("买入".encode("utf-8"), raw)
        lines = raw.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        payloads = [json.loads(line) for line in lines]
        self.assertEqual(
            [item["code"] for item in payloads],
            ["688772", "688518"],
        )
        self.assertTrue(all(isinstance(item, dict) for item in payloads))


class DeepPairedJsonOutputTest(DeepPairedBaseTest):
    def test_json_is_only_stdout_payload_and_has_exact_keys(self):
        self.fake_pair_compare.format_table = mock.Mock(
            name="format_table",
            return_value=["不应被调用"],
        )
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
            "--json",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(len(out.splitlines()), 1)
        payload = json.loads(out)
        self.assertEqual(
            list(payload),
            ["day", "codes", "records", "summary"],
        )
        self.assertEqual(payload["day"], "2026-11-20")
        self.assertEqual(payload["codes"], ["688772"])
        self.assertEqual(len(payload["records"]), 1)
        self.assertEqual(
            payload["summary"],
            {
                "pairs": 1,
                "with_both": 1,
                "agree_action": 1,
                "agree_raw_action": 0,
                "agreement_rate": 1.0,
                "mean_delta_confidence": 0.0,
                "matrix": {"买入->买入": 1},
                "codes": ["688772"],
            },
        )
        self.fake_pair_compare.format_table.assert_not_called()
        lines = self.out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)


class DeepPairedOutputPathTest(DeepPairedBaseTest):
    def test_parent_directory_is_created(self):
        nested = Path(self.tmp.name) / "nested" / "deeper" / "pairs.jsonl"
        rc, out, err = _run_cli(
            [
                "--codes",
                "688772",
                "--day",
                "2026-11-20",
                "--out",
                str(nested),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(nested.is_file())
        lines = nested.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)


class DeepPairedLineWidthTest(DeepPairedBaseTest):
    def test_table_lines_are_clipped_to_100_chars(self):
        self.fake_pair_compare.format_table = lambda summary: ["配对" * 80]
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out.splitlines())
        for line in out.splitlines():
            self.assertLessEqual(len(line), 100)

    def test_plan_lines_are_clipped_to_100_chars(self):
        rc, out, err = self.run_main(
            "--codes",
            "X" * 200,
            "--dry-run",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out.splitlines())
        for line in out.splitlines():
            self.assertLessEqual(len(line), 100)


class DeepPairedDefaultDayTest(DeepPairedBaseTest):
    def test_default_day_uses_beijing_timezone(self):
        fake_datetime = mock.Mock(name="datetime")
        fake_datetime.now.return_value = datetime(
            2026,
            11,
            20,
            0,
            30,
            tzinfo=SHANGHAI,
        )
        with mock.patch.object(deep_paired, "datetime", fake_datetime):
            rc, out, err = self.run_main(
                "--codes",
                "688772",
                "--dry-run",
            )
        self.assertEqual(rc, 0)
        fake_datetime.now.assert_called_once_with(SHANGHAI)
        self.assertIn("2026-11-20", out)


class DeepPairedMissingPairCompareTest(DeepPairedBaseTest):
    def test_missing_pair_compare_exits_1_with_filename(self):
        with mock.patch.object(
            deep_paired,
            "PAIR_COMPARE_MODULE",
            "backend.engine.pair_compare_missing_for_test",
        ):
            rc, out, err = self.run_main(
                "--codes",
                "688772",
                "--day",
                "2026-11-20",
            )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("backend/engine/pair_compare.py", err)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(self.out.exists())


class DeepPairedSourceGuardTest(unittest.TestCase):
    def test_module_has_no_signal_writer_and_no_storage_import(self):
        source = Path(deep_paired.__file__).read_text(encoding="utf-8")
        self.assertNotIn("save_signal", source)
        self.assertNotIn("backend.storage", source)
        self.assertNotIn("storage", source.lower())

        tree = ast.parse(source)
        top_level_imports = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top_level_imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level_imports.add(node.module)
        self.assertNotIn("backend.engine.analyst", top_level_imports)
        self.assertNotIn("backend.engine.deep_budget", top_level_imports)
        self.assertNotIn("backend.engine.pair_compare", top_level_imports)
        self.assertNotIn("backend.storage", top_level_imports)


if __name__ == "__main__":
    unittest.main()
