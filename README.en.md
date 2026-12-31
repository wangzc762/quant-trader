[简体中文](README.md) | English

# Quant Trader

A personal A-share quantitative trading assistant terminal. Every day before the market opens, it automatically scans the market for stocks, runs technical factor scoring, calls LLMs for multi-angle analysis, then filters through risk control and an ML judge, and finally gives you a "Today's To-Do" decision list.

**It does not connect to a brokerage and will never place orders for you.** Real-money mode only records the trades you filled manually into MySQL for bookkeeping. Every "buy / sell" suggestion has to be executed by you in your broker's app. Simulation mode is a complete paper-trading matching engine.

> This is a self-use tool, not investment advice. Factor scores and LLM analysis can both be wrong — the project's own IC analysis shows that only 2 of the 8 technical factors have positive predictive power, and Aroon is even a contrarian indicator. Please treat it as "an assistant that does your homework for you", not as a basis for decisions.

---

## Features

| Page | Purpose |
|---|---|
| **Overview** | Today's to-do (buy / sell / alert / blocked, click to see the decision rationale), assets and today's P&L, equity curve |
| **Holdings** | Simulated / real-money position details; click to expand the daily candlestick chart with cost line and your actual buy/sell points; real mode includes **reconciliation** |
| **Market** | Candlesticks + 8-factor scores and rationale for any symbol |
| **Signals** | Signals from past AI analyses, grouped by batch; expand to see final decision, screening rationale, candlesticks, raw AI output |
| **Screening** | Market-wide scan results and selection rationale |
| **Trade** | Manual orders (simulated matching / real-money bookkeeping) |
| **Statistics** | Returns, win rate, drawdown, etc. |
| **Backtest** | Run historical backtests with current factor weights, including per-trade fills and factor snapshots |
| **Strategy** | Factor weight tuning, parameter grid search, **IC factor effectiveness analysis**, one-click apply to screening |
| **Logs** | Full console output of every analysis, with live incremental tailing |
| **Settings** | Symbol universe, screening / risk parameters, LLM and API keys, email push, **market data source health**, **local K-line inventory** |

### Analysis pipeline

```
Pre-market 09:00
  ├─ Market-wide scan → turnover / volume ratio / price change / ST filters → candidate pool
  ├─ 8-factor scoring (Bollinger · EMA · KDJ+MACD · RSI/StochRSI · ARBR · Aroon · RSRS · main capital flow)
  ├─ Deep analysis (TradingAgents-CN multi-agent: market / news / fundamentals / social media; auto-trimmed for ETFs)
  ├─ ML judge (LightGBM, 14 features) vetoes low-win-rate buys
  ├─ Risk control (position cap / max holdings / confidence threshold / daily circuit breaker / stop-loss & take-profit)
  └─ Today's to-do + daily email report

Intraday, every 5 min   price sync + stop-loss / take-profit monitoring + price alerts
Post-market 16:10        settlement, write daily P&L, backfill K-line inventory
```

---

## Architecture

```
┌────────────┐   :8090   ┌──────────────┐  :8888  ┌─────────────────┐
│  Browser   │ ────────▶ │ nginx (front)│ ──────▶ │ FastAPI (back)   │
└────────────┘           │ Vue 3+ECharts│         │ APScheduler      │
                         └──────────────┘         └────────┬────────┘
                                                           │
        ┌──────────────────────┬─────────────────┬─────────┴──────────┐
        ▼                      ▼                 ▼                    ▼
  ┌───────────┐        ┌─────────────┐   ┌────────────┐   ┌────────────────┐
  │  SQLite   │        │   MySQL     │   │  MongoDB   │   │ akshare-api    │
  │  Sim acct │        │ Real ledger │   │ Config/log │   │ :8079 proxy    │
  │data/quant │        │ home DB     │   │ K-line/BT  │   │ rate limit +   │
  └───────────┘        └─────────────┘   └────────────┘   │ cache + breaker│
                                                          └───────┬────────┘
                                                                  ▼
                                                    Eastmoney / Sina (AkShare)
                                                    BaoStock (fallback)
                        ┌──────────────────┐
                        │ TradingAgents-CN │  Multi-agent AI analysis (external repo, mounted into container)
                        └──────────────────┘
```

### Where the data lives

| Storage | Contents |
|---|---|
| **SQLite** `data/quant.db` | Simulated account: positions, orders, signals, equity curve |
| **MySQL** `home` database | Real-money bookkeeping: `holdings` `transactions` `account_summary` `daily_profit_loss` |
| **MongoDB** `quant_trader` | `user_config` configuration · `api_keys` · `daily_bars` K-lines · `screening_results` · `backtest_results` · `factor_ic_results` · `strategy_configs` · `price_alerts` · `analysis_log_runs`/`_chunks` |

---

## Deployment

The recommended way is **WSL Docker mode**: one command brings up the frontend, backend, market-data proxy, MySQL and MongoDB.
For other startup modes (production server / minimal / local development), see [STARTUP.md](STARTUP.md).

### 1. Prepare configuration

```bash
cp .env.example .env              # fill in LLM API keys and database connections
cp config.yaml.example config.yaml  # symbol universe, risk and schedule parameters
```

You must fill in **at least one** LLM key in `.env` (`DEEPSEEK_API_KEY`, etc.), otherwise AI analysis is unavailable. Other features (screening, factor scoring, backtesting, K-lines) do not depend on an LLM.

`TRADING_AGENTS_PATH` points to your local clone of [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN). If it is not configured, deep analysis is degraded while other features keep working.

### 2. Start

```bash
docker compose -f docker-compose.wsl.yml up -d --build
```

For older Docker versions, use `docker-compose` (with a hyphen).

| Service | Address | Notes |
|---|---|---|
| Frontend | http://localhost:8090 | |
| Backend | http://localhost:8888 | API docs at `/docs` |
| Market-data proxy | http://localhost:8079 | `/status` shows circuit-breaker state |
| MySQL | localhost:3306 | root / root, database `home` |
| MongoDB | localhost:27017 | root / example |

### 3. First use

1. Open the **Settings** page, fill in the LLM API key, and adjust the symbol universe and risk parameters.
2. Click **Settings → Local K-line Inventory → Warm up K-line inventory** to pull the full historical daily bars for your watchlist and positions in one go.
   (Afterwards, screening / analysis / backtesting mostly stop fetching K-lines from the network; 7 symbols × 3 years is about 1 MB.)
3. Go back to **Overview** and click "⚡ Quick Check" (a single LLM call, returns in seconds) or "◉ Deep Analysis" (multi-agent, slower).

### Common commands

```bash
# Status / logs
docker compose -f docker-compose.wsl.yml ps
docker logs -f quant-backend-wsl

# Frontend changes require a rebuild (the backend uses watchfiles hot reload, so just wait a few seconds after editing)
docker compose -f docker-compose.wsl.yml up -d --build --force-recreate quant-frontend

# Run tests
docker exec quant-backend-wsl python -m unittest discover backend/tests
docker exec -w /app quant-akshare-api python -m unittest test_breaker
```

---

## Market data

All market-data requests go through the `akshare-api` proxy container; business code never talks to data sources directly. The proxy does four things:

- **Rate limiting**: at least 400 ms between two upstream requests
- **Caching**: K-lines 1 hour / real-time quotes 2 minutes / news 30 minutes
- **Circuit breaker with backoff**: after 3 consecutive failures, stop requesting upstream; the cooldown starts at 30 seconds and grows exponentially up to 15 minutes. When the cooldown ends, a single probe tests the endpoint. Breakers are per endpoint — in practice Eastmoney's stock and ETF endpoints get blocked independently, and a shared breaker would take down a recovered endpoint along with a blocked one.
- **Automatic source failover**: a tripped breaker does not mean no data. Eastmoney, Sina, Tencent and Tonghuashun are independent upstreams, and one being blocked does not affect the others, so requests fail over in order so that analysis can finish:

| Data | Source chain |
|---|---|
| Stock K-lines | Eastmoney → Sina → Tencent → BaoStock |
| ETF K-lines | Eastmoney → Sina → BaoStock |
| Capital flow | Local indicator store → Eastmoney → Tonghuashun |

When rate-limited, a status bar appears at the top. "Market Data Source Health" on the Settings page shows **which provider each data type is actually using right now**, and failover sources are highlighted in amber.

Two protections while a failover is active:

- **No database writes**: different sources use different forward-adjusted bases, and mixing them leaves seams in the price series. K-lines fetched from a fallback source are used in memory and discarded afterwards; the local store stays single-source. Only when the primary source has been down for more than 10 days does a whole segment switch sources, and the switch is refused if the new source's historical depth is less than 90% of the old one (otherwise three years of ETF history would become a few months, leaving backtests with no data).
- **Methodology is disclosed**: Tonghuashun capital flow uses an all-order basis, while Eastmoney uses a main-fund basis (extra-large + large orders only) — they are not the same metric. When a fallback source is used, the factor rationale states the source and does not silently vote with the same thresholds.

Historical daily bars are stored in MongoDB `daily_bars`; reads prefer the database and only fill in missing days. Ex-rights and ex-dividend events cause forward-adjusted prices to be recalculated for the whole history; the 5-day overlap left by incremental fetches is used for validation, and the series is rebuilt on any mismatch.

Capital flow and chip distribution are stored in `daily_metrics` (batched by trading day; one call per day returns the whole market, and only 100+ symbols — watchlist / positions / K-line inventory / ETF constituents — are kept). The main-fund net ratio is computed from the extra-large, large, medium and small order components, and is adopted only after two checks:

- **Buy-side total == sell-side total** (every trade is recorded once on each side; each side equals the full-day turnover)
- **Turnover matches the local K-line store** (measured deviation 0.03%; if above 10%, the whole row is discarded)

This is not formalism — the upstream `net_mf_amount` field was found by this reconciliation to contradict its own components, even in sign (ICBC components −165 million vs. the field +973 million); it is now discarded and no longer used.

---

## Directory structure

```
backend/
  api/routes.py        67 REST endpoints
  engine/
    screener.py        Market-wide stock screening
    qbot_strategies.py 8-factor scoring + K-line fetching
    bar_store.py       K-line persistence (read DB first / incremental fill / cross-source protection)
    analyst.py         AI analysis (deep multi-agent / fast single call)
    umpire.py          ML trading judge (LightGBM)
    risk.py            Risk-control rules
    paper.py           Simulated matching
    backtest.py        Backtest engine
    factor_ic.py       Factor effectiveness IC/RankIC/ICIR/layering
    reconcile.py       Reconciliation of real-money transactions and positions
    price_alerts.py    Price alerts
  scheduler.py         Pre-market / intraday / post-market scheduled jobs
  tests/               56 unit tests
akshare-api/           Market-data proxy (rate limit / cache / circuit breaker), with 8 circuit-breaker tests
frontend/src/
  views/               12 pages
  components/charts/   KlineChart / NavChart / PieChart / RealChart
  composables/         useEscClose
```

---

## Notes

- **Real-money data is entered entirely by hand**, with no brokerage integration. One wrong share count throws off cost basis, P&L and the buy/sell markers on the K-line chart — the **Reconciliation** panel at the bottom of the Holdings page checks whether transactions and positions are self-consistent, and only reports problems rather than editing data automatically.
- **Don't look only at the total factor score.** The IC analysis on the Strategy page tells you which factors actually have predictive power on your symbol universe; when there are fewer than 8 symbols, "set weights by IC recommendation" is disabled because results on such a sample are basically noise.
- **Backtests fill at the next day's opening price**, avoiding the look-ahead bias of matching at the same day's close; however, they still exclude market impact and slippage, so results are optimistic.
- Deep analysis takes several minutes per symbol (limited by LLM concurrency), while a quick check takes seconds. Do not edit backend files while an analysis is running — hot reload will kill the running task.
