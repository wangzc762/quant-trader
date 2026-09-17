#!/usr/bin/env python3
"""MySQL 隔离集成测试库准备（规格书 §6.1 / §6.2）。

职责：在**明确的测试容器** `qt-test-mysql` 上，创建/重建专用测试库
`qt_test_home`，并执行 `docker/mysql/init.sql` 与必要迁移，使
`backend/tests/integration/test_real_trade_mysql.py` 可以真正跑起来。

安全边界（逐条对应规格书）：
- 只连 `QT_MYSQL_TEST_*`，**绝不**读取或回退到生产 `MYSQL_*`；
- 库名必须显式含 `test` 且不命中生产前缀，否则拒绝执行；
- 连接后先 `SELECT @@hostname, DATABASE()` 验证确实连到测试目标；
- 重建只针对 `qt_test_home`，且重建前再次验证库名；
- 绝不在命令行或日志打印密码。

用法（服务器本机 / 隔离容器内）：
    export QT_MYSQL_TEST_HOST=qt-test-mysql
    export QT_MYSQL_TEST_PORT=3306
    export QT_MYSQL_TEST_USER=root
    export QT_MYSQL_TEST_PASSWORD=***
    export QT_MYSQL_TEST_DATABASE=qt_test_home
    python scripts/prepare_mysql_integration_db.py            # 建库建表（幂等）
    python scripts/prepare_mysql_integration_db.py --recreate  # 先删后建
"""
import argparse
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# 与测试模块一致的拒绝清单（规格书 §6.1）
FORBIDDEN_DATABASES = {
    "home", "quant_trader", "ledger", "quant_backup_test", "", "mysql",
    "information_schema", "performance_schema", "sys",
}
PROD_PREFIXES = ("home", "quant", "prod", "production", "bak", "backup",
                 "mysql", "core")

# 显式测试标记：出现即认定为隔离测试库，优先于生产前缀启发式
TEST_MARKER_RE = re.compile(
    r"(?:^|_)(?:qt_)?test(?:_|$)|_test_|(?:_|^)testing(?:_|$)", re.I)

TEST_ENV_KEYS = ("QT_MYSQL_TEST_HOST", "QT_MYSQL_TEST_PORT",
                 "QT_MYSQL_TEST_USER", "QT_MYSQL_TEST_PASSWORD",
                 "QT_MYSQL_TEST_DATABASE")


def _safe(msg: str) -> str:
    """日志安全化：绝不回显密码。"""
    pw = os.getenv("QT_MYSQL_TEST_PASSWORD", "")
    if pw and pw in str(msg):
        return str(msg).replace(pw, "***")
    return str(msg)


def validate_database_name(name: str) -> str:
    """库名规范校验。返回 "" = 通过；否则返回拒绝原因。

    判定优先级：
    1. 禁止清单（生产库实名）—— 最高优先级，绝不放过；
    2. 必须显式含 `test`；
    3. 生产前缀启发式 —— 但显式的 `_test_` / `test_` / `qt_test_` 标记优先，
       否则 `quant_test_home` 这类合规命名会被误杀。
    """
    if not name or not name.strip():
        return "库名为空：拒绝执行（禁止使用默认库）"
    low = name.lower().strip()
    if low in FORBIDDEN_DATABASES:
        return f"库名 {name!r} 在禁止清单中，拒绝执行"
    if not re.search(r"test", low):
        return f"库名 {name!r} 不含 'test'，疑似生产库，拒绝执行"

    # 显式测试标记优先于前缀启发式
    if TEST_MARKER_RE.search(low):
        return ""

    for p in PROD_PREFIXES:
        if low == p or low.startswith(p + "_") or low.startswith(p + "."):
            return f"库名 {name!r} 命中生产前缀 {p!r}，拒绝执行"
    return ""


def load_test_env() -> dict:
    """只从 QT_MYSQL_TEST_* 读取。缺失即拒绝 —— 不 setdefault 到生产变量。"""
    missing = [k for k in TEST_ENV_KEYS if not os.getenv(k)]
    if missing:
        raise SystemExit(
            "错误：缺少测试环境变量 " + ", ".join(missing) +
            "\n本脚本只接受 QT_MYSQL_TEST_*，不会回退到生产 MYSQL_*。")
    return {
        "host": os.environ["QT_MYSQL_TEST_HOST"].strip(),
        "port": int(os.environ["QT_MYSQL_TEST_PORT"]),
        "user": os.environ["QT_MYSQL_TEST_USER"].strip(),
        "password": os.environ["QT_MYSQL_TEST_PASSWORD"],
        "database": os.environ["QT_MYSQL_TEST_DATABASE"].strip(),
    }


def _search_roots() -> list:
    """候选项目根目录。

    脚本可能被拷到 /tmp 在容器里执行（部署现场常见），此时
    `Path(__file__).parent.parent` 会指向 `/`，找不到 docker/mysql/init.sql。
    因此按优先级搜索多个候选位置，并允许用环境变量显式指定。
    """
    roots = []
    for env_key in ("QT_PROJECT_ROOT", "QT_REPO_ROOT"):
        v = os.getenv(env_key)
        if v:
            roots.append(Path(v))
    roots += [Path.cwd(), REPO, Path("/app"), Path(__file__).resolve().parent.parent]
    seen, out = set(), []
    for r in roots:
        key = str(r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _find_sql_file(rel: str):
    """在候选根目录里找 SQL 文件。"""
    explicit = os.getenv("QT_INIT_SQL")
    if explicit and Path(explicit).exists():
        return Path(explicit)
    for root in _search_roots():
        cand = root / rel
        if cand.exists():
            return cand
    return None


def _find_dir(rel: str):
    for root in _search_roots():
        cand = root / rel
        if cand.is_dir():
            return cand
    return None


_NO_DATABASE = object()          # 哨兵：明确表示「连接时不指定库」


def connect(cfg: dict, database=_NO_DATABASE):
    """连接 MySQL。

    `database=None` 表示**不指定数据库**（用于 CREATE/DROP DATABASE）。
    旧签名是 `database: str | None = None` 且内部写成
    `database if database is not None else cfg["database"]`，
    于是**根本无法表达"不指定库"** —— 传 None 反而会去连 cfg 里的库，
    库不存在时直接 `1049 Unknown database`，
    导致 `main()` 里那句 `connect(cfg, database=None)` 永远走不通、
    `--recreate` 永远建不出库。这里改用哨兵对象把两种语义分开。
    """
    import pymysql
    if database is _NO_DATABASE:
        database = cfg["database"]
    return pymysql.connect(
        host=cfg["host"], port=cfg["port"], user=cfg["user"],
        password=cfg["password"],
        database=database,
        charset="utf8mb4", autocommit=True, connect_timeout=5,
    )


def _is_sqlite_migration(path: Path) -> bool:
    """判断迁移文件是不是 SQLite 方言（不能送进 MySQL）。

    旧实现维护的是**单文件黑名单**
    （`if mig.name.startswith("20260916_01_scheduler_ledger")`），
    新增 `20260916_02_research_ledger.sql` 后立刻失效：
    那个文件同样是 SQLite 台账，却被送进 MySQL，报 1064 语法错误，
    整个集成测试**无法开始**。

    现在改成按内容判定（文件名只作兜底），新增 SQLite 迁移不会再漏。
    判定依据都是 SQLite 独有、MySQL 必然报错的写法。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return True                       # 读不到就跳过，宁可不跑也不能误入库

    # SQLite 专有语句：PRAGMA（MySQL 完全不认，必然 1064）
    if "pragma " in text:
        return True
    # SQLite 专有：AUTOINCREMENT（MySQL 用 AUTO_INCREMENT）
    if "autoincrement" in text:
        return True
    # SQLite 类型亲和：INTEGER PRIMARY KEY / TEXT PRIMARY KEY
    if "integer primary key" in text or "text primary key" in text:
        return True
    # STRICT 表（SQLite 3.37+ 专有）
    if ") strict" in text or "strict;" in text:
        return True
    # 兜底：只按注释里的方言声明判断，且要求**没有** MySQL 建表特征
    mysql_markers = ("auto_increment", "engine=innodb", "engine = innodb",
                     "datetime default current_timestamp")
    if "sqlite" in text and not any(m in text for m in mysql_markers):
        return True
    return False


def select_mysql_migrations(mig_dir: Path) -> tuple[list, list]:
    """挑出应当送进 MySQL 的迁移，返回 (mysql_migrations, skipped)。

    约定：`backend/migrations/*.sql` 里可能混有 SQLite 台账 DDL 留档
    （见各文件头部注释）。判断依据是**内容方言**，不是文件名前缀。
    """
    mysql_ones, skipped = [], []
    for mig in sorted(mig_dir.glob("*.sql")):
        if _is_sqlite_migration(mig):
            skipped.append(mig)
        else:
            mysql_ones.append(mig)
    return mysql_ones, skipped


def verify_target(conn, cfg: dict, allow_no_database: bool = False) -> None:
    """连接后验证：确属测试容器 + 目标库名一致（§6.2 第 2 条）。

    `allow_no_database=True` 用于**建库前**的引导连接：那时 `DATABASE()`
    必然是 NULL，因为库还没建出来。旧实现在这里一律要求
    `current == cfg["database"]`，于是引导连接永远被拒 ——
    配合 `connect(database=None)` 的语义缺陷，`--recreate` 从未真正建出过库。
    """
    with conn.cursor() as cur:
        cur.execute("SELECT @@hostname AS h, DATABASE() AS d")
        row = cur.fetchone()
    hostname = str(row[0] if not isinstance(row, dict) else row["h"])
    current = row[1] if not isinstance(row, dict) else row["d"]
    print(f"  已连接: hostname={hostname} database={current}")

    if allow_no_database and current is None:
        pass                            # 引导连接：库尚未创建，属预期
    elif current != cfg["database"]:
        raise SystemExit(
            f"错误：实际库 {current!r} 与配置 {cfg['database']!r} 不一致，拒绝继续")

    # 强烈提示：主机名里若出现生产特征要人工确认
    if "test" not in hostname.lower() and "test" not in cfg["host"].lower():
        print("  ⚠️  主机名与配置均不含 'test'，请人工确认这不是生产实例。"
              "（未自动中止：部分部署会用别名指向测试容器）")


def apply_sql_file(conn, path: Path, database: str) -> None:
    """执行 SQL 文件。文件里可能含 CREATE DATABASE/USE，先重写为目标库。

    必须用 `utf-8-sig` 读取：仓库里的 init.sql 带 UTF-8 BOM，
    按 `utf-8` 读会在首条语句前留下 U+FEFF，MySQL 直接报 1064 语法错误。
    """
    sql = path.read_text(encoding="utf-8-sig")
    sql = sql.lstrip("\ufeff")
    # 把 init.sql 里的 home 库改成目标测试库，避免误建生产库名
    sql = re.sub(r"(?i)\bCREATE\s+DATABASE\s+IF\s+NOT\s+EXISTS\s+`?home`?",
                 f"CREATE DATABASE IF NOT EXISTS `{database}`", sql)
    sql = re.sub(r"(?i)^\s*USE\s+`?home`?\s*;", f"USE `{database}`;", sql, flags=re.M)

    # 逐条执行，跳过注释行与空语句
    statements = []
    for raw in sql.split(";"):
        stmt = "\n".join(
            ln for ln in raw.splitlines() if not ln.strip().startswith("--")
        ).strip()
        if stmt:
            statements.append(stmt)

    with conn.cursor() as cur:
        for stmt in statements:
            cur.execute(stmt)
    print(f"  已应用 {path.name}（{len(statements)} 条语句）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="准备 MySQL 隔离集成测试库（只作用于明确测试库）")
    ap.add_argument("--recreate", action="store_true",
                    help="先 DROP 再建（只作用于已验证的测试库）")
    ap.add_argument("--no-migrate", action="store_true",
                    help="不执行 backend/migrations/*.sql")
    args = ap.parse_args(argv)

    try:
        cfg = load_test_env()
    except SystemExit as e:
        print(_safe(str(e)), file=sys.stderr)
        return 2

    reject = validate_database_name(cfg["database"])
    if reject:
        print(_safe(f"错误：{reject}"), file=sys.stderr)
        return 2

    print(f"目标: {cfg['user']}@{cfg['host']}:{cfg['port']}/{cfg['database']}")

    # 先不带库名连接，才能 CREATE/DROP DATABASE
    try:
        root = connect(cfg, database=None)
    except Exception as e:
        print(_safe(f"错误：无法连接 {cfg['host']}:{cfg['port']} — "
                    f"{type(e).__name__}: {e}"), file=sys.stderr)
        return 3

    try:
        verify_target(root, cfg, allow_no_database=True)

        with root.cursor() as cur:
            if args.recreate:
                # 再次校验库名（§6.2 第 6 条：重建前必须再验证）
                reject2 = validate_database_name(cfg["database"])
                if reject2:
                    print(_safe(f"错误：重建前校验失败 — {reject2}"), file=sys.stderr)
                    return 2
                print(f"  重建：DROP DATABASE `{cfg['database']}`")
                cur.execute(f"DROP DATABASE IF EXISTS `{cfg['database']}`")
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{cfg['database']}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        print(f"  库已就绪: {cfg['database']}")
    finally:
        root.close()

    # 带库名连接，建表
    try:
        conn = connect(cfg)
    except Exception as e:
        print(_safe(f"错误：无法连接目标库 — {type(e).__name__}: {e}"), file=sys.stderr)
        return 3

    try:
        verify_target(conn, cfg)
        init_sql = _find_sql_file("docker/mysql/init.sql")
        if init_sql is None:
            print("错误：找不到 docker/mysql/init.sql（可用 QT_INIT_SQL 指定）",
                  file=sys.stderr)
            return 4
        print(f"  使用建表脚本: {init_sql}")
        apply_sql_file(conn, init_sql, cfg["database"])

        if not args.no_migrate:
            mig_dir = _find_dir("backend/migrations")
            if mig_dir is None:
                print("  警告：找不到 backend/migrations，跳过迁移")
            else:
                mysql_migs, skipped_migs = select_mysql_migrations(mig_dir)
                for mig in skipped_migs:
                    # 这些是 SQLite 台账 DDL（调度台账/研究台账），
                    # 送进 MySQL 必然 1064。按**内容方言**识别，不靠文件名。
                    print(f"  跳过 {mig.name}（SQLite 方言，非 MySQL）")
                if not mysql_migs:
                    print("  警告：没有任何 MySQL 迁移被选中，请检查方言判定")
                for mig in mysql_migs:
                    apply_sql_file(conn, mig, cfg["database"])

        # 结构校验：测试模块依赖这些表
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = sorted(
                (r[0] if not isinstance(r, dict) else list(r.values())[0])
                for r in cur.fetchall())
        required = {"holdings", "transactions", "account_summary",
                    "daily_profit_loss", "trade_idempotency"}
        missing = required - set(tables)
        if missing:
            print(f"错误：缺少必需表 {sorted(missing)}", file=sys.stderr)
            return 5
        print(f"  结构校验通过：{tables}")
    finally:
        conn.close()

    print()
    print("准备完成。运行集成测试：")
    print("  python scripts/run_mysql_integration_tests.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
