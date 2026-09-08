"""实盘账户原子操作。

一次成交的全部写操作 —— 账户余额校验、持仓修改、流水插入、现金修改、
账户汇总重算 —— 在同一个事务、同一个连接里完成，任何一步失败整体回滚，
绝不出现“成功但部分写入”。

并发规则：
- 所有操作按一致顺序加行锁：先锁 account_summary(id=1)，再锁 holdings 行。
- 持仓按唯一键 (stock_code, module) 定位，绝不“LIMIT 1 读一行后按 code 更新多行”；
  同一代码在不同 module 下的持仓互不干扰。
- 入金/出金在同一把账户行锁下做“先查后扣”（见 mysql_db.deposit_cash/withdraw_cash），
  与成交共享同一并发保护规则，消除出金竞态。
- 成交幂等键：同一键、同一内容只记一次，重试原样返回首次结果；
  同一键、不同内容报冲突（409）。无键请求不承诺去重。

账本口径保持现状：成交不含手续费（缺口另记，见交付说明）；买入扣可用资金、
卖出加可用资金；汇总 = SUM(cost_amount)/SUM(current_amount)，profit = value - cost。
"""
import hashlib
import json
import logging
import math
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

logger = logging.getLogger(__name__)

MANUAL_MODULE = "手动"
_IDEMPOTENCY_TABLE = "trade_idempotency"
_IDEMPOTENCY_MAX_LEN = 64

_MONEY_Q = Decimal("0.01")
_COST_Q = Decimal("0.0001")


class TradeError(Exception):
    """业务错误，message 可直接展示给用户。"""
    status_code = 400


class TradeUnavailableError(TradeError):
    """账本/基础设施不可用（MySQL 连不上、幂等表未迁移）。"""
    status_code = 503


class TradeConflictError(TradeError):
    """同一幂等键携带了不同内容。"""
    status_code = 409


def normalize_code(code: str) -> str:
    """A 股代码规范化，保留 .HK 等后缀。"""
    code = str(code).strip().upper()
    if "." in code:
        pure, suffix = code.split(".", 1)
        return f"{pure.zfill(6) if pure.isdigit() else pure}.{suffix}"
    return code.zfill(6) if code.isdigit() else code


def validate_price(price, name: str = "价格") -> float:
    """显式价格为有限正数：拒绝 0、负数、NaN、Infinity。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        raise TradeError(f"{name}必须是有限正数") from None
    if not math.isfinite(p) or p <= 0:
        raise TradeError(f"{name}必须是有限正数（拒绝 0、负数、NaN、Infinity）")
    return p


def validate_quantity(quantity) -> int:
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise TradeError("数量必须是正整数")
    if quantity <= 0:
        raise TradeError("数量必须大于 0")
    return quantity


def validate_purchase_date(value) -> Optional[str]:
    """YYYY-MM-DD 严格格式校验（月/日需补零）；拒绝未来日期，保留合法历史补录。"""
    if value is None:
        return None
    s = str(value).strip()
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise TradeError("买入日期格式必须是 YYYY-MM-DD") from None
    if d.strftime("%Y-%m-%d") != s:        # strptime 对 2026-1-5 宽容，这里收紧
        raise TradeError("买入日期格式必须是 YYYY-MM-DD（月/日需补零）")
    if d > date.today():
        raise TradeError(f"买入日期不能是未来日期（今天 {date.today().isoformat()}）")
    return d.isoformat()


def _money(value) -> float:
    """固定金额舍入：2 位小数。"""
    return float(Decimal(str(value)).quantize(_MONEY_Q, rounding=ROUND_HALF_UP))


def _cost4(value) -> float:
    """成本价舍入：4 位小数（对齐现有 avg_cost DECIMAL(18,4)）。"""
    return float(Decimal(str(value)).quantize(_COST_Q, rounding=ROUND_HALF_UP))


def _payload_hash(**fields) -> str:
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_key(key: Optional[str]) -> Optional[str]:
    if key is None:
        return None
    s = str(key).strip()
    if not s:
        return None
    if len(s) > _IDEMPOTENCY_MAX_LEN:
        raise TradeError(f"幂等键过长（最多 {_IDEMPOTENCY_MAX_LEN} 字符）")
    return s


# ── 幂等表存在性（进程级缓存；未迁移时仅影响带键请求）──────────────────────

_has_idem_table: Optional[bool] = None


def _idempotency_ready(cur) -> bool:
    global _has_idem_table
    if _has_idem_table is None:
        cur.execute("SHOW TABLES LIKE %s", (_IDEMPOTENCY_TABLE,))
        _has_idem_table = cur.fetchone() is not None
    if not _has_idem_table:
        raise TradeUnavailableError(
            "成交幂等表未就绪：请先在数据库执行迁移 "
            "backend/migrations/20260908_01_trade_idempotency.sql（无键请求不受影响）")
    return True


def _is_duplicate_key(e) -> bool:
    try:
        from pymysql.err import IntegrityError
        return isinstance(e, IntegrityError) and bool(e.args) and e.args[0] in (1062, 1022)
    except Exception:
        return False


def _check_idempotency(cur, key: str, payload: str, locking: bool = False) -> Optional[dict]:
    """有键时查重：命中同内容 → 原样返回存储结果；同键异参 → 冲突。

    locking=True 用于“INSERT 撞唯一键之后”的复查：普通 SELECT 会读到本事务
    REPEATABLE-READ 的旧快照，可能看不到撞键方刚提交的行，必须用锁定读
    （FOR SHARE）读最新已提交数据。
    """
    _idempotency_ready(cur)
    cur.execute(
        "SELECT payload_hash, response FROM trade_idempotency "
        f"WHERE idempotency_key=%s{' FOR SHARE' if locking else ''}",
        (key,))
    row = cur.fetchone()
    if row is None:
        if locking:
            # 撞键却说行不存在：数据异常。宁可冲突失败，绝不重放成双写。
            raise TradeConflictError("幂等记录状态异常，请更换幂等键后重试")
        return None
    if row["payload_hash"] != payload:
        raise TradeConflictError("该幂等键已被使用且成交内容不一致，请求被拒绝（请更换键）")
    stored = row.get("response")
    if isinstance(stored, str) and stored:
        try:
            resp = json.loads(stored)
            resp["idempotent"] = True
            return resp
        except Exception:
            pass
    raise TradeConflictError("幂等记录异常，请更换幂等键后重试")


def _claim_idempotency(cur, key: Optional[str], payload: str,
                       kind: str, code: str) -> Optional[dict]:
    """事务最前占用幂等键。

    返回 None = 本事务获得该键，可以继续执行成交（结束时补写 response）；
    返回 dict = 键已被其他事务占用且内容一致，直接重放存储结果
    （此时本事务还没写任何业务数据，干净返回）。
    同键异参 → TradeConflictError。
    """
    if key is None:
        return None
    _idempotency_ready(cur)
    try:
        cur.execute(
            "INSERT INTO trade_idempotency "
            "(idempotency_key, payload_hash, kind, stock_code, module, response) "
            "VALUES (%s, %s, %s, %s, %s, NULL)",
            (key, payload, kind, code, MANUAL_MODULE))
        return None
    except Exception as e:
        if not _is_duplicate_key(e):
            raise
        # 已被其他事务占用：等其提交后按内容裁决（同内容 → 重放；异内容 → 冲突）。
        # 用锁定读复查，避免读到本事务的旧快照而漏看刚提交的行。
        return _check_idempotency(cur, key, payload, locking=True)


def _finish_idempotency(cur, key: Optional[str], resp: dict):
    """成交成功后把结果写回已占用的幂等行（与业务写入同一事务）。"""
    if key is None:
        return
    _idempotency_ready(cur)
    cur.execute(
        "UPDATE trade_idempotency SET response=%s WHERE idempotency_key=%s",
        (json.dumps(resp, ensure_ascii=False), key))


# ── 事务基元 ────────────────────────────────────────────────────────────────

def _new_conn():
    """新建独立 MySQL 连接（不共享连接池）。

    pymysql 连接的 with 语义只 close，不 commit —— 事务提交/回滚必须显式处理，
    见 _transaction()。整个成交只用一个连接一个事务。
    """
    from backend.mysql_db import _get_conn
    try:
        return _get_conn()
    except Exception as e:
        logger.error("MySQL 连接失败: %s", e)
        raise TradeUnavailableError("MySQL 不可用") from e


def _transaction(work, op_name: str):
    """单连接单事务执行 work(cur)：成功 commit，异常 rollback，finally close。"""
    conn = _new_conn()
    try:
        with conn.cursor() as cur:
            result = work(cur)
        conn.commit()
        return result
    except TradeError:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.exception("%s failed", op_name)
        raise TradeError(f"{op_name}失败: {e}") from e
    finally:
        conn.close()


def _lock_account(cur) -> dict:
    """一致顺序第 1 步：锁账户汇总行（与入出金、买卖共享）。"""
    cur.execute("SELECT available_cash FROM account_summary WHERE id=1 FOR UPDATE")
    row = cur.fetchone()
    if not row:
        raise TradeError("账户汇总不存在（account_summary 缺 id=1 行），请先初始化实盘账户")
    return row


def _lock_holdings(cur, code: str):
    """一致顺序第 2 步：按唯一键 (stock_code, module) 锁持仓行。"""
    cur.execute(
        "SELECT id, module, stock_code, stock_name, count, avg_cost, cost_amount, "
        "current_price, current_amount FROM holdings "
        "WHERE stock_code=%s AND module=%s FOR UPDATE",
        (code, MANUAL_MODULE))
    return cur.fetchone()


def _recalc_summary(cur):
    """与 mysql_db.recalc_account_summary 同口径，但复用当前事务连接。"""
    cur.execute(
        "SELECT COALESCE(SUM(cost_amount),0) AS total_cost, "
        "COALESCE(SUM(current_amount),0) AS total_value FROM holdings")
    row = cur.fetchone() or {}
    total_cost = float(row.get("total_cost") or 0)
    total_value = float(row.get("total_value") or 0)
    profit = round(total_value - total_cost, 2)
    pct = round(profit / total_cost * 100, 4) if total_cost else 0
    cur.execute(
        "UPDATE account_summary SET total_current_value=%s, total_profit_loss=%s, "
        "profit_pct=%s, update_time=NOW() WHERE id=1",
        (round(total_value, 2), profit, pct))


def _insert_transaction(cur, purchase_date: str, trans_type: str, code: str,
                        amount: float, price: float, quantity: int):
    cur.execute(
        "INSERT INTO transactions "
        "(purchase_date, module, trans_type, stock_code, stock_name, amount, price, quantity) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (purchase_date, MANUAL_MODULE, trans_type, code, code, amount, price, quantity))


def _holdings_upsert(cur, code: str, quantity: int, price: float, amount: float):
    """以 (stock_code, module) 唯一键加锁后新建/更新持仓行（新开仓并发安全）。"""
    row = _lock_holdings(cur, code)
    if row is None:
        try:
            cur.execute(
                "INSERT INTO holdings "
                "(module,stock_code,stock_name,count,avg_cost,cost_amount,current_price,current_amount) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (MANUAL_MODULE, code, code, quantity, price, amount, price, amount))
            return
        except Exception as e:
            if not _is_duplicate_key(e):
                raise
            # 并发新开仓：对方已提交，回读被锁行再走更新路径
            row = _lock_holdings(cur, code)
    old_qty = int(row["count"] or 0)
    old_cost = float(row["avg_cost"] or 0)
    new_qty = old_qty + quantity
    new_cost = _cost4((Decimal(str(old_cost)) * old_qty + Decimal(str(price)) * quantity) / new_qty)
    cur.execute(
        "UPDATE holdings SET count=%s, avg_cost=%s, cost_amount=ROUND(%s*%s,2), "
        "current_price=%s, current_amount=ROUND(%s*%s,2), last_update=NOW() "
        "WHERE stock_code=%s AND module=%s",
        (new_qty, new_cost, new_cost, new_qty, price, price, new_qty, code, MANUAL_MODULE))


# ── 成交入口 ────────────────────────────────────────────────────────────────

def trade_buy(code: str, quantity: int, price: float,
              purchase_date: Optional[str] = None,
              idempotency_key: Optional[str] = None) -> dict:
    """实盘买入（原子）：校验 → 幂等查重 → 锁账户 → 锁持仓 → 四项写入 → 幂等记录。"""
    code = normalize_code(code)
    quantity = validate_quantity(quantity)
    price = validate_price(price)
    purchase_date = validate_purchase_date(purchase_date) or date.today().isoformat()
    key = _normalize_key(idempotency_key)
    amount = _money(Decimal(str(price)) * quantity)
    payload = _payload_hash(kind="buy", stock_code=code, module=MANUAL_MODULE,
                            quantity=quantity, price=price, purchase_date=purchase_date)
    logger.info("real buy start: code=%s quantity=%s price=%s key=%s",
                code, quantity, price, key or "-")

    def _work(cur):
        hit = _claim_idempotency(cur, key, payload, "buy", code)
        if hit is not None:
            return hit
        acct = _lock_account(cur)
        cash = float(acct.get("available_cash") or 0)
        if amount > cash:
            raise TradeError(f"可用资金不足（需 {amount:.2f}，当前 {cash:.2f}）")
        _holdings_upsert(cur, code, quantity, price, amount)
        _insert_transaction(cur, purchase_date, "buy", code, amount, price, quantity)
        cur.execute(
            "UPDATE account_summary SET available_cash=available_cash-%s, "
            "update_time=NOW() WHERE id=1", (amount,))
        _recalc_summary(cur)
        resp = {"mode": "real", "status": "filled", "code": code,
                "quantity": quantity, "price": price, "amount": amount,
                "idempotent": False}
        _finish_idempotency(cur, key, resp)
        return resp

    resp = _transaction(_work, "买入")
    logger.info("real buy succeeded: code=%s quantity=%s price=%s amount=%s",
                code, quantity, price, amount)
    return resp


def trade_sell(code: str, quantity: int, price: float,
               idempotency_key: Optional[str] = None) -> dict:
    """实盘卖出（原子）：校验 → 幂等查重 → 锁账户 → 锁持仓 → 四项写入 → 幂等记录。"""
    code = normalize_code(code)
    quantity = validate_quantity(quantity)
    price = validate_price(price)
    key = _normalize_key(idempotency_key)
    amount = _money(Decimal(str(price)) * quantity)
    purchase_date = date.today().isoformat()
    payload = _payload_hash(kind="sell", stock_code=code, module=MANUAL_MODULE,
                            quantity=quantity, price=price, purchase_date=purchase_date)
    logger.info("real sell start: code=%s quantity=%s price=%s key=%s",
                code, quantity, price, key or "-")

    def _work(cur):
        hit = _claim_idempotency(cur, key, payload, "sell", code)
        if hit is not None:
            return hit
        _lock_account(cur)
        held = _lock_holdings(cur, code)
        if held is None:
            raise TradeError(f"持仓不存在（{code}，模块“手动”），无法卖出")
        old_qty = int(held["count"] or 0)
        if old_qty < quantity:
            raise TradeError(f"可卖数量不足（当前 {old_qty} 股，请求卖出 {quantity} 股）")
        new_qty = old_qty - quantity
        if new_qty == 0:
            cur.execute(
                "DELETE FROM holdings WHERE stock_code=%s AND module=%s",
                (code, MANUAL_MODULE))
        else:
            cur.execute(
                "UPDATE holdings SET count=%s, cost_amount=ROUND(avg_cost*%s,2), "
                "current_amount=ROUND(current_price*%s,2), last_update=NOW() "
                "WHERE stock_code=%s AND module=%s",
                (new_qty, new_qty, new_qty, code, MANUAL_MODULE))
        _insert_transaction(cur, purchase_date, "sell", code, amount, price, quantity)
        cur.execute(
            "UPDATE account_summary SET available_cash=available_cash+%s, "
            "update_time=NOW() WHERE id=1", (amount,))
        _recalc_summary(cur)
        resp = {"mode": "real", "status": "filled", "code": code,
                "quantity": quantity, "price": price, "amount": amount,
                "idempotent": False}
        _finish_idempotency(cur, key, resp)
        return resp

    resp = _transaction(_work, "卖出")
    logger.info("real sell succeeded: code=%s quantity=%s price=%s amount=%s",
                code, quantity, price, amount)
    return resp