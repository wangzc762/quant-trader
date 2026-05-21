"""FastAPI 路由。"""
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend import storage, ws as wsm
from backend.config import get_config, reload_config
from backend.engine.portfolio import get_portfolio
from backend.scheduler import trigger_now

logger = logging.getLogger(__name__)
router = APIRouter()


# ── Portfolio ─────────────────────────────────────────────────────────────────

@router.get("/portfolio")
async def portfolio():
    return get_portfolio().model_dump(mode="json")


@router.get("/nav")
async def nav(days: int = 90):
    return storage.list_nav(days)


# ── Signals ───────────────────────────────────────────────────────────────────

@router.get("/signals")
async def signals(limit: int = 100, stock_code: Optional[str] = None, mode: Optional[str] = None):
    return storage.list_signals(limit, stock_code, mode)


# ── Orders ────────────────────────────────────────────────────────────────────

@router.get("/orders")
async def orders(limit: int = 200, date: Optional[str] = None):
    return storage.list_orders(limit, date)


# ── Control ───────────────────────────────────────────────────────────────────

@router.post("/analyze")
async def analyze_now(mode: str = "sim"):
    """手动触发一次分析。mode=sim 分析 watchlist，mode=real 分析实盘持仓。"""
    trigger_now(mode=mode)
    return {"message": f"[{mode}] 分析任务已启动"}


@router.post("/screen")
async def screen_now(mode: str = "sim"):
    """手动触发一次选股。"""
    import threading
    from backend.engine.screener import run_screening
    from backend.engine.progress import start_task, update_step, finish_task
    def _run():
        try:
            start_task("screen", "analyzing", mode, 1, "扫描全市场...")
            update_step("全市场选股", "running", "拉取全市场行情...")
            result = run_screening(mode=mode)
            update_step("全市场选股", "done", f"选出 {len(result)} 只", f"+{len(result)} 只")
            finish_task(f"选股完成，{len(result)} 只候选")
        except Exception as e:
            logger.error(f"手动选股失败: {e}")
    threading.Thread(target=_run, daemon=True).start()
    return {"message": "选股任务已启动"}


# ── 进度查询 ───────────────────────────────────────────────────────────────────

@router.get("/progress")
async def get_progress():
    from backend.engine.progress import get_current, get_history
    return {"current": get_current(), "history": get_history()}


# ── 价格查询 ───────────────────────────────────────────────────────────────────

@router.get("/price/{code}")
async def get_price(code: str):
    """查询单只股票实时价格（新浪→腾讯→BaoStock 降级）。"""
    from backend.data.feed import get_batch_prices
    pure = code.split(".")[0]
    prices = get_batch_prices([pure])
    price = prices.get(pure)
    if price is None:
        raise HTTPException(404, f"获取 {code} 价格失败")
    return {"code": code, "price": price}


# ── 手动交易 ───────────────────────────────────────────────────────────────────

class TradeRequest(BaseModel):
    code:     str
    quantity: int
    price:    Optional[float] = None   # 买入时可指定价格，None 则用市价
    mode:     str = "sim"              # sim | real


@router.post("/trade/buy")
async def trade_buy(body: TradeRequest):
    """手动买入。sim 模式走纸上交易，real 模式更新 MySQL。"""
    if body.quantity <= 0:
        raise HTTPException(400, "数量必须大于 0")
    price = body.price
    if price is None:
        from backend.data.feed import get_batch_prices
        pure = body.code.split(".")[0]
        prices = get_batch_prices([pure])
        price = prices.get(pure)
        if not price:
            raise HTTPException(400, "获取现价失败，请手动填写价格")

    if body.mode == "sim":
        from backend import storage
        from backend.engine.paper import PaperEngine
        from backend.models import Action
        sig_id = storage.save_signal({
            "stock_code": body.code, "action": "买入",
            "confidence": 1.0, "risk_score": 0.5,
            "reasoning": "手动买入", "passed_risk": True,
        })
        paper = PaperEngine()
        result = paper.place_order(sig_id, body.code, Action.BUY, body.quantity)
        return {"mode": "sim", "result": result}
    else:
        # 实盘：更新 MySQL holdings + 记录 transactions
        return await _real_buy(body.code, body.quantity, price)


@router.post("/trade/sell")
async def trade_sell(body: TradeRequest):
    """手动卖出。"""
    if body.quantity <= 0:
        raise HTTPException(400, "数量必须大于 0")

    if body.mode == "sim":
        from backend import storage
        from backend.engine.paper import PaperEngine
        from backend.models import Action
        # 检查可卖数量
        pos = next((p for p in storage.list_positions() if p["stock_code"] == body.code), None)
        if not pos or pos["available"] < body.quantity:
            raise HTTPException(400, f"可卖数量不足（可卖 {pos['available'] if pos else 0} 股）")
        sig_id = storage.save_signal({
            "stock_code": body.code, "action": "卖出",
            "confidence": 1.0, "risk_score": 0.5,
            "reasoning": "手动卖出", "passed_risk": True,
        })
        paper = PaperEngine()
        result = paper.place_order(sig_id, body.code, Action.SELL, body.quantity)
        return {"mode": "sim", "result": result}
    else:
        price = body.price
        if not price:
            from backend.data.feed import get_batch_prices
            pure = body.code.split(".")[0]
            prices = get_batch_prices([pure])
            price = prices.get(pure)
        return await _real_sell(body.code, body.quantity, price or 0)


async def _real_buy(code: str, quantity: int, price: float) -> dict:
    """实盘买入：更新 MySQL holdings 和 transactions。"""
    from backend.mysql_db import get_conn
    import datetime
    amount = round(price * quantity, 2)
    today  = datetime.date.today().isoformat()
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                # 查是否已有持仓
                cur.execute("SELECT * FROM holdings WHERE stock_code=%s LIMIT 1", (code,))
                row = cur.fetchone()
                if row:
                    # 更新均价和数量
                    old_qty  = row["count"] or 0
                    old_cost = float(row["avg_cost"] or 0)
                    new_qty  = old_qty + quantity
                    new_cost = round((old_cost * old_qty + price * quantity) / new_qty, 4)
                    cur.execute("""UPDATE holdings SET count=%s, avg_cost=%s,
                        cost_amount=ROUND(%s*%s,2), last_update=NOW()
                        WHERE stock_code=%s""",
                        (new_qty, new_cost, new_cost, new_qty, code))
                else:
                    cur.execute("""INSERT INTO holdings
                        (module,stock_code,stock_name,count,avg_cost,cost_amount,current_price,current_amount)
                        VALUES('手动','%s','%s',%s,%s,%s,%s,%s)""" % (
                        code, code, quantity, price, amount, price, amount))
                # 记录交易
                cur.execute("""INSERT INTO transactions
                    (purchase_date,module,trans_type,stock_code,stock_name,amount,price,quantity)
                    VALUES(%s,'手动','buy',%s,%s,%s,%s,%s)""",
                    (today, code, code, amount, price, quantity))
        return {"mode":"real","status":"filled","code":code,"quantity":quantity,"price":price,"amount":amount}
    except Exception as e:
        raise HTTPException(500, str(e))


async def _real_sell(code: str, quantity: int, price: float) -> dict:
    """实盘卖出：减少 MySQL holdings 数量。"""
    from backend.mysql_db import get_conn
    import datetime
    amount = round(price * quantity, 2)
    today  = datetime.date.today().isoformat()
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count FROM holdings WHERE stock_code=%s LIMIT 1", (code,))
                row = cur.fetchone()
                if not row or (row["count"] or 0) < quantity:
                    raise HTTPException(400, f"持仓不足（当前 {row['count'] if row else 0} 股）")
                new_qty = (row["count"] or 0) - quantity
                if new_qty == 0:
                    cur.execute("DELETE FROM holdings WHERE stock_code=%s", (code,))
                else:
                    cur.execute("UPDATE holdings SET count=%s, cost_amount=ROUND(avg_cost*%s,2), last_update=NOW() WHERE stock_code=%s",
                        (new_qty, new_qty, code))
                cur.execute("""INSERT INTO transactions
                    (purchase_date,module,trans_type,stock_code,stock_name,amount,price,quantity)
                    VALUES(%s,'手动','sell',%s,%s,%s,%s,%s)""",
                    (today, code, code, amount, price, quantity))
        return {"mode":"real","status":"filled","code":code,"quantity":quantity,"price":price,"amount":amount}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/screening")
async def get_screening(mode: Optional[str] = None):
    """获取最近一次选股结果。mode=sim|real 过滤。"""
    from backend.engine.screener import get_latest_screening
    return get_latest_screening(mode)


# ── Settings ──────────────────────────────────────────────────────────────────

@router.get("/settings")
async def get_settings():
    from backend.config import get_watchlist, INSTRUMENT_TYPES
    cfg = get_config()
    return {
        "watchlist": get_watchlist(),
        "instrument_types": INSTRUMENT_TYPES,
        "llm": {k: v for k, v in cfg["llm"].items() if k != "base_url" or v},
        "risk": cfg["risk"],
        "schedule": cfg["schedule"],
        "account": cfg["account"],
        "matching": cfg["matching"],
        "screening": cfg.get("screening", {}),
        "sim":  cfg.get("sim",  {"auto_analyze": True,  "auto_screen": True}),
        "real": cfg.get("real", {"auto_analyze": False, "auto_screen": False}),
    }


class ModeConfig(BaseModel):
    mode: str                    # "sim" | "real"
    auto_analyze: Optional[bool] = None
    auto_screen:  Optional[bool] = None


@router.put("/settings/mode-config")
async def update_mode_config(body: ModeConfig):
    import yaml
    from pathlib import Path
    if body.mode not in ("sim", "real"):
        raise HTTPException(400, "mode 必须为 sim 或 real")
    cfg_path = Path(__file__).parent.parent.parent / "config" / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg.setdefault(body.mode, {})
    if body.auto_analyze is not None:
        cfg[body.mode]["auto_analyze"] = body.auto_analyze
    if body.auto_screen is not None:
        cfg[body.mode]["auto_screen"] = body.auto_screen
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
    reload_config()
    return {"message": f"{body.mode} 模式配置已更新"}


class WatchItem(BaseModel):
    code: str
    name: str
    type: str


class WatchlistUpdate(BaseModel):
    watchlist: list[WatchItem]


@router.put("/settings/watchlist")
async def update_watchlist(body: WatchlistUpdate):
    import yaml
    from pathlib import Path
    cfg_path = Path(__file__).parent.parent.parent / "config" / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["watchlist"] = [w.model_dump() for w in body.watchlist]
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
    reload_config()
    return {"message": "监控列表已更新", "count": len(body.watchlist)}


class LLMUpdate(BaseModel):
    provider: str
    deep_model: str
    quick_model: str
    base_url: Optional[str] = None


@router.put("/settings/llm")
async def update_llm(body: LLMUpdate):
    import yaml
    from pathlib import Path
    cfg_path = Path(__file__).parent.parent.parent / "config" / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["llm"].update(body.model_dump(exclude_none=True))
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
    reload_config()
    return {"message": "LLM 配置已更新"}


class RiskUpdate(BaseModel):
    max_position_pct: Optional[float] = None
    max_stocks: Optional[int] = None
    min_confidence: Optional[float] = None
    max_daily_loss_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None


@router.put("/settings/risk")
async def update_risk(body: RiskUpdate):
    import yaml
    from pathlib import Path
    cfg_path = Path(__file__).parent.parent.parent / "config" / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    cfg["risk"].update(updates)
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
    reload_config()
    return {"message": "风控参数已更新"}


class ScreeningUpdate(BaseModel):
    enabled: Optional[bool] = None
    top_n: Optional[int] = None
    min_amount: Optional[float] = None
    min_volume_ratio: Optional[float] = None
    max_pct_chg: Optional[float] = None
    min_pct_chg: Optional[float] = None
    exclude_st: Optional[bool] = None
    instrument_types: Optional[list[str]] = None


@router.put("/settings/screening")
async def update_screening(body: ScreeningUpdate):
    import yaml
    from pathlib import Path
    cfg_path = Path(__file__).parent.parent.parent / "config" / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    cfg.setdefault("screening", {}).update(updates)
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
    reload_config()
    return {"message": "选股配置已更新"}


# ── MySQL 持仓 ────────────────────────────────────────────────────────────────

@router.get("/mysql/holdings")
async def mysql_holdings(module: Optional[str] = None):
    from backend.mysql_db import get_holdings, is_available
    if not is_available():
        raise HTTPException(503, "MySQL 不可用")
    return get_holdings(module)


@router.get("/mysql/modules")
async def mysql_modules():
    from backend.mysql_db import get_modules
    return get_modules()


@router.get("/mysql/transactions")
async def mysql_transactions(module: Optional[str] = None, limit: int = 100):
    from backend.mysql_db import get_transactions
    return get_transactions(module, limit)


@router.get("/mysql/summary")
async def mysql_summary():
    from backend.mysql_db import get_account_summary
    return get_account_summary()


@router.get("/mysql/daily-pnl")
async def mysql_daily_pnl(days: int = 90):
    """实盘每日总市值历史，用于净值曲线。"""
    from backend.mysql_db import get_daily_pnl
    return get_daily_pnl(days=days)


@router.get("/mysql/real-portfolio")
async def mysql_real_portfolio():
    """实盘完整组合数据（汇总 + 持仓明细）。"""
    from backend.mysql_db import get_account_summary, get_holdings
    summary  = get_account_summary() or {}
    holdings = get_holdings()
    total_cost  = summary.get("total_investment", 0)
    total_value = summary.get("total_current_value", 0)
    profit      = summary.get("total_profit_loss", 0)
    profit_pct  = summary.get("profit_pct", 0)
    return {
        "total_cost":    total_cost,
        "total_value":   total_value,
        "profit":        profit,
        "profit_pct":    profit_pct / 100,   # 统一用小数
        "updated_at":    summary.get("update_time", ""),
        "holdings":      holdings,
    }


@router.post("/mysql/fill-history")
async def mysql_fill_history():
    """触发历史价格补全任务。"""
    import threading
    from backend.engine.price_sync import fill_missing_history
    def _run():
        try:
            fill_missing_history()
        except Exception as e:
            logger.error(f"历史补全失败: {e}", exc_info=True)
    threading.Thread(target=_run, daemon=True).start()
    return {"message": "历史价格补全任务已启动，预计需要 1-3 分钟"}


@router.post("/mysql/sync-prices")
async def mysql_sync_prices():
    """同步实盘持仓现价（AkShare 失败自动降级到 BaoStock）。"""
    import threading
    from backend.engine.price_sync import sync_realtime_prices
    threading.Thread(target=sync_realtime_prices, daemon=True).start()
    return {"message": "价格同步任务已启动"}


# ── AkTools 兼容接口（供 personal-web Java 后端拉取实时价格）────────────────────

# 缓存上次成功的行情数据，供东方财富不通时返回
_market_cache: list = []
_market_cache_ts: float = 0.0


@router.get("/public/fund_etf_category_sina")
async def fund_etf_category_sina(symbol: str = "ETF基金"):
    """
    AkTools 兼容接口：返回全市场实时行情（JSON 数组，中文列名）。
    personal-web Java 后端通过此接口更新 MySQL 持仓价格。
    降级顺序：东方财富 HTTP → 新浪/腾讯（持仓精准拉取）→ 缓存
    """
    import time
    global _market_cache, _market_cache_ts

    # 缓存有效期 60 秒
    if _market_cache and (time.time() - _market_cache_ts < 60):
        return _market_cache

    # 1. 东方财富全市场
    result = await _fetch_market_data_em()
    if result:
        _market_cache = result
        _market_cache_ts = time.time()
        return result

    # 2. 新浪/腾讯：读 MySQL 持仓代码，精准拉取（全时段可用）
    result = await _fetch_holdings_prices_sina()
    if result:
        _market_cache = result
        _market_cache_ts = time.time()
        logger.info(f"AkTools 兼容接口：新浪财经降级，返回 {len(result)} 条持仓价格")
        return result

    # 3. 返回上次缓存
    if _market_cache:
        logger.info("行情接口降级：返回缓存数据")
        return _market_cache

    return []   # 返回空列表而不是 503，Java 端会继续重试


async def _fetch_market_data_em() -> list:
    """东方财富 HTTP 拉取全市场行情，返回 AkShare 格式的列表。"""
    import requests
    import asyncio

    urls = [
        "http://push2.eastmoney.com/api/qt/clist/get",
        "http://14.push2.eastmoney.com/api/qt/clist/get",
    ]
    base_params = {
        "pn": "1", "pz": "5000", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        # A 股 + ETF + 可转债（全市场）
        "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
        "fields": "f12,f14,f2,f3,f6,f10,f9,f23,f20,f17",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://quote.eastmoney.com/",
    }

    def _do_fetch():
        for url in urls:
            try:
                all_diff = []
                page = 1
                while page <= 20:
                    r = requests.get(url, params={**base_params, "pn": str(page)},
                                     headers=headers, timeout=12)
                    r.raise_for_status()
                    data = r.json().get("data") or {}
                    diff = data.get("diff", [])
                    if not diff:
                        break
                    all_diff.extend(diff)
                    if len(all_diff) >= int(data.get("total", 0)):
                        break
                    page += 1
                if all_diff:
                    rows = []
                    for item in all_diff:
                        def _v(x):
                            return None if x in ("-", None) else x
                        rows.append({
                            "代码":      item.get("f12", ""),
                            "名称":      item.get("f14", ""),
                            "最新价":    _v(item.get("f2")),
                            "涨跌幅":    _v(item.get("f3")),
                            "今开":      _v(item.get("f17")),
                            "成交额":    _v(item.get("f6")),
                            "量比":      _v(item.get("f10")),
                            "市盈率-动态": _v(item.get("f9")),
                            "市净率":    _v(item.get("f23")),
                            "总市值":    _v(item.get("f20")),
                        })
                    logger.info(f"AkTools 兼容接口：东方财富返回 {len(rows)} 条行情")
                    return rows
            except Exception as e:
                logger.warning(f"东方财富 {url} 失败: {e}")
        return []

    # 在线程池执行阻塞 IO
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _do_fetch)


async def _fetch_holdings_prices_sina() -> list:
    """
    从 MySQL 读取持仓代码，用新浪/腾讯逐批拉取价格，返回 AkShare 格式列表。
    适用于全时段（交易时段返回实时价，非交易时段返回最近收盘价）。
    """
    import asyncio
    import requests
    import re

    def _do_fetch():
        try:
            from backend.mysql_db import get_holdings
            from backend.data.feed import _make_sina_code
            holdings = get_holdings()
            if not holdings:
                return []

            codes = list({str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")})
            if not codes:
                return []

            # 新浪批量查询
            sina_codes = ",".join(_make_sina_code(c) for c in codes)
            r = requests.get(
                f"https://hq.sinajs.cn/list={sina_codes}",
                headers={"Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0"},
                timeout=10,
            )

            # 构建 {code: {name, price, open}} 映射
            price_map = {}
            for line in r.text.splitlines():
                m = re.match(r'var hq_str_\w+(\d{6})="([^"]*)"', line)
                if not m:
                    continue
                code = m.group(1)
                fields = m.group(2).split(",")
                if len(fields) >= 4 and fields[3]:
                    price_map[code] = {
                        "名称": fields[0],
                        "今开": _safe_float(fields[1]),
                        "最新价": _safe_float(fields[3]),
                    }

            result = []
            for code in codes:
                info = price_map.get(code)
                if info and info.get("最新价"):
                    result.append({
                        "代码": code,
                        "名称": info["名称"],
                        "最新价": info["最新价"],
                        "今开": info["今开"],
                        "涨跌幅": None,
                        "成交额": None,
                        "量比": None,
                        "市盈率-动态": None,
                        "市净率": None,
                        "总市值": None,
                    })
            return result
        except Exception as e:
            logger.warning(f"新浪财经持仓价格拉取失败: {e}")
            return []

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _do_fetch)


def _safe_float(v):
    try:
        return float(v) if v else None
    except Exception:
        return None


# ── 代码自动识别 ──────────────────────────────────────────────────────────────

_BROAD_ETF = {
    '510300','510500','510050','512010','159919','159915',
    '159949','159922','159920','588000','588080','159673',
    '510180','512880','159901','510810','510760',
}

@router.get("/detect/{code}")
async def detect_code(code: str):
    """自动识别代码类型，并尝试查询名称。"""
    code = code.strip()
    itype = _detect_type(code)
    name  = await _lookup_name(code, itype)
    return {"code": code, "type": itype, "name": name}


def _detect_type(code: str) -> str:
    c = code.strip().upper()
    if c.endswith(".HK"):
        return "hk"
    pure = c.split(".")[0]
    if not pure.isdigit() or len(pure) != 6:
        return "stock"
    if pure[:2] in ("11", "12"):
        return "bond_convert"
    if pure[:2] in ("50", "51", "52", "15", "16", "18", "58"):
        return "etf_broad" if pure in _BROAD_ETF else "etf_sector"
    return "stock"


async def _lookup_name(code: str, itype: str) -> str:
    """用新浪财经查询股票名称，失败返回空字符串。"""
    try:
        from backend.data.feed import get_stock_name
        pure = code.split(".")[0]
        name = get_stock_name(pure)
        return name if name != pure else ""
    except Exception:
        pass
    return ""


# ── API Key 管理 ──────────────────────────────────────────────────────────────

class ApiKeyUpdate(BaseModel):
    provider: str
    api_key: str


@router.get("/settings/apikeys")
async def get_api_keys():
    """返回各厂商 API key（已配置的打码显示）。"""
    from backend.db import get_db
    import os
    providers = ["deepseek", "kimi", "minimax", "qwen", "siliconflow",
                 "openrouter", "openai", "anthropic"]
    env_map = {
        "deepseek":    "DEEPSEEK_API_KEY",
        "kimi":        "MOONSHOT_API_KEY",
        "minimax":     "MINIMAX_API_KEY",
        "qwen":        "DASHSCOPE_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "openrouter":  "OPENROUTER_API_KEY",
        "openai":      "OPENAI_API_KEY",
        "anthropic":   "ANTHROPIC_API_KEY",
    }
    result = {}
    db = get_db()
    db_keys = {}
    if db:
        doc = db["api_keys"].find_one({}, {"_id": 0})
        db_keys = doc or {}

    for p in providers:
        # DB 优先，其次 env
        key = db_keys.get(p) or os.getenv(env_map.get(p, ""), "")
        result[p] = _mask(key)
    return result


@router.put("/settings/apikeys")
async def update_api_key(body: ApiKeyUpdate):
    """保存 API key 到 MongoDB（优先于 .env）。"""
    from backend.db import get_db
    import os
    db = get_db()
    if db is None:
        raise HTTPException(503, "MongoDB 不可用，无法保存")
    db["api_keys"].update_one({}, {"$set": {body.provider: body.api_key}}, upsert=True)
    # 同时写入当前进程环境变量，立即生效
    env_map = {
        "deepseek":    "DEEPSEEK_API_KEY",
        "kimi":        "MOONSHOT_API_KEY",
        "minimax":     "MINIMAX_API_KEY",
        "qwen":        "DASHSCOPE_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "openrouter":  "OPENROUTER_API_KEY",
        "openai":      "OPENAI_API_KEY",
        "anthropic":   "ANTHROPIC_API_KEY",
    }
    if body.provider in env_map:
        os.environ[env_map[body.provider]] = body.api_key
    return {"message": f"{body.provider} API Key 已保存"}


def _mask(key: str) -> str:
    if not key or len(key) < 8:
        return ""
    return key[:4] + "****" + key[-4:]


# ── 邮件配置 ──────────────────────────────────────────────────────────────────

class EmailConfig(BaseModel):
    enabled:   bool
    sender:    str
    password:  str
    receiver:  str
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465


@router.get("/settings/email")
async def get_email_config():
    """获取邮件推送配置（授权码脱敏）。"""
    cfg = get_config().get("email", {})
    return {
        "enabled":   cfg.get("enabled", False),
        "sender":    cfg.get("sender", ""),
        "password":  _mask(cfg.get("password", "")),
        "receiver":  cfg.get("receiver", ""),
        "smtp_host": cfg.get("smtp_host", "smtp.qq.com"),
        "smtp_port": cfg.get("smtp_port", 465),
    }


@router.put("/settings/email")
async def update_email_config(body: EmailConfig):
    """保存邮件推送配置。"""
    import yaml, os
    cfg_path = os.path.join(os.path.dirname(__file__), "../../config/config.yaml")
    cfg_path = os.path.normpath(cfg_path)
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["email"] = {
        "enabled":   body.enabled,
        "sender":    body.sender,
        "password":  body.password,
        "receiver":  body.receiver,
        "smtp_host": body.smtp_host,
        "smtp_port": body.smtp_port,
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False, sort_keys=False)
    # 刷新内存中的配置
    from backend.config import reload_config
    reload_config()
    return {"message": "邮件配置已保存"}


@router.post("/email/test")
async def send_test_email():
    """发送一封测试邮件验证配置是否正确。"""
    from backend.engine.email_sender import is_enabled, _smtp_send, _wrap
    from backend.config import get_config
    if not is_enabled():
        raise HTTPException(400, "邮件推送未启用或配置不完整")
    c = get_config()["email"]
    test_body = """
    <div style="text-align:center;padding:40px">
      <div style="font-size:48px">✅</div>
      <h2 style="color:#27ae60">测试邮件发送成功！</h2>
      <p style="color:#666">您的邮件配置正确，AI量化日报将在每次分析完成后自动发送到此邮箱。</p>
    </div>"""
    try:
        _smtp_send(
            sender=c["sender"], password=c["password"], receiver=c["receiver"],
            subject="【AI量化】邮件推送测试", html=_wrap(test_body, "测试", "现在"),
            host=c.get("smtp_host","smtp.qq.com"), port=int(c.get("smtp_port",465)),
        )
    except Exception as e:
        raise HTTPException(500, f"发送失败: {e}")
    return {"message": f"测试邮件已发送到 {c['receiver']}"}
