"""风控引擎：信号过滤、止损止盈、仓位检查。"""
import logging
from typing import Optional

from backend import storage
from backend.config import get_config
from backend.feed import get_batch_prices
from backend.models import Action, Signal

logger = logging.getLogger(__name__)


class RiskEngine:
    def __init__(self):
        cfg = get_config()["risk"]
        self.max_position_pct: float = cfg["max_position_pct"]
        self.max_stocks: int = cfg["max_stocks"]
        self.min_confidence: float = cfg["min_confidence"]
        self.max_daily_loss_pct: float = cfg["max_daily_loss_pct"]
        self.stop_loss_pct: float = cfg["stop_loss_pct"]
        self.take_profit_pct: float = cfg["take_profit_pct"]

    def check_signal(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        """返回 (通过, 拒绝原因)。mode='real' 时用 MySQL 实盘持仓校验。"""

        # 1. 持有信号：合法的分析结论，通过风控但不触发交易
        if signal.action == Action.HOLD:
            return True, None

        # 2. 置信度检查
        if signal.confidence < self.min_confidence:
            return False, f"置信度 {signal.confidence:.2f} 低于阈值 {self.min_confidence}"

        # 3. 单日亏损熔断（仅模拟盘检查账户亏损）
        if mode == "sim" and self._daily_loss_triggered():
            return False, "单日亏损超限，今日停止交易"

        if signal.action == Action.BUY:
            return self._check_buy(signal, mode)
        else:
            return self._check_sell(signal, mode)

    def calc_buy_quantity(self, stock_code: str, price: float) -> int:
        """计算在仓位限制内最多可买多少股（取整到手）。"""
        account = storage.get_account()
        total_assets = self._calc_total_assets(account["cash"])
        max_amount = total_assets * self.max_position_pct

        pos = self._get_position(stock_code)
        if pos:
            already = pos["quantity"] * pos["cost_price"]
            max_amount = max(max_amount - already, 0)

        quantity = int(max_amount / price / 100) * 100
        return quantity

    def generate_stop_signals(self) -> list[Signal]:
        """检查所有持仓，生成止损/止盈信号。"""
        positions = storage.list_positions()
        if not positions:
            return []

        codes = [p["stock_code"] for p in positions]
        prices = get_batch_prices(codes)
        signals = []

        for pos in positions:
            code = pos["stock_code"]
            price = prices.get(code.split(".")[0])
            if not price:
                continue

            pnl_pct = (price - pos["cost_price"]) / pos["cost_price"]

            if pnl_pct <= -self.stop_loss_pct:
                reason = f"止损触发：亏损 {pnl_pct:.1%}（线 -{self.stop_loss_pct:.1%}）"
                logger.warning(f"[STOP LOSS] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    confidence=1.0, risk_score=1.0,
                    reasoning=reason, passed_risk=True,
                ))
            elif pnl_pct >= self.take_profit_pct:
                reason = f"止盈触发：盈利 {pnl_pct:.1%}（线 +{self.take_profit_pct:.1%}）"
                logger.info(f"[TAKE PROFIT] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    confidence=1.0, risk_score=0.2,
                    reasoning=reason, passed_risk=True,
                ))
        return signals

    # ── 内部 ──────────────────────────────────────────────────────────────────

    def _check_buy(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        if mode == "real":
            # 实盘买入：仅做建议，不检查模拟账户余额/仓位上限
            return True, None

        positions = storage.list_positions()

        # 持仓数量上限
        held_codes = {p["stock_code"] for p in positions}
        if signal.stock_code not in held_codes and len(held_codes) >= self.max_stocks:
            return False, f"持仓股票数已达上限 {self.max_stocks}"

        # 单股仓位上限
        account = storage.get_account()
        total = self._calc_total_assets(account["cash"])
        pos = self._get_position(signal.stock_code)
        if pos and signal.target_price:
            current_val = pos["quantity"] * (signal.target_price or pos["cost_price"])
            if current_val / total >= self.max_position_pct:
                return False, f"单股仓位已达上限 {self.max_position_pct:.0%}"

        return True, None

    def _check_sell(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        if mode == "real":
            # 实盘卖出：检查 MySQL 持仓
            try:
                from backend.mysql_db import get_holdings
                code = str(signal.stock_code).zfill(6)
                holdings = get_holdings()
                for h in holdings:
                    if str(h.get("stock_code", "")).zfill(6) == code and (h.get("count") or 0) > 0:
                        return True, None
                return False, "无实盘可卖持仓（MySQL 未持有该股）"
            except Exception as e:
                logger.warning(f"实盘持仓查询失败: {e}")
                return True, None  # 查询失败时放行，让用户自行判断

        # 模拟盘：检查 SQLite 仓位
        pos = self._get_position(signal.stock_code)
        if not pos or pos["available"] <= 0:
            return False, "无可卖持仓（T+1 限制或未持有）"
        return True, None

    def _daily_loss_triggered(self) -> bool:
        account = storage.get_account()
        initial = account["initial_cash"]
        cash = account["cash"]
        positions = storage.list_positions()
        codes = [p["stock_code"] for p in positions]
        prices = get_batch_prices(codes) if codes else {}
        market_val = sum(p["quantity"] * prices.get(p["stock_code"].split(".")[0], p["cost_price"])
                         for p in positions)
        total = cash + market_val
        nav_records = storage.list_nav(1)
        if not nav_records:
            return False
        yesterday_total = nav_records[0]["total_assets"] if nav_records else initial
        if yesterday_total == 0:
            return False
        daily_loss = (total - yesterday_total) / yesterday_total
        return daily_loss <= -self.max_daily_loss_pct

    def _calc_total_assets(self, cash: float) -> float:
        positions = storage.list_positions()
        codes = [p["stock_code"] for p in positions]
        prices = get_batch_prices(codes) if codes else {}
        market_val = sum(p["quantity"] * prices.get(p["stock_code"].split(".")[0], p["cost_price"])
                         for p in positions)
        return cash + market_val

    def _get_position(self, stock_code: str) -> Optional[dict]:
        for p in storage.list_positions():
            if p["stock_code"] == stock_code:
                return p
        return None
