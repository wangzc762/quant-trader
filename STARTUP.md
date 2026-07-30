# 启动方式

四种启动方式，按使用场景选。日常本地开发/测试用**方式 1**。
项目介绍、架构和配置说明见 [README.md](README.md)。

> 开始前先准备好配置文件，四种方式都需要：
> ```bash
> cp .env.example .env                 # LLM API Key、数据库连接
> cp config.yaml.example config.yaml   # 标的池、风控、调度
> ```

---

## 1. WSL Docker（推荐，自带依赖）

一条命令把前端、后端、行情代理、MySQL、MongoDB 全拉起来，不依赖任何已有的外部服务。
测试实盘买卖流程也用这个。

```bash
docker compose -f docker-compose.wsl.yml up -d --build
```

Docker 是旧版则用 `docker-compose`（带连字符）。

| 服务 | 地址 | 备注 |
|---|---|---|
| 前端 | http://localhost:8090 | 注意不是 8080 |
| 后端 | http://localhost:8888 | API 文档 `/docs` |
| 行情代理 | http://localhost:8079 | `/status` 看熔断状态 |
| MySQL | localhost:3306 | root / root，库 `home` |
| MongoDB | localhost:27017 | root / example |

检查：

```bash
docker compose -f docker-compose.wsl.yml ps
docker logs -f quant-backend-wsl
curl http://localhost:8888/
curl http://localhost:8888/api/mysql/holdings
```

---

## 2. 生产服务器部署

用于 Linux 服务器上已经跑着 MongoDB、MySQL 和 TradingAgents-CN 的情况 ——
本模式**不自建**这些服务，而是接入现有容器网络。

```bash
docker compose up -d --build
```

前置条件：

- `.env` 已配置（MongoDB 主机默认 `mongodb_container`，MySQL 默认 `mysql`）
- TradingAgents-CN 已克隆到 `.env` 里 `TRADING_AGENTS_PATH` 指向的路径
- Docker 网络 `mongodb_default` 和 `mysql_default` 已存在（compose 里声明为 `external`）

前端 `http://<服务器IP>:8090`，后端 `8888`。

> 这个 compose 里**没有** akshare-api 行情代理容器（只有方式 1 有）。
> 缺它时后端会退回本地直连行情源 —— 没有集中限流和熔断，容易被数据源封。
> 如需代理，把 `docker-compose.wsl.yml` 里的 `akshare-api` 服务段落搬过来，
> 并给后端加上 `AKSHARE_API_URL=http://akshare-api:8079`。

---

## 3. 精简启动（只跑应用本体）

不需要外部 Docker 网络，只起后端和前端：

```bash
docker compose -f docker-compose.simple.yml up -d --build
```

不带 MongoDB、MySQL 和 TradingAgents-CN。界面和模拟账户能用，依赖这些服务的功能
（配置持久化、实盘持仓、AI 深度分析、K线库）会降级或返回空。适合只想看看界面。

---

## 4. 本地开发（不用 Docker）

```powershell
.\scripts\start-dev.ps1     # Windows
```
```bash
sh scripts/start-dev.sh     # Linux / macOS
```

FastAPI 跑在 `http://localhost:8888`，Vite 开发服务器在 `http://localhost:5173`（带热更新）。

---

## 运行时依赖

必需：

- Python 3.11
- Node.js 20
- SQLite（模拟账户，文件在 `data/quant.db`，无需单独安装）

按功能可选：

| 依赖 | 缺了会怎样 |
|---|---|
| MongoDB | 配置、API Key、K线库、选股/回测/IC 结果、分析日志都不持久化 |
| MySQL | 实盘持仓、成交流水、账户汇总、每日盈亏不可用（模拟账户不受影响）|
| TradingAgents-CN | 深度分析降级；快速巡检和因子评分不受影响 |
| LLM API Key | 所有 AI 分析不可用；选股、因子、回测、K线仍正常 |

行情数据来自 AkShare（东方财富/新浪）与 BaoStock，无需 Key；Tushare 可选。

---

## 常见问题

**改了前端没生效** —— 前端是构建进 nginx 镜像的，必须重建：

```bash
docker compose -f docker-compose.wsl.yml up -d --build --force-recreate quant-frontend
```

后端有 watchfiles 热重载，改完等几秒即可。但注意**热重载会杀掉正在跑的分析任务**，
分析进行中不要动后端文件。

**行情数据拉不到 / K线停更** —— 多半是被数据源限流了。看配置页「行情源健康」，
或 `curl http://localhost:8079/status`。熔断期间会自动降级到 BaoStock，冷却后自动恢复；
确认上游已恢复可以点「立即解除熔断」。

**在 git worktree 里跑 compose 会抢走容器** —— compose 用相对路径挂载 `./backend`，
在 worktree 目录下执行会把共享的 `quant-backend-wsl` 重指到那个 worktree，
导致主工作树的改动进不了容器。始终在项目根目录执行 compose 命令。

**跑测试**

```bash
docker exec quant-backend-wsl python -m unittest discover backend/tests
docker exec -w /app quant-akshare-api python -m unittest test_breaker
```
