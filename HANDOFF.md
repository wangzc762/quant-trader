# 交接说明（2026-10-26）

## 现状
- 生产：`192.168.2.37`，代码 `0bfb83f`，四容器 healthy，`/health/ready` 全 ok，活跃告警 0。
- 自动迭代因**会话上下文耗尽**暂停（不是代码问题）。此前的“交接点”只写在 goal 的
  `blocked_reason` 里，没有落成文件 —— 这份文件是补上的。

## 最近一轮的关键修复：`0bfb83f`
`Signal` 模型缺少 `instrument_type`，而 `risk._check_market_regime` 依赖
`getattr(signal, "instrument_type", None)` 判断“防御档能否开仓”。pydantic 会静默丢弃
未知关键字 → 取值恒为 `None` → **“防御档放行宽基 ETF 半仓”这条例外从未生效过**。

修复：`backend/models.py` 补字段；`backend/engine/analyst.py` 四处 `Signal(...)` 构造点
全部传入类型（快速分析用 `_code_to_type(code)` 推断）；新增
`backend/tests/test_signal_instrument_type.py`（5 条）。

线上验证：
```
Signal(instrument_type='etf_broad').instrument_type → 'etf_broad'
regime     → {'regime': '防御', 'allow_buy': False, 'allow_buy_broad': True}
check_signal(宽基BUY) → (True, None)     # 修复前："大盘防御：暂停新开仓"
```

## 待续（按优先级）
1. **继续查“数据没传到下游”类缺陷**（比逻辑错误更隐蔽，`0bfb83f` 就是这个模式）：
   - `MoneyFlowSnapshot` 的字段是否真的落库、能否被复盘读到；
   - 标的 `sector`/`type` 是否随信号进入台账与复盘。
2. **观察实盘是否首次出现 `etf_broad` 候选**：只有宽基进池才会触发半仓买入。近期 15 只候选
   全是 `etf_sector`（红利低波/银行/煤炭），所以仍是零成交。看两个位置：
   `screening_results` 最新文档的 `candidates[*].type`、`orders` 表当天是否有新行。
3. **前端收口**：`TaskCenter.vue` / `Screening.vue` / `Signals.vue` 改用
   `frontend/src/styles/tokens.css` 的变量（现只有基座），然后重建前端镜像逐页核对。
4. **防御档可买范围**：已按用户决定实施为“宽基放行”。若要把红利/低波这类分散型策略 ETF
   也纳入，需要另立类别清单（按代码白名单或名称关键词），仍等用户一句话。

## 常用操作
```bash
# 部署（源码挂载，但依赖/版本号需要重建）
cd /home/wzc/code/quant-trader && git fetch origin && git reset --hard origin/main
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose build quant-backend quant-scheduler
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --no-deps quant-backend quant-scheduler

# 全量测试（必须进容器；本机缺 apscheduler/fastapi/Mongo）
docker exec -w /app quant-scheduler python -m unittest discover -s backend/tests -t .
```

## 注意
- 容器跑的是**镜像里的代码**，不是工作区；改完必须提交→推送→服务器拉取→重建镜像，
  否则 `docker exec` 里验证到的还是旧代码。
- `frontend` 的 `data/` 在 `.dockerignore` 里；`git pull` 遇脚本 mode 变更会中止，
  先 `git checkout -- scripts/`。
