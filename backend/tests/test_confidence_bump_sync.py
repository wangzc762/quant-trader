"""自动升级买入时，置信度必须真的被改掉。

2026-11-02 实测（生产 515650，真实远程模型）：深度分析把「持有 0.58」升成
「买入」、理由里写了「置信度由 0.58 抬至 0.70 以满足风控门槛」，但 `confidence`
变量没赋值，紧接着的 `buy_confidence_guard` 又用 0.58 再抬一次 —— 结论末尾挂上
两句几乎一样的说明。这里用 AST 钉住「抬了就要赋值」，再用行为断言证明不会重复抬。
"""
import ast
import io
import unittest

from backend.engine import signal_history as sh

ANALYST = "backend/engine/analyst.py"


def _upgrade_branch_assigns_confidence() -> list[int]:
    """找出 `bumped > confidence` 分支里没有给 confidence 赋值的升级语句。"""
    with io.open(ANALYST, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        src = " ".join(ast.unparse(st) for st in node.body)
        if "upgrade_confidence" not in src:
            continue
        has_assign = any(
            isinstance(sub, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "confidence"
                    for t in sub.targets)
            for st in node.body for sub in ast.walk(st))
        if not has_assign:
            bad.append(node.lineno)
    return bad


class UpgradeConfidenceSyncTest(unittest.TestCase):
    def test_analyst_assigns_confidence_after_bump(self):
        self.assertEqual(_upgrade_branch_assigns_confidence(), [],
                         "升级分支必须把 confidence 改成 bumped，否则 guard 会重复抬")

    def test_upgrade_then_guard_does_not_bump_twice(self):
        conf = sh.upgrade_confidence(0.58, 0.65)
        self.assertEqual(conf, 0.70)
        conf2, note = sh.buy_confidence_guard("买入", 0.647, conf, 0.65)
        self.assertEqual(conf2, conf)
        self.assertEqual(note, "", "已经在门槛之上，guard 不该再挂一条说明")

    def test_guard_still_bumps_when_below_gate(self):
        conf, note = sh.buy_confidence_guard("买入", 0.70, 0.55, 0.65)
        self.assertEqual(conf, 0.70)
        self.assertIn("抬至 0.70", note)


if __name__ == "__main__":
    unittest.main()
