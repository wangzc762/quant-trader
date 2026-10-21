"""持仓与净值管理。"""
import logging
from datetime import date

from backend import storage
from backend.feed import get_batch_prices, get_batch_quotes
from backend.models import Portfolio, Position, NavRecord

logger = logging.getLogger(__name__)


def _last_settled_close(code: str) -> float | None:
    """上一交易日定稿收盘价（现价取不到时的次优估算）。"""
    try:
        from backend.engine import bar_store
        bars = bar_store.load_bars(code)
        if bars is not None and len(bars):
            return float(bars["close"].iloc[-1])
    except Exception as e:
        logger.debug("读 %s 的历史收盘价失败: %s", code, e)
    return None


def get_portfolio() -> Portfolio:
    account = storage.get_account()
    if not account:
        from backend.config import get_config
        initial = get_config()["account"]["initial_cash"]
        storage.init_account(initial)
        account = storage.get_account()

    cash = account["cash"]
    initial = account["initial_cash"]

    positions_raw = storage.list_positions()
    codes = [p["stock_code"] for p in positions_raw]
    quotes = get_batch_quotes(codes) if codes else {}

    positions = []
    market_value = 0.0
    stale: list[str] = []
    unpriced: list[str] = []
    for p in positions_raw:
        code_key = p["stock_code"].split(".")[0]
        q = quotes.get(code_key, {})
        price = q.get("price") if q else None
        source = "quote"
        if not price:
            # 不能直接退回成本价：那会让浮盈恒为 0，看上去「刚好不赚不亏」。
            # 先用上一交易日定稿收盘价，连它都没有才退回成本价（并登记为不可信）。
            price = _last_settled_close(code_key)
            source = "stale_close" if price else "cost"
            stale.append(code_key)
            if not price:
                unpriced.append(code_key)
                price = p["cost_price"]
        stock_name = q.get("name", "") if q else ""
        mv = price * p["quantity"]
        profit = (price - p["cost_price"]) * p["quantity"]
        profit_pct = (price - p["cost_price"]) / p["cost_price"] if p["cost_price"] else 0
        market_value += mv
        positions.append(Position(
            stock_code=p["stock_code"],
            stock_name=stock_name,
            quantity=p["quantity"],
            available=p["available"],
            cost_price=p["cost_price"],
            current_price=price,
            market_value=round(mv, 2),
            profit=round(profit, 2),
            profit_pct=round(profit_pct, 4),
            buy_date=p.get("buy_date"),
            price_source=source,
        ))
    if stale:
        logger.warning("持仓现价不全：%d/%d 只用了估算价（%s），浮盈不是实时值",
                       len(stale), len(positions), "、".join(stale[:5]))

    total_assets = cash + market_value
    total_profit = total_assets - initial
    total_profit_pct = total_profit / initial if initial else 0

    nav_records = storage.list_nav(2)
    if len(nav_records) >= 2:
        yesterday_total = nav_records[-2]["total_assets"]
    elif len(nav_records) == 1:
        yesterday_total = nav_records[0]["total_assets"]
    else:
        yesterday_total = initial

    daily_profit = total_assets - yesterday_total
    daily_profit_pct = daily_profit / yesterday_total if yesterday_total else 0

    return Portfolio(
        initial_cash=initial,
        cash=round(cash, 2),
        market_value=round(market_value, 2),
        total_assets=round(total_assets, 2),
        total_profit=round(total_profit, 2),
        total_profit_pct=round(total_profit_pct, 4),
        daily_profit=round(daily_profit, 2),
        daily_profit_pct=round(daily_profit_pct, 4),
        positions=positions,
        stale_prices=stale,
        unpriced=unpriced,
    )


def record_daily_nav():
    """盘后记录当日净值（由 scheduler 调用）。"""
    portfolio = get_portfolio()
    if portfolio.unpriced:
        # 用成本价顶出来的总资产会把当日净值写错，而且写进去就再也改不回来
        # （后面 daily_return 都以它为基准）。宁可不写，让结算阶段失败报警。
        raise RuntimeError(
            f"当日净值未记录：{len(portfolio.unpriced)} 只持仓既没有实时价也没有历史收盘价"
            f"（{'、'.join(portfolio.unpriced[:5])}），用成本价代替会把净值写错")
    initial = portfolio.initial_cash
    nav = portfolio.total_assets / initial if initial else 1.0

    nav_records = storage.list_nav(1)
    yesterday_total = nav_records[0]["total_assets"] if nav_records else initial
    daily_return = (portfolio.total_assets - yesterday_total) / yesterday_total if yesterday_total else 0

    today = date.today().isoformat()
    storage.save_nav(today, round(nav, 6), round(portfolio.total_assets, 2), round(daily_return, 6))
    if portfolio.stale_prices:
        logger.warning("净值记录用了估算价（%s），当日净值标的是估算值", "、".join(portfolio.stale_prices[:5]))
    logger.info(f"净值记录完成: {today} NAV={nav:.4f} 总资产={portfolio.total_assets:.2f}")
