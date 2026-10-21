# 备份与恢复手册

这份手册对应的是一次真实事故：**2026-09-16 之后一个月没有产生任何新备份，
而系统每天只记一条 `backup_verify: skipped`，没有任何告警。** 现在的设计目标是
「备份停跑或损坏时，一定有东西会响」，而不是「备份目录里有一个看起来很新的文件」。

---

## 1. 数据都在哪儿

| 数据 | 位置 | 丢了会怎样 |
| --- | --- | --- |
| 实盘账本（持仓、成交、每日盈亏、账户汇总） | MySQL `home` 库（容器 `mysql`） | 实盘历史不可恢复 |
| 配置、选股结果、日线缓存、新闻、回测结果、分析日志 | MongoDB `quant_trader`（容器 `quant-mongo`） | 选股/回测口径丢失，需重建 |
| 模拟盘账本（信号、持仓、订单、净值） | SQLite `data/quant.db` | 模拟盘历史丢失 |
| 调度台账（运行记录、告警状态、事件） | SQLite `data/scheduler.sqlite3` | 「任务跑没跑过」无法追溯 |
| 生效配置（覆盖 config.yaml） | Mongo `user_config._id="settings"` | 见上一行（在 Mongo 备份里） |
| 仓库内配置文件 | `config.yaml`、`docker-compose.yml`、`.env` | `.env` **不在备份包里**（只存键名清单） |

> `.env` 装的是密钥，刻意不进备份包 —— 备份包可能被复制到别处。
> 它需要你自己另存一份（密码管理器 / 离线介质）。

---

## 2. 每天自动发生什么

| 时间 | 动作 | 失败时会怎样 |
| --- | --- | --- |
| 01:30（宿主 cron） | `scripts/backup.sh` 产出 `data/backups/<日期>/quant-<时间戳>.tar.gz` + `.sha256` | 写 `data/backups/backup.log`；第二天 02:00 校验会用「备份过期」判失败 |
| 02:00（调度器） | 任务 `backup_verify`：找最新**数据文件**、比对 `.sha256`、检查时效 | 记 `failed` → `rule_backup_failure` 发 **CRITICAL** 告警邮件 |
| 每月 1 日 04:00（宿主 cron） | `scripts/restore_drill.sh` 把最新包恢复到临时库并对照行数 | 写 `data/backups/restore_drill.log`，退出码非 0 |

`backup_verify` 的三个关键判据（都是踩过的坑）：

1. **只认数据文件**（`.tar.gz` / `.sql` / `.db` / `.archive` …）。备份目录里还有
   `.sha256` 边车和 `manifest.json`，按 mtime 取「最新文件」会取到边车 ——
   验证就变成验证一个几百字节的文本。
2. **有边车就比对摘要**，能发现「文件还在但内容坏了」。
3. **时效**：最新备份超过 `BACKUP_MAX_AGE_HOURS`（默认 48 小时）直接判失败。
   这条是用来抓「备份脚本悄悄停了」的，也是这次事故的核心。

保留策略：`scripts/backup.sh` 保留最近 **14 天**，且**只有本次成功才清理**历史
（失败时绝不动旧备份）。

---

## 3. 手工操作

```bash
# 立刻做一次备份（大约 3 秒，产出 ~8MB）
cd /home/wzc/code/quant-trader && bash scripts/backup.sh

# 看看包里有什么
tar -tzf data/backups/<日期>/quant-<时间戳>.tar.gz
tar -xzOf data/backups/<日期>/quant-<时间戳>.tar.gz ./manifest.json | head -40

# 校验摘要
cd data/backups/<日期> && sha256sum -c quant-<时间戳>.tar.gz.sha256

# 手工跑一次 backup_verify（会写一条台账，便于确认闭环）
docker exec -w /app quant-backend python -c "
from backend import job_defs; job_defs.register_all()
from backend.jobs import run_job
print(run_job('backup_verify', {'dry_run': False}, trigger_type='manual', allow_rerun=True))"

# 恢复演练（安全：只恢复进 <db>_restorecheck，跑完自动删临时库）
bash scripts/restore_drill.sh
```

---

## 4. 真的需要恢复时

> 原则：**先在临时库恢复、核对无误，再动生产。** 直接往生产库灌包是不可逆的。

### 4.1 解包

```bash
mkdir -p /tmp/restore && cd /tmp/restore
tar -xzf /home/wzc/code/quant-trader/data/backups/<日期>/quant-<时间戳>.tar.gz
ls -l     # mysql.sql / mongo-quant_trader.archive.gz / quant.db / scheduler.sqlite3 / manifest.json
```

### 4.2 MySQL（`home` 库）

`mysql.sql` 是用 `--databases` 导出的，**内含 `CREATE DATABASE home` + `USE home`
与逐表 `DROP TABLE IF EXISTS`** —— 直接灌会覆盖生产库。两种用法：

```bash
# (a) 先灌到临时库核对（推荐）
sed 's/`home`/`home_restorecheck`/g' mysql.sql > restore.sql
docker cp restore.sql mysql:/tmp/restore.sql
docker exec mysql sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" < /tmp/restore.sql'
# 核对行数后再决定是否切换…

# (b) 直接恢复生产（确认过才做）
docker cp mysql.sql mysql:/tmp/home.sql
docker exec mysql sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" < /tmp/home.sql'
```

### 4.3 MongoDB（`quant_trader`）

```bash
docker cp mongo-quant_trader.archive.gz quant-mongo:/tmp/r.archive.gz
set -a; . <(tr -d '\r' < .env); set +a        # .env 是 CRLF，必须去掉 \r
docker exec quant-mongo sh -c 'exec mongorestore --drop -u "$MONGODB_USERNAME" \
  -p "$MONGODB_PASSWORD" --authenticationDatabase admin \
  --nsFrom "quant_trader.*" --nsTo "quant_trader.*" --archive=/tmp/r.archive.gz --gzip'
```
`--drop` 会删掉目标库里同名集合里的旧数据；不想覆盖就先恢复成
`--nsTo "quant_trader_restorecheck.*"` 再核对。

### 4.4 SQLite（`quant.db` / `scheduler.sqlite3`）

```bash
docker stop quant-backend quant-scheduler
cp data/quant.db /tmp/quant.db.bak
cp /tmp/restore/quant.db data/quant.db
rm -f data/quant.db-wal data/quant.db-shm        # 旧 WAL 必须一起删，否则回滚污染
docker start quant-backend quant-scheduler
```

---

## 5. 出问题时的排查顺序

1. `data/backups/backup.log` 有没有今天的记录？没有 → cron 没跑（`crontab -l`、
   `systemctl is-active cron`）。
2. 有记录但失败 → 看日志里那一步（脚本会打印捕获到的 stderr）。
3. `backup_verify` 报「超过阈值」→ 脚本停了，别只看文件在不在。
4. `backup_verify` 报「摘要不匹配」→ 文件损坏（磁盘/拷贝问题），换一份旧包并查盘。
5. 告警邮件没收到 → `GET /api/scheduler/alerts` 看是否有 active；
   `data/logs/scheduler.log` 里搜「告警」。告警邮件发送失败会进重试队列
   （每 10 分钟一次，最多 5 次），日志里能看到「告警邮件未发出，已进入重试队列」。

---

## 6. 日志在哪儿

`docker logs` 会随容器重建清空，所以两个进程都会同时写一份文件（滚动：
单文件 20MB、保留 5 份）：

| 文件 | 写入方 | 内容 |
|---|---|---|
| `data/logs/scheduler.log` | `quant-scheduler` | 盘前/盘后任务、告警、上游熔断 |
| `data/logs/api.log` | `quant-backend` | HTTP、健康检查、告警评估 |

排查时优先看这两个文件（历史上几次事故复盘就卡在「容器重启后日志没了」）。
`data/logs/` 不进备份包，避免日志把备份体积撑起来。

---

## 7. 宿主 cron 一览

这台机器上「系统的系统」全靠这三条宿主 cron（不在容器里，容器全挂了它们还在）：

```cron
# 每天备份一次（约 3 秒，产出 ~8MB），保留最近 14 天
30 1 * * * cd /home/wzc/code/quant-trader && bash scripts/backup.sh >> data/backups/backup.log 2>&1

# 每月 1 日验证「备份真的能恢复」（只恢复到临时库，跑完自动删）
0 4 1 * * cd /home/wzc/code/quant-trader && bash scripts/restore_drill.sh >> data/backups/restore_drill.log 2>&1

# 每 20 分钟看一次「该发生的事有没有真的发生」
# 时段到 17 点是刻意的：盘后链路（15:05/15:15/15:25）要在 16:30 之后才判得了
*/20 8-17 * * 1-5 cd /home/wzc/code/quant-trader && bash scripts/watchdog.sh
```

安装：`crontab -e` 粘贴上面三行（已安装的话 `crontab -l` 能看到）。

---

## 8. 看门狗：为什么健康检查不够

`/health/ready` 只回答「依赖连得上吗」。下面这些故障它一样全绿：

- 调度线程停摆、领导租约还握在手里 → 页面正常、告警中心空、**当天什么任务都没跑**；
- 盘前任务连续失败但只在台账里留一行；
- 盘中同步卡住（本该每 5 分钟一次）。

2026-10 的两次静默事故（选股零候选 5 个交易日、备份停跑 34 天）都属于这一类：
**没有任何人在看「该发生的事有没有发生」**。进程内的告警循环救不了自己 ——
它得先活着。

所以有一个容器外的看门狗（`backend/watchdog.py` + `scripts/watchdog.sh`），
由宿主 cron 每 20 分钟调一次。它看四件事：

| 判据 | 什么时候算异常 |
|---|---|
| 依赖 | `health.check_all()` 不是 `ok` |
| 盘前 | 交易日 09:45 之后，`pre_market_real` 今天没有运行记录，或状态是 `failed` |
| 盘中 | 盘中时段（09:35–11:35 / 13:05–15:05）最近一次成功的 `intraday_sync_*` 超过 30 分钟 |
| 盘后 | 交易日 16:30 之后，`post_market_data` 今天没有运行记录（critical），或状态是 `failed` |

盘后这条为什么必须由外部进程判：进程内规则 `post_market:incomplete:*` 要到
17:30 才判，而「调度器自己死了」正是它判不了的情形。cron 的时段因此写到 17 点
（17:40 还会跑一次），覆盖盘后链路可能出问题的整段时间。

非交易日不判盘前/盘中/盘后，**也不解析**它们的告警（说不清的时段不动状态，
否则周五的失败会被周六一条假的「已恢复」盖掉）。

告警 key：`watchdog:health_degraded`、`watchdog:pre_market_missing`、
`watchdog:pre_market_failed`、`watchdog:intraday_stale`、
`watchdog:post_market_missing`。

```bash
# 现在就跑一次（会真的发告警）
docker exec -w /app quant-backend python -m backend.watchdog --check

# 只看判定，不发告警
docker exec -w /app quant-backend python -m backend.watchdog --dry-run

# 宿主的执行记录
tail -20 data/watchdog.log
```

> 它仍然在**这台机器**上。整机断电/断网时没人会知道 —— 那需要机器之外的
> 监控（另一台机器或云监控）。这一条一直挂在待决事项里。

---

## 9. 密钥的另一份：加密归档

每天那份备份包**故意不含 `.env`**（只留 `env-keys.txt`，只有键名）。所以
`.env` 里的 LLM key、Tushare token、SMTP 授权码、Mongo/MySQL 密码在这台机器
上是**唯一一份** —— 盘坏掉就得挨个重新申请。这一节就是补这个缺口。

```bash
# 1) 生成一个口令文件（只生成一次；权限 600）
mkdir -p ~/.secrets && chmod 700 ~/.secrets
[ -s ~/.secrets/escrow_passphrase.txt ] || \
  openssl rand -base64 24 | tr -d '\n' > ~/.secrets/escrow_passphrase.txt
chmod 600 ~/.secrets/escrow_passphrase.txt

# 2) 归档（AES-256-CBC + PBKDF2；脚本会立刻解一遍验证逐字节一致）
ESCROW_PASS_FILE=$HOME/.secrets/escrow_passphrase.txt bash scripts/escrow_secrets.sh

# 3) 看一眼归档（默认 /home/wzc/backups/secrets）
ls -l /home/wzc/backups/secrets/
```

恢复（换机器时）：

```bash
mkdir -p /tmp/esc
ESCROW_PW=$(cat ~/.secrets/escrow_passphrase.txt) \
  openssl enc -d -aes-256-cbc -pbkdf2 -pass env:ESCROW_PW \
  -in /home/wzc/backups/secrets/quant-secrets-YYYYMMDD-HHMMSS.tar.gz.enc \
  | tar -xzf - -C /tmp/esc
ls -l /tmp/esc/.env /tmp/esc/config.yaml
mv /tmp/esc/.env /tmp/esc/config.yaml <新机器仓库目录>/
rm -rf /tmp/esc
```

要点：

- **口令别和归档放在同一台机器上**。`~/.secrets/escrow_passphrase.txt` 里那份
  必须再抄一份进密码管理器（或纸上锁起来）。丢了口令，归档等于一个随机字节块。
- 脚本支持三种口令来源：`ESCROW_PASS_FILE`（推荐，无人值守）、
  `ESCROW_PASSPHRASE`（会进 shell 历史，不推荐）、交互输入。
- 换口令（轮换）时：改口令文件 → 重跑脚本 → `shred -u` 旧归档。
- 归档目录可用 `ESCROW_DIR` 覆盖，例如放到挂载的 U 盘或同步盘。
- 归档不进 git（`backups/` 已在 `.gitignore`），也不进每日备份包。


---

## 10. 对外暴露面：只留「回环 + 局域网」

**2026-10-21 的发现**：服务器 `enp4s0` 上有公网 IPv6（`240e:390:494d:1db0::5b`），
而 `docker-compose.yml` 里的 `ports:` 写的是 `"8890:8888"` / `"8090:80"` /
`"8079:8079"` —— 这种写法 docker 会同时监听 `0.0.0.0` **和 `[::]`**。实测从另一个
运营商的 IPv6 地址可以直接连上这三个端口，等于把 API、前端、行情代理暴露给了全网。
（IPv4 侧有 NAT，反而是安全的。）

已改为在服务器本地 `docker-compose.override.yml`（不进 git）里显式指定绑定地址：

```yaml
services:
  quant-backend:
    ports: !override
      - "127.0.0.1:8890:8888"      # 宿主机健康检查 / 看门狗 / 运维脚本
      - "192.168.2.37:8890:8888"   # 局域网
  quant-frontend:
    ports: !override
      - "127.0.0.1:8090:80"
      - "192.168.2.37:8090:80"
  akshare-api:
    ports: !override
      - "127.0.0.1:8079:8079"      # 只给同机脚本用，容器间走 quant-net 内网
```

改完 `docker compose up -d --no-deps quant-backend quant-frontend akshare-api`，
用 `ss -ltn | grep -E ':(8890|8090|8079)\b'` 确认只剩 `127.0.0.1` 与 `192.168.2.37`。

需要远程看前端时用端口转发，别再开公网：

```bash
ssh -L 8090:127.0.0.1:8090 wzc@100.107.75.15   # 然后本机开 http://127.0.0.1:8090
```

> 注意：**新增任何发布端口都要显式写绑定地址**。只写 `"8080:80"` 就等于对全网开放，
> 因为这台机器是双栈且有公网 IPv6。

## 11. SSH 加固：fail2ban + 只监听 IPv4

两条入口都要堵：IPv4 靠防火墙 NAT 挡住，但 **IPv6 是直通的**，`[::]:22` 会直接吃到
全网的暴力破解（实测 24 小时 1.3 万次失败登录，来源 `62.60.130.193` 等）。

执行一次即可（需要 root）：

```bash
sudo bash scripts/ssh_harden.sh
```

它做三件事，每步都写进 `/tmp/ssh_harden_report.txt`：

1. **修 fail2ban 抓不到日志**。Ubuntu 26.04 的 `/etc/fail2ban/filter.d/sshd.conf`
   写的是 `journalmatch = _SYSTEMD_UNIT=ssh.service + _COMM=sshd + _COMM=sshd-session`，
   而 fail2ban 对同一个字段只取**一个**值，最终只匹配 `_COMM=sshd`；可这台机器的
   认证失败日志全部来自 `_COMM=sshd-session`（systemd socket 激活后 sshd 派生出的子进程）。
   症状是 jail 正常启动、`Total failed: 0`、永远不封人。脚本把 jail 的 `journalmatch`
   收紧成 `_SYSTEMD_UNIT=ssh.service`。
2. **sshd 只监听 IPv4**：写入 `/etc/systemd/system/ssh.socket.d/10-ipv4-only.conf`
   （`ListenStream=` 清空后只留 `0.0.0.0:22`）。这台机器是 systemd socket 激活，
   光改 `sshd_config` 的 `AddressFamily` 不生效，必须改 socket。脚本会自检监听地址，
   不符合预期就自动回滚 drop-in，避免把自己关在门外。
3. **封禁自测**：给 `lo` 临时挂一个测试来源 IP（默认 `10.199.199.1`，不在 `ignoreip`
   里），用 `sshpass` 对 `wzc@127.0.0.1` 连发 6 次错密码，期望
   `fail2ban-client status sshd` 里**新增**这个 IP 的封禁，然后立刻解封并删掉临时地址。

   > 这一步有两次翻车记录，原因都写进脚本注释了：
   > ① 第一版拿「名单里的第一个 IP」当结果——那其实早就在封禁名单里，于是显示成
   > 「自测 OK」，还顺手把真正的攻击者 `62.60.130.193` 解封了。所以必须比较
   > **测试前后**的名单差异，只解封新增项。
   > ② 第二版改用 `docker run alpine` 造失败登录，但本机 docker 拉不到镜像
   > （镜像站 DNS 解析失败），自测被静默跳过，又因为 ① 显示成 OK。
   > 现在不依赖 docker，也不依赖外网。

验证：

```bash
sudo fail2ban-client status sshd      # 看 Total failed / Banned IP list
sudo ss -ltn | grep ':22'             # 应该只有 0.0.0.0:22，没有 [::]:22
```

可选加固（未默认做，怕把自己锁在外）：`PasswordAuthentication no`（只用密钥）。
如果哪天真要关密码登录，**先确认 `~/.ssh/authorized_keys` 能登**，再改
`/etc/ssh/sshd_config.d/10-no-password.conf` 并 `systemctl reload ssh`。
