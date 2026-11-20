# -*- coding: utf-8 -*-
"""``backend.scripts.deep_paired`` 的批量（``--loop``）与计划（``--plan``）测试。

三层隔离沿用 ``test_deep_paired`` 的夹具：analyst 的两个入口、deep_budget 的五个
函数全部 Mock，``pair_compare`` 用假模块，所以这里零联网、零建库、零模型调用。

对拍（``--loop``/``--plan`` 之外的默认行为必须逐字节不变）
--------------------------------------------------------
``_load_head_module`` 用 ``git show HEAD:backend/scripts/deep_paired.py`` 取基线
源码当独立模块载入，同一组 argv 分别跑旧模块与新模块，比较
``(rc, stdout, stderr)`` 与输出文件字节。``time.monotonic`` 被固定成等差数列，
否则 record 里的 ``fast_seconds`` / ``deep_seconds`` 每次都不同、JSON 没法对拍。

注意基线取的是 ``HEAD``：本功能一旦提交，这组对拍就变成自己比自己（仍会通过，
但不再有证明力）。这是任务指定的口径，功能前后各跑一次即可。
"""

from __future__ import annotations

import atexit
import importlib.util
import io
import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from backend.scripts import deep_paired
from backend.tests.test_deep_paired import DeepPairedBaseTest

HEAD_SOURCE = "backend/scripts/deep_paired.py"
HEAD_MODULE_NAME = "deep_paired_head"

# 对照测试载入的旧模块临时目录：留在进程里、由 atexit 统一清理，避免模块被回收
# 时抛出的 ResourceWarning 写进 stderr，污染「随后某个断言 stderr 为空」的用例。
_HEAD_TEMPDIRS: list = []


def _load_head_module():
    """把 HEAD 版本的 deep_paired.py 当独立模块载入（默认行为对拍用）。"""
    repo = Path(__file__).resolve().parents[2]
    try:
        completed = subprocess.run(
            ["git", "show", "HEAD:" + HEAD_SOURCE],
            cwd=repo,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise unittest.SkipTest("git 不可用，跳过旧模块对照：{}".format(exc))
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / "deep_paired_head.py"
    path.write_bytes(completed.stdout)
    spec = importlib.util.spec_from_file_location(HEAD_MODULE_NAME, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module._test_tempdir = directory
    _HEAD_TEMPDIRS.append(directory)
    atexit.register(directory.cleanup)
    return module


def _capture(module, argv):
    """直接调 ``module.main``，返回 ``(rc, stdout, stderr)``，不启动子进程。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = module.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _capture_fixed_clock(module, argv):
    """固定 ``time.monotonic``，让记录里的耗时字段可逐字节对比。"""
    with mock.patch("time.monotonic", side_effect=itertools.count(0.0, 1.0)):
        return _capture(module, argv)


def _write_jsonl(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _jsonl_codes(path):
    if not path.exists():
        return []
    return [
        json.loads(line)["code"]
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


class DeepPairedLoopDefaultCompatTest(DeepPairedBaseTest):
    """不带 ``--loop``/``--plan`` 时，输出必须与 HEAD 旧模块逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.head = _load_head_module()

    def _reset_mocks(self):
        for name in (
            "fast",
            "deep",
            "read_limits",
            "spend_today",
            "allow",
            "reserve_from_history",
            "runs_left",
        ):
            getattr(self, name).reset_mock()

    def _budget_calls(self):
        return {
            "read_limits": self.read_limits.call_count,
            "spend_today": self.spend_today.call_count,
            "allow": self.allow.call_count,
            "reserve_from_history": self.reserve_from_history.call_count,
            "runs_left": self.runs_left.call_count,
        }

    def _run_pair(self, argv, writes):
        """同一 argv 先跑 HEAD、再跑新模块，返回两边的输出/文件/预算调用次数。

        ``writes=True`` 时两边各写一个文件（输出里不含路径，可以不同）；
        ``writes=False``（dry-run / 参数错误）两边共用同一个路径，反正都不该建。
        """
        base = Path(self.tmp.name)
        old_out = base / "old.jsonl"
        new_out = base / "new.jsonl" if writes else old_out
        for path in {old_out, new_out}:
            if path.exists():
                path.unlink()
        self._reset_mocks()

        old = _capture_fixed_clock(self.head, list(argv) + ["--out", str(old_out)])
        old_calls = self._budget_calls()
        self._reset_mocks()
        new = _capture_fixed_clock(
            deep_paired, list(argv) + ["--out", str(new_out)]
        )
        new_calls = self._budget_calls()
        return {
            "old": old,
            "new": new,
            "old_file": old_out.read_bytes() if old_out.exists() else None,
            "new_file": new_out.read_bytes() if new_out.exists() else None,
            "old_calls": old_calls,
            "new_calls": new_calls,
        }

    def test_default_run_matches_head_byte_for_byte(self):
        cases = [
            ["--codes", "688772,688518", "--day", "2026-11-20"],
            ["--codes", "688772,688518", "--day", "2026-11-20", "--json"],
            ["--codes", "688772,688518", "--day", "2026-11-20", "--max-codes", "1"],
            ["--codes", "688772", "--day", "2026-11-20", "--json"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                result = self._run_pair(argv, writes=True)
                self.assertEqual(result["new"], result["old"])
                self.assertEqual(result["new_file"], result["old_file"])
                # 默认路径不能因为「复用预算闸」多读一次库
                self.assertEqual(result["new_calls"], result["old_calls"])

    def test_dry_run_and_arg_errors_match_head_byte_for_byte(self):
        cases = [
            ["--codes", "688772,688518", "--dry-run", "--day", "2026-11-20"],
            ["--codes", "688772", "--dry-run", "--json", "--day", "2026-11-20"],
            ["--codes", "", "--day", "2026-11-20"],
            ["--codes", "688772", "--day", "2026-13-40"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                result = self._run_pair(argv, writes=False)
                self.assertEqual(result["new"], result["old"])
                self.assertIsNone(result["new_file"])
                self.assertIsNone(result["old_file"])

    def test_usage_errors_differ_only_by_the_new_flags(self):
        """错误输出不许有差异；usage 行也不许再悄悄多出**可见**开关。

        `--loop`/`--plan` 当初是相对 HEAD 的新开关，现在已在 HEAD 里，所以这里的
        `added` 必须是空列表：任何新增的可见参数都要让人显式改这一行（`--status`
        是 `argparse.SUPPRESS`，本来就不改 usage）。改动前这个断言写死了
        `["[--loop LOOP] [--plan]"]`，一旦那两个开关进了 HEAD 就会自失效 ——
        这和 `_load_head_module()` 取 HEAD 的毛病是同一类，用「必须为空」把它固定住。
        """
        cases = [
            ["--dry-run"],  # 缺 --codes
            ["--codes", "688772", "--max-codes", "0", "--day", "2026-11-20"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                result = self._run_pair(argv, writes=False)
                old_rc, old_out, old_err = result["old"]
                new_rc, new_out, new_err = result["new"]
                self.assertEqual(new_rc, old_rc)
                self.assertEqual(new_out, old_out)
                removed = [
                    line for line in old_err.splitlines()
                    if line not in new_err.splitlines()
                ]
                added = [
                    line.strip()
                    for line in new_err.splitlines()
                    if line not in old_err.splitlines()
                ]
                self.assertEqual(removed, [])
                self.assertEqual(added, [])

    def test_budget_denial_matches_head_byte_for_byte(self):
        self.allow.return_value = {
            "allow": False,
            "reason": "call_budget_exhausted",
            "tokens_left": 0,
            "calls_left": 0,
        }
        result = self._run_pair(
            ["--codes", "688772", "--day", "2026-11-20"], writes=True
        )
        self.assertEqual(result["new"], result["old"])
        self.assertEqual(result["old"][0], 3)
        self.assertEqual(result["new_calls"], result["old_calls"])

        self.allow.return_value = {
            "allow": True,
            "reason": None,
            "tokens_left": 900000,
            "calls_left": 10,
        }
        self.runs_left.return_value = 0
        result = self._run_pair(
            ["--codes", "688772", "--day", "2026-11-20"], writes=True
        )
        self.assertEqual(result["new"], result["old"])
        self.assertEqual(result["old"][0], 3)
        self.assertEqual(result["new_calls"], result["old_calls"])

    def test_failure_paths_match_head_byte_for_byte(self):
        self.fast.side_effect = RuntimeError("fast boom")
        result = self._run_pair(
            ["--codes", "688772,688518", "--day", "2026-11-20"], writes=True
        )
        self.assertEqual(result["new"], result["old"])
        self.assertEqual(result["new_file"], result["old_file"])
        self.assertIn("fast boom", result["new"][2])


class DeepPairedLoopPlanTest(DeepPairedBaseTest):
    """``--plan``：一行「今天还能跑几次」，零模型、零写盘。"""

    def test_plan_prints_one_line_without_model_or_file(self):
        nested = Path(self.tmp.name) / "nested" / "pairs.jsonl"
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--plan",
            "--day",
            "2026-11-20",
            out=nested,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.splitlines(), ["今天还能跑 3 次（今日余量 3 次，单次预留 120000 token）"])
        self.assertEqual(len(out.splitlines()), 1)
        self.assertLessEqual(len(out.splitlines()[0]), 100)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(nested.exists())
        self.assertFalse(nested.parent.exists())

    def test_plan_json_appends_plan_key_last(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--plan",
            "--json",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(
            list(payload),
            [
                "day",
                "codes",
                "records",
                "summary",
                "dry_run",
                "budget",
                "reserve",
                "runs_left",
                "out",
                "plan",
            ],
        )
        self.assertEqual(
            payload["plan"],
            {"runs": 3, "runs_left": 3, "reserve": 120000},
        )
        self.assertEqual(payload["codes"], ["688772"])
        self.assertEqual(payload["records"], [])
        self.assertTrue(payload["dry_run"])
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_plan_reports_zero_runs_and_stays_rc0(self):
        self.runs_left.return_value = 0
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--plan",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, "今天还能跑 0 次（今日余量 0 次，单次预留 120000 token）\n")
        self.fast.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_plan_shows_na_when_budget_values_unavailable(self):
        self.reserve_from_history.return_value = None
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--plan",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "今天还能跑 n/a 次（今日余量 n/a 次，单次预留 n/a token）\n")
        self.runs_left.assert_not_called()

    def test_plan_line_is_clipped_to_100_chars(self):
        self.reserve_from_history.return_value = "X" * 300
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--plan",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        for line in out.splitlines():
            self.assertLessEqual(len(line), 100)

    def test_plan_does_not_call_models_even_when_budget_denied(self):
        self.allow.return_value = {
            "allow": False,
            "reason": "token_budget_exhausted",
            "tokens_left": 0,
            "calls_left": 0,
        }
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--plan",
            "--day",
            "2026-11-20",
        )
        # --plan 是查询，不是执行：预算拒绝也让操作员看到余量（=0），rc 仍是 0。
        self.assertEqual(rc, 0)
        self.assertIn("今天还能跑 3 次", out)
        self.fast.assert_not_called()
        self.deep.assert_not_called()


class DeepPairedLoopRunTest(DeepPairedBaseTest):
    """``--loop N``：顺序、每轮重算预算、单只失败不中断、立即落盘。"""

    def test_loop_runs_in_order_and_appends_each_record(self):
        seen = []
        real_write = deep_paired._write_record

        def spy(handle, record):
            real_write(handle, record)
            seen.append(len(self.out.read_text(encoding="utf-8").splitlines()))

        with mock.patch.object(deep_paired, "_write_record", side_effect=spy):
            rc, out, err = self.run_main(
                "--codes",
                "688772,688518,688999",
                "--max-codes",
                "3",
                "--loop",
                "2",
                "--day",
                "2026-11-20",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0] for call in self.fast.call_args_list],
            ["688772", "688518"],
        )
        # 每只跑完就已经在文件里（不是全部结束才写）
        self.assertEqual(seen, [1, 2])
        self.assertEqual(_jsonl_codes(self.out), ["688772", "688518"])
        self.assertIn("另有 1 只本轮不跑", err)

    def test_loop_cap_limits_runs_even_if_more_codes(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518,688999",
            "--max-codes",
            "3",
            "--loop",
            "1",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.fast.call_count, 1)
        self.assertEqual(_jsonl_codes(self.out), ["688772"])

    def test_loop_keeps_going_after_one_failure_and_exits_1(self):
        self.deep.side_effect = [
            RuntimeError("deep boom"),
            self._make_signal("688518"),
        ]
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--loop",
            "2",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(_jsonl_codes(self.out), ["688772", "688518"])
        self.assertIn("688772 深度分析失败：RuntimeError: deep boom", err)

    def test_loop_budget_denied_before_first_run_exits_3_without_file(self):
        self.allow.return_value = {
            "allow": False,
            "reason": "call_budget_exhausted",
            "tokens_left": 0,
            "calls_left": 0,
        }
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--loop",
            "2",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 3)
        self.assertIn("预算不允许深度分析", err)
        self.assertIn("call_budget_exhausted", err)
        self.assertIn("已跑 0 只", err)
        self.assertIn("还差 2 只", err)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_loop_stops_with_rc3_when_headroom_runs_out(self):
        # 每次进循环都重新读预算：第 3 次读到 0 次余量就停，前两只已经落盘。
        self.runs_left.side_effect = [1, 1, 0]
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518,688999",
            "--max-codes",
            "3",
            "--loop",
            "3",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 3)
        self.assertEqual(_jsonl_codes(self.out), ["688772", "688518"])
        self.assertIn("已跑 2 只", err)
        self.assertIn("还差 1 只", err)
        # 1 次起步快照 + 3 次（每只之前都重新调用同一套预算闸）
        self.assertEqual(self.runs_left.call_count, 3)
        self.assertEqual(self.spend_today.call_count, 4)
        self.assertEqual(self.allow.call_count, 4)

    def test_loop_json_keeps_default_key_order(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--loop",
            "1",
            "--json",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(list(payload), ["day", "codes", "records", "summary"])
        self.assertEqual(len(payload["records"]), 1)
        self.assertEqual(payload["records"][0]["code"], "688772")

    def test_loop_rejects_zero(self):
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--loop",
            "0",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--loop", err)
        self.fast.assert_not_called()
        self.assertFalse(self.out.exists())


class DeepPairedLoopSkipTest(DeepPairedBaseTest):
    """已配对的代码按 ``code`` 字段跳过：重跑同一批命令是幂等的。"""

    def test_codes_already_in_out_are_skipped_with_stderr_line(self):
        _write_jsonl(self.out, {"code": "688772", "day": "2026-11-19"})
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518",
            "--loop",
            "3",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0] for call in self.fast.call_args_list], ["688518"]
        )
        self.assertIn("跳过已配对：688772", err)
        self.assertEqual(_jsonl_codes(self.out), ["688772", "688518"])

    def test_second_identical_run_is_idempotent(self):
        args = (
            "--codes",
            "688772,688518",
            "--loop",
            "2",
            "--day",
            "2026-11-20",
        )
        first_rc, first_out, first_err = self.run_main(*args)
        self.assertEqual((first_rc, first_err), (0, ""))
        self.fast.reset_mock()
        self.deep.reset_mock()
        second_rc, second_out, second_err = self.run_main(*args)
        self.assertEqual(second_rc, 0)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertIn("跳过已配对：688772", second_err)
        self.assertIn("跳过已配对：688518", second_err)
        self.assertEqual(_jsonl_codes(self.out), ["688772", "688518"])

    def test_dirty_or_codeless_lines_do_not_block_skipping(self):
        self.out.write_text(
            "not json\n\n[1, 2]\n{\"no_code\": 1}\n",
            encoding="utf-8",
        )
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--loop",
            "1",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.fast.call_count, 1)
        self.assertNotIn("跳过已配对", err)


class DeepPairedLoopDryRunTest(DeepPairedBaseTest):
    """``--loop`` + ``--dry-run``：只打印将要跑哪些代码，不调模型、不写文件。"""

    def test_dry_run_loop_prints_pending_codes_only(self):
        _write_jsonl(self.out, {"code": "688772", "day": "2026-11-19"})
        before = self.out.read_bytes()
        rc, out, err = self.run_main(
            "--codes",
            "688772,688518,688999",
            "--max-codes",
            "3",
            "--loop",
            "2",
            "--dry-run",
            "--day",
            "2026-11-20",
        )
        self.assertEqual(rc, 0)
        self.fast.assert_not_called()
        self.deep.assert_not_called()
        self.assertEqual(self.out.read_bytes(), before)
        self.assertIn("688518", out)
        self.assertIn("688999", out)
        self.assertNotIn("688772", out)
        self.assertIn("批量模式（loop）", out)
        for line in out.splitlines():
            self.assertLessEqual(len(line), 100)

    def test_dry_run_loop_does_not_create_parent_directory(self):
        nested = Path(self.tmp.name) / "nested" / "pairs.jsonl"
        rc, out, err = self.run_main(
            "--codes",
            "688772",
            "--loop",
            "3",
            "--dry-run",
            "--day",
            "2026-11-20",
            out=nested,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(nested.exists())
        self.assertFalse(nested.parent.exists())
        self.assertEqual(self.fast.call_count, 0)


if __name__ == "__main__":
    unittest.main()
