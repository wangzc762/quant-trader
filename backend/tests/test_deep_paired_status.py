# -*- coding: utf-8 -*-
"""``backend.scripts.deep_paired --status`` 的离线测试。

对应需求的六条契约：

① 台账不存在 → rc=0，只打印「台账：未找到（还没有配对样本）」；
② 3 条合成台账 → 第一行「台账：绝对路径（3 条）」，正文与
   ``pair_compare.format_table(pair_compare.summarize(rows))`` 逐行相同；
③ 坏行混合不抛（空行、非 JSON、JSON 非对象、非 UTF-8 都跳过），
   全是坏行按 0 条处理、仍然 rc=0；
④ ``--status --json`` 的 ``status`` 是最后一个键，``rows`` / ``path`` / ``summary``
   正确；
⑤ 零成本：``--status`` 路径不 import ``backend.engine.analyst`` /
   ``backend.engine.deep_budget``、不调用 ``_budget_gate()`` / ``_budget_snapshot()``；
⑥ 默认单只、``--loop``、``--plan``、``--help``、usage 与改动前的脚本逐字节相同。

全部用例都不连库、不联网、不调模型：``--status`` 只读临时 JSONL；与旧版对拍时
把 ``deep_budget`` / ``analyst`` 换成假模块，``time.monotonic`` 用递增计数器钉死，
所以记录里的耗时字段也可复现。与 HEAD 对拍在没有 git 或 HEAD 已包含 ``--status``
（即改动已经提交）时跳过 —— 那种情况下仍有 :data:`USAGE_GOLDEN` /
:data:`HELP_SHA256` 这两道固定基线兜底：它们钉的是「什么都不加时该长什么样」，
与 git 状态无关。这两个基线按 Python 3.12 + ``COLUMNS=80`` 录制。
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from backend.scripts import deep_paired


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "backend" / "scripts" / "deep_paired.py"
DAY = "2026-11-20"

#: 固定的终端宽度：argparse 的 usage/help 换行跟 COLUMNS 走，钉住它才能钉字节。
COLUMNS_GOLDEN = "80"

#: ``build_parser()``（即不带 ``--status`` 时）的 usage 全文。
USAGE_GOLDEN = (
    "usage: python -m backend.scripts.deep_paired [-h] --codes CODES [--day DAY]\n"
    "                                             [--out OUT]\n"
    "                                             [--max-codes MAX_CODES]\n"
    "                                             [--loop LOOP] [--plan]\n"
    "                                             [--dry-run] [--json]\n"
)

#: ``build_parser().format_help()`` 的 sha256（COLUMNS=80，Python 3.12）。
HELP_SHA256 = "9faa051aed9a3a88a2359d8c37de7ad99cc5a2d2c086dfc4d66959c3ca7cb898"

#: 子进程探针：跑一次 ``--status``，回报 rc、stdout 与有没有摸到重依赖。
_SUBPROCESS_PROBE = textwrap.dedent(
    """\
    import contextlib
    import io
    import json
    import sys

    from backend.scripts import deep_paired as module

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        rc = module.main(["--status", "--json", "--out", sys.argv[1]])

    def _pulled(prefix):
        return sorted(
            name
            for name in sys.modules
            if name == prefix or name.startswith(prefix + ".")
        )

    print(
        json.dumps(
            {
                "rc": rc,
                "stdout": buffer.getvalue(),
                "analyst": _pulled("backend.engine.analyst"),
                "budget": _pulled("backend.engine.deep_budget"),
                "pair_compare": _pulled("backend.engine.pair_compare"),
            }
        )
    )
    """
)


def _capture(func, argv):
    """跑一次 ``func(argv)``，返回 ``(rc, stdout, stderr)``。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = func(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _parse_error(parser, argv):
    """解析一段注定失败的 argv，返回 ``(exit code, stderr)``。"""
    err = io.StringIO()
    with redirect_stderr(err):
        try:
            parser.parse_args(list(argv))
        except SystemExit as exc:  # argparse 用 SystemExit 报错
            return exc.code, err.getvalue()
    return None, err.getvalue()


def _write_ledger(path, rows, extra_lines=()):
    """把 ``rows``（连同额外的坏行）写成 JSONL。"""
    text = [json.dumps(row, ensure_ascii=False) for row in rows]
    text.extend(extra_lines)
    with Path(path).open("w", encoding="utf-8", newline="\n") as handle:
        for line in text:
            handle.write(line + "\n")


@contextmanager
def _fake_runtime():
    """把 deep_budget / analyst 换成假模块，并钉死 ``time.monotonic``。

    ``_load_module`` 走 ``importlib.import_module``，所以 patch ``sys.modules``
    就够了；对拍时新旧两个模块共享同一个 ``time`` 对象，耗时字段因此也可复现。
    """
    budget = types.ModuleType("backend.engine.deep_budget")
    budget.read_limits = lambda: {"token_limit": 500000, "call_limit": 40}
    budget.spend_today = lambda: {"tokens": 1000, "calls": 2, "failed": 0}
    budget.allow = lambda spend, limits: {"allow": True, "reason": None}
    budget.reserve_from_history = lambda: 15000
    budget.runs_left = lambda spend, limits, reserve: 3

    analyst = types.ModuleType("backend.engine.analyst")

    def analyze_stock_fast(code, analysis_date=None):
        return {"action": "持有", "confidence": 0.62}

    def analyze_stock(code, analysis_date=None):
        return {"action": "买入", "confidence": 0.55}

    analyst.analyze_stock_fast = analyze_stock_fast
    analyst.analyze_stock = analyze_stock

    clock = itertools.count(0.0, 1.0)
    with mock.patch.dict(
        sys.modules,
        {
            "backend.engine.deep_budget": budget,
            "backend.engine.analyst": analyst,
        },
    ), mock.patch.object(
        deep_paired.time, "monotonic", side_effect=lambda: next(clock)
    ):
        yield


def _load_head_module():
    """从 ``git show HEAD:...`` 载入改动前的脚本，作为逐字节对拍的基线。"""
    try:
        proc = subprocess.run(
            ["git", "show", "HEAD:backend/scripts/deep_paired.py"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
    except OSError as exc:  # 没装 git
        raise unittest.SkipTest("git 不可用，跳过与 HEAD 的逐字节对拍：{}".format(exc))
    if proc.returncode != 0:
        raise unittest.SkipTest(
            "git show HEAD 失败，跳过与 HEAD 的逐字节对拍：{}".format(
                proc.stderr.decode("utf-8", "replace").strip()
            )
        )
    source = proc.stdout.decode("utf-8")
    if "--status" in source:
        raise unittest.SkipTest(
            "HEAD 的 deep_paired.py 已经包含 --status（改动已提交），"
            "逐字节对拍需要以未提交的 HEAD 为基线"
        )
    module = types.ModuleType("deep_paired_head_baseline")
    module.__file__ = str(SCRIPT_PATH)
    exec(compile(source, str(SCRIPT_PATH) + "@HEAD", "exec"), module.__dict__)
    return module


class DeepPairedStatusBase(unittest.TestCase):
    """公共夹具：临时台账 + 真实 ``pair_compare`` + 捕获 stdout/stderr。"""

    def setUp(self):
        handle = tempfile.TemporaryDirectory()
        self.addCleanup(handle.cleanup)
        self.tmpdir = Path(handle.name)
        self.ledger = self.tmpdir / "deep_paired.jsonl"
        self.pair_compare = importlib.import_module("backend.engine.pair_compare")

    # -- 夹具 ---------------------------------------------------------------
    def rows(self):
        """3 条合成配对：两条可比（一致 / 不一致各一），一条只有快速侧。"""
        pair_record = self.pair_compare.pair_record
        return [
            pair_record(
                "600547",
                DAY,
                {"action": "持有", "confidence": 0.62},
                {"action": "持有", "confidence": 0.55},
            ),
            pair_record(
                "688472",
                DAY,
                {"action": "买入", "confidence": 0.51},
                {"action": "持有", "confidence": 0.48},
            ),
            pair_record(
                "002273",
                DAY,
                {"action": "买入", "confidence": 0.70},
                None,
            ),
        ]

    def write_ledger(self, rows=None, extra_lines=()):
        _write_ledger(self.ledger, self.rows() if rows is None else rows, extra_lines)
        return self.ledger

    def run_status(self, *extra, as_json=False, out=None, module=None):
        argv = ["--status"]
        if as_json:
            argv.append("--json")
        argv.extend(["--out", str(self.ledger if out is None else out)])
        argv.extend(extra)
        return _capture((deep_paired if module is None else module).main, argv)

    def summary_lines(self, rows):
        return self.pair_compare.format_table(self.pair_compare.summarize(rows))

    # -- AST 小工具 ---------------------------------------------------------
    def tree(self):
        return ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))

    def function(self, name):
        for node in self.tree().body:
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        self.fail("源码里找不到函数 {}".format(name))


class DeepPairedStatusTextTest(DeepPairedStatusBase):
    """① ② ③：文本模式的台账行、正文复用、坏行容忍。"""

    def test_missing_ledger_prints_one_line_and_returns_zero(self):
        """① 台账不存在：一行文案，rc=0，stderr 为空。"""
        missing = self.tmpdir / "nested" / "deep_paired.jsonl"
        rc, out, err = self.run_status(out=missing)

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        self.assertEqual(out, "台账：未找到（还没有配对样本）\n")
        self.assertEqual(deep_paired.STATUS_MISSING_TEXT, "台账：未找到（还没有配对样本）")
        # 台账不存在时不打印表格（正文为空）。
        self.assertEqual(len(out.splitlines()), 1)
        self.assertFalse(missing.exists())

    def test_three_rows_body_is_format_table_of_summary(self):
        """② 台账行带绝对路径与条数，正文就是 ``format_table(summarize(rows))``。"""
        rows = self.rows()
        self.write_ledger(rows)

        rc, out, err = self.run_status()

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], "台账：{}（3 条）".format(self.ledger.resolve()))
        self.assertEqual(lines[1:], self.summary_lines(rows))
        self.assertTrue(lines[1:], "正文不能为空")
        self.assertEqual(out, "\n".join(lines) + "\n")

    def test_bad_lines_are_skipped_without_raising(self):
        """③ 空行、非 JSON、JSON 非对象都跳过，只统计能读出来的对象行。"""
        rows = self.rows()
        self.write_ledger(
            rows,
            extra_lines=(
                "not json at all",
                "[1, 2, 3]",
                "   ",
                "42",
                '{"code": "600547"',  # 半截 JSON
            ),
        )

        rc, out, err = self.run_status()

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], "台账：{}（3 条）".format(self.ledger.resolve()))
        self.assertEqual(lines[1:], self.summary_lines(rows))

    def test_all_bad_lines_report_zero_rows(self):
        """③ 全是坏行：按 0 条统计，仍然 rc=0，正文是 ``summarize([])`` 的表格。"""
        self.ledger.write_text("not json\n\n[1]\n", encoding="utf-8")

        rc, out, err = self.run_status()

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], "台账：{}（0 条）".format(self.ledger.resolve()))
        empty = self.summary_lines([])
        self.assertEqual(lines[1:], empty)
        self.assertTrue(empty)

    def test_undecodable_ledger_is_zero_rows_not_raise(self):
        """③ 非 UTF-8 字节：``read_text`` 的 UnicodeDecodeError 也当没有历史。"""
        self.ledger.write_bytes(b"\xff\xfe\x00bad\n")

        rc, out, err = self.run_status()

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], "台账：{}（0 条）".format(self.ledger.resolve()))
        self.assertEqual(lines[1:], self.summary_lines([]))

    def test_status_does_not_need_codes_and_ignores_them(self):
        """``--status`` 与 ``--codes`` / ``--day`` 互不要求：带上也不影响输出。"""
        self.write_ledger()
        baseline = self.run_status()

        self.assertEqual(self.run_status("--codes", "600547,688472"), baseline)
        # status 不解析候选与日期：非法 --day 也不该拦（读台账用不到它们）。
        self.assertEqual(self.run_status("--day", "not-a-date"), baseline)
        self.assertEqual(baseline[0], deep_paired.EXIT_OK)


class DeepPairedStatusJsonTest(DeepPairedStatusBase):
    """④：``--status --json`` 在既有键之后追加 ``status``，且是最后一个键。"""

    def test_status_is_appended_last_with_correct_rows(self):
        rows = self.rows()
        self.write_ledger(rows)

        rc, out, err = self.run_status(as_json=True)

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(list(payload), ["records", "summary", "status"])
        self.assertEqual(list(payload)[-1], "status")

        expected_summary = self.pair_compare.summarize(rows)
        status = payload["status"]
        self.assertEqual(status["rows"], 3)
        self.assertEqual(status["path"], str(self.ledger.resolve()))
        self.assertTrue(os.path.isabs(status["path"]))
        self.assertEqual(status["summary"], expected_summary)
        self.assertEqual(payload["summary"], expected_summary)
        self.assertEqual(payload["records"], [])
        # JSON 模式只打一行，人读文案不出现在 stdout。
        self.assertEqual(out.count("\n"), 1)
        self.assertNotIn("台账：", out)

    def test_missing_ledger_json_reports_zero_rows(self):
        missing = self.tmpdir / "nope.jsonl"

        rc, out, err = self.run_status(as_json=True, out=missing)

        self.assertEqual(rc, deep_paired.EXIT_OK)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(list(payload)[-1], "status")
        status = payload["status"]
        self.assertEqual(status["rows"], 0)
        self.assertEqual(status["path"], str(missing.resolve()))
        empty = self.pair_compare.summarize([])
        self.assertEqual(status["summary"], empty)
        self.assertEqual(payload["summary"], empty)


class DeepPairedStatusZeroCostTest(DeepPairedStatusBase):
    """⑤：``--status`` 不读预算、不加载 analyst、不写盘。"""

    def test_budget_entrypoints_are_never_called(self):
        """把 ``_budget_gate`` / ``_budget_snapshot`` / ``_analyze_one`` 换成炸弹。"""
        self.write_ledger()
        boom = AssertionError("--status 不许读预算或调模型")
        loaded = []
        real_load = deep_paired._load_module

        def spy(name, path):
            loaded.append(name)
            return real_load(name, path)

        with mock.patch.object(deep_paired, "_budget_gate", side_effect=boom), \
                mock.patch.object(deep_paired, "_budget_snapshot", side_effect=boom), \
                mock.patch.object(deep_paired, "_analyze_one", side_effect=boom), \
                mock.patch.object(deep_paired, "_load_module", side_effect=spy):
            text_run = self.run_status()
            json_run = self.run_status(as_json=True)

        self.assertEqual(text_run[0], deep_paired.EXIT_OK)
        self.assertEqual(json_run[0], deep_paired.EXIT_OK)
        self.assertEqual(text_run[2], "")
        self.assertEqual(json_run[2], "")
        self.assertEqual(
            loaded, [deep_paired.PAIR_COMPARE_MODULE, deep_paired.PAIR_COMPARE_MODULE]
        )

    def test_status_does_not_touch_the_ledger(self):
        """只读：跑完台账字节不变；台账不存在时也不会被创建。"""
        self.write_ledger()
        before = self.ledger.read_bytes()

        self.assertEqual(self.run_status()[0], deep_paired.EXIT_OK)
        self.assertEqual(self.run_status(as_json=True)[0], deep_paired.EXIT_OK)
        self.assertEqual(self.ledger.read_bytes(), before)

        missing = self.tmpdir / "absent.jsonl"
        self.assertEqual(self.run_status(out=missing)[0], deep_paired.EXIT_OK)
        self.assertFalse(missing.exists())

    def test_subprocess_never_imports_analyst_or_budget(self):
        """真进程验证：``--status`` 后 sys.modules 里没有 analyst / deep_budget。"""
        self.write_ledger()
        cases = {
            "已有台账": self.ledger,
            "缺失台账": self.tmpdir / "absent.jsonl",
        }
        for label, ledger in cases.items():
            proc = subprocess.run(
                [sys.executable, "-c", _SUBPROCESS_PROBE, str(ledger)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(payload["rc"], deep_paired.EXIT_OK, label)
            self.assertEqual(payload["analyst"], [], label)
            self.assertEqual(payload["budget"], [], label)
            # 正向对照：唯一被加载的引擎模块是 pair_compare，探针不是空转。
            self.assertEqual(
                payload["pair_compare"], ["backend.engine.pair_compare"], label
            )
            self.assertIn("status", json.loads(payload["stdout"]), label)

    def test_ast_status_branch_only_loads_pair_compare(self):
        """源码级守卫：``_run_status`` 不引用预算/分析器，只加载 pair_compare。"""
        body = self.function("_run_status")
        names = {node.id for node in ast.walk(body) if isinstance(node, ast.Name)}
        strings = {
            node.value
            for node in ast.walk(body)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }

        self.assertFalse({"_budget_gate", "_budget_snapshot"} & names)
        self.assertNotIn("BUDGET_MODULE", names)
        self.assertNotIn("ANALYST_MODULE", names)
        self.assertNotIn(deep_paired.BUDGET_MODULE, strings)
        self.assertNotIn(deep_paired.ANALYST_MODULE, strings)
        self.assertIn("PAIR_COMPARE_MODULE", names)

        loads = [
            node
            for node in ast.walk(body)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_load_module"
        ]
        self.assertEqual(len(loads), 1)
        self.assertIsInstance(loads[0].args[0], ast.Name)
        self.assertEqual(loads[0].args[0].id, "PAIR_COMPARE_MODULE")

    def test_ast_main_returns_from_status_before_budget_load(self):
        """``main`` 里 ``--status`` 的 return 必须早于任何预算读取/预算闸。"""
        main = self.function("main")
        branches = [
            node
            for node in ast.walk(main)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Attribute)
            and node.test.attr == "status"
        ]
        self.assertEqual(len(branches), 1)
        branch = branches[0]
        returns = [node for node in ast.walk(branch) if isinstance(node, ast.Return)]
        self.assertTrue(returns, "status 分支必须直接 return")

        budget_lines = [
            node.lineno
            for node in ast.walk(main)
            if (isinstance(node, ast.Name) and node.id in {"BUDGET_MODULE", "_budget_snapshot", "_budget_gate"})
        ]
        self.assertTrue(budget_lines, "主路径应当仍在读预算")
        self.assertLess(min(node.lineno for node in returns), min(budget_lines))

    def test_parser_keeps_status_hidden_and_codes_required_by_default(self):
        """``--status`` 必须 SUPPRESS；``build_parser()`` 默认仍要求 ``--codes``。"""
        add_status = None
        for node in ast.walk(self.tree()):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "--status"
            ):
                add_status = node
        self.assertIsNotNone(add_status, "parser 里没有注册 --status")
        keywords = {kw.arg: kw.value for kw in add_status.keywords}
        help_node = keywords.get("help")
        self.assertIsInstance(help_node, ast.Attribute)
        self.assertEqual(help_node.attr, "SUPPRESS")
        self.assertEqual(getattr(help_node.value, "id", None), "argparse")

        build = self.function("build_parser")
        self.assertEqual([arg.arg for arg in build.args.args], ["require_codes"])
        self.assertEqual(ast.literal_eval(build.args.defaults[0]), True)

        # 行为面：默认解析器没有 --codes 仍然报错；显式关掉才放行。
        code, stderr = _parse_error(deep_paired.build_parser(), ["--status"])
        self.assertEqual(code, deep_paired.EXIT_ARGS)
        self.assertIn("--codes", stderr)
        parsed = deep_paired.build_parser(require_codes=False).parse_args(["--status"])
        self.assertTrue(parsed.status)


class DeepPairedStatusUnchangedTest(DeepPairedStatusBase):
    """⑥：其他模式的输出、usage、help 与改动前逐字节相同。"""

    def test_usage_and_help_match_pinned_baseline(self):
        """usage 全文与 help 的 sha256 都是固定基线，且都不含 ``--status``。"""
        with mock.patch.dict(os.environ, {"COLUMNS": COLUMNS_GOLDEN}, clear=False):
            parser = deep_paired.build_parser()
            usage = parser.format_usage()
            help_text = parser.format_help()

        self.assertNotIn("--status", usage)
        self.assertNotIn("--status", help_text)
        self.assertEqual(usage, USAGE_GOLDEN)
        self.assertEqual(
            hashlib.sha256(help_text.encode("utf-8")).hexdigest(),
            HELP_SHA256,
            "help 文本变了：\n{}".format(help_text),
        )

    def test_hidden_status_option_is_byte_invisible(self):
        """把 ``--status`` 从解析器里摘掉，usage/help/报错文本一个字节都不变。"""
        with mock.patch.dict(os.environ, {"COLUMNS": COLUMNS_GOLDEN}, clear=False):
            parser = deep_paired.build_parser()
            clone = copy.deepcopy(parser)
            clone._actions = [
                action for action in clone._actions if "--status" not in action.option_strings
            ]
            clone._option_string_actions.pop("--status", None)
            for group in clone._action_groups:
                group._group_actions = [
                    action
                    for action in group._group_actions
                    if "--status" not in action.option_strings
                ]

            self.assertEqual(clone.format_usage(), parser.format_usage())
            self.assertEqual(clone.format_help(), parser.format_help())
            for argv in ([], ["--bogus"], ["--codes", "600547"], ["--loop", "0"]):
                self.assertEqual(
                    _parse_error(clone, argv),
                    _parse_error(parser, argv),
                    "argv={}".format(argv),
                )

    def test_help_and_usage_errors_match_head_module(self):
        """``-h`` / 缺 ``--codes`` / 未知参数与 HEAD 的脚本逐字节相同。"""
        head = _load_head_module()

        with mock.patch.dict(os.environ, {"COLUMNS": COLUMNS_GOLDEN}, clear=False):
            cases = [
                ["-h"],
                ["--help"],
                [],
                ["--bogus"],
                ["--codes", "600547", "--loop", "0"],
            ]
            for argv in cases:
                self.assertEqual(
                    _capture(head.main, argv),
                    _capture(deep_paired.main, argv),
                    "argv={}".format(argv),
                )

    def test_default_loop_and_plan_match_head_module_bytes(self):
        """默认单只 / ``--loop`` / ``--plan``（含 ``--json``）与 HEAD 逐字节对拍。

        既有 stdout/stderr/rc，也有落盘 JSONL 的字节；``--plan`` 不建文件这一点
        也一起钉住。
        """
        head = _load_head_module()
        cases = {
            "default-json": ["--codes", "600547,688472", "--day", DAY, "--json"],
            "default-text": ["--codes", "600547,688472", "--day", DAY],
            "loop": ["--codes", "600547,688472", "--day", DAY, "--loop", "2"],
            "plan": ["--codes", "600547", "--day", DAY, "--plan"],
            "plan-json": ["--codes", "600547", "--day", DAY, "--plan", "--json"],
        }

        with _fake_runtime():
            for label, argv in cases.items():
                if "--plan" in argv:
                    # --plan 的 payload 里有 --out 原文，所以两边必须传同一个路径
                    # 才能逐字节比；它本来就不写盘，共用一个路径没有副作用。
                    shared = self.tmpdir / (label + ".jsonl")
                    old = _capture(head.main, argv + ["--out", str(shared)])
                    new = _capture(deep_paired.main, argv + ["--out", str(shared)])
                    self.assertEqual(old, new, label)
                    self.assertFalse(shared.exists(), label + " 不该写盘")
                    continue
                old_out = self.tmpdir / (label + "-head.jsonl")
                new_out = self.tmpdir / (label + "-new.jsonl")
                old = _capture(head.main, argv + ["--out", str(old_out)])
                new = _capture(deep_paired.main, argv + ["--out", str(new_out)])
                self.assertEqual(old, new, label)
                self.assertEqual(old_out.read_bytes(), new_out.read_bytes(), label)

        # 默认路径与 --loop 各写两条记录（顺序、字段、耗时都一致）。
        for label in ("default-text", "loop"):
            written = (self.tmpdir / (label + "-new.jsonl")).read_text(encoding="utf-8")
            self.assertEqual(len(written.splitlines()), 2, label)


if __name__ == "__main__":
    unittest.main()
