"""配置缓存必须能跨进程生效。

事故背景：设置页把开关写进 MongoDB，API 进程自己清了缓存、页面显示已保存，
但调度进程（另一个容器里的另一个进程）还拿着启动时读的旧配置 —— 用户以为
改好了，实际要重启容器才生效。2026-10-21 排查「盘前自动执行」开关时撞到：
库里 `sim.auto_analyze=true`，scheduler 进程里仍是 false。

这里用 30 秒 TTL 兜住：改动最迟半分钟内对所有进程可见。
"""
import time
import unittest
from unittest import mock

from backend import config


class ConfigCacheTtlTest(unittest.TestCase):

    def setUp(self):
        self._orig_cached = config._cached
        self._orig_at = config._cached_at
        config.invalidate_cache()

    def tearDown(self):
        config._cached = self._orig_cached
        config._cached_at = self._orig_at

    def test_cache_is_reused_within_ttl(self):
        calls = []

        def fake_load():
            calls.append(1)
            return {"v": len(calls)}

        with mock.patch.object(config, "_load", side_effect=fake_load):
            first = config.get_config()
            second = config.get_config()
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1)

    def test_cache_expires_after_ttl(self):
        calls = []

        def fake_load():
            calls.append(1)
            return {"v": len(calls)}

        with mock.patch.object(config, "_load", side_effect=fake_load):
            config.get_config()
            # 把缓存时间往前拨过期
            config._cached_at = time.monotonic() - config.CACHE_TTL_SECONDS - 1
            second = config.get_config()
        self.assertEqual(len(calls), 2)
        self.assertEqual(second["v"], 2)

    def test_save_config_invalidates_immediately(self):
        config._cached = {"stale": True}
        config._cached_at = time.monotonic()
        saved = {}

        def fake_update_one(*a, **k):
            saved["ok"] = True

        class _Coll:
            def update_one(self, *a, **k):
                fake_update_one()

        class _Db:
            def __getitem__(self, name):
                return _Coll()

        with mock.patch("backend.db.get_db", return_value=_Db()):
            config.save_config({"sim": {"auto_analyze": True}})
        self.assertTrue(saved.get("ok"))
        self.assertIsNone(config._cached)
        self.assertEqual(config._cached_at, 0.0)

    def test_ttl_is_short_enough_for_ops(self):
        """TTL 必须小到「改完等一会儿就生效」，又不能短到每次都读库。"""
        self.assertLessEqual(config.CACHE_TTL_SECONDS, 60)
        self.assertGreaterEqual(config.CACHE_TTL_SECONDS, 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
