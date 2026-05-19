import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).parent.parent / "data" / "quant.db"
DB_PATH.parent.mkdir(exist_ok=True)


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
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
        # Migration: add mode column if missing (for existing DBs)
        try:
            conn.execute("ALTER TABLE signals ADD COLUMN mode TEXT DEFAULT 'sim'")
            conn.commit()
        except Exception:
            pass


# ── Account ──────────────────────────────────────────────────────────────────

def init_account(initial_cash: float):
    with get_conn() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO account(id, cash, initial_cash, updated_at)
            VALUES(1, ?, ?, ?)
        """, (initial_cash, initial_cash, _now()))


def get_account() -> dict:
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
                                risk_score,reasoning,passed_risk,reject_reason,mode,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (s["stock_code"], s["action"], s.get("target_price"),
              s["confidence"], s["risk_score"], s.get("reasoning"),
              int(s.get("passed_risk", False)), s.get("reject_reason"),
              s.get("mode", "sim"), _now()))
        return cur.lastrowid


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
        return [dict(r) for r in rows]


# ── Orders ────────────────────────────────────────────────────────────────────

def save_order(o: dict) -> int:
    with get_conn() as conn:
        cur = conn.execute("""
            INSERT INTO orders(signal_id,stock_code,action,price,quantity,amount,
                               commission,stamp_duty,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (o.get("signal_id"), o["stock_code"], o["action"], o["price"],
              o["quantity"], o["amount"], o["commission"], o["stamp_duty"],
              o.get("status", "pending"), _now()))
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
