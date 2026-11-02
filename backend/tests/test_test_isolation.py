"""测试进程隔离：别把测试进程的「目标指纹/库名」写进生产。

2026-11-02 事故：在 quant-scheduler 容器里跑一次全量测试，生产 backend 的
`/health/ready` 立刻 503 —— 因为某个用例会起 API 的 lifespan，那里
`environment.record_target("api")` 写的是共享卷里的 `data/runtime_target.json`，
而测试进程的库名已被切成 `quant_trader_test`。于是 readiness 看到
「API 连 quant_trader_test、scheduler 连 quant_trader」→ 判数据分裂。

`backend/tests/__init__.py` 现在统一把这类「顺带写的状态文件」挪到临时目录。
这个文件是那条规则的回归测试：一旦有人删掉那行 setdefault，这里会红。
"""
import os
import tempfile
import unittest


class TestSuiteIsolationTest(unittest.TestCase):
    def test_target_record_path_points_to_temp(self):
        from backend import environment as env

        path = str(env.target_record_path())
        self.assertIn(tempfile.gettempdir(), path)
        self.assertNotIn("/app/data/runtime_target.json", path.replace("\\", "/"))

    def test_mongo_database_is_isolated(self):
        self.assertEqual(os.environ.get("MONGODB_DATABASE"), "quant_trader_test")

    def test_record_target_writes_isolated_file_only(self):
        from backend import environment as env

        before = env.target_record_path()
        self.assertIn(tempfile.gettempdir(), str(before))
        entry = env.record_target("api")
        self.assertEqual(entry["role"], "api")
        data = env.read_recorded_targets()
        self.assertIn("api", data)
        # 记录仍落在临时路径，没有溢出到生产 data 卷
        self.assertEqual(env.target_record_path(), before)


if __name__ == "__main__":
    unittest.main()
