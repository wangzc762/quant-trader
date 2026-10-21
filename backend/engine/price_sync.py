"""
盘中价格同步（每5分钟，无AI）：
- 用 AkShare 拉取持仓实时价格
- 更新 MySQL holdings / account_summary
- 记录今日 daily_profit_loss（仅盘后写入）
历史价格补全：
- 扫描 daily_profit_loss 缺失的 (stock_code, record_date)
- 用 AkShare 历史 K 线回填
"""
import logging
from datetime import date, datetime, timedelta
from typing import Optional

logger = logging.getLogger(__name__)


# ── 盘中实时同步 ──────────────────────────────────────────────────

def sync_realtime_prices():
    """拉取所有 MySQL 持仓的实时价格并回写（优先 AkShare，失败则用 BaoStock 估算）。

    两条不能静默的线：
    1. 一只都取不到报价时**必须抛异常**。老实现会带着空 `updates` 继续走
       `update_account_summary(0, 0)`，把市值写成 0、盈亏写成「亏掉全部成本」，
       而任务照样 succeeded —— 行情源抖一下，账户页和单日亏损熔断就都被污染。
    2. 部分取不到时保留上一次已知市值（`current_amount`），并 warning 点名标的，
       否则账户汇总会凭空缩水。
    """
    from backend.mysql_db import (
        get_holdings, sync_holdings_prices, update_account_summary
    )

    holdings = get_holdings()
    if not holdings:
        update_account_summary(0.0, 0.0)
        return

    codes = [str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")]
    quotes = _get_quotes_with_fallback(codes)

    updates = []
    name_fixes = []  # [(code, name)] 需要修正名称的持仓
    missing = []     # 取不到报价的持仓
    total_cost = total_value = 0.0

    for h in holdings:
        code = str(h["stock_code"]).zfill(6)
        total_cost += float(h.get("cost_amount") or 0)
        q = quotes.get(code)
        price = (q or {}).get("price")
        if price is None:
            missing.append(code)
            # 保留上一次已知市值，避免「取不到价」被当成「跌到 0」
            total_value += float(h.get("current_amount") or 0)
            continue
        cnt   = h.get("count") or 0
        cost  = float(h.get("avg_cost") or 0)
        value = round(price * cnt, 2)
        chg   = round((price - cost) / cost * 100, 4) if cost else 0
        updates.append({
            "stock_code":    h["stock_code"],
            "module":        h["module"],
            "current_price": price,
            "current_amount":value,
            "change_pct":   chg,
        })
        total_value += value
        # 检查名称是否需要修正
        api_name = q.get("name", "")
        db_name = h.get("stock_name", "")
        if api_name and (not db_name or db_name == h["stock_code"]):
            name_fixes.append((h["stock_code"], api_name))

    if holdings and not updates:
        raise RuntimeError(
            f"行情源没有返回任何持仓的报价（共 {len(holdings)} 只），"
            "本次不更新账户汇总，避免把市值写成 0")

    sync_holdings_prices(updates)

    # 自动修正空/错名称
    if name_fixes:
        _fix_stock_names(name_fixes)
    update_account_summary(total_cost, total_value)
    if missing:
        logger.warning("[价格同步] %d/%d 只持仓取不到报价，市值沿用上次已知值：%s",
                       len(missing), len(holdings), "、".join(missing[:6]))
    logger.info(f"实时价格同步完成：{len(updates)} 条，总市值={total_value:.2f}")

    # 同步完价格后立即写入当日盈亏快照
    try:
        record_today_pnl()
    except Exception as e:
        logger.warning(f"同步后写当日盈亏失败（不影响价格同步）: {e}")


# ── 盘后写今日 daily_profit_loss ──────────────────────────────────

def record_today_pnl():
    """收盘后把今日价格写入 daily_profit_loss（每个交易日执行一次）。"""
    from backend.mysql_db import get_holdings, upsert_daily_pnl

    today = date.today().isoformat()
    holdings = get_holdings()
    records = []
    for h in holdings:
        if not h.get("current_price"):
            continue
        records.append({
            "record_date":    today,
            "module":         h["module"],
            "stock_code":     str(h["stock_code"]),
            "stock_name":     h.get("stock_name", ""),
            "holdings_count": h.get("count"),
            "cost_price":     h.get("avg_cost"),
            "current_price":  h.get("current_price"),
            "cost_amount":    h.get("cost_amount"),
            "current_amount": h.get("current_amount"),
            "profit_loss":    round((h.get("current_amount") or 0) - (h.get("cost_amount") or 0), 2),
            "profit_loss_pct":h.get("change_pct"),
        })
    if records:
        upsert_daily_pnl(records)
        logger.info(f"今日盈亏记录写入完成：{len(records)} 条")

    # 无论有没有持仓都写一条账户权益快照。
    # daily_profit_loss 只覆盖「当前持仓」，空仓时一行都没有 —— 单日亏损熔断
    # 因此拿不到当日基准（fail-open）。权益 = 可用资金 + 持仓市值，空仓也有值。
    try:
        _record_equity_snapshot(len(holdings))
    except Exception as e:
        logger.warning(f"写账户权益快照失败（不影响盈亏记录）: {e}")


def _record_equity_snapshot(holdings_count: int) -> None:
    """把「现金 + 市值」记成当日权益，供单日亏损熔断使用。"""
    from backend.mysql_db import get_account_summary, upsert_daily_equity

    summary = get_account_summary() or {}
    available_cash = float(summary.get("available_cash") or 0)
    market_value = float(summary.get("total_current_value") or 0)
    total_assets = available_cash + market_value
    if upsert_daily_equity(total_assets=total_assets,
                           available_cash=available_cash,
                           market_value=market_value,
                           holdings_count=holdings_count):
        logger.info("账户权益快照已写入：总资产=%.2f（现金 %.2f + 市值 %.2f，持仓 %d 只）",
                    total_assets, available_cash, market_value, holdings_count)


# ── 历史价格补全 ──────────────────────────────────────────────────

def fill_missing_history():
    """扫描 daily_profit_loss，用 AkShare 回填所有缺失的 (stock_code, record_date)。"""
    from backend.mysql_db import get_existing_pnl_dates, upsert_daily_pnl, get_holdings

    # 获取当前持仓中的股票（以及历史上出现过的）
    from backend.mysql_db import get_all_pnl_stocks
    stocks = get_all_pnl_stocks()          # {code: (first_date, last_date, cost_price)}
    if not stocks:
        logger.warning("无历史记录可补全")
        return

    existing = get_existing_pnl_dates()    # {(code, date_str): True}

    to_insert = []
    for code, info in stocks.items():
        first  = _parse_date(info["first_date"])
        last   = min(_parse_date(info["last_date"]), date.today())
        cost   = info["cost_price"]
        count  = info.get("count")
        module = info.get("module", "")
        name   = info.get("stock_name", "")

        hist = _fetch_etf_history(code, first, last)
        if hist is None:
            continue

        cur = first
        while cur <= last:
            ds = cur.isoformat()
            if ds not in hist:
                cur += timedelta(days=1)
                continue  # 非交易日
            if (code, ds) in existing:
                cur += timedelta(days=1)
                continue  # 已有记录

            price = hist[ds]
            value = round(price * count, 2) if count else None
            pnl   = round(value - (info.get("cost_amount") or 0), 2) if value else None
            pnl_p = round((price - cost) / cost * 100, 4) if cost else None

            to_insert.append({
                "record_date":    ds,
                "module":         module,
                "stock_code":     code,
                "stock_name":     name,
                "holdings_count": count,
                "cost_price":     cost,
                "current_price":  price,
                "cost_amount":    info.get("cost_amount"),
                "current_amount": value,
                "profit_loss":    pnl,
                "profit_loss_pct":pnl_p,
            })
            cur += timedelta(days=1)

    if to_insert:
        upsert_daily_pnl(to_insert)
        logger.info(f"历史价格补全完成：插入 {len(to_insert)} 条")
    else:
        logger.info("历史价格已全部完整，无需补全")


# ── 私有辅助 ──────────────────────────────────────────────────────

def _get_quotes_with_fallback(codes: list[str]) -> dict:
    """优先返回 {code: {"price": float, "name": str}}，降级时 name 为空。"""
    try:
        from backend.feed import get_batch_quotes
        quotes = get_batch_quotes(codes)
        if quotes:
            return quotes
    except Exception:
        pass
    prices = _get_prices_with_fallback(codes)
    return {c: {"price": p, "name": ""} for c, p in prices.items()}


def _get_prices_with_fallback(codes: list[str]) -> dict:
    """优先用 AkShare，失败则用 BaoStock 取最近一日收盘价。"""
    try:
        from backend.feed import get_batch_prices
        prices = get_batch_prices(codes)
        if prices:
            return prices
    except Exception as e:
        logger.warning(f"AkShare 实时价格失败，改用 BaoStock: {e}")

    # BaoStock 备用
    result = {}
    today = date.today().isoformat()
    try:
        # 复用全局会话（login 要 30+ 秒，不能反复登录/登出）
        from backend.engine.baostock_session import query_k_data
        for code in codes:
            prefix = "sh" if code.startswith(("5","6","9")) else "sz"
            rows, fields = query_k_data(
                f"{prefix}.{code}", today, today,
                fields="date,close", adjustflag="3")
            if rows:
                try:
                    result[code] = float(rows[-1][fields.index("close")])
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"BaoStock 备用也失败: {e}")
    return result


def _fetch_etf_history(code: str, start: date, end: date) -> Optional[dict]:
    """用 BaoStock 获取历史日收盘价，返回 {date_str: close_price}。"""
    import time
    # BaoStock 代码格式：sh.510050 / sz.159915
    prefix = "sh" if code.startswith(("5", "6", "9")) else "sz"
    bs_code = f"{prefix}.{code}"
    try:
        from backend.engine.baostock_session import query_k_data
        rows, fields = query_k_data(
            bs_code, start.isoformat(), end.isoformat(),
            fields="date,close", adjustflag="3")
        if not rows:
            return None
        di, ci = fields.index("date"), fields.index("close")
        result = {}
        for row in rows:
            try:
                result[str(row[di])[:10]] = float(row[ci])
            except Exception:
                pass
        return result if result else None
    except Exception as e:
        logger.warning(f"获取 {code} 历史数据失败: {e}")
        return None


def _fix_stock_names(fixes: list[tuple]):
    """批量修正 holdings 和 daily_profit_loss 中的 stock_name。"""
    try:
        from backend.mysql_db import get_conn
        with get_conn() as conn:
            with conn.cursor() as cur:
                for code, name in fixes:
                    cur.execute("UPDATE holdings SET stock_name=%s WHERE stock_code=%s", (name, code))
                    cur.execute("UPDATE daily_profit_loss SET stock_name=%s WHERE stock_code=%s", (name, code))
        logger.info(f"自动修正 {len(fixes)} 只持仓名称")
    except Exception as e:
        logger.warning(f"修正持仓名称失败: {e}")


def _parse_date(s: str) -> date:
    return date.fromisoformat(str(s)[:10])
