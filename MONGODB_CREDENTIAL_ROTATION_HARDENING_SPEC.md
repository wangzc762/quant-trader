# MongoDB 生产凭据轮换加固开发规格

> 项目：`D:\project\quant-trader`  
> 生产服务器：`wzc@192.168.2.37`  
> 服务器项目目录：`/home/wzc/code/quant-trader`  
> 轮换脚本目录：`/home/wzc/backups/phase2-deploy-20260917-085225`  
> 文档日期：2026-09-17（Asia/Shanghai）  
> 仓库基线：`eaceb8b`  
> 当前生产运行时代码：`d3f98c0`  
> 状态：**待开发、待演练、不得直接执行正式轮换**

---

## 1. 目标

在不修改业务数据、不触碰 MongoDB 数据卷、不泄露任何新旧密码的前提下，完成一套可重复、可审计、可回滚、能抵抗异常退出和重复启动的 MongoDB 凭据轮换流程。

本轮只加固以下脚本：

1. `rotate_mongo_password.sh`：轮换状态机与自动回滚；
2. `run_rotation.sh`：脱离 SSH 的后台启动、PID/状态/日志管理；
3. `ROLLBACK.sh`：独立人工回滚；
4. `verify_freeze.sh`：正式窗口前置检查；
5. `check_freeze.py` / `FREEZE.sha256`：冻结完整性校验。

完成后必须重新进行完整故障演练并生成新的冻结哈希。现有冻结记录作废。

---

## 2. 明确不在本轮范围内

以下事项本轮不开发、不修改，也不得作为阻塞项：

- `containers-inspect.json` 的权限、内容或清理；
- MongoDB 应用专用最小权限用户；
- API Key、MySQL 凭据轮换；
- Docker 网络、端口、防火墙调整；
- `nightly_backtest` 自动排期恢复；
- 业务代码、交易策略、K 线数据质量逻辑；
- DoD-14 完整交易日观察本身。

本轮不得借机改动上述范围。

---

## 3. 当前生产约束

### 3.1 服务与角色

| 服务 | 作用 | 本轮允许操作 |
|---|---|---|
| `quant-mongo` | 生产 MongoDB | 只允许修改现有用户密码及执行 ping；不得重建、删卷或改挂载 |
| `quant-backend` | FastAPI 服务 | 允许使用现有镜像强制重建容器 |
| `quant-scheduler` | 独立调度器 | 允许使用现有镜像强制重建容器 |
| `quant-frontend` | 前端 | 不得修改或重启 |
| `quant-akshare-api` | 行情代理 | 不得修改或重启 |

### 3.2 当前凭据来源

- `.env` 中保存 `MONGODB_USERNAME`、`MONGODB_PASSWORD`、`MONGODB_AUTH_SOURCE`、`MONGODB_DATABASE`；
- backend 与 scheduler 必须读取同一份 `.env`；
- 当前用户为 `root`，认证库为 `admin`；
- `MONGODB_CONNECTION_STRING` 虽不被当前后端读取，本轮仍需与离散密码同步更新；
- 密码只允许使用 32 位大小写字母与数字，避免 `.env`、URI、Compose 和 JavaScript 转义问题。

### 3.3 当前正确状态

正式轮换前必须保持：

- readiness 为 `ok`；
- `critical_failed` 为空；
- 活动告警为 0；
- 调度器 leader active；
- 运行中任务为 0；
- `nightly_backtest` 仍暂停自动排期；
- backend、scheduler、`.env` 与 Mongo 当前密码一致；
- 工作树干净；
- 无轮换/回归临时容器残留。

---

## 4. 已确认的缺陷

### P0-1：回滚标记设置过晚

当前顺序为：

```text
修改 Mongo 密码
验证新密码
NEED_ROLLBACK=1
```

如果 Mongo 已完成改密，但客户端没有收到成功 marker，或第一次新密码 ping 失败，`die()` 会调用 `rollback()`，但回滚标记仍为 0，导致不执行回滚。

不得把“命令返回失败”解释成“服务端肯定没有执行”。Mongo 改密属于可能出现不确定结果的远端写操作。

### P0-2：无法抵抗 SIGKILL、断电或宿主重启

新密码在 Mongo 改密后、写入 `.env` 前只存在于进程内存。`ERR/EXIT` trap 无法处理：

- `kill -9`；
- 宿主断电或重启；
- 内核/OOM 强制终止；
- Docker daemon 或 shell 非正常消失。

若在该窗口发生异常，新密码可能永久丢失，只能停 Mongo、无认证挂载同一卷进行人工恢复。

### P0-3：没有并发锁，且正式执行不要求显式确认参数

当前脚本：

- 没有 `flock`；
- 无参数即执行正式轮换；
- `--drill` 拼错会退化成正式轮换；
- 包装层的可选参数未经严格白名单校验。

重复点击、SSH 重试或两人并发执行可能产生两套新密码并交叉修改生产状态。

### P0-4：Mongo 命令返回结果校验不足

`runCommand()` 调用后必须校验返回对象的 `ok == 1`，不能只依赖 JavaScript 未抛异常。

最终验证还缺少“旧密码已失效”的断言。只证明新密码能登录，不足以证明轮换真正完成。

### P0-5：独立回滚指令不可执行或能力不足

主脚本成功提示引用：

```text
$ROLLBACK_DIR/ROLLBACK.sh
```

但当前没有把 `ROLLBACK.sh` 复制到每次轮换目录。现有独立脚本也只能恢复 `.env` 和容器，不能把 Mongo 用户密码从新值改回旧值。

### P1-1：凭据轮换不应重建镜像

Mongo 密码是容器运行时环境变量，不需要执行 `docker compose build`。重建镜像会：

- 扩大变更面；
- 增加失败点和窗口时长；
- 可能把纯文档提交写成运行版本；
- 引入非本轮授权的镜像变化。

### P1-2：固定 sleep 与验证项不足

当前依赖固定 `sleep 30` 和 `sleep 15`，没有按实际健康状态轮询，也没有完整断言：

- scheduler leader active；
- API 与 scheduler 目标一致；
- scheduler 只有一个主进程；
- 新密码可用且旧密码不可用；
- backend/scheduler/.env/Mongo 四方一致。

### P1-3：冻结检查不是强门

当前 `verify_freeze.sh` 存在以下不足：

- `code_version` 只打印，不参与失败判定；
- 不校验脚本权限与所有者；
- 不验证 `.env` 密码确实可以登录 Mongo；
- 不验证轮换互斥锁；
- 不验证正式执行参数必须为 `--execute`。

---

## 5. 目标状态机

轮换必须实现明确、可落盘、可恢复的状态机：

| 阶段 | 含义 | 持久状态 |
|---|---|---|
| `PREFLIGHT_OK` | 前置检查通过 | 只记录状态，不含秘密 |
| `PREPARED` | `.env.bak` 与 `.env.next` 已安全落盘 | 旧配置 + 新配置均可恢复 |
| `MUTATION_ARMED` | 已启用回滚，准备发出 Mongo 改密 | 从此所有异常都必须走恢复流程 |
| `MONGO_ROTATED` | Mongo 已确认接受新密码 | `.env.next` 保存新配置 |
| `ENV_COMMITTED` | `.env.next` 已原子替换为 `.env` | Mongo 与 `.env` 一致 |
| `CONTAINERS_RECREATED` | backend/scheduler 已读取新配置 | 容器环境与 `.env` 一致 |
| `VERIFIED` | 所有验收检查通过 | 可解除 trap/锁 |
| `ROLLED_BACK` | Mongo、`.env`、容器均恢复旧配置 | 退出码必须非 0 |

状态文件必须：

- 权限 `600`；
- 不包含任何密码、URI 或 Token；
- 使用临时文件 + `fsync` + `os.replace` 原子写入；
- 至少记录 `phase`、`started_at`、`updated_at`、`pid`、`exit_code`；
- 不允许用日志文字替代机器可读状态。

---

## 6. 详细开发要求

### 6.1 `rotate_mongo_password.sh`

#### 6.1.1 参数必须显式

只接受：

```text
--execute    正式执行
--drill      故障演练
--preflight  只检查，不写任何状态
```

空参数、未知参数、多个冲突参数必须打印 usage 并以退出码 2 结束。

正式轮换不得使用“无参数默认执行”。

#### 6.1.2 全流程互斥

在任何备份或改密动作之前持有锁：

```bash
exec 9>"$SNAP/.mongo-credential-rotation.lock"
flock -n 9 || die "已有凭据轮换正在执行"
```

要求：

- 锁必须由内层脚本持有，不能只放在包装层；
- 文件描述符必须持续到脚本退出；
- 第二个并发进程退出码非 0，且不得创建新密码、备份目录或修改 Mongo；
- `--preflight` 可以读取锁状态，但不得抢占正在执行的正式轮换。

#### 6.1.3 准备阶段必须先持久化新配置

顺序必须是：

1. 读取并严格校验 `.env`；
2. 创建 `.env.bak`；
3. 生成新密码；
4. 生成完整 `.env.next`；
5. `.env.bak` 与 `.env.next` 均设为 `600`；
6. 对文件执行 `flush + fsync`；
7. 对所在目录执行 `fsync`；
8. 写状态 `PREPARED`；
9. 设置 `NEED_ROLLBACK=1` / 写状态 `MUTATION_ARMED`；
10. 才允许向 Mongo 发出 `updateUser`。

`.env.next` 不是额外的长期密码副本：成功后通过 `os.replace` 成为正式 `.env`；失败后由回滚流程安全删除。

#### 6.1.4 `.env` 必须严格校验

轮换前要求以下键各出现且只出现一次：

- `MONGODB_HOST`
- `MONGODB_USERNAME`
- `MONGODB_PASSWORD`
- `MONGODB_DATABASE`
- `MONGODB_AUTH_SOURCE`
- `MONGODB_CONNECTION_STRING`（如果当前生产仍保留该键）

还必须验证：

- 用户与认证库符合当前支持范围；
- 当前实现若仍硬编码 `root/admin`，则发现其他值必须拒绝执行；
- backend 与 scheduler 的密码指纹等于 `.env`；
- `.env` 当前密码可以真实 ping Mongo；
- `.env` 权限为 `600`；
- 工作树干净；
- 当前运行版本符合冻结要求。

#### 6.1.5 Mongo 操作必须检查真实结果

JavaScript 必须类似：

```javascript
const result = db.runCommand(...);
if (!result || result.ok !== 1) {
  throw new Error("command failed");
}
```

禁止仅根据“没有抛异常”打印成功 marker。

密码不得进入：

- argv；
- Docker exec 参数；
- URI 参数；
- shell 函数位置参数；
- 环境变量；
- stdout/stderr；
-日志；
- 状态文件。

如果继续使用临时文件，必须由统一 cleanup trap 跟踪并删除；更推荐直接通过管道构造 mongosh stdin，不在 `/tmp` 产生含密码文件。

#### 6.1.6 改密前必须先启用回滚

禁止以下实现：

```text
updateUser 成功 → ping 成功 → NEED_ROLLBACK=1
```

必须实现：

```text
.env.bak/.env.next 已持久化
NEED_ROLLBACK=1
写入 MUTATION_ARMED
尝试 updateUser
```

这样即使 updateUser 的结果未知，回滚也会同时尝试：

1. 旧密码登录并设置旧密码；
2. 新密码登录并设置旧密码。

#### 6.1.7 不重建镜像

删除 `docker compose build`。

只允许：

```bash
docker compose up -d --no-build --force-recreate \
  quant-backend quant-scheduler
```

不得重启 frontend、AkShare、Mongo，不得修改或挂载数据卷。

#### 6.1.8 用轮询代替固定 sleep

实现有上限的轮询：

- 总超时建议 180 秒；
- 每 5 秒检查一次；
- readiness 未就绪继续等待；
- 达到超时立即回滚；
- 不允许无限等待。

### 6.2 `run_rotation.sh`

要求：

- 同样只接受 `--execute` 或 `--drill`；
- `--preflight` 可前台执行，不应启动后台进程；
- 参数必须白名单校验；
- 不得使用未引用的 `$ARG`；
- `bash -c` 只能收到路径和非敏感模式参数；
- 保留 `setsid + nohup`；
- PID、日志、状态文件权限均为 `600`；
- 启动失败时不得打印“已启动”；
- 后台状态文件必须记录真实退出码与实际完成时间；
- 重复启动必须由内层锁拒绝，包装层需把拒绝结果写入状态文件。

正式示例必须改为：

```bash
bash run_rotation.sh --execute
```

### 6.3 `ROLLBACK.sh`

独立回滚脚本必须真正自包含：

1. 每次轮换创建目录后，将回滚脚本复制进去并设为 `700`；
2. 从当前 `.env`、`.env.next` 和 `.env.bak` 判断当前阶段；
3. 能用当前有效密码把 Mongo 用户恢复为 `.env.bak` 中的旧密码；
4. 恢复旧 `.env`；
5. 使用现有镜像重建 backend/scheduler；
6. 验证旧密码可用、新密码不可用；
7. 验证 readiness、leader、目标一致性和单实例；
8. 失败时写清楚人工恢复步骤，不得只输出笼统的“回滚失败”。

成功提示中引用的路径必须真实存在：

```text
$ROLLBACK_DIR/ROLLBACK.sh
```

### 6.4 `verify_freeze.sh`

必须将以下项目全部设为硬失败条件：

- 五个脚本及冻结清单哈希一致；
- 脚本权限 `700`、所有者 `wzc:wzc`；
- `.env` 权限 `600`；
- 工作树干净；
- 运行时代码版本仍为 `d3f98c0`，或与重新批准的版本完全一致；
- readiness=`ok` 且 `critical_failed` 为空；
- 活动告警为 0；
- leader active；
- API 与 scheduler 目标一致；
- scheduler 主进程恰好 1 个；
- 运行中任务为 0；
- `nightly_backtest` 未自动排期；
- `.env`、backend、scheduler 指纹一致；
- `.env` 当前密码真实 Mongo ping 成功；
- 无正式轮换锁占用；
- 无轮换、重置或回归临时容器。

禁止只打印 `code_version` 而不参与判断。

### 6.5 `check_freeze.py` / `FREEZE.sha256`

校验内容必须包括：

- SHA-256；
- 文件大小；
- 权限；
- 文件所有者与组；
- 文件是否为普通文件、是否为符号链接。

脚本开发完成并通过全部演练后，重新生成冻结清单。旧哈希必须明确作废，不得继续在报告中声明“已冻结可执行”。

---

## 7. 成功后的强制验证

正式轮换只有同时满足下列条件才算成功：

1. 新密码真实 Mongo ping 成功；
2. 旧密码真实 Mongo ping 失败；
3. `.env`、backend、scheduler 的密码指纹一致；
4. Mongo 当前接受的密码与上述指纹对应；
5. readiness=`ok`；
6. `critical_failed=[]`；
7. scheduler leader active；
8. API 与 scheduler 运行目标一致；
9. scheduler 主进程恰好 1 个；
10. 活动告警为 0；
11. 执行一次真实 Mongo 写入、读取、删除探针；
12. 探针集合清理完成；
13. frontend 与 AkShare 容器未被重建；
14. Mongo 容器与数据卷未被重建、删除或替换；
15. `nightly_backtest` 仍未自动排期；
16. 包装层状态文件 `EXIT_CODE=0`；
17. 状态文件中的完成时间是实际健康验证完成时间。

任一项失败必须进入回滚，不能报告“部分成功”。

---

## 8. 自动化测试要求

### 8.1 参数安全

至少覆盖：

- 无参数拒绝；
- `--execute` 接受；
- `--drill` 接受；
- `--preflight` 接受且零写入；
- 未知参数拒绝；
- 拼错 `--drill` 不得执行正式轮换；
- 多个冲突参数拒绝。

### 8.2 并发安全

至少覆盖：

- 第一个实例持锁时，第二个 `--execute` 立即失败；
- 第二个实例不得生成密码或调用 Mongo；
- 直接运行内层脚本同样受锁保护；
- 失败实例的状态文件能说明是锁冲突。

### 8.3 故障注入

在下列每个阶段注入失败：

1. 写 `.env.bak` 前；
2. 写 `.env.next` 后；
3. 发出 updateUser 前；
4. updateUser 服务端成功但客户端模拟丢失响应；
5. 新密码首次 ping 失败；
6. `.env` 原子替换前；
7. `.env` 替换后、容器重建前；
8. backend 重建后、scheduler 重建前；
9. readiness 等待超时；
10. leader 不 active；
11. 目标不一致；
12. 真实读写探针失败。

每个注入点都必须证明最终只有两种状态：

- 全部保持旧凭据并恢复健康；或
- 全部切换新凭据并验证成功。

禁止出现 Mongo、`.env`、backend、scheduler 任意两方不一致。

### 8.4 异常退出

至少验证：

- `SIGTERM`；
- `SIGINT`；
- 包装层 SSH 会话断开；
- 模拟 `SIGKILL` 后，根据状态文件与 `.env.next` 完成独立恢复；
- 状态文件不会停留在无法判断的空白状态。

### 8.5 秘密泄露

全生命周期检查：

- `/proc/*/cmdline`；
- `/proc/*/environ`（在当前用户权限允许范围内）；
- Docker exec/inspect 元数据；
- 最终日志；
- 状态文件；
- PID 文件；
- shell history；
- 临时文件残留。

扫描范围必须覆盖包装层、轮换脚本、mongosh、验证命令和回滚流程，而不是只扫描 mongosh 子操作。

### 8.6 Mongo 语义

至少覆盖：

- `runCommand().ok == 1` 才能生成成功 marker；
- `{ok:0}` 必须失败；
- 新密码接受；
- 旧密码拒绝；
- 回滚后旧密码接受；
- 回滚后新密码拒绝。

---

## 9. 手工演练要求

开发完成后必须执行两轮演练：

### 第一轮：标准 drill

```bash
bash run_rotation.sh --drill
```

确认自动回滚、状态文件、PID、日志与健康检查均正确。

### 第二轮：结果未知演练

模拟 Mongo 已改密成功，但客户端拿不到成功 marker。该场景必须触发回滚，并最终证明：

- Mongo 接受旧密码；
- `.env` 为旧密码；
- backend/scheduler 为旧密码；
- readiness=`ok`；
- 活动告警归零；
- 状态文件退出码非 0，phase=`ROLLED_BACK`。

完成两轮演练后，重新运行完整静态扫描与 `/proc` 动态扫描。

---

## 10. 正式窗口规则

满足以下全部条件后才能重新申请正式窗口：

1. 本文 P0/P1 项全部实现；
2. 自动化测试通过；
3. 两轮手工演练通过；
4. 旧冻结哈希作废；
5. 新冻结哈希生成并独立复核；
6. `verify_freeze.sh` 当次退出码 0；
7. 用户明确确认新的正式窗口。

不得因为已预定 `2026-09-18 18:00–18:30` 就默认继续使用该窗口。开发与复核未完成时必须顺延。

---

## 11. Definition of Done

本轮开发只有同时满足下列条件才完成：

- [ ] 所有正式执行必须显式 `--execute`；
- [ ] 未知/空参数无法触发生产改密；
- [ ] 内层脚本具备非阻塞独占锁；
- [ ] 新配置在远端写操作前已持久化并 fsync；
- [ ] 回滚标记在 updateUser 前启用；
- [ ] Mongo 命令检查 `ok == 1`；
- [ ] 正式成功验证新密码可用、旧密码不可用；
- [ ] 不构建镜像，只重建两个目标容器；
- [ ] 独立回滚脚本真实存在且可以恢复 Mongo、`.env` 与容器；
- [ ] 固定 sleep 改为有界健康轮询；
- [ ] freeze 校验覆盖哈希、大小、权限、所有者与生产状态；
- [ ] 所有故障注入只产生“全旧”或“全新”两种一致状态；
- [ ] SIGKILL/断电场景有可执行恢复路径；
- [ ] 包装层与全生命周期秘密扫描 0 命中；
- [ ] 无含密码临时文件残留；
- [ ] 新冻结清单生成并复核；
- [ ] `nightly_backtest` 仍暂停；
- [ ] 没有修改业务代码、Mongo 数据卷或本轮范围外事项；
- [ ] `containers-inspect.json` 保持本轮不处理；
- [ ] 交付报告记录真实测试命令、退出码、时间与未完成项。

---

## 12. 交付物

DeepSeek 完成开发后必须提交：

1. 更新后的五个脚本/冻结文件；
2. 参数、锁、状态机、Mongo 结果语义的自动化测试；
3. 两轮故障演练的脱敏日志；
4. `/proc` 全生命周期秘密扫描结果；
5. 新 `FREEZE.sha256`；
6. 新旧哈希对照；
7. `verify_freeze.sh` 当次输出；
8. 当前生产健康快照；
9. 尚未执行正式轮换的明确声明；
10. 对 `DELIVERY_REPORT_PHASE2.md` 的对应更新。

交付时不得直接执行正式轮换，不得自行决定新的生产窗口。
