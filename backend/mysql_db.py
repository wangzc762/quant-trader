"""MySQL 连接（复用现有 home 库，只读 + 同步写入）。"""
import os
import logging
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)

_pool = None


# 账本里的时间戳全是 MySQL 的 NOW() 写的，取的是**会话时区**。
# 服务器上那个 mysql 容器是共享基础设施（还服务着博客、相册），时区是
# 宿主机的 UTC，改它会动到别的应用；所以只在自己的连接上设。不设的话
# 「最后更新」会显示成 8 小时前 —— 看盘的人会以为数据停了。
MYSQL_TZ = os.getenv("MYSQL_TIME_ZONE", "+08:00")


def _get_conn():
    import pymysql
    return pymysql.connect(
        host    = os.getenv("MYSQL_HOST", "mysql"),
        port    = int(os.getenv("MYSQL_PORT", 3306)),
        user    = os.getenv("MYSQL_USER", "root"),
        password= os.getenv("MYSQL_PASSWORD", "root"),
        database= os.getenv("MYSQL_DATABASE", "home"),
        charset = "utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5,
        init_command=f"SET time_zone = '{MYSQL_TZ}'",
    )


@contextmanager
def get_conn():
    conn = _get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def is_available() -> bool:
    try:
        with get_conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception as e:
        logger.warning(f"MySQL 不可用: {e}")
        return False


# ── 读取现有持仓 ─────────────────────────────────────────────────

def get_holdings(module: Optional[str] = None,
                 strict: bool = False) -> list[dict]:
    """读取 holdings 表（含可选 module 过滤）。

    `strict=True` 时**查询失败必须抛异常**，不得返回空列表。

    为什么需要这个开关（真实生产事故）：
    老实现吞掉异常返回 `[]`，调用方无法区分「没有持仓」与「数据库连不上」。
    调度器用 `wzc`/`root` 两套凭据连同一个库，scheduler 那套 Access denied，
    于是 `get_holdings()` 返回空 → 价格同步直接返回 → 六次盘中任务
    全部被台账记成 `succeeded`。**「任务成功」不代表价格真的同步了。**

    默认 `strict=False` 保持既有调用方行为；调度/任务路径必须显式传 True。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                if module:
                    cur.execute(
                        "SELECT * FROM holdings WHERE module=%s ORDER BY module,stock_code",
                        (module,)
                    )
                else:
                    cur.execute("SELECT * FROM holdings ORDER BY module,stock_code")
                rows = cur.fetchall()
                return [_fix_decimal(r) for r in rows]
    except Exception as e:
        logger.error(f"读取 holdings 失败: {e}")
        if strict:
            raise
        return []


def get_modules() -> list[str]:
    """获取所有 module 分类。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT module FROM holdings ORDER BY module")
                return [r["module"] for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"获取 module 失败: {e}")
        return []


def get_transactions(module: Optional[str] = None, limit: int = 100) -> list[dict]:
    """读取交易记录。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                if module:
                    cur.execute(
                        "SELECT * FROM transactions WHERE module=%s ORDER BY purchase_date DESC LIMIT %s",
                        (module, limit)
                    )
                else:
                    cur.execute(
                        "SELECT * FROM transactions ORDER BY purchase_date DESC LIMIT %s",
                        (limit,)
                    )
                return [_fix_decimal(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"读取 transactions 失败: {e}")
        return []


def get_account_summary() -> Optional[dict]:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM account_summary ORDER BY id DESC LIMIT 1")
                row = cur.fetchone()
                return _fix_decimal(row) if row else None
    except Exception as e:
        logger.error(f"读取 account_summary 失败: {e}")
        return None


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def account_equity(summary: Optional[dict] = None,
                   holdings: Optional[list[dict]] = None) -> float:
    """实盘账户总资产 = 可用现金 + 持仓市值。

    为什么不用 `total_investment`：那是**净投入**（买入加、卖出减），不是总资产。
    2026-10-23 实测：total_investment=5893.06、available_cash=5582.36、持仓为空
    —— 真实的累计亏损 310.70（-5.27%）。旧代码把它当总资产去算单标的仓位上限
    和持仓权重，仓位上限就比真实资产大 5.3%；`total_profit_loss` 那列只统计
    **当前持仓**的浮盈浮亏（`recalc_account_summary` 用 SUM(cost_amount) 算的），
    空仓时必然是 0，于是展示层把「累计亏损 310 元」显示成「累计盈亏 0」。

    持仓市值优先用 holdings 行（`sync_holdings_prices` 会更新），拿不到再看
    summary 的 total_current_value 快照。
    """
    s = summary or {}
    cash = _num(s.get("available_cash"))
    if holdings is None:
        holdings = get_holdings() or []
    market_value = 0.0
    for h in holdings:
        amt = _num(h.get("current_amount"))
        if amt <= 0:
            amt = _num(h.get("count")) * _num(h.get("current_price"))
        market_value += amt
    if market_value <= 0 and holdings:
        market_value = _num(s.get("total_current_value"))
    return round(cash + market_value, 2)


def account_cumulative_pnl(summary: Optional[dict] = None,
                           holdings: Optional[list[dict]] = None) -> dict:
    """账户累计盈亏（含已实现）= 总资产 − 净投入。

    返回 {"total_assets", "total_investment", "pnl", "pnl_pct", "source"}。
    `source` 说明这个数是从哪来的，方便前端/日志区分口径。
    """
    s = summary or {}
    invested = _num(s.get("total_investment"))
    assets = account_equity(s, holdings)
    if invested > 0:
        pnl = round(assets - invested, 2)
        return {"total_assets": assets, "total_investment": round(invested, 2),
                "pnl": pnl, "pnl_pct": round(pnl / invested * 100, 4),
                "source": "现金+持仓市值-净投入"}
    # 净投入缺失（新账户/字段没填）：退回汇总表里的持仓浮盈
    pnl = round(_num(s.get("total_profit_loss")), 2)
    return {"total_assets": assets, "total_investment": 0.0,
            "pnl": pnl, "pnl_pct": round(_num(s.get("profit_pct")), 4),
            "source": "账户汇总表（净投入缺失）"}


# ── 同步持仓到 holdings（更新现价和盈亏）──────────────────────────

def sync_holdings_prices(updates: list[dict]):
    """
    updates: [{"stock_code": "512480", "module": "ETF",
               "current_price": 2.08, "current_amount": 835.2, "change_pct": 2.3}]
    """
    if not updates:
        return
    sql = """
        UPDATE holdings SET
            current_price   = %s,
            current_amount  = %s,
            change_pct      = %s,
            last_update     = NOW()
        WHERE stock_code = %s AND module = %s
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                for u in updates:
                    cur.execute(sql, (
                        u.get("current_price"),
                        u.get("current_amount"),
                        u.get("change_pct", 0),
                        u["stock_code"],
                        u["module"],
                    ))
        logger.info(f"MySQL holdings 价格同步完成，更新 {len(updates)} 条")
    except Exception as e:
        logger.error(f"同步价格失败: {e}")


def update_account_summary(total_cost: float, total_value: float):
    """价格同步后更新账户汇总：只更新市值和盈亏，不动可用资金。

    可用资金仅在买卖（adjust_cash_for_trade）和出入金时变化。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                profit = round(total_value - total_cost, 2)
                pct = round(profit / total_cost * 100, 4) if total_cost else 0
                cur.execute("""
                    UPDATE account_summary SET
                        total_current_value=%s, total_profit_loss=%s,
                        profit_pct=%s, update_time=NOW()
                    WHERE id=1
                """, (round(total_value, 2), profit, pct))
    except Exception as e:
        logger.error(f"更新 account_summary 失败: {e}")


def deposit_cash(amount: float):
    """入金：增加可用资金和累计入金。

    与买卖成交共享同一把账户行锁（账先行 FOR UPDATE），先锁后改，
    避免与并发出金/成交互相覆盖。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT available_cash FROM account_summary WHERE id=1 FOR UPDATE")
                row = cur.fetchone()
                if not row:
                    raise ValueError("账户汇总不存在，请先初始化实盘账户")
                cur.execute("""
                    UPDATE account_summary SET
                        available_cash = available_cash + %s,
                        total_investment = total_investment + %s,
                        update_time = NOW()
                    WHERE id=1
                """, (amount, amount))
        logger.info(f"入金成功：+{amount}")
    except Exception as e:
        logger.error(f"入金失败: {e}")
        raise


def withdraw_cash(amount: float):
    """出金：减少可用资金和累计入金。

    修复“先查后扣”竞态：出金与入金、成交在同一把账户行锁下串行，
    SELECT ... FOR UPDATE 之后余额不会再被并发成交/出金改写。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT available_cash FROM account_summary WHERE id=1 FOR UPDATE")
                row = cur.fetchone()
                cash = float(row["available_cash"] or 0) if row else 0
                if amount > cash:
                    raise ValueError(f"可用资金不足（当前 {cash:.2f}）")
                cur.execute("""
                    UPDATE account_summary SET
                        available_cash = available_cash - %s,
                        total_investment = total_investment - %s,
                        update_time = NOW()
                    WHERE id=1
                """, (amount, amount))
        logger.info(f"出金成功：-{amount}")
    except Exception as e:
        logger.error(f"出金失败: {e}")
        raise


def adjust_cash_for_trade(amount: float):
    """交易时调整可用资金：买入传负数，卖出传正数。

    已废弃：实盘成交请走 backend.engine.real_account（同事务原子写入）。
    本函数独立开一个事务，单独使用会破坏成交原子性，仅保留给旧调用方。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE account_summary SET
                        available_cash = available_cash + %s,
                        update_time = NOW()
                    WHERE id=1
                """, (amount,))
    except Exception as e:
        logger.error(f"调整可用资金失败: {e}")
        raise


def recalc_account_summary():
    """交易后重算持仓市值、成本、盈亏，保持账户汇总和 holdings 同步。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT
                        COALESCE(SUM(cost_amount), 0) AS total_cost,
                        COALESCE(SUM(current_amount), 0) AS total_value
                    FROM holdings
                """)
                row = cur.fetchone() or {}
                total_cost = float(row.get("total_cost") or 0)
                total_value = float(row.get("total_value") or 0)
                profit = round(total_value - total_cost, 2)
                pct = round(profit / total_cost * 100, 4) if total_cost else 0
                cur.execute("""
                    UPDATE account_summary SET
                        total_current_value=%s,
                        total_profit_loss=%s,
                        profit_pct=%s,
                        update_time=NOW()
                    WHERE id=1
                """, (round(total_value, 2), profit, pct))
    except Exception as e:
        logger.error(f"重算账户汇总失败: {e}")
        raise


def reset_real_account(cash: float):
    """清空当前持仓并校准账户现金。保留交易流水。"""
    cash = round(float(cash), 2)
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM holdings")
                cur.execute("DELETE FROM daily_profit_loss")
                cur.execute("""
                    UPDATE account_summary SET
                        total_investment=%s,
                        available_cash=%s,
                        total_current_value=0,
                        total_profit_loss=0,
                        profit_pct=0,
                        update_time=NOW()
                    WHERE id=1
                """, (cash, cash))
        logger.info("实盘账户已重置：cash=%s，holdings/daily_profit_loss 已清空", cash)
    except Exception as e:
        logger.error(f"重置实盘账户失败: {e}")
        raise


def get_daily_pnl(module: Optional[str] = None, days: int = 90) -> list[dict]:
    """获取每日盈亏历史（用于折线图）。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                if module:
                    cur.execute("""
                        SELECT record_date,
                               SUM(current_amount) as total_value,
                               SUM(cost_amount)    as total_cost,
                               SUM(profit_loss)    as total_pnl
                        FROM daily_profit_loss WHERE module=%s
                        GROUP BY record_date ORDER BY record_date DESC LIMIT %s
                    """, (module, days))
                else:
                    cur.execute("""
                        SELECT record_date,
                               SUM(current_amount) as total_value,
                               SUM(cost_amount)    as total_cost,
                               SUM(profit_loss)    as total_pnl
                        FROM daily_profit_loss
                        GROUP BY record_date ORDER BY record_date DESC LIMIT %s
                    """, (days,))
                rows = cur.fetchall()
                return [_fix_decimal(r) for r in reversed(rows)]
    except Exception as e:
        logger.error(f"读取 daily_profit_loss 失败: {e}")
        return []


# ── 账户权益日快照（单日亏损熔断的基准）────────────────────────────────────

EQUITY_TABLE = "account_equity_history"


def ensure_equity_table() -> bool:
    """建账户权益快照表（幂等）。

    为什么需要它：`daily_profit_loss` 只给**当前持仓**写行 —— 实盘空仓后
    一行也不写，于是「单日亏损熔断」永远拿不到当日基准（fail-open：该拦的
    时候不拦）。而账户权益 = 可用资金 + 持仓市值，空仓时依然有值，且它才是
    「今天亏了多少」的正确定义。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    CREATE TABLE IF NOT EXISTS {EQUITY_TABLE} (
                        record_date    DATE NOT NULL PRIMARY KEY,
                        total_assets   DECIMAL(18,2) NOT NULL DEFAULT 0,
                        available_cash DECIMAL(18,2) NOT NULL DEFAULT 0,
                        market_value   DECIMAL(18,2) NOT NULL DEFAULT 0,
                        holdings_count INT NOT NULL DEFAULT 0,
                        created_at     DATETIME DEFAULT CURRENT_TIMESTAMP
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
        return True
    except Exception as e:
        logger.error(f"创建账户权益表失败: {e}")
        return False


def upsert_daily_equity(total_assets: float, available_cash: float,
                        market_value: float, holdings_count: int = 0,
                        record_date: Optional[str] = None) -> bool:
    """写入当日账户权益快照（同一天重复调用会覆盖）。"""
    from datetime import date as _date
    day = record_date or _date.today().isoformat()
    try:
        if not ensure_equity_table():
            return False
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    INSERT INTO {EQUITY_TABLE}
                        (record_date, total_assets, available_cash, market_value,
                         holdings_count)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        total_assets=VALUES(total_assets),
                        available_cash=VALUES(available_cash),
                        market_value=VALUES(market_value),
                        holdings_count=VALUES(holdings_count)
                """, (day, round(float(total_assets), 2),
                      round(float(available_cash), 2),
                      round(float(market_value), 2), int(holdings_count)))
        return True
    except Exception as e:
        logger.error(f"写入账户权益快照失败: {e}")
        return False


def get_daily_equity(days: int = 2) -> list[dict]:
    """取最近 N 个交易日的账户权益快照（按日期升序）。

    `days` 是**行数**上限（与 `get_daily_pnl` 一致），调用方据此判断
    「是否有当日基准」，不要把它当成自然日窗口。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT record_date, total_assets, available_cash,
                           market_value, holdings_count
                    FROM {EQUITY_TABLE}
                    ORDER BY record_date DESC LIMIT %s
                """, (max(2, int(days)),))
                return [_fix_decimal(r) for r in reversed(cur.fetchall())]
    except Exception as e:
        # 表还没建（首次上线）时不该刷错误日志
        logger.debug(f"读取账户权益快照失败: {e}")
        return []


def get_daily_pnl_detail(days: int = 90) -> list[dict]:
    """获取每日盈亏明细（按股票分，不聚合），用于精确计算日盈亏。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT record_date, stock_code, current_amount, cost_amount, profit_loss
                    FROM daily_profit_loss
                    WHERE record_date >= DATE_SUB(CURDATE(), INTERVAL %s DAY)
                    ORDER BY record_date
                """, (days,))
                return [_fix_decimal(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"读取 daily_profit_loss 明细失败: {e}")
        return []


def build_daily_stats(detail: list[dict]) -> list[dict]:
    """把每日盈亏明细（逐股行）聚合为每日统计（纯函数，可单测）。

    日盈亏采用逐股对比：只比较相邻两日共同持有的标的，
    新买入标的取其当日 pnl，卖出标的不产生虚假涨跌。
    """
    from collections import defaultdict

    by_date: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in detail:
        d = str(r.get("record_date", ""))
        code = str(r.get("stock_code", ""))
        by_date[d][code] = {
            "value": float(r.get("current_amount") or 0),
            "cost":  float(r.get("cost_amount") or 0),
            "pnl":   float(r.get("profit_loss") or 0),
        }
    sorted_dates = sorted(by_date.keys())

    daily = []
    for i, date in enumerate(sorted_dates):
        stocks = by_date[date]
        total_value = sum(s["value"] for s in stocks.values())
        total_cost  = sum(s["cost"]  for s in stocks.values())
        total_pnl   = sum(s["pnl"]   for s in stocks.values())

        if i > 0:
            prev_stocks = by_date[sorted_dates[i - 1]]
            day_change = 0.0
            common_prev_value = 0.0
            for code, s in stocks.items():
                if code in prev_stocks:
                    day_change += s["value"] - prev_stocks[code]["value"]
                    common_prev_value += prev_stocks[code]["value"]
                else:
                    day_change += s["pnl"]
            day_change_pct = round(day_change / common_prev_value * 100, 2) if common_prev_value else 0
        else:
            day_change = total_pnl
            day_change_pct = round(total_pnl / total_cost * 100, 2) if total_cost else 0

        daily.append({
            "date":        date,
            "total_value": round(total_value, 2),
            "total_cost":  round(total_cost, 2),
            "day_pnl":     round(day_change, 2),
            "day_pnl_pct": day_change_pct,
            "cum_pnl":     round(total_pnl, 2),
            "cum_pnl_pct": round(total_pnl / total_cost * 100, 2) if total_cost else 0,
        })
    return daily


def get_prev_day_prices() -> dict:
    """返回每只持仓最近一个交易日的收盘价 {stock_code: price}。

    用于计算今日盈亏（当前价 vs 上一交易日收盘价）。
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT d.stock_code, d.current_price
                    FROM daily_profit_loss d
                    INNER JOIN (
                        SELECT stock_code, MAX(record_date) AS max_date
                        FROM daily_profit_loss
                        WHERE record_date < CURDATE()
                        GROUP BY stock_code
                    ) latest ON d.stock_code = latest.stock_code
                              AND d.record_date = latest.max_date
                """)
                return {str(r["stock_code"]).zfill(6): float(r["current_price"])
                        for r in cur.fetchall() if r.get("current_price")}
    except Exception as e:
        logger.error(f"查询前日收盘价失败: {e}")
        return {}


def get_existing_pnl_dates() -> set:
    """返回 {(stock_code, date_str)} 已存在的组合。"""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT stock_code, record_date FROM daily_profit_loss")
                return {(str(r["stock_code"]), str(r["record_date"])[:10]) for r in cur.fetchall()}
    except Exception as e:
        logger.error(f"查询已有日期失败: {e}")
        return set()


def get_all_pnl_stocks() -> dict:
    """返回历史出现过的所有股票及其日期范围和成本信息。
    对于仍在 holdings 中的股票，last_date 延伸到今天。
    """
    import datetime as _dt
    today = str(_dt.date.today())
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                # 当前持仓的代码集合
                cur.execute("SELECT stock_code, stock_name, module, avg_cost, count, cost_amount FROM holdings")
                current_holdings = {str(h["stock_code"]): _fix_decimal(h) for h in cur.fetchall()}

                # 从 daily_profit_loss 获取历史记录
                cur.execute("""
                    SELECT d.stock_code, d.stock_name, d.module,
                           MIN(d.record_date) as first_date,
                           MAX(d.record_date) as last_date,
                           AVG(d.cost_price)  as cost_price,
                           MAX(d.holdings_count) as count,
                           MAX(d.cost_amount) as cost_amount
                    FROM daily_profit_loss d
                    GROUP BY d.stock_code, d.stock_name, d.module
                """)
                result = {}
                for r in cur.fetchall():
                    r2 = _fix_decimal(r)
                    code = str(r2["stock_code"])
                    # 如果还在持仓中，last_date 延伸到今天
                    if code in current_holdings:
                        r2["last_date"] = today
                        h = current_holdings[code]
                        r2["cost_price"]  = h.get("avg_cost")
                        r2["count"]       = h.get("count")
                        r2["cost_amount"] = h.get("cost_amount")
                    result[code] = r2

                # holdings 里有但从未出现在 daily_profit_loss 的
                for code, h in current_holdings.items():
                    if code not in result:
                        result[code] = {
                            "stock_code": code,
                            "stock_name": h.get("stock_name",""),
                            "module":     h.get("module",""),
                            "first_date": "2026-04-14",
                            "last_date":  today,
                            "cost_price": h.get("avg_cost"),
                            "count":      h.get("count"),
                            "cost_amount":h.get("cost_amount"),
                        }
                return result
    except Exception as e:
        logger.error(f"查询历史股票失败: {e}")
        return {}


def upsert_daily_pnl(records: list[dict]):
    """批量插入/更新 daily_profit_loss。"""
    if not records:
        return
    sql = """
        INSERT INTO daily_profit_loss
            (record_date, module, stock_code, stock_name, holdings_count,
             cost_price, current_price, cost_amount, current_amount,
             profit_loss, profit_loss_pct, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
        ON DUPLICATE KEY UPDATE
            current_price=VALUES(current_price),
            current_amount=VALUES(current_amount),
            profit_loss=VALUES(profit_loss),
            profit_loss_pct=VALUES(profit_loss_pct),
            update_time=NOW()
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                for r in records:
                    cur.execute(sql, (
                        r["record_date"], r["module"], r["stock_code"],
                        r.get("stock_name",""), r.get("holdings_count"),
                        r.get("cost_price"), r.get("current_price"),
                        r.get("cost_amount"), r.get("current_amount"),
                        r.get("profit_loss"), r.get("profit_loss_pct"),
                    ))
        logger.info(f"upsert daily_profit_loss: {len(records)} 条")
    except Exception as e:
        logger.error(f"写入 daily_profit_loss 失败: {e}")


def _fix_decimal(row: dict) -> dict:
    """把 Decimal 转成 float，date 转 str。"""
    from decimal import Decimal
    import datetime
    result = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            result[k] = float(v)
        elif isinstance(v, (datetime.date, datetime.datetime)):
            result[k] = str(v)
        else:
            result[k] = v
    return result
