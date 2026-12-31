简体中文 | [English](README.en.md)

# Quant Trader

个人用的 A 股量化交易辅助终端。每天盘前自动扫市场选股、跑技术因子打分、调大模型做多角度分析，
再经风控和 ML 裁判过滤，最后给出一份「今日待办」决策清单。

**它不接券商，不会替你下单。** 实盘模式只是把你手工成交的记录存进 MySQL 做账，
所有「买入 / 卖出」建议都需要你自己去券商 App 执行。模拟模式是完整的纸上交易撮合。

> 这是自用工具，不是投资建议。因子评分和大模型分析都可能出错 —— 项目自带的 IC 分析
> 就显示 8 个技术因子里只有 2 个有正向预测力，其中 Aroon 甚至是反指。请把它当作
> 「帮你把功课做完的助手」，而不是决策依据。

---

## 功能

| 页面 | 作用 |
|---|---|
| **总览** | 今日待办（买/卖/预警/被拦四类，点开看决策原因）、资产与今日盈亏、净值曲线 |
| **持仓** | 模拟/实盘持仓明细；点击展开日线 K 图，标出成本线和你的真实买卖点；实盘附带**对账** |
| **行情** | 任意标的的 K 线 + 8 因子评分与理由 |
| **信号** | 历次 AI 分析产生的信号，按批次分组；展开看最终决策、选股依据、K 线、AI 原文 |
| **选股** | 全市场扫描结果与入选依据 |
| **交易** | 手动下单（模拟撮合 / 实盘记账） |
| **统计** | 收益、胜率、回撤等 |
| **回测** | 用当前因子权重跑历史回测，含逐笔成交与因子快照 |
| **策略** | 因子权重调节、参数网格搜索、**IC 因子有效性分析**、一键应用到选股 |
| **日志** | 每次分析的完整控制台输出，实时增量跟随 |
| **配置** | 标的池、选股/风控参数、LLM 与 API Key、邮件推送、**行情源健康**、**K线本地库存** |

### 分析链路

```
盘前 09:00
  ├─ 全市场扫描 → 成交额/量比/涨跌幅/ST 过滤 → 候选池
  ├─ 8 因子打分（布林线·均线EMA·KDJ+MACD·RSI/StochRSI·ARBR·Aroon·RSRS·主力资金流）
  ├─ 深度分析（TradingAgents-CN 多智能体：市场面/新闻面/基本面/社媒，ETF 自动裁剪）
  ├─ ML 裁判（LightGBM，14 特征）否决低胜率买入
  ├─ 风控（仓位上限/持仓数/置信度门槛/单日熔断/止损止盈）
  └─ 今日待办 + 邮件日报

盘中 每 5 分钟   价格同步 + 止损止盈线监控 + 到价提醒
盘后 16:10      结算、写当日盈亏、补齐 K 线库
```

---

## 架构

```
┌────────────┐   :8090   ┌──────────────┐  :8888  ┌─────────────────┐
│  浏览器     │ ────────▶ │ nginx (前端)  │ ──────▶ │ FastAPI (后端)   │
└────────────┘           │ Vue 3+ECharts│         │ APScheduler 调度 │
                         └──────────────┘         └────────┬────────┘
                                                           │
        ┌──────────────────────┬─────────────────┬─────────┴──────────┐
        ▼                      ▼                 ▼                    ▼
  ┌───────────┐        ┌─────────────┐   ┌────────────┐   ┌────────────────┐
  │  SQLite   │        │   MySQL     │   │  MongoDB   │   │ akshare-api    │
  │ 模拟账户   │        │ 实盘记账     │   │ 配置/日志   │   │ :8079 行情代理  │
  │data/quant │        │ home 库     │   │ K线/回测   │   │ 限流+缓存+熔断  │
  └───────────┘        └─────────────┘   └────────────┘   └───────┬────────┘
                                                                  ▼
                                                    东方财富 / 新浪（AkShare）
                                                    BaoStock（兜底源）
                        ┌──────────────────┐
                        │ TradingAgents-CN │  多智能体 AI 分析（外部仓库，挂载进容器）
                        └──────────────────┘
```

### 数据落在哪

| 存储 | 内容 |
|---|---|
| **SQLite** `data/quant.db` | 模拟账户：持仓、订单、信号、净值 |
| **MySQL** `home` 库 | 实盘记账：`holdings` `transactions` `account_summary` `daily_profit_loss` |
| **MongoDB** `quant_trader` | `user_config` 配置 · `api_keys` · `daily_bars` K线 · `screening_results` · `backtest_results` · `factor_ic_results` · `strategy_configs` · `price_alerts` · `analysis_log_runs`/`_chunks` |

---

## 部署

推荐 **WSL Docker 模式**：一条命令把前端、后端、行情代理、MySQL、MongoDB 全拉起来。
其它启动方式（生产服务器 / 精简 / 本地开发）见 [STARTUP.md](STARTUP.md)。

### 1. 准备配置

```bash
cp .env.example .env              # 填 LLM API Key、数据库连接
cp config.yaml.example config.yaml  # 标的池、风控、调度参数
```

`.env` 里**至少**要填一个 LLM 的 Key（`DEEPSEEK_API_KEY` 等），否则 AI 分析不可用；
其余功能（选股、因子评分、回测、K线）不依赖大模型。

`TRADING_AGENTS_PATH` 指向 [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN)
本地克隆路径 —— 不配置则深度分析降级，其余功能正常。

### 2. 启动

```bash
docker compose -f docker-compose.wsl.yml up -d --build
```

旧版 Docker 用 `docker-compose`（带连字符）。

| 服务 | 地址 | 说明 |
|---|---|---|
| 前端 | http://localhost:8090 | |
| 后端 | http://localhost:8888 | API 文档 `/docs` |
| 行情代理 | http://localhost:8079 | `/status` 看熔断状态 |
| MySQL | localhost:3306 | root / root，库 `home` |
| MongoDB | localhost:27017 | root / example |

### 3. 首次使用

1. 打开 **配置** 页，填 LLM API Key、调整标的池和风控参数
2. 点 **配置 → K线本地库存 → 预热 K线库**，把自选池和持仓的历史日线一次拉全
   （之后选股/分析/回测基本不再联网取 K 线，7 只标的 3 年约 1 MB）
3. 回 **总览**，点「⚡快速巡检」（单次 LLM 调用，几秒出结果）或「◉深度分析」（多智能体，较慢）

### 常用命令

```bash
# 查看状态 / 日志
docker compose -f docker-compose.wsl.yml ps
docker logs -f quant-backend-wsl

# 前端改动必须重建（后端有 watchfiles 热重载，改完等几秒即可）
docker compose -f docker-compose.wsl.yml up -d --build --force-recreate quant-frontend

# 跑测试
docker exec quant-backend-wsl python -m unittest discover backend/tests
docker exec -w /app quant-akshare-api python -m unittest test_breaker
```

---

## 行情数据

所有行情请求统一走 `akshare-api` 代理容器，不从业务代码直连数据源。代理做四件事：

- **限流**：两次上游请求至少间隔 400 ms
- **缓存**：K线 1 小时 / 实时行情 2 分钟 / 新闻 30 分钟
- **熔断退避**：连续失败 3 次就停止请求上游，冷却 30 秒起指数增长、上限 15 分钟；
  冷却结束放一个探针试探。按接口分别熔断 —— 实测东财的个股接口和 ETF 接口会分别被封，
  共用一个熔断器会让已恢复的接口被连坐
- **自动换源**：熔断不等于没数据。东财、新浪、腾讯、同花顺是各自独立的上游，
  一家被封不影响另一家，所以按顺序换源继续取，让分析跑完：

| 数据 | 源链 |
|---|---|
| 个股K线 | 东财 → 新浪 → 腾讯 → BaoStock |
| ETF K线 | 东财 → 新浪 → BaoStock |
| 资金流 | 本地指标库 → 东财 → 同花顺 |

被限流时顶部会出现状态带，配置页「行情源健康」显示每类数据**当前实际用的是哪家**，
换过源的标琥珀色。

两个换源期间的保护：

- **不写库**：各家前复权基准不同，混写会在价格序列里留下接缝。换源拿到的 K 线
  只在内存里用完就丢，本地库保持单一来源。只有首选源停摆超过 10 天才整段切换，
  且新源历史深度不足九成时拒绝切换（否则 ETF 三年历史会被换成几个月，回测就没数据了）
- **口径注明**：同花顺的资金流是全单口径，东财是主力口径（只算超大单+大单），
  两者不是一个指标。走备源时因子理由里会写明来源，不会按同一套阈值悄悄投票

历史日线落库 MongoDB `daily_bars`，读库优先、只补缺的那几天。除权除息会让前复权价
整段重算，靠增量拉取时留的 5 天重叠区间做校验，不一致就重建。

资金流与筹码分布落库 `daily_metrics`（按交易日批量取，一天 1 次调用拿回全市场，
只留自选/持仓/K线库/ETF成分股这一百多只）。资金流的主力净占比由大中小单分项现算，
过两道校验才采用：

- **买边合计 == 卖边合计**（每笔成交买卖各记一次，两边各自等于全天成交额）
- **成交额与本地 K 线库吻合**（实测偏差 0.03%，超 10% 整行弃用）

这不是形式主义 —— 上游返回的 `net_mf_amount` 字段就是靠这套对账查出与同行分项
矛盾到符号相反的（工行分项 -1.65 亿、该字段 +9.73 亿），现已弃用不取。

---

## 目录结构

```
backend/
  api/routes.py        67 个 REST 端点
  engine/
    screener.py        全市场选股
    qbot_strategies.py 8 因子打分 + K线取数
    bar_store.py       K线持久化（读库优先/增量补齐/跨源保护）
    analyst.py         AI 分析（深度多智能体 / 快速单次调用）
    umpire.py          ML 交易裁判（LightGBM）
    risk.py            风控规则
    paper.py           模拟撮合
    backtest.py        回测引擎
    factor_ic.py       因子有效性 IC/RankIC/ICIR/分层
    reconcile.py       实盘流水与持仓对账
    price_alerts.py    到价提醒
  scheduler.py         盘前/盘中/盘后定时任务
  tests/               56 项单元测试
akshare-api/           行情代理（限流/缓存/熔断），含 8 项熔断器测试
frontend/src/
  views/               12 个页面
  components/charts/   KlineChart / NavChart / PieChart / RealChart
  composables/         useEscClose
```

---

## 注意事项

- **实盘数据全靠手工录入**，没有券商对接。一处份数敲错，成本价、盈亏、K 线上的
  买卖点位置就全跟着错 —— 持仓页底部的**对账**面板会校验流水与持仓是否自洽，
  发现问题只提示、不自动改数据
- **因子评分别只看总分**。策略页的 IC 分析能告诉你哪些因子在你的标的池上真的有
  预测力；标的少于 8 只时「按IC建议设置权重」会被禁用，那种样本下的结果基本是噪音
- **回测已按次日开盘价成交**，避免用当日收盘价撮合造成的前视偏差；但仍不含冲击成本
  和滑点，结果偏乐观
- 深度分析每只标的约几分钟（受 LLM 并发限制），快速巡检几秒。分析进行中不要改动
  后端文件 —— 热重载会杀掉正在跑的任务
