"""P0-3 / P0-1 回归：健康探针分级 + MongoDB 主机解析。

规格书 §5 P0-3、§5 P0-1、§11.4：
- `/health/live` 不碰外部依赖；
- `/health/ready` 关键依赖故障 → 失败，非关键故障 → degraded；
- 响应不得含连接串、用户名、密码、Token；
- MongoDB 写出正确主机名才能连接，不能再因写死容器名静默降级。
"""
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend import db as qdb
from backend import health


class LiveProbeTest(unittest.TestCase):
    """存活探针必须与外部依赖彻底解耦。"""

    def setUp(self):
        os.environ["SCHEDULER_ENABLED"] = "false"
        from fastapi.testclient import TestClient
        from backend.main import app
        self.client = TestClient(app)

    def test_live_ok_even_when_all_deps_down(self):
        """所有依赖都挂掉时，live 仍必须是 200 —— 它只证明进程活着。"""
        broken = mock.Mock(side_effect=RuntimeError("依赖全挂"))
        with mock.patch("backend.health.check_mysql", broken), \
             mock.patch("backend.health.check_mongodb", broken), \
             mock.patch("backend.health.check_akshare", broken):
            r = self.client.get("/health/live")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")


class ReadyProbeTest(unittest.TestCase):
    """就绪探针的分级语义。"""

    @staticmethod
    def _probe(ok):
        return lambda: (True, "stub ok") if ok else (False, "stub down")

    def _ready(self, critical_ok=True, non_critical_ok=True):
        os.environ["SCHEDULER_ENABLED"] = "false"
        from fastapi.testclient import TestClient
        from backend.main import app
        client = TestClient(app)
        patcher = mock.patch.multiple(
            "backend.health",
            check_config=self._probe(critical_ok),
            check_sqlite=self._probe(critical_ok),
            check_mysql=self._probe(critical_ok),
            check_mongodb=self._probe(non_critical_ok),
            check_akshare=self._probe(non_critical_ok),
            # 第二阶段新增的关键探针：本机环境（无生产配置）会失败，
            # 这里一并打桩，聚焦验证 readiness 的分级语义本身。
            check_admin_auth=self._probe(True),
            check_environment=self._probe(critical_ok),
            check_target_consistency=self._probe(True),
        )
        patcher.start()
        try:
            return client.get("/health/ready")
        finally:
            patcher.stop()

    def test_all_ok(self):
        r = self._ready()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_non_critical_failure_is_degraded_not_failed(self):
        """MongoDB 挂掉是 degraded —— 查询类接口还能服务，但不该显示全绿。"""
        r = self._ready(critical_ok=True, non_critical_ok=False)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "degraded")
        self.assertIn("mongodb", r.json()["non_critical_failed"])

    def test_critical_failure_fails_readiness(self):
        r = self._ready(critical_ok=False)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["status"], "unavailable")
        self.assertIn("mysql", r.json()["critical_failed"])

    def test_reports_per_dependency_status_and_latency(self):
        r = self._ready()
        deps = r.json()["dependencies"]
        for name in ("config", "sqlite", "mysql", "mongodb", "akshare"):
            self.assertIn(name, deps)
            self.assertIn("ok", deps[name])
            self.assertIn("elapsed_ms", deps[name])
            self.assertIn("critical", deps[name])
        self.assertTrue(deps["mysql"]["critical"])
        self.assertFalse(deps["mongodb"]["critical"])

    def test_mongodb_can_be_required_in_production(self):
        os.environ["MONGODB_REQUIRED"] = "true"
        try:
            r = self._ready(critical_ok=True, non_critical_ok=False)
            self.assertEqual(r.status_code, 503)
            self.assertTrue(r.json()["dependencies"]["mongodb"]["critical"])
        finally:
            os.environ.pop("MONGODB_REQUIRED", None)


class AkshareBreakerDetailTest(unittest.TestCase):
    """代理进程活着、但上游接口已熔断时必须看得出来。

    2026-10-19 体检：`http://akshare-api:8079/health` 返回
    `{"status": "degraded", "open_breakers": ["fund_etf_spot_em"]}`，
    而我们的 `/health/ready` 仍显示 akshare 一切正常 ——
    于是「成交额整列归零 → 全市场选股零候选」只能靠人翻日志发现。
    """

    @staticmethod
    def _resp(status_code=200, body=None, broken_json=False):
        r = mock.Mock()
        r.status_code = status_code
        if broken_json:
            r.json.side_effect = ValueError("not json")
        else:
            r.json.return_value = body if body is not None else {}
        return r

    def _call(self, resp):
        with mock.patch("requests.get", return_value=resp):
            return health.check_akshare()

    def test_healthy_proxy_reports_plain_ok(self):
        ok, detail = self._call(self._resp(body={"status": "ok",
                                                 "open_breakers": []}))
        self.assertTrue(ok)
        self.assertEqual(detail, "AkShare 可用")

    def test_open_breaker_is_named_in_detail(self):
        ok, detail = self._call(self._resp(
            body={"status": "degraded", "open_breakers": ["fund_etf_spot_em"]}))
        self.assertTrue(ok, "代理可达，不该把依赖判为不可用（会误触发其它告警）")
        self.assertIn("熔断", detail)
        self.assertIn("fund_etf_spot_em", detail)

    def test_degraded_without_breaker_list_still_reported(self):
        ok, detail = self._call(self._resp(body={"status": "degraded"}))
        self.assertTrue(ok)
        self.assertIn("熔断", detail)

    def test_non_json_body_does_not_break_the_probe(self):
        ok, detail = self._call(self._resp(broken_json=True))
        self.assertTrue(ok)
        self.assertEqual(detail, "AkShare 可用")

    def test_non_dict_json_body_does_not_fail_the_check(self):
        """JSON 是合法数组/字符串时也不能把可达的代理判成不可用。

        生产回归（2026-10-19）：初版实现直接迭代 body.get("open_breakers")，
        代理换一种响应形状就会抛 TypeError，被外层 except 吞成
        「AkShare 检查失败」—— 明明可达却报依赖故障。
        """
        for body in (["oops"], "ok", 3):
            with self.subTest(body=body):
                ok, detail = self._call(self._resp(body=body))
                self.assertTrue(ok, f"body={body!r} 时不应判为不可用")
                self.assertIn("AkShare", detail)

    def test_breakers_field_of_wrong_type_is_ignored(self):
        """`open_breakers` 不是列表（协议漂移/半截响应）时不能炸。"""
        ok, detail = self._call(self._resp(
            body={"status": "ok", "open_breakers": "fund_etf_spot_em"}))
        self.assertTrue(ok)
        self.assertEqual(detail, "AkShare 可用")

    def test_http_error_is_still_a_failure(self):
        ok, _ = self._call(self._resp(status_code=503))
        self.assertFalse(ok)


class HealthScrubTest(unittest.TestCase):
    """错误信息脱敏：连接串、密码、Token 不得出现在响应里。"""

    def test_scrub_removes_password_kv(self):
        out = health._scrub("connect failed password=hunter2 host=db")
        self.assertNotIn("hunter2", out)

    def test_scrub_removes_uri_credentials(self):
        out = health._scrub("mongodb://root:example@mongo:27017 timeout")
        self.assertNotIn("example", out)
        self.assertNotIn("root:", out)

    def test_scrub_removes_bearer_token(self):
        out = health._scrub("401 from Bearer sk-abcdef1234567890")
        self.assertNotIn("sk-abcdef1234567890", out)

    def test_scrub_truncates_long_text(self):
        self.assertLessEqual(len(health._scrub("x" * 5000)), 300)

    def test_probe_exception_is_scrubbed(self):
        """探测函数抛出的异常里夹带密码 → 也不能漏出去。"""
        def boom():
            raise RuntimeError("auth failed password=SuperSecret123")
        ok, detail, ms = health._timed(boom)
        self.assertFalse(ok)
        self.assertNotIn("SuperSecret123", detail)
        self.assertIsInstance(ms, float)

    def test_ready_body_has_no_connection_strings(self):
        os.environ["SCHEDULER_ENABLED"] = "false"
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as client:
            body = json.dumps(client.get("/health/ready").json())
        for bad in ("mongodb://", "mysql://", "password=", "root:", "Bearer "):
            self.assertNotIn(bad, body)


class MongoTargetTest(unittest.TestCase):
    """P0-1：Mongo 目标解析与回退。"""

    def setUp(self):
        qdb.reset_client()
        self._saved = {k: os.environ.get(k)
                       for k in ("MONGODB_HOST", "MONGODB_PORT",
                                 "MONGODB_HOST_STRICT")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        qdb.reset_client()

    def test_target_reads_env(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MONGODB_PORT"] = "27018"
        self.assertEqual(qdb.mongo_target(), ("quant-mongo", 27018))

    def test_target_defaults_to_stable_service_name(self):
        """没配时默认稳定服务名，而不是历史临时容器名。"""
        os.environ.pop("MONGODB_HOST", None)
        host, port = qdb.mongo_target()
        self.assertEqual(host, "quant-mongo")
        self.assertEqual(port, 27017)

    def test_target_survives_garbage_port(self):
        os.environ["MONGODB_PORT"] = "not-a-port"
        self.assertEqual(qdb.mongo_target()[1], 27017)

    def test_candidates_put_configured_host_first(self):
        os.environ["MONGODB_HOST"] = "custom-mongo"
        os.environ.pop("MONGODB_HOST_STRICT", None)
        cands = qdb._candidate_hosts()
        self.assertEqual(cands[0], "custom-mongo")
        self.assertIn("quant-mongo", cands)

    def test_strict_mode_disables_fallback(self):
        """显式 strict 时只认配置主机，不做回退。"""
        os.environ["MONGODB_HOST"] = "custom-mongo"
        os.environ["MONGODB_HOST_STRICT"] = "true"
        self.assertEqual(qdb._candidate_hosts(), ["custom-mongo"])

    def test_status_reports_host_without_credentials(self):
        os.environ["MONGODB_HOST"] = "quant-mongo"
        st = qdb.mongo_status()
        self.assertEqual(st["host"], "quant-mongo")
        self.assertIn("available", st)
        blob = json.dumps(st)
        self.assertNotIn("password", blob.lower())
        self.assertNotIn("root", blob)

    def test_all_hosts_unresolvable_returns_none_not_raise(self):
        """P0-1 场景：所有候选主机都解析不了 → 返回 None 并记录错误。"""
        os.environ["MONGODB_HOST"] = "no-such-host-xyz"
        os.environ.pop("MONGODB_HOST_STRICT", None)
        with mock.patch.object(qdb, "_host_resolvable", return_value=False):
            self.assertIsNone(qdb.get_mongo_client())
        st = qdb.mongo_status()
        self.assertFalse(st["available"])
        self.assertIsNotNone(st["last_error"])

    def test_resolution_failure_message_names_the_host(self):
        """错误信息要点出主机名，否则又回到「静默降级」查不出原因。"""
        os.environ["MONGODB_HOST"] = "no-such-host-xyz"
        os.environ.pop("MONGODB_HOST_STRICT", None)
        with mock.patch.object(qdb, "_host_resolvable", return_value=False):
            qdb.get_mongo_client()
        self.assertIn("no-such-host-xyz", qdb.mongo_status()["last_error"] or "")

    def test_falls_back_when_configured_host_unresolvable(self):
        """配置主机解析失败 → 回退到可解析的候选主机。"""
        os.environ["MONGODB_HOST"] = "dead-container-name"
        os.environ.pop("MONGODB_HOST_STRICT", None)
        fake_client = mock.MagicMock()
        with mock.patch.object(qdb, "_host_resolvable",
                               side_effect=lambda h: h != "dead-container-name"), \
             mock.patch("pymongo.MongoClient", return_value=fake_client):
            client = qdb.get_mongo_client()
        self.assertIsNotNone(client)


class TimezoneGuardTest(unittest.TestCase):
    """时区守卫：容器缺 TZ 就退回 UTC，日期键全部错位而表面正常。

    实测：镜像里 `/etc/localtime` → `Etc/UTC`，全靠 compose 的 `TZ=Asia/Shanghai`
    把本地时间拨到 CST。用 `docker run` 起、或新服务忘抄 TZ，`datetime.now()`
    就是 UTC，任务实例键（`YYYYMMDD`）与「今天」整体偏移 8 小时且不报错。
    """
    SH = timezone(timedelta(hours=8))

    def test_shanghai_offset_passes(self):
        self.assertEqual(
            health._timezone_problem(datetime(2026, 10, 21, 9, 0, tzinfo=self.SH)), "")

    def test_utc_is_reported(self):
        msg = health._timezone_problem(datetime(2026, 10, 21, 1, 0, tzinfo=timezone.utc))
        self.assertIn("+0 分钟", msg)
        self.assertIn("Asia/Shanghai", msg)

    def test_naive_datetime_is_reported(self):
        self.assertIn("naive", health._timezone_problem(datetime(2026, 10, 21, 9, 0)))

    def test_negative_offset_is_reported(self):
        msg = health._timezone_problem(
            datetime(2026, 10, 21, 9, 0, tzinfo=timezone(timedelta(hours=-5))))
        self.assertIn("-300 分钟", msg)

    def test_environment_probe_fails_on_wrong_timezone(self):
        with mock.patch("backend.environment.environment_ok",
                        return_value=(True, "环境 production")), \
                mock.patch.object(health, "_timezone_problem", return_value="时区不对"):
            ok, detail = health.check_environment()
        self.assertFalse(ok)
        self.assertIn("时区不对", detail)
        self.assertIn("production", detail)

    def test_environment_probe_passes_on_right_timezone(self):
        with mock.patch("backend.environment.environment_ok",
                        return_value=(True, "环境 production")), \
                mock.patch.object(health, "_timezone_problem", return_value=""):
            ok, detail = health.check_environment()
        self.assertTrue(ok)
        self.assertEqual(detail, "环境 production")

    @unittest.skipUnless(hasattr(time, "tzset"), "本地无 time.tzset（非 Unix）")
    def test_default_path_reads_system_timezone(self):
        """不传参数时按系统本地时区判定 —— 不能对 naive 值直接取 utcoffset。

        第一版就是这么错的：`datetime.now().utcoffset()` 恒为 None，于是在所有
        正常环境里报「naive datetime」，把 /health/ready 直接判成 unavailable。
        """
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertIn("+0 分钟", health._timezone_problem())
            os.environ["TZ"] = "Asia/Shanghai"
            time.tzset()
            self.assertEqual(health._timezone_problem(), "")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


if __name__ == "__main__":
    unittest.main()
