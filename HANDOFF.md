# 交接说明（2026-10-26 13:45 更新）

## 现状
- 生产：`192.168.2.37`，代码 `4f4bc55`，四容器 healthy，`/health/ready` 全 ok，活跃告警 0。
- 本轮已上线 4 个提交：`9ed860b`（类型/持仓上下文落库 + ETF 资金流因子补数据）、
  `2930916`（快速分析失败路径引用未赋值变量）、`e86567f`（ETF 成分股只按最近候选展开）、
  `4f4bc55`（任务中心/选股/信号三页改用设计变量）。
- 全量测试（容器内）：`Ran 1742 tests … OK (skipped=24)`。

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

## 待续
1. **盯 10-27 08:52 盘前**：`signals` 应首次出现非空 `instrument_type`；有持仓时才有 `holding_*`。
2. **盯 etf_broad 是否进池并成交**：10-23 已出现过 510880/510050/510760（`etf_broad`），
   但当天代码还是 0bfb83f 之前，仍被「大盘防御暂停新开仓」拦下。修复现已上线，下次防御档
   应放行宽基半仓。核对 `screening_results` 最新文档的 `candidates[*].instrument_type`
   （不是 `type`，候选里也没有 `sector`）和 `orders` 当天是否有新行。
3. **前端视觉 QA**：三页已全部换成 `--qt-*`（51 个 token 全部有定义，构建产物已核、镜像已重建）。
   `tokens.css` 现在带两套主题值：暗色与原终端配色逐值对齐（观感应不变），亮色跟随基座。
   我这边没有浏览器，需要人工过一遍 任务中心/选股/信号 三页的暗色与亮色。
4. **防御档可买范围（等用户一句话）**：现状 `screener._BROAD_ETF` 是硬编码集合，混进了
   行业/主题 ETF：512010 医药、512880 证券、510810 上海国企；而 510880 红利ETF 也在集合里
   → 事实上「红利已纳入」，和“红利/低波要不要纳入”的待定问题冲突。建议改成
   「宽基白名单 + 分散型策略白名单」两张表，口径仍等用户拍板。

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
- 容器跑的是**镜像里的代码**，不是工作区；改完必须提交→推送→服务器拉取→重建镜像，
  否则 `docker exec` 里验证到的还是旧代码。
- 本地跑前端构建用 node 20：`npm run build`（`frontend/node_modules` 已装）。
- 别用 PowerShell 的 `Get-Content -Raw | Set-Content -Encoding utf8` 改源码，会把 UTF-8 中文写坏；
  用编辑器/`edit` 工具。`git pull` 遇脚本 mode 变更会中止，先 `git checkout -- scripts/`。
- `frontend` 的 `data/` 在 `.dockerignore` 里。
