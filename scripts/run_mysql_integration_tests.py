#!/usr/bin/env python3
"""MySQL 隔离集成测试执行器（规格书 §6.1 / §6.3）。

把 17 个默认跳过的集成测试在**明确的测试库**上真正跑起来，并保证：

- 未配置 `QT_MYSQL_TEST_*` 时：报错退出（不会误跑生产）；
- 配置了但库名不合规时：拒绝运行（与测试模块内的一致性校验双重把关）；
- 运行前自动检查目标可达与结构完整；
- 输出通过/失败/跳过数量，失败即非零退出；
- 全程不打印密码。

用法：
    python scripts/run_mysql_integration_tests.py
    python scripts/run_mysql_integration_tests.py -- -k test_buy
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.prepare_mysql_integration_db import (  # noqa: E402
    TEST_ENV_KEYS, load_test_env, validate_database_name,
)

TARGET_MODULE = "backend/tests/integration/test_real_trade_mysql.py"
EXPECTED_TESTS = 17


def _safe(msg: str) -> str:
    pw = os.getenv("QT_MYSQL_TEST_PASSWORD", "")
    return str(msg).replace(pw, "***") if pw else str(msg)


def _pytest_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("pytest") is not None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="在隔离测试库上执行 MySQL 集成测试")
    ap.add_argument("--no-prepare", action="store_true",
                    help="跳过准备步骤（库已就绪时）")
    ap.add_argument("--json-report", metavar="PATH",
                    help="把 pytest 的 junit xml 写到指定路径")
    ap.add_argument("pytest_args", nargs="*",
                    help="透传给 pytest 的额外参数（放在 -- 之后）")
    args = ap.parse_args(argv)

    # pytest 缺失时**提前**报清楚，不要等到做完准备才在最后一步失败。
    # 生产镜像（backend/Dockerfile）按最小化原则不装 pytest，
    # 因此直接在容器里跑这个执行器会走到这里。
    if not _pytest_available():
        print("错误：当前解释器没有安装 pytest，无法执行集成测试。",
              file=sys.stderr)
        print(f"  解释器: {sys.executable}", file=sys.stderr)
        print("生产镜像不含测试依赖（有意为之，保持镜像精简）。请任选其一：",
              file=sys.stderr)
        print("  1) 在开发/CI 环境执行（已装 requirements-dev）；", file=sys.stderr)
        print("  2) 临时安装：python -m pip install pytest pymysql", file=sys.stderr)
        print("  3) 用带测试依赖的镜像：QT_RUNNER_IMAGE=<img> 后再执行本脚本。",
              file=sys.stderr)
        return 5

    missing = [k for k in TEST_ENV_KEYS if not os.getenv(k)]
    if missing:
        print("错误：缺少测试环境变量 " + ", ".join(missing), file=sys.stderr)
        print("本执行器只接受 QT_MYSQL_TEST_*，不会回退到生产 MYSQL_*。",
              file=sys.stderr)
        print("示例：", file=sys.stderr)
        print("  export QT_MYSQL_TEST_HOST=qt-test-mysql", file=sys.stderr)
        print("  export QT_MYSQL_TEST_PORT=3306", file=sys.stderr)
        print("  export QT_MYSQL_TEST_USER=root", file=sys.stderr)
        print("  export QT_MYSQL_TEST_PASSWORD=***", file=sys.stderr)
        print("  export QT_MYSQL_TEST_DATABASE=qt_test_home", file=sys.stderr)
        return 2

    try:
        cfg = load_test_env()
    except SystemExit as e:
        print(_safe(str(e)), file=sys.stderr)
        return 2

    reject = validate_database_name(cfg["database"])
    if reject:
        print(_safe(f"错误：{reject}"), file=sys.stderr)
        print("拒绝运行 —— 防止把生产库当作测试库。", file=sys.stderr)
        return 2

    # 目标可达与结构检查（复用准备脚本的校验逻辑）
    try:
        from scripts.prepare_mysql_integration_db import connect, verify_target
        conn = connect(cfg)
        try:
            verify_target(conn, cfg)
            with conn.cursor() as cur:
                cur.execute("SHOW TABLES LIKE 'trade_idempotency'")
                if cur.fetchone() is None:
                    print("错误：测试库缺少 trade_idempotency 表，请先运行 "
                          "scripts/prepare_mysql_integration_db.py", file=sys.stderr)
                    return 4
        finally:
            conn.close()
    except SystemExit as e:
        print(_safe(str(e)), file=sys.stderr)
        return 3
    except Exception as e:
        print(_safe(f"错误：目标库不可达 — {type(e).__name__}: {e}"), file=sys.stderr)
        return 3

    if not args.no_prepare:
        print("== 准备测试库 ==")
        rc = subprocess.call(
            [sys.executable,
             str(REPO / "scripts" / "prepare_mysql_integration_db.py")])
        if rc != 0:
            print(f"错误：准备失败（退出码 {rc}）", file=sys.stderr)
            return rc

    env = dict(os.environ)
    env["QT_INTEGRATION"] = "1"          # 显式开启，测试模块据此解除跳过
    for k in TEST_ENV_KEYS:
        env[k] = os.environ[k]

    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
           TARGET_MODULE]
    if args.json_report:
        cmd += ["--junitxml", args.json_report]
    cmd += list(args.pytest_args or [])

    print("== 执行集成测试 ==")
    print(f"命令: {' '.join(cmd)}")
    rc = subprocess.call(cmd, cwd=str(REPO), env=env)

    print()
    if rc == 0:
        print(f"集成测试全部通过（预期 {EXPECTED_TESTS} 个）。")
    else:
        print(f"集成测试未通过（pytest 退出码 {rc}）。", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
