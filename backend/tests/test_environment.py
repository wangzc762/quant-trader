"""P3 环境与目标守卫回归（规格书 §8.1 / §8.2 / §8.3）。

覆盖：
- 生产环境主机名含 test → readiness 必须失败；
- 测试环境库名不含 test 标记 → 拒绝运行；
- API 与 scheduler 目标不一致 → 失败；
- 健康响应只暴露安全摘要，不含用户名/密码/连接串；
- 数据一致性快照与比对（归零与目标变化必须告警）；
- 非法 APP_ENV 安全降级。

这些是「系统照常运行但数据全写错地方」的唯一防线，必须有测试。
"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from backend import environment as env


class _EnvCase(unittest.TestCase):
    """每个用例独立的 APP_ENV 与目标记录文件。"""

    KEYS = ("APP_ENV", "MONGODB_HOST", "MONGODB_PORT", "MONGODB_DATABASE",
            "MONGODB_USERNAME", "MONGODB_PASSWORD", "MYSQL_HOST", "MYSQL_PORT",
            "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD",
            "TARGET_RECORD_PATH")

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in self.KEYS}
        self._tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self._tmp.close()
        os.environ["TARGET_RECORD_PATH"] = self._tmp.name
        for k in self.KEYS:
            if k != "TARGET_RECORD_PATH":
                os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            os.unlink(self._tmp.name)
        except OSError:
            pass


class EnvironmentModeTest(_EnvCase):
    def test_default_is_development(self):
        os.environ.pop("APP_ENV", None)
        self.assertEqual(env.current_env(), env.ENV_DEVELOPMENT)
        self.assertFalse(env.is_production())

    def test_valid_envs_recognised(self):
        for value, expected in (("production", env.ENV_PRODUCTION),
                                ("test", env.ENV_TEST),
                                ("development", env.ENV_DEVELOPMENT),
                                ("PRODUCTION", env.ENV_PRODUCTION),
                                (" Test ", env.ENV_TEST)):
            os.environ["APP_ENV"] = value
            self.assertEqual(env.current_env(), expected, value)

    def test_invalid_env_falls_back_to_development(self):
        """非法 APP_ENV 不能当成生产（否则会让本地直接不可用）。"""
        os.environ["APP_ENV"] = "bogus"
        self.assertEqual(env.current_env(), env.ENV_DEVELOPMENT)

    def test_empty_env_falls_back(self):
        os.environ["APP_ENV"] = "   "
        self.assertEqual(env.current_env(), env.ENV_DEVELOPMENT)


class ProductionGuardTest(_EnvCase):
    """§8.2：生产不得连测试实例。"""

    def test_production_with_test_mongo_host_fails(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "qt-test-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        problems = env.environment_violations()
        self.assertTrue(problems)
        self.assertTrue(any("MONGODB_HOST" in p for p in problems))

    def test_production_with_test_mysql_host_fails(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "qt-test-mysql"
        self.assertTrue(any("MYSQL_HOST" in p
                            for p in env.environment_violations()))

    def test_production_with_clean_hosts_passes(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self.assertEqual(env.environment_violations(), [])
        ok, detail = env.environment_ok()
        self.assertTrue(ok)
        self.assertIn("production", detail)

    def test_production_missing_hosts_fails(self):
        os.environ["APP_ENV"] = "production"
        problems = env.environment_violations()
        self.assertTrue(any("MONGODB_HOST" in p for p in problems))
        self.assertTrue(any("MYSQL_HOST" in p for p in problems))

    def test_various_test_host_markers_detected(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MYSQL_HOST"] = "mysql"
        for host in ("qt-test-mongo", "mongo-test", "test-db", "staging-mongo",
                     "sandbox-db", "dev-mongo"):
            os.environ["MONGODB_HOST"] = host
            self.assertTrue(env.environment_violations(),
                            f"{host} 应被识别为测试实例")

    def test_development_not_blocked(self):
        """开发环境连测试实例是正常的，不应被拦。"""
        os.environ["APP_ENV"] = "development"
        os.environ["MONGODB_HOST"] = "qt-test-mongo"
        os.environ["MYSQL_HOST"] = "qt-test-mysql"
        self.assertEqual(env.environment_violations(), [])


class TestEnvGuardTest(_EnvCase):
    """§8.2：测试环境库名必须有测试标记，防止写进真实库。"""

    def setUp(self):
        super().setUp()
        os.environ["APP_ENV"] = "test"
        os.environ["MONGODB_HOST"] = "qt-test-mongo"
        os.environ["MYSQL_HOST"] = "qt-test-mysql"

    def test_production_db_names_rejected(self):
        os.environ["MONGODB_DATABASE"] = "quant_trader"
        os.environ["MYSQL_DATABASE"] = "home"
        problems = env.environment_violations()
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("MONGODB_DATABASE" in p for p in problems))
        self.assertTrue(any("MYSQL_DATABASE" in p for p in problems))

    def test_test_db_names_accepted(self):
        os.environ["MONGODB_DATABASE"] = "qt_test_quant"
        os.environ["MYSQL_DATABASE"] = "qt_test_home"
        self.assertEqual(env.environment_violations(), [])

    def test_ledger_and_backup_names_rejected(self):
        for name in ("ledger", "quant_backup_test2", "home"):
            os.environ["MYSQL_DATABASE"] = name
            self.assertTrue(env.environment_violations(), name)


class SafeSummaryTest(_EnvCase):
    """§8.2：只暴露 host/port/database，不含任何凭据。"""

    def test_summary_has_no_credentials(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MONGODB_USERNAME"] = "secretuser"
        os.environ["MONGODB_PASSWORD"] = "secretpass"
        os.environ["MYSQL_USER"] = "secretuser"
        os.environ["MYSQL_PASSWORD"] = "secretpass"
        blob = json.dumps(env.target_summary(), ensure_ascii=False)
        for bad in ("secretuser", "secretpass", "password", "username",
                    "authSource", "://"):
            self.assertNotIn(bad, blob)

    def test_summary_fields(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MONGODB_PORT"] = "27018"
        os.environ["MONGODB_DATABASE"] = "quant_prod"
        m = env.mongo_summary()
        self.assertEqual(m["host"], "quant-mongo")
        self.assertEqual(m["port"], 27018)
        self.assertEqual(m["database"], "quant_prod")

    def test_mysql_summary_survives_garbage_port(self):
        os.environ["MYSQL_PORT"] = "not-a-port"
        self.assertEqual(env.mysql_summary()["port"], 3306)

    def test_fingerprint_stable_and_sensitive(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        f1 = env.target_fingerprint()
        self.assertEqual(f1, env.target_fingerprint())
        os.environ["MONGODB_HOST"] = "other-mongo"
        self.assertNotEqual(f1, env.target_fingerprint())

    def test_fingerprint_ignores_credentials(self):
        """换密码不应改变目标指纹 —— 指纹只标识「连到哪里」。"""
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MONGODB_PASSWORD"] = "pw1"
        f1 = env.target_fingerprint()
        os.environ["MONGODB_PASSWORD"] = "pw2"
        self.assertEqual(f1, env.target_fingerprint())


class ConsistencyTest(_EnvCase):
    """§8.2：API 与 scheduler 目标必须一致。"""

    def test_no_records_is_not_a_failure(self):
        ok, detail = env.consistency_ok()
        self.assertTrue(ok, "仅一个角色时不应误报失败（单容器部署）")
        self.assertIn("仅有一个角色", detail)

    def test_same_target_consistent(self):
        env.record_target("api")
        env.record_target("scheduler")
        result = env.consistency_check()
        self.assertTrue(result["consistent"])
        self.assertTrue(env.consistency_ok()[0])

    def test_different_target_inconsistent(self):
        env.record_target("api")
        os.environ["MONGODB_HOST"] = "different-mongo"
        env.record_target("scheduler")
        result = env.consistency_check()
        self.assertFalse(result["consistent"])
        ok, detail = env.consistency_ok()
        self.assertFalse(ok)
        self.assertIn("不同", detail)

    def test_record_persists_both_roles(self):
        env.record_target("api")
        env.record_target("scheduler")
        data = env.read_recorded_targets()
        self.assertIn("api", data)
        self.assertIn("scheduler", data)

    def test_record_contains_no_credentials(self):
        os.environ["MONGODB_PASSWORD"] = "topsecret"
        env.record_target("api")
        blob = json.dumps(env.read_recorded_targets(), ensure_ascii=False)
        self.assertNotIn("topsecret", blob)

    def test_corrupt_record_file_does_not_crash(self):
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        self.assertEqual(env.read_recorded_targets(), {})
        self.assertTrue(env.consistency_ok()[0])


class StaleRecordTest(_EnvCase):
    """回归：陈旧的目标记录不得造成一致性误报。

    实测踩到过：scheduler 首次启动未传 MYSQL_*，留下的记录说
    `mysql.host=null`；之后用正确配置重启，共享文件里仍是旧指纹，
    于是 readiness 一直报「API 与 scheduler 目标不一致」——
    那是历史垃圾，不是真实故障。
    """

    def _write_record(self, role: str, fingerprint: str, age_seconds: int,
                      summary: dict | None = None):
        import json as _json
        from datetime import datetime as _dt, timedelta as _td
        ts = (_dt.now(env.SHANGHAI) - _td(seconds=age_seconds)).isoformat()
        data = {}
        try:
            with open(self._tmp.name, encoding="utf-8") as f:
                data = _json.load(f)
        except (OSError, ValueError):
            data = {}
        data[role] = {"role": role, "fingerprint": fingerprint,
                      "summary": summary or {}, "recorded_at": ts}
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            _json.dump(data, f)

    def test_fresh_records_are_used(self):
        self._write_record("api", "aaa", age_seconds=10)
        self._write_record("scheduler", "aaa", age_seconds=10)
        self.assertTrue(env.consistency_check()["consistent"])

    def test_stale_record_is_ignored(self):
        """过期记录应被丢弃，而不是拿去比对。"""
        os.environ["TARGET_RECORD_MAX_AGE_SECONDS"] = "900"
        self._write_record("api", "aaa", age_seconds=10)
        self._write_record("scheduler", "bbb", age_seconds=7200)   # 2 小时前
        fresh = env.read_recorded_targets()
        self.assertIn("api", fresh)
        self.assertNotIn("scheduler", fresh, "过期记录必须被丢弃")
        result = env.consistency_check()
        self.assertIsNone(result["consistent"],
                          "只剩一方新鲜记录时不应判定为不一致")
        self.assertTrue(env.consistency_ok()[0])

    def test_both_stale_returns_unknown(self):
        self._write_record("api", "aaa", age_seconds=7200)
        self._write_record("scheduler", "bbb", age_seconds=7200)
        self.assertEqual(env.read_recorded_targets(), {})
        self.assertTrue(env.consistency_ok()[0])

    def test_fresh_mismatch_still_detected(self):
        """新鲜且确实不同 → 必须仍然报不一致（不能因加了时效就漏报）。"""
        self._write_record("api", "aaa", age_seconds=5)
        self._write_record("scheduler", "bbb", age_seconds=5)
        result = env.consistency_check()
        self.assertFalse(result["consistent"])
        self.assertFalse(env.consistency_ok()[0])

    def test_record_without_timestamp_discarded(self):
        import json as _json
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            _json.dump({"api": {"role": "api", "fingerprint": "aaa"}}, f)
        self.assertEqual(env.read_recorded_targets(), {})

    def test_record_target_refreshes_timestamp(self):
        """重录应刷新时间戳，使记录保持新鲜。"""
        env.record_target("api")
        first = env.read_recorded_targets()["api"]["recorded_at"]
        time.sleep(0.01)
        env.refresh_target_record("api")
        second = env.read_recorded_targets()["api"]["recorded_at"]
        self.assertGreaterEqual(second, first)

    def test_max_age_configurable(self):
        os.environ["TARGET_RECORD_MAX_AGE_SECONDS"] = "5"
        self._write_record("api", "aaa", age_seconds=60)
        self.assertEqual(env.read_recorded_targets(), {})
        os.environ["TARGET_RECORD_MAX_AGE_SECONDS"] = "99999"
        self.assertIn("api", env.read_recorded_targets())


class SnapshotCompareTest(unittest.TestCase):
    """§8.3：快照比对。"""

    @staticmethod
    def _snap(fp="aaa", mongo=None, mysql=None):
        return {
            "taken_at": "2026-09-16T10:00:00+08:00",
            "target_fingerprint": fp,
            "mongodb": {"collections": mongo or {}},
            "mysql": {"tables": mysql or {}},
        }

    def test_no_change_no_alarm(self):
        snap = self._snap(mongo={"user_config": {"count": 10}})
        result = env.compare_snapshots(snap, snap)
        self.assertEqual(result["alarms"], [])

    def test_collection_zeroing_alarms(self):
        before = self._snap(mongo={"user_config": {"count": 10}})
        after = self._snap(mongo={"user_config": {"count": 0}})
        result = env.compare_snapshots(before, after)
        self.assertTrue(any("归零" in a for a in result["alarms"]))

    def test_table_zeroing_alarms(self):
        before = self._snap(mysql={"holdings": {"count": 5}})
        after = self._snap(mysql={"holdings": {"count": 0}})
        result = env.compare_snapshots(before, after)
        self.assertTrue(any("归零" in a for a in result["alarms"]))

    def test_growth_is_not_an_alarm(self):
        """数据增长是正常的，不能报警。"""
        before = self._snap(mongo={"news": {"count": 100}})
        after = self._snap(mongo={"news": {"count": 250}})
        self.assertEqual(env.compare_snapshots(before, after)["alarms"], [])

    def test_partial_decline_is_not_an_alarm(self):
        before = self._snap(mongo={"news": {"count": 100}})
        after = self._snap(mongo={"news": {"count": 80}})
        self.assertEqual(env.compare_snapshots(before, after)["alarms"], [])

    def test_target_change_alarms(self):
        before = self._snap(fp="aaa")
        after = self._snap(fp="bbb")
        result = env.compare_snapshots(before, after)
        self.assertTrue(any("目标指纹" in a for a in result["alarms"]))

    def test_deltas_reported(self):
        before = self._snap(mongo={"news": {"count": 100}})
        after = self._snap(mongo={"news": {"count": 250}})
        result = env.compare_snapshots(before, after)
        self.assertIn("mongo.news", result["deltas"])
        self.assertEqual(result["deltas"]["mongo.news"],
                         {"before": 100, "after": 250})

    def test_notes_state_deltas_are_not_verdicts(self):
        """§8.3：数量差异不能直接判定成功或失败。"""
        result = env.compare_snapshots(self._snap(), self._snap())
        self.assertTrue(any("不能直接判定" in n for n in result["notes"]))

    def test_zero_to_zero_not_an_alarm(self):
        before = self._snap(mongo={"news": {"count": 0}})
        after = self._snap(mongo={"news": {"count": 0}})
        self.assertEqual(env.compare_snapshots(before, after)["alarms"], [])


class HealthIntegrationTest(_EnvCase):
    """环境守卫必须真的影响 readiness。"""

    def setUp(self):
        super().setUp()
        os.environ["SCHEDULER_ENABLED"] = "false"
        # 隔离目标记录文件：否则前一个用例残留的「不同目标」记录
        # 会让一致性探针失败，产生跨用例污染。
        try:
            os.unlink(self._tmp.name)
        except OSError:
            pass

    def tearDown(self):
        os.environ.pop("SCHEDULER_ENABLED", None)
        super().tearDown()

    def test_production_with_test_host_fails_readiness(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "qt-test-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as client:
            r = client.get("/health/ready")
        d = r.json()
        self.assertEqual(r.status_code, 503)
        self.assertIn("environment", d["critical_failed"])

    def test_development_with_test_host_ok(self):
        os.environ["APP_ENV"] = "development"
        os.environ["MONGODB_HOST"] = "qt-test-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as client:
            d = client.get("/health/ready").json()
        self.assertNotIn("environment", d["critical_failed"])

    def test_status_api_exposes_environment_summary(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as client:
            d = client.get("/api/scheduler/status").json()
        self.assertIn("environment", d)
        self.assertIn("target_consistency", d)
        self.assertEqual(d["environment"]["targets"]["mongo"]["host"], "quant-mongo")

    def test_status_api_no_credentials(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        os.environ["MONGODB_PASSWORD"] = "leakme"
        os.environ["MYSQL_PASSWORD"] = "leakme"
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as client:
            blob = client.get("/api/scheduler/status").text
        self.assertNotIn("leakme", blob)
        self.assertNotIn("mongodb://", blob)


class ConsistencyMissingRoleTest(_EnvCase):
    """生产模式下缺少任一角色记录必须判失败（真实生产事故回归）。

    事故经过：API 只在启动时 record_target("api") 写一次，记录时效 900s；
    scheduler 每 30s 刷新自己那份。部署约 15 分钟后 api 记录过期，
    比对退化成「只有 scheduler」，而老实现返回 consistent=None、
    consistency_ok() 又把非 False 当通过 —— readiness 依旧全绿，
    双容器一致性检查**永久静默失效**。
    """

    def _write(self, roles):
        import json
        from datetime import datetime
        from backend.environment import SHANGHAI, target_fingerprint, target_summary
        data = {}
        for role, fp in roles.items():
            data[role] = {
                "role": role,
                "fingerprint": fp,
                "summary": target_summary(),
                "recorded_at": datetime.now(SHANGHAI).isoformat(),
            }
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_production_missing_api_role_fails(self):
        """只剩 scheduler 记录 → 生产必须失败（这就是线上发生的情形）。"""
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({"scheduler": "fp-sched"})
        result = env.consistency_check()
        self.assertIs(result["consistent"], False,
                      "生产缺 api 记录必须是 False，不能是 None")
        self.assertIn("api", result["detail"])
        ok, detail = env.consistency_ok()
        self.assertFalse(ok, "consistency_ok 不得把「无法比对」当通过")
        self.assertIn("api", detail)

    def test_production_missing_scheduler_role_fails(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({"api": "fp-api"})
        ok, _ = env.consistency_ok()
        self.assertFalse(ok)

    def test_production_no_records_at_all_fails(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({})
        ok, _ = env.consistency_ok()
        self.assertFalse(ok, "生产下完全没有记录必须失败")

    def test_development_missing_role_does_not_fail(self):
        """非生产（单容器开发）不应因此失败 —— 避免本地误报。"""
        os.environ["APP_ENV"] = "development"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({"scheduler": "fp-sched"})
        result = env.consistency_check()
        self.assertIsNone(result["consistent"])
        ok, _ = env.consistency_ok()
        self.assertTrue(ok)

    def test_both_roles_same_fingerprint_passes(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({"api": "same-fp", "scheduler": "same-fp"})
        ok, detail = env.consistency_ok()
        self.assertTrue(ok, detail)

    def test_both_roles_different_fingerprint_fails(self):
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        self._write({"api": "fp-a", "scheduler": "fp-b"})
        ok, detail = env.consistency_ok()
        self.assertFalse(ok)
        self.assertIn("不同", detail)

    def test_stale_record_is_ignored(self):
        """过期记录等同不存在：生产下必须失败，而非回退成「暂无法比对」。"""
        import json
        from datetime import datetime, timedelta
        from backend.environment import SHANGHAI, target_summary
        os.environ["APP_ENV"] = "production"
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MYSQL_HOST"] = "mysql"
        old = (datetime.now(SHANGHAI) - timedelta(hours=2)).isoformat()
        data = {
            "api": {"role": "api", "fingerprint": "fp",
                    "summary": target_summary(), "recorded_at": old},
            "scheduler": {"role": "scheduler", "fingerprint": "fp",
                          "summary": target_summary(),
                          "recorded_at": datetime.now(SHANGHAI).isoformat()},
        }
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            json.dump(data, f)
        ok, detail = env.consistency_ok()
        self.assertFalse(ok, "api 记录已过期 2 小时，应视同缺失并判失败")


if __name__ == "__main__":
    unittest.main()
