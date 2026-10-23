"""套件自身的完整性守卫。

2026-10-23 踩过：用同名文件写新测试，把上一轮刚写的 5 条回归测试整文件覆盖掉。
unittest 只会说「OK」，总数从 1527 掉到 1522 也没有任何提示 —— 一条防线就这么
无声消失了。所以把「套件规模与结构」本身也测一测：

1. 每个 `test_*.py` 至少要有 1 个 `def test_`（防止空文件 / 被清空 / 只剩 docstring）；
2. 用例总数不得低于一个远低于现状的下限（现状 ~1500，下限 1400）；
3. 同一个 TestCase 类名不要在多个模块里重复（重复常见于「复制旧文件再改」，
   往往意味着有一份被遗忘的旧用例留在原地悄悄跑）；
4. `backend/tests/__init__.py` 必须存在（它负责把日志/看门狗状态/调度库重定向到
   临时目录，缺了整套测试就会去污染生产状态）。
"""
import os
import re
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
MIN_TOTAL_CASES = 1400

_CLASS_RE = re.compile(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\(([^)]*)\)", re.M)
_DEF_RE = re.compile(r"^\s+def\s+test_[A-Za-z0-9_]*\s*\(", re.M)


def _modules() -> list[str]:
    return sorted(f for f in os.listdir(TESTS_DIR)
                  if f.startswith("test_") and f.endswith(".py"))


def _read(name: str) -> str:
    with open(os.path.join(TESTS_DIR, name), encoding="utf-8") as fh:
        return fh.read()


class SuiteShapeTest(unittest.TestCase):
    def test_every_module_has_cases(self):
        empty = []
        for name in _modules():
            if not _DEF_RE.search(_read(name)):
                empty.append(name)
        self.assertEqual(empty, [], f"这些测试模块里一个用例都没有：{empty}")

    def test_total_case_count_floor(self):
        total = sum(len(_DEF_RE.findall(_read(n))) for n in _modules())
        self.assertGreaterEqual(
            total, MIN_TOTAL_CASES,
            f"用例总数只有 {total}，低于下限 {MIN_TOTAL_CASES} —— 可能有用例被覆盖或删除")

    def test_testcase_class_names_are_unique(self):
        owner: dict[str, str] = {}
        dup: list[str] = []
        for name in _modules():
            for cls, bases in _CLASS_RE.findall(_read(name)):
                if "TestCase" not in bases:
                    continue
                if cls in owner and owner[cls] != name:
                    dup.append(f"{cls}（{owner[cls]} 与 {name}）")
                else:
                    owner[cls] = name
        self.assertEqual(dup, [], f"这些 TestCase 类名在多个模块重复：{dup}")

    def test_init_guard_present(self):
        path = os.path.join(TESTS_DIR, "__init__.py")
        self.assertTrue(os.path.isfile(path), "backend/tests/__init__.py 不见了")
        body = _read("__init__.py")
        self.assertIn("WATCHDOG_STATE_PATH", body)
        self.assertIn("SCHEDULER_DB_PATH", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
