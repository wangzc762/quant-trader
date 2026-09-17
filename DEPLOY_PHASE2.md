# 第二阶段：部署、灰度与回滚手册

> 依据：`QUANT_TRADER_PHASE2_PRODUCTION_HARDENING_SPEC.md` §12 / §13
> 目标服务器：`wzc@192.168.2.37`，项目目录 `/home/wzc/code/quant-trader`
> **本手册尚未执行。** 所有步骤都需要用户明确授权后才能在生产上运行。

---

## 0. 硬性门禁（任一不满足即停止部署）

| # | 条件 | 当前状态 |
|---|---|---|
| 1 | 用户已选择 MongoDB 方案（A/B/C/D） | ⛔ **未决定** |
| 2 | 生产 MongoDB 有可验证备份 | ⛔ 未做 |
| 3 | `origin/main` 指向预期提交 | ✅ 可核验 |
| 4 | 服务器工作树干净、无用户未提交改动 | ⛔ 未核验 |
| 5 | `.env` 必填变量齐全且**不含测试主机名** | ⛔ 未核验 |
| 6 | Compose 展开配置通过秘密扫描 | ✅ 本地已验证 |
| 7 | 新镜像构建与全套测试通过 | ⛔ 无 Docker daemon |
| 8 | 回滚镜像标签与旧 Compose 已保存 | ⛔ 未做 |
| 9 | 用户明确授权本次部署窗口 | ⛔ **未授权** |

**结论：当前不具备生产部署条件。** 第 1、2、4、5、7、8、9 项未完成。

---

## 1. 部署前准备

```bash
# 1.1 记录基线（务必先存证）
cd /home/wzc/code/quant-trader
git rev-parse HEAD | tee /tmp/qt-deploy-before-commit.txt
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}' | tee /tmp/qt-containers-before.txt
docker images --format '{{.Repository}}:{{.Tag}}\t{{.ID}}' | tee /tmp/qt-images-before.txt
docker network ls | tee /tmp/qt-networks-before.txt
docker volume ls | tee /tmp/qt-volumes-before.txt

# 1.2 备份配置与数据
tar czf /home/wzc/backups/quant-config-$(date +%Y%m%d-%H%M%S).tgz \
    config.yaml .env docker-compose.yml docker-compose.override.yml 2>/dev/null
tar czf /home/wzc/backups/quant-data-$(date +%Y%m%d-%H%M%S).tgz -C /home/wzc/code/quant-trader data
sha256sum /home/wzc/backups/quant-*.tgz | tee /tmp/qt-backup-sha256.txt

# 1.3 备份正式 MySQL（不删卷、不 drop 库）
docker exec mysql sh -c 'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers home' \
    > /home/wzc/backups/mysql-home-$(date +%Y%m%d-%H%M%S).sql
# 验证可读：文件非空且能解析出 CREATE TABLE
grep -c 'CREATE TABLE' /home/wzc/backups/mysql-home-*.sql

# 1.4 备份 MongoDB —— 仅在用户已决定方案后执行（见 §2）
```

**禁止**：`docker compose down -v`、`docker system prune -a`、删除 `mysql_db_data`
或任何 MongoDB 卷、未备份直接迁移。

---

## 2. MongoDB 数据归属（P0，必须先决策）

先跑只读审计：

```bash
python3 scripts/audit_mongodb_provenance.py --output data/audit/
```

报告为 `status: decision_required`，用户需在方案 A/B/C/D 中明确选择（规格书 §5.2）。
**在决策前不得**：启动 `mongodb_container`、改动生产连接、运行 `quant-scheduler`。

若选 A 或 C，严格按规格书 §5.3 的 10 步执行（卷级备份 → 从副本起临时实例 →
只读清点 → 差异报告 → 二次确认 → 才恢复生产）。关键点：

- 临时实例**不发布宿主机端口**，只加入专用临时网络；
- 禁止对原卷首次试启动，禁止 `mongod --repair`；
- 原卷与备份至少保留到完整交易日验收结束。

---

---

## 2.5 环境防串库与数据一致性（规格书 §8.2 / §8.3）

### 2.5.1 部署前必须配置 `APP_ENV`

Compose 默认按 `production` 注入（漏配比误配更危险）。生产 `.env` 必须包含：

```env
APP_ENV=production
MONGODB_HOST=quant-mongo          # 必须显式配置，代码默认值不算「已配置」
MONGODB_HOST_STRICT=true
MONGODB_REQUIRED=true
MYSQL_HOST=mysql
```

`APP_ENV=production` 时的硬规则：

- 主机名含 `test`/`staging`/`sandbox`/`dev` → **readiness 失败（503）**；
- 未显式配置 `MONGODB_HOST` / `MYSQL_HOST` → readiness 失败（默认候选名不算配置）。

`APP_ENV=test` 时：

- `MONGODB_DATABASE` / `MYSQL_DATABASE` 必须含 `test` 标记，否则拒绝运行。

验证：

```bash
curl -s http://192.168.2.37:8890/health/ready | python3 -m json.tool
# 期望 status=ok；若 critical_failed 含 environment，说明环境配置违规

curl -s http://192.168.2.37:8890/api/scheduler/status \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print(json.dumps(d['environment'],ensure_ascii=False,indent=2));print(d['target_consistency'])"
```

`target_consistency.consistent` 必须是 `true`：

- `false` → API 与 scheduler 连了不同的存储目标，**停止部署**；
- `null` → 只有一方记录过（例如 scheduler 还没启动），稍后再看。

### 2.5.2 数据一致性快照（部署前后各取一次）

```bash
# 部署前
python3 scripts/data_consistency_snapshot.py take --label pre-deploy

# 部署并观察后
python3 scripts/data_consistency_snapshot.py take --label post-deploy

# 比对（自动挑最新两个，或显式指定）
BEFORE=$(ls -t data/audit/snapshots/snapshot-pre-deploy-*.json | head -1)
AFTER=$(ls -t data/audit/snapshots/snapshot-post-deploy-*.json | head -1)
python3 scripts/data_consistency_snapshot.py compare --before "$BEFORE" --after "$AFTER"
```

判读规则（§8.3）：

- **关键集合/表由非零归零 → 立即回滚**（工具会明确告警）；
- 目标指纹变化 → 部署前后连的不是同一个目标，立即回滚；
- 其它数量差异**不能直接判定成功或失败**，必须结合迁移窗口内的新增数据解释。

关键集合（以代码实际引用为准）：`user_config`、`screening_results`、`analysis_runs`、
`news`、`metrics`、`bar_cache`；关键表：`holdings`、`transactions`、
`account_summary`、`daily_profit_loss`、`trade_idempotency`。

---

## 3. 构建不可变镜像
```bash
cd /home/wzc/code/quant-trader
git fetch origin
git log --oneline -1 origin/main          # 确认提交号
COMMIT=$(git rev-parse --short origin/main)
git checkout origin/main

# 带提交号的不可变标签，禁止只依赖 latest
export QT_TAG="phase2-${COMMIT}"
# 关键：把提交号注入镜像。容器里没有 .git 也没有 git 命令，
# 不注入的话运行台账/周报/回测的「代码版本」会全是 unknown（§12.3 要求正确）。
export QT_CODE_VERSION="${COMMIT}"
docker compose build quant-backend quant-scheduler quant-frontend

# 验证版本已进镜像
docker run --rm --entrypoint cat quant-trader-quant-backend:latest /app/CODE_VERSION

docker tag quant-trader-quant-backend:latest   quant-trader-quant-backend:${QT_TAG}
docker tag quant-trader-quant-scheduler:latest quant-trader-quant-scheduler:${QT_TAG}
docker tag quant-trader-quant-frontend:latest  quant-trader-quant-frontend:${QT_TAG}

# 配置校验（不应输出任何密码）
docker compose config --quiet && echo "compose config OK"
docker compose config | grep -Ei 'password|token|secret' || echo "无秘密泄露"
```

---

## 4. 数据库迁移

调度台账（SQLite）迁移**由应用自动完成**，幂等：

```bash
python3 -c "from backend import scheduler_store as s; s.init_db(); print('ledger v', s.schema_version())"
python3 -c "from backend.research import store as r; r.ensure_schema(); print('research ready')"
```

MySQL 迁移（若有）先在**隔离测试库**验证：

```bash
export QT_INTEGRATION=1
export QT_MYSQL_TEST_HOST=qt-test-mysql QT_MYSQL_TEST_PORT=3306
export QT_MYSQL_TEST_USER=root QT_MYSQL_TEST_PASSWORD=***
export QT_MYSQL_TEST_DATABASE=qt_test_home
python3 scripts/prepare_mysql_integration_db.py --recreate
python3 scripts/run_mysql_integration_tests.py         # 期望 17 passed
```

---

## 5. 灰度顺序（规格书 §12.2）

```bash
# 5.1 只更新后端，保持调度关闭
docker compose up -d --no-deps quant-backend
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.2.37:8890/health/live    # 期望 200
curl -s http://192.168.2.37:8890/health/ready | python3 -m json.tool             # 期望 status=ok

# 5.2 核对脱敏目标主机（API 与 scheduler 必须一致）
curl -s http://192.168.2.37:8890/api/scheduler/status \
  | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['dependencies'], d['execution_policy'])"

# 5.3 更新前端，验证任务中心只读可用
docker compose up -d --no-deps quant-frontend

# 5.4 最后启动调度器：先只验证领导租约与心跳，业务任务保持禁用
docker compose up -d --no-deps quant-scheduler

# ⚠️ 必查项：确认 scheduler 容器跑的是调度服务，而不是第二个 API 服务。
# backend 与 scheduler 共用同一镜像，镜像 CMD 是 uvicorn backend.main:app；
# compose 靠 command: 覆盖成 backend.scheduler_service。
# 若该 command 丢失，容器会静默变成额外 API 服务（实测确认过）。
docker inspect quant-scheduler --format '{{json .Config.Cmd}}'
# 期望: ["python","-m","backend.scheduler_service"]
# 若显示 uvicorn ... → 立即停下，修正 compose 后重建

docker logs quant-scheduler 2>&1 | grep -E "领导权|任务数"
# 期望: 已获得调度领导权: owner=... / 调度服务已启动：... 任务数=17

docker exec quant-scheduler python -m backend.scheduler_service --healthcheck

# 5.5 手动 dry-run 依赖预检
docker exec quant-scheduler python -m backend.jobs run dependency_preflight --dry-run
docker exec quant-scheduler python -m backend.jobs runs --limit 5
```

**禁止** `docker compose down` 重建整个项目 —— 只重建本次需要的量化服务，
不触碰 MySQL / MongoDB 与其他家庭服务。

启用任务顺序：数据任务 → 分析任务。
`pre_market_real` 始终**只分析不成交**（`execution_allowed=false`）。

---

## 6. 上线验收（§12.3）

- [ ] API 与 scheduler 只有一个领导实例执行任务
- [ ] 盘中 5 分钟任务每个时间片有独立 occurrence key
- [ ] 重启后不重复执行已完成 occurrence
- [ ] API 能读到 scheduler 写入的运行与告警状态
- [ ] `/health/ready` 生产依赖全通（`status=ok`）
- [ ] 任务中心下次执行时间准确
- [ ] 数据不可信时实盘建议数量为 0
- [ ] 卖出冲突时最终建议数量为 0
- [ ] 无任何自动成交调用（`grep -r "trade_buy\|trade_sell" backend/job_defs.py` 无调度侧调用）
- [ ] 日报/周报/回测的提交号与策略版本正确
- [ ] 服务器与其他家庭服务（HA / Immich / 语音）资源无异常
- [ ] **连续观察至少一个完整交易日**

---

## 7. 回滚（规格书 §13）

### 7.1 触发条件

- 关键集合数量异常或查询为空；
- readiness 持续失败；
- 出现重复任务执行；
- CPU/内存/磁盘影响其他服务；
- 实盘建议绕过安全归零；
- 管理 API 无认证可访问；
- 新版本产生无法解释的数据写入。

### 7.2 回滚步骤

```bash
# 1) 先停调度器，阻止继续产生副作用（不动数据卷）
docker stop quant-scheduler

# 2) 保留证据：台账、日志、报告、数据库快照
cp -a /home/wzc/code/quant-trader/data/scheduler.sqlite3 \
      /home/wzc/backups/scheduler-$(date +%Y%m%d-%H%M%S).sqlite3
docker logs quant-scheduler > /home/wzc/backups/scheduler-logs-$(date +%Y%m%d-%H%M%S).log 2>&1

# 3) 恢复上一版镜像与 Compose
git checkout <上一个已验证提交>
docker compose up -d --no-deps quant-backend quant-frontend
# scheduler 保持停止，直到确认旧版本行为正常

# 4) 恢复旧配置
tar xzf /home/wzc/backups/quant-config-<时间戳>.tgz -C /home/wzc/code/quant-trader

# 5) 验证
curl -s -o /dev/null -w '8090=%{http_code}\n' http://192.168.2.37:8090/
curl -s -o /dev/null -w '8890=%{http_code}\n' http://192.168.2.37:8890/health/live
curl -s -o /dev/null -w '8079=%{http_code}\n' http://192.168.2.37:8079/health
docker exec mysql mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -e 'SELECT COUNT(*) FROM home.transactions'
```

**禁止**：删除交易流水、清空数据库、删除整个 `data` 目录、覆盖旧卷来完成"回滚"。
**不删除**：调度台账（保留审计）、MySQL / MongoDB 卷。
**不临场执行** `mongod --repair`；MongoDB 恢复只按预先验证过的方案操作。

### 7.3 台账回滚说明

| 迁移 | 回滚方式 |
|---|---|
| `20260916_01_scheduler_ledger.sql`（v1→v2） | 保留即可；旧代码不读这些表 |
| `20260916_02_research_ledger.sql`（v2→v3） | `DROP TABLE weekly_reports / strategy_versions / backtest_runs` + `DELETE FROM schema_version WHERE version=3`（⚠️ 用 DELETE，version 是主键，UPDATE 会撞键） |

报告文件（`data/reports/`）与回滚无关，始终保留。

---

## 8. 管理 API 启用流程（§7）

**默认关闭**（`SCHEDULER_ADMIN_API=false`），关闭时所有写接口 403，本机 CLI 不受影响。

如需启用：

```bash
# 1) 离线生成 Token（原始 Token 只显示一次，不要写进任何文件）
python3 -c "import secrets,hashlib; t=secrets.token_urlsafe(32); print('RAW:',t); print('SHA256:',hashlib.sha256(t.encode()).hexdigest())"

# 2) 只把 SHA-256 写入 .env（原始 Token 存入你的密码管理器）
#    SCHEDULER_ADMIN_API=true
#    SCHEDULER_ADMIN_TOKEN_SHA256=<64位小写十六进制>

# 3) 前置条件：必须已配置 HTTPS。当前生产入口是 HTTP，
#    未配 HTTPS 前前端会隐藏 Token 输入，不得在浏览器使用管理 Token。
# 4) 若走反向代理，需显式设置 SCHEDULER_TRUST_PROXY=true，
#    并确认只有该代理能访问 8890，否则可伪造来源绕过限速。
```

启用后验证：

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://192.168.2.37:8890/api/scheduler/jobs/daily_report/run
# 无 Token → 期望 401（不是 200）
```
