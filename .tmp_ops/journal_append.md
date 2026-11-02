
### 第 16 轮 · 优化与测试（5 路并行结果）

五个子任务并行跑完，改动集中在三个页面 + 一个全局修复：

| # | 工作项 | 结果 |
|---|---|---|
| 1 | 持仓页 T+1 解释（Positions.vue） | 可卖量下方补「今日买入 N 股，明日可卖」/「T+1 冻结中」，tooltip 写清买入日与锁定股数；手机端隐藏「名称」列 |
| 2 | 实盘订单表手机列裁剪（Orders.vue） | 分类/名称/备注三列 640px 隐藏，名称并入代码格；10 列 → 7 列 |
| 3 | 回测手机成交明细（Backtest.vue） | 再藏「价格/金额」，390 下 4 列（日期/代码/方向/盈亏），桌面 9 列不变 |
| 4 | 生产盘前链路审计（只读） | 见「审计要点」，纠正了两处交接里的错记 |
| 5 | HANDOFF 待办核对（只读） | 与 #4 交叉，进入下一轮修订 |

**额外发现（我自己修）**：`frontend/src/App.vue` 第 928 行的 v3 覆盖块 `.data-table td{padding:13px 16px}` 源序晚于第 739 行的 640px 媒体查询，同特异性下把手机端单元格内边距又压回桌面值 —— 这是全站表格在 390 下普遍偏宽 16px 的共同原因。已在文件末尾补一条更晚的同特异性媒体查询修正。

提交与部署：
- `8e52d18`（四处改动）→ 重建 quant-frontend → 8090；
- `1bd87e4`（持仓表包 `table-wrap`，避免卡片被表格撑开）→ 重建 → 8090。

390px 实测（puppeteer）：
- `/positions`：表格 367 / wrap 360（卡片不再被撑开，仅 7px 内部可滑）；首行文本 `512480 | 300 | 0 今日买入 300 股，明日可卖 | ¥18.30 | -7.63%`；
- `/orders`：表格 453 / wrap 360（wrap 内横滑，页面不横滚）；
- `/backtest`：表格 360 / wrap 360，无横滑；
- 三页 `document.scrollWidth = 390`，1600 无回归。

审计要点（只读，未改库）：
1. 10-31 是周六，当天没有 `pre_market_real`；10-30 周五那次 50m09s（2 路），11-02 周一 20m49s（6 路）—— 是 2→6 路，不是 4→6，且不是纯净对照（code_version 不同）。
2. Mongo `screening.analyze_parallel` 现为 **8**，代码上限也是 8（`backend/scheduler.py:442`）；11-03 是 8 路第一次实跑；`config/config.yaml` 里旧默认 2 仍在，靠 Mongo 覆盖。
3. 08:20 预检 `bars checked 15 / metrics checked 59` 全 0 缺失；07:30 `etf_share_catchup.filled=[]` 属正常（10-30 已补齐、11-02 当天跳过），真正的验收点是 11-03 07:30。
4. **风险**：`/app/CODE_VERSION` 还是 `48fceff`，而仓库 HEAD 已是 `1bd87e4` —— 容器跑的是 bind mount 的新代码，台账却会记旧版本。今晚必须用当前版本重建 backend/scheduler。
5. Mongo 里没有 `alerts` 集合（告警台账实际在 sqlite `scheduler_alert_state`，32 行、active=0）。

### 下一轮优先级

1. **重建 backend/scheduler 对齐 CODE_VERSION**，并跑容器全量测试确认仍全绿。
2. `/orders` 实盘表 453 宽仍要横滑 → 再藏「手续费」或把「金额」并入价格格，目标 ≤360。
3. `/backtest` 表单在 390 下 `bt-form` 的 scrollWidth 超出 28px（子元素宽都 ≤320，疑为绝对定位单位标签 + 输入内边距），逐节点量。
4. HANDOFF 按审计结果修订「待续」（10-31 周六那条、code_version 说明、测试订单）。
5. 11-03 07:30 / 08:20 / 08:50 三个时间点复查（catchup、预检、8 路盘前耗时与 429）。
