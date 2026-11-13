# 交接说明（2026-11-02 11:3x 更新）

## 前端整站改版 v3「墨蓝工作台」（已合并、已上生产）

- 用户 11-02 的要求：「大改前端页面、整体设计风格都要改」，先只在分支 `ui/v3` 上做；**11:20 用户确认后合并**
  到 main（快进，`d8f36fe..ff2ece3`）并重建了生产 frontend，8090 现在是新皮肤。
- 设计：暗色 `#0a0d13` 底 + `#10151f` 卡片 + 靛紫 `#8b84ff` 强调（亮色 `#f5f6f9`/`#fff`/`#635bff`）；
  侧栏 248px 分组导航、顶栏 58px 毛玻璃、卡片 18px 圆角、页头改「中文标题 + 英文小标」、按钮/表格/标签统一。
- 改动面：`frontend/src/styles/tokens.css` 重写；`App.vue` 末尾一层 v3 覆盖（旧选择器保留，兼容层把
  `--amber`/`--text-dim` 等映射到新 token）；`StatCard.vue` 重做；16 个视图/组件的琥珀色与 rgba 白描边换成 token/
  `color-mix`；`useChartPalette.js` 与 `RealChart.vue` 改靛紫；空状态统一成圆章图标；低置信度不再用红色。
- 验证：`Ran 1933 tests / OK (skipped=24)`；13 页 × 暗/亮 × 1600/390 无横向溢出、无 JS 报错；生产 8090 实测
  `--qt-accent=#8b84ff`、卡片 `18px`、页面标题「总览 DASHBOARD」。截图在 `D:\project\quant-trader\.shots\v3\`。
- 预览站 `http://192.168.2.37:8091`（容器 `quant-frontend-ui3`）还留着，当作下一版改动的 staging；
  重建命令见 git 历史里的脚注，或：`docker build --build-arg QT_CODE_VERSION=<sha> -t quant-frontend:ui3 ./frontend`。
- 注意：`tokens.css` 的变量名变了（`--qt-*`），老页面里若还写死 `#f0a500`/`rgba(255,255,255,…)` 会显旧；
  改新页面时统一用 token。

## 现状
- 生产：`192.168.2.37`。部署目录 `/home/wzc/quant-trader` **不是** git 仓库；仓库在
  `/home/wzc/code/quant-trader`，HEAD 以那里的 `git rev-parse HEAD` 为准（本文档提交后还会前移）。
  当前：HEAD `7426eb8`（文档），backend/scheduler 镜像 `ecf21a9`，frontend 镜像 `6a7cd85`（以容器
  `/app/CODE_VERSION` 为准）。**6 个 quant 容器** healthy（frontend / frontend-ui3 / backend /
  scheduler / akshare-api / mongo），`/health/ready` 全 ok；容器全量测试 `Ran 2066 / OK (skipped=24)`。
- 本轮自 `0bfb83f` 起共 216 个提交（含本文档）：`9ed860b`（类型/持仓上下文落库 + ETF 资金流因子补数据）、
  `2930916`（快速分析失败路径引用未赋值变量）、`e86567f`（ETF 成分股只按最近候选展开）、
  `4f4bc55`（任务中心/选股/信号三页改用设计变量）、`2893348`（ETF 三分类 + 防御档放行红利低波）、
  `63588b8`（qbot 另一条 K 线取数路径漏改，策略 ETF 会走个股接口），
  盘后流水线那批：`8d2cda5`（预热按交易日判「今天没发布」，回填按当前名单判齐）、
  `9bee1dd`（测试跟随新判据）、`999754e`（ETF 日线用日期更新的源）、
  `5a14dcf`（ETF 跨源基准不一致时整段切源）、
  `7f5c365` + `aba3d1b` + `f230b97`（日报把盘后数据缺口升成 `data_quality`、解析二次编码、
  翻译成 `stages` 供任务中心展开），
  统计页那批：`54be9a8`（按标的类型的命中率拆分）、`05fe4e4`（命中率是 0~1 比例，别当百分数渲染）、
  `efedf57`（类型卡片自适应 + 说明「类型未知」来历），
  `1d82d2f`（模拟 tab 不再读实盘 MySQL，新增 `/api/paper/stats` 走 SQLite 台账）、
  `1b7fcc2`（零盈亏时不出 0~1 的假坐标系，给空态），
  `82dbac8`（盘前预检核对上一交易日的资金流/基本面是否到齐）、
  `14682f0`（复盘新增风控拦截的事后对错，统计页可见）、
  `a6516a0`（拦截理由归一补上生产里真实存在的四类）、
  `160d5e6`（拦截复盘按买入/卖出分开报拦对率）、
  `3618103`（复盘卡片不再锁 280px 高度，拦截复盘那块曾被裁掉）、
  `aab42e7`（复盘卡顶部先给几句结论 `lessons`）、
  `13090ab`（卖出平均收益为正时改说「止损偏早」）、
  `45c98ed`（复盘的 skipped 拆成 pending「还没走满 5 日」/ missing「缺 K 线」，加 `SCHEMA_VERSION`），
  `f9d5b69`（预热把「等今日日线发布」和「行情源停滞」分开报，日报不再天天喊「122 只停滞」）、
  `8cdfe55`（预检把「今天日线还没到 16:30 发布点」判成 skipped 而不是 failed）、
  `6486a00`（市场宽度极差 scale=0 时不再放行宽基/策略 ETF —— 否则是「放行但只能买 0 股」）、
  `07b5283`（ETF 不再请求注定失败的个股资金流接口：每只白等约 10 秒，盘前被拖到 40 分钟）、
  `d843eae`（ETF 份额次日 07:30 补当天缺的那一段）、`0cb962d`（「保证金」类无成分股 ETF 不算抓取失败）、
  `5f7aff8`（浅历史补洞按最老一根往前补到 90 天）、`7b95d74`（补深用例的顺序假设）、
  `9daa212`（ETF 资金流缺失日志只报前 20 只，整池选股不再刷屏）、
  `e3a8603`（选股候选同题材最多 2 只）、`f7135ae`（债券/货币并成一个题材，别占半张名单）、
  `12805a9`（选股页把「防御档再拦」算进「可买」）、`748f99c`（`allow_buy_broad` 判空）、
  `e9c5f45`（「建议买入合计」拆成 分配/过线/真能买 三层）、
  `818cd07` + `f0a8f57` + `5aac55e`（实盘建议与 MySQL 流水自动对账，拦下的不参与）、
  `aa23571`（统计页显示成交状态三桶）、`c6f1713`（caveat 不再复述三桶计数）、
  `4201bd7`（预热消息把 pending/waiting 合并成一句）、
  `e36af1f`（债券/货币/商品 ETF 在打分前剔掉，不再占深度分析名额）、
  `eace088`（总览指标改成一整条带分隔的指标带），
  之后这一轮展示层：`0d40be6`（配置页数字输入框收窄、保存按钮不再通栏）、
  `4b03da7`（监控列表行宽收进 860px）、`e1079f5`（侧栏底部时间与图标归位）、
  `85f96b7`（回测页主按钮收窄右对齐）、`7949230` + `b5e91a5`（日志级别片与控制台配色跟随主题，
  浅色下不再黑底灰字）、`fb268b5` + `fef05e1` + `781b498`（K 线横轴日期不再竖排、右侧留刻度、
  行情页 K 线加高到 600px）、`a135d8d`（空态统一：标题 + 说明 + 入口）、
  `2bd76e5`（订单页筛选加「日期」标签、原生日期控件跟随主题）、
  `1ee29a6`（日志控制台窄屏允许横向滑动，长行不再被裁）、
  `502ef51`（盘前分析并行上限 4→8，生产调 6 路：15 只候选从 50 分钟压到约 20 分钟）。
  10-30 之后：`5678edc`（回测结束强制平仓，不再留「只有买入、没有卖单」的持仓）、
  `e7f5344`（名额耗尽与「资金不足」分开报）、`b539217` + `347a1d9`（防御档必拦的标的先跳过资金分配，
  把名额留给真能买的）、`fa1a266`（盘前行情快照落库）、`12c7815`（档位感知回测路径）、
  `fd5973b`（测试不再写生产 readiness 记录）、`48fceff`（置信度只抬一次、取整两位）……
  再到 v3 改版（`5041a8b` 起的 28 个提交，合并为 `ff2ece3`），以及窄屏收口 20 个提交
  （`c1df6ef`…`ecae3b3`：404 页、净值图坐标、信号去重、行情价签、K 线表头、价格格式、费用预估、
  模拟盘成交价回填、5 路并行：持仓 T+1 说明/订单表手机列/回测 4 列）。
- 全量测试（容器内）：`Ran 1935 tests … OK (skipped=24)`（`9abd54c` 部署后重跑）。
- 用户交代：**判断权全部托管给实现方**（“以后都需要你自己判断，你自己做主，全部托管于你”），
  所以原「优先级 4 等用户拍板」的事项已自行决定并落地，见下。

## 优先级 4 的决定：ETF 拆成三类，防御档放行「宽基 + 分散型策略」

原实现只有一张 `_BROAD_ETF` 硬编码白名单，且分类错误：混进了 512010 医药、512880 证券、
510810 上海国企这类行业/主题 ETF，真正的红利 ETF（510880）又被标成宽基 —— 防御档
「只放行宽基半仓」于是放行了行业 ETF、拦住了红利 ETF（10-23、10-26 两次零成交里
510880/563020/512890 都是被这条错误口径拦下的）。

现在（`backend/engine/screener.py`）按「名称优先 + 代码表兜底」分三类：

| 类型 | 含义 | 防御档 |
|---|---|---|
| `etf_broad` | 纯宽基：沪深300/中证500/1000/2000/A500/上证50·180·指数/创业板/科创50·100/深证100 | 放行（半仓） |
| `etf_strategy` | 分散型策略：红利/低波/股息/价值/现金流 | 放行（半仓） |
| `etf_sector` | 行业主题、债券、商品、跨境；**未知 ETF 默认落这一档** | 不放行 |

- 名称判定顺序：债/货币/黄金/商品/跨境关键字 → 策略型 → 宽基。先判债券商品，
  避免「科创债价值ETF」这种名字带「价值」的债基被误放行。
- `ETF_TYPES` 是唯一口径：`risk._check_market_regime`、`screener`、`config`、
  `qbot_strategies`、`news_sentiment`、`sector_news`、`api/routes._detect_type`
  都改成用它，不再各自硬编码二元组。
- 选股过滤：`_type_enabled()` 让 `etf_strategy` 跟着「任一 ETF 类型」一起启用，
  配置里不需要新增选项（生产 `screening.instrument_types = ['etf_sector','etf_broad']` 已生效）。
- 前端：Settings/Trade/Signals/Screening 增加「策略ETF」标签，`Settings.detectType`
  与后端同口径（含名称关键字）。前端镜像已重建，产物里能搜到 5 处「策略ETF」。
- 新增 `backend/tests/test_etf_classification.py`（分类/开关/费率/复盘标签），
  更新 `test_defense_broad_etf.py`（策略型放行）、`test_stop_line_fallback.py`（510880→strategy）。
- 生产实测（容器内）：510880/512890/563020/515450/561580/159307 → `etf_strategy`；
  510300/510050/159919 → `etf_broad`；512010/512880/510810/512700/511090/159981 → `etf_sector`；
  当前防御档对 broad/strategy 放行、对 sector/stock 拦截。

## 优先级 1 的结论：又找到两处「数据没传到下游」
### 1.1 信号的类型和持仓上下文，从来没进过台账
- `signals` 表原本 29 列，没有 `instrument_type`；`storage.save_signal` 用**显式列清单** INSERT，
  清单外的键一律丢弃 → 0bfb83f 修好的类型只在内存里对风控生效，台账/API/复盘读回来永远是 `None`。
  `holding_cost/quantity/pnl_pct/weight_pct/name` 五个字段同病：`_enrich_signal_decision` 写了
  dict，表里没有列 → `routes._fill_signal_names` 的 `holding_name` 兜底永远为空。
- 现在表 36 列、`save_signal` 33 列；`/api/signals` 已能返回 `instrument_type` 与 5 个
  `holding_*`（历史行仍是 NULL）。`_build_error_signal`、风控的止盈/止损信号（实盘 + 模拟）
  都补了类型（持仓优先，否则 `_infer_instrument_type`）。
- `signal_review` 新增 `by_type` 分桶（个股/宽基ETF/行业ETF/可转债/类型未知，`candidate_type` 兜底），
  `REQUIRED_BLOCKS` 加了 `"by_type"`，`/api/signals/review` 已返回。当前样本：
  行业ETF n=12 命中 58.3%、宽基ETF n=1、类型未知 n=11（历史行没有类型）。

### 1.2 ETF 的「主力资金流」因子一整天是空的
- 生产证据：10-23 `daily_metrics` 里 fund_flow 只有 2 行（600519/000858）；东财个股资金流接口
  不覆盖 ETF（510300/510500/159919/510880/512800… 全是空），ETF 只能靠成分股加权，
  而成分股从没进过 `relevant_codes`。
- 根因：`relevant_codes()` 只展开 `core`（自选 ∪ 持仓）里的 ETF，生产 core 只有 600519/000858
  → **生产从未展开过任何 ETF 成分股**，`metrics_meta.relevant_codes` 的 369 只里只有 3 只非 ETF。
- 现在：把「最近一期选股候选里的 ETF」并入展开集合（≤25 只、7 天内有效，排除
  黄金/白银/原油/豆粕/期货/能源化工/国债/债/货币 这类没有股票持仓的），ETF 本身与成分股都进名单。
  结果 `relevant_codes` = 429（367 ETF + 62 非 ETF），`complete=True`；回填 10-23 后
  fund_flow/basic 各 62/62、覆盖率 62/62 无告警；512700/516310/563020/512800/512890 的 9 个因子
  全部有值。资金流取不到时也会 `logger.warning` 一次，不再静默缺席。
- 台账：`ingest_day` 的 summary 现在带 `coverage`（stored/expected，ETF 不计入分母）和
  「<50% 覆盖」告警——之前每天只剩 2 行也照样判 succeeded。

### 1.3 该因子的行为影响（需要盯）
资金流复活后候选评分普遍下移（10-23 回放：512700 0.666→0.597，已跌破 0.6 买入线；
563020 0.685→0.580）。下次选股候选可能变少、且偏向「资金面不流出」的标的；
若候选数量骤降，先看 metrics 阶段的 `coverage` 是不是又掉了。

### 1.4 三分类在真实候选上的表现（10-26 08:52 实盘 15 只逐只实跑）
`etf_strategy`：512890 红利低波ETF华泰柏瑞、563020 红利低波ETF易方达、159207 高股息、
159307 100红利、515100 红利低波100ETF景顺、561580 央企红利、515450 红利低波50ETF。
`etf_sector`：512800/516310/512700/515290 银行、159930 能源、511090/511130 30年国债、
159928 消费。宽基（510300/510050/159919 等）与「科创债/港股红利」这类会按名称关键字落到
`etf_broad`/`etf_sector`。注意 ETF 的真实简称很可能是「红利低波ETF华泰柏瑞」而不是「515450」，
判定必须把 name 一起传，纯代码兜底只覆盖 `_BROAD_ETF`/`_STRATEGY_ETF` 白名单。

## 第二轮：盘后流水线的三处判据 / 取数问题（10-26 下午自查）
### 2.1 「今天这根没发布」用日历天数判，周一必误报
`bar_store._today_bars_pending` 原来用「与今天差 ≤1 天」，周一日线只能是上周五（差 3 天）→
永远判「真缺口」；10-26 15:25 的 `post_market_data` 因此记 `bar_warmup ok=False`、
「跳过 122 只（今日K线未发布）」+ 367 只 ETF stalled，整个任务 partial。
现在判据改为「库存是否停在**上一交易日**」（`trade_calendar.last_trading_day`，拿不到日历时退回天数容差），
周一/节后第一天的缺口不再误报；真缺一天仍会报。回填也改成按「当前 relevant_codes」判齐，
不再让「那天名单里还是旧 110 只」把后来的 62 只判成缺。

### 2.2 ETF 日线停在上一个交易日：`fund_etf_hist_em` 退到新浪后没有当日
实测 `fund_etf_hist_em` 对 510300/512890/159915/511090 全部走 `sina_etf`，17:35 仍只到 10-23；
通用 `stock_zh_a_hist` 走腾讯（`tx`）当天就有 10-26，重叠 33 天前复权中位偏差 0.0000%。
后果：盘后 warmup 把三百多只 ETF 记成「今日K线未发布」，次日盘前分析读到昨天的收盘。
现在 ETF 两源各取一次、取日期更新的那支（`_etf_hist_preferred`）。
另：`510180`/`511110` 两源基准确实不同（重叠 5 天中位偏差 0.78%/2.02%），旧逻辑只合并在内存、
库存永远停在 10-23 —— 现在 ETF 一旦判定基准不同就整段切源（`_rebase_to` 仍保留深度守卫）。
处理完实测 370 只全部到 10-26（`bar_store.stats().newest == 2026-10-26`）。

### 2.3 筹码（chip）目前是死链，别指望它投票
- `chip_ingest` 需要 K线 ≥60 根 + 换手率覆盖 ≥90%，且 `refresh()` 只算沪深股票、跳过 ETF；
  生产 K线库里只有 600519/000858 有 782 根，62 只 ETF 成分股一根 K线都没有 → 每次「标的 63、
  算出 2、跳过 61」（这 2 只 = 自选股）。
- 更上层还有月检闸门：`chip_signal` 只在 `chip_signal_meta.validated` 有效（31 天内、IC 与 RankIC
  同号且 |RankIC| ≥0.03）时才给权重，而该集合**至今是空的** → 评分里筹码因子从未投过票
  （`evaluate_symbol` 的 signals 列表里根本没有「筹码分布」）。
- 结论：要么给 ETF 换成手率来源、要么明确摘掉这把尺子；本轮只记录，不擅自加功能。
- 已回填 basic（122 个日期 × 62 只）与 chip 现算的 122 行；`relevant_codes` 429 只（367 ETF + 62 非 ETF）。

### 2.4 日报把「数据缺口」翻译成人话并判 partial（`7f5c365`、`aba3d1b`）
以前 `daily_report` 只看任务状态：15:25 的 `post_market_data` 记一条 partial 就过去了，
`bar_warmup` 的「122 只 stalled / 2 只 failed」、metrics 只剩 2 行这些数字只活在阶段 detail 里，
没人点开就看不见。现在日报 summary 多一个 `data_quality`：

- `bars`：{status,ok,failed,pending,stalled,newest,failed_codes}，失败名单会从二次编码的字符串解开；
- `metrics`：{date, coverage, warnings}，`coverage` 里任一 kind `stored<expected` 会写一条
  「xxx 指标覆盖 a/b」；
- news/chip/etf_share 阶段非 succeeded 会写「{stage} 阶段 {status}」。
- 判级：原来只有任务失败/缺失才 partial；现在日线 `failed>0` 或任一「覆盖」告警也判 partial。
  即「任务都跑完了但数据没到齐」不再伪装成 succeeded。
- 生产实测（10-26 17:xx 直接调 `job_defs._job_daily_report({})`）：status partial，
  warnings `['日线未补齐 2 只']`，bars 的 `failed_codes` 是
  `['600519(停在 2026-10-23)', '000858(停在 2026-10-23)']`。
- 测试：`backend/tests/test_daily_report_quality.py` 8 条（二次编码、缺块、覆盖不足、健康态、
  日报 partial/succeeded 边界）。

### 2.5 统计页信号复盘：按类型拆分，并修掉「命中率 3%」的显示 bug（`54be9a8`/`05fe4e4`/`efedf57`）
- 复盘结果里 `hit_rate`/`beat_rate` 是 **0~1 的比例**（后端 `hit_rate = 命中数/样本数`），
  统计页却直接套 `pctFmt2()` 渲染成「命中 0.3%」「跑赢 0.5%」——数据没错，是展示口径错。
  现在单独用 `rateFmt()`（×100），`avg_ret_pct`/`avg_excess_pct` 这类已经是百分数的仍走 `pctFmt2`。
  生产实测：买入 3 条命中 33.3%、卖出 21 条命中 52.4%、全部命中 50.0% / 跑赢 50.0%。
- 新增「按标的类型」卡片（读 `/api/signals/review` 的 `by_type`，与信号页同一个分桶）：
  当前 宽基ETF 1 条（命中 0.0%）、行业ETF 12 条（命中 58.3%）、类型未知 11 条（命中 45.5%；
  instrument_type 落库之前的历史行）。卡片用 `auto-fit` 铺满，不再固定 6 列留空位。
- 来源：逐页截图时发现的显示异常——**只看接口数字看不出错，必须看渲染**。
  这类「比例/百分数混用」以后新增指标时还会再来，模板里凡是 `_rate` 结尾的字段都该走 `rateFmt`。

### 2.6 统计页在模拟 tab 下读的是实盘账户（`1d82d2f`、`1b7fcc2`）

模拟 tab 顶栏写「模拟账户 · 数据来源：内部 SQLite」，但页面数字来自 `/mysql/stats`
（实盘 MySQL 账户：总资产 69,341、累计 -30,658），模拟账户实际是 100 万本金、零持仓、零成交。
`Stats.vue` 只有一条 `api.getRealStats()`，从来没有按模式分支。

- 后端新增 `GET /api/paper/stats?days=N`：`summary` 用 `storage.get_account()` 的初始资金 +
  `portfolio.get_portfolio()` 的现金/持仓市值，`daily` 用 `storage.list_nav()` 推当日盈亏
  （首日无前值记 0，不能把一百万当成一天赚的）；字段与 `/mysql/stats` 同构。
- 前端 `Stats.vue` 按 `modeStore.mode` 选数据源；模拟模式隐藏「持仓市值/持仓成本」两列
  （台账只存每日总资产，拆不出来）、隐藏实盘持仓相关性卡片、汇总卡改「初始资金」、副标题标来源。
- 零成交时三条盈亏曲线全是 0，ECharts 会给出 0~1 的假纵轴、曲线压在 0 轴上像坏图 ——
  改为没有非零盈亏就出空态「账户尚无盈亏变动（没有成交，曲线是一条零线）」。
- 新增 `backend/tests/test_paper_stats_api.py`（3 条：净值推当日盈亏、summary 与初始资金一致、空台账不除零）。
- 生产实测：`/api/paper/stats` → 初始 1,000,000 / 总资产 1,000,000 / 0 只；页面上模拟 tab 显示 1,000,000，
  切实盘仍是 MySQL 的 5,893（且「持仓市值/持仓成本」两列只在实盘出现）。

### 2.7 指标「永远晚一天」是误会；真正缺的是「没人核对它到没到」（`82dbac8`）

排查 18:40 前后一度以为「盘前分析用的是两天前的资金流」，实测推翻了：

- 15:25 的 `post_market_data` 确实抓不到当天 —— Tushare 的 moneyflow/daily_basic 傍晚才发布，
  当天只能回退到上一交易日（10-26 15:25 抓 10-26 得 0 行，18:52 手工再抓就有 62 行）。
  这是**设计**，不是缺陷。
- 真正补「昨天」指标的地方是 **07:30 `calendar_refresh`** 的 metrics 阶段
  （`_refresh_metrics(None)` 用 `last_settled_trading_day()`）。生产 `scheduled_job_runs` 实测：
  10-24/10-25/10-26 07:30 三轮都 ingested `2026-10-23`（周末与周一早上的「最近结算日」都是周五），
  周二 07:30 会 ingested 周一 —— 所以 08:50 的盘前分析拿到的是**昨天**的数据，不缺。
- 我一度加了 `metrics_evening_sync`（18:40 再补一次当天），写完测试后确认它与 07:30 完全重复
  （只是早 13 小时），**已整体回退**，不新增任务、不多打 Tushare 配额。
- 留下的真问题：07:30 那轮**静默失败**时没人知道 —— 阶段照样 `succeeded`，只是 `detail.date`
  更旧，08:50 的分析就会拿更旧的数据算因子。于是给 `dependency_preflight` 加了
  `_metrics_freshness()`：按 `relevant_codes` 里的非 ETF 点名核对上一交易日的 `fund_flow`/`basic`
  是否到齐（ETF 不计入分母，它的资金流由成分股加权），缺就先当场 `ingest_day` 补一次，
  补不上才发告警 `data:metrics_missing:<date>`（恢复后自动清），并把预检判 partial。
- 生产实测（`82dbac8`）：`_metrics_freshness()` → `ok / 2026-10-26 / checked 62 / missing 0`；
  完整预检 → `succeeded`，stages = preflight ok、bars ok（17 只）、metrics ok（62 只）、
  suspend ok（全市场 8 只停牌、关注名单 0 只）。新增 `backend/tests/test_preflight_metrics.py`（10 条）。

### 2.8 风控拦截的「事后对错」（`14682f0`、`a6516a0`、`160d5e6`、`3618103`）

27 条 `decision_status=风控拦截` 的信号混在「按假设成交算命中率」的买入样本里，看不出风控本身值不值。
复盘新增 `blocked` 分块：买入被拦后 5 日跌=拦对（躲过亏损）、涨=错过；卖出被拦后涨=拦对（没卖飞）、
跌=白拦。理由按关键字归一成 7 类（大盘防御档 / 资金·仓位不足 / T+1 可卖为 0 / 集中度超限 / 已有持仓 /
涨跌停 / 其他），单独给 `avoided_loss_pct` 与 `missed_upside_pct`（正负不相抵）。
因为两边方向相反，又按买入/卖出分别报拦对率 —— 混算时 14 条卖出会把 1 条买错淹没。
生产第一次读数：15 条全是被拦的卖出/旧记录，卖出拦对率 42.9%、买入 1 条拦对 0%（错过上涨 4.29%）；
统计页「风控拦截复盘」卡片可见，卡片所在 `chart-wrap` 原本锁 280px 会把这块裁掉（`3618103` 改 auto）。

### 2.9 复盘卡先给「几句结论」（`aab42e7`、`13090ab`）

分块一多，读者还是要自己对数字下判断。`signal_review._lesson_lines()` 把结果翻成
最多 5 条带语气（ok/warn/info）的短句，按「下一步该看什么」排序：样本缺口 → 风控拦截
两个方向 → 买入命中率是否过半数 → 类型未知占比 → 未成交口径 → 持有信号。生产当前五句：
- warn 5 条信号缺 K 线（7 月的信号，标的多已退市），覆盖 89 条；
- warn 风控拦下 15 条：买入 1 条拦对 0%、错过上涨 4.3%；卖出 14 条拦对 42.9%；
- warn 买入 3 条只 33.3% 方向对、平均 -1.1%，选股这一段没显出边际；
- info 卖出 21 条 52.4% 之后在跌，但平均 +0.7%（涨的少数拉回均值 → 止损偏早）；
- info 持有 65 条 5 日平均 +0.4%。
`lessons` 进了 `REQUIRED_BLOCKS`：旧快照没有这块会自动重算，不用等两天过期。

### 2.10 「没走满 5 个交易日」不是数据缺陷（`45c98ed`）
复盘原来把两种完全不同的情况都记成 `skipped`：最近几天刚发出的信号（未来 K 线
还没长出来）和历史缺口（标的没 K 线）。看板上因此长期挂着一条假的「38 条缺 K 线」。
现在 `_forward_gap()` 拆开：`pending`（未来 K 线不足 `days` 根，会自动计入）、
`missing`（K 线为空/太短，是真缺陷）。生产实测 127 条分析信号：`pending` 33、
`missing` 5、覆盖 89 条，结论与拆前一致但不再误导。
`schema_version`（当前 2）随结果落库，`latest()` 遇到旧版本快照会现场重算——
口径变了（不是只加了一个分块）时，改这个常量即可让所有旧快照失效。

### 2.11 盘前预检的日线关被自己的 pending 判据跳过了（`8cdfe55`）

`_bars_freshness` 复用了 `_today_bars_pending(target)`。那个函数的语义是「库里停在上一
交易日算不算正常」，回答的是盘后预热的问题；而预检问的是「target 这一天的日线到齐没有」。
于是 10-27 08:20 出现：`target=2026-10-26`（昨天，日线昨晚 17:35 就补过了），判据却说
「尚未发布」，整个 bars 阶段 `skipped` —— 关卡等于没设。

修法：新增 `bar_store.bars_publish_pending(target)`，只有 `target == 今天`、且未到 16:30、
且今天是交易日时才算待发布；昨天及更早的 target 缺了就是 `missing`。修完 08:24 在生产
实测 `_bars_freshness()` → `ok / 17 只 / missing 0`（旧代码那一刻报的是 skipped）。
顺带把两处依赖「真实今天」的测试改成注入时钟（`test_bar_pending_monday` 的日历回退、
`test_preflight_metrics` 的 18:00 前 pending），否则换一天跑必失败。

### 2.12 盘后只发布一半的 ETF 份额，会让变化率窗口跳过一天（`d843eae`）

10-26 的 `etf_share` 只入库 173 条（10-23 是 361 条）。查下来不是故障：Tushare 的
`fund_share` 在 15:25 只发布了一部分，17:35 再看仍然是 173 —— 剩下的当天不会补。
`etf_share_signal` 按「当前份额 vs 20 个交易日前的份额」算变化率，缺一天不等于算错，
但会让窗口悄悄变成 21 个交易日，而看板上什么提示都没有。

修法：把 `ingest_etf_share` 的抓取/入库拆成可复用的 `_share_rows_from`，新增
`catchup_etf_share(max_days=5)` 与日历刷新里的 `etf_share_catchup` 阶段（07:30 跑）：
只对「股票型 ETF ∩ 名单 ∩ 已有该日一格数据」的代码补数，最多回看 5 天，正常情况
`filled=0`（10-27 首跑补回了 10-26 的 188 条，361/361 齐）。
顺带修了 `is_no_equity_etf` 只认「货币/现金」不认候选名「保证金」（159001）的问题：
它的空持仓被记成「上游没应答」，让整个名单判不完整（`complete=False`），基线因此
永远补回 14 只早已不看的旧成分股。修完 `complete=True`，基线 430 只、`ever` 仍 444。

### 2.13 上游短时熔断不会触发告警（不是缺陷，是阈值语义）

10-27 09:38 起 akshare 代理熔断 `fund_etf_hist_em`/`stock_zh_a_hist`/`fund_etf_spot_em`，
前端顶部红字「已切换备用源」出现了，Mongo `alerts` 却是空的。查 `rule_ups_sources`：
`warn_threshold=8`、持续 15 分钟、`streak` 计数 —— 熔断在 09:52 就恢复，连续失败没攒够
阈值，而且中途 `half_open` 探活一成功就会把 `streak` 清零。判据本身是对的（短时熔断
有跨源兜底，告警会变成噪音），不改；但这个「只会看见横幅、不会留痕」的观察值得知道。

### 2.14 补洞只补 10 天，留下「新鲜但残缺」的 K 线（`5f7aff8`）

预检的「缺了就补」固定从 `target-10 天` 拉。标的是第一次进库时，这一次补洞
就把它钉死在十来根 K 线上；而 15:25 预热只看 `is_fresh(last)`，日期是新的就直接
跳过 —— 于是这些标的永远补不深，均线/区间类因子在残缺序列上照常算出数字。
10-27 实测库里有 13 只 6~37 根，其中 12 只是**真的新上市**（158051 从 10-19 起
只有 6 根），只有 515180 是缺历史（补深后 10→400+ 根）。

修法：`_repair_bars` 见到库里不足 `MIN_BARS` 就按 260 天补；`bar_store.warmup`
里的候选（`refresh_stored`）遇到 < `MIN_BARS` 先补两年再走原逻辑。
单测覆盖「补深窗口 = target-260 天」「正常历史仍只补 10 天」「浅历史候选在预热
时被补深」。**注意**：线上库里那 12 只新上市标的仍会显示为浅历史，这是真实的
上市时长，不要当缺陷再补。

### 2.15 实盘建议的「到底买了没有」从没对过账（`818cd07`、`f0a8f57`、`5aac55e`）

实盘信号只有调度器写的 `not_executed`（「只出建议」），人工真下的单在 MySQL
`transactions` 里，两边从来没对上 —— 复盘只能说「18 条历史记录没有成交台账」。

新增 `backend/engine/execution_sync.py`：按「代码 + 方向 + 信号日或之后 3 个自然日」
匹配，一条流水只认一条建议；被风控拦下的（`passed_risk=0` / `decision_stage=blocked`）
不参与对账；窗口没走完的保留原状，等下一轮。`signal_review.review()` 读信号前先跑，
结果里带 `execution_sync` 统计。首次上线：20 条待对账里 3 条匹配上 `filled`。

页面也补了 `成交状态` 一行（`aa23571`）：已成交 / 未成交 / 无台账 三桶，各带命中率
—— 之前后端算好的 `execution` 分块只有一句 caveat 露在页面上。当前读数：已成交 1
条（命中 100%）、未成交 5 条（60%）、无台账 18 条（`exec_status` 落库之前的历史行）。
`c6f1713` 把 caveat 从「复述三桶计数」改成只说纸面口径的影响，避免和上面的 chip 重复。

### 2.16 「被风控拦下」不是「不知道买没买」（`f7c25af` 之后）

`exec_status` 只有模拟盘撮合会写；实盘被风控拦下的信号这一列是空的，于是复盘把它们
算进「无台账 18 条」，读起来像「数据丢了」。拦下的信号从来没打算下单，单独记 `blocked`：
`_exec_label(raw, row)` 在空值时看 `decision_stage=blocked` 或 `decision_status` 含
「风控拦截」，`execution.blocked` 单独计数，页面「成交状态」多一个「拦截未下单」chip，
caveat 里也分开说。历史读数：拦下 15 条（含买入 1 条），无台账从 18 降到 3。

### 2.17 跑一次测试会往生产 Mongo 写东西（`7b35b0b`）

`backend/tests/__init__.py` 早就有「禁止外发」的桩（邮件、市场宽度、调度台账路径），
但**业务落库一直没拦**。10-27 实测：把库名换成空库跑全量，空库里多出 8 条
`daily_metrics`、1 条假 `news_items`（标题「T」）、被改写的 `metrics_meta.relevant_codes`
和 `market_meta.suspend_fetch`（日期被写成夹具里的 `2026-10-20`）。生产里 `suspend_fetch`
是停牌保护「数据源是否应答过」的唯一凭据，被改成 10-20 就会让今天的停牌保护看起来没跑。

修法不是把 `get_db()` 打成 None（会有 30+ 个存储层用例失去真库、全部报错），
而是在 `backend/tests/__init__.py` 里把整个测试进程的 `MONGODB_DATABASE` 改成
`quant_trader_test`：读写都落在同一个隔离库，生产库一点不碰；配套
`backend/tests/test_hermetic_env.py` 断言这层重定向。

## 第二轮：前端体验持续迭代（10-27 傍晚，用户点名「一直继续开发前端」）

这一轮只改前端，12 个提交，镜像 `a14cda3`。每轮都是「改 → 服务器重建 frontend 镜像 → puppeteer
访问生产 8090 截图/量尺寸核对」，脚本在 `D:\project\quant-trader\.shots\probe\`：
`shot.js`（桌面整页）、`mobile.js`（390px 窄屏 + 溢出清单）、`measure.js`（量关键元素宽度）、
`pages-m.js`（13 个页面在 390px 下有没有横向溢出）。用的本机 Chrome（puppeteer-core），不依赖生产。

- `c1df6ef` 未知地址给 404 页（此前空白）；净值曲线平盘时收紧量程；最新信号按标的合并（一只标的多条只留最新）。
- `6eef339` 行情页 chip 不再重复代码；订单日期控件暗色化；交易页显示可用资金/无持仓空态。
- `11a4e84` K 线头部名称与代码重复时只留一个；右侧留白避免最后一根日期被裁。
- `c01a517` 窄屏第一轮：状态条整行 + 说明截断；大盘/数据体检卡纵向堆叠；页头可换行。
- `ad37360` 手机端表格只留核心列：信号页留「代码/名称/信号/最终建议/风控」，选股页留
  「代码/名称/现价/涨跌幅/建议买入」。
- 后续几轮（`4a6f3f4`/`7f2d9a7`/`8900e3e`/`14b2778`/`a79e268`/`ff1202a`/`a14cda3`）把一个坑填完：
  **别给 `<table>` 设 `display:block`**（会破坏列宽计算，代码列被撑到半屏）；改用 `.table-wrap`
  横向滚动。同时收紧窄屏单元格内边距、限宽名称列、详情里的指标卡在 640px 以下改单列，
  否则展开行会把整张表顶宽。选股页的现价/涨跌幅在手机上移到详情标题里（`m-only`），
  表格只留三列后刚好放下 324px。
- 现状：13 个页面在 390px 下文档宽度都是 390（无整页横向滚动）；信号/选股两张表不用横向拖即可读。
- 这一轮的后半段（19 个提交，镜像 `06e2df0`）：
  - `2ca7d2e`/`5e7ea31`/`c86a4f1`/`184b055`/`202b137`/`c3ea224`：统计/任务/回测的宽表在手机上按「核心列」收，
    任务表放不下时给 `.table-wrap` 横向滚；日志页控制台里超长行不再顶宽整页。
  - `fd78fec`（+`4c26a7c`）：**ECharts 的配色跟着主题走**。新增 `frontend/src/composables/useChartPalette.js`，
    读 `tokens.css` 的 `--qt-*` 算出轴字/分隔线/提示框/面积色，净值、回撤、盈亏图都改用它 ——
    此前轴字写死 `#3a4a64`，暗色下几乎看不见。
  - `15c6604`/`c408a17`：配置页「模拟标的池」在手机上改成两列网格（代码/名称整行，类型与删除同一行），
    删除键不再被挤出卡片。
  - `3bf61c3`/`6d020e2`：**平板宽度（≤900px）也收一层**——选股页的市盈率/市净率/总市值/量比列
    （`hide-md`）、任务表的模式/计划列在平板上先收掉，否则卡片里要横向拖。
  - `06e2df0`：`◫` 这个字形字体里没有，持仓图标/空态在生产上显示成豆腐块，换成 `▣`。
  - `b8b1966`：回测历史表在手机上再收「区间/最大回撤」两列（新增 `hide-xs`，只手机生效）。
- 还没做的：亮色主题在手机上的少数灰字对比度（如 `--qt-text-3` 的小号说明文字）还能再深一档；
  回测页成交表 7 列在手机上仍靠容器横向滚；详情面板在 390px 的信息密度偏松——这些属于观感打磨，
  不影响功能。

- **第 27 轮（11-02 晚）**：`1283318`/`bc6e03c`/`b570726`/`06a7318` —— 平板档（641–1000px）此前从没测过：
  768 下侧栏因 v3 覆盖层仍是 248px（内容区只剩 520px），已恢复 68px 图标栏 + 20px 留白；手机抽屉宽度收回 236px。
  首页统计带在 ≤1024 改两列（模板内联 `repeat(4|5,1fr)` 的 `auto` 下界被「¥1,234,567.89」撑到 ~140px/列），≤900 图表行纵排。
  日志页可「载入更早」（每次 +1500 行 + keep-scroll），统计页给 n<5 的桶打「样本少」、拦截归因只在最大桶占比 ≥70% 时显示。
  实测：13 路由 × 暗/亮 × 1600/768/390 = 84 组合无横向溢出；768 逐页 `docW=768`。
  仍存疑：实盘 5 张统计卡在 1025–1200 是 4~5 列（当前金额未裁切，8 位金额会走 ellipsis）；
  日志「跳到命中」是 smooth scroll，约 1.2s 才稳定在视口内。

## 界面 v2（10-28 在分支 `feature/ui-overhaul` 开发，用户确认后合并 `dd16659`）
- 设计令牌整体重做（`frontend/src/styles/tokens.css`）：暗色换成中性石板 `#0d1117 / #151b23 / #1b232d`，
  亮色是配套的暖白；琥珀（`--qt-accent #f2a900`）只留作品牌强调，不再大面积铺底。
  新增/改名的 token：`--qt-line-soft`、`--qt-hover`、`--qt-shadow-card`、`--qt-accent-grad`、
  `--qt-radius-lg/xl`（16/22px）；旧名 `--bg/--text/--amber/--green/--red` 等在 `App.vue` 里全部映射到 `--qt-*`。
- 导航改为分组（交易 / 研究 / 系统），SVG 线性图标，选中态是「左侧 2px 琥珀条 + 半透明底」；
  品牌区换成 SVG 徽标 + 副标题。
- 顶栏三段式：运行模式 / 大盘状态 / 数据链路，长文案用省略号防溢出（熔断提示曾把顶栏撑破一行）。
- 组件统一：卡片 12px 圆角 20px 内边距、表头小号大写、输入框与按钮统一焦点态、标签统一胶囊。
- 图表配色跟随主题（`useChartPalette`），净值曲线 `1.000` 基准的 markLine 不再在右端印一个多余数字。
- 开发期预览是独立容器 `quant-frontend-ui`（8091，`--network quant-net`），合并后已删除；
  生产 8090 是 `dd16659` 构建，13 页在 1600/768/390 三个宽度都跑过无横向溢出、控制台 0 错误。
- 注意：磁贴/卡片里的数字仍是页面各自的字号，没有统一成 `--qt-fs-*`；下一轮若做「内容重排」
  再收。

## 2.21 盘前分析要 50 分钟，信号落在开盘之后（`502ef51`）

- 现场：10-27～10-30 的 `pre_market_real` 分别耗时 40.2 / 41.4 / 43.9 / 50.1 分钟，
  08:50 起跑、09:30～09:40 才结束 —— 9:30 开盘时买卖建议还没出来，等看到时标的价格已经动了。
- 归因：单只 ETF 的深度分析要 6.5～8 分钟（2 个分析师 + 1 轮辩论 + 1 轮风险讨论，每步一次
  LLM 调用）；15 只候选、`analyze_parallel=2` → 约 50 分钟。`deep_analyze_limit=15` 全额深度，
  `max_debate_rounds` / `max_risk_discuss_rounds` 已是 1，没有再砍的余地。
- 实测：容器内 4 只 ETF 用 4 路线程池并发跑，整轮 476 秒、无 429、无明显串行化
  （单只仍是 7～8 分钟，但 4 只同时进行）。→ 并行数就是几乎线性的加速比。
- 处置：`backend/scheduler.py` 并行上限 4 → 8；生产 `screening.analyze_parallel` 由 2 调 6
  （`PUT /api/settings/screening`，Mongo `user_config` 已生效，`/api/settings` 读到 6）。
  预期 15 只候选约 20 分钟，09:10 前收工。配置页输入上限同步到 8。
- 若明天仍慢：再往前的杠杆是 08:35 起跑（预检 08:20，中间有 15 分钟余量）或把 `analyze_parallel`
  提到 8；若日志出现 429，则回退到 4。

## 2.22 回测结束从不平仓，导致「胜率 0、裁判无样本」（`5678edc`）

- 现场：生产 `backtest_results` 12 篇全 `status=done`，但 `orders` 里**一条卖出都没有**
  （44 单 / 33 单 / 30 单的那几篇，`sells=0`、`buy_with_feat=0`）；回测页「总交易 0、胜率 0」。
- 根因：`BacktestEngine.run()` 跑完最后一天直接 `_build_result("done")`，没把还持有的仓位
  按收盘价平掉 —— 盈亏只留在 `nav_curve` 的市值里，不产生「卖出」订单、没有已实现 pnl。
  连带后果：`_calc_metrics` 的胜率/盈亏比恒为 0，ML 裁判 `_build_dataset` 也只能从
  「买入→卖出」配对里取样，永远凑不够 30 样本。
- 处置：新增 `BacktestEngine._close_all_positions(date, reason="回测结束平仓")`，在 `run()` 末尾调用：
  按最后一天收盘价逐只卖出、清空持仓，并**回写当日 nav**（卖出会扣佣金/印花税，
  不重算的话 nav 和 cash 对不上）。测试 `test_core.TestBacktestFinalLiquidation` 两条。
- 实测：新跑一篇（510300/512890/600519，09-01～10-23）→ 8 单里 3 单「回测结束平仓」
  （pnl +3643 / +2111 / -2216），metrics `total_trades=4, win_rate=50.0`；
  裁判 `available_samples` 95→99、正样本 12→14。
- 注意：旧文档仍是「无卖出」的历史数据，不会自动补；要攒样本得重跑回测。

## 2.23 防御档下，资金被「注定买不了」的标的占走（`b539217`、`347a1d9`、`e7f5344`）

- 现场（11-02 08:50）：15 只候选里 601555 东吴证券（个股）分到 766 元排在前面，随后被风控
  按「大盘防御」拦下；真正可买的宽基 ETF（563360/159338）却因为额度已排满拿 0 元，
  台账写成「资金不足或低于一手」——预算和名额都被注定拦截的标的吃掉了。
- 处置：
  - `screener._attach_recommendations(..., regime_allow_broad)`：分配前先按
    `_blocked_by_regime`（与 `risk._check_market_regime` 同口径）把标的标记为
    `_pre_blocked`，名额与预算只发给能买的；被跳过的说明是
    「防御档暂停新开仓（只有宽基/策略 ETF 可买）」。
  - `_build_multi_round_doc(..., regime_allow_broad=None)`：多轮路径由调用方显式传当前档位
    （生产传 `bool(_current_regime().get("allow_buy_broad"))`），直调测试默认 False，
    不读线上档位。
  - `allocation_note` 区分「持仓已满」与「本轮名额排满」；路径 B 的
    `decision_status` 新增「选股未分配买入额度」，不再一律写「资金不足或低于一手」。
- 实测（容器内用 11-02 真实候选、`regime_allow_broad=True` 重跑分配）：个股 601555/688778/
  689009/688506 与行业 ETF 515650/159865/512800/515290 全部 0 元并标「防御档暂停新开仓」；
  宽基 510300 200 股、510310 200 股、563360/563800/159338 各 800 股，预算 4186.77 分完。
- 待验（11-03 08:50）：盘前信号里应当**不再出现**「个股/行业 ETF 拿到额度再被拦」，
  且「资金不足或低于一手」只出现在真正超预算的标的上。

## 2.24 跑一次测试会把生产 readiness 打成 503（`12c7815`、`fd5973b`）

- 现场（11-02 09:42）：在 `quant-scheduler` 容器里跑全量测试，120 秒后 `/health/ready`
  变成 503，`dependencies.target_consistency` 报「API 与 scheduler 连接了不同的存储目标」：
  `runtime_target.json` 里 api 指纹的库名是 `quant_trader_test`、scheduler 是 `quant_trader`。
- 根因：`backend/tests/__init__.py` 早先只把 `MONGODB_DATABASE` / `SCHEDULER_DB_PATH` 挪到
  测试库；但有的用例会起 FastAPI 的 lifespan，那里 `environment.record_target("api")`
  写的是 API 与调度器共享的 `data/runtime_target.json` —— 测试进程的库名顺手盖掉了线上指纹。
  300 秒一次的刷新线程不会改回库名（它只写自己进程看到的值）。
- 处置：测试入口把 `TARGET_RECORD_PATH` 也指到临时目录；新增
  `backend/tests/test_test_isolation.py` 锁住这条规则（三条：路径在临时目录、
  库名是 `quant_trader_test`、`record_target` 不写生产文件）。
- 实测：重启 backend 后 09:42 指纹恢复 `quant_trader`；再跑一次全量（1915 tests OK），
  指纹文件哈希变了但两个角色仍是 `quant_trader`、readiness 保持 ok —— 变化来自 API 自己的
  300 秒刷新线程，不是测试。
- 教训（与 2.17 同一类）：测试进程只要和线上进程共享「有副作用的文件/Mongo 集合」，
  跑一次就会污染一次；隔离要按「这项测试会写什么」逐个覆盖，不能只盯着数据库连接串。

## 2.25 盘前失败没有任何兜底（`88400cb`、`ad61893`、`60ee0ca`）

- 现场：`pre_market_real` 只在 08:50 跑一次，失败就是「今天没有候选、没有信号」，
  而且没人知道——09:00 之后前端仍显示昨天的候选。
- 处置：
  - `backend/scheduler_service.py`：`RETRYABLE_JOBS`（`pre_market_real/sim`）失败后由
    `_schedule_retry` 用一个 date 触发器在 10 分钟后补跑一次（`trigger_type="retry"`，
    occurrence 后缀 `:retry`，台账里能看到第二条记录）；「非交易日」不补、同一天只补一次。
  - `backend/api/scheduler_routes.py` 新增 `GET /api/scheduler/data-status`：
    只回答「盘前跑没跑成」——`data_status` = ok / no_trading_day / 待运行 / no_job_day /
    failed / 过期，附一句原因和 `counts`（analyzed/signals，从 `stages.analysis.detail` 里取）。
    **注意**：选股不是独立任务，它是盘前的阶段（`stages.analysis.detail.screened`），
    所以没有单独的「选股桶」。
  - `GET /api/scheduler/freshness` 在任何情况下都带 `fallback_reason`；前端首页的
    「数据体检」在没有预检/预检过期时改显示这句话，不再是三个「?」。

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
4. **chip 已退出评分口径（`b99fd88`，已完成，留作参考）**：`FACTOR_CATALOG` 删掉「筹码分布」
   （10→9），`qbot_strategies` 不再调用 `chip_signal`，`chip_signal.monthly_check` 只记度量、
   不再往 `screening.factor_weights` 写目录外的键。生产评分**数值不变**（该因子从未出过票）。
   股票筹码的计算/落库与页面展示都还在；若哪天要重新纳入，得先解决「ETF 没有换手率」。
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
8. **`etf_share` 的 364/174 矛盾已查明（不是 bug，是台账文案误导）**：11-02 16:0x 只读诊断结论——
   15:25 时上交所当日份额还没发布，`_fetch_sse_scale` 会回溯到 T-1，拿到的行带「统计日期=T-1」，
   `_share_rows_from` 用统计日期覆盖交易日 → **190 条沪市记在昨天、174 条深市记在今天**；
   `save()` 返回的 `upserted+modified` 被原样写成「入库 364」，所以「入库 364」是「这次调用写了 364 行」，
   不是「10-27 这天有 364 行」。生产实测 10-27 最终正好 364 条、`distinct(code)=364`、无重复、`_id` 全含日期
   —— 数据和 upsert 键都没问题。次日 catchup 读到 174 再补 190 也正常（每天只补前一天，窗口 3 天不矛盾）。
   若要消除误导：`ingest_etf_share` 的 detail 按日期拆分（本日/回退日）、catchup 的 `added` 用回查差；
   诊断全文（含复现命令）在 `.tmp_ops/etf_share_findings.md`（不进 git）。`filled` 是字符串是因为
   `job_defs.py:118` 的 `json.dumps(...)[:180]` 截断。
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
16. **历史窗口锚点（已修，2026-11-03）**：`backend/engine/qbot_strategies.py:_fetch_daily_bars` 原先按
    「今天往前 260 天」载入，历史 `as_of` 会切出 0 根 K 线 —— 因子全中性、回测照样成交。`ecf21a9`
    改成按 `as_of_date` 锚定 400 天并加「首日 ≤ as_of ≤ 末日」覆盖判断。修复前后同池回测：
    2025-11→2026-10 从 **+6.50%** 变为 **-2.34%**（此前是假收益），2023-11→2026-10 为 **+43.8%**
    （年化 13.44%、回撤 15.2%、Sharpe 0.995、29 笔）。剩余偏差：固定 22 只的存活/选择偏差、
    ETF 资金流缺失（见待续 3）、3 年窗口平移半年后只有 +17.6% —— 下一步用「按日期可得的全市场
    白名单」+「K 线不足直接判不可评」重做无偏验证。
15. **裁判 payload 缺 `probability`**：未训练时台账存的是 `{"available": false, "verdict":
    "unavailable", "reason": "裁判模型未训练…"}`，没有 `probability` 字段。前端已兜住（`d01d5c0`/
    `01cfbdb`：缺失时显示「放行/否决」，`unavailable` 显示「不可用」），但后端落库时应显式写
    `probability: null`，否则每个新消费者都要自己猜。改动点在 `backend/scheduler.py` 的 umpire 写入处。
15. **首页实盘 5 卡在 1025–1280 贴边界**：列宽约 177px、文本盒约 141px，8 位金额可能裁 1–2px；
    目前只把 `.stat-value` 降到 19px。真出问题就把 `@media (min-width:1025px)` 的下界抬到 1100，
    或把「可用资金/总资产」这类长数字改成分行。

## 已处理（免得再翻旧账）
- 模拟台账里的 5 笔测试单（11-02 13:56–14:05、512480、净 300 股、现金 999,750）已连同
  对应的 5 条 sim 信号一起清掉，`account.cash` 复位到 1,000,000；`signal_review` 不过滤 mode，
  不清会把 16:20 的 `execution` 读数带偏。
- `_snapshot_expired` 只认 `generated_at/reviewed_at/updated_at`、而生产写的是 `computed_at`
  → 旧快照永远判不出过期；已在 `9abd54c` 修（现在优先认 `computed_at`）并补了 2 条用例。
- `/app/CODE_VERSION` 曾落后仓库 10 个提交（bind mount 跑新代码、台账记旧版本）；
  15:17 已用 `9abd54c` 重建 backend/scheduler，容器内 `CODE_VERSION` 与 HEAD 一致。


## 常用操作
```bash
# 部署后端/调度
cd /home/wzc/code/quant-trader && git fetch origin && git reset --hard origin/main
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose build quant-backend quant-scheduler
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --no-deps quant-backend quant-scheduler

# 部署前端（只改 frontend/ 时）
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose build quant-frontend
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --no-deps quant-frontend

# 全量测试（必须进容器；本机缺 apscheduler/fastapi/Mongo）
docker exec -w /app quant-scheduler python -m unittest discover -s backend/tests -t .

# 单条诊断（heredoc 必须加 -i，否则静默无输出）
docker exec -i -w /app quant-scheduler python - <<'PY'
from backend.engine import metrics_ingest
print(metrics_ingest.relevant_codes(with_status=True)[1])
PY
```

## 注意
- **模拟盘自动化是用户自己关的**：生产配置 `sim.auto_analyze=false`（配置页显示「仅手动触发」），
  所以模拟 tab 的选股结果停在 9/8、盘前信号停在 10-23，任务中心把「盘前模拟分析」记为跳过——
  这是配置行为，不是数据断了。要恢复模拟盘自动跑，去配置页打开两个开关。
  同理，「今日待办：分析于 10-23 08:40」是模拟盘的，实盘每天 08:50 正常在跑（10-26 分析 5 只 / 5 条信号）。
- 容器跑的是**镜像里的代码**，不是工作区；改完必须提交→推送→服务器拉取→重建镜像，
  否则 `docker exec` 里验证到的还是旧代码。
- **同一类缺陷反复出现：后端算得对，但「读侧」用错了口径或数据源**。已抓到五次：
  信号类型没落库（`9ed860b`）、ETF 资金流没数据（`e86567f`）、日报看不见缺口（`7f5c365`）、
  统计页模拟 tab 读实盘账户（`1d82d2f`）、盘前没人核对昨天指标到没到（`82dbac8`）。
  以后每加一个字段/接口，先问三句：
  谁写它、谁读它、读的是不是同一个模式（sim/real）与同一个库（SQLite/MySQL/Mongo）。
- **15:25 抓不到当天的资金流/基本面是设计**：Tushare 傍晚才发布，盘后阶段只能抓上一交易日；
  补「昨天」的是次日 07:30 的 `calendar_refresh`。别再为这件事加第二轮盘后任务
  （18:40 的 `metrics_evening_sync` 试过，与 07:30 完全重复，已整体回退）。
- 本地跑前端构建用 node 20：`npm run build`（`frontend/node_modules` 已装）。
- **本机可能不在内网，页面要走隧道**（10-28 起）：开发机主 IPv4 是 Tailscale `100.95.73.117`，
  `192.168.2.37` 只是 ssh config 里的别名（HostName=`100.107.75.15`）。前端 8090/8091 只绑在
  `127.0.0.1` 与 `192.168.2.37` 上，Tailscale 侧访问不到，截图前先开
  `ssh -N -L 18090:127.0.0.1:8090 192.168.2.37`，再用 `UI_HOST=127.0.0.1 node ui.js 18090 <theme> <routes>`。
- **Gitee 会间歇性拒绝推送 / 拉取**（10-28 遇到 429、408、Gitee 自家 502）：不要把「推送失败」
  当成代码问题。可先用 `scp` 把改动送到服务器、在服务器上临时提交（只为本机打包镜像，
  事后必须 `git reset --hard origin/main` 回到同构状态），等 Gitee 恢复再推。
- **别用 PowerShell 的 `Get-Content -Raw | Set-Content -Encoding utf8` 改源码**，会把 UTF-8 中文写坏；
  用编辑器/`edit` 工具。`git pull` 遇脚本 mode 变更会中止，先 `git checkout -- scripts/`。
- `frontend` 的 `data/` 在 `.dockerignore` 里。

## 新会话怎么接着跑（autoloop）

在当前会话里直接说「启动 autoloop，按 HANDOFF 继续」，或把下面这段贴给新会话：

目标：在 v3「墨蓝工作台」基线上不间断迭代 —— 每轮挑一个页面或一处体验（前端为主，必要时后端配套），
按「分析 → 改代码 → git 提交/推送 → 部署到 8090（大改走分支 + 8091 预览）→ 浏览器 1600/390 × 暗/亮
截图核对」的节奏推进；顺带盯盘前盘后数据链路（08:50 盘前耗时与 429、07:30 etf_share_catchup、
08:20 预检 bars），新问题写进本文件「待续」。每轮必须有可验证结论，不许只改样式不验证，
不许把未确认的大改直接合并生产。

- 会话级定时器/循环不跨会话：换会话就重新启动 autoloop；上面的目标可以原样复用。
- 每轮结束把「改了什么、怎么验的、下一步」追加到本文件末尾，别只留在对话里。


## 17. 回测基准与「ETF≈追指数」（2026-11-03）

- 回测 metrics 现在自带 `benchmark_symbol/benchmark_return/excess_return`（同窗口沪深300，`IDX000300` 首末收盘），不用再手算基准。代码：`backend/engine/backtest.py:_benchmark_metrics`；测试 `backend/tests/test_backtest_benchmark.py`。
- 关键读数（部署 `58ec87f`）：
  | 池 | 窗口 | 策略 | 沪深300 | 超额 | 回撤 | Sharpe | 笔数 |
  |---|---|---|---|---|---|---|---|
  | 25 只（269 ETF + 4 股抽样，全是 ETF） | 2026-01-05→10-31 | −15.77% | −15.52% | −0.25pp | 19.61% | −1.257 | 20 |
  | 4 只个股 | 同上 | −1.16% | −15.52% | **+14.36pp** | 4.61% | −0.186 | 10 |
  | 7 只（4 股 + 3 ETF） | 2023-11→2026-10 | +31.79% | +11.61%（修正，见 §18） | **+20.18pp** | 9.16% | 0.829 | 30 |
- 结论：策略在个股上有超额；买宽基 ETF 时几乎等于持有指数（2026 段超额 −0.25pp），但同样要吃回撤——这是「选股策略买指数」的口径问题，不是因子失效。
- 待续：①宽基 ETF 在进攻仓位里降权或标注为「指数β」；②三年个股回测需要补 K 线（`daily_bars` 428 只里只有 4 只个股有 2026 年前历史）。


## 18. 基准窗口错位与修正后的三年读数（2026-11-03）

- **错位**：IDX000300 库内历史原先只有 2024-08-06 起 541 根 —— `market_regime` 只存 `rows[-500:]`。回测从 2023-11 起跑时，基准第一根被当成窗口起点，把「2.2 年的指数」和「3 年的策略」相减：3 年期沪深300 被算成 +19.22%，真实是 **+11.61%**，超额因此被低估 7.6pp。
- **修**：①`market_regime` 改为全量落库（实测 6021 根，2002-01-04 起）；②`backtest._benchmark_metrics` 加对齐校验：首根与请求起点相差 >10 天就返回 `benchmark_return=None` + `benchmark_note`，并输出 `benchmark_window`（实际用的首末日期）。测试 `backend/tests/test_backtest_benchmark.py`（错位→None、对齐→报窗口）与 `test_market_regime.IndexHistoryRetentionTest`（600 根全量落库）。
- **修正后的 50 只大市值个股读数**（`backend/scripts/backfill_stock_bars.py` 回补 2023-01→2026-10，40383 根）：

  | 窗口 | 策略 | 沪深300 | 超额 | 回撤 | Sharpe | 笔数 |
  |---|---|---|---|---|---|---|
  | 2023-11-01→2026-10-30 | +15.97% | +11.61% | **+4.36pp** | 20.9% | 0.402 | 55 |
  | 2025-11-03→2026-10-30 | −1.37% | −14.35% | **+12.98pp** | 16.9% | −0.02 | 19 |
  | 2026-01-05→2026-10-30 | −7.46% | −15.52% | **+8.06pp** | 18.4% | −0.61 | 20 |

- **怎么读**：三年 +4.36pp 超额、年化 5.1%、回撤 20.9%、Sharpe 0.40 —— 比指数强一点，但谈不上稳健；且 50 只是「今天的大市值」，存活偏差只会上偏，所以这是乐观上限。真正的结论仍是「熊市少亏（近一年 +13pp），牛市跟得上但不出彩」。
- **待续**：①扩到 918 只全市场做无偏池（脚本已就绪，--from-file）；②参数网格（止损/止盈/top_n/max_stocks）在正确基准下重扫；③宽基 ETF 仓位口径（追指数 vs 选股）。


## 19. 参数敏感性与逐年稳健性：不要按单窗口调参（2026-11-03）

- 网格 12 组（`risk_overrides` 的止损/止盈 × `top_n`，50 只大市值，3y 与 YTD 两个窗口）：3y 最好的 SL6%/TP20%/top2 = **+52.27%**（超额 +40.66pp、回撤 20.5%、Sharpe 0.92、70 笔）；默认 SL8%/TP20%/top3 = +15.97%（+4.36pp、20.9%、0.402、55 笔）。YTD 最好的反而是 SL12%/TP30%/top2 = +19.28%（+34.8pp）。
- 逐年（三个不重叠年度）摊开就没有「全面更好」的配置：

  | 配置 | 2023-11→2024-10 | 2024-11→2025-10 | 2025-11→2026-10 |
  |---|---|---|---|
  | 默认 8/20 | +0.72（−8.24pp） | +15.46（−3.84pp） | −1.37（+12.98pp） |
  | 紧 6/20 | +26.22（+17.26pp） | +13.68（−5.62pp） | −7.99（+6.36pp） |
  | 松 12/30 | −13.11（−22.07pp） | +21.46（+2.16pp） | −1.38（+12.97pp） |

- 结论：三年 +4.36pp 的超额主要来自最后一年（跌市少亏），不是稳定 alpha；「紧止损」的三年优势几乎全在 2024 那一段。**决定不改默认参数**——按单窗口选参就是把回测当训练集。
- 下一步：①把回补扩到 HS300 成分股（脚本 --from-file）；②做因子归因（每笔入场时的因子票 vs 实际盈亏），先回答「哪个因子有增量」，再谈调参。


## 20. 因子归因与 IC：综合评分没有横截面预测力（2026-11-03）

- 交易归因（50 只大市值、3y、55 笔闭环；胜率 36.4%，单笔均值 +1.68%）：按单笔均值 kdj_macd|− +2.42、arbr|+ +2.32、rsrs|+ +1.95、ma|− +1.64、rsi|+ **+0.74（最弱）**；fund_flow 在 50/55 笔里是 0（覆盖率不足）。
- IC（`factor_ic.compute_ic`，145 个采样日、7152 个样本、5 日远期）：**综合评分 −0.019**；20 日 −0.031（icir −0.19）；60 日 −0.016。单因子：均线/EMA +0.037（icir 0.17，5 日）/ +0.039（20 日）是唯一稳定为正的；RSI −0.015/−0.035 反向；RSRS/Aroon/布林/KDJ 都在 ±0.03 的噪音带；主力资金流只有 23 个采样日，60 日 −0.143 不可用。
- 同池等权买入持有对照：3y **+9.86%**（HS300 +11.61%）→ 策略 +15.97%（高 6.1pp）；YTD 同池 **−12.27%**（HS300 −15.52%）→ 策略 −7.46%（高 4.8pp）。结论：跑赢指数 ≈ 池子偏强 + 风控/择时，不是评分排序的 alpha。
- **决定**：不按 IC 重排权重（横截面 IC 与「过阈值少数股 + 事件式持有」不是同一件事）。优先做：①ETF 池交叉验证；②fund_flow 覆盖率（91% 入场为 0）；③把评分当筛选器，先调阈值/仓位规则再谈权重。


## 21. 权重实验（IC 提示的「正向因子子集」）：又是在 y1a 上的一次性优势，不采纳（2026-11-03）

- 由 §20 的 IC 提示试了三组权重（`factor_weights`，同 50 只、默认风控、top_n=3）：

  | 权重 | 3y | y1a(23-11→24-10) | y2(24-11→25-10) | y3(25-11→26-10) | YTD |
  |---|---|---|---|---|---|
  | 默认（9 因子） | +15.97（+4.36pp） | +0.72（−8.24pp） | +15.46（−3.84pp） | −1.37（+12.98pp） | −7.46（+8.06pp） |
  | ic_pos＝均线+KDJ+ARBR | **+43.25（+31.64pp）** | +33.15（+24.19pp） | −1.72（**−21.02pp**） | −8.80（+5.55pp） | −3.68（+11.84pp） |
  | no_rsi＝去掉 RSI | +26.31（+14.70pp） | +25.80（+16.84pp） | −1.83（−21.13pp） | −5.51（+8.84pp） | +0.57（+16.09pp） |

- 3y 的 +43% 全部来自 y1a：那一年的超额 +24pp，而 y2 直接 −21pp。与 §19 的「紧止损」是同一个模式——**单一年份的行情主导三年读数**，不是稳健改进。
- ETF 池交叉验证（30 只抽样 ETF，默认 vs ic_pos）：y3 +9.52% vs +1.86%（默认更好）、YTD −16.30% vs −7.55%（ic_pos 更好）——方向又反了。
- **决定**：不采纳这些权重。需要的是「跨池、跨年份都成立」的改动，而不是在 50 只大市值、2023-11 起的窗口里挑出来的最好组合。


## 22. 不可评标的贯通到 IC 与快速 prompt；history 段的 A/B 实测（2026-11-03）

- **IC 不再采样不可评标的**（`backend/engine/factor_ic.py:169`）：`res.get("evaluable", True)` 为 False 就 `return []`，旧返回值缺键按可评兼容。测试 `backend/tests/test_factor_ic_evaluable.py` 5 条；去掉守卫时 3 条会红（负向验证过）。**注意这是契约层防御**：实测空窗分支本来就返回 `signals=[]`，而 `compute_ic` 已有 `if not sigs: return []`，所以旧代码同样不会把这类标的记进 IC，§20/§21 的 IC 读数未被污染；守卫防的是以后任何「evaluable=False 但带信号」的降级路径。
- **快速 prompt 暴露数据缺口**（`backend/engine/analyst.py`）：新增 `_fast_data_gap(tech)`（660-677）与 `_DATA_GAP_FALLBACK="数据不足"`；payload 在「技术摘要」后插 `"数据缺口"`（720-723）；`analyze_stock_fast` 在 reasoning 前加 `数据不足（K线缺口 data_gap=…），结论仅供参考：` 并 warning（980-996）。模型以前只看到 `score=0.5`，分不清「真中性」和「没数据」。
- 金标随之变更（有意）：prompt 1096→**1110** 字符，sha256 `ee5d72a5…`→`49031baf…`，tech 段 127→141（多 `, "数据缺口": null`）。测试 `test_prompt_budget.py` 12 条 + 新建 `test_fast_prompt_data_gap.py` 9 条。
- **A/B 工具**：`backend/scripts/ab_prompt_history.py`（549 行，只在容器里跑）复用 `evaluate_symbol`/`score_news_sentiment`/`signal_history.for_prompt`/`build_fast_prompt`/`_invoke_quick_llm`，唯一变量是 history 段；full/bare 交替抵消前缀缓存，scene 记 `ab_fast_quick`。
- **实测（11-03 盘后，quick 模型）**：10 只大市值里只有 2 只有历史结论：chars 2198→1768（−19.6%），延迟 4.89s→3.79s，action 都是「持有」；8 只 ETF 里 3 只有历史：chars 2191→1857（−15.2%），延迟 2.88s→2.45s，action 也全是「持有」。**结论：history 段约占 prompt 19%，砍掉后 token/延迟都降，但样本全是「持有」，还不能证明不会改变买卖判断**。下一步：用历史买入/卖出信号回放做 A/B（或在 paper 盘前跑一版）再决定是否裁掉该段。
- 容器全量：`Ran 2166 tests in 151.015s / OK (skipped=24)`；`/health/ready` ok；部署 `677face`。
- **待续**：①918 只全市场回补 + 无偏池回测；②history 段去留（需买卖样本）；③fund_flow 覆盖率；④IC 的 20/60 日窗口接入滑动评估。

## 23. 覆盖率扩容与全池（277 只）回测；history 回放的结论（2026-11-03）

**覆盖率工具**：`backend/scripts/universe_coverage.py`（只读）。逐只 `bar_store.coverage()` 出三档（首根 ≤ 起点且根数 ≥ 阈值，两个条件同时满足才算），CSV 表头 `code,first,last,bars,tier`。
```bash
docker exec -w /app quant-scheduler python -m backend.scripts.universe_coverage --out /app/data/coverage.csv --quiet
```
扩容前：467 只 → 3y 67（14.3%）、1y 58、none 342。`/tmp` 在容器重建后会丢，报告一律写 `/app/data/`。

**批量回补**（`backend/scripts/backfill_stock_bars.py --from-file`，workers=4）：
```bash
docker exec -w /app quant-scheduler python -m backend.scripts.backfill_stock_bars --from-file /app/data/all_codes.txt --start 2023-11-01 --end 2026-10-31 --workers 4 --sleep 0.2
```
结果 `ok=433 skipped=34 failed=0 rows=129,822`（约 20 分钟）。跨源校验拦下若干 ETF（`tx→sina_etf` 重叠 4-5 天中位偏差 7.6%，判基准不一致 → 不落库），这是对的，不要为了「补满」绕过它。
扩容后：**3y 277（59.3%）、1y 142、none 48**。

**全池回测**（277 只里 tier=3y 的全部，`top_n=3`、10 万、2023-11-01→2026-10-30）：
| 窗口 | 策略 | 沪深300 | 超额 | 回撤 | Sharpe | 胜率 | 笔数 |
|---|---|---|---|---|---|---|---|
| 3y | **+29.88%**（年化 9.50%） | +11.61% | **+18.27pp** | 26.58% | 0.644 | 40.0% | 60 |
| 近 1 年 | **−2.15%** | −14.35% | **+12.20pp** | 13.74% | −0.127 | 31.6% | 19 |

3y 的 `skipped_no_data=42`，`exit_reasons {止损 33, 止盈 22, 结束平仓 5}`，平均持有 90.8 天，PF 2.12。对照手选 50 只的 +15.97%：**更宽的池子反而更好**，说明前面的超额不是手选名单造出来的。
残余偏差：池子来自 `daily_bars` 现有代码（467 只），退市/从未跟踪的标的缺席，仍是存活偏差；ETF 主力资金流仍无数据（`516310` 等每只都打「无主力资金流数据」），ETF 的八因子实际只有七因子投票。

**history 段的回放结论（重要）**：`backend/scripts/ab_history_replay.py` 从回测 `orders` 取真实买卖点，按 as-of 重拼 full/bare 两版 prompt。跑了 3y 的 110 个点与 2026 H2 的 14 个点：**全部点历史为空**——`signals` 台账 2026-06-25 才开始，且与回测成交的代码没有交集，所以两版 prompt 逐字节相同（`chars_full == chars_bare`，如 1501/1501）。结论：**回测里 history 段等于不存在，回测无法评估它的价值**；生产端保留（现有前瞻 A/B 的 5 个有信息样本全是 HOLD，既不能证明有用也不能证明有害），要评估只能靠上线后的前瞻对照。

**待续**：①近 1 年/逐年用 277 只池重算（本轮只跑 3y 与近 1 年）；②ETF 资金流覆盖（成分股指标入库）；③退市/停牌标的的数据缺口；④`data_gap` 前端展示（后端已透出 `qbot_evaluable`/`data_gap`）。

## 24. 全池逐年稳健性（277 只池，2026-11-03）

工具：`backend/scripts/backtest_pool.py`（本轮新增，读 `coverage2.csv` 的 tier 选代码）。窗口互不重叠、各自从 10 万起跑、`top_n=3`、`max_stocks=5`、默认风控（SL 8% / TP 20%）。

| 窗口 | 策略 | 沪深300 | 超额 | 回撤 | 胜率 | PF | 笔数 | 止损/止盈/结束平仓 |
|---|---|---|---|---|---|---|---|---|
| 2023-11-01→2024-10-31 | **+23.07%** | +8.96% | **+14.11pp** | 26.58% | 40.5% | 2.37 | 37 | 18 / 14 / 5 |
| 2024-11-01→2025-10-31 | **+3.85%** | +19.30% | **−15.45pp** | 8.91% | 44.4% | 1.98 | 9 | 2 / 2 / 5 |
| 2025-11-01→2026-10-31 | **−0.77%** | −14.35% | **+13.58pp** | 13.06% | 33.3% | 1.93 | 18 | 9 / 4 / 5 |
| 2026-01-05→2026-10-31 | **−20.46%** | −15.52% | **−4.94pp** | 21.93% | 16.7% | 0.69 | 18 | 12 / 1 / 5 |

（`skipped_no_data`：y1a=42，其余 0；y1a 的 42 次跳过集中在 2023-11 起点，库里的 3y 档仍有部分标的在该日起点前后缺口。）

**结论（这是本轮最重要的发现）**

1. **超额不连续**：+14.1 / −15.5 / +13.6 / −4.9 pp。三年 +29.88% 的「看起来不错」是「一个大正年 + 一个几乎持平年 + 一个负年」的平均，不是稳定 alpha。
2. **2026 年至今全池跑输基准 4.94pp**（−20.46% vs −15.52%，PF 0.69、胜率 16.7%）。而同一窗口的 50 只个股池是 −7.46%（+8.06pp）、25 只 ETF 抽样是 −15.77%（−0.25pp）——**池子成分比策略本身更能解释收益**：277 只里 269 只是 ETF，ETF 的信号接近「追指数 + 交易成本」。
3. **生产候选目前全是 ETF**（2026-11-03 实测 15 只候选 15 只 ETF），所以第 2 条不是纸面问题：现行实盘口径下，策略的期望更接近「宽基 ETF 择时」，而不是「选股 alpha」。
4. 2024-11→2025-10 跑输 15.45pp 是牛市里只赚 3.85%：止盈太快（2 笔止盈、2 笔止损、5 笔期末平仓，全年只 9 笔），且 `top_n=3` 在这年多数日子只有 1–2 只过线。

**待验证（下一轮优先）**：把 277 只按 `instrument_type` 拆成「ETF / 个股」两组分别回测逐年，确认超额是否真的来自个股、ETF 是否该从策略池里剔除（或至少不给 ETF 分配满仓额度）。

### 24.1 买入线 0.60 的真实分布（`score_distribution.py` 真机读数）

`--mongo --days 30 --threshold 0.60`：**255 个可评估候选、14 个交易日**，`min 0.5749 / p25 0.6292 / p50 0.6686 / p75 0.6928 / p90 0.7144 / max 0.7469`，`>= 0.60 占比 95.3%`，**低于阈值的天数 0（0/14）**。

说明：0.60 不是瓶颈（95% 候选都过线），真正卡住 `can_buy` 的是仓位/档位/资金等规则；2026-11-03 那轮 max=0.594 是「当天全市场确实没有过线标的」，不是口径 bug。**不调阈值**。

## 25. ETF / 个股拆池四窗口（2026-11-03，第 29 轮）

277 只 tier=3y 池拆成 193 ETF + 84 个股，同一套参数（top_n=3、max_stocks=5、10 万）：

| 窗口 | 个股 | 超额 vs 沪深300 | ETF | 超额 |
|---|---|---|---|---|
| 2023-11-01→2024-10-31 | +4.49% | −4.47pp | +17.87% | +8.91pp |
| 2024-11-01→2025-10-31 | +7.64% | −11.66pp | −1.75% | −21.05pp |
| 2025-11-01→2026-10-31 | +14.50% | +28.85pp | −12.45% | +1.90pp |
| 2026-01-05→2026-10-30 | +10.35% | +25.87pp | −22.56% | −7.04pp |

读法：**没有稳定 alpha 的池子**。个股在下跌窗口（2025-11 起、YTD）大幅跑赢，ETF 在 2023-11→2024-10 大幅跑赢；2024-11→2025-10 两边都输。结论是互补而非替代，**因此不改「防御档只放宽基/策略 ETF」的策略口径**（第 28 轮基于 y3 单窗口的「ETF 不贡献 α」不成立于全窗口）。ETF 的 y1a 有 `skipped_no_data=32`（部分 ETF 2023-11 起点历史不足）。

第 29 轮同时落地：`backend/engine/instrument_kind.py`（ETF 前缀单一源头）、`backend/scripts/backtest_pool.py` 的 `--codes-file/--filter-type/--orders-out`（拆池命令可复现）、`BacktestEngine(config={"record_candidates": True})` → `metrics["candidate_days"]`（每日 `{date,held,slots_free,passed,top_score,buyable}`，默认关闭零变化）。容器全量 `Ran 2344 tests / OK (skipped=24)`。

## 26. 回测「同池不同序 → 不同成交」的根因与修复（2026-11-03，第 31/32 轮）

**现象**：同一个 277 只池、同一窗口 2024-11-01→2025-10-31，按 coverage CSV 行序跑是 **11 笔 / +3.04%**，按 `(-bars, code)` 排序跑是 **9 笔 / +3.85%**（第 30/31 轮两次数值对不上，一度以为引擎不确定）。

**取证**：同进程连跑两次、再换新进程跑，`orders` 的 sha1 都是 `6b3ae40a4bdc82e7`、11 笔/+3.04% → 引擎确定；差异只来自 universe 输入顺序。

**根因**：`backend/engine/backtest.py:257` 原 `scores.sort(key=lambda x: x[1], reverse=True)`。Python 排序稳定，**平票保留 universe 插入序**，`top_n` 截断落在平票边界就换标的。`screener.py` 同类隐患两处：复核池 `sort_values("_pool_rank")` 无第三键、多轮 `rows.sort(key=_multi_round_sort_key)` 平票按输入序。

**修复（`27491aa`、`4eb16e1`）**：
- `backtest.py:257` → `scores.sort(key=lambda x: (-x[1], x[0]))`（分数降序、同分按代码升序）。
- `screener.py:284-289` 复核池 → `sort_values(["_pool_rank","_rank_code"], ascending=[False,True], kind="mergesort")`；`:1059-1063` 多轮改为「先按代码升序，再按原 key 稳定降序」；`:1941-1953` 最终排名 → `sort_values(["_buyable","score","_rank_code"], ascending=[False,False,True], kind="mergesort")`。新增 `_rank_code_key()`，临时列返回前 drop。
- `candidate_days` 扩成六键：`held = len(positions)`（满仓判据），`slots_free = max_stocks - occupied`（真正选股空槽，已扣待卖、加待买；与 `_simulate_day` 的 `slots` 同口径）。
- 新增 `backend/scripts/backtest_repeat.py`：同配置重复跑 N 次（可 `--shuffle --seed`），比 orders 的 sha1，退出码 0/1/2。

**验证**：容器全量 `Ran 2396 tests / OK (skipped=24)`；容器内 `backtest_repeat --codes-file /app/data/codes3y.txt --start 2024-11-01 --end 2025-10-31 --runs 3 --shuffle --seed 7` → 三次都是 `hash=6b3ae40a4bdc82e7 trades=11 ret=3.04`、`identical=True`。**结论：y2 的规范读数是 11 笔/+3.04%，第 30/31 轮出现的 9 笔/+3.85% 已作废**（旧排序 + 特定输入顺序的产物）。

**教训**：任何「按分数取 top_n」的地方都必须有唯一的次级键（代码），否则结果依赖输入顺序；回测读数必须经过 `backtest_repeat` 的乱序一致性检查才能进文档。

## 27. 排序修复后的规范读数（2026-11-03，第 33 轮）：§23–§25 的池读数全部作废

§26 修掉了「排名平票按 universe 输入序决定」的缺陷。**凡是在修复前跑的池回测读数都不能再用**——同一个池、同一窗口，修复后结果会变（下面三组是实测差异）。

### 规范读数（277 只 tier=3y 池，top_n=3、max_stocks=5、10 万，`backtest_repeat --shuffle` 两/三次跑 orders sha1 一致）

| 窗口 | 交易笔数 | 总收益 | 修复前（作废） | 一致性 |
|---|---|---|---|---|
| 2023-11-01→2026-10-31（3y） | 48 | **+42.50%** | +29.88%（60 笔） | 2 次乱序 sha1 相同 `56021ed9750457a2` |
| 2024-11-01→2025-10-31（y2） | 11 | **+3.04%** | 9 笔/+3.85% 与 11 笔（两说） | 3 次乱序 sha1 相同 `6b3ae40a4bdc82e7` |
| 2025-11-01→2026-10-31（y3） | 21 | **−9.96%** | −0.77%（19 笔） | 2 次乱序 sha1 相同 `2ef6c55cd1230db4` |

读法修正：
- 3y 的 +29.88% 应为 **+42.50%**（超额需按同窗口基准重算）。
- **y3（近一年）从 −0.77% 变成 −9.96%**：不是新亏损，是新排序选到了不同的票——旧排序在那一年恰好选到了「少亏」的组合。单窗口读数对排序噪声的敏感度足以翻转结论。
- §23/§24/§25 里的逐年表、拆池表、参数网格（§19）都基于旧排序，**一律需要重跑后再引用**；重跑完成前以本节为唯一基线。

### y2 的 `candidate_days` 六键真跑：策略几乎一直满仓

243 个交易日：`slots_free=0` 有 **236 天**（96.7%），`passed>buyable` 只有 6 天，`no_signal` 0 天；合计 `sum_passed=89`、`sum_buyable=11`。
第一天（2024-11-01）`held=0/slots_free=5/passed=25/buyable=3`；第二天 `held=3`、第三天起 `held=5`，此后 236 天选股段整天被跳过。
结论：**y2 只有 11 笔不是「没信号」，是「满仓后没有卖出就没有名额」**。`max_stocks=5` + 每日最多买 3 只，两天就填满；之后完全依赖止损/止盈/结束平仓腾仓位。这条比「阈值 0.60 太高」更接近真实瓶颈。

## 28. 仓位周转：证据、时间换仓规则、网格与体检工具（2026-11-03，第 34/35 轮）

### 证据：亏钱的头寸可以占着名额近一年

用 `/app/data/r27_pool.json`（277 只 3y 池一次回测的 orders）配出 15 笔闭环：

| 指标 | 值 |
|---|---|
| 持有自然日 min / 中位 / max | **7 / 57 / 358** |
| `>30 天` / `>60 天` / `>90 天` | 11 / 7 / 5 笔 |
| 最长的四笔 | `510050` 358 天 **−7.02%**、`159919` 351 天 **−8.59%**、`510300` 351 天 **−8.40%**、`510310` 88 天 **−8.76%** |
| 唯一的长赢 | `159915` 162 天 **+21.78%** |

结合 §27 的「243 天里 236 天 `slots_free=0`」：**瓶颈是周转，不是 0.60 阈值**——满仓后没有卖出就没有名额，而卖出的三条路（止损/止盈/结束平仓）都不会因为「拿太久」而出手。

### 新能力（提交 `3088278`）

- **`rotation.max_hold_days`**（`backend/engine/backtest.py`）：`__init__:81-94` 用 `int()` 解析，`0`/负数/`"abc"`/`None`/`nan`/`inf`/`rotation` 非 dict 一律按 0（关闭）且不抛错；`_simulate_day:191-220` 在止损、止盈之后加第三段 `elif`（**止损 > 止盈 > 到期换仓**，同一只票一天最多排一次卖单），reason 为 `到期换仓 {n}天`；`_count_exit_reasons:523` 的 labels 增加 `到期换仓`，不会被归进 `unknown`。持有天数用自然日（与卖出单 `hold_days`、`_hold_days()` 同源）。
- **默认关闭的逐字节不变性**：把改动后的文件用正则反向还原成改动前版本，同一组确定性价格跑 45 个交易日，`orders`(2275 chars)/`nav_curve`(6063)/`metrics`(416) 三个产物 **完全相同**；同一场景打开 30 天后确实多出 `到期换仓:1`（证明这组数据对规则敏感，不是「触发不了所以相同」）。
- **`backend/scripts/backtest_sweep.py`**（579 行）：`max_stocks × top_n × hold_days` 网格，`build_cells` 顺序固定为 m→t→h 升序、与入参书写序无关；`row_from_metrics` 把 `inf/nan` 归一为 None（保证 JSON 严格合法）；单格失败仍跑完其余格；退出码 0/1/2。
- **`backend/scripts/backtest_holdstats.py`**（934 行）：orders → FIFO 闭环配对（卖出多于买入计入 `skipped_sells`，未平仓单独列出且持有天数按 orders 最晚日期算、不看系统时钟）、持有天数分桶（左闭右开，`7` 落 `7-30`）、按退出原因分桶、长持仓亏损清单；`--json` 与 `--run` 互斥，`--hold-days` 直接下发 `rotation`。
- 测试：rotation 13 + sweep 48 + holdstats 42；本地 `Ran 158 tests OK`。容器全量 `Ran 2499 tests` 只有 1 个失败，是新的重复 TestCase 类名（`_TempDirCase`、`SummarizeTest`），已改名（`_HoldstatsTempDirCase`/`_SweepTempDirCase`/`SweepSummarizeTest`，提交 `c7e7f32`）。

### 16 格网格（60 只 `tier=3y` 抽样，2023-11-01→2026-10-31，10 万，超额按同窗口沪深300）

| max_stocks | top_n | hold_days | 总收益 | 超额 | 回撤 | 笔数 |
|---|---|---|---|---|---|---|
| 5 | 2 | 0 | +7.08% | −4.53pp | 18.75% | 44 |
| 5 | 2 | 30 | +28.75% | +17.14pp | 21.75% | 184 |
| 5 | 2 | 60 | +10.12% | −1.49pp | 29.26% | 115 |
| 5 | 2 | 90 | **+38.38%** | +26.77pp | 18.75% | 95 |
| 5 | 3 | 0 | +13.68% | +2.07pp | 18.72% | 40 |
| 5 | 3 | 30 | +30.22% | +18.61pp | 25.48% | 186 |
| 5 | 3 | 60 | +9.10% | −2.51pp | 29.25% | 115 |
| 5 | 3 | 90 | +37.69% | +26.08pp | 18.72% | 95 |
| 8 | 2 | 0 | +27.78% | +16.17pp | 19.56% | 72 |
| 8 | 2 | 30 | +13.47% | +1.86pp | 30.38% | 279 |
| 8 | 2 | 60 | +23.25% | +11.64pp | 24.13% | 178 |
| 8 | 2 | 90 | **+43.85%** | +32.24pp | 19.56% | 139 |
| 8 | 3 | 0 | +25.27% | +13.66pp | 21.37% | 67 |
| 8 | 3 | 30 | +19.54% | +7.93pp | 30.14% | 282 |
| 8 | 3 | 60 | +26.08% | +14.47pp | 24.65% | 178 |
| 8 | 3 | 90 | +32.19% | +20.58pp | 26.52% | 133 |

**读法（重要）**：
- `h=90` 在四个 `(m,t)` 组合里都是第一（+38.38 / +37.69 / +43.85 / +32.19），这是唯一一致的方向。
- `h=30`、`h=60` **非单调**：既可能比 `h=0` 高出 20pp，也可能低到只比 `h=0` 多一点，且 `h=60` 在 `m=5` 时反而最差（+9.10%）——说明这就是路径噪声，不是「30 天换仓更好」。
- 60 只样本太小，任何单格都不能当结论；它只回答「换仓值得进全池验证」。
- 生产默认**没有改**：`rotation` 仍关闭，`max_stocks=5`、`top_n=3` 不动。

### 全池验证（决定性）：`h=90` 在 277 只池上反而腰斩

| 配置（2023-11-01→2026-10-31，10 万） | 总收益 | 超额 | 回撤 | 笔数 |
|---|---|---|---|---|
| `m5 t3 h0`（与生产默认一致） | **+42.50%** | **+30.89pp** | 22.91% | 48 |
| `m5 t3 h90` | +15.54% | +3.93pp | 22.91% | 101 |
| `m8 t2 h90` | +24.66% | +13.05pp | 22.83% | 154 |

基线 `+42.50% / 48 笔` 与 §27 的规范读数逐位一致，说明全池回测本身可复现。

**60 只抽样与全池的结论相反**（抽样：`h90` 最好 `+38.38%` vs `h0` `+7.08%`；全池：`h90 +15.54%` vs `h0 +42.50%`）。原因不是策略变了，而是 **`--limit 60` 截的是 `codes3y.txt` 的文件序，而该文件按「K 线根数降序」排**——前 60 只是历史最长的大市值股票与少数 ETF（60 只里只有 18 只 ETF），不等于全池分布。**教训：参数扫描不能用 `--limit` 当抽样器；要么跑全池，要么显式随机/分层抽样。**

### 机制（`backtest_holdstats`，两次全池跑各 48 / 101 笔）

`h=0`（基线）的持有天数分布与盈亏：

| 桶 | 笔数 | 胜率 | 均收益 | 合计盈亏 |
|---|---|---|---|---|
| 0-7 | 2 | 0% | −9.39% | −4,625 |
| 7-30 | 12 | 41.7% | +4.16% | +12,130 |
| 30-60 | 14 | 35.7% | +3.56% | +7,478 |
| 60-90 | 7 | 14.3% | −4.15% | −6,858 |
| 90-180 | 6 | 66.7% | **+12.07%** | +12,210 |
| 180+ | 7 | **100%** | **+15.08%** | **+22,467** |

- **`≥90 天` 的 13 笔贡献 +34,677，占全部 +42,802 的 81%**。止盈单平均持有 **114.2 天**、均收益 +24.08%；止损单平均只用 40.8 天、均收益 −9.30%。
- 打开 `h=90` 后：止损笔数从 25 翻到 **48**，止盈平均持有缩到 41.2 天，`到期换仓` 32 笔（84.4% 胜率、均 +5.68%、均持有 91.9 天）——**把本来会走到 +15% 的头寸在第 90 天按 +5.7% 砍掉**，回笼的资金又买进了更差的标的（7-30 桶从 +12,130 翻成 −9,802，60-90 桶 −10,262）。

**结论**：这个策略的 edge 是「让盈利头寸跑」，硬性时间上限恰好切在右尾上；而亏损头寸本来就有 −8% 止损兜着，时间止损没有增量。`rotation.max_hold_days` **保持默认 0（关闭）**，工具留给后续研究（例如「只在浮亏时的时间止损」「只对 ETF」），任何变体都必须先在全池上跑、再分年度看，不能再用 `--limit` 抽样。

## 29. 第 39 轮 test：条件式时间止损的全池读数、LLM 用量可见性、以及一个必须先修的复现性问题

部署 `c547417`（条件式时间止损 + sweep 抽样 + llm_usage_report），容器全量 **`Ran 2587 tests / OK (skipped=24)`**，`/health/ready=200`。

### 29.1 条件式时间止损（`rotation.stop_losers_after_days`）全池读数

277 只 `tier=3y` 池、`top_n=3`、`max_stocks=5`、10 万、2023-11-01→2026-10-31，同一进程顺序跑出：

| 配置 | 总收益 | 超额 | 回撤 | Sharpe | 笔数 | 其中「浮亏到期」 |
|---|---|---|---|---|---|---|
| `sl=0`（生产默认，关闭） | +42.50% | +30.89pp | 22.91% | 0.940 | 48 | — |
| `sl=45` | **+70.55%** | +58.94pp | 23.01% | 1.196 | 92 | 35 |
| `sl=60` | +31.76% | +20.15pp | 21.85% | 0.747 | 67 | 16 |
| `sl=75` | +29.55% | +17.94pp | 22.91% | 0.696 | 68 | 13 |

`sl=0` 与 §27 的规范读数逐位一致（+42.50% / 48 笔），说明基线没被改动影响。

**读法**：只有 `sl=45` 明显高于基线，`sl=60/75` 都低于基线且**非单调**；`sl=45` 的成交笔数接近翻倍（48→92），说明它是靠更频繁的换手踩中了一段行情，不是「砍掉坏头寸」的机制优势。近一年（2025-11-01→2026-10-31）`sl=60` −0.73% vs 基线（同进程）−0.85%，几乎无差别。

**决定：`rotation` 继续默认关闭（两个参数都是 0）**。理由与 §19/§21/§28 一致：单窗口 + 非单调 + 换手翻倍，属于路径噪声；要采纳必须先做「每窗口独立进程」的分年度矩阵（见 29.3）。

### 29.2 LLM 用量可见性与深度分析的真实失败点

`python -m backend.scripts.llm_usage_report --days 7`（容器内真机）：

- 7 天 95 次调用、成功 91 / 失败 4；`scene` 分布 `ab_fast_quick` 42、`ab_replay` 40、`fast_quick` 6、`fast_second` 4、`fast_second_skipped` 3。
- **没有一条 `deep_signal`**；分段占比 `system 68.3% / tech 20.0% / news 9.2% / history 2.5% / fund 0 / position 0`。
- 对照 SQLite 台账：11-03 的信号只到 09:08（`decision_stage=watch/blocked`），当天没有进入深度分析分支——所以「没有 deep_signal」首先是因为**深度分析没被调用**，不是写库坏了。

为了把「没调用」与「写库失败」分开，容器内真跑了一次 `analyze_stock('600519')`：**在 TradingAgents 的数据层就失败了**——`AKShare` 连接被远端断开（`RemoteDisconnected`）、切换 `BaoStock` 登录失败（「网络接收错误」），最终 `所有数据源都无法获取600519的股票信息`，进程以 `timed out / 接收数据异常` 结束。

**关键证据**：这次失败**没有留下任何 `token_usage` 行**。原因在 `backend/engine/analyst.py:192-205`——`_record_llm(..., "deep_signal", ...)` 写在 `process_signal` 的 `finally` 里，而 `propagate()`（多智能体主流程）在它之前就抛了异常。也就是说：**只要 TA 主流程失败，深度分析在用量表里就是「不存在」**，运维无法区分「没跑」「跑到一半死了」「写库失败」。

修复方向（下一轮）：把 `analyze_stock` 的主体包一层 `try/except`，异常时记一条 `deep_signal`、`ok=False`、`error=<类型:消息>`、`latency_ms` 为整段耗时，并用标志位避免与 `process_signal` 的 `finally` 重复记账。另外 `process_signal` 的 prompt 长度只能算「喂给它的报告长度」，多智能体内部 token 仍不可见，报表里已注明这是下限。

### 29.3 必须先修的复现性问题：同一进程连跑多个窗口，读数会漂

同一配置（277 池、`m5 t3`、10 万），近一年窗口 `2025-11-01→2026-10-31`：

| 跑法 | 结果 | orders sha1 |
|---|---|---|
| 新进程单跑 | **−9.96% / 21 笔** | `2ef6c55cd1230db4` |
| `backtest_repeat --shuffle` 3 次（新进程） | −9.96% / 21 笔（三次一致） | `2ef6c55cd1230db4` |
| `backtest_repeat` 不打乱 2 次（新进程） | −9.96% / 21 笔（两次一致） | `2ef6c55cd1230db4` |
| **同一进程先跑 3y（4 组 sl）再跑 y3** | **−0.85% / 20 笔** | 不同 |

结论：引擎本身对 universe 顺序是确定的（§26 的修复有效），但**同一进程里换窗口重跑会得到不同结果**。可疑点在 `backend/engine/qbot_strategies.py:354` 的 `_bars_cache`：它的键只有 `symbol`，不带日期区间；3y 窗口预取/合并过的 DataFrame 会被 y3 窗口直接复用，而 `_fetch_daily_bars` 的「窗口是否覆盖 as_of」判断只能发现「太浅」，发现不了「被另一窗口的合并结果污染」。另外 `_EVAL_CACHE` 的键是 `(code, instrument_type, as_of)`、跨窗口命中同一批历史日期，也会把上一次窗口算出的值带进下一次。

**影响**：29.1 的四个 `sl` 读数是在同一个进程里顺序跑的（第 1 个是新进程首跑，与规范读数一致；第 2–4 个已受污染风险）。所以那张表只能当「值得复验的线索」，不能当结论；`sl=45` 尤其要用「每窗口独立进程」重跑。

**规则（从现在起）**：一次进程只跑一个回测窗口；需要多组对比时，用 `backtest_repeat`/`backtest_pool` 每次起一个新进程（脚本层面用子进程循环），或显式清空 `qbot_strategies._bars_cache` 与 `_EVAL_CACHE`。`backtest_sweep` 的多格是同进程顺序跑的，结论同样要按这条规则复验。

### 29.4 运维教训

- 回测配置必须照 `backend/scripts/backtest_pool.py:441-448` 的形状写：`initial_cash` + `top_n` + `risk_overrides.max_stocks`。第一版验证脚本把 `cash`/`max_stocks` 写在顶层，`BacktestEngine` 直接忽略，跑成了 **100 万初始资金**（+53.64% / 35 笔），与 10 万的读数不可比。
- 容器是精简镜像，**没有 `ps`/`pkill`**；要停后台回测得在宿主机 `docker top quant-scheduler -o pid,args` 拿 PID 再 `kill`，而容器内进程属 root、普通用户 `kill` 会 `Operation not permitted`（`sudo` 需要交互认证）——所以启动前就要想清楚，别指望随手能杀。

## 30. 第 40 轮 optimize：把「不可复现」和「不可观测」两件事修掉（2026-11-04，提交 `39fe4e1`）

服务器 08:11 仍失联（SSH 握手超时），本轮只在本地完成实现与单测，部署/容器全量/真机验证待恢复后补。

### 30.1 运行期缓存：窗口守卫 + 代际 + 显式复位

三处改动都在 `backend/engine/qbot_strategies.py`：

1. **`reset_runtime_caches()`（:53）**：锁内清空 `_bars_cache` 与 `_EVAL_CACHE`、返回 `{"bars": n, "evals": m}`、`_EVAL_CACHE_GENERATION += 1`。契约写进 docstring：**一次进程只跑一个回测窗口，多窗口对比每个窗口开始前必须调用**。
2. **`_cached_frame_for(symbol, as_of_date, min_rows)`（:619）**：只有「帧有日期列、`first <= as_of <= last`、按 as_of 截断后行数 ≥ `bar_store.MIN_BARS`、未过 TTL」才命中；否则返回 `None`，由 `_fetch_daily_bars` 重新读库/联网。缓存条目仍是 `(df, ts)` 2 元组（既有测试直接塞 2 元组）。
3. **`_EVAL_CACHE` 代际**：条目由 `(ts, ttl, result)` 改为 `(ts, ttl, generation, result)`，命中要求代际与当前一致；键形状不变。即使调用方忘记清表，上一窗口写下的结果也不会再被命中。

**我额外补的一刀**：`_get_cached_price`（成交价读取）原来既不看 TTL，也在 `date <= date_str` 兜底里把「帧末日价」当成未来某天的成交价 —— 这正是跨窗口漂移最直接的一根管子。现在帧过期、或请求日晚于帧末日，一律返回 `None`；`backend/engine/backtest.py` 对 `None` 的处理是**卖出顺延到下一交易日（委托保留）、买入作废**，并新增 `metrics["skipped_no_price"]` 计数。原则：宁可少成交一笔，也不拿错价成交；但跳过必须可见，否则「trades 少了几笔」会被误读成策略不买了。

测试：`backend/tests/test_runtime_caches.py` 23 条（17 条窗口/TTL/代际 + 6 条成交价守卫），`backend/tests/test_backtest_skips_gaps.py` 新增 2 条（卖出顺延重试、买入作废），相关 125 条全绿。

### 30.2 深度分析失败记账：`deep_signal` 现在一定留痕

`backend/engine/analyst.py` 的 `analyze_stock`：把 import/构造 Graph/`propagate`/`_local_evidence`/`process_signal` 整段包进内层 `try`，任何异常都记一条 `deep_signal`（`ok=False`、`error="<类型>: <消息>"[:300]`、`latency=int(总耗时*1000)`、token 字符记 0），用 `_recorded` 标志保证「`process_signal` 自己抛异常」时仍只有一条（它的 `finally` 已经记过）。异常照旧抛给外层转成 HOLD Signal，**返回值语义不变**。

另外把 `process_signal` 的 `try/finally` 改成 `try/except/finally`，错误文案从写死的「process_signal 返回空」改成真实异常类型与消息 —— 否则「模型没给结论」与「解析器炸了」在 `token_usage` 里永远分不开，而这正是记账要回答的问题。

新建 `backend/tests/test_deep_signal_failure.py` 10 条：四种路径（propagate 抛 / import 失败 / process_signal 抛 / 成功）各恰好一条记录；成功路径用真实 `_record_llm` + patch `llm_usage.record` 断言 `call_count == 1`。

### 30.3 子进程矩阵：`backtest_matrix`

新建 `backend/scripts/backtest_matrix.py`（783 行，46 条测试）：每格一个独立解释器（`python -m backend.scripts.backtest_matrix --worker <payload>`），子进程把结果打成 stdout 最后一行 `RESULT_JSON:{...}`，父进程只编排（`--workers` 默认 2、`--timeout` 900s/格，失败格记 `{cell, error, stderr_tail}` 不影响其余格）。config 严格照 `backtest_pool.py:441-448`；`--start/--end` 支持逗号分隔多窗口；纯函数 `build_windows/build_cells/cell_label/build_config/summarize/parse_worker_output` 都可单测。

用途：§29.3 的复验必须用它跑——「一进程一窗口」从约定变成默认执行方式。

### 30.4 待办（服务器恢复后第一件事）

1. 部署 `39fe4e1` + 容器全量测试；
2. 用 `backtest_matrix` 子进程重跑 `sl ∈ {0,45,60,75}` × y1a/y2/y3，替换 §29.1 被污染的读数；
3. `r39_seq.py`（y3→3y→y3）验证窗口守卫后是否还漂；
4. 真机触发一次失败的 `analyze_stock`，确认 `token_usage` 出现 `deep_signal` `ok=False` 行（错误里带异常类型）。

## 31. 第 41 轮：回测指标口径三处修正 + `deep_signal` 首次可见（2026-11-04，提交 `cba92b9`）

### 31.1 修了什么

- **Sharpe**（`backend/engine/backtest.py:626-639`）：旧代码 `returns = [... if p["daily_return"] != 0]` 把零收益日整段剔除，均值被抬高、标准差被压低 —— Sharpe 系统性偏高，且**越长期空仓的策略越占便宜**。改为全部日收益（含 0）+ 样本标准差（`ddof=1`）+ 无风险利率按 0（docstring 写明）。
- **`profit_factor`**（`:649-660`）：旧代码是「平均盈利/平均亏损」（盈亏比）。改为总盈利/总亏损；无亏损单返回 `inf`，无盈利单返回 0。
- **胜率**（`:641-648`）：旧代码 `pnl <= 0` 全算亏损，保本离场被当成亏。改为 `wins/(wins+losses)`，新增 `breakeven_trades`（在 `metrics` 里紧跟 `total_trades`）。
- **`annual_return`**（`:606-614`）：`days <= 1` 记 0（一天谈不上年化），`days <= 10` 仍返回总收益但写进 docstring。
- 前端标签「盈亏比」→「总盈亏比」（`Backtest.vue:188`、`StrategyBuilder.vue:240`、`helpContent.js:190`）。
- 新建 `backend/tests/test_backtest_metrics.py` 15 条金标：21 点曲线手算 Sharpe 2.855（旧口径同曲线会得到 8.674 或直接 0）、PF 1.33、胜率 50.0、年化 213.84%、回撤 5.0。

### 31.2 新口径下的规范读数（277 只池，2023-11-01→2026-10-31，top_n=3，max_stocks=5，10 万）

| 指标 | 值 |
|---|---|
| 总收益 / 基准 / 超额 | **+42.50%** / +11.61% / **+30.89pp** |
| 最大回撤 / 年化 | 22.91% / 13.08% |
| Sharpe（新） | **0.939** |
| 胜率（排除保本）/ PF（总盈亏比） | **45.8%** / **1.84** |
| 交易笔数 / 保本笔数 | 48 / 0 |
| `skipped_no_data` / `skipped_no_price` | 19 / 0 |
| 卖出原因 | 止损 25 / 止盈 18 / 结束平仓 5 |

40 只子集（同法）：+43.56% / 超额 +31.95pp / Sharpe 0.835 / 胜率 39.2% / PF 1.75 / 51 笔。

### 31.3 与旧读数的关系（重要）

- **收益与笔数与 §27 逐位一致**（+42.50% / 48 笔）：口径修正只动 Sharpe/PF/胜率，不动成交。
- **旧文档里的 Sharpe、PF 不能与新值直接比**：旧 Sharpe 是「剔零收益日 + 总体标准差」，新的是「全样本 + ddof=1」；旧 PF 是盈亏比，新的是总盈亏比。§19 网格、§23–§26 四窗口/逐年矩阵的 Sharpe/PF 需要重跑才能真正比较（收益与笔数不受影响）。
- §27 的旧 Sharpe 0.644 是当年 60 笔那版读数（排序修复前），与现在的 48 笔不是同一批成交，本来就不可混用。

### 31.4 验证

- 容器全量：`Ran 2712 tests in 148.529s`，exit 0。
- `python -m backend.scripts.llm_usage_report --days 7 --deep-only` → **`n=1 ok=1 failed=0 p50=13,886ms`**：`deep_signal` 第一次真实出现（此前 7 天窗口 0 行），说明第 40 轮的失败记账 + 本次报表段都在生效。
- `backtest_pool --coverage cov42.csv --tier 3y` → 上表；`skipped_no_price=0` 说明第 40 轮加的「取不到价不成交」守卫没有误伤正常成交。

### 31.5 待办

1. 用新口径重跑 §19 参数网格、§23–§26 四窗口拆池与逐年矩阵（只换 Sharpe/PF/胜率，收益与笔数可直接沿用旧值做交叉校验）。
2. `backtest_pool` / `backtest_sweep` 加 `--cache-stats`，输出 `qbot_strategies.cache_stats()`，量化窗口守卫的取数代价。
3. `backend/research/backtest.py:602-607` 有同类「`pnl == 0` 记亏损」问题（独立研究引擎，未动）。
4. `breakeven_trades` 未进 `backtest_sweep` 的 CSV 导出列。

## 32. 第 42 轮：口径落进工具链 + 新口径下的四窗口读数（2026-11-04，提交 `7e4a2bc`）

### 32.1 修了什么

- **缓存代价可见**：`backend/engine/qbot_strategies.py` 加 `_CACHE_STATS`（六键 `bars_hit/bars_miss/eval_hit/eval_miss/price_hit/price_miss`）+ `cache_stats()` 返回副本，`reset_runtime_caches()` 清零；`backend/scripts/backtest_pool.py` 加 `--cache-stats`：`format_cache_stats()` 打印「bars 命中 x / 未命中 y（命中率 z%）」，`--out` 的 JSON 恒含 `cache_stats` 与 `cache_stats_before_reset`，且 reset 在读统计前发生。
- **`breakeven_trades` 进导出**：`backend/scripts/backtest_sweep.py` 的 `CSV_FIELDS` 从 10 列变 11 列，`breakeven_trades` 紧跟 `total_trades`。
- **研究引擎同源缺陷**：`backend/research/backtest.py:554 _summarize` 原本 `pnl == 0` 也算亏损、全盈利时 `profit_loss_ratio` 返回 0.0（把全胜显示成最差）。改为胜率 `wins/(wins+losses)`、新增 `breakeven_trades`、全盈利返回 `inf`。**`win_rate` 仍保留 0~1 比率口径**（历史台账就是 `0.1667`，且无 UI 消费），Sharpe 原本已是「全收益 + ddof=1」，未改。
- 测试：`test_backtest_pool` 53→63、`test_backtest_sweep` 68→80、新建 `test_research_backtest_metrics` 8 条；本地 155 条 OK。

### 32.2 新口径下的四窗口（277 只池，top_n=3，max_stocks=5，10 万，2026-11-04 真机）

| 窗口 | 收益 | 基准 | 超额 | 回撤 | Sharpe | 笔数 |
|---|---|---|---|---|---|---|
| 2023-11-01→2024-10-31 | +16.51% | +8.96% | +7.55pp | 22.91% | 0.884 | 34（skip 19）|
| 2024-11-01→2025-10-31 | +3.08% | +19.30% | −16.22pp | 7.38% | 0.303 | 11 |
| 2025-11-01→2026-10-31 | −9.96% | −14.35% | +4.39pp | 16.84% | −0.808 | 21 |
| 2026-01-05→2026-10-31 | −29.34% | −15.52% | −13.82pp | 30.83% | −2.070 | 22 |

### 32.3 0.04pp 的真相：不是顺序依赖，是第 40 轮的成交价守卫

同一窗口 y2（2024-11-01→2025-10-31）本轮读到 **+3.08% / 11 笔**，§27 的规范读数是 **+3.04% / 11 笔**；3y 窗口的 +42.50% / 48 笔则与 §27 逐位一致。先按「顺序依赖」假设做了三次真机复现（277 只池，`fwd` / `reversed` / `Random(7).shuffle`，每次前 `reset_runtime_caches()`）：

```
fwd {'ret': 3.08, 'trades': 11, 'sha': '3aa67d968dda5bee'}
rev {'ret': 3.08, 'trades': 11, 'sha': '3aa67d968dda5bee'}
shf {'ret': 3.08, 'trades': 11, 'sha': '3aa67d968dda5bee'}
```

**三次 orders 的 sha1 完全相同** → 顺序依赖在 y2 窗口已经被第 32 轮的 tie-break 消灭干净，§32.3 原先的猜测不成立。真实原因是 §27 的读数早于第 40 轮（`39fe4e1`）的成交价守卫：`_get_cached_price` 现在「帧过期 / 目标日超出帧末日」一律返回 None（宁可少成交，不拿错价成交），于是那些「用帧末日价冒充未来成交价」的成交被改写/顺延。y2 复跑明细：`skipped_no_price=0`、`skipped_no_data=0`、`exit_reasons {止盈3, 止损3, 回测结束平仓5}`、Sharpe 0.303、胜率 36.4%、PF 1.33、回撤 7.38%——笔数恰好不变、只有价格路径微调，符合「成交价被纠正」而不是「换了标的」。**结论：+3.08% 是当前代码的规范读数，§27 的 +3.04% 作废；顺序依赖问题按已修复处理，不再追。**

### 32.4 验证

- 容器全量（`7e4a2bc`）：**`Ran 2742 tests in 153.257s / OK (skipped=24)`**；`/health/ready=200`。
- 三组乱序复现见上；`test_suite_integrity` 通过（新增 `test_research_backtest_metrics` 无重名）。
- `--cache-stats` 真机（277 只池、3y）：**bars 命中 12554 / 未命中 19（99.8%）**、**price 命中 3716 / 未命中 0**、**eval 命中 0 / 未命中 12525**。解读：窗口守卫只在 19 只确实缺 K 线的标的上重取，没有把整池拖回网络（此前「历史日期切空窗」的 bug 修完后补的锚定/覆盖判断是有效的）；price 0 未命中说明取价路径没有落空（与 `skipped_no_price=0` 一致）；eval 命中 0 是回测的正常形态——每个 `(code, as_of)` 只评一次，缓存的价值在**盘前/选股的重复调用**而不是回测，所以这 12525 次未命中不是缺陷，但也说明「回测里给 eval 缓存加 deepcopy 是纯开销」。下一步若要提速，方向是「同日同日线只取一次」的批量取数，而不是调 eval 缓存的 TTL。

### 32.5 待办

1. `--cache-stats` 真机量化四窗口的取数代价（命中率、窗口守卫重取次数）。
2. 用新口径重跑 §19 网格、§23–§26 拆池（收益与笔数应与旧值逐位一致，若不齐才说明还藏着顺序依赖）。
3. `backend/tests/test_research.py::QualityGateTest` 3 条失败是**本机无交易日历**导致（注入 2025–2027 日历后全部通过），不是回归。
4. `backend/research/backtest.py` 的 `win_rate` 保留 0~1 比率（历史台账 `0.1667` 口径），不在 UI 展示，未改成百分数。

## §33 第 44 轮：回测热路径画像与三处提速（11-04 上午，`33b8b31`）

### 33.1 画像：88% 在 `evaluate_symbol`，两个因子异常慢

容器内 cProfile（60 只 × 2025 全年，`top_n=3`/`max_stocks=5`/10 万，结果 +19.76% / 16 笔，总 **37.0s**）：

```
ncalls  tottime  cumtime  function
    1    0.001   37.035   backtest.py:148(run)
  243    0.018   35.538   backtest.py:179(_simulate_day)
 1342    0.007   32.627   backtest.py:34(evaluate_symbol)          <- 88%
 1342    0.088    8.882   qbot_strategies.py:1109(_rsi_stochrsi_signal)  <- 6.6ms/次
 1342    0.028    7.004   fund_flow.py:176(get_fund_flow)
 5052    0.054    5.220   metrics_store.py:180(get)                <- 每次一条 Mongo 查询
 1342    0.079    4.453   qbot_strategies.py:1139(_arbr_signal)    <- 3.3ms/次
```

引擎循环本身只有 3s，K 线命中 99.8% —— 瓶颈是 **pandas 调度开销** 与 **逐次 Mongo 往返**，不是取数。

### 33.2 三处改动

1. **numpy 重写两个指标**（`backend/engine/qbot_strategies.py`）：`_rsi_stochrsi_signal`（:1109-1168）与 `_arbr_signal`（:1171-1204）改用 `sliding_window_view` + `np.where` 复刻原 mask/NaN 语义。微基准 **978.6→39.2µs（24.7×）/ 460.1→40.6µs（11.8×）**；4180 组新旧逐字段对比 **0 差异**（浮点重结合 ≤11 ulp）。唯一有意变化：空 DataFrame 旧实现抛 `IndexError`，新实现返回中性 —— 调用方有 `len(df) < 35` 守卫，正常路径不可达。
2. **历史读数行缓存**（`backend/engine/metrics_store.py`）：新增 `_rows_for(kind, code)`（LRU 512 条、TTL 300s、`_ROWS_LIMIT=5000`、`bisect` 查 `date <= as_of`、投影 `{_id:0}`、读库失败不写缓存），`get()` 的**历史路径**走缓存、**实时路径**（`as_of_date=None`）保持原样查库 + `is_live_stale`（不能把停更数据当今天证据）；`save()` 写后按 code 失效；新增 `cache_stats()` / `reset_metrics_cache()`。
3. **基准脚本** `backend/scripts/backtest_benchmark.py`（591 行）：`--repeat` 输出 `wall_s_mean/min/max`、`evals`、`ms_per_eval`、`cache_stats`，`--baseline-json` 对照旧结果（`ret_match`/`trades_match` 精确比较），`--profile` 出 cProfile 摘要。测试 `backend/tests/test_backtest_benchmark_perf.py` 58 条（因 `test_backtest_benchmark.py` 已被沪深300基准对照占用而改名）。

### 33.3 验证（`33b8b31`，已部署，ready=200）

- 容器全量：**`Ran 2817 tests in 149.505s / OK (skipped=24)`**。
- 基准（60 只 / 2025 全年，无 profiler）：`run1 20.08s`、`run2 10.03s`、`mean 15.05s`、`ms/eval 11.2`、`ret=+19.76% / 16 笔`、`ret_match=True`（与基线逐位同）。
- 同方法对照（都开 `--profile`，cProfile 开销一致）：**37.0s → 20.59s（−44%）**，`ms/eval 27.6 → 15.3`。
- 3y 全池（277 只）复跑：**+42.50% / 基准 +11.61% / 超额 +30.89pp / 回撤 22.91% / Sharpe 0.939 / 48 笔 / 跳过 19** —— 与 §31 逐位一致，说明提速没有动数值。

### 33.4 读法（别把冷热跑混了）

- `run1` 是**冷启动**（进程内缓存从零建）：20.1s；`run2` 是同进程热跑：10.0s。生产里每次回测都是新进程，**该看 run1**；同进程第二次跑才享受全部收益。
- 两个因子是**确定收益**（不依赖缓存）；行缓存的收益取决于「同一标的被反复查多少天」——回测里收益最大，盘前只查当天，收益接近 0。
- `--baseline-json` 的 `wall_delta` 会是空：旧 `baseline60.json` 是 `backtest_pool` 的输出，没有 `wall_s` 字段；要对照耗时必须用同一脚本产出的基线。

### 33.5 待办

1. 用新口径重跑 §19 网格与 §23–§26 拆池（收益/笔数应与旧值逐位一致；不齐才说明还藏着顺序依赖）。
2. system 段占 prompt 68–74%，做一次真实买卖样本的 A/B（此前 5 个有信息样本全 HOLD，证明不了）。
3. `metrics_store` 行缓存在盘前链路的收益要实测（`cache_stats` 已可用）；若为 0 就不要在实时路径引入任何缓存。

---

## 34. 第 45 轮：池级行缓存读数、校准段 A/B，以及一个进程级副作用泄漏（`2598dac`）

### 34.1 改了什么

1. **池回测报告行缓存命中**（`backend/scripts/backtest_pool.py`）：`--cache-stats` 与控制台第 2 行、JSON 顶层 `metrics_cache_stats`（恒写）接入 `metrics_store.cache_stats()`；`_reset_metrics_cache()` 与 qbot 的 reset 并排、在引擎构造前执行，避免把上一轮的命中算进这一轮。测试 147 条（新增 `FormatMetricsCacheStatsTest`、`CliMetricsCacheStatsTest`）。
2. **校准段 A/B 工具**（`backend/scripts/ab_calibration.py`，791 行 / 38 测试）：从回测 orders 取买入决策点，按 as-of 重建技术面，同一份 prompt 派生出「full（真实 `_review_calibration()` 文本）」与「compact（固定一句话）」两版，交替调用 quick 模型（奇数点 full 先），统计 chars / action / confidence / latency / agreement。用量 scene 打 `ab_` 前缀，不混进生产看板；`--dry-run` 只拼 prompt 不调模型。

### 34.2 修掉的缺陷：`_tag_usage_scene` 的进程级泄漏

工具把 `analyst._record_llm` 包装成加 `ab_` 前缀的版本，**跑完不还原**。同进程里接着跑任何 `fast_quick` 记账都会被记成 `ab_fast_quick`；实测 `test_ab_calibration` 先于 `test_prompt_budget` 执行时，后者「用量已落库」的断言必红（单跑却过）。这正是「测试顺序依赖」的典型来源。

- 修法：`_tag_usage_scene` 返回 `restore()`，`main()` 用 `try/finally` 还原；重复打标时返回空还原函数（不会叠成 `ab_ab_`）。
- 回归测试 3 条：打标后还原、幂等、`main()` 跑完 `analyst._record_llm` 仍是原对象。
- 一般教训：**任何进程级 monkeypatch 都必须有配对的还原路径**，哪怕只是改个字符串前缀；测试里「单跑绿、合跑红」优先怀疑这类泄漏。

### 34.3 真机验证（`2598dac`，已部署，ready=200）

- 容器全量：**`Ran 2864 tests in 144.243s / OK (skipped=24)`**。
- 3y 全池（277 只）：**+42.50% / 基准 +11.61% / 超额 +30.89pp / 回撤 22.91% / Sharpe 0.939 / 48 笔**（与 §31/§33 逐位一致）；`行缓存：hit=64486 miss=20470（75.9%）`，bars 99.8%、price 100%、eval 0%。
- 校准段 A/B（277 只池的真实 10 个买入点，真模型）：chars **1536.8 → 1172.8（−23.7%）**；**agree 9/10（90%）**；置信度均值 0.598 → 0.593（−0.005）；延迟 8160 → 7934ms（−0.2s，不显著）。
- 唯一分歧：`300124` 2023-11-02，full=`持有 0.55`、compact=`买入 0.56` —— 去掉校准段后模型在买入线附近更敢下手。
- **结论：不裁校准段**。它只有 392 字（23.7% 的 prompt），却真的压住过一次边界买入；延迟上也没有可回收的收益。system 段其余部分同理（占 68–74%，但没有证据表明删掉不改变判断）。

### 34.4 放弃的一项：KDJ 的 numpy 化

`_kdj_macd_signal` 占画像 4.1s/20.6s，但 `ewm(adjust=True)` 的权重是 `(1−α)^k` 的重尾归一，不是简单 EMA，无法用 `sliding_window_view` 逐位复刻。worker 试了 10 个探针脚本仍未做到 bit-exact，遂撤销（仓库里 10 个 `_probe_ewm*.py` 已清）。**教训：向量化只有在能证明「与旧实现逐位一致」时才上线；差 1ulp 就不是等价替换。**

### 34.5 待办

1. `metrics_store` 行缓存 miss 仍有 20470 次（3y/277 只），命中率 75.9%：可考虑「同 code 全量一次取、按 as_of 二分」而不是每日期一次查询。
2. 校准段 A/B 只有 10 点，需 20–30 点复验；另可取「分歧点」单独加跑 3 次，看是不是采样噪声。
3. KDJ 若要提速，只能重写成「递推 + 闭式系数」，并用真实序列 1e-12 级校验，不能拿近似当等价。
4. history 段仍无证据（台账 2026-06-25 才起），等更多真实买入样本。





## 35. 第 11 轮：行缓存快照、K 线日期数组、深度分析三段计时（`1b679ae`）

### 35.1 改了什么

1. **`metrics_store.preload(kind, codes)`**：回测开始前一次 `find({kind, code: {"$in": codes}}) + sort(code,date)`，按 code 分桶写入 `_snapshot`（不受 TTL/LRU 淘汰），`_rows_for` 先查快照。`backtest_pool` 在 `reset_metrics_cache()` 之后、引擎构造之前调用，`--cache-stats` 多打一行 `预载：codes=N rows=M`。
2. **K 线日期数组缓存**：`_bars_cache` 旁新增 `_dates_cache`（`np.ndarray` 归一化日期），帧切片/取价改用 `searchsorted`，去掉每次调用的 `astype(str).str[:10]`（原来 1358 次 × 900 行 = 3.0s / 20.6s）。2131 组新旧逐值对比 0 差异。
3. **深度分析三段计时**：`deep_signal` 落 `stages={data_ms, agents_ms, signal_ms}`；`token_source` 标 `estimate` 并在代码注释写明 TA-CN 拿不到真 token（`performance_metrics` 无 token 计数、messages 被 Msg Clear 清空）。

### 35.2 真机读数（容器 `1b679ae`）

- 全量 **`Ran 2925 tests / OK (skipped=24)`**。
- 3y 全池 277 只：+42.50% / +11.61% / +30.89pp / 回撤 22.91% / Sharpe 0.939 / 48 笔（逐位不变）；**行缓存 `hit=84579 miss=377`（99.6%）**，改前 `hit=64486 miss=20470`（75.9%）。
- 60 只 / 2025（hot 5 次）：`mean 7.40s`、`ms/eval 5.2`；改前 `mean 10.51s`、`ms/eval 7.8` → **hot 路径 −30%**。冷启动单次 24.16s / 8.83s 波动大，报性能一律看稳态。

### 35.3 口径变化（必须记住）

- `deep_signal.latency_ms` 现在是整段 `analyze_stock`（含数据准备与智能体），不再是「仅 process_signal」。历史 p50 18.9s 与新值不可直接比较。

### 35.4 发现

- `backend/tests/test_fast_second_usage.py:200-202` 的 `patch.dict("sys.modules", ...)` 退出时清空整个字典，会删掉窗口内新导入的 `numpy`，导致后续 `test_ab_calibration` 3 条失败（单跑通过）。属测试顺序污染，待修。

### 35.5 待办

1. 修 `sys.modules` 测试污染（改成精确增删被替换的键）。
2. `backtest_sweep` / `backtest_benchmark` 也接 `preload`。
3. 新口径重跑四窗口拆池与 §19 网格。
4. `fund_flow` 历史只有 366 行（277 只 3y），预载收益受限；要更大收益得先扩数据。

## 36. 第 12 轮 test：深度分析真机三段计时 + 测试顺序污染修复（`aab5c8d`）

### 36.1 真机读数（最重要）

`analyze_stock('600519', '2026-11-04')` 真模型 + 真数据层跑通，落库 `deep_signal`：

```
ok=true  latency_ms=390467  token_source=estimate
stages={"data_ms": 2779, "agents_ms": 371492, "signal_ms": 16195}
prompt_chars=4050  total_tokens=2779
```

- **95% 的时间在 `propagate()`（多智能体循环）**：数据准备 2.8s、信号抽取 16.2s 都是小头。
- 旧的「p50 18.9s」只统计了 `process_signal` 一段，与整段耗时不可比（已在 §34.2 标注节点计时的错位）。
- 当天的 371s 属数据源/网络状态（此前多次 RemoteDisconnected），不是常态；但阶段拆分从此可用。
- 历史 8 条旧 doc 的 `stages/token_source` 为 null，新 doc 起才有。

### 36.2 修掉一处测试顺序污染

`backend/tests/test_fast_second_usage.py` 原来用 `patch.dict("sys.modules", {"langchain_openai": ...})`，退出时 `clear()` 整个字典再写回快照，**把窗口内新导入的 numpy 删掉**；同进程后续 `test_ab_calibration` 的 3 条因此失败（单跑 12/12 通过）。

改为 `_patch_modules(stack, mapping)`：只替换/还原指定键，缺失键用哨兵区分。验证 `Ran 52 tests / OK`（修复前同命令 3 failures），容器全量 `Ran 2925 tests / OK (skipped=24)`。

### 36.3 待办

1. **深度分析逐节点计时**：`performance_metrics` 里已有 `node_timings`/`category_timings`，抽出来记进 `deep_signal`，回答「371s 花在哪个分析师/辩论轮」。
2. `backtest_sweep` / `backtest_benchmark` 接 `preload`。
3. 新口径重跑四窗口拆池与 §19 网格。

## 37. 第 14 轮：节点级耗时进台账、预载覆盖全部回测入口（`7d04027`）

### 37.1 改了什么

1. **深度分析节点计时**：`analyst._agent_timing(performance_metrics)` 把 TA 的 `node_timings`/`category_timings` 压成 `{total_s, nodes, top[≤5], category_pct}`，经 `_record_llm(extra=...)` 平铺进 `token_usage` 文档的 `agent_timing` 字段；无 `performance_metrics` 时不写。坏值（非数值/NaN/bool）跳过，不抛。
2. **`preload` 覆盖四个入口**：`backtest_sweep`（每格引擎构造前、批次去重）、`backtest_benchmark`（计时循环外一次）、`backtest_repeat`（`frozenset` 去重，shuffle 只预载一次）、`backtest_matrix`（在 `--worker` 子进程内）。失败静默，不影响结果。

### 37.2 真机读数（`7d04027`）

- 容器全量 **`Ran 2961 tests / OK (skipped=24)`**。
- 四窗口（277 只、top_n=3、max_stocks=5）与 §42 逐位一致：y1a **+16.51%**（超额 +7.55pp，34 笔，skip 19）、y2 **+3.08%**（−16.22pp，11 笔）、y3 **−9.96%**（+4.39pp，21 笔）、ytd **−29.34%**（−13.82pp，22 笔）。
- `backtest_benchmark`（60 只/2025，3 次）：run1 8.76s、run2 7.25s、run3 7.16s，`mean 7.72s`、`ms/eval 5.8`、`ret=+19.76%/16 笔` 不变。
- 单格 `backtest_sweep`：`+7.39% / −13.80pp / dd 7.69 / 15 笔`，CSV 11 列正常。

### 37.3 深度分析的内部构成（第一次看清）

```
latency_ms=505108  stages={data 2653ms, agents 493078ms, signal 9377ms}
agent_timing.total_s=487.26  nodes=18
top: Risky Analyst 55.8 / Bull Researcher 51.9 / Trader 50.3 /
     Msg Clear Fundamentals 48.3 / tools_social 46.9
category_pct: tool_calls 17.2 / message_clearing 11.4 / research_team 20.3
              analyst_team 0.0 / other 0.0
```

- **没有单一热点**：18 个节点、前五都在 47–56s，整体就是「多智能体轮次 × 每次 LLM 调用」。
- **节点名与耗时错位一位（上游 TA 的计时实现）**：`trading_graph.py` 在「chunk 到达」时才结算上一个节点——`chunk` 是节点完成时产出的，所以记在 `current_node_name` 名下的是**下一个节点**的耗时，最后一个节点永远没有记录。因此「`Msg Clear Fundamentals` 48s」不是清消息慢（清理是纯内存 pop），它实际是紧随其后的那个节点的耗时；`category_pct` 里的 `message_clearing 11.4` 同理。
- 结论修正：**不要按节点名做优化决策**；能信的只有「agent 段总耗时 493s」与「节点耗时分布（整体前移一位）」。要精确定位，需自己按 chunk 序列打时间戳（下一轮可做），或读 TA 上游是否已修。
- `category_pct` 合计只有 ~49%，`analyst_team=0.0`：TA 的分类按节点名前缀匹配，实际节点名（"Risky Analyst"）没进 analyst_team 桶。这是上游口径问题，我们照原值记录，不重算。

### 37.4 待办

1. ~~查 `Msg Clear *` 为何 48s~~ → 已查明是 TA 计时错位，不是清理慢；若还要节点级真相，需在 `analyst.py` 侧按 chunk 自己打时间戳（或在 `_agent_timing` 里把值按序列前移一位，但要先确认 TA 版本行为不漂移）。
2. 把四窗口读数更新进 §28（旧表是修复前口径）。
3. 新口径重跑 §19 参数网格。

## §34 第 15–17 轮：矩阵 CLI 真 bug、计时错位更正、裁判 payload、因子归因与 TP 的路径依赖（11-04，`f1e1456`）

### §34.1 `backtest_matrix` 的子进程参数是错的（真 bug，`4f6063c`）

`backend/scripts/backtest_matrix.py:483` 原来拼 `[sys.executable, "-m", WORKER_MODULE, "--worker", payload_path]`，但 `--worker` 是 `action="store_true"`，载荷必须走 `--payload PATH`。真机首跑每格 `worker 退出码 2`、stderr `error: unrecognized arguments: /tmp/backtest-matrix-.../cell-001.json`。

修法：抽出 `_worker_command(payload_path) -> list[str]`，测试里把命令喂回 `_build_parser().parse_args()`（原实现必红）。修后真机 `cells=1 ok=1 failed=0`，`orders_sha1=954da10c6c25b333`，与 `backtest_repeat --runs 2 --shuffle` 的两次 hash 完全一致 → 跨工具确定性成立。

教训：46 条单测只覆盖 `_run_cli()`，没覆盖「父进程怎么拼命令」——**CLI 的 argv 拼装必须有一条端到端断言**。

### §34.2 深度分析的节点计时整体前移一位（更正 §之前的解读）

`trading_graph.py:700-800` 在 chunk 到达时结算上一个节点的耗时，而 chunk 是节点**完成时**产出的：记录在 `current_node_name` 名下的是**下一个节点**的耗时，最后一个节点没有记录。所以「Msg Clear Fundamentals 48s」不是消息清理慢，而是紧随其后那个节点的耗时。

`backend/engine/analyst.py` 的 `_agent_timing(pm)` 只是原样搬运 TA 的 `node_timings`，因此 **`agent_timing.top` 的节点名与耗时错位一格**。HANDOFF 里不按节点名做任何优化决策；要按节点优化，得先在 `analyst.py` 侧自己按 chunk 打时间戳。

### §34.3 裁判 payload 补 `probability: None`（待续项清掉）

`backend/scheduler.py:110-133` 新增 `_umpire_state_unavailable(umpire)` 与 `_umpire_state_error(exc)`，两态都带 `probability: None`，调用点 `:383-391`。语义：`null` = 裁判没给概率，而不是「字段缺失」。14 条测试，含「剔除 probability 后与旧字面量逐字段相等」。

### §34.4 `backtest_holdstats --by-factor`：因子归因不再是临时脚本

买入单 `features.vote_*` 按 `因子|票向` 分桶（`boll|+1`、`boll|0`…），只统计已平仓成交，票向只认 -1/0/1；每桶 `n / win_rate(0~1) / avg_return / median_return(百分比)`，排序 n 降序再桶名升序，打乱输入结果不变。`--out` 顶层恒有 `by_factor`（未给 flag 为 `{}`）。

真跑（2025 年 60 只池、15 笔）：`boll|+1` 2 笔 50%/+0.00%、`kdj_macd|-1` 1 笔 100%/+10%、`ma|+1` 1 笔 0%/−10%、`ma|0` 1 笔 100%/+10% —— 样本太小，只能当「桶级读数」用，不足以给权重。

### §34.5 预热并发可配

`backend/engine/screener.py:33-36` 新增 `DEFAULT_NEWS_PREWARM_WORKERS=8`、`NEWS_PREWARM_WORKERS_ENV="QT_NEWS_PREWARM_WORKERS"`、`NEWS_PREWARM_MAX_WORKERS=16`；`:2478-2499` 纯函数 `_news_prewarm_workers(raw=None)`（脏值一律回 8，不抛）；`:2540` 调用处传 `max_workers=`；`:2575-2577` 日志新增 `scored/failed/timeout`。

### §34.6 参数网格（277 只，2023-11-01→2026-10-31，m5，10 万）

| SL/TP | top_n=2 | top_n=3 |
|---|---|---|
| 6/20 | +30.39 / +18.78pp / DD 23.37 / 0.821 / 50 笔 | +34.27 / +22.66pp / 21.42 / 0.895 / 48 |
| 6/30 | +27.36 / +15.75pp / 23.37 / 0.636 / 43 | +42.61 / +31.00pp / 21.42 / 0.861 / 41 |
| 8/20（默认） | +26.97 / +15.36pp / 22.40 / 0.690 / 47 | +42.50 / +30.89pp / 22.91 / 0.939 / 48 |
| 8/30 | +87.37 / +75.76pp / 22.40 / 1.666 / 44 | **+96.91 / +85.30pp / 22.91 / 1.645 / 41** |
| 12/20 | +12.07 / +0.46pp / 22.94 / 0.403 / 27 | −0.81 / −12.42pp / 24.07 / 0.033 / 27 |
| 12/30 | +11.57 / −0.04pp / 25.28 / 0.356 / 24 | +6.04 / −5.57pp / 25.42 / 0.226 / 24 |

### §34.7 四窗口复查：TP 是路径依赖，不是杠杆（**不改默认 0.20**）

| 窗口（top_n=3） | 8/20 | 8/30 | 8/40 | 6/40 |
|---|---|---|---|---|
| 2023-11→2024-10（基准 +8.96） | **+16.51 / +7.55pp** | +4.60 / −4.36 | +3.63 / −5.33 | +0.73 / −8.23 |
| 2024-11→2025-10（基准 +19.30） | +3.08 / −16.22 | +9.25 / −10.05 | +9.62 / −9.68 | +13.50 / −5.80 |
| 2025-11→2026-10（基准 −14.35） | −9.96 / +4.39 | **−5.15 / +9.20** | −13.11 / +1.24 | −11.65 / +2.70 |
| 2026-01→10（基准 −15.52） | −29.34 / −13.82 | −25.53 / −10.01 | −16.74 / −1.22 | −17.98 / −2.46 |

3y 窗口的 TP 单调性：tp20 **+42.50%**、tp30 **+96.91%**、tp50 **+17.70%**、tp100 **+54.92%** —— **非单调**。

更长的 3.8 年窗口（2023-01-03→2026-10-31）同样非单调：tp20 **+50.87%**（超额 +48.36pp、DD 21.67、Sharpe 0.857、49 笔）、tp30 **+72.06%**（+69.55pp、16.76、1.249、43 笔）、tp50 **+14.60%**（+12.09pp、33.14、0.328、30 笔）、tp100 **+32.40%**（+29.89pp、33.14、0.555、32 笔）。tp50 在两个窗口都是最差格 —— 这是「同一族参数在不同窗口排序完全不同」的又一例。

结论：tp30 的 3y 高收益来自「少数长持赢家恰好跨过窗口边界」的单一路径，换年度切分方向就反过来（y1a 偏好 tp20、y2/y3/ytd 偏好 tp30）。与 §28（h=90）、§21（权重实验）同类：**单窗口最优点不采**，默认 `take_profit_pct=0.20` 保持。

### §34.8 运维教训

- 容器里没有 `ps`/`pkill`；后台任务要 `setsid nohup docker exec ... < /dev/null &`，否则 SSH 断开会被收到。
- `prefetch_bars(codes, start_date, end_date)` 没有 `days`/`max_workers` 参数。
- 多参数格要用**同一进程**跑（同窗口缓存可复用）：逐格新进程会把 277 只的冷取成本乘 N。

## 35. 第 20 轮：深度分析真 token 首次落地（111k/次，原估 3k）、system 段 A/B、报表补 token_source/阶段占比（11-04，`16eef8f`）

### §35.1 真 token 计量：进程级临时 patch `ChatOpenAI._generate/_agenerate`

`backend/engine/analyst.py:126-393`：`_deep_token_meter()` 上下文管理器，只在 `ta.propagate(...)` 这一段开（`:548-557`），退出即还原；锁 + 引用计数支持嵌套/并发。取数顺序 `llm_output["token_usage"]` → `llm_output["usage"]` → `generations[i].message.usage_metadata`，脏值归零不抛；`total_tokens` 只补缺失的一段。

- 拿不到 → `usage=None`，`token_source` 保持 `estimate`，**绝不冒充 provider**。
- 拿到 → `llm_usage.record` 自己写 `token_source="provider"`（record 没有该参数，`extra` 里同名键属保留字段会被丢弃），更细来源记 `extra.usage_source="provider:meter"` + `extra.meter_calls=N`。
- 计数口径：只含 propagate 期间的调用（16 次），不含 `process_signal` 的 quick 调用——同一笔钱不记两次。

### §35.2 真机读数（`600519`，2026-11-04）

`latency_ms=349,557`、`stages={data:2,735, agents:329,445, signal:17,376}`、**`prompt_tokens=69,020` / `completion_tokens=42,037` / 合计 111,057**、`meter_calls=16`。
对照原先的估算口径 `prompt_chars=4,240`（≈3k token）：**深度分析的真实消耗是估算的 37 倍**。上一版「deep 只占窗口 prompt token 14.1%」的说法作废——真实占比要看按 provider 计量的记录，且每次深度分析就是 10 万 token 量级。

`agent_timing` 同样被这次运行刷新：`total_s=316.84 / nodes=18`，`top` 仍是错位一位的读数（见 §34.2），不按节点名优化。

### §35.3 system 段 A/B（`backend/scripts/ab_system_prompt.py`，33 条测试）

`FULL_HEAD` 661 字符（preamble 274 + 规则 256 + 输出规格 131）；`COMPACT_HEAD` 370（**−44.0%**，preamble+规则 −54.9%，输出规格逐字节保留）。`build_variant` 只换头、payload 与校准段逐字节不动，找不到 `"技术综合评分"` 标记返回 `None`（CLI 退出码 2）。偶数点 compact 先、奇数点 full 先，抵消前缀缓存。

真机 4 个历史买点（deepseek-v4.1-flash）：

| 指标 | full | compact |
|---|---|---|
| 整份 prompt 字符 | 1,518.8 | 1,227.8（−19.2%） |
| 延迟 | 5,964 ms | 3,286 ms（−45%） |
| 平均置信度 | 0.600 | 0.568（−0.033） |
| 结论一致 | — | **3/4（75%），1 次 action 改变** |

唯一分歧 `600016`：full=`买入 0.60`、compact=`持有 0.58` —— 正好压在 0.60 阈值上。**结论：不裁生产 preamble**；省 19% 字符换 25% 结论漂移（含一次越线买入变持有），要动必须在 30+ 个含实时新闻的点上重做，且只认「不影响越线决策」的结果。

### §35.4 用量报表补三块（`backend/scripts/llm_usage_report.py`，103 条测试）

`token_source_mix`（scene → estimate/provider/other，`provider:meter` 前缀归 provider）、`stage_shares`（data/agents/signal 的 p50 与占比）、`estimate_warning`（某 scene estimate ≥50% 且 n≥3 时告警）。`--json` 顶层新增三键。

真机（days=1）：`deep_signal estimate=2 provider=1 other=8`，阶段占比 `data 0.6% / agents 96.5% / signal 2.9%`。`other` 是 11-04 之前没有 `token_source` 字段的老记录，表头已写明「字段缺失或未知」。

### §35.5 待续

1. `token_source` 若要落成 `provider:meter`，需给 `llm_usage.record` 加参数（本轮不改，避免动记账契约）。
2. 深度分析 token 已可计量 → 下一步接「每次深度分析的成本上限/熔断」（111k/次 × 每天 N 只）。
3. A/B 扩到 30+ 点（含实时新闻日），再决定 preamble 去留。
4. `stream()/astream()` 路径不在 meter 覆盖内；当前 TA 走 `_generate`，若上游改动要复查。

## 36. 第 23 轮：深度分析日预算熔断、按模型计量与成本报表（11-04 下午，`7fc1f79`）

### §36.1 问题：单次深度分析 11 万 token、一轮 55 万，且此前没有任何上限

`config.yaml` / 运行配置里 `screening.deep_analyze_limit=5`、`analyze_parallel` 上限 8；实测单只深度分析 **111,057 token / 350 秒 / 16 次模型调用**（§35.2）。也就是说一轮盘前最多约 **55 万 token**，把候选数或并行度调大一格，成本线性放大，而且事后只有逐条文档能看出来。

同时有两处口径失真：
1. `analyst.py` 的 `deep_signal` 记录写的是 `quick_model`，而链路里真正烧钱的是 `deep_think_llm` → 成本报表按便宜的单价折算。
2. meter（§35.1）只记总量，不记每个模型各调用多少次 → 混用两个模型时分不清钱花在谁身上。

### §36.2 实现

- **`backend/engine/deep_budget.py`（新，纯函数，49 条测试）**
  - `spend_from_docs(docs) -> {"tokens","calls","failed"}`：失败调用照样计 token（钱已经花了）。
  - `read_limits(env=None)`：`QT_DEEP_DAILY_TOKEN_BUDGET` / `QT_DEEP_DAILY_CALL_LIMIT`，0 或未设为不限。
  - `allow(spend, limits)`：`>=` 判用尽，token 优先报 `token_budget_exhausted`，返回 `tokens_left/calls_left`。
  - `deep_call_reservation(est_tokens, spend, limits)`：连「这一只跑完会不会越线」一起判（`insufficient_headroom`）。
- **`backend/scheduler.py`**
  - `_deep_spend_today()`：按**北京时间自然日**汇总今日 `deep_signal` 文档；Mongo 读不到时 `unavailable=True` 并**放行**（读不到账不等于花完，日志 warning 兜底）。
  - `_reserve_deep_slot()`：判定通过就**预扣**一次（`tokens += 120k, calls += 1`）——深度分析是并发跑的，等结束再累加会让同一批一起越线；外层 `threading.Lock` 保护。
  - 每只标的在选分析器那一步判定：被拒 → `analyze_stock_fast` 降级 + warning + 计入 `summary.deep_budget_skips`。
  - 默认值 `DEFAULT_DEEP_TOKEN_RESERVE=120000`，可由 `config.analysis.deep_token_reserve` 覆盖。
- **`backend/engine/analyst.py`**：meter 增加按模型计数（`_MeterUsage(dict)` 仍是三键 dict，模型明细挂属性，落库结构不变）；`deep_signal` 的 `model` 改记 `deep_model`，并显式传 `token_source="provider:meter"`；失败路径（propagate 抛、外层兜底）同样按 `deep_model` 记 —— 同一条链路成功/失败不能落成两个模型。
- **`backend/engine/llm_usage.py`**：`record(..., token_source=None)`；白名单 `{"provider","provider:meter","estimate"}`；`provider*` 只有在 usage 两段真值齐时才生效，否则降回 `estimate`（不伪造真值）。
- **`backend/scripts/deep_cost_report.py`（新，63 条测试）**：按天（北京时区）/模型/scene 汇总 token 与金额，延迟 p50/p90，可配单价（`--price-in/--price-out` 或 `QT_PRICE_*_PER_MTOK`）；告警覆盖「deep 记成 quick」「同一 scene 混用模型」「estimate 占比 ≥50%」。
- **`docker-compose.yml`**：`quant-scheduler` 默认 `QT_DEEP_DAILY_TOKEN_BUDGET=600000`（按 5 只封顶，`.env` 可覆盖，设 0 即关闭）。

### §36.3 真机验证（部署 `7fc1f79`）

- 容器全量：**`Ran 3249 tests / OK (skipped=24)`**；`/health/ready=200`。
- 今日用量：`_deep_spend_today()` → `{"tokens": 131071, "calls": 10, "failed": 0}`。
- 熔断：limit=200k、reserve=120k 时，第 1 次 `allow=True`（余 68,929），预扣后第 2 次 `allow=False / token_budget_exhausted` —— 预扣生效，不会并发越线。
- 成本报表（`--days 7`）：11 次调用、134,145 token、**¥0.5378**、p50 21.8s / p90 390s；按天 11-03 1 次 / 11-04 10 次。
- `docker exec ... deep_budget.read_limits()` → `{'token_limit': 600000, 'call_limit': 0}`：预算已在生产生效（下一次 08:50 盘前日志会打「今日已用 / 限额 / 单只预留」）。

### §36.4 一个必须记住的发现：生产里 deep 与 quick 同名

容器里 `analyst.get_llm_config()` 返回 `provider=opencode`、`deep_model == quick_model == "deepseek-v4.1-flash"`（`config.yaml` 里写的 `deepseek-reasoner/deepseek-chat` 被 Mongo 配置或 .env 覆盖）。因此：

- 历史 11 条 `deep_signal` 记录虽然都记成 `deepseek-v4.1-flash`，**在成本上没有失真**——按 quick 单价算就是对的。
- 报表第一版按「记录的 model 与 quick_model 同名」告警，在这个部署下是**误报**。已改为「只有 `deep_model` 与 `quick_model` 实际不同名时才告警」，`--deep-model` 缺省从运行配置解析，解析不到就静默跳过该条。
- 反过来讲：这台机器的模型口径以运行配置为准，不能拿 `config.yaml` 当事实来源（`config.yaml` 里的双模型设置当前并未生效）。

### §36.5 待续

1. 观察明日 08:50 盘前的「深度分析预算」日志行与 `summary.deep_budget_skips` 是否按预期出现（今日是部署后第一次真实触发）。
2. 预算按**金额**而非 token 更贴近账单：单价可配后，可以让 `deep_budget` 直接吃「元」上限。
3. `stream()/astream()` 仍不在 meter 覆盖内（当前 TA 走 `_generate`）。
4. 若哪天把 deep/quick 真的配成不同模型，`deep_cost_report` 的错模型告警会自动开始生效——先确认记账已按 `deep_model` 落库（本轮已改）。

### §36.6 测试相位补记：预扣会越过限额（已修）、真机深度分析落地 `provider:meter`（14:40–14:50，`15e1c2b`）

**发现：`allow()` 只判「当前余额」，预扣后才越线。** 8 线程并发、限额 300k、单只预留 120k：

```
allowed: 3  spend: {'tokens': 360000, 'calls': 3}     # 超了 60k
reasons: ['token_budget_exhausted']
```

根因是判定用的是 `allow(spend, limits)`（只看 `spend.tokens < limit`），预扣发生在判定之后，最多能越一只的预留量。修法：`_reserve_deep_slot` 先判 `used + reserve > token_limit` → 返回 `insufficient_headroom` 且**不预扣**。复测同一场景：`allowed: 2  spend: {'tokens': 240000}`，恰好卡在 300k 以内。

**真机深度分析（`600519` 2026-11-04，14:39–14:46）：**

| 字段 | 值 |
|---|---|
| latency | 421,455 ms（`agents 402,418 / data 2,726 / signal 16,311`） |
| token | prompt 89,629 + completion 43,798 = **133,427**（`meter_calls=17`） |
| `token_source` | **`provider:meter`**（`record(token_source=...)` 落库生效） |
| `usage_source` / `meter_models` | `provider:meter` / `[{deepseek-v4.1-flash, 17 calls, 89,629/43,798}]` |
| `agent_timing` | `total_s=395.37`，`top` 仍是错位一位的读数（§34.2） |

**报表与预算联动：** `deep_cost_report --days 1` → 12 条、267,572 token、**¥1.0675**（今日 264,498）；`_deep_spend_today()` = `{tokens: 264498, calls: 11}`，按 600k 限额与 120k 预留，今日还能放 2 只。容器全量 **`Ran 3251 tests / OK (skipped=24)`**。

教训：**「判定 + 预扣」必须把预扣量算进判定**，否则并发下限流器本身就制造越线；这类缺陷单线程测试看不出来，得用线程池真跑一次。


## §37 第 25–26 轮：预热两段并发、预算下沉与对外可见（7361e6a）

### 37.1 诊断（第 25 轮 analyze）

- 复核池预热是选股路径上最后一段「纯等待」：`screener._prewarm_qbot_review` 先新闻预热、再 K 线预取，两段各自都是网络 IO，串行执行。
- 深度预算闸门只有单点测试（`_reserve_deep_slot` / `_deep_spend_today`），没有覆盖「盘前主流程被拒 → 降级」的集成路径。
- 预算对外不可见：`/api/llm/usage` 只有聚合，读不到「今天还剩多少」；而 `_deep_spend_today` 埋在 `scheduler.py`，从 API 导入会连带 apscheduler。

### 37.2 改动

- `backend/engine/deep_budget.py`：新增 `spend_today(db=_DB_UNSET, now=None)` —— 汇总今天（北京自然日）的 `deep_signal` 文档，是本模块唯一 IO 例外；不传 `db` 时惰性 `get_db()`，**显式 `db=None` 表示「确实没有库」**，直接返回 `unavailable`。任何异常都不抛。
- `backend/scheduler.py`：`_deep_spend_today` 改为薄封装 `deep_budget.spend_today()`，行为不变。
- `backend/engine/screener.py::_prewarm_qbot_review`：新闻预热与 K 线预取改为两线程并发，各自 try/except 隔离；info 日志格式串不变，耗时参数改墙钟，另加一条 debug 分项。
- `backend/api/routes.py`：`/api/llm/usage` 追加 `deep_budget` 块（限额 / 已用 / 剩余 / 是否可读 / 是否放行 / 原因），异常只返回 `{"unavailable": true}`，不 500。
- `docker-compose.yml`：`quant-backend` 也注入 `QT_DEEP_DAILY_TOKEN_BUDGET` / `QT_DEEP_DAILY_CALL_LIMIT`，与 scheduler 同源 —— 否则 API 会报一个调度器根本没在用的数字，本轮真机上就报成了 `limit_tokens: 0`。

### 37.3 真机读数（生产容器）

- 改前（`15e1c2b`，`run_screening('sim', save=False)`）：`复核池预热 120 只 … 耗时 22.4s`，整体 `wall=87.7s`，候选 15 只。
- 改后（`6385fb0`，同脚本同数据）：`耗时 15.6s`（−6.8s，−30%），整体 `wall=90.3s`（当天盘面变化，非本改动回归），候选 15 只。
- `/api/llm/usage?days=1` 的 `deep_budget`：`limit_tokens=600000, used_tokens=264498, remaining_tokens=335502, allow=true, unavailable=false`。
- 容器全量（`7361e6a`）：`Ran 3272 tests`，`EXIT=0`。

### 37.4 容器跑出来的一个真问题

`spend_today(db=None)` 最初把「没传」和「传 None」当同一件事（都去惰性连库）。本机没有 Mongo 时测试通过，容器里有 Mongo 时同一条测试失败（`unavailable` 变 False，而且读到了真实账）。这属于「行为随环境漂移」—— 已改为哨兵 `_DB_UNSET`，并补两条测试钉死：不传要连库、显式 `None` 不许回退连库。**教训：凡是「默认值 = 去连外部服务」的入口，都要给「明确没有」留一个独立取值。**

### 37.5 语义与待续

- 账本不可读（`unavailable=True`）：按已用 0 放行，但「单只预留 120k」仍参与 headroom 判定 —— 限额小于 120k 时依然全部降级。这是「预算买不起一次深度」，不是 fail-open 失效；若产品要求账本不可读时完全无视限额，需要改 `scheduler._reserve_deep_slot`。
- 待续：①预算改按金额（单价可配）；②`stream/astream` 的 meter 覆盖（本轮已确认 TA 只对 graph 流式、LLM 走 invoke，meter 的 `ChatOpenAI._generate/_agenerate` 覆盖完整）；③08:50 观察预算日志与 `deep_budget_skips`；④预热并发在上游限流时的副本调节（`QT_NEWS_PREWARM_WORKERS`）。
- **文档事故**：本轮 HANDOFF 与 journal 曾被 `Out-File -Encoding ascii` 写成问号（脚本里的中文在写临时文件时就被 ascii 掉了），已按行号截断重写。改文本一律用 `write`/`edit` 工具或「UTF-8 写出的 Python 脚本」，不要用 PowerShell 的 ascii 重定向转手。


## §38 第 29 轮：新闻分批并发、评分统计、画像工具、回测数据快照（c26fd79）

### 38.1 本轮改动

- `backend/engine/news_sentiment.py::llm_batch_news_assessment`：分批与 prompt 保持原样，批间改并发（`QT_NEWS_LLM_WORKERS`，默认 2、上限 4）；单批失败只降级该批；结果顺序与串行一致。
- `backend/engine/screener.py`：`last_scoring_stats()` + 固定日志 `评分阶段：workers=… evaluated=… skipped=… cache_hit=… cache_miss=… wall=…s per_symbol=…ms`，另带 `prewarm_s`/`eval_wall_s` 分项。评分行为、排序、线程池大小未动。
- 新建 `backend/scripts/screening_profile.py`：`Stage` / `format_stages` / `build_report` / `summarize_result` / `install_stage_probes`（幂等还原）/ CLI。它测不了线程内 CPU，只测调用线程墙钟 —— 这一点写进了 docstring，别把它当 profiler。
- `backend/engine/backtest.py`：`metrics["data_snapshot"] = {max_updated_at, docs, codes}`（一次回测最多一次查询，失败记 None，模块级负缓存避免单测各等 5s）。新增 `test_backtest_data_snapshot.py` 7 条。

### 38.2 数据版本问题（今天踩到）

15:25 的日线刷新重写了约 32 万条文档。同一窗口同一条命令：上午 `+16.51% / 34 笔`，下午 `+8.24% / 32 笔`（skip 都是 19）。两次计算都正确，差的是**数据版本**。从此所有回测读数必须带 `data_snapshot`，跨版本比较前先看 `max_updated_at` 与 `docs` 是否一致。

### 38.3 真机读数（c26fd79）

- 容器全量：`Ran 3322 tests / OK (skipped=24)`，exit 0。
- `screening_profile`：总 87.2s；`_apply_llm_news_assessment=46.5s`、`_fetch_spot_data=19.6s`、`_apply_qbot_strategy_scores=14.0s`（`prewarm_s=12.0s`）；候选 15、可买 0、最高 0.690。
- 评分统计：`workers=4 evaluated=120 skipped=0 cache_hit=0 cache_miss=120 wall=14.0s per_symbol=116.7ms`（首次全 miss；纯计算 ≈17ms/只）。
- 新闻并发：`批次=2 并发=2 墙钟=46.5s 单批=46.5/12.4s` —— 并发有效，但单批 60 只需 46.5s，瓶颈是批大小。
- y1a（c26fd79）：`+8.24% / 基准 +8.96% / 超额 −0.72pp / 32 笔`，`data_snapshot={max_updated_at: 2026-11-04 15:55:21, docs: 293862, codes: 277}`。

### 38.4 待续

1. 新闻批大小可配（默认不变），验证 N=30/4 批的时延与打分质量差异。
2. `screening_profile` 的阶段耗时写进 `screening_results.summary`，让盘前日志/前端直接可见。
3. 数据刷新结束后重跑四窗口与网格，表格逐行标注 `data_snapshot`。
4. 复盘「同一窗口两次读数差 8pp」：确认是数据版本还是复权口径刷新，若是后者要在文档里写清「前复权数据会被后来的分红/拆股改写」。

## §39 选股阶段耗时与新闻批大小（2026-11-04）

- `summary["stage_seconds"]`：`fetch_spot / prewarm / scoring / scoring_eval / llm_news / total`，
  其中 `scoring_eval = scoring - prewarm`（预热是评分的子区间，别相加）。
  日志同一份：`选股阶段：fetch_spot=19.6s prewarm=12.0s scoring=14.0s llm_news=46.5s total=87.2s`。
- 新闻 LLM 批大小可配：`QT_NEWS_LLM_BATCH_SIZE`（5..200，默认 8，等于旧常量，默认行为逐字节不变）。
  改动原因是单批 60 只一个 prompt 时 46.5s 且容易截断；批数随 `ceil(N/batch)` 自动变，并发仍受
  `QT_NEWS_LLM_WORKERS`（默认 2、上限 4）限制。
- `backtest_pool` 控制台新增 `数据快照：<max_updated_at> / <docs> 行 / <codes> 只`。
  同一条命令在数据刷新前后读数会变（y1a：+16.51% → +8.24%，同数据下重跑逐位一致），
  读任何回测数字都要带上这一行。
- 待续：真机批大小 × 并发 A/B；四窗口带快照重跑。

## §40 新闻批大小 A/B 与四窗口快照读数（2026-11-04）

- `summary["stage_seconds"]` 已在生产生效（`73ffa19`），六键口径见 §39；零候选/异常
  路径不写该键。真机样例：`fetch_spot 3.3 / prewarm 12.4 / scoring 14.5 /
  scoring_eval 2.1 / llm_news 20.7 / total 45.6`。
- 批大小 × 并发 A/B（每配置独立进程，热态重复）：`llm_news` 20.7s（8/2）、26.4s（8/4）、
  51.0s（16/4）——**与批大小/并发无单调关系**，主导因素是上游单次延迟；候选分数三组
  逐位相同（新闻研判不改分）。**默认保持 batch=8、workers=2**，可配项作为事故阀门。
- 四窗口（快照 `2026-11-04 16:27:25 / 293862 行 / 277 只`）：y1a +8.24%（−0.72pp，
  DD 22.87，32 笔）、y2 +3.09%（−16.21pp，11 笔）、y3 −12.50%（+1.85pp，20 笔）、
  ytd −26.34%（−10.82pp，23 笔，胜率 8.7%）。
- 纪律：回测读数必须带 `data_snapshot`；跨数据版本的数字不可直接比（同命令 y1a
  16.51→8.24 就是刷新造成的）。
- 待续：新闻 LLM 延迟优化（需 A/B）；y2 笔数少与 ytd 胜率低属策略层问题。

## §41 止损模式矩阵与三处 LLM 记账（2026-11-04）

- 止损模式 × 四窗口（277 只、top_n=3、m5、同一数据）：默认 `pct 8%/20%` 在三年
  （+34.19%）与 y1a 最优；`atr 2×` 在所有窗口都不如默认（换手翻倍）；关闭止损止盈
  只在 y2 牛市年更好（+10.94% vs +3.09%），但回撤/其他窗口更差。**结论：保持默认，
  不做静态切换**。三年 +34.19% vs「买入 5 只拿到底」+29.15%，回撤 22.9% vs 32.1%
  —— 策略增量约 5pp，主要价值是回撤控制。
- 新增三处 LLM 记账（`d5a1812`）：`news_assess`（新闻批量研判，含重试/失败）、
  `candidate_review`（复核池评审，含 repair 第二次调用）、`email_digest`（邮件生成）。
  真机首条 `news_assess`：20.2s、prompt 2406 字符、1504/462 token（网关无
  usage_metadata，按字符估算）。`news_assess` 写入带 1 秒熔断，避免 Mongo 不可达时
  拖慢选股。
- 部署：容器 `Ran 3376 tests / OK (skipped=24)`，`ready=200`。
- 待续：①同池「打分 vs 随机」对照，判断评分是否有信息量；②成本报表按场景看
  「选股一次多少钱」；③冷启动阶段耗时不可与热态横比。

### §42 评分排序的对照实验：把「排序」换成随机数

**动机**：第 34 轮拆池发现「混合池 ≤ min(个股, ETF)」，怀疑问题不在池子而在**排序**。做法是给回测引擎加一个对照开关 `selection_random_seed`：买入线 `score >= 0.60` 一个字不动（该不该有候选不变），只把「按分数从高到低取 top_n」换成「按 (种子, 日期, code) 派生的伪随机键取 top_n」。这样唯一的变量就是排序本身。

**方法**：277 只池、top_n=3、max_stocks=5、10 万、同一数据快照（`2026-11-04 16:56:59 / 293872 行 / 277 只`）；每个窗口跑 13 个种子（y1a/y2 只跑了 3 个），与默认基线比。

| 窗口 | 基线 | 随机均值 | 随机中位 | 标准差 | 最小/最大 | 跑赢基线 | 中位回撤 |
|---|---|---|---|---|---|---|---|
| 2023-11→2024-10 | +8.24% | +8.09% | +6.32% | 14.22 | −5.16 / +23.11 | 1/3 | 20.6% |
| 2024-11→2025-10 | +3.09% | +6.71% | +11.78% | 10.49 | −5.35 / +13.70 | 2/3 | 9.5% |
| 2025-11→2026-10 | **−12.50%** | **+1.52%** | **+7.37%** | 12.36 | −19.04 / +18.62 | **11/13** | 10.9% |
| 2026-01→10 | **−26.34%** | **−4.14%** | **−3.43%** | 8.50 | −17.85 / +8.87 | **13/13** | 12.0% |

**结论（重要）**：
1. 最近两个窗口里「按评分排序」比随机排序**差 20pp 以上**，且 13 个种子无一跑赢基线 —— 这不是噪声，是排序方向错了。
2. 与因子 IC 的旧读数一致：综合评分 5 日 IC ≈ −0.019、20 日 −0.031，本来就是弱负。
3. 早期窗口（2023-11→2024-10）基线仍优于随机中位（+8.24 vs +6.32），说明排序并非全程有害 —— 这正是「不按单窗口调参」的原因：**不能简单地把排序倒过来**，需要先做「反向排序」对照（下一轮）。
4. 随机模式**不是可部署策略**（换手、选股不可解释），它只是 null model：证明「评分排序在这个候选带里没有正信息量」。
5. 顺带证明：seed 1..13 的离散度（sd 8.5–14.2）说明**单次回测读数本身就有 ±10pp 的选股噪声**，此前所有 2–3pp 的超额结论都应带这个误差棒来看。

### §43 排名模式的逐年对照：结论是「排序没有稳定信息」，不是「反向更好」

用 `rank_lab` 在 mixed 池（277 只，top_n=3，m5，同一快照）跑三种排序，每格 random 5 个种子：

| 窗口 | score（默认） | reverse | random 均值 | random 中位 | random 区间 | random 跑赢 score |
|---|---|---|---|---|---|---|
| 2023-11→2024-10 | **+8.24%** | −10.99% | +3.87% | +0.29% | — | 1/5 |
| 2024-11→2025-10 | +3.09% | +10.47% | +7.24% | +11.78% | — | 4/5 |
| 2025-11→2026-10 | −12.50% | +1.13% | −0.55% | −2.74% | −9.28..+10.10 | 5/5 |
| 2026-01→10 | −26.34% | +12.32% | −6.81% | −3.43% | −17.85..+0.54 | 5/5 |
| 三年 2023-11→2026-10 | **+34.19%** | −6.35% | +8.04% | −0.68% | −12.57..+36.19 | 1/5 |

**结论**：
1. 排序的「信息量」是**窗口依赖**的：在 2023-11→2024-10 按分排序明显最好（+8.24 vs 随机中位 +0.29），在 2024-11 之后明显最差（y3/ytd 随机 5/5 全赢）。
2. 三年合计 score 仍然最高（+34.19），但 random 的 5 个种子跨度是 −12.57%..+36.19%（sd 19.35）——**单次读数根本区分不了**。把 3 年当成一个数看，等于用一个样本去评价一个 sd≈19pp 的分布。
3. 因此**不采用 reverse 作为生产策略**（它在 y1a 是 −10.99%，比默认还差 19pp），也**不能声称评分排序有 alpha**（最近两年 15/20 个随机种子跑赢它）。
4. 真正结论是：**候选带内部的排序没有稳定边际信息**。要继续用「按分取 top_n」，就得接受它只是一个规则、不是优势；要获得真优势，得换信息源（换手/流动性/相关性分散），而不是在排序上继续调参。
5. 附带：3 年那格运行前预取了 45 只缺失 K 线（脚本日志），分数格结果与 §32 的 +34.19 逐位一致，说明预取补的是窗口外数据、没有改变读数。

## 44. 回测会改实验数据：prefetch 只读模式 + ETF 配额对照（2026-11-05）

### 44.1 事故：同一份参数跑两遍，读的是两份数据

16 格 `max_etf_picks` 对照跑到第 5 格时发现每格 `daily_bars.max_updated_at` 都不同：
`13:07:45 / 13:09:00 / 13:10:10 / 13:11:16`（y1a 四格），而 07:50–11:20 的快照全是
`12:17:07`。同期 `daily_bars` 有 **16,054 条** `updated_at` 落在 13:05–13:12。

根因不是定时任务，是**回测自己的预取**：`backend/engine/qbot_strategies.py:457
prefetch_bars` 在库覆盖不足时会走 `_fetch_daily_bars_extended` 联网取数并写库；
`backend/engine/backtest.py:241-245` 每次 `run()` 都调它。于是每跑一格就把缺的
日线补齐一次——**实验本身在改实验数据**。以前没暴露，是因为每轮实验前数据都
已补齐（`_covers` 命中，预取退化成 no-op）；这轮 universe 扩到 277 只、窗口前推到
2023-11，缺前置窗口的标的够多，预取就从「读」变成「写」。

### 44.2 修复：只读预取 + 引擎开关

- `prefetch_bars(..., *, write=True)`：`write=False` 时库/缓存未覆盖直接 `skip`，
  **不联网、不落库**；并把未覆盖的旧帧从 `_bars_cache`/`_dates_cache` 踢掉
  （否则下游拿缺头缺尾的窗口算因子，比没数据更糟）。跳过数量单独打一行日志。
- `BacktestEngine` 新增 `prefetch_write` 配置（只认布尔 `False`；缺键/`0`/`"0"`/
  `"false"` 一律按写入，保持既有部署行为）。做对照实验时显式传 `False`。
- 新增 `backend/tests/test_prefetch_readonly.py`（10 条）：未覆盖不联网、覆盖照常
  入缓存、旧缓存被丢弃、`write=True` 仍联网、跳过计数日志、混合计数、缓存命中
  不读库、引擎配置三条路径（缺省 / False / 非布尔）。合跑 `Ran 152 tests / OK`。

### 44.3 16 格配额对照（只读，快照 `2026-11-05 13:22:47`，全程 `stable=True`）

277 只、top_n=3、max_stocks=5、10 万；同一快照、每格前后快照一致：

| 窗口 | cap=0（不限） | cap=1 | cap=2 | cap=3 |
|---|---|---|---|---|
| 2023-11→2024-10 | +7.57% | +7.69% | +0.96% | **+12.03%** |
| 2024-11→2025-10 | +3.09% | **+8.83%** | +8.65% | +3.09% |
| 2025-11→2026-10 | −12.50% | −5.35% | **−4.91%** | −6.47% |
| 2026-01→10 | −26.34% | **−1.35%** | −8.67% | −13.71% |

- cap=1 对 4/4 窗口都不劣于基线（+0.12 / +5.74 / +7.15 / **+24.99pp**），满足预先
  登记的通过标准；但 cap 维度**非单调**（y1a：cap1 +7.69 → cap2 +0.96 → cap3 +12.03），
  单条路径说明不了问题。
- 注意 y1a cap=0 这次是 **+7.57%**，而 §40 之前是 +8.24%：差别来自只读模式——
  以前那 8.24% 用到了「预取现补」的 K 线，这次没补，少数标的按数据不足跳过。
  这正是为什么读数必须带快照、且对照必须同模式。

### 44.4 配额 × 种子（y3，random 排序，5 个种子，同一快照 `stable=True`）

| cap | 各种子收益 | 均值 | 中位 | 标准差 | 最差 | 最好 |
|---|---|---|---|---|---|---|
| 不限 | −9.28 / +10.10 / −2.74 / −8.83 / +7.99 | −0.55% | −2.74% | **9.16** | **−9.28%** | +10.10% |
| 1 | −4.78 / −5.18 / −4.51 / +2.12 / −3.59 | −3.19% | −4.51% | **3.02** | **−5.18%** | +2.12% |

结论：**cap=1 是降波动/压尾部，不是收益增强**——均值略低（−3.19 vs −0.55），但标准差
从 9.16 收到 3.02、最差从 −9.28 抬到 −5.18。它的收益效应**依赖排序**：按分数排序时
4/4 窗口改善，按随机排序时均值略降。这与 §43「排序没有稳定 alpha」一致：配额不是
alpha，是仓位结构约束。

### 44.5 方法学（写进流程）

1. 回测读数必须带 `data_snapshot`，且**运行前后各取一次**——只取运行前看不出「跑的过程
   中被改了」。
2. 「同一份数据跑两遍」在有联网预取的系统里默认不成立：要么 `prefetch_write=False`，
   要么把数据冻结成不可变快照。
3. 跨格/跨轮对比先按 `stable` 标志过滤；不可比的数字不写结论。
4. CLI 事故签名：`config` 放错层级（`codes` vs `universe`、`max_etf_picks` 与
   `risk_overrides` 混层）时，新增的 `config_echo` 会直接把「请求值 vs 生效值」并排打出来
   （§45）。`--limit` 截的是文件序，不是抽样器。

### 44.6 待办

- [ ] `rank_lab` / `sweep` / `repeat` / `matrix` 统一暴露 `--no-prefetch-write`（本轮靠脚本注入）。
- [ ] ytd 也跑「cap × 5 种子」分布（本轮只跑 y3）。
- [ ] cap=1 是否进生产：需要先回答「生产防御档只放宽基/策略 ETF 时，cap 是否还有约束意义」。
- [ ] `daily_bars` 的 16,054 次改写已发生：核对是否有标的被写成「部分区间」而丢了更早历史。


### 44.7 测试相位补记：静默失效的键被抓住

- 引擎级只读验证：`prefetch_write=False` 跑 20 只/ytd，`stable=True`（快照前后都是
  `13:22:47`），且成功路径的 metrics 不多出任何 prefetch 键（键集契约未破）。
- 配置笔误诊断（真机）：`universe` 写成 `codes` → 错误文本直接列出当前键表；
  **`max_etf_picks` 塞进 `risk_overrides` → 引擎照跑 `status=done`，参数被静默忽略**
  （这就是那 16 格全格「配额没有效果」的真正原因）。
- 当场修：`BacktestEngine` 现在对 `risk_overrides` 里未识别的键发 warning
  （`risk_overrides 含未识别键 ['max_etf_picks']，引擎会忽略它们（... 属于顶层配置）`），
  非 dict 的 `risk_overrides` 也不再抛 `AttributeError`。新增 3 条测试，真机复验
  确认警告出现在日志里、回测仍正常完成。
- 数据覆盖核对：277 只全部有 K 线；长历史标的（600519/000858/510050/300750）
  起始日仍在 2022 年（约 1028–1129 根），说明 16,054 次改写是 **upsert，没有截断
  历史**；`159901` 从 2023-11-01 起只有 727 根是数据源本身的覆盖，不是本次事故造成。
- 容器全量 `Ran 3602 tests / OK (skipped=24)`（`a32baf5`）。


### 45. 配额（`max_etf_picks`）的随机对照与 ETF 早史回补受阻

**cap × 5 种子（ytd 2026-01-05→2026-10-31，mixed 池 277 只，random 排序、top_n=3、m5、只读）**

| cap | 收益（5 个种子） | 均值 | 中位 | 最差 | 回撤均值 |
|---|---|---|---|---|---|
| 0（不限） | −5.18 / −10.73 / +1.89 / −15.06 / +7.42 | **−4.33** | −5.18 | **−15.06** | 13.3 |
| 1 | +2.08 / +14.29 / +8.05 / +1.30 / −4.75 | **+4.19** | +2.08 | **−4.75** | 13.9 |
| 2 | +2.22 / +1.68 / +3.36 / −8.79 / −1.63 | −0.63 | +1.68 | −8.79 | 13.1 |
| 3 | −1.08 / −0.78 / +0.59 / −7.04 / +1.68 | −1.33 | −0.78 | −7.04 | 12.8 |

- 与打分排序的 16 格对照一致：**cap≥1 的均值都高于 cap=0**（ytd 分数口径 −26.34 → cap1 −1.35），
  且 cap=1 的最差种子从 −15.06 抬到 −4.75。但 cap 维度**非单调**（cap2 均值 −0.63），
  说明这不是「越多越好」的连续效应，而是「别把 5 个仓位都押在同一类资产」的边界效应。
- **不采用的理由（方法学）**：个股池 84 只都是「活到今天且有三年数据」的标的，存在存活偏差；
  cap=1 等价于把更多仓位让给个股，其增益无法与偏差分离。要采用必须先有 point-in-time
  股票 universe（按当日可得成分），否则就是把偏差当 alpha。

**ETF 早史回补受阻（真因）**

- 53 只 ETF 只有 2023-11 起的数据，回补 `--start 2022-03-01` 跑完 `ok=53 rows=0`。
- 单只复现：`159901` 库内 `src=sina_etf`（不复权），上游当前返回 `src=em`（qfq），
  重叠 4 天中位偏差 **3.3242%** → `bar_store` 的跨源基准校验拒绝落库（这是设计如此）。
- 结论：**要补早史只能「整段单源重建」**（`purge` 后从 em/tx 重拉 2022→2026），
  不能拼接两种复权口径。本轮不做（会改写 53 只的全历史，且与当前四窗口起点
  2023-11-01 无关），记为待办。
- 另注：库内 ETF 的源本来就不统一（`510300 tx` / `512890 tx` / `159901 sina_etf`），
  单只内部一致即可，跨只比较收益不受影响（收益是比值）。

## §46 · 实验脚本的只读默认、单源重建与股票元数据（2026-11-05）

**46.1 为什么改默认**
回测的 `prefetch_bars` 在库覆盖不足时会联网补 K 线并写库。11-05 一次 16 格对照期间
`daily_bars` 有 **16,054 条**文档被实验自己改写，「同一参数跑两遍」读到两份数据。
现在：`prefetch_write=False` 是**引擎级只读**（不联网、不写库），实验脚本默认启用。

**46.2 三个入口的默认值**
| 入口 | 默认 | 打开写库 |
|---|---|---|
| `backtest_pool` | 不写键（沿用引擎默认=写） | `--prefetch-write` |
| `backtest_sweep` / `repeat` / `matrix` | `prefetch_write=False` | `--prefetch-write` |
| `rank_lab` | `prefetch_write=False` | `--prefetch-write` |

`backtest_benchmark` 复用 `backtest_repeat.build_config`，因此也默认只读（其配置断言已同步）。

**46.3 单源重建脚本**
`backend/scripts/rebuild_bars_single_source.py`：`plan_rebuild` 判定 `rebuild` / `skip_covered`
（要求 `first <= start+7`、`last >= end-10`、`n >= min_bars`、且 `distinct(src)` 单源）；
`validate_series` 六类不合格（缺列/乱序/重复日期/首日太晚/末日太早/根数不足）；
无 `--purge` 时绝不删写，`--purge` 前把 `(first,last,n,src)` 写进 JSON 报告。
真机 dry-run：`159901` → 混源 `em/sina_etf/tx`、起点 2023-11-01 → 需整段重建。

**46.4 股票元数据**
`stock_meta`（`_id=code`）已有 **4606** 条（沪主板 1700 + 深 2906），幂等：
第二次运行 `写入 0 只 / 元数据无变化`。`listed_before(meta, date)` 供按日期过滤。
**缺口**：不含科创板/北交所/ETF → 池内 84 只个股有 19 只 688/689 缺失，193 只 ETF 无上市日。
（池内 84 只个股全部在 2023-11-01 前上市，新股偏差不存在；剩余偏差是退市股缺失。）

**46.5 验证**
本地 478 条相关测试 OK；容器 `Ran 3720 / OK (skipped=24)`；只读实证：`--no-prefetch-write`
跑 pool 前后 `daily_bars.max(updated_at)` 不变（`2026-11-05 14:12:36`）。

## §47 · 只读工具端到端验证与单源重建真跑（2026-11-05）

**47.1 跨工具确定性**
`backtest_repeat`（2 次乱序）与 `backtest_matrix`（1 格子进程）对同一 20 只/ytd 得到
同一个 orders sha1 `3a804a3a5c52c61f`、`ret=-1.04%`、13 笔 → 子进程隔离没有引入差异。

**47.2 单源重建真跑（159901）**
重建前 727 根、三源混合（sina_etf 530 / em 195 / tx 2）、起点 2023-11-01；
重建后 1136 根、单一 `em`、覆盖 `2022-03-01..2026-11-05`、无重复日期。
先备份 727 行到 `/app/data/backup_159901.json`，报告写 `/app/data/rebuild_159901.json`。

**47.3 混源盘点（277 只池）**
| 类型 | 数量 |
|---|---|
| 纯 tx | 156 |
| 纯 em | 58 |
| 纯 bs | 6 |
| 纯 sina_etf | 6 |
| **混源** | **51**（102 个切换点） |

切换日价格跳变最大 3.63%（300760，2026-10-26 tx→em）。混源 = 复权口径拼接，
会在切换日引入几个百分点的伪收益；当前四窗口起点 2023-11-01 已落在多数个股的 em 段内，
但 ETF（如 515980 于 2025-12-17 切换）仍受影响。

**47.4 两个操作约定**
1. `backtest_repeat` / `backtest_matrix` 无 `--limit`，用小清单文件（`codes20.txt`）。
2. 重建会写入当天未收盘 bar（159901 11-05 成交量偏低）；回测 `end` 必须落在已收盘交易日。

---

## 48. 上市日推断、单源重建落地与「事后样本」过滤（2026-11-05）

**48.1 117 只失败的真因（不是取数截断）**
`rebuild_bars_single_source` 的校验把「序列首日晚于请求起点」判成截断，但有些 ETF
本身就是 2022-11 之后才上市 —— 首日晚是事实，不是缺陷。批量重建里 117 只因此被回滚
（`before == after`，数据无损）。修复：仅在**失败原因全部是「首日…」**时才探测上市日，
用两家源（em / tx）各取最早一天，两家一致且与序列首日相差 ≤5 天才按「实际上市日」放行，
并把 `{requested, effective, evidence}` 写进报告。单只 `159680` 实测两家都给
`2022-11-30`，与 `stock_meta` 一致。

**48.2 重跑结果**
117 只里**重建 114 只 / 写入 62,394 根**，剩 3 只失败且合理（2026-07/08/09 才上市，
83/39/43 根 < `min_bars=120`）。

**48.3 重建改变了读数（快照 `2026-11-05 14:59:12 / 301,699 行 / 277 只`）**
| 窗口 | 重建前（13:22:47） | 重建后 | 差 |
|---|---|---|---|
| y1a 2023-11→2024-10 | +7.57% | **+9.04%**（超额 +0.08pp） | +1.47pp |
| y2 2024-11→2025-10 | +3.09% | +3.09%（−16.21pp） | 0 |
| y3 2025-11→2026-10 | −12.50% | **−7.41%**（+6.94pp） | +5.09pp |
| ytd 2026-01→10 | −26.34% | **−29.34%**（−13.82pp） | −3.00pp |
方向不统一 —— 再次说明**跨快照数字不可横比**，每份读数必须带 `data_snapshot`。

**48.4 `--listed-before`：能剔除事后上市，但剔不掉「已退市」**
`backtest_pool --listed-before auto` 用 `stock_meta.list_date` 剔除「起点时还没上市」的
标的；元数据缺失的保留并计数（用「查不到就删」修偏差等于制造另一种偏差）。
题外事实：`stock_meta` 5,771 条全部有 `list_date`，277 只池 277/277 覆盖；本次四窗口
跑下来 `universe=277`、`universe_excluded=null` —— **因为池子本来就是按「3 年 K 线」筛的**，
天然只含起点前已上市标的。该开关对「全 A 池」才有意义；存活偏差里最硬的一半
（退市股根本不在库里）任何开关都补不回来，只能上 point-in-time 成分股。

**48.5 数据侧现状**
- `stock_meta` 新增科创板 618 / 北交所 354 / ETF 277 的上市日（sync 幂等，二次运行 0 写入）。
- ETF 历史多为单源：纯 tx 156 / 纯 em 58 / 纯 bs 6 / 纯 sina_etf 6 / 混源 51（重建后减少）。
- 重建会写入当天未收盘 bar，回测 `end` 必须取已收盘交易日。

---

## 49. `stock_meta.market` 脏数据修复、池构建工具与「个股 vs 全池」对照（2026-11-05，`06139e3`）

**49.1 事故与修复**

`sync_stock_meta --include-etf --etf-from-file codes3y.txt` 把清单里**每只代码**都写成
`market="etf"`，其中 84 只其实是个股（600519 贵州茅台、000001 平安银行、000333 美的集团…）。
运行时选股用前缀判定（`instrument_kind.is_etf_code`）不受影响，但任何按 `stock_meta.market`
聚合的分析都会错（上一轮「全 A 池」统计因此错成 222 只股票 / 3y 2 只）。

修复分三层：

1. `backend/engine/instrument_kind.py` 新增 `market_of(code) -> sh|sz|star|bj|etf|unknown`
   （ETF 前缀优先，再 688/689→star、8/4/92→bj、00/30/20→sz、6→sh），作为市场归属唯一口径。
2. `sync_stock_meta`：`etf_records` 只接受 `is_etf_code` 为真的代码（非 ETF 计入 `non_etf`
   并跳过）；`merge_meta` 拒绝「个股声明 market=etf」的整条记录（计 `rejected`）；
   `market` 只信前缀，与库里不一致时**只在缺失时补**，不覆盖。
3. 新增 `--repair-market`（默认 dry-run，`--apply` 才写，只 `$set market + updated_at`，
   `unknown` 跳过并计数）。

真机：`修复 market：待修 84 条 / 已修 0 条` → `--apply` → `已修 84 条`；复验
`mismatch=0`，分布 `sz 2906 / sh 1700 / star 618 / bj 354 / etf 193`。这 84 只代码在
`signals/holdings/watchlist/orders/trades` 的引用数全为 0 —— 只污染分析，不影响交易链路。
**修正上一轮的通过标准**：`market=etf` 应为 **193**（池内真 ETF 数），277 是「193 ETF + 84 个股」。

**49.2 两个新工具**

- `backend/scripts/build_universe.py`：`daily_bars` 聚合（`n/first/last`）+ `market_of`
  分市场 + `stock_meta.list_date` 过滤，`--tier {3y,1y,all}` / `--markets` / `--listed-before auto`
  / `--out` / `--json`；`3y` = 首根 ≤ 2023-11-01 且 ≥700 根，`1y` = 首根 ≤ 2025-11-01 且 ≥230 根。
- `backend/scripts/source_mix_audit.py`：按代码列出 `daily_bars.src` 的切换点与跳变幅度
  （`jump_pct`），按最大跳变降序，用来决定「先重建哪几只」；`--min-jump` 默认 1.0。

真机建池：`--tier 3y --markets stock` → **86 只**（sh 42 / sz 24 / star 20 / bj 0）；
`--markets all` → **296 只**（ETF 210 + 个股 86）。`--listed-before auto` 在这两个池上
剔除 0 只（池子已按 3 年 K 线筛过，天然只含起点前已上市）。

**49.3 个股池 vs 全池（同快照 `2026-11-05 15:29:22`，top_n=3、m5、10 万、`--no-prefetch-write`，8/8 `stable=True`）**

| 窗口 | 个股 86 只 | 超额 | 全池 296 只 | 超额 |
|---|---|---|---|---|
| 2023-11→2024-10 | **+20.87%**（DD 24.01 / Sharpe 1.02 / 43 笔 / skip 6） | **+11.91pp** | +13.05%（DD 22.91 / 0.74 / 31 笔 / skip 61） | +4.09pp |
| 2024-11→2025-10 | +10.12%（DD 10.49 / 0.70 / 17 笔） | −9.18pp | +3.09%（DD 7.38 / 0.30 / 11 笔） | −16.21pp |
| 2025-11→2026-10 | **+20.03%**（DD 10.15 / 1.27 / 24 笔） | **+34.38pp** | −7.41%（DD 17.92 / −0.46 / 25 笔） | +6.94pp |
| 2026-01→10 | **+0.92%**（DD 16.35 / 0.15 / 24 笔） | **+16.44pp** | −23.76%（DD 25.37 / −1.86 / 22 笔） | −8.24pp |

**在同一个可回测池子里，掺入 ETF 在四个窗口全部拉低收益**（y3 −27.4pp、ytd −24.7pp），
且没有换来更好的回撤（y3/y1a 回撤反而更差）。与 §48 的「个股 84 只 +14.50%（y3）」相比，
本次 +20.03% 的差异来自 15:25 之后的数据重建（ETF 早史补齐 + 只读预取），两组不可横比。

**49.4 解读边界（必须一起读）**

1. 86 只个股是「有 3 年 K 线且活到今天」的样本，存活偏差仍在；ETF 210 只里不少是
   2023 年后上市（y1a `skip=61` 即由此而来）。
2. 因此这组数字说明的是「**在当前可回测样本里**，ETF 的动量评分把组合拖向追高—回撤」，
   不是全市场结论；要下全市场结论必须 point-in-time 成分股（HS300 历史名单）。
3. 生产侧「防御档只放宽基/策略 ETF」的 10-26 决策，其回测依据本身也建立在混合池上；
   本轮提供了「池结构会显著改变结论」的直接证据，重审时应把这层偏差一起考虑。

**49.5 验证与部署**

- 本地四模块 `Ran 222 tests / OK`（`test_instrument_kind_market` 26、`test_sync_stock_meta` 86、
  `test_build_universe` 84、`test_source_mix_audit` 42）。
- 部署 `06139e3` → `/health/ready=200`；修复脚本在容器内执行并复验。
- 待续：①`--markets stock --tier 1y` 做更大样本对照；②`source_mix_audit` 盘剩余混源并按跳变补单源；
  ③若确认 ETF 拖累，重审 10-26 的防御档口径（需回测证据，不按单窗口改）。

---

## 50. 测试相位：更大个股池的稳健性检验与 `stable` 判据的缺陷（2026-11-05）

**50.1 `source_mix_audit` 真机（277 只池）**：`混源 0 只 / 单源 277 只 / 最大跳变 -`
——上一轮单源重建（114 只补早史）之后池内混源已清零；§47.3 的「混源 51 只」不再成立。

**50.2 `build_universe` 三档口径**

| 命令 | 结果 |
|---|---|
| `--tier 3y --markets stock` | 86 只 |
| `--tier 3y --markets all` | 296 只（ETF 210 + 个股 86） |
| `--tier all --markets stock --listed-before 2024-11-01` | **297 只** |
| `--tier 1y --markets stock` | 5 只 |

`tier` 是**互斥档位**（3y / 1y / none 三选一），不是「至少 N 年」：有 3 年数据的标的不会落在 1y。
要「尽可能大的样本」应用 `--tier all --listed-before <起点>`，否则会建出只有 5 只的池子。

**50.3 更大个股池的稳健性（297 只，top_n=3、m5、10 万、只读）**

| 窗口 | 个股 297 只 | 超额 | 个股 86 只 | 全池 296 只 |
|---|---|---|---|---|
| 2023-11→2024-10 | +20.87%（43 笔，skip 9528） | +11.91pp | +20.87% | +13.05%（+4.09pp） |
| 2024-11→2025-10 | +17.30%（18 笔） | −2.00pp | +10.12%（−9.18pp） | +3.09%（−16.21pp） |
| 2025-11→2026-10 | +10.60%（27 笔） | +24.95pp | +20.03%（+34.38pp） | −7.41%（+6.94pp） |
| 2026-01→10 | −5.68%（27 笔） | +9.84pp | +0.92%（+16.44pp） | −23.76%（−8.24pp） |

「个股池 > 混合池」在四个窗口仍成立，但幅度要打折（y3 +24.95 vs +34.38）——86 只那组有名单红利。
y1a 两池完全相同，因为 297 只里只有 86 只有 2023-11 起的 K 线，其余全被 `skipped_no_data` 跳过。

**50.4 一个必须修的量具缺陷：`stable` 判据被外部写入污染**

四次运行 `stable` 全为 false，但写库的不是回测：16:11–16:12 定时任务刷新了
**2026-11-02..04** 的日线共 1,329 条，全部在四个窗口（截止 2026-10-31）之外。

- `data_snapshot.max_updated_at` 是**全局**最大值 → 任何与窗口无关的写入都会把 `stable` 打成 false，
  这个判据目前没有区分力。
- 另：`daily_bars.updated_at` 存的是**字符串**（`"2026-11-05 16:11:12"`），区间查询必须用字符串边界；
  用 datetime 查会静默返回 0（本轮踩过一次）。

改法（下一轮）：`data_snapshot` 改为**窗口内**口径（`date between start..end` 的最大 `updated_at` + 行数），
并把 `stable` 拆成 `write_mode`（本进程是否允许写）与 `external_writes`（窗口内是否被外部改过）。

## 51. 窗口内数据快照、`snapshot_window` 与 `--tier` 语义（2026-11-05，`04eb018`）

§50.4 的量具缺陷已修。三处改动都做到「默认路径逐字节不变、旧产物照读」：

### 51.1 `data_snapshot` 改为窗口内口径（`backend/engine/backtest.py:758-830`）

- 查询 match 增加 `date: {"$gte": start_date, "$lte": end_date}`，`find_one`（取 `max(updated_at)`）
  与 `count_documents` **共用同一份 match**，避免两处口径漂移。
- 快照结构保留旧三键并追加两键：
  `{"max_updated_at", "docs", "codes", "window": {"start", "end"}, "scope": "window"}`。
- **窗口外的写入不再改变快照**：2026-11-05 16:11 那次刷新 11-02..04（窗口外）之后，
  同一窗口两次运行的快照仍逐键相等 —— 「同一份数据跑两遍」这个判据恢复了。
- 空池（universe 为空）不查库，直接返回全零结构（`$in: []` 什么都匹配不到，
  记 `None` 会与「查询失败」混为一谈）；`_snapshot_db_missing` 负缓存与异常退化语义不变。

### 51.2 池脚本打印窗口（`backend/scripts/backtest_pool.py`）

```
收益 +26.95% | 基准 +8.96% | 超额 +17.99pp | 回撤 15.14% | Sharpe 1.457 | 交易 16 笔 | 跳过 0
数据快照：2026-11-05 15:28:28（2023-11-01..2024-10-31；4840 行 / 20 只）
```

- 旧产物（没有 `window`）逐字节沿用旧格式 `数据快照：<ts> / N 行 / M 只`；
  12 种脏 `window`（None/str/list/int/`{}`/缺一边/非 str/空串）一律退化到旧格式，不抛异常。
- `--out` 的 JSON 顶层新增 `snapshot_window`（`{"start","end"}` 或 `null`，键恒定存在），
  紧跟在 `metrics` 之后；完整键序已冻结为契约：
  `config, config_echo, metrics, snapshot_window, orders, nav_curve, cache_stats,
  metrics_cache_stats, metrics_preload, cache_stats_before_reset`。

### 51.3 `build_universe --tier` 写明互斥

`--help` 现在写的是：
`覆盖档位（互斥，三选一）：3y/1y/all（默认 3y）。3y = 首根≤2023-11-01 且根数≥700；
1y = 首根≤2025-11-01 且根数≥230；all = 不限。档位互斥：够 3y 的标的归 3y，不会再落进 1y
—— 所以 1y 不是「至少一年」。要尽可能大的样本请用 --tier all + --listed-before`。

### 51.4 验证

- 本地 376 tests OK；容器全量 `Ran 4014 tests / OK (skipped=24)`；部署 `04eb018`、`ready=200`。
- 真机 20 只 × y1a × `--no-prefetch-write` 连跑两次：快照同、`orders` 逐字节同
  → 只读 + 窗口快照两条合起来，对比实验终于可复现。

### 51.5 顺带查到的数据缺口（下一轮）

297 只池里 **204 只**的 K 线只有 134 根、首日全是 `2026-04-20`、`src=em` ——
批量回补时 **em 历史只回 6.5 个月**，不是截断 bug。要打通「全 A 池 3 年」得换 tx/sina
源补这 204 只早史；它们对 y1a 无影响，但对更长窗口的回测是硬约束。

## 52. 生产 `daily_bars` 被误删与恢复（2026-11-05 16:35，事故记录）

**这是我造成的事故，必须留在文档最前面供后人对照。**

### 52.1 发生了什么

测试「窗口快照」时写了一个只读演练脚本，开头想切到临时库：

```python
import os
os.environ.setdefault("MONGODB_DATABASE", "quant_trader_probe")
from backend.db import get_db
db = get_db()
db["daily_bars"].drop()      # 以为在 probe 上清表，实际清的是生产
```

容器环境的 `MONGODB_DATABASE` 本来就是 `quant_trader`，`setdefault` **什么都不做**；
`get_db()` 因此连回生产库，`drop()` 把 `daily_bars` 全表删空（原约 30 万条），
测试残留了 2 条假数据（`ZZZ999`、`600519@2024-03-15`）。

### 52.2 恢复过程（16:36–17:0x）

1. 先删掉 2 条假数据（`{"src": "probe"}`）。
2. 用 **2026-09-16 的 dbpath 快照**（`/home/wzc/backups/mongo_quant_data-20260916-194454.tar.gz`，
   148MB）在临时 mongod 里读出 `daily_bars`（50,738 条）→ `mongorestore --drop` 灌回生产。
3. 从**幸存集合**重建代码清单：`daily_metrics.distinct("code")` + `stock_meta` → **775 只**
   （其中 285 只已有 9-16 的快照、496 只完全没有）。
4. `backend/scripts/backfill_stock_bars.backfill(775 只, 2022-09-01 → 今天, workers=4)` 后台回补；
   进度看 `/app/data/recover.log`、条数看 `daily_bars.count_documents({})`。
5. 其余集合未受影响（`daily_metrics` 22,636 / `stock_meta` 5,771 / `news_items` 36,859 /
   `screening_results` 76 / `token_usage` 174 等均完好）——事故只碰了一张表。

### 52.3 根因与守卫（`backend/scripts/_safety.py`，提交随本轮）

- 根因不是「忘了检查」，而是**临时库从来没被真正校验过**：脚本以为自己连的是 probe。
- 新增 `require_scratch_db(db_or_name, allow_prod=False)`：库名属于生产集合
  （默认 `{"quant_trader"}`，可用 `QT_PRODUCTION_DB_NAMES` 覆盖）且未显式放行时
  **直接抛错**，不做任何 IO。
- 新增 `scratch_db_name()` / `open_scratch_db()`：想用临时库就必须让
  `MONGODB_DATABASE` 真的以 `qt_scratch` 开头，否则连库前就失败；
  文档里写明「不要用 `setdefault`」。
- `backend/tests/test_scripts_safety.py` 16 条用例钉住：生产名抛错、`allow_prod=True` 放行、
  临时名通过、坏类型抛 `TypeError`、环境变量覆盖语义、空值回退默认。

### 52.4 教训

1. **写库脚本的第一行不是 import，是确认 `db.name`。** 事故脚本只要多打一行
   `print(db.name)` 就会被发现；守卫把这一步变成强制的。
2. `setdefault` 对「容器里已设置的环境变量」是空操作 —— 想切库只能改进程环境
   （`docker exec -e MONGODB_DATABASE=...`）或直接传参。
3. 备份救了一命：9-16 的 dbpath 快照让 285 只免于重拉；但**没有验证过恢复流程**的备份
   等于没有备份 —— 这次是第一次真正用它。
4. 破坏性操作永远显式：`drop()`/`delete_many({})`/`--purge` 之前先 `require_scratch_db`。


## §56 单源重建后的干净基线（2026-11-05 17:40）

事故恢复时走的是通用回补路径（`backfill_stock_bars` → 多源），把 em / sina_etf / tx
拼进同一只代码的价格序列。`source_mix_audit` 审计：**775 只里 252 只混源、池内 146/277 混源**，
最大切换跳变 10.00%。这解释了「同一配置、同一时间戳」却出现 +9.04% 与 +16.51% 两个读数的现象：
混源拼接在切换点造出价格跳变，止损/止盈因此被错触发。

**修复流程（已执行完，可复用）**

```bash
python -m backend.scripts.source_mix_audit --codes-file all.txt \
  --json logs/mix.json --repair-out logs/rebuild_mixed.txt
python -m backend.scripts.rebuild_bars_single_source --from-file logs/rebuild_mixed.txt \
  --start 2022-03-01 --instrument-type etf --purge --allow-prod --workers 3
```

- 池内 146 只：重建 146 / 146 成功。
- 池外 106 只 + 中断后补 89 只：重建 85 / 失败 4（都是 2026-07/08 才上市、<120 根的 ETF，
  本来就不可回测）。
- 审计终态：**775 只混源 0 / 池内 277 只混源 0**。

**四窗口规范读数（`codes3y.txt` 277 只、top_n=3、max_stocks=5、10 万、只读、快照 `2026-11-05 17:16:15`）**

| 窗口 | 收益 | 基准 | 超额 | 回撤 | Sharpe | 笔数 | skip |
|---|---|---|---|---|---|---|---|
| 2023-11-01→2024-10-31 | **+16.51%** | +8.96% | +7.55pp | 22.91% | 0.884 | 34 | 19 |
| 2024-11-01→2025-10-31 | +3.85% | +19.30% | −15.45pp | 8.91% | 0.356 | 9 | 0 |
| 2025-11-01→2026-10-31 | **−0.85%** | −14.35% | **+13.50pp** | 11.56% | −0.007 | 20 | 0 |
| 2026-01-05→2026-10-31 | −24.85% | −15.52% | −9.33pp | 26.24% | −1.961 | 19 | 0 |

y3 连跑两次逐位一致（−0.85% / 20 笔），确定性成立。

**必须作废的读数**：`+9.04 / +3.09 / −12.50 / −26.34`（混源快照 16:59）、
`+8.24 / −7.41 / −29.34`（事故前）、以及基于它们的 `max_etf_picks` 配额结论、
「个股 vs 混合」拆池结论、随机排序分布 —— 全部在混源数据上跑出来，方向不可信，需在干净数据上重做。
注意 `+16.51 / +3.85 / −0.85` 恰是 9–10 月那批单源读数，说明这次重建把数据拉回了原本口径。

**本轮同时上线的护栏**
1. `rebuild_bars_single_source --purge` 现在必须传 `--allow-prod` 才能对生产库执行（`_safety.require_scratch_db`）。
2. 回测快照新增 `sources`（去重、最多 6）与 `mixed`（>1 个来源即 True）——混源数据在每次回测里都能看见。
3. `source_mix_audit` 支持 `--pool-file` / `--repair-out` / `mix_count`，可直接产出重建清单。

**运维教训**：部署会重建容器，**杀掉容器内所有后台任务**。这次部署把 106 只的重建腰斩，
7 只被 purge 后没来得及回补（空数据）——审计脚本才发现。以后「长时间数据作业」期间不部署，
或把作业放到独立容器/宿主进程。

## 57. y2 归因：97.5% 的交易日「没有空位」；ETF 配额在干净数据上仍不是 alpha（2026-11-05）

**一、`candidate_days` 的第一天就抓到一个标签错**

`reason` 上线后第一次跑 y2（2024-11-01→2025-10-31，277 只池、top_n=3、m5、只读）：

```
REASONS {'ok': 6, 'no_signal': 237, 'below_threshold': 0, 'no_slot': 0}
```

但 `candidate_days` 里这些天的真实状态是 `held=5 / slots_free=0` —— 满仓时选股整段被跳过，
`passed=0 / top_score=None`，旧判定树于是把它们记成「没信号」。**这是标签错，不是数据错**。

修法（`a61724f`）：`_candidate_reason(passed, buyable, top_score, slots_free=None)` 把
`slots_free <= 0 → "no_slot"` 放到判定树第一位（缺省参数时退回旧口径，旧调用不受影响），
引擎调用点传当天 `slots_free`。同一命令重跑：

```
REASONS {'ok': 6, 'no_signal': 0, 'below_threshold': 0, 'no_slot': 237}
```

**二、y2 的结论**

- 243 个交易日，**237 天满仓（97.5%）**，只有 9 笔成交；
- 首日 `passed=24 / buyable=3`（top_n=3 卡掉 21 只），第 3 天起 `held=5`，之后到期末没有任何空位；
- 所以 y2 的 **−15.45pp** 超额不来自「选不出票」，而来自「年初买的 5 只要么拿到年底、要么止损后
  再没有换仓窗口」。这和 §28「时间换仓失败」互为印证，但现在是逐日证据，不是抽样推断。

**由此新增一个策略健康指标**：`满仓日占比`（`no_slot / 总交易日`）。它比「笔数少」直观，
也解释了为什么「调 top_n / 加仓位」在 y2 无效 —— 不是名额不够，是名额一直占着。

**三、ETF 配额（`max_etf_picks`）在干净数据上的复核**

500 万 token 教训之后，这次全部跑在单源数据上（快照 `2026-11-05 17:16:15`），
y1a / y2 / y3 / ytd 四个窗口，两种排序：

随机排序（5 个种子 7–11，均值 / 中位 / 最差）：

| 窗口 | cap=0 | cap=1 |
|---|---|---|
| 2023-11→2024-10 | +5.85 / +3.27 / −7.46 | **+19.15 / +18.41 / −2.08** |
| 2024-11→2025-10 | +12.32 / +13.38 / +7.99 | **+23.42 / +26.60 / +9.83** |
| 2025-11→2026-10 | −4.55 / −6.86 / −19.02 | −5.20 / **−3.79 / −15.70** |
| 2026-01→10 | −4.91 / −5.13 / −10.60 | **+5.36 / +2.11 / −0.69** |

评分排序（生产口径，单次）：

| 窗口 | cap=0 | cap=1 | Δ |
|---|---|---|---|
| 2023-11→2024-10 | **+16.51** | +13.35 | −3.16 |
| 2024-11→2025-10 | +3.85 | **+9.93** | +6.08 |
| 2025-11→2026-10 | **−0.85** | −5.33 | −4.48 |
| 2026-01→10 | −24.85 | **−0.84** | +24.01 |

读法：

1. **随机排序下 cap=1 明显更稳**：4/4 窗口的中位数与最差情形都更好（y3 均值持平、中位更好）。
   这说明「限制同时持有的 ETF 只数」主要是**降方差**，不是提高期望。
2. **评分排序下没有一致收益**：2 个窗口变好、2 个变差，ytd +24pp 与 y3 −4.5pp 互相抵消。
   生产用的是评分排序 —— **所以不能把 cap=1 接成默认口径**。
3. 顺带再次验证「评分排序没有稳定 alpha」：ytd 窗口评分 −24.85% vs 随机中位 −5.13%，
   差距 20pp，且这个方向在 §43 已经出现过一次。

**决定**：`max_etf_picks` 保持默认 0（不限）；它是**风险旋钮**（想降波动时用），不是收益开关。
`HANDOFF` 的策略口径里加一条：**任何「限制某类资产占比」的结论，必须在评分排序下四窗口同向才算数**，
随机排序只能用来判断方差。

**四、本轮其它交付**

- `rank_lab` 每格带 `metrics.snapshot`，顶层 `snapshots` / `mixed_snapshot`，表头下打一行
  `快照：<ts>（<rows> 行 / <codes> 只）` —— 多格实验现在能自证「是不是同一版数据」；
- `backtest_holdstats --filter-type/--pool-file`：过滤在 FIFO 配对**之前**做，同一只票的买卖要么全留
  要么全剔（`filtered_out` 单独计数，不污染 `skipped_sells`），归因可以按池重算；
- 容器全量 **4124 tests / OK (skipped=24)**（`7ab46e9`），随后 `a61724f` 只改判定树与断言。

**教训**：新标签上线第一天要用真机数据看分布。单测里「`passed=0 → no_signal`」是绿的，
但真实数据 237/243 天都落在这个分支 —— 标签错了，报表会一直错下去而没人发现。

## §57 · 替换最弱持仓：开关做出来了，但四窗口验证否决（2026-11-05 20:05）

**动机**：y2（2024-11→2025-10）的 243 个交易日里 237 天满仓、全年只有 9 笔成交；
`candidate_days.reason` 的归因显示 97.5% 的交易日是 `no_slot`，不是没有信号。
于是假设「满分仓位把更好的标的挡在门外」，做了 `rotation.replace_weakest_gap`：
满仓、队列里没有待卖单的日子，每 `replace_check_days`（默认 5）个交易日评一次全池，
最高分候选（须过 0.60 买入线）比**最弱持仓的当日重评分**高 ≥ gap 时，收盘排队、
次日开盘卖出最弱那只（只卖不买，空出的名额由当晚正常选股补；卖出资金 T+1 可用，
不在同一开盘价上先卖后买）。默认 0 = 关闭，关闭时不产出 `metrics.replace_weakest`，
orders/nav_curve/metrics 与改动前逐字节一致。

**实验**（277 只池、top_n=3、max_stocks=5、10 万、只读 `prefetch_write=False`、
同一快照 `2026-11-05 17:16:15`；gap=0 与 gap=0.1 交替跑）

| 窗口 | 基线收益 / 笔数 | gap=0.1 / 笔数 | 差值 | 替换卖出 |
|---|---|---|---|---|
| 2023-11→2024-10 | +16.51% / 34 | +16.08% / 72 | **−0.43pp** | 40 |
| 2024-11→2025-10 | +3.85% / 9 | −1.32% / 60 | **−5.17pp** | 47 |
| 2025-11→2026-10 | −0.85% / 20 | +0.50% / 71 | +1.35pp | 43 |
| 2026-01→10 | −24.85% / 19 | −11.05% / 61 | +13.80pp | 36 |

**结论：不采纳**。预登记标准是「评分排序下 ≥3 个窗口不劣于基线且 y2 改善」，
实际 y1a、y2 都变差，只有 y3/ytd 变好 —— 与 §43（排序无稳定信息）、§19（参数网格）、
§21（权重实验）、§28（时间换仓）的结论一致：**单窗口最优是路径噪声，不是边际**。
换手放大 3–4 倍（34→72、9→60、19→61 笔），而收益没有同步上去，说明「当日重评分差」
主要来自评分噪声，不是真实的强弱差异；换仓还反复重置止损线、重付佣金/印花税。

**因此「满仓不换手」不是 y2 只成交 9 笔的根因**：它只是现象。真正的约束是
「每天过 0.60 线的候选太少」+ 评分本身信息量弱。
下一步该换信息源（换手/流动性/相关性分散/基本面），而不是继续在「怎么排、怎么换」上加旋钮。

**本轮其它交付**（容器 `Ran 4154 tests / OK (skipped=24)`，代码 `96905eb`）：
- `backtest_holdstats --json` 接受裸列表（`backtest_pool --orders-out` 的直接产物）、
  顶层 orders、`result.orders`、`data.orders`；脏元素 exit 2（87 tests）；
- `screener` 的 `summary["slots"]={held,max_stocks,new_slots}`：所有返回路径都有值
  （零候选/降级/多轮），选股完成日志追加 `slots=3/5(new=2)`；
- 日报新增「深度分析预算」行（有限额/未设限/零用量/≥90% 告警/不可读降级），
  `data_quality.deep_budget` 同步，不翻 partial；
- 回归修复：`_screening_doc_from_records` 对 `ctx` 用 `getattr(..., False)` ——
  零候选路径现在把 `ctx` 传进 `_empty_doc`，而测试桩是 `SimpleNamespace`（没有 `.ok`）。

**教训**：开关默认关闭 + 「关闭时逐字节不变」的约束，让一次失败的实验只花了 8 次回测
（约 11 分钟）就得出可引用的结论；反过来，如果先改成默认开启再验证，就会把 3–4 倍
换手的噪声写进生产口径。

## §58 · 回测补上大盘闸门：读数与生产对齐了，但四窗口验证否决「默认开启」（2026-11-06 09:45）

**动机**：第 24 轮 analyze 发现回测引擎里 `grep regime` 零命中 —— 生产买入链路有两道大盘闸门（`risk._check_market_regime` 防御档禁买、`risk.market_position_scale` 中性/未知 ×0.5），`BacktestEngine` 一处都没有，每天照 0.60 线满仓买。所以四窗口读数（尤其 ytd −24.85%、19 笔里 13 笔止损）根本不是生产会做的决策。

**做法**（开关制，默认关闭，关闭时 `orders`/`nav_curve`/`metrics` 逐字节不变）：
- `market_regime.regime_as_of(as_of_date, *, breadth=None)`：只读库存 `IDX000300`、按日期截断、不联网/不落库/不写全局缓存；三档判定抽成 `_judge()` 与线上 `get_regime()` 共用，避免两套阈值漂移；加了进程内历史缓存（`load_bars` 单次 0.6 秒）+ `reset_history_cache()`。
- `BacktestEngine`：`config["market_regime"]=True` 时，防御档拦个股/行业 ETF（宽基/策略 ETF 半仓放行）、中性/未知 ×0.5；仓位系数跟着**决策日 D** 的买单进队列，D+1 只执行（防前视）；`metrics["market_regime"]` 给档位天数/拦下数/打折数/错误数。
- `backend/scripts/backtest_regime_ab.py`：四窗口 × off/on 跑批（JSONL 逐行落盘），以后改闸门口径直接复跑。

**读数**（277 只池、top_n=3、max_stocks=5、10 万、同快照；off 档逐位复现 §57 基线）

| 窗口 | 关闸 收益 / 回撤 / Sharpe | 开闸 收益 / 回撤 / Sharpe | Δ收益 | 拦下/打折 |
|---|---|---|---|---|
| 2023-11→2024-10 | +16.51% / 22.91 / 0.884 | +4.64% / **4.02** / 0.946 | **−11.87pp** | 15 / 10 |
| 2024-11→2025-10 | +3.85% / 8.91 / 0.356 | +0.95% / **6.76** / 0.150 | −2.90pp | 13 / 5 |
| 2025-11→2026-10 | −0.85% / 11.56 / −0.007 | +0.19% / **7.41** / 0.067 | +1.04pp | 36 / 9 |
| 2026-01→10 | −24.85% / 26.24 / −1.961 | −13.95% / **15.85** / −1.785 | **+10.90pp** | 91 / 11 |

**判定：不通过。** 预登记要「≥3/4 窗口不劣」，实际 2/4（y3、ytd）；y1a/y2 明显变差。→ 默认保持 `False`，**生产口径一个字没改**，开关和读数留下。

**这轮真正的收获不是「装上了」，是三个可以立刻用的判断**：
1. **这道闸门在 4/4 窗口降回撤、3/4 窗口提 Sharpe**：它是「用牛市窗口的收益换回撤」（y1a 让 11.87pp 收益换 18.89pp 回撤下降）。它不是免费 alpha，也不该被当成噪音删掉。
2. **防御档的价值来自「不买」，不是「小仓位买」**：探索性变体（只打折、不拦截）在下跌窗口更差（ytd −18.11 vs −13.95，y2 0.82 vs 0.95），在 y1a 也只是从 4.64 回到 12.06、仍不如不设闸门。**「把硬闸门改成软打折」这条想法可以彻底划掉。**
3. **2026 年的亏损不该再怪闸门**：生产在 2026 年这段本来就是防御档（最近 8 个交易日 10-27→11-05 全防御），闸门在帮你（ytd −24.85→−13.95）。要提收益，方向是「防御档下还开着的那条口子（宽基/策略 ETF 半仓）收益质量」和「ytd 剩下的 16 次止损（买入→8% 止损→再买）」——不是又一个仓位系数。

**口径提醒**：`metrics["market_regime"]["regime_days"]` 只数**当天有 picks 的决策日**（y1a 开闸后 18 天），不是窗口全部交易日；按日历算的档位分布是 y1a 242 天 进54/中69/防119、y2 243 天 118/81/44、y3 241 天 66/68/107、ytd 198 天 59/44/95（`regime_as_of` 在真实库存上复算，与独立实现逐日一致、0 degraded）。

**测试**：容器 `Ran 4188 tests / OK (skipped=24)`（基线 4154，+34：`test_regime_as_of` 20 + `test_backtest_regime` 9 + `test_backtest_regime_ab` 5）。
**教训**：开关默认关闭 + 「关闭时逐字节不变」这套约束，让一次失败的实验只花 8 次回测（约 6 分钟，含 8 分钟历史缓存优化）就能得出可引用结论；反过来先改默认再验证，会把噪声写进生产口径。


## §59 · 回测成交口径：盘中止损/止盈（开关默认关闭；双 ruler 成为新标准）（2026-11-06 10:45）

**问题**：`_simulate_day` 第 3 步收盘判止损 → 排 `pending_sells` → 次日开盘价成交。生产是 `scheduler._check_intraday_stops`（`intraday_sync_am/pm`，每 5 分钟）盘中判定、即时按市价卖。两者不是一回事：四窗口止损平仓的成交盈亏中位数 y1a −9.0%、y3 −8.4%、ytd −9.4%（线是 8%），回测把「跳空摩擦」记成了「策略亏损」。

**做法**：`risk_overrides.intraday_stops`（默认 False）。`_intraday_exit`（backtest.py:766）用当日 open/high/low 判：开盘破线按 open（gap_fills）、盘中触及按线价、T+1 挡当日买入、停牌日靠 `qbot_strategies.has_bar_on`（三态：真 K 线/停牌/缓存不可用）让路 —— 没有它，取价函数会沿用上一交易日 high/low，在停牌股上判出 impossible 的成交。`metrics.intraday_stops` 只在开启时出现，键序 enabled/exit_fills/gap_fills/take_profit_fills。

**四窗口**：y1a 16.51→9.80、y2 3.85→6.31、y3 −0.85→−5.29、ytd −24.85→−19.24（回撤 22.91→21.69 / 8.91→7.14 / 11.56→15.24 / 26.24→22.03）。止损成交价中位数四个窗口全部回到 −8.00%。**按预登记判不通过**（③「收益不因口径修正变差 >1pp」失败两个窗口），默认保持 False。

**为什么不能简单当成「开关有害」**：旧模型的偏差是双向的 —— 止损端偏悲观（次日开盘更差），止盈端偏乐观（牛市里次日高开多卖几个点）。y1a 的 38 笔卖出里 12 笔盘中止盈按 +20% 线成交，旧模型多算的正是这部分。on 档更接近生产，只是把乐观项扣掉了。

**新标准（第 26 轮起）**：任何候选都要**双 ruler** 跑（legacy 默认 + `--risk-override intraday_stops=true`），两边都不劣才升级默认。单 ruler 下的改善可能只是口径差；只保留 legacy 是为了让第 1–24 轮的历史结论继续可比。

**工具**：`backend/scripts/backtest_regime_ab.py --risk-override KEY=VALUE`（可重复，值按 true/false/int/float/str 解析），任意风控开关都能进同一 harness。`data/dump_orders.py <tag> '<json>'` 落四窗口 orders（json 为 cfg 顶层 patch）。

**测试**：`test_backtest_intraday_stops`（16，含停牌让路、T+1、同日双破止损优先、取价缺失回退）+ A/B 参数解析（3）；容器内全量待跑。commit `d4a485f`。

## §60 · 两个降暴露旋钮单独都否掉，叠加后第一次出现「熊市大改善、牛市不掉」（2026-11-06 11:40）

### 第 25 轮：盘中止损成交模型（口径修正，默认关闭）
`risk_overrides.intraday_stops`（默认 False）。`_intraday_exit`（`backend/engine/backtest.py:766`）
按当日 open/high/low 判：开盘破线按 open 成交（`gap_fills`）、盘中触及按线价、止盈用 high 按
`tp_price`、T+1 挡住当日买入、停牌日由新函数 `qbot_strategies.has_bar_on`（三态：真 K 线 /
停牌 / 缓存不可用）让路 —— 没有它，取价函数会沿用上一交易日的 high/low，在停牌股上判出
impossible 的成交。四窗口：y1a 16.51→9.80、y2 3.85→6.31、y3 −0.85→−5.29、ytd −24.85→−19.24，
止损成交价中位数全部回到 −8.00%。按预登记判**不通过**（③ 要求收益不因口径修正变差 >1pp，
y1a −6.71pp、y3 −4.44pp 失败），默认保持 False。原因：旧模型的偏差是**双向**的 —— 止损端偏
悲观，止盈端偏乐观（y1a 38 笔卖出里 12 笔按 +20% 线成交于次日开盘）。commit `d4a485f`。

### 第 26 轮：行业 ETF 集中度上限（默认关闭）
`risk_overrides.max_sector_etf`（非负整数，0 = 一只都不许；默认 None 走原切片路径且**不调用
分类器**）。超限候选跳过并继续看下一名，已持有的行业 ETF 先占配额，与 `max_etf_picks` 是
「且」关系；`metrics.max_sector_etf / max_sector_etf_requested / sector_etf_skips` 只在设了
上限时出现。commit `21a8877`，`test_backtest_sector_cap` 7 用例。

四窗口（legacy 基线 16.51/3.85/−0.85/−24.85；intraday 基线 9.80/6.31/−5.29/−19.24）：
cap=0 在 legacy 上 ytd +17.88pp、y2 +2.93pp，但 y1a −2.40、y3 −0.05；cap=1 更差（y1a −7.94、
y3 −6.19）。intraday 下 cap=0 的 y1a 是 **−17.08pp**。双 ruler 都要求「不劣」，两个上限值在任一
ruler 下都至少输一个牛窗口 → **默认保持 None**。

### 机制：行业 ETF 是牛市里 beta 最高的载体，限额就是减 beta
y1a 的 etf_sector 实现盈亏 +8516 元（占该窗口 +16.5k 利润一半），ytd 同类资产 −21409.8 元 ——
「ytd 少亏 17.88pp」和「y1a 少赚 2.40~17.08pp」是同一枚硬币。第 24 轮的大盘闸门（y1a −11.87 /
ytd +10.90）是同一机制的另一种写法。**任何降暴露的旋钮都在熊市省钱、牛市亏钱**，这也解释了
第 23 轮「评分信息弱」为什么修不好：组合赚的主要不是排序 alpha。第 25 轮的多因子相关性分析
（14 个入场特征没有一个四窗口同号）是同一结论的另一个证据。

### 叠加组合：目前最好的候选，但必须先在扰动上验证
`market_regime=true` + `max_sector_etf=0`：

| ruler | y1a | y2 | y3 | ytd |
|---|---|---|---|---|
| legacy | +45.39 / dd 3.87 | +3.83 / 8.08 | −0.68 / 11.23 | +1.02 / 11.20 |
| intraday | +11.52 / dd 6.39 | +3.55 / 6.58 | +3.47 / 14.39 | +3.84 / 12.26 |

intraday 下 4/4 窗口回撤都低于两个单旋钮，y1a +1.72、y3 +8.76、ytd +23.08，只有 y2 −2.76。
**legacy 的 +45%/+40% 是幻觉**：逐笔核对 `/app/data/orders_y1a_gate_cap0.json`，2024-10-08
5 只持仓全部跳空高开触发止盈，旧模型按开盘价成交（+23.0/+22.1/+40.8/+39.7/+24.4%）。所以
**主 ruler 固定 intraday**，legacy 只用于与第 1–24 轮对齐。

这是「两个失败旋钮叠出好结果」，过拟合嫌疑很重，因此第 27 轮预登记了三个扰动检验（每个扰动
重跑自己的 baseline，ruler 固定 intraday）：宽池 `pool_wide.txt`（630 只，含 277 只）、
`top_n=2`、`top_n=5`。判据：① 每个扰动四窗口均值至少改善 3pp；② 4/4 窗口回撤不劣；
③ 最差窗口不劣于 −3pp。三条全中才改进默认值。

### 踩坑与工具
- **静默空转**：`--risk-override market_regime=true` 什么都不做（引擎只读顶层
  `config["market_regime"]`），16 格跑完才发现读数是 cap-only 的重跑。现在
  `backend/scripts/backtest_regime_ab.py` 的 `_CONFIG_LEVEL_KEYS` 直接拒绝顶层键并指路
  （`market_regime` → `--modes on`），补 2 个用例。**开关类实验必须有一条「开关真的改变了
  读数」的断言。**
- `/app/data/` 里的实验脚本：`check_y1a.py`（逐笔核对某配置的 y1a）、`build_pool_wide.py`
  （生成 630 只宽池）、`r27_run.sh`（三个扰动跑批）、`dump_orders.py`（任意 cfg 落 orders）。
  这些都在 bind mount 的 `data/` 下，不进仓库。
- 测试：`test_backtest_intraday_stops`（16）、`test_backtest_sector_cap`（7）、
  `test_backtest_regime_ab`（10）。

## §61 · 第 28 轮：池子是真杠杆、排序没有信息、策略跑输自己的篮子（2026-11-06 13:10）

**61.1 三个旋钮的实验顺序错了，先量了噪声**
gate（第 24 轮）、cap（第 26 轮）、组合（第 27 轮）都是「点估计过/不过预登记」，而 5 只持仓
的单窗口收益标准差是 **10–14pp**（776 池、只换随机种子的 3 样本：y2 σ13.7、y3 σ13.4、ytd σ5.9）。
所以第 23 轮的 ±3pp、第 27 轮的 ±3pp 判据全在噪声内。之后所有判据改成「多种子均值 + 回撤」。

**61.2 池子效应（ruler 固定 intraday、100k）**

| 池 | y1a | y2 | y3 | ytd | 均值 |
|---|---|---|---|---|---|
| codes3y 277（混） | 9.80 | 6.31 | −5.29 | −19.24 | −2.11 |
| pool_wide 630（混） | 14.95 | 20.76 | 9.05 | −0.57 | 11.05 |
| 398 纯股 | 7.68 | 15.13 | 12.34 | 4.10 | 9.81 |
| 232 纯 ETF | 6.16 | −3.10 | −0.44 | −22.51 | −4.97 |

- 改善来自「加股票」，不是「减 ETF」；纯 ETF 池比 277 混池还差。
- 但 398 股池有**存活偏差**（84→398 只都是「活到今天且有三年数据」的票），这是第 26 轮
  就写过的、不能当作 alpha 的理由。所以池子结论只在「277 池太小、漏了太多可买标的」这一层成立。

**61.3 排序没有信息（null model）**
776 池、只换排序：score ±、reverse、random seed 11/12/13 —— 277 池上 score(−2.11)/reverse(−2.13)
都落在 random 区间 [−5.43,−0.51] 内；398 股池 score(9.81) 落在 [6.06,9.92] 内。
→ 技术分只有**过滤**作用（0.6 线），没有排序作用。「再调排序权重」这条路到此为止。

**61.4 策略 vs 自己的篮子（等权买入持有）**

| 池 | 策略均值 | 篮子均值 | 差 |
|---|---|---|---|
| 277 | −2.11 | 4.16 | −6.27 |
| 630 | 11.05 | 9.00 | +2.05 |
| 398 股 | 9.81 | 11.59 | −1.78 |
| 232 ETF | −4.97 | 4.56 | −9.53 |

仓位利用率 99.5–99.6%（`data/exposure.py`），空仓只有 1 天/窗口 —— **没有现金拖累**，
差的就是选出来的票。牛市窗口大幅跑输（y2：277 池 6.31 vs 31.21），熊市窗口略好。

**61.5 止损/止盈后验（扣沪深 300 同段）**
- 止损后 20 日超额：ytd **−6.19**、40 日 −8.95 → 止损砍对了，别动 8%。
- 止盈后 y3 仍多涨 +4.62~+9.69 → 「+20% 止盈在牛市卖飞」成立，但改它会牵动全部历史读数。

**61.6 新工具**
- `backend/scripts/backtest_seed_band.py`（多种子噪声带，输出 mean/sd/min/max；带 `--modes`、
  `--risk-override`）——**注意 `--out` 每次启动会重建文件**，批量跑必须每批一个 out。
- `backtest_regime_ab.py` 每行新增 `pool_bh` 列（同窗口同池等权买入持有），`bh` 列在汇总表里。

**61.7 池子不是常量（`data/cov.py` → `pool_core.txt`）**
y1a 只有 645 只 ≥35 根 K 线、121 只完全没有；y2 730；y3/ytd 764。四窗口都够的是 **645 只**。
跨窗口比较必须用恒定池，否则「y3 变好」可能只是新股进场。

## §62 · 第 29–30 轮：先证明测量本身可信，再谈旋钮（2026-11-06 20:50）

**62.1 一个「坏格」逼出了测量链路上的真 bug**

第 29 轮跑种子带时出现两个不可能的读数：cap0/ytd/seed11 = −61.60%（7 笔、回撤 64），
gate/y2/seed12 = −39.25%（6 笔）。同配置单独复跑各 4 次都是 +9.17 / +14.77，逐位相同。

根因不在回测：生产盘后 `bar_warmup`（`job_defs.py:783` → `bar_store.warmup(years=3)`，
15:25，`refresh_stored=True`）会把三年历史整段重拉重写，实测当天改写 19,273 行，
其中**历史日期 18,920 行**（13 点 8,448 / 15 点 3,782 / 17 点 6,652）。跑批跨过那个窗口，
同一只票的买入价与后续估值就不在同一复权标尺上。`prefetch_write=False` 只保证实验
不写库，**挡不住生产写库**。

三道防线（都已进 main）：
- `make_bars_snapshot.py` + `QUANT_BARS_COLLECTION`：`daily_bars_frozen`（700,356 条）钉死一份库；
- `prefetch_bars()` 返回统计 → `metrics.prefetch`，记录里多一列 `bars_missing`（缺口可见）；
- 记录里的 `snapshot.max_updated_at` 全程不变 = 数据没被动过。

冻结快照上重跑 cap0 带：**8/9 格与活库逐位相同**，只有那个 −61.60 的格子回到 +9.17
（正是 4/4 复跑值）。一个格子把 ytd 均值从 +1.22 拖成 −22.37，偏 **23.6pp**。

另修了写放大本身（`54a1d08`）：`save_bars()` 现在逐行比对，数值/`src`/`partial`
都没变的行不发 op、也不刷新 `updated_at`（partial 翻转、src 变化仍然写）。

**62.2 ruler 定稿：5600 本金 + 冻结快照**

生产账户总资产 5,582.36 元、单标上限 20% ≈ 1,116 元 → 只能买 ≤11.16 元的票。
100k 口径下回测会买 149 元的股票，而引擎对买不起的票**不报错**，直接把仓位算成 0，
等于悄悄换掉了选股结果。同一窗口：5600 本金 +3.30~+3.30，100k +14.95。

**62.3 纠正自己：排序是有信息的**

`backtest_seed_band` 的排序固定是 random（它是噪声带，不是策略），我一度把它的读数
当成 base。真实对照（pool_777、5600、冻结快照、intraday ruler）：

| 排序 | y2 | y3 | ytd |
|---|---|---|---|
| score（单跑，确定性） | +22.18 | +15.03 | −15.52 |
| random 三 seed 均值 | +24.45 | −7.12 | −10.88 |

y3 上 score 比随机高 **22.2pp ≈ 4.3σ**。第 28 轮「技术分只有过滤作用、没有排序作用」
的结论**作废** —— 它建立在 277 池、2 个随机样本上。

**62.4 rel20（20 日动量排序）：y3 灾难，否**

实现见 `dee1c78`（`trailing_return` 只用 ≤ 当日的 K 线，防前视）。同口径读数：
y2 +27.54、y3 **−20.94（63 笔）**、ytd −20.20，三窗口均值 −4.53 vs score +7.23。
下跌年份不停追最近涨得多的，被 8% 止损反复打穿。记「动量排序无效」，
同族变体（rel5/rel60/反向）不再试。

**62.5 行业 ETF 配额：跨排序器稳健，但 cap2 不 binding**

| 配置 | y2 | y3 | ytd | 均值 | 最差窗口 |
|---|---|---|---|---|---|
| 无配额 | +22.18 / dd 6.72 | +15.03 / dd 10.52 | −15.52 / dd 17.07 | +7.23 | −15.52 |
| `max_sector_etf=1` | +23.22 / dd 5.76 | +11.36 / dd 7.53 | **−0.56 / dd 10.19** | **+11.34** | **−0.56** |
| `max_sector_etf=0` | +12.83 / dd 7.19 | +16.41 / dd 9.11 | **+6.42 / dd 11.74** | **+11.89** | **+6.42** |
| `max_sector_etf=2` | 与无配额**逐位相同** | 同 | 同 | | |

cap2 从未触发 → 这套策略在 5 个仓位下很少同时拿 3 只行业 ETF，**上限 2 等于没设**。

**62.6 生产侧回放：换掉的是「哪一只」比换不换更关键**

- `max_per_theme 2→1`（`data/replay_theme1.py`）：75/77 波有同题材重复，52/77 波前 5 只会变，
  76 个被替换的名额里 **49 个仍是 etf_sector**、只有 30/69（43%）替补过 0.6 线。
  → 收紧题材去重既降不了 ETF 占比，又会把名额让给空气。**否掉**。
- 把「最多 N 只行业 ETF」提前到选股阶段（`data/replay_cap.py`）：cap=1 时 77 波只能填
  216/385 个名额、59 波名额不足 5 只、能买的从 261 掉到 123。
  → **卡 ETF 的结果是仓位填不满**，组合不会变健康。

结论：78% 是行业 ETF 不是配额问题，是**候选供给**问题（股票技术分 p50 0.541 vs
etf_sector 0.606，过线率 21% vs 55%）。下一轮的方向是「让股票能进候选池」，
且任何选股改动都必须先过「名额还能不能填满」这一关。

**62.7 工具清单（本轮新增）**
- `backtest_seed_band.py`：多种子噪声带（`--seeds 11,12,13`，输出 mean/sd/min/max/dd）；
  带 `--modes off|on`、`--risk-override K=V`。**`--out` 每次启动会重建文件**，每批一个 out。
- `backtest_regime_ab.py`：`--selection-rank score|reverse|random|rel20`、`--selection-seed`、
  每行 `pool_bh`（同池等权买入持有）与 `bars_missing`。
- `make_bars_snapshot.py`：冻结日线库；跑批一律 `-e QUANT_BARS_COLLECTION=daily_bars_frozen`。
- `data/replay_theme1.py`、`data/replay_cap.py`：生产候选回放（只读），回答「改完还填不填得满」。

## §63 · 第 31–35 轮：把尺子从「四窗口」换成「15 段」，然后所有旋钮都变成平局（2026-11-09 12:40）

**63.1 为什么换尺子**

四个窗口（y1a/y2/y3/ytd）本质只有 4 个观测，而 5 个仓位单窗口收益的标准差实测 10–14pp
（同一配置只换随机排序种子：y2 24.79/24.79/23.77、y3 −6.55/−13.65/−1.15）。也就是说
**过去所有 ±3~5pp 的「改善/恶化」判据都落在噪声里**。改用 walk-forward：2023-01→2026-11，
6 个月长、3 个月步长，14–15 段，配对差分按段算。工具 `backend/scripts/backtest_walk_forward.py`
（`--compare`、`--compare-field ret|dd|sharpe|trades`、`--orders`）。

基准口径（此后所有实验的固定尺子）：pool_777、cash **5600**、`daily_bars_frozen`、
`intraday_stops=true`、score 排序、top_n=3、max_stocks=5。

| 配置 | 收益均值 | sd | 胜率 | dd 均值 | sharpe |
|---|---|---|---|---|---|
| base | +4.94 | 12.48 | 60.0% | 9.29 | 0.780 |

**63.2 本金 5600 不是「小一点」，是「换了一套策略」**

单标上限 = 总资产 × 20% ≈ 1,116 元，一手 100 股 → 只有 ≤11.16 元的票能买。引擎对买不起的
票**不报错**，`int(qty)` 直接算成 0 然后静默 return。同一窗口 100k 本金买进 149 元的股票，
5600 本金买不到 —— 读数是两个策略。现在两个静默 return 都计数了（`lot_size_skips` /
`cash_skips`，`526fa2d`），walk-forward 每段记录里多一列 `lot_skips`。

**63.3 五个候选，四个否、一个「降回撤但不涨收益」**

| 实验 | 配对均值 | 胜率 | 最差段 | 判定 |
|---|---|---|---|---|
| `take_profit_pct=0.30` | +2.12（t≈1.10） | 10/15 | −11.97 | 不通过（有效样本 ~6–7） |
| 纯股票池 398 | +1.42 | 8/15 | −23.99 | 不通过 |
| 移动止损 10%/8% | **−0.15** | 8/14 | **−11.77** | 否 |
| `stop_loss_pct=0.12` | **−0.12**（均值 +4.82 vs +4.94） | — | +5.82（最差段变好） | 平局，否 |
| `max_sector_etf=1` | −3.09（5 段即被杀） | — | −16.75 | 否 |
| 大盘闸门 `--modes on` | −2.71（3 段） | — | −11.99 | 收益降、dd 大降（2.60 vs 8.37） |

**63.4 两个「看着能救、实测是平局」的机制**

- 移动止损：把固定止盈换成「回撤 8% 才走」，在震荡上行段能让利润跑完（+9.44 / +7.99 / +7.00），
  但见顶回落段把 +20% 浮盈原路吐回（−11.77）。一次大输抹平三次大赢。
- 放宽止损到 12%：交易笔数确实减少、最差段确实少亏 5.82pp，但省下的亏损在别的段以少赚还回去。
  单段探针显示 0.12 与 0.20 在 2026-01→07 几乎同分（−10.43 / −10.14）→ **该段亏损来自持仓方向，
  不是止损线位置**。8% 不是错参数，只是把对称随机游走切在另一处。

**63.5 策略 vs 自己的篮子：均值 −1.54pp，最差 −31.43pp**

等权买入持有同池（15 段）：7/15 段跑赢，最差 2026-01→07 **−31.43pp**（策略 −16.25 vs 篮子 +15.18）。
最大亏损不是「选错票」，而是**在上涨的篮子里被止损反复抬出去**；5 个仓位里常同时拿 3 只同题材 ETF，
一次行业回撤同时打穿三个仓。这与第 28 轮「策略本质是仓位/资产类别择时，不是选股 alpha」一致。

**63.6 结论与下一步**

风控旋钮（止损宽度、止盈、移动止损、行业配额、换排序）在两个尺子上都试过：
**没有一个是稳健增益**，唯一稳健的效应是「降暴露 → 降回撤、同时降收益」（大盘闸门）。
第 36 轮改为归因分解：用 `--orders` 导出 15 段成交流水，把每笔交易拆成
「选股贡献（拿到段末）」与「离场贡献（实际 − 拿到段末）」，先确定亏损记在谁头上，再决定动哪。

**63.7 运维备忘**

- 跑批一律 `docker exec -d`（ssh 会话结束会带走子进程）；容器内没有 pkill/pgrep，
  用 `/tmp/kill_walk.py <label>`（按 `--label` 精确匹配，先列后杀）。
- 并发上限：同时跑 2 条带尚可，3 条以上 Mongo CPU 会被拖到 76%、单格从 5 分钟变 26 分钟。
- 闸门开启后仓位常空 → 每天扫全池 776 只，单段耗时是 base 的 3 倍（878s vs 307s），不是 bug。

## 64. 第 36 轮：离场机制全程归因，四个变体全数否决；回测与生产的仓位口径不一致

**64.1 归因分解（第 36 轮 analyze）**

`backtest_walk_forward --orders` 导出 base 15 段的每一笔成交（`wf_orders_base.jsonl`），
再用 `data/entry_exit.py` 做配对反事实：对每笔卖出，比较「实际成交」与「同一笔拿到段末」。

| 原因 | 笔数 | 实际盈亏 | 拿到段末 | 差 |
|---|---|---|---|---|
| 止损 | 109 | −8659 | −7844 | **−815** |
| 止盈 | 68 | 12647 | 13256 | **−609** |
| 回测结束平仓 | 69 | 1630 | 1998 | −368 |
| 合计 | **246** | **5618** | **7410** | **−1792** |

15/15 段全负。四条局限必须一起读：反事实不重新分配卖出的资金、不含风险度量、
止盈单本身都在赚钱（只是比死拿少）、不能直接外推成「死拿更好」。

**64.2 四个变体（判据：均值>0 / 胜率≥60% / 最差段不比基线差>10pp / dd 不劣）**

| 变体 | 均值差 | 胜率 | 最差段 | dd 均值 | 判定 |
|---|---|---|---|---|---|
| 只关止盈（tp=0.95） | +3.38 | 9/15 | −14.18 | 10.88 | 败 ③④ |
| 关止损+止盈、保留替换 | +4.33 | 9/15 | −15.46 | 11.21 | 败 ③④ |
| 进攻档暂停离场 + 替换 | +0.09 | 7/15 | −12.64 | 9.7 | 败 ②③ |
| 进攻/中性档暂停离场 + 替换 | +1.74 | 6/15 | −14.50 | 9.9 | 败 ②③ |

结论：**「不砍」能多赚 3~4pp/段，但代价是回撤 +1.6~1.9pp、最差段恶化到 −14~−15.5**；
按档位拆开（只关进攻档）几乎没差别（+0.09）——「上涨段被砍的钱集中在进攻档」这个前提是错的。
`stop_loss_pct=0.08` / `take_profit_pct=0.20` 保持默认。

**64.3 新发现：回测与生产的仓位口径不一致（比本轮任何旋钮都重要）**

- 生产：`backend/engine/risk.py:130 market_position_scale()`，中性/未知/防御 = 0.5、
  进攻 = 1.0，四处 sizing（L160/200/307/323）都乘 `total_assets * max_position_pct`。
  → 生产绝大多数日子**只投半仓**（5 个名额 × 10%）。
- 回测：`--modes off`（第 25–36 轮全部基线）不乘系数，恒 100% 仓位。
- 所以第 25–36 轮的结论描述的是一个**生产没有在跑的策略**。`wf_gate4`（`--modes on`、
  15 段、冻结快照）正在跑，用来给「生产等价位」定价。
- 附带影响：这也解释了为什么生产账户（`total_investment 5893.06`、`available_cash 5582.36`）
  长期接近全现金 —— 防御档禁买 + 中性档半仓，两者叠加就是「几乎没有仓位」。

**64.4 已落地代码**

- `risk_overrides.hold_mode_regimes`（commit `87c35f8`）：按档位暂停止损/止盈/移动止损，
  保留时间型卖出与「替换最弱」；默认关闭时 orders/nav/metrics 逐字节不变；
  取档失败（含格式异常）一律**不暂停**。17 个用例，`test_backtest_*.py` 903 绿。

**64.5 运维备忘补充**

- 一次 kill 脚本的 argv 匹配写错，把三条带一起 SIGKILL（gate/trail/probe）；
  现在 `kill_walk.py` 必须传 `--label <名字>` 并先列后杀。
- `docker top` 的 COMMAND 列会被截断，查容器内进程用 `/tmp/kill_walk.py`（无 label 时只列）。

## 65. 第 37 轮：一手门槛是真缺陷，生产口径（半仓）是这份池子上最差的配置之一

**65.1 五个配置的 15 段读数**（pool_777、5600、冻结快照、`intraday_stops=true`、score 排序）

| 配置 | 暴露 | 日均收益 | 回撤均值 | 丢名额 |
|---|---|---|---|---|
| base（5 名 × 20%） | 100% | +4.94 | 9.29 | 0 |
| `max_stocks=3`（3 名 × 20%） | 60% | **+5.28** | **5.66** | 182 |
| `max_position_pct=0.12`（5 名 × 12%） | 60% | −1.73 | 8.03 | **698** |
| `--modes on`（生产等价：闸门 + 0.5 系数） | ≈50% | **−3.08** | 9.43 | **472** |
| `skip_unaffordable=true` | 100% | 配对 −1.85（6/15） | 10.11 | **0** |

**65.2 缺陷：选股与下单的仓位口径不一致**

- `risk.calc_buy_quantity_real()`：`总资产 × max_position_pct × 大盘系数`，买不起一手就
  `return 0`；`scheduler.py:1239` 记一条「资金不足以成手」，名额当天作废。
- `screener._allocate_deploy_budget()`：`stock_cap = 总资产 × max_position_pct`，**不含系数**。
- 5,600 元账户：前者每笔 558 元（只有 ≤5.58 元的票买得起），后者按 1,116 元分配。
  15 段里丢 472 个名额 —— 这不是策略选择，是执行口径把机会吃掉了。

**65.3 为什么「买不起就换下一名」不奏效**

`skip_unaffordable` 把丢名额降到 0，但配对收益 −1.85（6/15 胜）：补位上来的都是
排名更低的标的，收益并不更好。真正有效的是**让每笔金额回到一手以上**：
3 个名额 × 20% 是唯一「收益不降（+0.34）、波动 −4.12、回撤 −3.63（−39%）」的配置。

**65.4 已经加的开关（默认都不改生产行为）**

- `risk_overrides.skip_unaffordable`（commit `e0afa5e`）：回测侧选股期跳过买不起一手的
  候选，metrics 记 `unaffordable_skips`，默认关闭时选股路径逐字节不变。**实验否决，
  默认保持关闭**，工具留着给生产侧口径对齐时对表。
- `risk.regime_position_scale`（`config.yaml`，默认 `true`）：关掉后下单金额不再乘
  0.5，按「总资产 × max_position_pct」全额计算。**默认没有改生产行为** ——
  要不要改是产品决策，见 65.5。

**65.5 建议（需要用户决定）**

1. 若目标是「小账户尽量不空转」：`regime_position_scale: false` + `max_stocks: 3`。
   15 段读数支持这个组合（+5.28%/5.66 回撤），且每笔 1,116 元能覆盖绝大多数 ETF/低价股。
2. 若目标是「宁可空仓也别亏」：保持现状（闸门 + 半仓），但要知道它在 15 段上是
   −3.08%/9.43，且 2026-11-09 账户实际是 100% 现金（防御档已持续 9 个交易日）。
3. 两条路的共同前提：先把 `bars_missing` / `lot_skips` 这类执行层计数拉进日报，
   否则「没买」和「买不起」在账面上看起来一模一样。

## §66 第 38–39 轮（2026-11-09 ~ 11-12）：显著性尺子、评分缓存、复现性 bug

**66.1 换尺子之后，之前的「改善」几乎全是噪声**

`backend/scripts/backtest_significance.py` 用配对 bootstrap（4000 次）与精确符号检验，
对 15 段做同段配对。结果：除了 `--modes on`（闸门，−8.02，CI [−14.40, −2.42]，p=0.035）
是显著为负之外，其余变体的收益差全部跨零（tp0.30 +2.12、只关止盈 +3.38、关止损 +4.33、
hold_mode +0.09/+1.74、纯股 +1.42、stop 0.12 −0.11、移动止损 −0.02）。

唯一站得住的正面结论换了指标：`max_stocks=3` 的收益差 +0.34 是噪声，但**回撤差 −3.62
（CI [−5.03, −2.24]，14/15 段更低）**是显著的。

**66.2 闸门的钱是被「打五折」吃掉的，不是被择时吃掉的**

归因（15 段）：base +4.94/9.29 → half（5×10%，无闸门）−0.78/6.27、half3（3×10%）
+0.72/3.45、gate4（闸门+半仓）−3.08/9.43、ms3（3×20%）+5.28/5.66。配对：half −5.72、
half3 −4.22、gate4 −8.02。

机制：base 的 `lot_skips` 是 0，一打折就 633–1003 次买不起（5,600 元账户、每股 <5.58 元
才买得起）。所以「半仓」在小账户上主要不是降风险，而是把钱留在场外。

**66.3 评分缓存（`backend/engine/score_cache.py`，commit `bc27414`）**

动机：一格 15–22 分钟，97% 时间在 `evaluate_symbol`，重叠窗口重复算同一批 (代码, 日期)。
实现：按 (namespace, date, code) 存 slim 结果（score/evaluable/data_gap/coverage/signals），
一天一次 `$in` 预取、`get` 返回副本、`flush` 一次 bulk_write；namespace 含快照集合名与
因子权重 sha1，换快照/换权重自然不命中。脚本 `--score-cache {on,off}`。

**实测：15 段全部逐位复现**（前 12 段 d=+0.00），单段耗时从 452s 降到 54–202s（约 4×）。

**66.4 复现性 bug：成交时点原来取决于「这只票今天有没有被评过分」**

同一段、同配置：无缓存 0.37 / 11.84 / 27（连跑三次相同），有缓存热跑 −1.58 / 12.31 / 24。

根因：`qbot_strategies.get_open_price/get_close_price/get_high_price/get_low_price` 只读
`_bars_cache`，帧不在缓存或帧末日早于目标日就返回 None；`_simulate_day` 拿不到开盘价
时把卖单顺延到下一交易日。而帧是 `evaluate_symbol` 顺带写进缓存的 —— 缓存命中后不再
逐日评分，后段就没有帧。

为什么只有部分标的中招：`prefetch_bars._covers()` 要求帧首日 ≤ 开始日 + 7 天，窗口内
上市的票永远不满足，被移出缓存，只能靠评分懒加载（冻结快照下 192/776）。

修复（`8d83586`）：`prefetch_bars(..., allow_late_start=True)`，只要求帧末日 ≥ 窗口末端；
短帧仍由 `_cached_frame_for` 的 `min_rows` 挡住。复检：off/off2/on 三者读数一致，
`bars_missing` 192 → 4，缓存提速 1.6–1.9×。

**副作用**：修复后在 2026 年的三段上读数发生变化（−16.25 → −14.77、4.85 → 5.37、
−3.16 → +6.23）。旧基线 `wf_base.jsonl` 的均值 4.94 被这个 bug 压低，修复后的
`wf_base_cache.jsonl` 是 **15 段均值 5.70**。今后新实验以 `wf_base_cache` 为基准，
与旧实验比较时要说明尺子变过。

**66.5 容器里的 config.yaml 停在 2026-11-03**

`/proc/self/mountinfo` 显示挂载源是 `.../config.yaml//deleted`：`git reset --hard` 用
「删旧建新」替换文件，单个文件的 bind mount 仍指向已删除的 inode。容器读到 6184 字节的
旧内容（缺 `regime_position_scale`），宿主机是 6710 字节。`backend/` 是目录挂载，
代码更新正常生效，只有 config 受影响。

修法：`docker compose up -d --force-recreate quant-scheduler quant-backend`（会打断
正在跑的 `docker exec` 跑批，排在跑批之后做）。改完 config 必须重启，否则改了等于没改。

**66.6 待办**

1. `wf_gate_noscale`（`--modes on --regime-position-scale off`）：分闸门「拦截」与「打折」
   两件事，跑完再决定生产配置。
2. 3 个名额的变体（33% 单标上限、100% 暴露）还没测，`ms3` 只测了 20% 上限。
3. 生产 `screener._allocate_deploy_budget` 与 `risk.calc_buy_quantity_real` 的口径差
   （一个含系数一个不含）应该统一，否则「分配到的名额」与「下得了的单」永远对不上。

## §67 第 40 轮：闸门免费的证明，和两次「坏格」的教训

**67.1 一句话结论**

把「大盘闸门」和「档位打五折」分开测之后，事实完全翻转：**闸门是免费的（收益差在噪声里、
回撤显著小 2.2pp），打五折是纯亏损（−6.3pp/段，回撤还不变）**。生产该动的是

egime_position_scale，不是闸门。

**67.2 读数（15 段，pool_777、5600、冻结快照、intraday ruler、score 排序）**

| 配置 | ret 均值 | ret 中位 | dd 均值 | dd 中位 |
|---|---|---|---|---|
| base（无闸门、5×20%） | 5.70 | 6.23 | 9.19 | 8.37 |
| 闸门、不打折 | 3.96 | 2.74 | **7.02** | 6.20 |
| 闸门 + 打五折（第 38 轮 gate4） | −3.08 | — | 9.43 | — |

配对显著性（基准 wf_base_cache）：收益差 −1.73，CI [−5.95, +2.53]，胜率 40%，p=0.79；
回撤差 −2.17，CI [−3.71, −0.80]，86.7% 的段更小，p=0.022。

**67.3 为什么「打折」连回撤都救不了**

折半后每笔只有 558 元，一手（100 股）门槛把大量候选挡在门外（lot_skips 472–1003 次），
钱留在账上、仓位既不满也不小；而闸门本来靠「不买」控回撤，一旦打折，拦不住的那部分
换成了「买不起」，风险敞口没被真正削减 → 收益掉了、回撤没降。

**67.4 本轮代码（commit 14aa973，已 push）**

- backend/engine/exec_metrics.py（新）：把决策记录聚合成「执行层」一行，接进每日日报
  （job_defs._exec_stats_for_report，失败只 warning 不打断日报）。这样「买不起一手」
  从此在日报里可见，不用再靠回测事后推断。
- 
isk.py：screener_cap_includes_regime_scale 打开时，下单额度不再二次乘档位系数
  （calc_buy_quantity_real 的百分比与 ATR 两支 + 模拟盘两支），与 screener 的口径统一。
- backtest.py：
egime_position_scale（默认 True，关掉只取消系数、保留拦截）；
  score_cache（默认关，backend/engine/score_cache.py，权重签名+快照集合名做命名空间）。
- qbot_strategies.prefetch_bars(..., allow_late_start=True)：修复「成交时点取决于这只票
  今天有没有被评过分」的复现性 bug。

**67.5 两次「坏格」**

同一天里第二次出现 −54.56% 的格子（2024-10→2025-04），单独重跑三次都是 +5.33。
第一次是第 29 轮的 −61.60%，根因是生产在盘中重写历史日线；这一次复跑稳定、查不出确定
原因，所以**不再猜**，改成制度：任何 
et < −35% 或笔数明显偏低的格子，先当污染，
单独复跑确认后才进统计（带替换值另存 *_fixed.jsonl 并写 note）。

下一步要做 backtest_verify.py 把这条纪律自动化，而不是靠人眼发现。

**67.6 生产建议（等确认，不擅自改线上）**

1. 
egime_position_scale: false —— 保留拦截，取消系数（相对现价 +5pp/段、回撤 −2.4pp）。
2. 可选 max_stocks: 3（回撤 −3.62 显著，收益不变）。
3. 改完必须 docker compose up -d --force-recreate quant-scheduler quant-backend，
   否则 config 的 bind mount 还指着已删除的 inode（§66.5），改了等于没改。

## §68 第 4 轮（自动循环）：排序到底有没有信息 —— 有，4.9σ

**68.1 结论先行**

在 15 段 walk-forward 尺子上（pool_777、cash 5600、冻结快照、intraday ruler、score 排序），
技术分排序**确实在贡献收益**：

| | 均值 |
|---|---|
| base（技术分排序） | **+5.70** |
| 随机点名 5 次的均值 | +1.10（+1.26 / +1.83 / +1.93 / −0.38 / +0.84） |
| 差 | **+4.60pp** |
| 随机抽签之间的 sd | 0.94pp |
| ratio | **4.9σ** |
| 最幸运的一次抽签仍落后 | +3.77pp |

回撤方向：base 9.19 vs 随机 10.52，base 低 1.33pp（抽签间 sd 0.48pp，约 2.8σ）。

**68.2 为什么这条结果重要**

第 28 轮曾写下「技术分只有过滤作用（0.6 线），没有排序信息」，依据是 4 窗口口径下
score 落在 random 区间 [−5.43, −0.51] 内。那是工具不够灵敏：4 窗口每格只有半年、
5 个仓位，段内噪声 10–14pp，随机抽两次的区间自然什么都包得住。换成 15 段 + 5 次
抽签，信号立刻显形。这是本项目第一次「换尺子后结论反转」，方向是好消息：
收益不是靠暴露或运气，选股排序在贡献。

**68.3 因此不再做的事**

- 不再做任何「换排序」的变体（rel20 已判负、reverse 正在跑但只作机制验证）；
- 不再用「4 窗口口径」判断任何小于 5pp 的差异；
- 所有候选改进必须过 `backtest_noise_sweep`：advantage ≥ 3pp **且** ≥ 2×抽签 sd。

**68.4 本轮代码（均已 push）**

- `90ed196` exec_metrics 的 `other_skips`：买入信号没成交、原因不在钱的三桶里
  （风控拦截、待确认）现在会出现在日报上，保证
  `buy_total == buy_ok + lot + cash + alloc + other`。实盘 2026-11-12 验证：
  15 条决策里有 1 条买入被防御档拦下，日报从「决策 15 条」变成
  「决策 15 条，其他未成交 1 次」。
- `7fc2c5e` `backend/scripts/backtest_noise_sweep.py`：基准 vs N 次 null 抽签，
  输出每窗口跨抽签统计 + 配对优势 + verdict（informative / noise / inconclusive）。
- `3cba32b` `--verify`：walk-forward 跑完自动用 MAD/floor 体检，可疑格打一行
  WARNING，不改 rc、不自动重跑。本轮所有新跑批都带这个开关。

**68.5 顺手修的两个文档地雷**

`HANDOFF.md` §67 与 journal 里有 8 处控制字符（`\b`、`\f` 被当成转义解释，
把「backend」「backtest」「find_suspects」吃掉了首字母）。已逐个修复；
以后写文档脚本一律用 raw 字符串，避免再犯。

**68.6 正在跑 / 下一步**

1. `wf_rev`（reverse 排序）：如果「反着买」也显著高于随机，说明 4.6pp 来自
   「确定性选择」而非「分数方向」，需要用更细的因子消融来定位。
2. `wf_t055` / `wf_t065`：买入线 0.55 / 0.65 的 15 段读数，画完整阈值曲线。
3. 因子消融：`_get_custom_weights()` 走全局 config，回测里无法按 run 覆盖 ——
   需要一个 `score_weights` 运行级参数（并把它并进缓存命名空间，否则会串味）。
   这是下一轮的主要工程。

## 搂69 绗?5 杞紙2026-11-13锛夛細绂诲満瑙勫垯鏄渶澶т环鍊兼懅姣佹簮锛屾鐩?20%鈫?5% 涓婄嚎

### 69.1 涓€鍙ヨ瘽缁撹

鎶婄鍦鸿鍒欏叏閮ㄥ叧鎺夛紙鍙暀銆屼笉鎹粨銆嶏級锛屽悓涓€鎵?15 娈典粠 **鈭?.92% 鍙?+6.71%**锛涜€岄€夎偂鏈韩
锛堢函鎸佹湁 + 闅忔満閫夎偂锛夊彧鏈?+3.31%銆?*浜忔崯涓嶆潵鑷€夎偂锛屾潵鑷鎹?姝㈢泩鎶婁粨浣嶅湪鍗婂北鑵扮爫鎺夈€?*
鍞竴闆朵唬浠风殑鏀硅繘鏄鐩?20%鈫?5%锛?5.64pp/娈点€佸洖鎾?+0.17銆?3/15 娈垫洿濂斤級锛屽凡涓婄嚎銆?
### 69.2 涓轰粈涔堝張鎹簡涓€娆″昂瀛愶紙閲嶈锛?
绗?5 杞箣鍓嶆墍鏈夌粨璁洪兘鍦ㄣ€屽湪绾裤€嶅彛寰勪笂璺戯細缂烘暟鎹殑鏍囩殑浼氳仈缃戝洖琛ャ€傛柊鍙戠幇杩欐潯璺緞浼氭妸
**涓嶅悓鍓嶅鏉冨熀鍑?*鐨?K 绾挎嫾杩涘悓涓€鏉″噣鍊兼洸绾裤€傚悓涓€鎵?15 娈碉細

| 鍙ｅ緞 | 鏀剁泭鍧囧€?| 鍥炴挙鍧囧€?|
|---|---|---|
| 鍦ㄧ嚎锛堢己鏁版嵁鑱旂綉鍥炶ˉ锛?| **+5.70** | 9.19 |
| 绂荤嚎锛堝彧璁ゅ喕缁撳揩鐓э紝`--bars-offline`锛?| **鈭?.92** | 10.46 |

閫愭 12/15 绂荤嚎鏇村樊銆佸樊 鈭?.62pp/sd 8.84銆傚揩鐓ц鐩栫巼骞朵笉浣庯紙2023H1 594 鍙 35 鏍广€?2024H1 636銆?025H1 708銆?026H1 761锛夆啋 宸紓涓嶆槸姹犲瓙缂╂按锛屾槸澶嶆潈鍩哄噯娣风敤銆?
**浠ｄ环**锛氱 4 杞偅涓€屾妧鏈垎鎺掑簭姣旈殢鏈哄ソ 4.6pp/4.9蟽銆嶅湪绂荤嚎鍙ｅ緞涓嬬洿鎺ュけ鏁?锛坅dvantage +0.66銆佹娊绛鹃棿 sd 1.73銆乿erdict noise锛夈€?*绗?1鈥? 杞墍鏈?delta 閮借鍦ㄧ绾垮彛寰勯噸楠屻€?*

### 69.3 鎶婅鍒欓€愭潯鍏虫帀锛堢绾裤€?600銆佸喕缁撱€?5 娈碉級

鍩哄噯 `wf_base_off` = 鈭?.92 / dd 10.46锛涚瀛愶紙776 姹犵瓑鏉冿級**+6.47**銆?
| 閰嶇疆 | 鏀剁泭 | 鍥炴挙 | 閰嶅宸?| sd | 鑳滅巼 |
|---|---|---|---|---|---|
| 涓嶈姝㈡崯姝㈢泩銆佷笉鎹粨 | **+6.71** | 13.69 | **+7.63** | 9.68 | 11/15 |
| 鍚屼笂 + 鎹粨 0.1 | +6.71 | 13.69 | +7.63 | 9.68 | 11/15 |
| 绾寔鏈?+ 闅忔満閫夎偂 | +3.31 | 14.88 | +4.23 | 14.38 | 9/15 |
| 鍙叧姝㈢泩 | +4.47 | 12.70 | +5.39 | 10.02 | 10/15 |
| 杩涙敾/涓€т笉绂诲満锛坰l8 淇濈暀锛?| +3.43 | 11.84 | +4.34 | 7.04 | 12/15 |
| 绉诲姩姝㈡崯鏇夸唬姝㈢泩 | +1.48 | 11.48 | +2.40 | 5.08 | 10/15 |
| 姝㈡崯 8%鈫?2% | +0.77 | 10.06 | +1.69 | 5.05 | 8/15 |
| 闂搁棬鍙嫤鎴€佷笉鎵撴姌 | +1.59 | **7.19** | +2.51 | 8.44 | 8/15 |

涓ゆ潯璇绘硶锛氣憼**閫夎偂涓嶄簭**锛堢函鎸佹湁 鈮?绡瓙锛夛紱鈶nostop` 涓庛€屼笉鎹粨銆嶉€愪綅鐩稿悓 鈫?婊′粨鏃?銆屾浛鎹㈡渶寮便€嶆病鏈夎Е鍙戦潰锛堢 23 杞粨璁哄湪绂荤嚎鍙ｅ緞浠嶆垚绔嬶級銆?
### 69.4 姝㈢泩 35% 鏄敮涓€鐨勯浂浠ｄ环鏀硅繘

| 閰嶇疆 | 鏀剁泭 | 鍥炴挙 | 閰嶅宸?| sd | dd 宸?| 鑳滅巼 |
|---|---|---|---|---|---|---|
| **鍙敼姝㈢泩 20鈫?5** | +4.72 | 10.63 | **+5.64** | 6.31 | **+0.17** | **13/15** |
| 杩涙敾/涓€т笉绂诲満 + 姝㈡崯 15% | **+8.06** | 12.60 | +8.98 | 10.37 | +2.14 | 12/15 |
| 姝㈢泩 35 + 姝㈡崯 15 | +5.56 | 11.66 | +6.48 | 11.26 | +1.20 | 10/15 |
| 姝㈢泩 50 + 闂搁棬 | +3.84 | 8.44 | +4.76 | 10.02 | 鈭?.02 | 9/15 |
| 姝㈢泩 35 + 闂搁棬锛堜笉鎵撴姌锛?| +3.49 | 7.61 | +4.41 | 9.94 | 鈭?.85 | 10/15 |

`tp35` 鐨?sd 鏄?6.31锛?5 娈甸厤瀵癸級锛宼鈮?.3銆?3/15 鑳?鈥斺€?杩欐槸鏈」鐩嚦浠婃渶骞插噣鐨勪竴鏉¤瘉鎹€?
### 69.5 浠撲綅褰㈢姸涓庨椄闂ㄨ€﹀悎锛屼笉鑳藉崟椤圭Щ妞?
| 閰嶇疆 | 鏀剁泭 | 鍥炴挙 |
|---|---|---|
| tp35锛屾棤闂搁棬锛?脳20% | 4.72 | 10.63 |
| tp35锛屾棤闂搁棬锛?脳25% | **7.31** | 10.77 |
| tp35锛屾棤闂搁棬锛?脳33% | 5.73 | 12.23 |
| tp35锛屾棤闂搁棬锛?脳20%锛堝彧鎶?60%锛?| 4.02 | 6.29 |
| tp35 + 闂搁棬锛堜笉鎵撴姌锛?脳20% | 3.49 | 7.61 |
| tp35 + 闂搁棬 + 鎶樻墸 5脳20%锛堟棫鐢熶骇锛?| 1.07 | 5.53 |
| tp35 + 闂搁棬锛堜笉鎵撴姌锛?脳25% | 1.51 | 9.11 |
| tp35 + 闂搁棬 + 鎶樻墸 4脳25% | 0.36 | 6.11 |

4脳25% 鍙湪鏃犻椄闂ㄦ椂鏈€浼橈細闃插尽妗ｆ嫤鎺夊€欓€夊悗锛屽墿涓嬬殑鍚嶉瑕佸悆 100% 鐨勯挶锛屽崟绗旈绠楀ぇ鍙嶈€?鏇村鏄撴挒涓婁竴鎵嬮棬妲涖€?*浠讳綍銆屽悕棰?姣斾緥銆嶅缓璁兘蹇呴』甯︾潃闂搁棬鐘舵€佷竴璧疯銆?*

### 69.6 鏈疆绾夸笂鏀瑰姩锛堝彲涓€閿洖婊氾級

1. 姝㈢泩 `0.20 鈫?0.35`锛坄config.yaml` + Mongo `user_config.risk.take_profit_pct`锛夈€?2. `risk.regime_position_scale = false` 鈥斺€?淇濈暀銆岄槻寰℃。涓嶄拱銆嶇殑鎷︽埅锛屼笉鍐嶇粰姣忕瑪棰勭畻涔?0.5銆?   绂荤嚎锛?.07/5.53 鈫?3.40/7.54锛?2.33pp 鏀剁泭 / +2.0pp 鍥炴挙锛夛紱鍦ㄧ嚎锛堢 39 杞級鏂瑰悜涓€鑷达紙+5~8pp锛夈€?   鍥炴粴锛氬垹鎺?Mongo 閲岃繖涓敭鍗冲洖鍒伴粯璁?true銆?
**涓や釜鐜鍧戯紙浼氬挰浜猴級**锛?- `backend/config.py::_load()` 鍏堢敤 YAML銆佸啀鐢?Mongo `user_config` 娣辫鐩?鈫?**鍙敼 YAML 涓嶇敓鏁?*銆?  澶囦唤鍦?`/app/data/user_config_backup_20261113_125451.json`銆?- `git reset --hard` 鎹?inode锛屽崟鏂囦欢鐨?bind mount 浠嶆寚鏃ф枃浠讹紙瀹瑰櫒 6,184 瀛楄妭 vs 瀹夸富 7,707 瀛楄妭锛夈€?  鏀瑰畬閰嶇疆蹇呴』 `docker compose up -d --force-recreate quant-scheduler quant-backend`銆?
### 69.7 鏈疆宸ュ叿

- `backtest_walk_forward --pool-bh`锛氭瘡娈靛涓€涓?`bh`锛堢瓑鏉冧拱鍏ユ寔鏈夛級鍒楋紝绠椾笉鍑鸿 null銆?- `backtest_bands_report`锛氫竴娆℃瘮瀵?N 鏉″甫锛坄ret/dd/diff/sd/dd_diff/win`锛夈€?- `backtest_noise_sweep`锛氭娊绛惧垎甯?+ advantage/ratio/verdict锛屾不銆屽崟甯︿笉鍙瘮銆嶃€?- `--bars-offline` / `QUANT_BARS_OFFLINE=1`锛氬彧璁ゅ揩鐓с€佺粷涓嶈仈缃戯紙鍗曟 450s 鈫?10鈥?0s锛夈€?- `--score-cache on`锛氶鍙栬瘎鍒嗭紙鍚?`evaluable=False` 鐨勮礋缁撴灉锛夛紝绾?2脳 鎻愰€熴€?
### 69.8 涓嬩竴杞?
1. 鐢熶骇褰㈢姸锛堥椄闂?+ 5脳20% + tp35锛変笂鐨勬鐩?姝㈡崯浜岀淮缃戞牸 脳 5 绉嶅瓙鍣０甯︺€?2. `hold_mode_regimes=杩涙敾,涓€ 涓?tp35 鐨勭粍鍚堬紙缃戞牸閲屾渶楂樹絾鍥炴挙 +2.1pp锛夈€?3. 绗?39 杞殑 `wf_gate_noscale` 鍦ㄧ绾垮彛寰勯噸楠岋紙鍦ㄧ嚎 3.96/7.02锛岀绾挎湭璺戯級銆?4. 鎶娿€岀鍦鸿鍒欍€嶅仛鎴愬彲鍙傛暟鍖栫殑绛栫暐灞傦紙姝㈡崯/姝㈢泩/璺熻釜/鏃堕棿姝㈡崯鍚勪竴缁勶級锛岃€屼笉鏄户缁嫥鍗曢敭銆?
