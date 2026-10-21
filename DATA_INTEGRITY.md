# 数据口径与完整性规则

这份文档记录系统里几条**容易被误解成「数据坏了」的规则**。它们都是 2026-10
那轮排障里逐条定下来的，每条后面都跟着一次真实事故。改代码前先读一遍，能省
掉很多「为什么选股零候选 / 为什么评分不动」的排查。

---

## 1. 成交额：三个来源，三种口径

盘前选股要按「流动性」筛标的，但**盘前没有当日成交额**——行情源在开盘前后会
把当日成交额重置为 0（新浪实测：09:00:18 抓 401 条，成交额全部为 0；
08:5x 抓 1706 条是正常的昨日数据）。所以 `amount` 这一列的来源分三种：

| `amount_is_proxy` | `amount_proxy_kind` | 含义 |
|---|---|---|
| `False` | `""` | 行情源给的当日成交额，直接可用 |
| `True` | `"prev_settled_amount"` | 用**上一交易日已定稿**的成交额兜底 |
| `True` | `"market_cap"` / `"shares"` | 用流通市值/份额做流动性代理（老逻辑，仅 ETF 备源） |

规则：

- 兜底只发生在「当日成交额为 0 或缺失」的行，真实有值的行**绝不会被改写**。
- 兜底来源按顺序取：`daily_bars` 里上一交易日**已定稿**的成交额 →
  `universe_amounts` 快照（全市场，1700 只左右，盘前兜底用）。
- 快照由每次 `run_screening(save=True)` 在**补数之前**存下（一天一份，
  `_id` 是日期）；如果当天拿到的最新成交额里「大于 0 的行数不到一半」，
  这份快照**不写**，避免故障时刻把好数据覆盖成坏的。
- 快照保留 30 天（`backend/retention.py::prune_universe_amounts`）。

事故：2026-10-12~16 连续 5 个交易日实盘选股 0 候选，就是因为新浪源在
09:00 后把成交额整列归零，而门槛是 `amount >= 5e7` → 全市场 100% 被砍掉。
零候选当时还不落库，所以没人发现。

## 2. K 线：当日那根分「定稿 / 未定稿」

`daily_bars` 里同一只标的、同一天只有一条（按 `code+date` upsert），但它可能
被写入两次：盘中写一次（累计成交额、当时的价格），收盘后再写一次（终值）。

- 收盘前（15:00 之前）写入的档带 `partial: true`；收盘后写入的是 `false`。
- 历史存量没有这个字段，判据退回「写入时间早于当日 15:00」——与
  `settled_amount()` 同一口径。
- 收盘后的 `post_market_data → bar_warmup` 会检查最新一根是不是未定稿，
  未定稿就重抓覆盖。**只按日期判断新鲜是不够的**：`is_fresh()` 只看日期，
  「今天已有那根」会被当成新鲜而跳过。

事故：2026-10-21 13:19 跑选股时，qbot 因子顺手把 40 只候选的盘中档落库
（`updated_at=13:19:40`）。若不修，15:25 的预热会认为「今天已经有 K 线了」
而跳过，那 40 只的当日收盘价与成交额就永久停在 13:19 的中间态，回测、因子
IC、信号复盘全都会读到它。

## 3. 市场宽度：样本不够就不写

`market_meta._id="breadth"` 是 `market_regime` 判断「是不是全面下跌」的输入，
< 0.20 会直接切到防御模式（停掉所有新开仓）。所以它的门槛很严：

- 样本行数必须 ≥ 200，且 ≥ 最近的历史高水位 × 50%（高水位存在
  `market_meta.etf_universe:*` 的 `max_rows`）。
- 写入时带上 `rows` 字段；读侧（`market_regime._breadth`）也要求
  `rows >= 200`，没有 `rows` 的旧文档一律不采信。

事故：测试夹具的 3 只「全部上涨」被写成 `breadth=1.0`，加上分页被限流时的
几十条样本，把大盘择时带偏过。测试包现在会在导入时把
`screener._record_breadth` 换成空实现。

## 4. 行情源完整性：低于高水位 80% 就当截断

- 新浪 ETF 分页用 `SINA_PAGE_SIZE=100` 逐页抓，空页会重试 3 次；如果空页出现
  在「第一页」或「刚好满页之后」，判为被提前掐断并报错换源。
- 调用方（`_fetch_via_akshare_etf`）对每个源都比对历史高水位：条数少于
  `max_rows × 80%` 判为截断，不用这份数据，继续换下一个源。
- 高水位按**源**分开存（`market_meta._id = "etf_universe:<源名>"`），不同源
  之间不会互相误杀；只有拿到更多行时才抬高。

事故：新浪限流后返回 5 条（正常 1700 条），旧代码当成「完整市场」用了 ——
选股因此「合法零候选」，看起来像市场没机会。

## 5. 数据缺口：从哪儿补

生产 `ADMIN_API_ENABLED=false`（管理写接口默认关闭），下面两个 CLI 是**唯一**
的补数通道：

```bash
# 换手率/资金流等指标回填（筹码因子算不出来时先跑这个）
docker exec -w /app quant-backend python -m backend.jobs backfill --days 180 --kinds basic --yes

# 筹码因子重算并落库
docker exec -w /app quant-backend python -m backend.jobs chip --yes
```

两个命令都要求显式 `--yes`（不给就退出码 2），`--dry-run` 只统计不写。

事故：`daily_metrics` 里换手率只有 11 天历史，而筹码因子要求 ≥ 60 根 K 线
且换手率覆盖 ≥ 90% → 连续多天「算出 0」却记成功。回填 180 天后算出 2 只、
入库 116 条。

## 6. 「什么都没做」不许记成功

阶段返回值里带 `ok: False` / `errors` / `skipped` 会被 `job_defs` 翻成
`failed` / `skipped`，不再默认 `succeeded`：

- `bar_store.warmup`：跟踪标的一只都没更新 → `ok=False` + `failed_codes`。
- `metrics_ingest.ingest_day`：任一类 0 行入库 → `ok=False`（`suspend` 允许 0）。
- `chip_ingest.refresh`：全部算不出来 → `ok=False` + 样本标的、K 线根数、
  换手率天数、补救命令。
- `news_ingest.ingest`：五个源全空 → `ok=False`。
- `metrics_ingest.ingest_etf_share`：两个交易所都失败 → `ok=False`；
  一边失败一边成功 → 入库照常但该阶段记 failed（份额因子缺半个市场）。

## 7. 相关回归用例

| 文件 | 盯住什么 |
|---|---|
| `backend/tests/test_settled_bars.py` | K 线定稿判定、盘中档必须重抓 |
| `backend/tests/test_screening_data_integrity.py` | 成交额兜底、分页截断、高水位、零候选落库、市场宽度门槛 |
| `backend/tests/test_stage_visibility.py` | 阶段自报失败、嵌套 detail 不被丢、新闻/份额/相关性可见性 |
| `backend/tests/test_market_regime.py` | 宽度样本门槛与择时输入 |
| `backend/tests/test_retention.py` | 快照与台账的保留清理 |
