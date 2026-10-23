"""深度分析的「机械硬约束」不能再次被宽 except 吃掉。

2026-10-23 在 `analyst.analyze_stock` 的覆盖度提示分支里发现 `confidence = bumped`
—— `bumped` 只在 upgrade 分支里定义，这条路一走就抛 UnboundLocalError；外层
`except Exception` 打在 debug 级别，于是：

  * 覆盖率提示已经拼进 reasoning（部分生效）
  * 后面的 `buy_confidence_guard` 整段被跳过（约束静默缺席）
  * 日志里一个字都没有

现在用 AST 钉三件事：
1) 「覆盖度提示」所在分支不许再给 confidence 赋值；
2) 该段一旦抛异常必须是 warning + exc_info（可见）；
3) 检测器自身要能咬住这段坏代码（用一段合成代码做自测，防止守卫空转）。
"""

import ast
import io
import unittest

ANALYST = "backend/engine/analyst.py"

BUGGY_SNIPPET = '''
def demo(action, score, coverage, confidence):
    if upgrade:
        pass
    else:
        cov_note = ceiling_coverage_note(score, coverage)
        if cov_note:
            reasoning = cov_note
            confidence = bumped
    return confidence
'''


def _module_ast(text=None) -> ast.Module:
    if text is None:
        with io.open(ANALYST, encoding="utf-8") as f:
            text = f.read()
    return ast.parse(text)


def _confidence_assigns_near_coverage(mod: ast.Module) -> list[int]:
    """找出「同一条 If 分支里既调用了覆盖率提示、又给 confidence 赋值」的行号。"""
    bad = []
    for node in ast.walk(mod):
        if not isinstance(node, ast.If):
            continue
        for branch in (node.body, node.orelse):
            src = " ".join(ast.unparse(st) for st in branch)
            if "ceiling_coverage_note" not in src:
                continue
            for st in branch:
                for sub in ast.walk(st):
                    if isinstance(sub, ast.Assign):
                        for t in sub.targets:
                            if isinstance(t, ast.Name) and t.id == "confidence":
                                bad.append(sub.lineno)
    return bad


def _call_name(node) -> str:
    """取出语句/表达式里的函数名（语句是 Expr 包一层 Call）。"""
    if isinstance(node, ast.Expr):
        node = node.value
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute):
            return f.attr
        if isinstance(f, ast.Name):
            return f.id
    return ""


class CoverageNoteDoesNotTouchConfidenceTest(unittest.TestCase):
    def test_detector_bites_on_synthetic_bug(self):
        bad = _confidence_assigns_near_coverage(_module_ast(BUGGY_SNIPPET))
        self.assertTrue(bad, "检测器没抓住合成样例，守卫等于空转")

    def test_real_analyst_is_clean(self):
        self.assertEqual(_confidence_assigns_near_coverage(_module_ast()), [])


class HardGuardFailuresAreVisibleTest(unittest.TestCase):
    def test_factor_guard_except_logs_at_warning(self):
        handlers = [n for n in ast.walk(_module_ast())
                    if isinstance(n, ast.ExceptHandler) and n.body]
        visible = [h for h in handlers
                   if _call_name(h.body[0]) == "warning" and "exc_info" in ast.unparse(h)]
        self.assertTrue(visible, "硬约束段的 except 必须 warning 级别并带 exc_info")


if __name__ == "__main__":
    unittest.main()
