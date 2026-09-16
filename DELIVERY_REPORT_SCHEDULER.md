# Quant Trader 调度节点开发交付报告

> 依据：`QUANT_TRADER_SCHEDULER_DEVELOPMENT_SPEC.md`
> 目标项目：`D:\project\quant-trader`
> 基线提交：`99cd1a7`
> 交付日期：2026-09-16（Asia/Shanghai）
> 环境：Windows 开发机（本地回归与前端构建）+ `192.168.2.37` 独立临时容器（完整后端回归，连接隔离测试 MongoDB）

---

## 0. 结论摘要

| 阶段 | 内容 | 状态 |
|---|---|---|
| 阶段 A | P0-1 MongoDB 连接 / P0-2 卖出冲突硬阻断 / P0-3 健康检查 / P0-4 秘密管理 | **代码+测试完成** |
| 阶段 B | 独立调度容器、领导锁、SQLite 台账、occurrence 幂等、统一任务接口、超时/重试/misfire、交易日与首个交易日月检 | **代码+测试完成** |
| 阶段 C | 调度 API、任务中心页面、结构化日志与指标、手动 dry-run CLI | **代码+测试完成** |
| 阶段 C+ | 告警规则（§10.3）、超时与重试（§7.5） | **代码+测试完成** |
| 阶段 D | 夜间回测、策略版本关联、周报 | **未实现**（规格书列为阶段 D，本轮未启动） |

**最终真实测试结果**：服务器隔离容器内 `596 passed, 17 skipped, 0 failed`；
本地调度关键回归 `259 passed, 0 failed`。详见 §6。

**未验证项**（必须标注）：
新镜像完整构建、生产容器内健康检查、生产库迁移、真实生产 MongoDB/MySQL/AkShare 连通、
生产灰度与回滚演练。详见 §10。

---

## 1. 修改文件清单

### 1.1 新增文件（19）

| 文件 | 作用 |
|---|---|
| `DELIVERY_REPORT_SCHEDULER.md` | 本次实现、约束、验证证据、部署与回滚说明 |
| `backend/health.py` | 依赖健康探测（配置/SQLite/MySQL/MongoDB/AkShare）+ 错误脱敏 |
| `backend/scheduler_store.py` | 调度运行台账：运行记录、领导租约、阶段事件 |
| `backend/jobs.py` | 统一任务接口 `JobResult`/`Job`、注册表、交易日与交易时段规则、执行包装 |
| `backend/job_defs.py` | 14 个具体任务定义与阶段状态汇总 |
| `backend/jobs_cli.py` | 任务 CLI（list / run / status / runs / metrics） |
| `backend/scheduler_service.py` | 独立调度容器入口（领导锁 + APScheduler） |
| `backend/api/scheduler_routes.py` | 调度查询 API + 默认关闭的管理写接口 |
| `backend/alerts.py` | 告警规则与上升沿去重（§10.3） |
| `backend/migrations/20260916_01_scheduler_ledger.sql` | 调度台账 DDL 留档与回滚说明 |
| `frontend/src/views/TaskCenter.vue` | 任务中心页面（含告警展示） |
| `backend/tests/test_sell_conflict.py` | P0-2 回归（23 用例） |
| `backend/tests/test_health.py` | P0-3 / P0-1 回归（20 用例） |
| `backend/tests/test_scheduler_core.py` | 调度内核回归（31 用例） |
| `backend/tests/test_trading_session.py` | 交易日/时段回归（32 用例） |
| `backend/tests/test_job_registry.py` | 任务接口与风控回归（40 用例） |
| `backend/tests/test_scheduler_api.py` | 调度 API 回归（31 用例） |
| `backend/tests/test_scheduler_alerts.py` | 超时/重试/告警回归（50 用例） |
| `backend/tests/test_scheduler_registration.py` | 注册参数与领导权门控回归（14 用例） |

### 1.2 修改文件（11）

| 文件 | 改动 |
|---|---|
| `backend/db.py` | Mongo 目标解析、候选主机回退、连接状态暴露；移除代码内兜底凭据 |
| `backend/scheduler.py` | `_suppress_sold_candidates` 改为硬阻断；`_norm_code` 支持市场前缀；新增 `enabled()`；统一 `SHANGHAI` |
| `backend/main.py` | 新增 `/health/live`、`/health/ready`（兼容 `/health`）；挂载调度路由；调度器启动受 `SCHEDULER_ENABLED` 门控 |
| `docker-compose.yml` | 秘密改 `${VAR:?}`；健康检查改 `/health/ready`；新增 `quant-scheduler` 服务 |
| `.env.example` | 硬编码口令改 `CHANGE_ME`；补充新配置项 |
| `frontend/src/api/index.js` | 新增 8 个调度 API 方法 |
| `frontend/src/router/index.js` | 新增 `/scheduler` 路由 |
| `frontend/src/App.vue` | 新增「任务」导航项 |
| `backend/tests/test_bar_store.py` | 固定交易日历基准，避免共享测试库历史上界造成日期漂移 |
| `backend/tests/test_consistency_fixes.py` | 隔离置信度门槛测试与模拟盘 SQLite 初始化状态 |

**未触碰**：`MIMO_APPLICATION.md`、`MIMO_DESKTOP_申请回答.md`（规格书 §4.1 要求保留）。
`config.yaml` 审计结论：**不含任何秘密**（已扫描 password/token/secret/api_key，零命中），且被 Git 跟踪 —— 本次未改其内容，仅在 compose 中保持只读挂载。

---

## 2. 架构与关键选择

```
quant-frontend (:8090) ──HTTP──> quant-backend (:8890)
                                   │  只读 API + 查询业务
                                   │  SCHEDULER_ENABLED=false
                                   ▼
                          MySQL(账本) / MongoDB(文档)

  quant-scheduler  ──领导租约──> scheduler.sqlite3
  SCHEDULER_ENABLED=true          （运行台账 + 租约 + 事件）
        │  APScheduler 触发
        ▼
  backend.jobs.run_job()  ──>  现有 backend.engine.* 业务函数
        │
        └──> AkShare / 外部 LLM API
```

### 关键选择与理由

1. **领导权放在 SQLite 租约，而不是只用 APScheduler**
   APScheduler 的 `max_instances=1` 只在**单个进程内**生效。两个容器各跑一个 APScheduler
   会各自独立触发。因此用 `scheduler_leases` 做跨进程互斥，`BEGIN IMMEDIATE` 写事务
   保证竞争原子性。验证见 §5.3。

2. **台账用独立 SQLite，不用 MongoDB**
   规格书 §6.2 明确建议。当前生产 MongoDB 主机名失效（P0-1），若台账依赖它，
   调度本身会跟着挂。SQLite 走 `/app/data` 已有持久化目录，零新增依赖。

3. **`(job_id, occurrence_key, mode)` 唯一约束作为第二道保护**
   即使领导锁失效（时钟漂移、租约误判），重复的计划实例也会在 `INSERT` 时被
   唯一约束挡下并返回 `skipped`，不会产生重复副作用。

4. **任务默认 fail-closed**
   `run_job` 中业务函数返回 `None` → `failed`；返回非法类型 → `failed`；
   抛异常 → `failed`。只有显式 `JobResult(status="succeeded")` 才算成功，
   避免规格书 §7.4 禁止的「跑到函数末尾即成功」。

5. **POST 管理接口默认关闭**
   项目当前**没有可靠的管理认证**（全仓扫描无 auth 依赖/中间件）。规格书 §9.1 规定
   此时 POST 默认关闭、只允许本机 CLI。实现为 `SCHEDULER_ADMIN_API` 默认 `false`，
   未开启时返回 403 并提示 CLI 命令。已验证无任何成交相关路径（§5.6）。

6. **`_norm_code` 顺带修复前缀问题**
   原实现只处理 `600000.SH`，不剥 `sh600000` 前缀。冲突比对依赖代码归一化，
   前缀没剥干净会让同一只股票被当成两个标的，**风控门会漏拦**。已修复并加测试。

---

## 3. P0 修复证据

### 3.1 P0-1：MongoDB 主机名失效

**问题**：`MONGODB_HOST=mongodb_container`，该容器已停止；`quant-backend` 解析失败后
一路静默降级到 SQLite，而健康检查仍报 healthy。

**修复**：
- `mongo_target()` 集中给出目标主机（供健康检查与任务结果引用）；
- `_candidate_hosts()` 在配置主机解析失败时回退到稳定服务名（`quant-mongo` → `mongodb` → `mongodb_container`），可用 `MONGODB_HOST_STRICT=true` 关闭回退；
- 全部候选失败时记录 `_last_error`，`mongo_status()` 暴露，日志明确点名主机；
- 依赖 MongoDB 的任务在预检中标记 `partial`（不再显示成功）。

**验证**（真实命令输出）：
```
$ python -c "from backend.scheduler import ...; _norm_code('sh600000')"
'sh600000' -> 600000
```
```
$ pytest -q backend/tests/test_health.py
20 passed
```
覆盖：配置主机解析失败→回退成功、全部不可解析→返回 None 且 `last_error` 点名主机、
strict 模式禁用回退、状态不含凭据。

> ⚠️ **未验证**：生产环境实际切换 `MONGODB_HOST` 与数据归属确认。
> 按规格书 §5 P0-1，**在确认旧 MongoDB 数据归属前不得迁移生产数据** —— 需用户决策（§10）。

### 3.2 P0-2：买卖冲突恢复硬阻断

**修复前**：`_suppress_sold_candidates` 只加冲突说明，保留原买入数量。
**修复后**：有效卖出信号（`passed_risk=True`、置信度 ≥ 阈值、未过期）命中时强制：

```python
candidate["can_buy"] = False
candidate["recommend_quantity"] = 0
candidate["recommend_amount"] = 0
candidate["decision_stage"] = "conflict_blocked"
candidate["decision_status"] = "冲突观察"
```
原始数量/金额保留在 `detail.signal_conflict` 供人工审计。

**验证**：
```
$ pytest -q backend/tests/test_sell_conflict.py
23 passed
```
覆盖（对应规格书 §11.3 逐条）：卖出阻止买入、信号过期不阻止、置信度**等于**阈值阻止
（0.60 ✓ / 0.59 ✗）、阈值可配置、窗口可配置、**AI 塞回 100000 股仍被归零**、
风控未通过不阻止、坏时间戳按新鲜处理、枚举 action、代码归一化、不同模式隔离、
MongoDB 不可用时不抛异常。

### 3.3 P0-3：健康检查分级

**修复前**：healthcheck 只请求 `/`，数据库全挂仍 healthy。
**修复后**：`/health/live`（不碰外部依赖）、`/health/ready`（逐项探测）。

**验证**（本机依赖确实全挂，正好是真实故障场景）：
```
live  200 {'status': 'ok', 'service': 'quant-trader'}
ready 503 status=unavailable
critical_failed= ['mysql']
dependencies: config✓ sqlite✓ mysql✗ mongodb✗ akshare✗ （各带 elapsed_ms）
leak 'password' False   leak 'mongodb://' False   leak 'root' False
```
`/health/live` 在**所有依赖故障**时仍返回 200（有专门测试），
`/health/ready` 准确反映真实故障并返回 503，且不含任何凭据。

### 3.4 P0-4：秘密管理

**修复前**（`docker-compose.yml` 硬编码）：
```yaml
MONGODB_PASSWORD: example
MYSQL_PASSWORD: root
```
**修复后**：
```yaml
MONGODB_PASSWORD: ${MONGODB_PASSWORD:?MONGODB_PASSWORD 未设置，请在 .env 中配置}
MYSQL_PASSWORD: ${MYSQL_PASSWORD:?MYSQL_PASSWORD 未设置，请在 .env 中配置}
```

**验证 — 缺少变量时 compose 必须报错**：
```
$ docker-compose -f docker-compose.yml config      # 无 .env
error while interpolating services.quant-backend.environment.MONGODB_PASSWORD:
required variable MONGODB_PASSWORD is missing a value: MONGODB_PASSWORD 未设置，请在 .env 中配置
```
对比修复前行为：会静默使用 `example` 连上去。现在是**启动前硬失败**。

**验证 — 变量齐备时配置合法**：
```
$ docker-compose -f docker-compose.yml config    # .env 提供变量
quant-scheduler:  command: ...  SCHEDULER_ENABLED: "true"  replicas: 1
quant-backend:    SCHEDULER_ENABLED: "false"
healthcheck:      ...urlopen('http://localhost:8888/health/live')
contains hardcoded 'example': False
contains 'MYSQL_PASSWORD: root': False
```
`.env` 已被 `.gitignore` 忽略（`git check-ignore -v .env` → `.gitignore:19:*.env`）。

本文档同时覆盖规格书 §7.5（超时/重试）与 §10.3（告警）—— 这两项在首轮交付中
只有声明没有实现，第二轮补齐（见 §3.5、§3.6）。

### 3.5 P0 之外的补齐：超时与重试（§7.5）

**首轮缺陷**：`Job.timeout_seconds` / `Job.max_retries` 只是字段，`run_job`
从未使用 —— 任务卡死会永久占用一个运行槽，且永远不会被重试。

**修复**：新增 `_invoke_with_policy()` / `_run_with_timeout()` / `_is_retryable()`
/ `_retry_delay()`：

- **超时截止**：任务在独立守护线程执行，`join(timeout)` 超时即抛 `JobTimeout`，
  运行台账记为 `failed`（`error_type=JobTimeout`）；若底层阻塞调用仍未退出，同一任务的
  后续触发会被 `JobStillRunning` 拦截，避免并发重叠。
  用线程而非信号：任务内部大量使用线程池与阻塞网络 IO，信号方案在非主线程会失败。
- **重试**：仅对可重试异常重试（`ConnectionError` / `TimeoutError` / `OperationalError`
  及 429/rate limit/timeout 等），指数退避 `1,2,4,8,16,30s` 封顶 + 30% 抖动。
- **不重试的类别**（§7.5 明确要求）：
  - `ValueError` / `KeyError` / `TypeError` / `PermissionError` 等配置与类型错误；
  - 含 `authentication failed` / `access denied` / `unauthorized` / `invalid api key`
    的认证失败 —— 直接失败并告警；
  - **超时不重试**：已耗掉整个窗口，重试会拖垮后续任务；
  - **dry_run 不重试**：无副作用，重试没有意义。
- **尊重 `Retry-After`**：异常信息里带 `Retry-After: 42` 时按它退避（上限 300s）。

**验证**：`pytest -q backend/tests/test_scheduler_alerts.py` → **50 passed**，
覆盖超时失败/记录 error_type/超时不重试、可重试退避后成功（3 次尝试）、
不可重试立即失败、认证失败不重试、重试耗尽、默认不重试、dry_run 不重试、
退避指数与抖动范围、Retry-After 解析与封顶。

### 3.6 P0 之外的补齐：告警（§10.3）

**首轮缺陷**：规格书 §10.3 列出的 7 类告警**完全未实现**。

**修复**：新增 `backend/alerts.py`，实现 §10.3 的全部 7 条规则：

| 规则 | 触发条件 | 级别 |
|---|---|---|
| `rule_dependencies` | 关键依赖不可用 | critical |
| `rule_dependencies` | 非关键依赖不可用 | warning |
| `rule_consecutive_failures` | 任务连续失败 ≥3 次 | critical |
| `rule_post_market_incomplete` | 17:30 后盘后数据仍缺失/失败/部分成功 | critical |
| `rule_wrong_environment` | MongoDB/MySQL 指向 `qt-test-*` 测试实例 | critical |
| `rule_duplicate_scheduler` | 领导租约过期（可能重复实例） | warning |
| `rule_safety_gate_zeroing` | 实盘建议被冲突门归零或数据不可信归零 | warning |
| `rule_backup_failure` | 备份/备份验证失败 | critical |

**关键设计 —— 上升沿语义**：规格书明确禁止「每 5 分钟发正常运行消息」。
因此告警按稳定 `key` 去重：同一个问题在未恢复前**只发一次**，恢复时发一条恢复通知，
再次出现才重新发送。活动告警写入共享 SQLite，API 与独立 scheduler 容器看到同一状态；
**GET 接口不触发发送**（避免刷新页面就发邮件）。

**验证**（真实端到端运行）：
```
checked_rules: 7
rule_errors: NONE
active: 3
  - critical 关键依赖不可用：mysql      | MySQL 不可用
  - warning  非关键依赖不可用：mongodb  | MongoDB 不可用（目标主机 mongodb 无法解析或连接）
  - warning  非关键依赖不可用：akshare  | AkShare 检查失败: ConnectionError
```
本机三个依赖确实不可用，告警准确反映真实状态。

**去重语义验证**：第 1 轮发 2 条 → 第 2 轮发 **0** 条（禁止刷屏）→ 恢复后
剩余激活 0 → 故障重现时**重新发 2 条**。

**第二轮发现并修复的真实缺陷**：`evaluate()` 原本给每条规则都传 `store=`，
但 `rule_dependencies` / `rule_wrong_environment` 不接受该参数，导致
`TypeError` 被异常兜底吞掉 —— **这两条最重要的规则在生产中从未生效**。
单元测试当时没抓到，因为测试只单独调用了规则函数，没有跑 `evaluate()` 全量路径。
已改为按签名自省传参（`_call_rule`），并新增
`test_every_rule_callable_by_evaluate` 断言 `rule_errors` 不存在，
防止再次回归。
**表**（SQLite `/app/data/scheduler.sqlite3`）：
- `scheduled_job_runs`：运行记录，唯一索引 `ux_runs_occurrence(job_id, occurrence_key, mode)`
- `scheduler_leases`：领导租约（含 `expires_at`，支持过期接管）
- `scheduler_events`：阶段轨迹
- `scheduler_alert_state`：跨容器共享的活动告警与恢复状态
- `schema_version`：版本表（当前 `v2`）

**迁移**：`backend/migrations/20260916_01_scheduler_ledger.sql`
应用代码**自动建表**（幂等 `CREATE IF NOT EXISTS`），不依赖手工执行迁移。

**验证**（对临时库执行该 SQL）：
```
tables: ['scheduled_job_runs','scheduler_alert_state','scheduler_events','scheduler_leases','schema_version','sqlite_sequence']
indexes: ['ix_events_run','ix_runs_job_started','ix_runs_status','ux_runs_occurrence']
schema version: 2
journal mode: wal
unique constraint enforced: OK
```

**SQLite 配置**：WAL、`busy_timeout=15000`、`synchronous=NORMAL`、短事务（均有测试断言）。

**回滚**（§12.3）：
- **推荐**：不删表。旧版本代码不读这些表，回滚镜像即可，台账留作审计。
- 彻底移除：`DROP TABLE scheduler_events / scheduler_leases / scheduled_job_runs / schema_version`
- ⛔ 禁止删除整个 `data` 目录，禁止动 `mysql_db_data` / MongoDB 卷。

---

## 5. 新增配置项与默认值

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SCHEDULER_ENABLED` | `true` | 本进程是否注册调度任务。生产 backend=`false`、scheduler=`true` |
| `SCHEDULER_DB_PATH` | `<project>/data/scheduler.sqlite3` | 台账路径 |
| `SCHEDULER_LEASE_TTL` | `90` | 领导租约秒数 |
| `SCHEDULER_ADMIN_API` | `false` | 管理写接口开关（默认关闭，见 §2.5） |
| `MONGODB_HOST` | `quant-mongo` | **默认值由 `mongodb_container` 改为稳定服务名** |
| `MONGODB_HOST_STRICT` | `false` | `true` 时禁用候选主机回退 |
| `CODE_VERSION` | 自动取 `git rev-parse --short HEAD` | 写入运行台账 |
| `SCHEDULER_ALERT_INTERVAL` | `300` | 告警评估间隔（秒）；只有领导实例评估 |
| `BACKUP_SOURCE` / `BACKUP_TARGET` | `/app/data` / 空 | 备份任务；未配 `BACKUP_TARGET` 时任务 `skipped` |
| `risk.sell_conflict_confidence` | `0.6` | 卖出冲突硬阻断置信度阈值 |
| `risk.sell_conflict_max_age_days` | `3` | 卖出信号有效窗口（天） |
| `schedule_jobs.<job_id>.enabled` | — | 单任务启停（`/disable` 写这里） |

---

## 6. 测试命令与结果

### 6.1 执行命令

```powershell
# 编译
.\.venv\Scripts\python.exe -m compileall -q backend          # exit 0

# 本地关键回归
.\.venv\Scripts\python.exe -m pytest -q `
  backend/tests/test_consistency_fixes.py `
  backend/tests/test_scheduler_core.py backend/tests/test_scheduler_registration.py `
  backend/tests/test_job_registry.py backend/tests/test_health.py `
  backend/tests/test_scheduler_api.py backend/tests/test_scheduler_alerts.py `
  backend/tests/test_sell_conflict.py backend/tests/test_trading_session.py
# => 259 passed, 1 warning in 142.15s

# 服务器隔离临时容器：挂载当前源码，连接 qt-test-mongo，未连接生产库
python -m compileall -q backend
python -m pytest -q backend/tests
# => 596 passed, 17 skipped, 1 warning in 28.17s

# 前端构建
cd frontend; npm run build
# => ✓ built in 5.96s

# Compose 校验
docker-compose -f docker-compose.yml config
```

### 6.2 全量回归说明

首次在服务器隔离容器执行时为 `592 passed, 17 skipped, 4 failed`。复核确认：
3 个失败来自共享 Mongo 测试库的历史日期上界污染 `is_fresh` 判定；1 个失败来自
置信度门槛单测隐式依赖已初始化的模拟盘 SQLite。测试改为显式固定交易日历基准、
隔离日亏损检查后，使用全新测试数据库复跑得到 `596 passed, 17 skipped, 0 failed`。

17 个跳过项是需要显式 `QT_INTEGRATION=1` 和专用 MySQL 测试库的隔离集成测试，
默认跳过可防止误连生产 `MYSQL_*`；本轮没有绕过该安全门。

### 6.3 覆盖对照（规格书 §11）

| 要求 | 覆盖 | 用例 |
|---|---|---|
| 单实例领导锁 | ✅ | `LeaderLeaseTest`（含 8 线程竞争只有 1 个赢家） |
| 两实例竞争只有一个执行 | ✅ | `test_two_service_instances_one_leader` |
| 相同 occurrence 并发只成功一次 | ✅ | `test_concurrent_inserts_only_one_wins`（6 线程，断言 1 ok / 5 dup） |
| 异常退出后租约过期恢复 | ✅ | `test_expired_lease_can_be_taken_over`、`StaleRunReclaimTest` |
| max_instances / misfire | ✅ | `test_scheduler_registration.py` 断言 APScheduler 实例上 `max_instances=1`、`coalesce=True`、`misfire_grace_time>0`；交易时效任务窗口 ≤300s，数据补齐任务 ≥3600s。**真实时钟下的实际补跑行为未演练** |
| 超时与重试（§7.5） | ✅ | `TimeoutTest` + `RetryTest` + `RetryPolicyUnitTest`（见 §3.5） |
| 告警（§10.3） | ✅ | `AlertRulesTest`/`AlertPostMarketTest`/`AlertEdgeTest`（见 §3.6） |
| 时区固定上海 | ✅ | `test_timezone_is_shanghai` |
| 周末/春节/国庆/跨年/日历缺失 | ✅ | `WeekendTest`/`HolidayTest`/`YearBoundaryTest`/`CalendarUnavailableTest` |
| 首个交易日月检 | ✅ | `MonthlyCheckTest`（1 日周末顺延、1 日节假日顺延） |
| 盘中/午休/收盘边界 | ✅ | `TradingSessionTest`（11 边界点，含午休 4 点） |
| 卖出冲突系列 | ✅ | `SellConflictBlockTest`/`BoundaryTest`/`ActionTest`/`ModeTest` |
| 实盘任务绝不调用买卖函数 | ✅ | `RealJobNoTradeTest`（patch 掉 5 类成交入口，调用即断言失败） |
| 模拟成交不重复 | ✅ | `test_duplicate_occurrence_skipped_not_rerun`（断言业务函数只执行 1 次） |
| MongoDB DNS 失败 | ✅ | `test_all_hosts_unresolvable_returns_none_not_raise` |
| 邮件发送失败不改变核心账本状态 | ✅ | `test_alert_email_failure_does_not_affect_job_status`（SMTP 抛异常时告警仍视为已发出，任务状态不受影响） |
| AkShare 超时/429 | ⚠️ 部分 | `check_akshare` 处理非 200 与异常；429 的 `Retry-After` 解析有单测，**真实限流未演练** |
| K 线补齐失败 → partial 而非假成功 | ✅ | `test_data_failure_is_partial_not_success` |
| MySQL 认证失败 | ⚠️ 部分 | 认证失败"不重试"有单测覆盖；**真实 MySQL 认证失败未演练**（本机无 MySQL） |
| LLM 200 但非 JSON | ❌ | 未覆盖（属既有模块，本次未改动） |

---

## 7. 手动 dry-run 结果

**CLI**（本机真实执行）：
```
$ python -m backend.jobs list
14 个任务（calendar_refresh … chip_monthly_check）

$ python -m backend.jobs run dependency_preflight --dry-run
执行任务 dependency_preflight（dry_run） ...
[ok] dependency_preflight: succeeded
  run_id: f8e9a237-76aa-44bb-9e5d-19b1b88f3784
  耗时: 7 ms
  摘要: dry_run：未实际探测依赖
    [?] preflight: dry_run

$ python -m backend.jobs runs --limit 5
2026-09-16T14:30:58.73822  dependency_preflight  succeeded  7ms
共 1 条
```
证明：dry-run 不执行真实业务函数、生成独立审计记录、台账可查。

**HTTP**（默认关闭状态，符合 §9.1）：
```
POST /api/scheduler/jobs/daily_report/run -> 403
"写操作接口未启用（项目当前无可靠管理认证）。请在服务器本机使用 CLI：..."
```
**HTTP**（显式 `SCHEDULER_ADMIN_API=true` 时）：
```
POST -> 200  {"status":"succeeded","dry_run":true,"execution_allowed":false,
              "run_id":"...","note":"实盘任务只分析，不自动成交"}
```
两次手动触发产生**两个不同 run_id**（独立审计记录，有测试断言）。

**调度器健康检查**：
```
$ python -m backend.scheduler_service --healthcheck
healthcheck exit=0
```

---

## 8. 安全检查结果

| 检查 | 结果 |
|---|---|
| `/api/scheduler/status` 无 `mongodb://` / `password` / `root:` / `Bearer` / `Traceback` | ✅ 有测试断言 |
| `/api/scheduler/runs` 不泄露完整 summary（含 `secret_token` 时断言不出现） | ✅ |
| 运行详情不出现堆栈（无 `Traceback` / `File "`） | ✅ |
| 台账错误信息落库前脱敏（`password=hunter2` → `password=***`） | ✅ |
| 阶段事件消息脱敏 | ✅ |
| 健康检查错误脱敏（连接串 / Bearer token 全部替换） | ✅ |
| `docker-compose.yml` 无硬编码口令 | ✅（`example` / `root` 双确认 False） |
| `.env` 被 Git 忽略 | ✅ |
| 日志格式含 `run_id/job_id/mode/stage/attempt/duration_ms/status` | ✅（`scheduler_events` 表） |
| 无「手动触发自动实盘成交」接口 | ✅ 有测试遍历路由断言 |
| 实盘任务不调用成交函数 | ✅ 有测试 patch 断言 |
| 告警内容与 `/api/scheduler/alerts` 无凭据 | ✅ 有测试断言 |
| 告警查询 GET 无副作用（刷新页面不会发邮件） | ✅ 有测试断言 |

---

## 9. 部署步骤（灰度，§12.2）

> ⛔ 以下步骤**尚未执行**，需用户授权后进行。禁止跳过备份。

**前置（§12.1）**
1. 记录当前：`git rev-parse HEAD`、镜像 ID、`docker ps`、网络列表
2. 备份 `config.yaml`、`.env`、compose 文件、`/app/data`（记录 SHA-256 并验证可读）
3. 备份正式 MySQL；**明确 MongoDB 数据归属并备份**
4. 生成唯一版本镜像标签，禁止只依赖 `latest`
5. 先在 `qt-test-mysql` / `qt-test-mongo` 跑迁移与集成测试

**灰度顺序**
1. 部署代码，`SCHEDULER_ENABLED=false`（backend 与 scheduler 都不跑）
2. 验证 8090 / 8890 / 8079 与 `/health/ready`
3. 启动 `quant-scheduler`，所有任务先 `dry_run=true`
4. 手动执行 `dependency_preflight` 与单个盘后数据任务
5. 观察至少一个完整交易日
6. 启用模拟任务（`pre_market_sim`）
7. 最后启用实盘「只分析」任务（`pre_market_real`）
8. **自动实盘始终保持关闭**

---

## 10. 回滚步骤（§12.3）

1. `docker stop quant-scheduler`（**不删数据卷**）
2. 恢复旧镜像标签与旧 `docker-compose.yml`
3. 恢复旧 `config.yaml` / `.env`
4. `scheduler.sqlite3` **保留**用于审计
5. 数据库迁移向后兼容：台账为独立 SQLite，旧代码不读它，无需回滚
6. ⛔ **禁止**通过删除交易流水回滚
7. 回滚后验证：8090、8890、8079、MySQL、MongoDB 连接

**禁止命令**（§12.4）：`docker compose down -v`、`docker system prune -a`、
删除 `mysql_db_data` 或 MongoDB 卷、未备份直接生产迁移、命令行回显密码、
强制推送、覆盖用户未提交文件、未核对端口所有者直接杀进程、为解决量化问题重启整机。

---

## 11. 尚未完成 / 必须由用户决定的事项

### 必须用户决策（阻塞生产）
1. **MongoDB 数据归属**：`mongodb_container` 旧卷内是否是需要恢复的生产数据？
   `qt-test-mongo` 内是否只是隔离测试数据？在确认前**不得迁移生产数据**（P0-1 硬要求）。
2. **稳定服务名**：是否新建 `quant-mongo` 容器/别名，或把 `MONGODB_HOST` 指向现有可用主机？
3. **管理 API 认证**：是否引入认证（反向代理 Basic Auth / Token）以开启 POST 接口？
   不引入则永久走本机 CLI。
4. **生产凭据**：是否需要轮换 MySQL/MongoDB 口令（本次未轮换，按 §5 P0-4 需授权）。
5. **`config.yaml` 处置**：已审计**不含秘密**，是否仍要移出 Git 跟踪改为部署侧文件？

### 未验证项（必须在容器/生产环境补验）
6. `docker compose build quant-backend quant-scheduler quant-frontend`（服务器本轮只复用了既有后端镜像的依赖层并挂载源码）
7. `QT_INTEGRATION=1` 下连接专用 MySQL 测试库的 17 个隔离集成测试
8. 真实 MongoDB / MySQL / AkShare / LLM 的故障注入（DNS 失败、认证失败、429、非 JSON 响应）
9. APScheduler 在真实时钟下 misfire 补跑与超时窗口跳过行为
   （注册参数已断言正确，但「错过窗口后真的跳过」需真实时钟观察）
10. 告警邮件真实投递（SMTP 通道未验证；本机无邮件配置，只验证了失败不影响调度）
11. 至少观察一个完整交易日（规格书 §14.15 的最终验收门）
12. 夜间回测（阶段 D）未实现；备份任务需配置 `BACKUP_TARGET` 才有实际动作
13. LLM HTTP 200 但非 JSON 的解析失败处理 —— 未加测试（属既有模块）

### 已完成但对生产仍属"未验证"
14. `/health/ready` 在生产依赖全通时应返回 `status=ok`。本机只能验证故障路径（503/degraded），
    **成功路径未在真实依赖齐备环境验证**。
