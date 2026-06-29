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

    # ── 实盘风控（使用 MySQL 数据）──────────────────────────────────────────

    def check_signal_real(self, signal: Signal, holdings: list[dict],
                          summary: dict | None) -> tuple[bool, str | None]:
        """实盘风控：用 MySQL holdings + account_summary 做完整校验。

        Args:
            signal: AI 生成的交易信号
            holdings: MySQL holdings 列表
            summary: MySQL account_summary（含 available_cash、total_investment 等）

        Returns:
            (通过, 拒绝原因)
        """
        # 1. 持有信号：合法结论，通过
        if signal.action == Action.HOLD:
            return True, None

        # 2. 置信度检查（与 sim 共用阈值）
        if signal.confidence < self.min_confidence:
            return False, f"置信度 {signal.confidence:.2f} 低于阈值 {self.min_confidence}"

        # 3. 单日亏损熔断（实盘版）
        if self._daily_loss_triggered_real(summary or {}):
            return False, "实盘单日亏损超限，建议今日停止交易"

        if signal.action == Action.BUY:
            return self._check_buy_real(signal, holdings, summary or {})
        else:
            return self._check_sell_real(signal, holdings)

    def calc_buy_quantity_real(self, code: str, price: float,
                                holdings: list[dict],
                                summary: dict | None) -> int:
        """实盘买入量计算：基于 MySQL 可用资金和仓位上限。

        Returns:
            可买股数（取整到手），0 表示无法形成一手。
        """
        code_norm = _norm_code(code)
        available_cash = float((summary or {}).get("available_cash") or 0)
        total_assets = float((summary or {}).get("total_investment") or available_cash) or available_cash

        # 单股仓位上限
        max_amount = total_assets * self.max_position_pct

        # 扣除已持仓部分
        holding = _find_holding(holdings, code_norm)
        if holding:
            already = (holding.get("count") or 0) * (holding.get("avg_cost") or price)
            max_amount = max(max_amount - already, 0)

        # 不能超过可用资金
        max_amount = min(max_amount, available_cash)

        if max_amount <= 0 or price <= 0:
            return 0
        return int(max_amount / price / 100) * 100

    def generate_stop_signals_real(self, holdings: list[dict]) -> list[Signal]:
        """扫描 MySQL 持仓，生成止损/止盈信号。

        Args:
            holdings: MySQL holdings 列表（需含 current_price）

        Returns:
            触发止损或止盈的 Signal 列表
        """
        if not holdings:
            return []

        codes = [str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")]
        prices_live = get_batch_prices(codes) if codes else {}
        signals = []

        for h in holdings:
            code = str(h.get("stock_code", "")).zfill(6)
            if not code:
                continue
            cost = float(h.get("avg_cost") or 0)
            if cost <= 0:
                continue
            cnt = h.get("count") or 0
            # 优先用实时价，其次用 holdings 里的 current_price
            price = prices_live.get(code) or h.get("current_price")
            if not price or price <= 0:
                continue

            pnl_pct = (price - cost) / cost

            if pnl_pct <= -self.stop_loss_pct:
                reason = (
                    f"止损触发：成本 ¥{cost:.2f}，现价 ¥{price:.2f}，"
                    f"亏损 {pnl_pct:.1%}（线 -{self.stop_loss_pct:.1%}），"
                    f"持仓 {cnt} 股"
                )
                logger.warning(f"[REAL STOP LOSS] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    target_price=price,
                    confidence=1.0, risk_score=1.0,
                    reasoning=reason, passed_risk=True,
                ))
            elif pnl_pct >= self.take_profit_pct:
                reason = (
                    f"止盈触发：成本 ¥{cost:.2f}，现价 ¥{price:.2f}，"
                    f"盈利 {pnl_pct:.1%}（线 +{self.take_profit_pct:.1%}），"
                    f"持仓 {cnt} 股"
                )
                logger.info(f"[REAL TAKE PROFIT] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    target_price=price,
                    confidence=1.0, risk_score=0.2,
                    reasoning=reason, passed_risk=True,
                ))
        return signals

    # ── 实盘内部 ────────────────────────────────────────────────────────────

    def _check_buy_real(self, signal: Signal, holdings: list[dict],
                        summary: dict) -> tuple[bool, str | None]:
        code_norm = _norm_code(signal.stock_code)
        held_codes = {_norm_code(str(h.get("stock_code", ""))) for h in holdings if h.get("stock_code")}
        holding = _find_holding(holdings, code_norm)

        # 定位：新开仓 vs 加仓
        is_new = code_norm not in held_codes

        # 持仓数量上限（仅新开仓检查）
        if is_new and len(held_codes) >= self.max_stocks:
            return False, f"实盘持仓数已达上限 {self.max_stocks}，无法开新仓"

        # 单股仓位上限
        total_assets = float(summary.get("total_investment") or summary.get("available_cash") or 0)
        if holding and total_assets > 0:
            current_val = (holding.get("count") or 0) * (holding.get("avg_cost") or signal.target_price or 0)
            if current_val / total_assets >= self.max_position_pct:
                return False, f"该股仓位已达上限 {self.max_position_pct:.0%}，不建议继续加仓"

        # 可用资金检查
        available = float(summary.get("available_cash") or 0)
        min_trade = (signal.target_price or 10) * 100  # 至少一手的金额
        if available < min_trade:
            return False, f"可用资金 ¥{available:.2f} 不足一手（约需 ¥{min_trade:.2f}）"

        return True, None

    def _check_sell_real(self, signal: Signal,
                         holdings: list[dict]) -> tuple[bool, str | None]:
        code_norm = _norm_code(signal.stock_code)
        holding = _find_holding(holdings, code_norm)
        if not holding or (holding.get("count") or 0) <= 0:
            return False, f"实盘未持有 {signal.stock_code}，无法卖出"
        return True, None

    def _daily_loss_triggered_real(self, summary: dict) -> bool:
        """基于 MySQL 昨日 vs 今日市值判断是否触发单日亏损熔断。"""
        try:
            from backend.mysql_db import get_daily_pnl
            records = get_daily_pnl(days=2)
            if len(records) < 2:
                return False
            # records 按日期升序排列（get_daily_pnl 返回 reversed）
            yesterday_row = records[-2]
            today_row = records[-1]
            yesterday_val = float(yesterday_row.get("total_value") or 0)
            today_val = float(today_row.get("total_value") or 0)
            if yesterday_val <= 0:
                return False
            daily_return = (today_val - yesterday_val) / yesterday_val
            return daily_return <= -self.max_daily_loss_pct
        except Exception:
            return False

    # ── 模拟盘：止损止盈 ─────────────────────────────────────────────────────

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


# ── 模块级辅助 ────────────────────────────────────────────────────────────────

def _norm_code(code) -> str:
    return str(code or "").split(".")[0].zfill(6)


def _find_holding(holdings: list[dict], code_norm: str) -> dict | None:
    for h in holdings:
        if _norm_code(str(h.get("stock_code", ""))) == code_norm:
            return h
    return None
