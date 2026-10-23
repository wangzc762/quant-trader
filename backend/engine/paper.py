"""模拟撮合引擎：A 股规则（T+1、涨跌停、手续费）。"""
import logging
from datetime import date, datetime
from typing import Optional

from backend import storage
from backend.config import get_config
from backend.feed import get_price_limits, get_quote, get_realtime_price
from backend.models import Action, OrderStatus

logger = logging.getLogger(__name__)


class PaperEngine:
    def __init__(self):
        cfg = get_config()
        m = cfg["matching"]
        self.commission_rate: float = m["commission_rate"]
        self.commission_min: float = m["commission_min"]
        self.stamp_duty_rate: float = m["stamp_duty_rate"]
        self.lot_size: int = m["lot_size"]
        self.price_mode: str = m.get("price_mode", "last")
        self._price_mode_warned = False

    # ── 下单入口 ──────────────────────────────────────────────────────────────

    def place_order(self, signal_id: int, stock_code: str,
                    action: Action, quantity: int) -> dict:
        price = self._get_exec_price(stock_code, action)
        if price is None:
            return self._reject(signal_id, stock_code, action, 0, 0, "获取价格失败")

        quantity = self._round_lot(quantity)
        if quantity <= 0:
            return self._reject(signal_id, stock_code, action, price, 0, "数量不足一手")

        upper, lower = get_price_limits(stock_code)

        if action == Action.BUY:
            if upper and price >= upper:
                return self._reject(signal_id, stock_code, action, price, quantity,
                                    f"涨停（{upper}），无法买入")
            cost = self._calc_cost(stock_code, price, quantity, is_buy=True)
            account = storage.get_account()
            if account["cash"] < cost["total_cost"]:
                return self._reject(signal_id, stock_code, action, price, quantity,
                                    f"资金不足（需 {cost['total_cost']:.2f}，余 {account['cash']:.2f}）")
            return self._fill_buy(signal_id, stock_code, price, quantity, cost)

        else:  # SELL
            if lower and price <= lower:
                return self._reject(signal_id, stock_code, action, price, quantity,
                                    f"跌停（{lower}），无法卖出")
            pos = self._get_position(stock_code)
            if not pos or pos["available"] < quantity:
                avail = pos["available"] if pos else 0
                return self._reject(signal_id, stock_code, action, price, quantity,
                                    f"可卖数量不足（可卖 {avail} 股，请求 {quantity} 股）")
            cost = self._calc_cost(stock_code, price, quantity, is_buy=False)
            return self._fill_sell(signal_id, stock_code, price, quantity, cost, pos)

    # ── 内部方法 ─────────────────────────────────────────────────────────────

    def _get_exec_price(self, stock_code: str, action: Action) -> Optional[float]:
        """按 `matching.price_mode` 取成交价。

        - `ask1`（配置默认）：买入吃卖一、卖出砸买一 —— 模拟市价单；
        - `bid1`：买入挂买一、卖出挂卖一 —— 模拟被动挂单；
        - `last`：最新价。
        取不到对应档位就退回最新价（只在 debug 里说明），不能因为缺一档就拒单。
        """
        info = get_quote(stock_code) or {}
        last = info.get("price")
        bid1 = info.get("bid1")
        ask1 = info.get("ask1")
        mode = (self.price_mode or "last").strip().lower()
        want = None
        if mode == "ask1":
            want = ask1 if action == Action.BUY else bid1
        elif mode == "bid1":
            want = bid1 if action == Action.BUY else ask1
        elif mode != "last":
            if not self._price_mode_warned:
                logger.warning("matching.price_mode=%s 不认识（可用 ask1/bid1/last），按最新价成交", mode)
                self._price_mode_warned = True
        if want and want > 0:
            return float(want)
        if mode in ("ask1", "bid1") and last:
            logger.debug("[%s] %s 缺对应档位价，退回最新价 %.2f", stock_code, mode, last)
        return float(last) if last else None

    def _calc_cost(self, stock_code: str, price: float, quantity: int,
                   is_buy: bool) -> dict:
        amount = price * quantity
        commission = max(amount * self.commission_rate, self.commission_min)
        # 印花税按标的类型：ETF/可转债免征，个股 0.05%（统一走 config 口径）
        from backend.config import stamp_duty_rate_for
        stamp_duty = amount * stamp_duty_rate_for(stock_code) if not is_buy else 0.0
        total_cost = amount + commission + stamp_duty if is_buy else amount - commission - stamp_duty
        return {
            "amount": round(amount, 2),
            "commission": round(commission, 2),
            "stamp_duty": round(stamp_duty, 2),
            "total_cost": round(total_cost, 2),
        }

    def _fill_buy(self, signal_id, stock_code, price, quantity, cost) -> dict:
        order_id = storage.save_order({
            "signal_id": signal_id,
            "stock_code": stock_code,
            "action": Action.BUY,
            "price": price,
            "quantity": quantity,
            "amount": cost["amount"],
            "commission": cost["commission"],
            "stamp_duty": cost["stamp_duty"],
            "status": "filled",
        })
        storage.update_order_status(order_id, "filled")

        account = storage.get_account()
        new_cash = account["cash"] - cost["total_cost"]
        storage.update_cash(new_cash)

        pos = self._get_position(stock_code)
        today = date.today().isoformat()
        if pos:
            total_qty = pos["quantity"] + quantity
            # 成本价口径：含买入费用（A 股券商「摊薄成本」的算法）。
            # 原来只记成交价，持仓盈亏里永远看不到手续费，卖出时也要等亏到
            # 手续费之外才显示亏损 —— 小仓位高频时这个误差能吃掉整年的收益。
            avg_cost = (pos["cost_price"] * pos["quantity"] + cost["total_cost"]) / total_qty
            # buy_date 记「最新一笔买入日」：加仓后老仓当晚已解锁（盘前已跑过
            # t1_unlock），若继续沿用老的 buy_date，盘后 t1_unlock 会把今天
            # 新买的这批一起解锁成可卖，等于当天买入当天可卖，违反 T+1。
            storage.upsert_position(stock_code, total_qty, pos["available"], avg_cost, today)
        else:
            storage.upsert_position(stock_code, quantity, 0,
                                    cost["total_cost"] / quantity, today)

        logger.info(f"[BUY FILLED] {stock_code} x{quantity} @ {price:.2f}, 费用={cost['total_cost']:.2f}")
        return {"order_id": order_id, "status": "filled", "price": price, "quantity": quantity}

    def _fill_sell(self, signal_id, stock_code, price, quantity, cost, pos) -> dict:
        # 已实现盈亏：扣除卖出费用后的到账 - 这批股票的摊薄成本。
        # 成本是含买入费用的（见 _fill_buy），所以这里算出来就是真实净盈亏，
        # 不用再单独扣一次买入佣金。
        cost_basis = float(pos.get("cost_price") or 0) * quantity
        realized = round(cost["total_cost"] - cost_basis, 2)
        order_id = storage.save_order({
            "signal_id": signal_id,
            "stock_code": stock_code,
            "action": Action.SELL,
            "price": price,
            "quantity": quantity,
            "amount": cost["amount"],
            "commission": cost["commission"],
            "stamp_duty": cost["stamp_duty"],
            "realized_pnl": realized,
            "status": "filled",
        })
        storage.update_order_status(order_id, "filled")

        account = storage.get_account()
        storage.update_cash(account["cash"] + cost["total_cost"])

        new_qty = pos["quantity"] - quantity
        new_avail = max(pos["available"] - quantity, 0)
        storage.upsert_position(stock_code, new_qty, new_avail, pos["cost_price"], pos.get("buy_date"))

        logger.info(f"[SELL FILLED] {stock_code} x{quantity} @ {price:.2f}, "
                    f"到账={cost['total_cost']:.2f}, 已实现盈亏={realized:+.2f}")
        return {"order_id": order_id, "status": "filled", "price": price,
                "quantity": quantity, "realized_pnl": realized}

    def _reject(self, signal_id, stock_code, action, price, quantity, reason) -> dict:
        order_id = storage.save_order({
            "signal_id": signal_id,
            "stock_code": stock_code,
            "action": action,
            "price": price,
            "quantity": quantity,
            "amount": price * quantity,
            "commission": 0,
            "stamp_duty": 0,
            "status": "rejected",
        })
        storage.update_order_status(order_id, "rejected", reason)
        logger.warning(f"[REJECTED] {stock_code} {action} — {reason}")
        return {"order_id": order_id, "status": "rejected", "reason": reason}

    def t1_unlock(self):
        """盘后将昨日买入股票解锁为可卖（T+1 规则）。"""
        today = date.today().isoformat()
        positions = storage.list_positions()
        for pos in positions:
            if pos.get("buy_date") != today:
                storage.upsert_position(
                    pos["stock_code"], pos["quantity"], pos["quantity"],
                    pos["cost_price"], pos.get("buy_date")
                )
        logger.info("T+1 解锁完成")

    def _get_position(self, stock_code: str) -> Optional[dict]:
        positions = storage.list_positions()
        for p in positions:
            if p["stock_code"] == stock_code:
                return p
        return None

    def _round_lot(self, quantity: int) -> int:
        return (quantity // self.lot_size) * self.lot_size
