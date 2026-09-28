# Quant Trader / 192.168.2.37 新会话交接文档

> 更新时间：2026-09-23 20:11（Asia/Shanghai）  
> 用途：供新的 Codex/DeepSeek 会话接手复核、验收和后续开发。  
> 信息来源：本地 Git 仓库、`DELIVERY_REPORT_PHASE2.md`、服务器只读检查和服务器冻结清单。  
> 安全说明：本文不包含任何密码、API Key、连接串或 SSH 凭据。不要把服务器 `.env`、备份 `.env` 或密码指纹对应的明文写入 Git、聊天或日志。

## 1. 新会话首先要知道的结论

1. Quant Trader 是个人使用的 A 股量化辅助终端，提供行情、选股、因子评分、AI 分析、模拟交易、实盘手工记账、回测和定时任务；**不接券商，也不会自动下单**。
2. 生产服务位于 `192.168.2.37`，目前只读核验健康：`readiness=ok`、活动告警 `0`、scheduler leader 有效、API 与 scheduler 数据库目标一致。
3. MongoDB 凭据已经在一次**非计划生产演练路径**中完成有效轮换。不要为了“补一次正式流程”再次轮换。
4. 凭据轮换工具已经完成隔离测试架构改造，报告 §11.22 记录隔离套件连续两次全绿；但这仍需新会话独立复核证据，不能只沿用开发者结论。
   （**2026-09-28 更新**：独立复核已完成并**证伪**该"全绿"为假绿，缺陷修复与负向回归见报告 §11.23；当前可信结果为**隔离汇总 PASS=8 FAIL=0**，DoD-14 已通过。）
5. **不要在生产运行会真实改密的演练/全量套件。** 默认只允许生产只读检查、静态检查和 `CREDTEST_MODE=production --preflight`。任何 `--execute` 都需要用户另行明确批准窗口。
6. `nightly_backtest` 仍默认暂停自动排期。在复权口径、K 线覆盖率、交易日历和一次收盘后人工结果确认完成前，不得放开。
7. 本地 `main` 比 `origin/main` 领先 6 个提交，尚未推送；服务器代码仓库保持 `5e3d7ff`。不要直接 push，先完成本交接文档中的复核计划。
8. `containers-inspect.json` 按用户要求忽略，不纳入本轮代码、文档或 Git 处理范围。

## 2. 项目说明

### 2.1 项目定位

项目名称：Quant Trader。

主要能力：

- A 股全市场扫描和候选池生成；
- 布林线、EMA、KDJ/MACD、RSI/StochRSI、ARBR、Aroon、RSRS、资金流等因子评分；
- TradingAgents-CN 多智能体深度分析及快速单模型巡检；
- LightGBM 交易裁判、仓位/持仓数/置信度/止损止盈等风险约束；
- 模拟账户撮合；
- 实盘成交的人工录入、持仓和流水对账；
- K 线、资金流、筹码、新闻、信号等数据持久化；
- 策略回测、因子 IC、周报和研究台账；
- 盘前、盘中、盘后、备份、报告、清理等定时任务。

核心限制：

- 所有买卖建议由用户自行在券商 App 执行；
- 实盘数据完全依赖人工成交记录；
- AI、因子和回测结果只用于辅助，不构成投资建议；
- 管理写接口因缺少可靠认证机制而默认关闭，健康检查应显示 `admin_auth=ok / 管理写接口已关闭`。

### 2.2 技术架构

```text
浏览器
  │
  ├─ :8090 → quant-frontend / nginx / Vue 3 / ECharts
  │              │
  │              └─ API → :8890 → quant-backend / FastAPI
  │
  ├─ quant-scheduler / APScheduler 独立单实例
  ├─ :8079 → quant-akshare-api / 行情代理、限流、缓存、熔断、换源
  ├─ SQLite data/quant.db / 模拟账户、订单、信号、净值
  ├─ MySQL home / 实盘 holdings、transactions、account_summary、daily_profit_loss
  ├─ MongoDB quant_trader / 配置、K线、指标、日志、回测、研究结果
  └─ TradingAgents-CN / 外部目录挂载，多智能体分析
```

生产 Quant 容器：

| 容器 | 作用 | 对外端口 |
|---|---|---:|
| `quant-frontend` | 前端/nginx | `8090` |
| `quant-backend` | FastAPI | 宿主 `8890` → 容器 `8888` |
| `quant-scheduler` | 独立调度进程 | 无 |
| `quant-akshare-api` | 行情代理 | `8079` |
| `quant-mongo` | MongoDB 7 | 仅 Docker 网络 |
| `mysql` | MySQL 8.0.46，共用 `home` 库 | `192.168.2.37:3306` |

数据归属：

| 存储 | 主要数据 |
|---|---|
| SQLite `data/quant.db` | 模拟账户、订单、信号、净值、scheduler/研究本地台账的一部分 |
| MySQL `home` | 实盘持仓、成交、账户汇总、每日盈亏 |
| MongoDB `quant_trader` | 用户配置、API Key、`daily_bars`、`daily_metrics`、选股、回测、因子研究、价格提醒、分析日志 |

### 2.3 定时任务

当前代码默认排期：

| 时间 | 任务 | 备注 |
|---|---|---|
| 07:30 每日 | `calendar_refresh` | 刷新交易日历 |
| 08:20 每日 | `dependency_preflight` | 依赖预检 |
| 08:40 交易日 | `pre_market_sim` | 盘前模拟分析 |
| 09:00 交易日 | `pre_market_real` | 盘前实盘分析，仅分析不成交 |
| 09:30–11:30 每 5 分钟 | `intraday_sync_am` | 上午价格同步 |
| 13:00–15:00 每 5 分钟 | `intraday_sync_pm` | 下午价格同步 |
| 15:05 交易日 | `close_price_sync` | 收盘价同步 |
| 15:15 交易日 | `post_market_core` | 盘后核心结算 |
| 15:25 交易日 | `post_market_data` | 盘后数据汇集 |
| 16:20 交易日 | `signal_review` | 信号复盘 |
| 16:30 交易日 | `portfolio_review` | 组合相关性复盘 |
| 17:00 每日 | `daily_report` | 当日汇总 |
| 02:00 每日 | `backup_verify` | 备份与校验 |
| 02:10 每日检查 | `nightly_backtest` | **默认暂停自动排期** |
| 周六 09:00 | `weekly_report` | JSON + Markdown，不自动发送 |
| 03:30 每日 | `retention_maintenance` | 报告和台账保留清理 |

`nightly_backtest` 仍可手动调用，但不得直接恢复自动排期。代码中的默认暂停项为：

```python
DEFAULT_PAUSED_JOBS = ("nightly_backtest",)
```

## 3. 服务器信息

### 3.1 主机

| 项 | 当前值 |
|---|---|
| 地址 | `192.168.2.37` |
| hostname | `wzc-Server` |
| 系统 | Ubuntu 26.04 LTS |
| 内核 | Linux 7.0.0-30-generic x86_64 |
| 时区 | Asia/Shanghai |
| 主板/型号 | JGINYUE X99-8D4/2.5G Server |
| CPU | Intel Xeon E5-2682 v4 @ 2.50 GHz，64 logical CPUs |
| 内存 | 61 GiB，总体可用约 54 GiB（2026-09-23 只读快照） |
| Swap | 8 GiB，基本未使用 |
| 根盘 | ext4，937 GiB；已用 125 GiB；可用 766 GiB；使用率 14% |
| Docker | Server 29.1.3 |
| systemd failed units | 0 |
| 采样时 uptime | 约 4 周 |

### 3.2 服务器上的主要服务

| 服务 | 容器/进程 | 地址或端口 | 用途 |
|---|---|---|---|
| Quant Trader 前端 | `quant-frontend` | `http://192.168.2.37:8090` | 量化终端 UI |
| Quant Trader API | `quant-backend` | `http://192.168.2.37:8890` | FastAPI、健康检查、业务 API |
| Quant 行情代理 | `quant-akshare-api` | `http://192.168.2.37:8079` | AkShare 代理、缓存、熔断 |
| Quant scheduler | `quant-scheduler` | 无外部端口 | 定时任务、leader、告警 |
| Home Assistant | `homeassistant` | `8123` | 家庭自动化 |
| 家庭语音服务 | `family-agent`、`voice-ws` 等 | `8788`、`8790` | 家庭语音助手与控制桥 |
| Immich | `immich_server` 等 | `2283` | 相册与机器学习服务 |
| Homepage | `homepage` | `3000` | 服务导航页 |
| SearXNG | `searxng` | `8888` | 聚合搜索 |
| Portainer | `portainer` | `9000`、`9443` | Docker 管理 |
| MinIO | `minio` | `7000`、`7001` | 对象存储及控制台 |
| MySQL | `mysql` | `3306`（绑定 LAN 地址） | Quant 等服务的数据存储 |
| IT-Tools | `it-tools` | `5600` | 工具页 |
| DSH Web | Node 进程 | `127.0.0.1:3080` | 仅本机监听 |

此外存在隔离测试容器：

- `qt-credtest-mongo`
- `qt-credtest-backend`
- `qt-credtest-scheduler`
- 独立网络 `qt-credtest-net`
- 独立卷 `qt-credtest-data`

这些容器只能用于凭据轮换隔离测试，禁止连接或挂载生产 MongoDB、生产卷、生产 `.env` 或生产应用容器。

### 3.3 关键服务器路径

| 路径 | 用途 |
|---|---|
| `/home/wzc/code/quant-trader` | 生产服务器 Git 工作树 |
| `/home/wzc/code/quant-trader/.env` | 生产环境变量，包含秘密，禁止输出/提交 |
| `/home/wzc/code/quant-trader/data` | SQLite 和项目数据目录 |
| `/home/wzc/data/TradingAgents-CN` | TradingAgents-CN 挂载目录 |
| `/home/wzc/backups/phase2-deploy-20260917-085225` | Phase 2 部署证据、冻结脚本、回滚资料 |
| `/home/wzc/backups/credtest` | 凭据轮换隔离环境及测试脚本 |
| `/home/wzc/backups/mongo-recovery-procedure.md` | MongoDB 紧急恢复流程 |

严禁未经明确授权删除上述备份目录、旧卷、历史容器或生产演练证据。

## 4. 当前生产状态快照

采样时间：2026-09-23 20:11 +08:00。

```text
readiness.status = ok
critical_failed = []
non_critical_failed = []
active_alert_count = 0
running_runs = 0
leader.active = True
target_consistency.consistent = True
code_version = d3f98c0
```

关键依赖均通过：配置、SQLite、MySQL、MongoDB、AkShare、管理接口关闭状态、环境目标和 API/scheduler 目标一致性。

生产容器关键时间：

| 容器 | Created/Started 证据 |
|---|---|
| `quant-backend` | Created `2026-09-21T05:04:07Z`；Started `05:04:09Z` |
| `quant-scheduler` | Created `2026-09-21T05:04:07Z`；Started `05:04:09Z` |
| `quant-mongo` | 当前 Started `2026-09-20T07:58:20Z` |
| `quant-frontend` | Started `2026-09-17T01:02:56Z` |
| `quant-akshare-api` | Started `2026-09-17T01:02:45Z` |

MongoDB 凭据只记录非秘密核验结果：生产 `.env`、backend、scheduler 的密码指纹一致，最后已知前 12 位为 `f08cdf9c2415`。不得根据指纹尝试推导、展示或传播密码。

## 5. Git 与部署状态

### 5.1 本地开发仓库

路径：`D:\project\quant-trader`

```text
branch: main
HEAD: 6a1aed5
origin/main: 5e3d7ff
状态: main ahead 6
```

领先的 6 个提交：

```text
6a1aed5 docs(phase2): 运行目录架构补完，隔离套件首次全绿（§11.22）
a3959cb docs(phase2): 第七轮复核——真实 argv 泄露与未申报生产演练（§11.21）
cadd9f8 docs(phase2): 隔离化改造 + 更正三处历史失实结论（§11.20）
9559fd8 docs(phase2): 补正缺陷(1)并未真正修复（§11.19）
6c43468 docs(phase2): 修正 §11.18.5 中 run_all_checks.sh 的大小
7d1748f docs(phase2): 记录第四轮复核的 6 个缺陷与修复（§11.18）
```

当前不要 push。先核对这 6 个提交是否均为文档变更、§11.18–§11.22 是否互相注明历史结论/作废关系，以及当前数字是否来自相同一次实测。

### 5.2 服务器仓库

```text
path: /home/wzc/code/quant-trader
branch: main
HEAD/origin: 5e3d7ff
working tree: clean
```

API 报告的 `code_version=d3f98c0` 是当前运行时版本标识；服务器 Git HEAD 为后续文档提交 `5e3d7ff`。复核时不要把两者简单当作“代码不一致”，应比较 `d3f98c0..5e3d7ff` 是否只涉及测试/报告或不影响运行时代码。

## 6. Phase 2 与凭据轮换工作的真实状态

### 6.1 已完成的业务改造

- 独立 scheduler 服务、单实例 leader、任务台账、heartbeat、幂等 occurrence key；
- API 与 scheduler 运行目标一致性检查；
- MySQL/MongoDB 依赖健康检查和 critical 告警；
- MySQL 失败时任务状态正确落为 `failed`；
- 研究接口、夜间回测、周报、资源门和保留清理；
- 回测 benchmark、超额收益、交易日历缺口率、降级标记和数据质量门；
- CLI 参数组合校验；
- 管理写接口默认关闭；
- `nightly_backtest` 默认暂停。

历史记录中最后一次完整后端回归为容器 `941 passed, 23 skipped, 0 failed`、本机 `877 passed, 0 failed`。这是历史证据，不得当作 2026-09-23 的重新实测结果；如代码发生变化，应重新收集当次输出。

### 6.2 凭据轮换事故与重要教训

此前发生过多次生产中断或越界，均已写入 `DELIVERY_REPORT_PHASE2.md`。新会话必须保留这些事实：

- 故障注入点不可达但测试假绿；
- `.env.next` 因 heredoc 覆盖 stdin 生成空密码；
- 回滚 trap、显式 `exit`、未绑定变量等问题导致回滚失效；
- 密码曾进入 mongosh、shell 包装层、sed 或 Docker CLI argv；
- 扫描器覆盖窗口不足、静态关键字、陈旧状态指针造成错误结论；
- 未设置隔离模式时曾回落生产目标；
- 隔离构建曾读取生产 `.env`；
- 2026-09-21 13:04 曾在生产执行未申报 `--drill`，并重建 backend/scheduler；
- `/tmp` 与生产/隔离 `.env` 不同文件系统，跨文件系统 `os.replace()` 会报 `EXDEV`，导致晚期注入点不可达。

因此现行安全原则是：

1. 模式必须显式声明为 `production` 或 `isolation`；
2. 生产模式禁止 `--drill` 和 `FAULT_AT`；
3. 隔离模式禁止 `--execute`；
4. 混合生产/隔离目标、路径别名、容器别名一律退出码 2；
5. `SCRIPT_DIR`、`ARTIFACT_DIR`、`LOCK_PATH` 分离；
6. `ARTIFACT_DIR` 必须与目标 `.env` 同文件系统；
7. 所有秘密只经 stdin 或权限 600 的专用 env-file，不得进入 argv；
8. 不允许 `pkill -f`、`killall` 或未登记 PID 的清理；
9. 前台/后台 wrapper 生命周期分别验证，不能放宽 `BG_UNVERIFIED`；
10. 测试不得删除历史审计证据。

### 6.3 当前冻结脚本

生产冻结目录：`/home/wzc/backups/phase2-deploy-20260917-085225`。

当前 `FREEZE.sha256`：

- 生成时间：2026-09-23 14:33:39 +08:00；
- **20 个受控文件**；
- 文件共有 26 个物理行，其中包含 6 行注释/空行；不能把 `wc -l=26` 报成 26 个冻结文件。

20 个受控文件包括：

```text
credtest_targets.sh
credtest_dirs.sh
roster_util.sh
rotate_mongo_password.sh
run_rotation.sh
ROLLBACK.sh
verify_freeze.sh
check_freeze.py
make_freeze.py
make_env_next.py
test_harness.sh
test_env_next.sh
scan_secrets.sh
fault_injection.sh
exception_exit.sh
run_all_checks.sh
make_credtest_envfile.sh
test_argv_leak.sh
entry_guard_tests.sh
sig_driver.py
```

服务器冻结目录内有多份权限为 600 的 `.env` 备份。这些是恢复资料，也包含秘密。DoD-14 正式确认前不要删除；确认后应由用户决定保留、加密归档或删除，不能擅自处理。

### 6.4 隔离套件最新结果（⚠️ 本节为 2026-09-23 历史快照，已被后续复核作废）

> **2026-09-28 更正**：下列"全绿"经两轮独立复现证伪为**假绿**
> （`exception_exit.sh` fail-open 逃逸等，详见交付报告 **§11.23**）。
> 修复后的最新可信结果（2026-09-28，日志
> `/home/wzc/backups/credtest/.suite-review-20260928-104318.log`）为：
> **隔离汇总 PASS=8 FAIL=0**（含新增"7-负向failgate PASS=21 FAIL=0"），
> 且已建立独立的 `ISOLATION_FREEZE.sha256` 测试资产冻结（28 项）。
> 以下原文保留仅为历史记录。

开发者报告 §11.22：隔离套件连续两次全绿：

```text
入口护栏              PASS=23 FAIL=0
argv 泄露回归         PASS=3 FAIL=0
12 点故障注入         PASS=60 FAIL=0，12/12 真实触发
异常退出               SIGTERM/SIGINT/SIGKILL 通过
扫描器 foreground      PASS
扫描器 background-wrapper PASS
四方一致总闸           PASS
ARTIFACT_DIR 无残留    PASS
隔离汇总               PASS=7 FAIL=0
```

这些结果尚需新会话独立核对日志和脚本；不要只阅读汇总文字。

### 6.5 必须保留的生产证据

当前生产冻结目录仍有：

```text
cred-rotation-20260921-130404/
phase=ROLLED_BACK
mode=--drill
started_at=2026-09-21T13:04:04+08:00
exit_code=1
```

`.env.bak` 与 `.env.next` 已不在该目录，相关 PID 已结束，但 `state` 和 `ROLLBACK.sh` 是未申报生产演练的审计证据。未经用户明确批准不得删除、覆盖或移动。

## 7. 已知未完成事项

### P0：独立复核 §11.22

- 核对模式解析能区分未设置与显式空值；
- 核对生产模式确实拒绝 `--drill`/`FAULT_AT`，隔离模式拒绝 `--execute`；
- 核对所有脚本统一使用 `SCRIPT_DIR`、`ARTIFACT_DIR`、`LOCK_PATH`；
- 核对 `ARTIFACT_DIR` 与 `.env` 设备号硬门；
- 核对 roster 的 PID、PGID、路径、RUN_ID、启动时间和环境归属；
- 核对 SIGINT Python 驱动器确实向独立进程组发信号并完成回滚；
- 核对扫描器 foreground/background-wrapper 的生命周期契约及唯一 token；
- 核对不存在全局 `pkill`、`killall`、跨运行目录通配删除；
- 核对 argv 正反对照和连续 10 次零命中证据；
- 核对隔离套件运行前后生产容器 CreatedAt、生产凭据指纹和生产卷均未变化。

### P0：DoD-14 完整交易日验收

DoD-14 的观察起点必须从最后一次生产演练恢复并完成健康确认后计算，即不早于 2026-09-21 13:04。

到 2026-09-23 已经过至少一个完整交易日，但**不能只按时间推定通过**。应只读检查至少 2026-09-22 的：

- 盘前模拟/实盘任务是否按交易日执行；
- 盘中两个时段每 5 分钟任务是否无 `failed/partial` 异常；
- 收盘价、盘后核心、盘后数据、信号复盘、组合复盘是否完成；
- `daily_report` 是否准确；
- scheduler leader 是否始终单实例；
- `running` 僵尸任务数是否为 0；
- critical 告警是否为 0，是否存在被自动清除但需要解释的历史告警；
- API/scheduler 目标一致性和依赖健康是否持续正常；
- backend/scheduler 容器是否没有再次重建。

只有这些证据完整，DoD-14 才能标记通过。

### P1：夜间回测恢复条件

继续保持 `nightly_backtest` 自动排期暂停。恢复前必须重新核验：

- K 线覆盖率；
- 复权口径是否被明确标注；
- 可信交易日历是否为主分母；
- benchmark 与交易日历交叉校验；
- 缺口率、降级状态、benchmark 收益和超额收益；
- 收盘后手动运行一次，结果不能为不可信的 `partial`。

此前记录“285 个标的中只有 3 个覆盖至少 250 根 K 线、复权口径 unknown”属于历史风险提示，必须重新查询后才能作为当前事实。

### P1：脚本可维护性

当前凭据轮换脚本主要位于服务器备份目录，不在生产 Git 工作树中。后续应决定是否：

- 将不含秘密的通用脚本纳入仓库 `ops/credential-rotation/`；或
- 生成受版本控制的发布包清单与签名，并继续在备份目录执行。

无论选择哪种方式，都不得把 `.env`、`.env.bak`、`.env.next` 或实际凭据提交到 Git。

## 8. 新会话建议执行计划

### 阶段 A：只读建立基线

1. 查看本地和服务器 Git 状态、HEAD、ahead/behind；
2. 读取 `DELIVERY_REPORT_PHASE2.md` §11.18–§11.22；
3. 读取当前 `FREEZE.sha256`，按受控记录数统计为 20；
4. 对生产执行只读健康检查、scheduler 状态、容器 CreatedAt、三方凭据指纹；
5. 确认生产演练证据目录仍存在；
6. 确认 `nightly_backtest` 仍未进入自动排期；
7. 不读取或输出任何明文密码。

### 阶段 B：静态审查隔离工具

重点文件：

```text
credtest_targets.sh
credtest_dirs.sh
roster_util.sh
rotate_mongo_password.sh
run_rotation.sh
ROLLBACK.sh
scan_secrets.sh
fault_injection.sh
exception_exit.sh
run_all_checks.sh
make_credtest_envfile.sh
test_argv_leak.sh
entry_guard_tests.sh
sig_driver.py
run_isolation_suite.sh（隔离目录）
```

静态门至少包括：

```text
无 pkill / killall
无 -e/--env MONGODB_PASSWORD=<值>
无密码进入 shell/python/mongosh argv
无生产路径硬编码进入隔离执行分支
无未限定到 ARTIFACT_DIR 的通配删除
无把后台未完成解释为通过的分支
无吞掉清理、锁、回滚失败的 || true
```

### 阶段 C：隔离复验

在确认所有目标均为 `qt-credtest-*`、网络为 `qt-credtest-net`、卷为 `qt-credtest-data` 后，才可运行隔离套件。

要求：

- 串行运行；
- 使用唯一 RUN_ID/ARTIFACT_DIR；
- 记录每个测试的原始退出码和日志摘要；
- 前台和后台-wrapper 扫描均通过；
- 故障注入每个点必须证明真的触发；
- 结束后无本轮产物、无存活子进程；
- 生产容器 CreatedAt、生产 `.env` 哈希/指纹、生产卷和网络均未变化。

### 阶段 D：DoD-14 只读验收

读取 2026-09-22 完整交易日的调度台账、告警台账和日报，形成独立验收表。不得通过重跑生产任务“补齐”历史证据。

### 阶段 E：决定 Git 提交和推送

只有在以下条件同时满足后，才考虑 push：

- §11.22 证据独立复核通过；
- DoD-14 通过或在报告中明确保持未通过；
- 所有历史错误数字和失实结论均有“作废/更正”标识；
- 本地 6 个提交内容符合预期；
- 工作树除本交接文档外无未知修改；
- 没有秘密、运行产物、`containers-inspect.json` 或服务器快照进入提交；
- 用户明确要求提交并推送。

如只推送文档提交，不需要重建或重启生产容器。

## 9. 严禁事项

- 不得在生产运行 `--drill`、`FAULT_AT` 或异常退出测试；
- 不得未经单独批准运行生产 `--execute`；
- 不得为了让测试变绿而放宽 `BG_UNVERIFIED`、删除断言或把失败改成 skip；
- 不得使用 `pkill -f`、`killall` 或模糊 PID 模式；
- 不得删除 `cred-rotation-20260921-130404`；
- 不得删除 MongoDB 旧卷、生产数据卷或历史容器；
- 不得打印 `.env`、连接串或密码；
- 不得在报告里用历史测试数字冒充当次实测；
- 不得恢复 `nightly_backtest` 自动排期；
- 不得处理 `containers-inspect.json`；
- 不得在未复核前 push 本地 6 个领先提交。

## 10. 建议给新会话的首条指令

可以把下面内容直接交给新会话：

```text
请阅读 SESSION_HANDOFF_2026-09-23.md 和 DELIVERY_REPORT_PHASE2.md 的
§11.18–§11.22。先只读复核本地 Git、服务器健康、冻结清单和
2026-09-21 生产演练证据，不要执行生产轮换、演练、重建或清理。

随后代码级审查凭据轮换隔离架构，重点验证模式矩阵、
SCRIPT_DIR/ARTIFACT_DIR/LOCK_PATH、roster PID/PGID 归属、SIGINT 驱动、
foreground/background-wrapper 扫描生命周期以及秘密不进入 argv。

隔离复验只能针对 qt-credtest-* 容器、qt-credtest-net 和
qt-credtest-data。最后只读验收 2026-09-22 完整交易日的 DoD-14。
发现问题先报告，不要推送；containers-inspect.json 忽略。
```

## 11. 主要参考文件

- `README.md`：项目功能、架构和使用说明；
- `DELIVERY_REPORT_PHASE2.md`：Phase 2 全过程及 §11.18–§11.22 更正记录；
- `backend/scheduler_service.py`：排期、leader、CLI 和默认暂停任务；
- `backend/job_defs.py`：任务实现与任务元数据；
- `backend/scheduler_store.py`：运行台账、状态、heartbeat；
- `backend/health.py`：readiness 与依赖检查；
- `backend/environment.py`：生产/测试环境和目标一致性；
- `backend/research/backtest.py`：回测和质量门；
- `docker-compose.yml`、`docker-compose.override.yml`：生产容器定义；
- 服务器 `/home/wzc/backups/phase2-deploy-20260917-085225/FREEZE.sha256`：当前冻结清单；
- 服务器 `/home/wzc/backups/mongo-recovery-procedure.md`：紧急恢复程序。

