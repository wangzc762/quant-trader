"""前端调用的每个接口都必须真的存在于后端 schema 里。

为什么值得一条测试：前端 404 不会抛错，页面只是显示空表/空白。接口改名、漏
注册路由、前缀写错时，用户看到的是「没有数据」，后端日志里什么都没有 ——
2026-10 排查「选股/任务中心为什么是空的」就花在这类症状上。

这里把 `frontend/src/api/index.js` 里的调用与 `app.openapi()` 对一遍：
路径做规范化（`${id}` / `{run_id}` 都折成 `{}`，去掉查询串）后必须完全一致。
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
API_JS = REPO / "frontend" / "src" / "api" / "index.js"

_CALL_RE = re.compile(r"http\.(get|post|put|delete)\(\s*[`'\"]([^`'\"]+)")


def _norm(path: str) -> str:
    """去掉查询串，把路径参数统一成 `{}`。"""
    return re.sub(r"\{[^}]+\}", "{}", path.split("?")[0])


@unittest.skipUnless(API_JS.exists(), "前端源码不在仓库里")
class FrontendApiContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        try:
            from backend.main import app
        except Exception as e:                      # 本地缺 fastapi/apscheduler
            raise unittest.SkipTest(f"无法导入 app: {e}")
        cls.paths = {_norm(p) for p in app.openapi().get("paths", {})}

    def _calls(self):
        js = API_JS.read_text(encoding="utf-8")
        return _CALL_RE.findall(js)

    def test_parsed_some_calls(self):
        # 正则失效会静默通过，所以先证明它确实解析到了东西
        self.assertGreater(len(self._calls()), 30)

    def test_every_frontend_call_exists_in_schema(self):
        missing = []
        for method, raw in self._calls():
            if not raw.startswith("/"):
                continue
            path = _norm("/api" + re.sub(r"\$\{[^}]+\}", "{id}", raw))
            if path not in self.paths:
                missing.append(f"{method.upper()} {path}")
        self.assertEqual(missing, [],
                         "前端调用了后端不存在的接口（页面会静默显示空白）")


if __name__ == "__main__":
    unittest.main()
