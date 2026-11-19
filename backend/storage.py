import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Optional

# 默认仍是生产库；`QUANT_DB_PATH` 只给「在临时库上演练一次真实路径」和测试用。
# 有它才能在不碰生产数据的前提下验证「第一次真实成交会不会炸」。
DB_PATH = Path(os.getenv("QUANT_DB_PATH")
               or (Path(__file__).parent.parent / "data" / "quant.db"))
DB_PATH.parent.mkdir(exist_ok=True)


@contextmanager
def get_conn():
    global _SCHEMA_READY
    conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        # 第一次连接就把表建好：以前只有 main.py 启动时调 init_db()，于是
        # 「库文件是新的/路径被指到空文件」时所有读表操作都报 no such table。
        # 盘前流程里那句 `读取当前可用资金失败: no such table: account` 就是
        # 被 WARNING 吞掉的现场，紧接着 list_positions 才把整轮打崩。
        if not _SCHEMA_READY:
            _apply_schema(conn)
            _SCHEMA_READY = True
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_SCHEMA_READY = False


def _apply_schema(conn):
    """建表 + 补列。幂等，可重复调用。"""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS signals (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            stock_code  TEXT NOT NULL,
            action      TEXT NOT NULL,
            target_price REAL,
            confidence  REAL NOT NULL,
            risk_score  REAL NOT NULL,
            reasoning   TEXT,
            passed_risk INTEGER DEFAULT 0,
            reject_reason TEXT,
            candidate_name TEXT,
            candidate_type TEXT,
            candidate_score REAL,
            candidate_price REAL,
            candidate_reason TEXT,
            candidate_detail TEXT,
            candidate_amount REAL,
            candidate_quantity INTEGER,
            candidate_weight_pct REAL,
            available_cash REAL,
            final_amount REAL,
            final_quantity INTEGER,
            decision_stage TEXT,
            decision_status TEXT,
            decision_reason TEXT,
            umpire      TEXT,
            batch       TEXT,
            mode        TEXT DEFAULT 'sim',
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id   INTEGER,
            stock_code  TEXT NOT NULL,
            action      TEXT NOT NULL,
            price       REAL NOT NULL,
            quantity    INTEGER NOT NULL,
            amount      REAL NOT NULL,
            commission  REAL NOT NULL,
            stamp_duty  REAL NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',
            created_at  TEXT NOT NULL,
            filled_at   TEXT,
            reject_reason TEXT,
            FOREIGN KEY(signal_id) REFERENCES signals(id)
        );

        CREATE TABLE IF NOT EXISTS positions (
            stock_code  TEXT PRIMARY KEY,
            quantity    INTEGER NOT NULL,
            available   INTEGER NOT NULL,
            cost_price  REAL NOT NULL,
            buy_date    TEXT,
            updated_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS nav_records (
            date        TEXT PRIMARY KEY,
            nav         REAL NOT NULL,
            total_assets REAL NOT NULL,
            daily_return REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS account (
            id          INTEGER PRIMARY KEY CHECK(id=1),
            cash        REAL NOT NULL,
            initial_cash REAL NOT NULL,
            updated_at  TEXT NOT NULL
        );
        """)
    _ensure_signal_columns(conn)
    _ensure_order_columns(conn)


def init_db():
    global _SCHEMA_READY
    with get_conn() as conn:
        _apply_schema(conn)
    _SCHEMA_READY = True


# ── Account ──────────────────────────────────────────────────────────────────

def init_account(initial_cash: float):
    with get_conn() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO account(id, cash, initial_cash, updated_at)
            VALUES(1, ?, ?, ?)
        """, (initial_cash, initial_cash, _now()))


def _default_initial_cash() -> float:
    """配置里的初始资金；配置取不到就按 100 万（与 config.yaml 一致）。"""
    try:
        from backend.config import get_config
        return float(get_config()["account"]["initial_cash"])
    except Exception:
        return 1_000_000.0


def get_account() -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        if row:
            return dict(row)
    # 只会发生在 `main.py` 启动初始化之前（例如 scheduler 进程先起、或换了新库）：
    # 这里补一次初始化，避免调用方撞 KeyError('initial_cash')。
    init_account(_default_initial_cash())
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        return dict(row) if row else {}


def update_cash(cash: float):
    with get_conn() as conn:
        conn.execute("UPDATE account SET cash=?, updated_at=? WHERE id=1",
                     (cash, _now()))


# ── Signals ───────────────────────────────────────────────────────────────────

def save_signal(s: dict) -> int:
    with get_conn() as conn:
        cur = conn.execute("""
            INSERT INTO signals(stock_code,action,target_price,confidence,
                                risk_score,reasoning,passed_risk,reject_reason,
                                instrument_type,
                                candidate_name,candidate_type,candidate_score,candidate_price,
                                candidate_reason,candidate_detail,candidate_amount,
                                candidate_quantity,candidate_weight_pct,available_cash,
                                holding_cost,holding_quantity,holding_pnl_pct,
                                holding_weight_pct,holding_name,
                                final_amount,final_quantity,decision_stage,decision_status,
                                decision_reason,umpire,batch,mode,analysis_kind,
                                decision_source,
                                raw_action,raw_confidence,market_context,
                                created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (s["stock_code"], s["action"], s.get("target_price"),
              s["confidence"], s["risk_score"], s.get("reasoning"),
              int(s.get("passed_risk", False)), s.get("reject_reason"),
              s.get("instrument_type"),
              s.get("candidate_name"), s.get("candidate_type"), s.get("candidate_score"),
              s.get("candidate_price"), s.get("candidate_reason"),
              _json_or_none(s.get("candidate_detail")), s.get("candidate_amount"),
              s.get("candidate_quantity"), s.get("candidate_weight_pct"),
              s.get("available_cash"),
              s.get("holding_cost"), s.get("holding_quantity"),
              s.get("holding_pnl_pct"), s.get("holding_weight_pct"),
              s.get("holding_name"),
              s.get("final_amount"), s.get("final_quantity"),
              s.get("decision_stage"), s.get("decision_status"), s.get("decision_reason"),
              _json_or_none(s.get("umpire")), s.get("batch"), s.get("mode", "sim"),
              s.get("analysis_kind"), s.get("decision_source"),
              s.get("raw_action"), s.get("raw_confidence"),
              _bool_or_none(s.get("market_context")), _now()))
        return cur.lastrowid


def update_signal_execution(signal_id: int, status: str,
                            reason: Optional[str] = None) -> None:
    """记录「这条信号到底有没有成交」。

    `passed_risk=True` 只代表风控放行，不代表成交：涨停、资金不足、可卖数量
    为零都会被撮合层拒掉（`PaperEngine.place_order` 返回 rejected）。原来调度
    器不看返回值，台账和邮件照旧显示「买入」，看起来像已经买了。
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE signals SET exec_status=?, exec_reason=? WHERE id=?",
            (status, reason, signal_id))



def list_signals(limit: int = 100, stock_code: Optional[str] = None,
                 mode: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        conditions, params = [], []
        if stock_code:
            conditions.append("stock_code=?"); params.append(stock_code)
        if mode:
            conditions.append("mode=?"); params.append(mode)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        rows = conn.execute(
            f"SELECT * FROM signals {where} ORDER BY id DESC LIMIT ?",
            params).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            for json_field in ("candidate_detail", "umpire"):
                raw = item.get(json_field)
                if isinstance(raw, str) and raw:
                    try:
                        item[json_field] = json.loads(raw)
                    except Exception:
                        pass
            result.append(item)
        return result


# ── Orders ────────────────────────────────────────────────────────────────────

def save_order(o: dict) -> int:
    with get_conn() as conn:
        cur = conn.execute("""
            INSERT INTO orders(signal_id,stock_code,action,price,quantity,amount,
                               commission,stamp_duty,status,realized_pnl,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, (o.get("signal_id"), o["stock_code"], o["action"], o["price"],
              o["quantity"], o["amount"], o["commission"], o["stamp_duty"],
              o.get("status", "pending"), o.get("realized_pnl"), _now()))
        return cur.lastrowid


def update_order_status(order_id: int, status: str, reject_reason: str = None):
    with get_conn() as conn:
        if status == "filled":
            conn.execute("""UPDATE orders SET status=?, filled_at=? WHERE id=?""",
                         (status, _now(), order_id))
        else:
            conn.execute("""UPDATE orders SET status=?, reject_reason=? WHERE id=?""",
                         (status, reject_reason, order_id))


def list_orders(limit: int = 200, date_str: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        if date_str:
            rows = conn.execute(
                "SELECT * FROM orders WHERE created_at LIKE ? ORDER BY id DESC LIMIT ?",
                (f"{date_str}%", limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


# ── Positions ─────────────────────────────────────────────────────────────────

def upsert_position(stock_code: str, quantity: int, available: int,
                    cost_price: float, buy_date: str):
    with get_conn() as conn:
        if quantity == 0:
            conn.execute("DELETE FROM positions WHERE stock_code=?", (stock_code,))
        else:
            conn.execute("""
                INSERT INTO positions(stock_code,quantity,available,cost_price,buy_date,updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(stock_code) DO UPDATE SET
                    quantity=excluded.quantity,
                    available=excluded.available,
                    cost_price=excluded.cost_price,
                    buy_date=excluded.buy_date,
                    updated_at=excluded.updated_at
            """, (stock_code, quantity, available, cost_price, buy_date, _now()))


def list_positions() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM positions").fetchall()
        return [dict(r) for r in rows]


# ── NAV ───────────────────────────────────────────────────────────────────────

def save_nav(date_str: str, nav: float, total_assets: float, daily_return: float):
    with get_conn() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO nav_records(date,nav,total_assets,daily_return)
            VALUES(?,?,?,?)
        """, (date_str, nav, total_assets, daily_return))


def list_nav(days: int = 90) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM nav_records ORDER BY date DESC LIMIT ?", (days,)).fetchall()
        return [dict(r) for r in reversed(rows)]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _bool_or_none(value):
    """三态布尔落库：True→1、False→0、其余（含 None）→NULL。

    `signals.market_context` 用得到：NULL 表示「不知道」（分析失败或历史行），
    不能与「明确没给档位」（0）混为一谈。SQLite 没有布尔类型，落 0/1 即可。
    """
    if value is None:
        return None
    return 1 if value else 0


def _ensure_signal_columns(conn):
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
    columns = {
        "mode": "TEXT DEFAULT 'sim'",
        # 标的类型（stock / etf_broad / etf_strategy / etf_sector / bond_convert）。
        # 风控的「防御档只放行宽基/策略 ETF」例外就靠它判断，但它原来只活在内存里：
        # `save_signal` 的 INSERT 没有这一列，台账/API/复盘读回来永远是 NULL，
        # 事后无法回答「这条买入信号当时按什么类型判的」。
        "instrument_type": "TEXT",
        "candidate_name": "TEXT",
        "candidate_type": "TEXT",
        "candidate_score": "REAL",
        "candidate_price": "REAL",
        "candidate_reason": "TEXT",
        "candidate_detail": "TEXT",
        "candidate_amount": "REAL",
        "candidate_quantity": "INTEGER",
        "candidate_weight_pct": "REAL",
        "available_cash": "REAL",
        "final_amount": "REAL",
        "final_quantity": "INTEGER",
        "decision_stage": "TEXT",
        "decision_status": "TEXT",
        "decision_reason": "TEXT",
        "umpire": "TEXT",
        "batch": "TEXT",
        "exec_status": "TEXT",
        "exec_reason": "TEXT",
        # 实盘信号携带的持仓上下文。`_enrich_signal_decision` 一直在往里写，
        # 但表里没有这些列、INSERT 也没有它们 —— routes.py 里
        # `s.get("holding_name")` 这个兜底从来没取到过值。
        "holding_cost": "REAL",
        "holding_quantity": "INTEGER",
        "holding_pnl_pct": "REAL",
        "holding_weight_pct": "REAL",
        "holding_name": "TEXT",
        # 「这次信号是深度分析还是快速巡检」的结构化标记（"deep" / "fast"）。
        # 台账原来只有 reasoning 的文本前缀（快速有 `[快速分析]`、深析没有），
        # 按分析模式拆分命中率只能靠字符串猜；盘中止损/手工下单这类非分析记录
        # 本来就没有模式，保持 NULL。老库刚补列时历史行全是 NULL，读出来是 None。
        "analysis_kind": "TEXT",
        # 「这条结论归谁」：model / rule_upgrade / rule_floor。
        # 45 条买入里有 28 条不是模型给的，而是 `signal_history.enforce_ceiling`
        # 按「评分≥0.6 + 新闻≥0.45」把模型的「持有」改写成「买入」；以前只能去
        # reasoning 里 grep `［自动升级］` 猜，文案一改统计就断。老库刚补列时历史
        # 行全是 NULL（= 未知），不伪造。
        "decision_source": "TEXT",
        # 模型**原始**判断与原始置信度（规则改写之前）。`decision_source` 只回答
        # 「谁改了动作」，回答不了「改之前是什么」；而 490 条 real 信号里 115 条
        # （23.5%）被动过，原判只留在 reasoning 里。老库补列后历史行是 NULL，
        # 读方须按「未知」处理并自行从 reasoning 反推（analysis_value 这么做）。
        "raw_action": "TEXT",
        "raw_confidence": "REAL",
        # 「这次分析有没有把大盘档位交给模型」（1 给了 / 0 没给 / NULL 未知）。
        # 生产 15 只候选里 14 只走快速分析，而档位原本只注入深度路径 ——
        # `analysis.fast_market_context` 打开后本列才可能出现 1；`split` 模式下
        # 按代码分两臂，本列就是臂标签。老库补列后历史行是 NULL，不伪造。
        "market_context": "INTEGER",
    }
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE signals ADD COLUMN {name} {ddl}")


def _ensure_order_columns(conn):
    """orders 表补列（幂等）。

    `realized_pnl`：卖出时的已实现盈亏（毛额 - 费用 - 成本）。原来订单只记
    成交价/数量/费用，成交之后**没有任何一列能回答「这笔卖出赚了多少」**，
    台账只能靠「现金变化」间接倒推，混着别的订单就数不清了。
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
    if "realized_pnl" not in existing:
        conn.execute("ALTER TABLE orders ADD COLUMN realized_pnl REAL")


def _json_or_none(value):
    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)
