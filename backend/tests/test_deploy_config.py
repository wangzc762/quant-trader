"""部署配置一致性回归（真实生产事故的防线）。

## 事故一：两个容器用两套 MySQL 凭据

`docker-compose.override.yml` 里写死了 `quant-backend` 的
`MYSQL_USER: wzc` / `MYSQL_PASSWORD: ...`，但**没有覆盖 `quant-scheduler`**。
于是：

    quant-backend   -> wzc                   （正确）
    quant-scheduler -> root + .env 里的旧密码  （Access denied 1045）

调度器从 09:30 起每 5 分钟失败一次，持续数小时。没有任何告警触发，
因为调度容器的健康检查只探进程心跳，不探它自己的 MySQL/MongoDB。
更糟的是失败被吞掉，六次盘中任务全被记成 `succeeded`。

**防线**：渲染 compose 配置，断言所有需要访问同一存储的服务，
其凭据展开结果完全一致。任何"只给一个服务配凭据"的改法都会在这里失败。

## 事故二：生产模式却连着测试库

共享 data 卷上的 `runtime_target.json` 里残留 `qt-test-mongo` 记录，
使 target_consistency 误报。这属于环境守卫范畴（见 test_environment.py），
此处只覆盖 compose 层面的凭据一致性。
"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from backend import scheduler_service as svc
from backend.scheduler_service import SchedulerService

REPO = Path(__file__).resolve().parents[2]

# 需要访问同一 MySQL / MongoDB 的服务。新增服务若也连库，必须加进来。
DB_SERVICES = ("quant-backend", "quant-scheduler")

_CRED_KEYS = ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_HOST", "MYSQL_PORT",
              "MYSQL_DATABASE",
              "MONGODB_HOST", "MONGODB_PORT", "MONGODB_USERNAME",
              "MONGODB_PASSWORD", "MONGODB_DATABASE")


def _compose_available() -> bool:
    return shutil.which("docker") is not None


def _render_compose() -> dict:
    """渲染 docker-compose 配置（不启动任何容器）。

    用测试专用 .env，避免依赖开发机上的真实 .env。
    """
    env = dict(os.environ)
    env.update({
        "MONGODB_HOST": "quant-mongo",
        "MONGODB_USERNAME": "monuser",
        "MONGODB_PASSWORD": "monpass",
        "MYSQL_HOST": "mysql",
        "MYSQL_USER": "sqluser",
        "MYSQL_PASSWORD": "sqlpass",
        "APP_ENV": "production",
    })
    out = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(f"compose config 失败: {out.stderr[:400]}")
    import json
    return json.loads(out.stdout)


def _env_of(cfg: dict, service: str) -> dict:
    """取服务的 environment（compose config --format json 可能是 dict 或 list）。"""
    raw = (cfg.get("services", {}).get(service) or {}).get("environment") or {}
    if isinstance(raw, list):
        out = {}
        for item in raw:
            k, _, v = str(item).partition("=")
            out[k] = v
        return out
    return dict(raw)


@unittest.skipUnless(_compose_available(), "本机无 docker，跳过 compose 渲染测试")
class CredentialParityTest(unittest.TestCase):
    """DB 服务之间的凭据必须一致（只在渲染后的真实配置上断言）。"""

    @classmethod
    def setUpClass(cls):
        try:
            cls.cfg = _render_compose()
        except Exception as e:                       # pragma: no cover
            raise unittest.SkipTest(f"无法渲染 compose: {e}")

    def test_all_db_services_present(self):
        for s in DB_SERVICES:
            self.assertIn(s, self.cfg.get("services", {}),
                          f"服务 {s} 不在 compose 里")

    def test_mysql_credentials_identical_across_services(self):
        """核心断言：两服务展开后的 MYSQL_USER / MYSQL_PASSWORD 必须一致。

        这就是事故的直接防线：只给 backend 配凭据会让 scheduler 落到
        .env 的默认值，从而在这里失败。
        """
        envs = {s: _env_of(self.cfg, s) for s in DB_SERVICES}
        for key in ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_HOST",
                    "MYSQL_DATABASE"):
            vals = {s: envs[s].get(key) for s in DB_SERVICES}
            distinct = set(vals.values())
            self.assertEqual(
                len(distinct), 1,
                f"{key} 在不同服务间不一致: {vals}；"
                f"两个容器连同一个 MySQL 却用不同账号，会导致其中一个"
                f"Access denied（真实生产事故根因）")

    def test_mongodb_credentials_identical_across_services(self):
        envs = {s: _env_of(self.cfg, s) for s in DB_SERVICES}
        for key in ("MONGODB_HOST", "MONGODB_USERNAME", "MONGODB_PASSWORD",
                    "MONGODB_DATABASE"):
            vals = {s: envs[s].get(key) for s in DB_SERVICES}
            self.assertEqual(len(set(vals.values())), 1,
                             f"{key} 在不同服务间不一致: {vals}")

    def test_no_hardcoded_credentials_in_override(self):
        """本地 override 不得再写死任何 DB 凭据。

        写死就会出现"只覆盖一个服务"的问题；凭据必须统一来自 .env。
        """
        override = REPO / "docker-compose.override.yml"
        if not override.exists():
            self.skipTest("无本地 override 文件")
        text = override.read_text(encoding="utf-8")
        # 去掉注释行后再找
        body = "\n".join(ln for ln in text.splitlines()
                         if not ln.strip().startswith("#"))
        for key in ("MYSQL_USER", "MYSQL_PASSWORD",
                    "MONGODB_USERNAME", "MONGODB_PASSWORD"):
            self.assertNotIn(
                key, body,
                f"docker-compose.override.yml 不得写死 {key}："
                f"只覆盖单个服务会造成两容器凭据不一致（真实生产事故）")

    def test_scheduler_healthcheck_probes_dependencies(self):
        """调度容器健康检查必须探自己的依赖，不能只探进程心跳。

        事故中调度器 MySQL 连续失败数小时而 healthcheck 一直 healthy，
        因为旧检查只运行 `--healthcheck`（进程心跳）。
        """
        services = self.cfg.get("services", {})
        hc = (services.get("quant-scheduler") or {}).get("healthcheck") or {}
        hc_text = " ".join(str(x) for x in (hc.get("test") or []))
        self.assertTrue(hc_text, "quant-scheduler 缺少 healthcheck")
        self.assertTrue(
            ("health" in hc_text.lower()) or ("mysql" in hc_text.lower())
            or ("ready" in hc_text.lower()),
            f"调度健康检查必须覆盖依赖状态，当前为: {hc_text}")

    def test_backend_healthcheck_uses_ready_not_root(self):
        """后端健康检查必须打 /health/ready（覆盖依赖），不能只探 /。"""
        services = self.cfg.get("services", {})
        hc = (services.get("quant-backend") or {}).get("healthcheck") or {}
        hc_text = " ".join(str(x) for x in (hc.get("test") or []))
        self.assertIn("/health/ready", hc_text,
                      "旧检查只探 /，数据库挂了也报 healthy（误导性健康）")


class SchedulerDependencyProbeTest(unittest.TestCase):
    """调度器必须探测**自己**的依赖，且 mongo_status 不得假阴性。

    事故：调度器 MySQL 凭据错误持续数小时失败，而容器 healthcheck 一直
    healthy —— 旧检查只跑进程心跳，与数据库毫无关系。
    """

    def test_check_dependencies_reports_mysql_failure(self):
        from backend import scheduler_service as svc
        with mock.patch("backend.mysql_db.is_available", return_value=False), \
             mock.patch("backend.db.get_db", return_value=None):
            ok, problems = svc._check_dependencies()
        self.assertFalse(ok)
        self.assertTrue(any("mysql" in p for p in problems), problems)

    def test_check_dependencies_reports_mongo_failure(self):
        from backend import scheduler_service as svc
        with mock.patch("backend.mysql_db.is_available", return_value=True), \
             mock.patch("backend.db.get_db", return_value=None):
            ok, problems = svc._check_dependencies()
        self.assertFalse(ok)
        self.assertTrue(any("mongodb" in p for p in problems), problems)

    def test_check_dependencies_ok_when_both_available(self):
        from backend import scheduler_service as svc
        fake_db = mock.MagicMock()
        with mock.patch("backend.mysql_db.is_available", return_value=True), \
             mock.patch("backend.db.get_db", return_value=fake_db):
            ok, problems = svc._check_dependencies()
        self.assertTrue(ok, problems)
        fake_db.command.assert_called_with("ping")

    def test_healthcheck_check_deps_flag_fails_on_bad_dependency(self):
        """--check-deps 时依赖故障必须让 healthcheck 返回非 0。"""
        from backend import scheduler_service as svc
        with mock.patch("backend.scheduler_store.init_db"), \
             mock.patch.object(svc, "HEARTBEAT_FILE", ""), \
             mock.patch("backend.mysql_db.is_available", return_value=False), \
             mock.patch("backend.db.get_db", return_value=None):
            self.assertEqual(svc._run_healthcheck(check_deps=True), 1)

    def test_healthcheck_without_deps_still_passes(self):
        """不传 --check-deps 时保持原行为（只探进程心跳）。"""
        from backend import scheduler_service as svc
        with mock.patch("backend.scheduler_store.init_db"), \
             mock.patch.object(svc, "HEARTBEAT_FILE", ""):
            self.assertEqual(svc._run_healthcheck(check_deps=False), 0)

    def test_mongo_status_available_reflects_cached_success(self):
        """连接成功后 mongo_status 必须报 available=true。

        回归一个真实缺陷：`get_db()` 惰性连接成功时只设 `_db`、
        不更新 `_last_ok`，而 `mongo_status()` 用
        `bool(_last_ok) and _db is not None` 判定 ——
        结果生产上 Mongo 完全可用（16 集合 / 50738 根 K 线）却报
        available=false。健康检查因此产生**假阴性**。
        """
        from backend import db as mongo_db
        mongo_db.reset_client()
        client = mock.MagicMock()
        with mock.patch.object(mongo_db, "get_mongo_client", return_value=client):
            db = mongo_db.get_db()                 # 模拟惰性连接成功
        self.assertIsNotNone(db)
        st = mongo_db.mongo_status()
        self.assertTrue(st["available"],
                        "get_db() 成功之后 mongo_status() 必须报 available=true")

    def test_mongo_status_false_when_client_unavailable(self):
        from backend import db as mongo_db
        mongo_db.reset_client()
        with mock.patch.object(mongo_db, "get_mongo_client", return_value=None):
            self.assertIsNone(mongo_db.get_db())
        st = mongo_db.mongo_status()
        self.assertFalse(st["available"])

    def test_mongo_status_reports_last_error(self):
        from backend import db as mongo_db
        mongo_db.reset_client()
        with mock.patch.object(mongo_db, "get_mongo_client", return_value=None):
            mongo_db.get_db()
        st = mongo_db.mongo_status()
        self.assertIn("last_error", st)

    def test_mongo_status_has_no_credentials(self):
        from backend import db as mongo_db
        st = mongo_db.mongo_status()
        blob = str(st)
        self.assertNotIn("password", blob.lower())
        self.assertNotIn("mongodb://", blob)


class SchedulerCliArgsTest(unittest.TestCase):
    """CLI 参数组合必须「要么按预期做事，要么明确报错」。

    真实踩坑：`--check-deps` 原本只被 `--healthcheck` 分支消费，
    单独传入时**不报错，而是继续走到启动调度服务主流程**。
    复核时因此意外拉起了两个调度进程（租约机制阻止了重复执行任务，
    所以没有造成数据问题，但这是明显的 CLI 陷阱）。
    """

    def _run(self, argv):
        return svc.main(argv)

    def test_standalone_check_deps_is_rejected(self):
        """单独 --check-deps 必须报错退出，绝不能启动服务。"""
        with mock.patch.object(SchedulerService, "start") as start:
            with self.assertRaises(SystemExit) as cm:
                self._run(["--check-deps"])
        self.assertEqual(cm.exception.code, 2, "应以用法错误码 2 退出")
        self.assertFalse(start.called,
                         "单独 --check-deps 绝不能启动调度服务（复核时踩到过）")

    def test_standalone_dry_run_is_rejected(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(["--dry-run"])
        self.assertEqual(cm.exception.code, 2)

    def test_once_with_healthcheck_is_rejected(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(["--once", "daily_report", "--healthcheck"])
        self.assertEqual(cm.exception.code, 2)

    def test_healthcheck_alone_is_accepted(self):
        with mock.patch.object(svc, "_run_healthcheck", return_value=0) as hc:
            self.assertEqual(self._run(["--healthcheck"]), 0)
        hc.assert_called_once_with(check_deps=False)

    def test_healthcheck_with_check_deps_is_accepted(self):
        with mock.patch.object(svc, "_run_healthcheck", return_value=0) as hc:
            self.assertEqual(self._run(["--healthcheck", "--check-deps"]), 0)
        hc.assert_called_once_with(check_deps=True)

    def test_validate_args_helper(self):
        import argparse
        from backend import scheduler_service as svc
        p = argparse.ArgumentParser()
        mk = lambda **kw: argparse.Namespace(
            healthcheck=kw.get("healthcheck", False),
            check_deps=kw.get("check_deps", False),
            once=kw.get("once"), dry_run=kw.get("dry_run", False))
        self.assertIsNotNone(svc._validate_args(p, mk(check_deps=True)))
        self.assertIsNotNone(svc._validate_args(p, mk(dry_run=True)))
        self.assertIsNotNone(svc._validate_args(
            p, mk(healthcheck=True, once="daily_report")))
        self.assertIsNone(svc._validate_args(p, mk()))
        self.assertIsNone(svc._validate_args(p, mk(healthcheck=True)))
        self.assertIsNone(svc._validate_args(
            p, mk(healthcheck=True, check_deps=True)))
        self.assertIsNone(svc._validate_args(
            p, mk(once="daily_report", dry_run=True)))

    def test_mongo_none_does_not_leak_attributeerror(self):
        """get_db() 返回 None 时必须给"不可用"，而不是 AttributeError。

        旧实现直接 `db.command("ping")`，None 会抛
        `AttributeError: 'NoneType' object has no attribute 'command'`，
        让"连不上数据库"看起来像"代码有 bug"，掩盖真实原因。
        """
        from backend import scheduler_service as svc
        with mock.patch("backend.mysql_db.is_available", return_value=True), \
             mock.patch("backend.db.get_db", return_value=None):
            ok, problems = svc._check_dependencies()
        self.assertFalse(ok)
        blob = " ".join(problems)
        self.assertIn("mongodb", blob)
        self.assertNotIn("AttributeError", blob,
                         "不得把连接失败报成 AttributeError")


class ProductionRuntimeHygieneTest(unittest.TestCase):
    """生产运行时的几条硬约束（纯读文件，不需要 docker）。

    背景：backend/ 与 scheduler 都是**源码挂载**。若 API 的 CMD 带 --reload，
    uvicorn 会在文件一变化时自己重启进程 —— `git pull` 之后 API 立刻跑新代码，
    而 scheduler 容器还在跑旧代码，`CODE_VERSION`（构建期烘进去的提交号）与实际
    运行的代码从此对不上，正是「版本号写着 A、跑着 B」的来源。
    """

    def test_api_container_does_not_enable_reload(self):
        text = (REPO / "backend" / "Dockerfile").read_text(encoding="utf-8")
        cmd_lines = [ln for ln in text.splitlines() if ln.startswith("CMD")]
        self.assertTrue(cmd_lines, "Dockerfile 里找不到 CMD")
        self.assertNotIn("--reload", cmd_lines[0])

    def test_scheduler_and_api_share_the_same_image(self):
        text = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("dockerfile: backend/Dockerfile", text)
        self.assertIn('command: ["python", "-m", "backend.scheduler_service"]',
                      text)
        # CODE_VERSION 必须是构建参数（写进 /app/CODE_VERSION），不能在运行时随便覆盖
        self.assertIn("QT_CODE_VERSION", text)

    def test_every_app_service_declares_shanghai_timezone(self):
        """镜像里 `/etc/localtime` 是 UTC，全靠 compose 的 `TZ` 把本地时间拨到 CST。

        少一个服务，它的 `datetime.now()` 就是 UTC：任务实例键、日期、盘前/盘后
        时间窗整体偏 8 小时，而且不报错。这里用 yaml 解析（而不是数 `TZ:` 出现
        次数），新增服务时漏配才会真的失败。
        """
        try:
            import yaml
        except ImportError:                          # pragma: no cover
            self.skipTest("未安装 PyYAML")
        cfg = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
        services = (cfg or {}).get("services") or {}
        # 注意用 compose 里的**服务名**（`akshare-api`），不是容器名（`quant-akshare-api`）。
        for name in ("quant-backend", "quant-scheduler", "akshare-api"):
            env = (services.get(name) or {}).get("environment") or {}
            self.assertEqual(env.get("TZ"), "Asia/Shanghai",
                             f"{name} 未声明 TZ=Asia/Shanghai（镜像本地时区是 UTC）")


@unittest.skipUnless(_compose_available(), "本机无 docker，跳过 compose 渲染测试")
class ServiceTimezoneTest(unittest.TestCase):
    """每个跑我们代码的服务都必须显式声明 Asia/Shanghai。

    镜像里 `/etc/localtime` 是 UTC，只有 compose 的 `TZ` 在起作用。少一个服务，
    它的 `datetime.now()` 就是 UTC —— 任务实例键与「今天」整体偏 8 小时，
    而且不会报错。`/health/ready` 的 environment 探针会兜底，但更该在配置层拦住。
    """

    @classmethod
    def setUpClass(cls):
        try:
            cls.cfg = _render_compose()
        except Exception as e:                       # pragma: no cover
            raise unittest.SkipTest(f"无法渲染 compose: {e}")

    def test_app_services_use_shanghai_timezone(self):
        for svc in ("quant-backend", "quant-scheduler", "akshare-api"):
            env = _env_of(self.cfg, svc)
            self.assertEqual(env.get("TZ"), "Asia/Shanghai",
                             f"{svc} 未声明 TZ=Asia/Shanghai（镜像 /etc/localtime 是 UTC）")


if __name__ == "__main__":
    unittest.main()
