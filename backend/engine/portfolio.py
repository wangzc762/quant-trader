"""持仓与净值管理。"""
import logging
from datetime import date

from backend import storage
from backend.feed import get_batch_prices, get_batch_quotes
from backend.models import Portfolio, Position, NavRecord

logger = logging.getLogger(__name__)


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
    for p in positions_raw:
        code_key = p["stock_code"].split(".")[0]
        q = quotes.get(code_key, {})
        cur_price = q.get("price", p["cost_price"]) if q else p["cost_price"]
        stock_name = q.get("name", "") if q else ""
        mv = cur_price * p["quantity"]
        profit = (cur_price - p["cost_price"]) * p["quantity"]
        profit_pct = (cur_price - p["cost_price"]) / p["cost_price"] if p["cost_price"] else 0
        market_value += mv
        positions.append(Position(
            stock_code=p["stock_code"],
            stock_name=stock_name,
            quantity=p["quantity"],
            available=p["available"],
            cost_price=p["cost_price"],
            current_price=cur_price,
            market_value=round(mv, 2),
            profit=round(profit, 2),
            profit_pct=round(profit_pct, 4),
            buy_date=p.get("buy_date"),
        ))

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
    )


def record_daily_nav():
    """盘后记录当日净值（由 scheduler 调用）。"""
    portfolio = get_portfolio()
    initial = portfolio.initial_cash
    nav = portfolio.total_assets / initial if initial else 1.0

    nav_records = storage.list_nav(1)
    yesterday_total = nav_records[0]["total_assets"] if nav_records else initial
    daily_return = (portfolio.total_assets - yesterday_total) / yesterday_total if yesterday_total else 0

    today = date.today().isoformat()
    storage.save_nav(today, round(nav, 6), round(portfolio.total_assets, 2), round(daily_return, 6))
    logger.info(f"净值记录完成: {today} NAV={nav:.4f} 总资产={portfolio.total_assets:.2f}")
