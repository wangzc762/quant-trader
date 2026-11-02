## 待续

> 数字都是写作时点（2026-11-02 15:2x）的；下次改前用
> `git rev-list --count 0bfb83f..HEAD` 与 `grep -rc 'def test_' backend/tests | awk -F: '{s+=$2} END{print s}'` 重取。

1. **盘前链路基线（已验证，不用再逐条验）**：08:20 依赖预检 `bars`/`metrics` 连续 6 天 `ok`、
   `missing=0`；10-27 15:25 的 `bar_warmup` `failed=0/stalled=0`；11-02 08:50 盘前 20.8 分钟、
   15 条信号 `instrument_type` 全部非空、候选 0 只债券 ETF。**只盯变化**：`bars` 变 `skipped`、
   盘前又超过 30 分钟、候选里重新出现 511xxx/518xxx。
2. **ETF 分类维护**：新增红利/低波 ETF 若名称不带「红利/低波/股息/现金流/价值」，
   把代码追加到 `screener._STRATEGY_ETF`；纯宽基追加 `_BROAD_ETF`；未知 ETF 默认
   `etf_sector`（防御档不放行），这是故意保守的方向。
3. **资金流因子的行为影响（继续盯）**：因子复活后候选评分普遍下移（10-23 回放：512700
   0.666→0.597 跌破买入线、563020 0.685→0.580）。若候选骤降先看 metrics 阶段
   `coverage` 是否又掉了，而不是先怀疑评分权重。
4. **chip 已决定摘掉评分口径（待改代码）**：生产 `chip_signal_meta` 不存在、
   `factor_weights` 9 项里没有「筹码分布」、chip 阶段 64 标的/2 算出/62 跳过，
   `chip_ingest.py:148` 明确「ETF 不是股票，没有筹码分布」。用户已授权自行决定 →
   **从评分口径里显式删掉「筹码分布」项、`default_weight` 1.0→0；股票筹码与页面展示保留。**
   改完看 `screening.factor_weights` 是否变成 8 项、评分是否无变化（该项本来就恒 None）。
5. **日报 partial 读法**：`summary.data_quality` 只有 `bars`、`metrics` 两个键；`stages` 也只有
   日线/指标两段，news/chip/etf_share 只在非 succeeded 时进 `warnings`。看到 partial 先读
   `bars.failed_codes` 与 `metrics.coverage`。10-26 那次 partial 是 600519/000858 停在 10-23
   （自选股冷门源），属有意为之。
6. **复盘分桶名不够准**：`signal_review._TYPE_LABELS` 把 `etf_sector` 显示成「行业ETF」，
   但这一档还含债券（511090/511130 30年国债）、商品、跨境 ETF。样本多了以后看这一桶的
   命中率时记得是混合口径；要拆得先有二级 `theme` 字段。
7. **拦截复盘的数字与时间线**：10-23/10-26 被拦买入是 **8 条**（5+3；加 10-27 的 512200 共 9 条），
   不是「9 条在 10-23/10-26」。当前 `blocked` 是 **17 条（卖出 16 + 买入 1）、拦对 47.1%**，
   几乎全是卖出记录，别把「卖出拦对率」当防御档成绩单。按 16:20 复盘、16:30 日线发布推算：
   **11-02 16:20 进 10-23 的 5 条 → 11-03 进 10-26 的 3 条 → 11-04 进 10-27 的 1 条**；
   真正的读数是 `avoided_loss_pct` vs `missed_upside_pct`。07 月那批「单日亏损超限」卖出是
   10-20 之前「空仓也发卖出信号」的 bug 留下的，读历史时要知道不是现行逻辑。
8. **`etf_share` 链路自身有个矛盾要查**：10-28～10-31 的 `calendar_refresh` 每天都是
   `{"date": ..., "before": 174, "after": 364, "added": 190}`（补前一天），11-01/02 才是
   `filled: "[]"`（正常）。但 10-27 15:25 的 `post_market_data.etf_share` 报「取到 364/入库 364」，
   次日 catchup 对同一天却读到 `before=174` —— 要么 upsert 键含日期问题、要么有重复行。
   注意 `filled` 永远是 JSON 字符串（非空也是），前端要二次 `JSON.parse`。
   代码上限是 `ETF_SHARE_CATCHUP_DAYS=3`（不是 5）。
9. **ETF 资金流覆盖 50/367 是设计，不是缺陷**：只有「核心标的里的 ETF + 最近一期候选 ETF」
   会展开成分股并入库它们的资金流，其余 ETF 该因子本来就取不到（东财个股口径不覆盖 ETF），
   评分按中性处理。逐只 warning 已在前 20 只后降为 debug（`9daa212`）。
   要把覆盖拉到全池，得先把几百只成分股的资金流入库——属于「扩名单」不是「修 bug」。
10. **同题材限流**：`screening.max_per_theme` 默认 2，题材由 `_etf_theme` 从名称关键词取。
    实测 `theme_dedup.replaced`：10-28=7、10-29=3、10-30=5、11-02=4（10-27 那篇该字段为 null，
    字段是 10-28 才落库的）。若两个真正不同的指数被合并，把区分关键词加进 `_THEME_KEYWORDS`。
11. **选股页的「可买」分两层、金额分三层**：`summary` 有 `regime` / `regime_allow_broad_only` /
    `regime_blocked_count` / `buyable_in_regime_count`，候选有 `regime_blocked`；
    金额有 `total_recommend_amount_allocated` / `_buyable` / `_in_regime`。
    10-27 实例：4,159.40 分配 / 2,705.50 过线 / **1,870.40 真能买**（3 可买、2 真能买）；
    11-02 是 12 可买 / 0 真能买（防御档把个股与行业 ETF 全拦）。
12. **首页「数据体检」条**（`/api/scheduler/freshness` + `/api/scheduler/data-status`）：
    读最近一次 `dependency_preflight`，超过 26 小时没更新会变黄并显示「预检已 N 小时未更新」；
    `data-status` 会给出 `pre_market` 的 ok / no_trading_day / 待运行 / failed / 过期与原因。
    **仍待验**：第一次真失败时，`pre_market_real/sim` 是否 10 分钟后出现第二条
    `trigger_type=retry` 的记录；节假日是否显示 `no_trading_day` 而不是空白。
13. **8 路并行首测（11-03 08:50）**：11-02 的 20.8 分钟是 `analyze_parallel=6` 跑出来的；
    09:2x 调到 8（代码上限也是 8）。核对 `duration_ms` 是否进一步下降、`failed` 是否为 0、
    日志有没有 `429`/`rate limit`；出现失败或限流就调回 6。
14. **ML 裁判攒样本**：`5678edc` 修了「回测结束不平仓」，样本从 95/12 涨到 106/18，阈值是
    30 样本 + 20 正样本。要训练就多跑长区间回测让止损/止盈触发（10-30 的 05-06～10-23
    那篇 +4.15%、回撤 9.35%、7 笔卖出就是样本）。训练后 `umpire_model.joblib` 才有内容，
    裁决才会真的 VETO。

## 已处理（免得再翻旧账）
- 模拟台账里的 5 笔测试单（11-02 13:56–14:05、512480、净 300 股、现金 999,750）已连同
  对应的 5 条 sim 信号一起清掉，`account.cash` 复位到 1,000,000；`signal_review` 不过滤 mode，
  不清会把 16:20 的 `execution` 读数带偏。
- `_snapshot_expired` 只认 `generated_at/reviewed_at/updated_at`、而生产写的是 `computed_at`
  → 旧快照永远判不出过期；已在 `9abd54c` 修（现在优先认 `computed_at`）并补了 2 条用例。
- `/app/CODE_VERSION` 曾落后仓库 10 个提交（bind mount 跑新代码、台账记旧版本）；
  15:17 已用 `9abd54c` 重建 backend/scheduler，容器内 `CODE_VERSION` 与 HEAD 一致。
