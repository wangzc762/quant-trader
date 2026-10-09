# ETF 数据源与深度分析接入

## 实时选股备源补充（2026-10-09）

ETF 选股行情现走：东财 → 新浪 JSON 分页 → 腾讯批量报价。
新浪旧 JSONP 接口返回结构变化导致 AKShare 解析失败，新增 JSON 路径绕过该解析。
腾讯使用同花顺 `fund_etf_spot_ths` 提供的 ETF 代码列表；同花顺净值不作为交易价。
腾讯成交额按万元转元，校验报价日期为当天、有效市场覆盖至少 90%；不使用估算成交额。
新浪分页必须完整结束，重复页或缺失必要字段时拒绝使用。
新浪缺少量比，沿用选股引擎既有缺失量比处理，不虚构量比。

37 服务器盘中实测：新浪 1694 条、腾讯 1691 条有效报价（2026-10-09）。

## 2026-10-09 修复

原故障：Quant 行情代理已有新浪 ETF 备源，但 TradingAgents-CN 绕过代理，
将 ETF 放入个股接口（包括错误的交易所后缀），得到空数据或接口异常。

现在 `analyst.analyze_stock` 在当前进程安装 `ta_data_bridge`：仅 ETF 使用新路由，
普通股票仍走 TradingAgents 原有接口，不修改外部 TradingAgents 仓库。

数据路径：

1. 读取 MongoDB `daily_bars`，校验 OHLC、至少 35 根历史、最近已收盘交易日。
2. 库存不足或过期，调用项目行情代理：东财 → 新浪 → 腾讯（日线）。
3. 代理全部失败，再尝试已有 BaoStock 会话；仍须通过完整性与时效校验。
4. 全部不合格则拒绝深度分析，交由既有失败信号、邮件和调度异常处理。

备源数据整段使用，不与库存拼接、不写回库存。日期严格截断到分析日期和
最新已收盘交易日；报告标注来源与复权口径。新浪 ETF 接口无复权参数，
不能把它标为前复权。腾讯新版 AKShare 的 `volume` 和 `amount` 分别保留；
旧版仅有 `amount` 的结构不把该字段标成成交额。

## 来源说明

- [AKShare 官方基金接口文档](https://github.com/akfamily/akshare/blob/main/docs/data/fund/fund_public.md)：东财 ETF 历史行情与新浪 `fund_etf_hist_sina`。
- [AKShare 官方源码](https://github.com/akfamily/akshare)：腾讯 `stock_zh_a_hist_tx`；2026-10-09 在本服务器实测沪市 `512800`、深市 `159915` 有效。
- [Tushare 官方权限表](https://tushare.pro/document/1?doc_id=108)：场内基金应使用 `fund_daily`，不是个股 `daily`；日线与基金复权因子有不同权限门槛，本次未引入该依赖。
- [BaoStock 官方站点](https://baostock.com/)：可提供 ETF 日线；仍需按实际标的检查覆盖深度与最新日期。

## 验证边界

2026-10-09 盘中真实工具检查：`512800`、`511130`、`511090`、`511100`、
`511270`、`159915` 均返回 170 根有效日线，最新为 `2026-10-08`。
测试不保存交易信号，不发送邮件，不执行模拟或实盘交易。

真实 TradingAgents 市场分析节点也已通过：工具调用后生成“银行ETF华宝”报告，
正确引用收盘价 `0.859`、MA20 `0.8426`、RSI14 `63.60`，并说明新浪不复权口径。
本次验证覆盖市场数据工具与市场分析节点，未重跑完整多空辩论及风控链路。

```bash
docker exec quant-backend python -m unittest backend.tests.test_ta_data_bridge backend.tests.test_analysis_failures -q
docker exec quant-akshare-api python -m unittest test_breaker test_etf_sources -q
```

部署：行情代理无源码挂载，需要 `docker compose build akshare-api` 后
`docker compose up -d --no-deps akshare-api`；后端与 scheduler 共享源码挂载，
更新 Python 文件后同时重启这两个服务。

本次服务器文件备份：`/home/wzc/backups/etf-bridge-20261009/`。
代理旧镜像保留为 `quant-akshare-api:pre-etf-20261009`。
