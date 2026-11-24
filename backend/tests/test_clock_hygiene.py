"""静态守卫：测试里禁止「全局替换时钟」。

2026-11-24 的事故：有测试想「冻结今天」，于是全局替换了 ``datetime.date``。后果是
模块里 ``from datetime import date`` 抓到的是被替换的子类，凡是
``isinstance(value, date)`` 的地方全部开始说谎 —— 生产代码没问题，测试红得莫名
其妙。现在的统一做法是 ``backend/tests/_clock.py`` 的 ``pin(module, day)``：只 patch
被测模块自己的 ``date`` 属性，不碰全局。

本模块把这条约定变成可执行的检查：扫描 ``backend/tests/`` 下所有 ``test_*.py`` 的
源码文本，命中下面三类写法即违规（规则表见 ``_RULES``）：

1. ``patch(...)`` 的 target 直接写成 ``datetime.date`` / ``datetime.datetime`` 字符串
   字面量（``mock.patch(...)`` 由同一条规则命中）；
2. ``patch.object(...)`` 的第一个参数是 ``datetime`` 模块、字段名是 ``date`` /
   ``datetime``；
3. 行首直接给 ``datetime.date`` / ``datetime.datetime`` 赋值。

放行：``isinstance(x, datetime.date)``、``datetime.date(2026, 11, 4)``、
``x: datetime.date`` 这类类型标注、``with pin(module, day):`` —— 它们只读，不改任何
东西。白名单只有 ``_clock.py``：它自己就要定义 ``date`` 子类。

实现说明：本文件里的「坏样例」全部用 f-string 拼装（``_DT`` + 字段名），源码文本里
不出现完整触发串，否则守卫会把自己的样例当成违规 ——
``test_guard_file_itself_is_clean`` 守着这条。
"""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent

#: 白名单：只放「必须定义 date 子类」的时钟工具本身。
WHITELIST: frozenset[str] = frozenset({"_clock.py"})

#: 样例串拼装用。直接写全串会让本文件被自己的规则命中。
_DT = "datetime"

#: (规则名, 正则)。正则里必须有名为 ``field`` 的分组：它标出真正作恶的那段文本，
#: 报错行号按它的位置算（多行 ``patch(`` 调用因此指到 target 所在行，而不是
#: ``patch(`` 那一行）。
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "patch-target",
        re.compile(
            r"""\bpatch\s*\(\s*(?P<q>["'])(?P<field>datetime\.(?:date|datetime))(?P=q)"""
        ),
    ),
    (
        "patch-object",
        re.compile(
            r"""\bpatch\.object\(\s*datetime\s*,\s*(?P<q>["'])(?P<field>(?:date|datetime))(?P=q)"""
        ),
    ),
    (
        "assign-target",
        re.compile(
            r"""^[ \t]*datetime\.(?P<field>(?:date|datetime))[ \t]*=(?!=)""", re.M
        ),
    ),
)


@dataclass(frozen=True)
class Violation:
    """一条违规：文件、行号、该行源码、命中的规则名。"""

    filename: str
    line: int
    text: str
    rule: str = ""

    def __str__(self) -> str:
        """``文件:行号: 代码``，可直接拿去定位。"""
        return f"{self.filename}:{self.line}: {self.text}"

    def report(self) -> str:
        """同 ``str()``，末尾补规则名，便于判断该怎么改。"""
        return f"{self.filename}:{self.line}: {self.text}  [{self.rule}]"


def is_whitelisted(path: Path | str) -> bool:
    """该文件是否在扫描白名单里（按文件名判断）。"""
    return Path(path).name in WHITELIST


def iter_test_files(root: Path | str) -> list[Path]:
    """递归列出 ``root`` 下要扫描的 ``test_*.py``，白名单文件永不出现。"""
    root = Path(root)
    found = (p for p in root.rglob("test_*.py") if p.is_file())
    return sorted((p for p in found if not is_whitelisted(p)), key=lambda p: p.as_posix())


def _read_source(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:            # 旧文件可能是 GBK，不该让守卫炸掉
        return path.read_text(encoding="utf-8", errors="replace")


def _line_text(source: str, offset: int) -> str:
    """取 ``offset`` 所在的物理行，去掉首尾空白。"""
    start = source.rfind("\n", 0, offset) + 1
    end = source.find("\n", offset)
    if end < 0:
        end = len(source)
    return source[start:end].strip()


def find_violations(source: str, *, filename: str = "<memory>") -> list[Violation]:
    """在 ``source`` 文本里找「全局改时钟」的写法，按行号排序返回。"""
    hits: list[Violation] = []
    for rule, pattern in _RULES:
        for match in pattern.finditer(source):
            anchor = match.start("field")
            hits.append(
                Violation(
                    filename=filename,
                    line=source.count("\n", 0, anchor) + 1,
                    text=_line_text(source, anchor),
                    rule=rule,
                )
            )
    hits.sort(key=lambda v: (v.line, v.rule))
    return hits


def _display_name(path: Path) -> str:
    """尽量给相对当前目录的路径（可粘进编辑器）；不在当前目录下就用绝对路径。"""
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def scan_tree(root: Path | str) -> list[Violation]:
    """扫描整棵目录树，返回全部违规。"""
    violations: list[Violation] = []
    for path in iter_test_files(root):
        violations.extend(find_violations(_read_source(path), filename=_display_name(path)))
    violations.sort(key=lambda v: (v.filename, v.line, v.rule))
    return violations


# ---------------------------------------------------------------------------
# 坏样例拼装器：源码里只出现 ``_DT``，不出现完整的触发串。
# ---------------------------------------------------------------------------


def _patch_sample(field: str, quote: str = '"') -> str:
    """拼出 ``patch(<引号>datetime.<field><引号>, FixedDate)`` 这样的坏样例。"""
    return f"patch({quote}{_DT}.{field}{quote}, FixedDate)"


def _patch_object_sample(field: str, quote: str = '"') -> str:
    """拼出 ``patch.object(datetime, <引号><field><引号>, FixedDate)``。"""
    return f"patch.object({_DT}, {quote}{field}{quote}, FixedDate)"


def _assign_sample(field: str) -> str:
    """拼出 ``datetime.<field> = FixedDate``。"""
    return f"{_DT}.{field} = FixedDate"


class ClockHygieneRepositoryTest(unittest.TestCase):
    """对真实仓库跑的扫描。"""

    def test_no_global_clock_patching_in_tests(self):
        violations = scan_tree(TESTS_DIR)
        detail = "\n".join(v.report() for v in violations)
        self.assertEqual(
            [], violations,
            f"发现 {len(violations)} 处「全局替换时钟」，请改用 backend/tests/_clock.py "
            f"的 pin(module, day)：\n{detail}")

    def test_whitelist_covers_clock_module(self):
        clock = TESTS_DIR / "_clock.py"
        self.assertTrue(clock.is_file(), "backend/tests/_clock.py 不见了，白名单已失效")
        self.assertTrue(is_whitelisted(clock), "_clock.py 应在白名单里（它要定义 date 子类）")
        self.assertFalse(is_whitelisted(TESTS_DIR / "test_clock_hygiene.py"),
                         "守卫自身不在白名单里：它必须能被自己的规则扫")
        names = {p.name for p in iter_test_files(TESTS_DIR)}
        self.assertNotIn(clock.name, names, "_clock.py 不应出现在扫描列表里")
        flagged = {v.filename for v in scan_tree(TESTS_DIR)}
        self.assertFalse([n for n in flagged if n.endswith("/_clock.py")],
                         f"_clock.py 被扫描了：{sorted(flagged)[:5]}")

    def test_guard_file_itself_is_clean(self):
        source = Path(__file__).read_text(encoding="utf-8")
        hits = find_violations(source, filename="test_clock_hygiene.py")
        self.assertEqual(
            [], hits,
            "守卫文件里出现了完整触发串，请改用 _patch_sample/_assign_sample 拼接：\n"
            + "\n".join(str(h) for h in hits))


class ClockHygienePatternTest(unittest.TestCase):
    """喂内存字符串，验证规则该抓的抓、该放的放。"""

    def test_guard_flags_known_bad_patterns(self):
        cases = {
            "patch 双引号 date": (_patch_sample("date"), "patch-target"),
            "patch 单引号 date": (_patch_sample("date", "'"), "patch-target"),
            "patch 双引号 datetime": (_patch_sample("datetime"), "patch-target"),
            "patch 单引号 datetime": (_patch_sample("datetime", "'"), "patch-target"),
            "mock.patch 双引号 date": ("mock." + _patch_sample("date"), "patch-target"),
            "patch.object 双引号 date": (_patch_object_sample("date"), "patch-object"),
            "patch.object 单引号 date": (_patch_object_sample("date", "'"), "patch-object"),
            "patch.object 双引号 datetime": (_patch_object_sample("datetime"), "patch-object"),
            "patch.object 单引号 datetime": (_patch_object_sample("datetime", "'"), "patch-object"),
            "赋值 date": (_assign_sample("date"), "assign-target"),
            "赋值 datetime": (_assign_sample("datetime"), "assign-target"),
            "缩进赋值 date": ("    " + _assign_sample("date"), "assign-target"),
        }
        for label, (source, expected_rule) in cases.items():
            with self.subTest(case=label):
                hits = find_violations(source, filename="sample.py")
                self.assertTrue(hits, f"没识别出坏写法 {label}：{source!r}")
                self.assertEqual(expected_rule, hits[0].rule,
                                 f"{label} 命中了错误的规则：{[h.rule for h in hits]}")

    def test_guard_allows_module_local_pin(self):
        source = "\n".join([
            "from datetime import date",
            "from unittest import mock",
            "",
            "from backend.tests._clock import pin",
            "",
            "",
            "def test_something(self):",
            "    with pin(audit_module, date(2026, 11, 4)):",
            "        self.assertEqual(audit_module.run(), [])",
            "    self.assertTrue(isinstance(day, datetime.date))",
            "    self.assertEqual(day, datetime.date(2026, 11, 4))",
            "    self.assertLess(day, datetime.date(2026, 11, 5))",
            "    self.assertNotEqual(stamp, datetime.datetime.now())",
            "    fake = mock.Mock()",
            "    fake.date = date(2026, 11, 4)",
            "    today = datetime.date.today()",
        ])
        hits = find_violations(source, filename="sample.py")
        self.assertEqual([], hits, "合法写法被误报了：\n" + "\n".join(h.report() for h in hits))

    def test_guard_allows_type_annotations(self):
        source = "\n".join([
            "def build(day: datetime.date = None) -> datetime.datetime:",
            "    stamp: datetime.datetime = datetime.datetime.now()",
            "    return stamp",
        ])
        hits = find_violations(source, filename="sample.py")
        self.assertEqual([], hits, "类型标注被误报成赋值：\n" + "\n".join(h.report() for h in hits))

    def test_guard_reports_line_numbers(self):
        source = "\n".join([
            "import datetime",                       # 1
            "",                                      # 2
            _patch_sample("date"),                   # 3
            "",                                      # 4
            _patch_object_sample("datetime", "'"),   # 5
            "",                                      # 6
            _assign_sample("date"),                  # 7
        ])
        hits = find_violations(source, filename="sample.py")
        self.assertEqual([3, 5, 7], [h.line for h in hits],
                         f"行号不对：{[str(h) for h in hits]}")
        self.assertEqual([3, 5, 7], sorted({h.line for h in hits}))
        self.assertEqual(_patch_sample("date"), hits[0].text)
        self.assertEqual(_patch_object_sample("datetime", "'"), hits[1].text)
        self.assertEqual(_assign_sample("date"), hits[2].text)

    def test_multiline_patch_reports_target_line(self):
        source = "\n".join([
            "mock.patch(",
            '    "' + _DT + '.date",',
            "    FixedDate,",
            ")",
        ])
        hits = find_violations(source, filename="sample.py")
        self.assertEqual(1, len(hits), f"多行调用没识别出来：{[str(h) for h in hits]}")
        self.assertEqual(2, hits[0].line, "多行调用应报 target 字面量所在行，而不是 patch( 那行")


class ClockHygieneScanTest(unittest.TestCase):
    """扫描器本身的行为（在临时目录里跑，不碰仓库）。"""

    def test_scan_tree_walks_subdirectories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "integration").mkdir()
            (root / "test_ok.py").write_text(
                "with pin(module, day):\n    pass\n", encoding="utf-8")
            (root / "integration" / "test_bad.py").write_text(
                "import datetime\n" + _assign_sample("date") + "\n", encoding="utf-8")
            names = sorted(p.name for p in iter_test_files(root))
            self.assertEqual(["test_bad.py", "test_ok.py"], names, "递归/筛选不对")
            hits = scan_tree(root)
        self.assertEqual(1, len(hits),
                         f"只应报 integration/test_bad.py：{[str(h) for h in hits]}")
        self.assertTrue(hits[0].filename.replace("\\", "/").endswith("integration/test_bad.py"),
                        f"文件名不对：{hits[0].filename}")
        self.assertEqual(2, hits[0].line)

    def test_violation_format_is_actionable(self):
        source = "import datetime\n" + _assign_sample("date") + "\n"
        hits = find_violations(source, filename="backend/tests/test_x.py")
        self.assertEqual(1, len(hits))
        self.assertEqual(
            "backend/tests/test_x.py:2: " + _assign_sample("date"), str(hits[0]))
        self.assertIn("[assign-target]", hits[0].report())


if __name__ == "__main__":
    unittest.main(verbosity=2)
