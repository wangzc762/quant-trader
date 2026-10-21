"""路由声明顺序：静态路径不能被前面的 `{参数}` 路径遮住。

为什么需要这条测试
------------------
FastAPI 按**声明顺序**匹配路由。同一个 router 里只要先声明了
`/screening/{screening_id}`，后声明的 `/screening/valuation-dist` 就永远
进不去 —— 请求会落进参数路由，把 "valuation-dist" 当 ID 去查库。

2026-10-21 生产日志里的
`按ID读取选股结果失败: 'valuation-dist' is not a valid ObjectId`
就是这条遮蔽造成的：估值分布接口一直是 404，而表面只留了一行 warning。

这条测试不依赖 fastapi，纯读源码，本地也能跑。
"""
import re
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROUTES_FILES = ("api/routes.py", "api/scheduler_routes.py")

_DECORATOR = re.compile(r'@router\.(get|post|put|patch|delete)\(\s*[\'"]([^\'"]+)[\'"]')
_PARAM = re.compile(r"\{[^}/]+\}")


def _routes(path: Path) -> list[tuple[int, str, str]]:
    """返回 [(行号, 方法, 路径)]，按源码顺序。"""
    out = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = _DECORATOR.search(line)
        if m:
            out.append((lineno, m.group(1).upper(), m.group(2)))
    return out


def _pattern(path: str) -> re.Pattern:
    """把 `/jobs/{job_id}/run` 变成匹配具体路径的正则。"""
    parts, last = [], 0
    for m in _PARAM.finditer(path):
        parts.append(re.escape(path[last:m.start()]))
        parts.append("[^/]+")
        last = m.end()
    parts.append(re.escape(path[last:]))
    return re.compile("^" + "".join(parts) + "$")


class RouteOrderTest(unittest.TestCase):
    def test_static_route_is_not_shadowed_by_earlier_param_route(self):
        problems = []
        for rel in ROUTES_FILES:
            path = BACKEND / rel
            if not path.exists():
                continue
            routes = _routes(path)
            for lineno, method, route in routes:
                if "{" in route:
                    continue
                for prev_lineno, prev_method, prev_route in routes:
                    if prev_lineno >= lineno:
                        break
                    if "{" not in prev_route:
                        continue
                    # 不同方法的声明顺序互不影响
                    if method != prev_method:
                        continue
                    if _pattern(prev_route).match(route):
                        problems.append(
                            f"{rel}:{lineno} {method} {route} 被 "
                            f"{rel}:{prev_lineno} {method} {prev_route} 遮住")
        self.assertEqual(problems, [], "存在被参数路由遮蔽的静态路由：\n" + "\n".join(problems))

    def test_valuation_dist_is_declared_before_screening_detail(self):
        routes = _routes(BACKEND / "api/routes.py")
        static = [ln for ln, m, p in routes if p == "/screening/valuation-dist"]
        dynamic = [ln for ln, m, p in routes if p == "/screening/{screening_id}"]
        self.assertTrue(static, "估值分布接口消失了")
        self.assertTrue(dynamic, "选股详情接口消失了")
        self.assertLess(static[0], dynamic[0],
                        "/screening/valuation-dist 必须在 /screening/{screening_id} 之前声明")


if __name__ == "__main__":
    unittest.main()
