"""夜间回测引擎（规格书 §9.1 / §9.3 / §9.4 / §9.5）。

设计原则（§9.1）：
- 研究任务与交易任务隔离；默认只读业务数据；
- 回测结果只供人工判断，**不得**自动改参数或启用策略；
- 所有输入都有 `as_of_date`，**禁止读取未来数据**；
- 计算失败必须 `failed/partial`，不得生成"看似完整"的空报告；
- 大结果写文件，SQLite 只存元数据和摘要；
- 同一策略/日期/样本/模式幂等。

交易模拟规则（§9.3）：T 日收盘出信号 → 最早 T+1 执行；A 股 T+1 卖出限制；
停牌不可交易；涨跌停不假设成交；数量按最小单位取整；费用/印花税/滑点计入；
价格缺失不前向伪造；所有查询 `data_date <= as_of_date`。
"""
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# ── 默认参数（§9.3）────────────────────────────────────────────────────────
DEFAULT_LOOKBACK_DAYS = 252
MIN_LOOKBACK_DAYS = 120          # 少于 120 日 → partial
DEFAULT_SLIPPAGE_BP = 10         # 10bp
DEFAULT_MAX_THREADS = 8
DEFAULT_TIMEOUT_SECONDS = 7200

# 数据质量门（§9.5）
MAX_MISSING_RATE = 0.02          # 核心标的缺失率上限 2%
# 日线**缺口**率上限：与 missing_rate 不同，这里统计的是单只标的
# 在预期交易日内的缺失比例。5% 表示平均每 20 个交易日缺 1 天。
# 阈值比 missing_rate 宽，因为停牌、新股上市首日等情况天然会造成缺口；
# 超过这个量级则说明数据源本身不可信，不应产出"成功"的研究报告。
MAX_GAP_RATE = 0.05


@dataclass
class BacktestConfig:
    """回测参数。初始资金只用于模拟，绝不读取真实可用资金（§9.3）。"""
    as_of_date: str
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    initial_cash: float = 1_000_000.0
    slippage_bp: int = DEFAULT_SLIPPAGE_BP
    max_threads: int = DEFAULT_MAX_THREADS
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    universe: tuple = ()
    universe_source: str = "watchlist"
    benchmark: Optional[str] = None

    # 交易成本（来自现有配置，股票/ETF/可转债口径必须区分）
    commission_rate: float = 0.00025
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005      # 仅个股卖出
    transfer_fee_rate: float = 0.00001


@dataclass
class Position:
    code: str
    quantity: int = 0
    avg_cost: float = 0.0
    available: int = 0                # T+1：当日买入不可卖
    opened_on: Optional[str] = None


@dataclass
class RejectionCounters:
    """被拒绝的成交次数（§9.4 要求写入摘要）。"""
    suspended: int = 0          # 停牌
    limit_up: int = 0           # 涨停无法买入
    limit_down: int = 0         # 跌停无法卖出
    t1_locked: int = 0          # T+1 未解锁
    no_price: int = 0           # 价格缺失
    insufficient_cash: int = 0
    insufficient_holding: int = 0

    def to_dict(self) -> dict:
        return {
            "suspended": self.suspended,
            "limit_up": self.limit_up,
            "limit_down": self.limit_down,
            "t1_locked": self.t1_locked,
            "no_price": self.no_price,
            "insufficient_cash": self.insufficient_cash,
            "insufficient_holding": self.insufficient_holding,
        }


@dataclass
class CostAccumulator:
    commission: float = 0.0
    stamp_duty: float = 0.0
    transfer_fee: float = 0.0
    slippage: float = 0.0
    trades: int = 0

    @property
    def total(self) -> float:
        return self.commission + self.stamp_duty + self.transfer_fee + self.slippage

    def to_dict(self) -> dict:
        return {
            "commission": round(self.commission, 2),
            "stamp_duty": round(self.stamp_duty, 2),
            "transfer_fee": round(self.transfer_fee, 2),
            "slippage": round(self.slippage, 2),
            "total": round(self.total, 2),
            "trades": self.trades,
        }


# ── 工具 ────────────────────────────────────────────────────────────────────

def _d(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10].replace("/", "-"), "%Y-%m-%d").date()
    except ValueError:
        return None


def lot_size_for(code: str) -> int:
    """最小交易单位：A 股/ETF 100 股，可转债 10 张。"""
    try:
        from backend.config import get_instrument_meta
        from backend.engine.screener import _code_to_type
        return int(get_instrument_meta(_code_to_type(str(code))).get("lot", 100))
    except Exception:
        return 100


def price_limit_pct(code: str, is_st: bool = False) -> float:
    """涨跌停幅度。主板 10%，创业板/科创板 20%，ST 5%，ETF 10%。"""
    c = str(code)
    if c.startswith(("300", "301", "688", "689")):
        return 0.05 if is_st else 0.20
    if c.startswith(("83", "87", "43", "920")):     # 北交所 30%
        return 0.30
    return 0.05 if is_st else 0.10


def round_lot(quantity: float, lot: int) -> int:
    """按最小单位向下取整（§9.3：数量按最小交易单位取整）。"""
    if lot <= 0 or quantity <= 0:
        return 0
    return int(quantity // lot) * lot


def compute_costs(amount: float, side: str, code: str,
                  cfg: BacktestConfig) -> dict:
    """交易成本。按标的类型区分印花税（§9.3）。"""
    commission = max(amount * cfg.commission_rate, cfg.min_commission) \
        if amount > 0 else 0.0
    transfer = amount * cfg.transfer_fee_rate

    stamp = 0.0
    if side == "sell":
        try:
            from backend.config import stamp_duty_rate_for
            stamp = amount * stamp_duty_rate_for(code)
        except Exception:
            stamp = amount * cfg.stamp_duty_rate

    return {"commission": commission, "stamp_duty": stamp,
            "transfer_fee": transfer}


# ── 数据访问（只读，且强制 data_date <= as_of_date）─────────────────────────

class DataView:
    """回测的数据视图。

    **所有读取都经过 `_guard()`** —— 任何晚于 `as_of_date` 的记录都会被拒绝，
    这是防止前瞻偏差（lookahead bias）的核心机制（§9.1 / §9.3）。
    """

    def __init__(self, as_of: date, bars_provider=None):
        self.as_of = as_of
        self._provider = bars_provider or self._default_provider
        self.violations: list[str] = []

    @staticmethod
    def _default_provider(code: str) -> list[dict]:
        """从既有 K 线库读数据（复用 bar_store，不另建读取层）。

        `bar_store.load_bars()` 返回**按日期升序的 DataFrame**（无数据返回 None），
        这里转成本引擎内部使用的 dict 列表。
        另传 start/end 由调用方控制；此处取全量后由 `_guard()` 按 as_of 截断。
        """
        from backend.engine import bar_store
        try:
            df = bar_store.load_bars(code)
        except Exception as e:            # 读库失败不应中断整个回测
            logger.warning("读取 K 线失败 %s: %s", code, e)
            return []
        if df is None:
            return []
        try:
            if hasattr(df, "to_dict"):
                return df.to_dict("records")
            return list(df)
        except Exception as e:
            logger.warning("K 线格式异常 %s: %s", code, e)
            return []

    def _guard(self, rows: list[dict]) -> list[dict]:
        """过滤掉晚于 as_of_date 的行。出现未来数据即记录违规。"""
        out = []
        for r in rows or []:
            d = _d(r.get("date") or r.get("trade_date"))
            if d is None:
                continue
            if d > self.as_of:
                self.violations.append(str(d))
                continue
            out.append(r)
        return out

    def bars(self, code: str) -> list[dict]:
        rows = self._guard(list(self._provider(code) or []))
        rows.sort(key=lambda r: str(r.get("date") or r.get("trade_date") or ""))
        return rows

    def bar_on(self, code: str, day: date) -> Optional[dict]:
        """取某日 K 线。缺失返回 None —— **绝不**前向填充伪造（§9.3）。"""
        want = day.isoformat()
        for r in self.bars(code):
            d = _d(r.get("date") or r.get("trade_date"))
            if d is not None and d.isoformat() == want:
                return r
        return None

    def trading_days(self, codes, start: date, end: date) -> list[date]:
        """可用的交易日集合（取并集，来自实际 K 线）。"""
        days: set[date] = set()
        for code in codes:
            for r in self.bars(code):
                d = _d(r.get("date") or r.get("trade_date"))
                if d and start <= d <= end:
                    days.add(d)
        return sorted(days)


# ── 引擎 ────────────────────────────────────────────────────────────────────

class BacktestEngine:
    """单线程回测引擎（§10.1：最大并发 1）。"""

    def __init__(self, cfg: BacktestConfig, strategy=None, data: DataView = None,
                 calendar=None):
        self.cfg = cfg
        self.as_of = _d(cfg.as_of_date) or date.today()
        self.strategy = strategy or self._default_strategy
        self.data = data or DataView(self.as_of)
        self.calendar = calendar

        self.cash = float(cfg.initial_cash)
        self.positions: dict[str, Position] = {}
        self.costs = CostAccumulator()
        self.rejections = RejectionCounters()
        self.equity_curve: list[dict] = []
        self.trade_log: list[dict] = []
        self.warnings: list[str] = []
        self.missing_rate: float = 0.0
        self._pending_signals: dict[str, str] = {}   # code -> buy/sell，T 日产生

    # ── 策略（默认：简单动量；只读，不改配置）──────────────────────────
    @staticmethod
    def _default_strategy(code: str, history: list[dict]) -> Optional[str]:
        """默认策略：5 日均线上穿 20 日均线买入，下穿卖出。

        只使用**已经收盘**的数据（调用方保证 history 不含未来）。
        """
        closes = [float(r.get("close") or 0) for r in history]
        closes = [c for c in closes if c > 0]
        if len(closes) < 21:
            return None
        ma5 = sum(closes[-5:]) / 5
        ma20 = sum(closes[-20:]) / 20
        prev5 = sum(closes[-6:-1]) / 5
        prev20 = sum(closes[-21:-1]) / 20
        if prev5 <= prev20 and ma5 > ma20:
            return "buy"
        if prev5 >= prev20 and ma5 < ma20:
            return "sell"
        return None

    # ── 交易 ────────────────────────────────────────────────────────────
    def _buy(self, code: str, day: date, bar: dict) -> None:
        price = float(bar.get("open") or bar.get("close") or 0)
        if price <= 0:
            self.rejections.no_price += 1
            return

        # 涨停无法买入：开盘价已触及涨停价则不假设成交（§9.3）
        prev_close = float(bar.get("prev_close") or 0)
        if prev_close > 0:
            limit = prev_close * (1 + price_limit_pct(code))
            if price >= limit - 1e-6:
                self.rejections.limit_up += 1
                return

        # 滑点：买入价上浮
        exec_price = price * (1 + self.cfg.slippage_bp / 10000.0)

        lot = lot_size_for(code)
        # 预留手续费：按可用资金的 99.5% 估算可买数量
        budget = self.cash * 0.995
        raw_qty = budget / exec_price if exec_price > 0 else 0
        qty = round_lot(raw_qty, lot)
        if qty <= 0:
            self.rejections.insufficient_cash += 1
            return

        amount = exec_price * qty
        cost = compute_costs(amount, "buy", code, self.cfg)
        total = amount + cost["commission"] + cost["transfer_fee"]
        if total > self.cash:
            qty = round_lot(qty - lot, lot)
            if qty <= 0:
                self.rejections.insufficient_cash += 1
                return
            amount = exec_price * qty
            cost = compute_costs(amount, "buy", code, self.cfg)
            total = amount + cost["commission"] + cost["transfer_fee"]
        if total > self.cash:
            self.rejections.insufficient_cash += 1
            return

        self.cash -= total
        self.costs.commission += cost["commission"]
        self.costs.transfer_fee += cost["transfer_fee"]
        self.costs.slippage += (exec_price - price) * qty
        self.costs.trades += 1

        pos = self.positions.get(code) or Position(code=code)
        new_qty = pos.quantity + qty
        pos.avg_cost = ((pos.avg_cost * pos.quantity) + amount) / new_qty
        pos.quantity = new_qty
        # T+1：当日买入不计入可用
        pos.opened_on = pos.opened_on or day.isoformat()
        self.positions[code] = pos

        self.trade_log.append({
            "date": day.isoformat(), "code": code, "side": "buy",
            "quantity": qty, "price": round(exec_price, 4),
            "amount": round(amount, 2), "cost": round(
                cost["commission"] + cost["transfer_fee"], 2),
        })

    def _sell(self, code: str, day: date, bar: dict) -> None:
        pos = self.positions.get(code)
        if not pos or pos.quantity <= 0:
            self.rejections.insufficient_holding += 1
            return
        if pos.available <= 0:
            self.rejections.t1_locked += 1
            return

        price = float(bar.get("open") or bar.get("close") or 0)
        if price <= 0:
            self.rejections.no_price += 1
            return

        prev_close = float(bar.get("prev_close") or 0)
        if prev_close > 0:
            limit = prev_close * (1 - price_limit_pct(code))
            if price <= limit + 1e-6:
                self.rejections.limit_down += 1
                return

        exec_price = price * (1 - self.cfg.slippage_bp / 10000.0)
        qty = pos.available
        amount = exec_price * qty
        cost = compute_costs(amount, "sell", code, self.cfg)
        proceeds = amount - cost["commission"] - cost["stamp_duty"] \
            - cost["transfer_fee"]

        self.cash += proceeds
        self.costs.commission += cost["commission"]
        self.costs.stamp_duty += cost["stamp_duty"]
        self.costs.transfer_fee += cost["transfer_fee"]
        self.costs.slippage += (price - exec_price) * qty
        self.costs.trades += 1

        pos.quantity -= qty
        pos.available = 0
        if pos.quantity <= 0:
            self.positions.pop(code, None)

        self.trade_log.append({
            "date": day.isoformat(), "code": code, "side": "sell",
            "quantity": qty, "price": round(exec_price, 4),
            "amount": round(amount, 2),
            "cost": round(cost["commission"] + cost["stamp_duty"]
                          + cost["transfer_fee"], 2),
        })

    # ── 主循环 ──────────────────────────────────────────────────────────
    def run(self) -> dict:
        codes = list(self.cfg.universe)
        if not codes:
            return self._failed("universe 为空：无法回测（禁止用今日候选回填历史）")

        end = self.as_of
        start = end - timedelta(days=int(self.cfg.lookback_days * 1.6))
        days = self.data.trading_days(codes, start, end)

        if len(days) < MIN_LOOKBACK_DAYS:
            self.warnings.append(
                f"可用交易日仅 {len(days)} 天，少于 {MIN_LOOKBACK_DAYS} 天")

        # 数据缺失率（§9.5）
        missing = sum(1 for code in codes if not self.data.bars(code))
        self.missing_rate = (missing / len(codes)) if codes else 1.0
        if self.missing_rate > MAX_MISSING_RATE:
            return self._failed(
                f"核心标的缺失率 {self.missing_rate:.1%} 超过 {MAX_MISSING_RATE:.0%}")

        if self.data.violations:
            return self._failed(
                f"输入包含晚于 as_of_date 的记录（前瞻数据）："
                f"{sorted(set(self.data.violations))[:3]}")

        # 逐日推进
        for i, day in enumerate(days):
            # 1) 开盘：执行前一交易日收盘产生的信号（T+1）
            for code, action in list(self._pending_signals.items()):
                bar = self.data.bar_on(code, day)
                if bar is None:
                    self.rejections.suspended += 1
                    continue
                if action == "buy":
                    self._buy(code, day, bar)
                elif action == "sell":
                    self._sell(code, day, bar)
            self._pending_signals.clear()

            # 2) 收盘：解锁 T+1 可用数量
            for pos in self.positions.values():
                pos.available = pos.quantity

            # 3) 收盘：基于截至今日的历史产生信号（明日执行）
            self._compute_signals(codes, day, end)

            # 4) 记录净值
            self.equity_curve.append({
                "date": day.isoformat(),
                "equity": round(self._equity(day), 2),
                "cash": round(self.cash, 2),
                "positions": len(self.positions),
            })

        return self._summarize(days)

    def _compute_signals(self, codes, day: date, end: date) -> None:
        """计算当日的信号。

        §10.1：默认最多 8 个计算线程，不能读满 64 线程。
        `max_threads<=1` 时走串行（也是默认路径，避免小样本下的调度开销）。
        """
        histories = []
        for code in codes:
            history = [r for r in self.data.bars(code)
                       if (_d(r.get("date") or r.get("trade_date")) or end) <= day]
            if history:
                histories.append((code, history))

        if not histories:
            return

        workers = max(1, int(self.cfg.max_threads or 1))
        if workers <= 1 or len(histories) <= 1:
            for code, history in histories:
                self._apply_signal(code, history)
            return

        # 线程池显式管理生命周期：用完即 shut down（§10.1）。
        from concurrent.futures import ThreadPoolExecutor
        workers = min(workers, len(histories), 8)     # 硬上限 8
        pool = ThreadPoolExecutor(max_workers=workers,
                                  thread_name_prefix="bt-signal")
        try:
            list(pool.map(lambda item: self._apply_signal(*item), histories))
        finally:
            pool.shutdown(wait=True)

    def _apply_signal(self, code: str, history: list) -> None:
        try:
            signal = self.strategy(code, history)
        except Exception as e:
            logger.debug("策略计算失败 %s: %s", code, e)
            return
        if signal in ("buy", "sell"):
            # 字典赋值在 CPython 下是原子的；同一天不同标的互不覆盖
            self._pending_signals[code] = signal

    def close(self) -> None:
        """释放回测持有的资源（§10.1：任务结束后释放线程池、句柄、连接）。

        当前实现不长期持有线程池或文件句柄（报告由调用方原子写出），
        但显式提供幂等清理入口：清空数据视图缓存，断开 provider 引用，
        避免大批量回测后 DataView 仍持有整段 K 线。
        """
        try:
            self._pending_signals.clear()
            self.positions.clear()
            self.equity_curve.clear()
            self.trade_log.clear()
        except Exception:
            pass
        try:
            provider = getattr(self.data, "_provider", None)
            if provider is not None:
                self.data._provider = None      # noqa: SLF001 - 同模块协作
                self.data._closed = True
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _equity(self, day: date) -> float:
        """按当日收盘价估值。缺价时用成本价（保守），不伪造涨跌。"""
        total = self.cash
        for code, pos in self.positions.items():
            bar = self.data.bar_on(code, day)
            price = 0.0
            if bar:
                price = float(bar.get("close") or 0)
            if price <= 0:
                price = pos.avg_cost
            total += price * pos.quantity
        return total

    def _failed(self, reason: str) -> dict:
        return {"status": "failed", "reason": reason,
                "warnings": self.warnings, "summary": None}

    def _summarize(self, days: list[date]) -> dict:
        curve = [p["equity"] for p in self.equity_curve]
        if not curve:
            return self._failed("没有产生任何净值点")

        initial = float(self.cfg.initial_cash)
        final = curve[-1]
        total_return = (final / initial - 1.0) if initial else 0.0

        n_days = len(curve)
        years = n_days / 252.0 if n_days else 0
        annual = ((final / initial) ** (1 / years) - 1.0) if years > 0 and final > 0 \
            else 0.0

        # 最大回撤
        peak = curve[0]
        max_dd = 0.0
        for v in curve:
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak)

        # 日收益与 Sharpe
        rets = []
        for a, b in zip(curve, curve[1:]):
            if a > 0:
                rets.append(b / a - 1.0)
        if len(rets) > 1:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            std = math.sqrt(var)
            sharpe = (mean / std * math.sqrt(252)) if std > 1e-12 else 0.0
        else:
            sharpe = 0.0

        # 胜率与盈亏比
        sells = [t for t in self.trade_log if t["side"] == "sell"]
        buys = [t for t in self.trade_log if t["side"] == "buy"]
        wins = 0
        gross_win = 0.0
        gross_loss = 0.0
        avg_cost_by_code: dict[str, float] = {}
        for t in self.trade_log:
            if t["side"] == "buy":
                avg_cost_by_code[t["code"]] = t["price"]
            else:
                cost_price = avg_cost_by_code.get(t["code"], t["price"])
                pnl = (t["price"] - cost_price) * t["quantity"] - t["cost"]
                if pnl > 0:
                    wins += 1
                    gross_win += pnl
                else:
                    gross_loss += abs(pnl)
        win_rate = (wins / len(sells)) if sells else 0.0
        profit_loss_ratio = (gross_win / gross_loss) if gross_loss > 1e-9 else 0.0

        # 换手率（近似：成交额 / 平均净值）
        avg_equity = sum(curve) / len(curve) if curve else initial
        turnover = (sum(t["amount"] for t in self.trade_log) / avg_equity) \
            if avg_equity > 0 else 0.0

        summary = {
            "as_of_date": self.cfg.as_of_date,
            "data_range": {
                "start": days[0].isoformat() if days else None,
                "end": days[-1].isoformat() if days else None,
                "trading_days": n_days,
            },
            "universe_size": len(self.cfg.universe),
            "universe_source": self.cfg.universe_source,
            "initial_cash": initial,
            "final_equity": round(final, 2),
            "total_return": round(total_return, 6),
            "annual_return": round(annual, 6),
            "max_drawdown": round(max_dd, 6),
            "sharpe": round(sharpe, 4),
            "win_rate": round(win_rate, 4),
            "profit_loss_ratio": round(profit_loss_ratio, 4),
            "turnover": round(turnover, 4),
            "trade_count": len(self.trade_log),
            "buy_count": len(buys),
            "sell_count": len(sells),
            "costs": self.costs.to_dict(),
            "rejections": self.rejections.to_dict(),
            "slippage_bp": self.cfg.slippage_bp,
            "missing_rate": round(getattr(self, "missing_rate", 0.0), 6),
            "strategy_version": None,     # 由调用方回填
            "warnings": list(self.warnings),
        }

        status = "succeeded" if not self.warnings else "partial"
        if len(days) < MIN_LOOKBACK_DAYS:
            status = "partial"

        return {
            "status": status,
            "summary": summary,
            # 必须返回**副本**：close() 会 clear() 内部列表，
            # 若返回引用，调用方拿到的 equity_curve/trades 会被清空，
            # 质量门随即误判「输出不完整」（实测踩到过）。
            "warnings": list(self.warnings),
            "equity_curve": list(self.equity_curve),
            "trades": list(self.trade_log),
        }


def missing_rate_of(data: DataView, codes) -> float:
    if not codes:
        return 1.0
    missing = sum(1 for c in codes if not data.bars(c))
    return missing / len(codes)


def gap_rate_of(data: DataView, codes, expected_days) -> dict:
    """按**预期交易日**计算日线缺口率（§9.5）。

    `missing_rate_of()` 只统计「整只股票完全没有任何 K 线」的标的占比，
    因此**看不出单只标的内部的日期缺口** —— 一只票若只有 3 天数据、
    其余全缺，它仍算「有数据」，missing_rate 为 0，回测照跑并报成功。
    这正是规格书要求补的口径。

    参数 `expected_days` 为该区间应有的交易日集合（来自交易日历或
    样本并集）。返回整体缺口率与缺口最严重的标的。

    复权/停牌说明：停牌日**本来就没有** K 线，属正常，不应算缺口。
    因此调用方应传入「已剔除停牌」的预期交易日，或接受一个偏保守
    （偏高）的缺口率；这里额外提供按标的自身首末日期计算的
    `coverage`（覆盖率），不依赖外部日历。
    """
    expected = list(expected_days or [])
    if not codes or not expected:
        return {"gap_rate": 0.0, "worst_code": None, "worst_gap": 0.0,
                "checked_codes": 0, "expected_days": len(expected)}

    exp_set = set(expected)
    worst_code, worst_gap = None, 0.0
    total_expected, total_present = 0, 0
    for code in codes:
        rows = data.bars(code)
        have = set()
        for r in rows:
            d = _d(r.get("date") or r.get("trade_date"))
            if d is not None:
                have.add(d)
        # 该标的落在预期区间内的交易日
        window = {d for d in exp_set
                  if (not have or min(have) <= d <= max(have))}
        if not window:
            continue
        present = len(window & have)
        missing = len(window) - present
        total_expected += len(window)
        total_present += present
        gap = missing / len(window)
        if gap > worst_gap:
            worst_gap, worst_code = gap, code

    gap_rate = ((total_expected - total_present) / total_expected
                if total_expected else 0.0)
    return {
        "gap_rate": round(gap_rate, 6),
        "worst_code": worst_code,
        "worst_gap": round(worst_gap, 6),
        "checked_codes": len(codes),
        "expected_days": len(expected),
    }


def adjustment_consistency(data: DataView, codes) -> dict:
    """检测单次回测内是否混用了不同复权口径（§9.5）。

    规格书要求「复权方式混用」必须判 `failed`：把前复权与不复权的
    价格混在一起算收益，得到的曲线没有任何意义，但**不会报错** ——
    必须显式检测。

    判定依据（不依赖外部元数据，只看行情本身）：
    - 每只标的的复权来源字段（`adjust` / `adjust_type` / `source`）；
    - 同一来源集合内，若出现多种取值 → 混用。
    若数据里根本没有这些字段（部分数据源不写），返回 `unknown` 而非
    假装通过 —— 调用方可据此决定是降级还是仅告警。
    """
    seen: dict = {}
    for code in codes:
        for r in data.bars(code)[:1]:          # 每只取一行即可代表来源
            val = None
            for key in ("adjust", "adjust_type", "adjustflag", "fq"):
                if r.get(key) not in (None, ""):
                    val = f"{key}={r.get(key)}"
                    break
            if val is None:
                src = r.get("source")
                val = f"source={src}" if src not in (None, "") else None
            if val:
                seen.setdefault(val, []).append(code)
    if not seen:
        return {"status": "unknown", "types": [], "detail": "数据未标注复权口径"}
    if len(seen) > 1:
        detail = "；".join(f"{k}（{len(v)} 只，如 {v[0]}）"
                          for k, v in sorted(seen.items())[:4])
        return {"status": "mixed", "types": sorted(seen), "detail": detail}
    return {"status": "consistent", "types": sorted(seen), "detail": ""}


def compute_benchmark(summary: dict, cfg: BacktestConfig,
                      data: DataView = None) -> dict:
    """计算基准收益与超额收益（§9.5）。

    规格书要求回测必须给出基准与超额收益。旧实现 `BacktestConfig.benchmark`
    声明了却**从未被读取** —— 报告里因此缺少判断策略优劣的最基本依据。

    基准数据取自同一 `DataView`（因此同样受 `as_of_date` 约束，无前瞻）。
    取不到基准数据时不静默跳过，而是返回 `available: False` 并说明原因，
    由质量门决定降级。
    """
    bench_code = getattr(cfg, "benchmark", None)
    if not bench_code:
        return {"available": False, "benchmark": None,
                "reason": "未配置 benchmark"}

    out = {"available": False, "benchmark": bench_code,
           "benchmark_return": None, "excess_return": None}

    if data is None:
        out["reason"] = "无数据视图，无法计算基准"
        return out

    bars = data.bars(bench_code)
    rng = summary.get("data_range") or {}
    start_s, end_s = rng.get("start"), rng.get("end")
    if not bars or not start_s or not end_s:
        out["reason"] = f"基准 {bench_code} 无可用行情"
        return out

    first = last = None
    for r in bars:
        d = _d(r.get("date") or r.get("trade_date"))
        if d is None:
            continue
        if d.isoformat() == start_s:
            first = r
        if d.isoformat() == end_s:
            last = r
    if first is None or last is None:
        out["reason"] = (f"基准 {bench_code} 在 {start_s}..{end_s} "
                         f"区间内缺少首末交易日行情")
        return out

    try:
        p0 = float(first.get("close"))
        p1 = float(last.get("close"))
    except (TypeError, ValueError):
        out["reason"] = f"基准 {bench_code} 收盘价无法解析"
        return out
    if p0 <= 0:
        out["reason"] = f"基准 {bench_code} 起始价非正"
        return out

    bench_ret = (p1 - p0) / p0
    strat_ret = summary.get("total_return")
    out.update({
        "available": True,
        "benchmark_return": round(bench_ret, 6),
        "excess_return": (round(strat_ret - bench_ret, 6)
                          if isinstance(strat_ret, (int, float)) else None),
        "start_close": p0,
        "end_close": p1,
    })
    return out


# ── 质量门（§9.5）───────────────────────────────────────────────────────────

def apply_quality_gates(result: dict, cfg: BacktestConfig,
                        strategy_version_id: str | None = None,
                        calendar_trusted: bool = True,
                        data: DataView = None) -> dict:
    """按 §9.5 判定最终状态。

    - 可降级项 → `partial`；
    - 前瞻数据、复权混乱、输出损坏 → `failed`。

    参数 `data` 用于补齐三项此前缺失的门（见各函数 docstring）：
    日线缺口率、复权口径混用、基准/超额收益。不传时这些门会如实
    标记为「无法校验」并降级，**不会**静默当作通过。
    """
    if result.get("status") == "failed":
        return result

    summary = result.get("summary") or {}
    reasons: list[str] = []
    hard_fail: list[str] = []

    # 交易日历不可用 → partial（缺口径可信度）
    if not calendar_trusted:
        reasons.append("交易日历不可用")

    # 数据不足 120 天 → partial
    days = (summary.get("data_range") or {}).get("trading_days") or 0
    if days < MIN_LOOKBACK_DAYS:
        reasons.append(f"数据不足 {MIN_LOOKBACK_DAYS} 个交易日（实际 {days}）")

    # 缺失率 > 2% → partial
    if (summary.get("missing_rate") or 0) > MAX_MISSING_RATE:
        reasons.append(f"核心标的缺失率超 {MAX_MISSING_RATE:.0%}")

    # ── 本轮补齐的三项门 ───────────────────────────────────────────────
    codes = list(cfg.universe or [])
    if data is not None and codes:
        # ① 日线缺口率：按预期交易日逐标的核算，而非只看"整只无数据"
        rng = summary.get("data_range") or {}
        d_start, d_end = _d(rng.get("start")), _d(rng.get("end"))
        expected = (data.trading_days(codes, d_start, d_end)
                    if d_start and d_end else [])
        gap = gap_rate_of(data, codes, expected)
        summary["gap_rate"] = gap["gap_rate"]
        summary["gap_rate_detail"] = gap
        if gap["gap_rate"] > MAX_GAP_RATE:
            reasons.append(
                f"日线缺口率 {gap['gap_rate']:.1%} 超 {MAX_GAP_RATE:.0%}"
                + (f"（最严重 {gap['worst_code']} {gap['worst_gap']:.1%}）"
                   if gap["worst_code"] else ""))

        # ② 复权口径混用 → failed（曲线无意义，但不会自己报错）
        adj = adjustment_consistency(data, codes)
        summary["adjustment"] = adj
        if adj["status"] == "mixed":
            hard_fail.append(f"复权口径混用: {adj['detail']}")
        elif adj["status"] == "unknown":
            reasons.append("复权口径未标注，无法校验一致性")

        # ③ 基准与超额收益（§9.5 明确要求）
        bench = compute_benchmark(summary, cfg, data)
        summary["benchmark"] = bench
        if not bench.get("available"):
            reasons.append(f"基准收益不可用: {bench.get('reason')}")
    else:
        reasons.append("缺少数据视图，无法校验缺口率/复权/基准")

    # 策略版本无法生成 → failed
    if not strategy_version_id:
        hard_fail.append("策略版本无法生成")

    # 交易成本配置缺失 → failed
    if cfg.commission_rate is None or cfg.stamp_duty_rate is None:
        hard_fail.append("交易成本配置缺失")

    # 输出损坏 → failed
    if summary.get("final_equity") is None or not result.get("equity_curve"):
        hard_fail.append("输出不完整")

    if hard_fail:
        result["status"] = "failed"
        result["reason"] = "；".join(hard_fail)
        result["warnings"] = list(result.get("warnings") or []) + hard_fail
        return result

    if reasons:
        result["status"] = "partial"
        result["warnings"] = list(result.get("warnings") or []) + reasons
        if result.get("summary"):
            result["summary"]["warnings"] = result["warnings"]

    if strategy_version_id and result.get("summary"):
        result["summary"]["strategy_version"] = strategy_version_id

    return result
