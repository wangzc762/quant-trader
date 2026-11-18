"""日报「可选行」打桩守卫（棘轮式）。

2026-11 容器里挂过一次、开发机上完全看不见：有人新加了一个 `_*_for_report`
旁路函数，某个老 fixture 没有对它打桩 —— 开发机上该行因缺数据本来就返回空串，
所以断言照过；容器里数据齐全，这一行真的出现，把后续的按位置取值的断言整体顶歪。

这里不做「全部改好」，只把今天的欠账冻结成基线（棘轮）：老文件维持现状可以，
新文件必须把 9 个旁路全部打桩，任何人再往老文件里新增未打桩的旁路就会红。

纯静态分析：不 import job_defs、不连 Mongo、不写盘。
"""
import re
import unittest
from pathlib import Path
from typing import Sequence

# 今天各测试文件里「没有打桩」的旁路集合（= 冻结的欠账）。
# 修好一个文件后请删掉对应条目，test_baseline_is_not_stale 会提醒。
BASELINE = {
    "test_daily_news_quality.py": frozenset({
        "_audit_line_for_report", "_deep_budget_for_report", "_exec_stats_for_report",
        "_no_trade_line_for_report", "_resume_line_for_report", "_shadow_line_for_report",
        "_track_line_for_report"}),
    "test_daily_report.py": frozenset({
        "_exec_stats_for_report", "_no_trade_line_for_report",
        "_resume_line_for_report", "_track_line_for_report"}),
    "test_daily_report_quality.py": frozenset({
        "_audit_line_for_report", "_deep_budget_for_report", "_exec_stats_for_report",
        "_news_quality_for_report", "_no_trade_line_for_report", "_resume_line_for_report",
        "_shadow_line_for_report", "_track_line_for_report"}),
    "test_job_defs_audit.py": frozenset({
        "_exec_stats_for_report", "_resume_line_for_report", "_track_line_for_report"}),
    "test_job_defs_maturity.py": frozenset({
        "_audit_line_for_report", "_deep_budget_for_report", "_exec_stats_for_report",
        "_news_quality_for_report", "_no_trade_line_for_report", "_resume_line_for_report",
        "_shadow_line_for_report", "_streak_line_for_report", "_track_line_for_report"}),
    "test_job_defs_no_trade.py": frozenset({
        "_audit_line_for_report", "_deep_budget_for_report", "_exec_stats_for_report",
        "_news_quality_for_report", "_resume_line_for_report", "_shadow_line_for_report",
        "_streak_line_for_report", "_track_line_for_report"}),
    "test_job_defs_shadow.py": frozenset(),
    "test_job_defs_track_line.py": frozenset(),
}

# 顶层 def，名字以 _for_report 结尾；不带前导空白，避免把嵌套/带缩进的 def 算进来
_BYPASS_RE = re.compile(r"^def\s+(_[A-Za-z0-9_]+_for_report)\s*\(", re.M)
# 只要文本里出现这两个调用之一，就认定该模块会构造日报
_BUILD_MARKERS = ("_job_daily_report(", "_daily_report_text(")


def _repo_root() -> Path:
    """backend/tests/xxx.py 往上两级就是仓库根。"""
    return Path(__file__).resolve().parents[2]


def _job_defs_source() -> str:
    return (_repo_root() / "backend" / "job_defs.py").read_text(encoding="utf-8")


def _bypass_names(job_defs_source: str) -> list[str]:
    """从源码文本里抽取旁路函数名（去重排序）。

    刻意只吃字符串、不自己读文件：这样可以拿合成文本来验证检测器本身有效。
    """
    return sorted(set(_BYPASS_RE.findall(job_defs_source)))


def _report_builders(tests_dir: Path) -> dict[str, str]:
    """{文件名: 源码}，只收出现过构造日报调用的 test_*.py。

    跳过本文件自己：下面的自检用例里会出现这些字面量，但守卫并不构造日报，
    把它算进来会让「构造日报的模块数」虚高。
    """
    self_path = Path(__file__).resolve()
    builders: dict[str, str] = {}
    for path in sorted(tests_dir.glob("test_*.py")):
        if path.resolve() == self_path:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(marker in text for marker in _BUILD_MARKERS):
            builders[path.name] = text
    return builders


def _missing_stubs(source: str, bypasses: Sequence[str]) -> set[str]:
    """源码里没有出现的旁路名（子串判断，不求精确：打桩/引用都算）。"""
    return {name for name in bypasses if name not in source}


class ReportBypassGuardStaticTest(unittest.TestCase):
    def test_bypass_names_are_found(self):
        names = _bypass_names(_job_defs_source())
        self.assertGreaterEqual(len(names), 9, f"只找到 {len(names)} 个旁路，检测器可能坏了：{names}")
        self.assertEqual(names, sorted(set(names)), "旁路名有重复")
        for name in names:
            self.assertTrue(name.startswith("_") and name.endswith("_for_report"),
                            f"{name} 不符合 _*_for_report 命名")

    def test_no_new_missing_stubs(self):
        bypasses = _bypass_names(_job_defs_source())
        builders = _report_builders(_repo_root() / "backend" / "tests")
        lines = []
        for name, source in builders.items():
            missing = _missing_stubs(source, bypasses)
            recorded = BASELINE.get(name, frozenset())
            new = missing - recorded
            if new:
                lines.append(f"{name}: 新增未打桩 {sorted(new)}")
        if lines:
            self.fail("这些文件构造了日报，却漏掉了新增的旁路（要么用 "
                      "mock.patch.object(job_defs, '_xxx_for_report', ...) 打桩，"
                      "要么把条目录进 BASELINE 说明白）：\n" + "\n".join(lines))

    def test_baseline_files_still_exist(self):
        builders = _report_builders(_repo_root() / "backend" / "tests")
        gone = sorted(set(BASELINE) - set(builders))
        self.assertEqual(gone, [],
                         f"BASELINE 里的文件已不存在或不再构造日报，请删除这些条目：{gone}")

    def test_baseline_is_not_stale(self):
        # 故意如此：欠账被真的修掉之后，基线必须跟着缩小，而不是继续悄悄放行。
        # 若这里红了，说明该文件已修好 —— 从 BASELINE 删掉对应条目即可。
        bypasses = _bypass_names(_job_defs_source())
        builders = _report_builders(_repo_root() / "backend" / "tests")
        stale = []
        for name, recorded in BASELINE.items():
            actual = _missing_stubs(builders.get(name, ""), bypasses)
            fixed = recorded - actual
            if fixed:
                stale.append(f"{name}: 已补上 {sorted(fixed)}，请从 BASELINE 删除该条目")
        self.assertEqual(stale, [], "\n".join(stale))

    def test_detector_catches_a_removed_stub(self):
        # 自检：合成一段「只打了一个桩」的源码，检测器必须报出其余全部旁路。
        bypasses = _bypass_names(_job_defs_source())
        stubbed = bypasses[0]
        source = "def _build():\n    job_defs._job_daily_report(...)\n" \
                 f"    job_defs.{stubbed} = lambda *a, **k: ''\n"
        missing = _missing_stubs(source, bypasses)
        expected = set(bypasses) - {stubbed}
        self.assertEqual(missing, expected, f"检测器漏报：期望 {sorted(expected)}")
        self.assertEqual(len(missing), len(bypasses) - 1)  # 今天 9 个旁路 → 报 8 个

    def test_guard_is_not_vacuous(self):
        # 扫描本身失效（目录改了、glob 坏了）时，别让上面几条用例空转成绿灯。
        builders = _report_builders(_repo_root() / "backend" / "tests")
        self.assertGreaterEqual(len(builders), 10, f"只扫到 {len(builders)} 个构造日报的文件")
        # 基线是「欠账快照」，随还债一路缩到 0 是它的正常归宿 —— 所以**不能**用
        # 条数当「没空转」的证据（第 41 轮还掉三只欠账时，写死的下界 10 反而成了
        # 还债的障碍）。只校验结构：条目都是真的构造者，且不超过构造者数量。
        self.assertLessEqual(len(BASELINE), len(builders),
                             f"BASELINE 有 {len(BASELINE)} 条，但只扫到 {len(builders)} 个构造者")
        unknown = sorted(set(BASELINE) - set(builders))
        self.assertEqual(unknown, [], f"BASELINE 里这些文件已不再构造日报：{unknown}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
