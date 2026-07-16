"""回测引擎：基于 qbot_strategies 技术信号的历史模拟交易。"""
from __future__ import annotations

import logging
import math
import uuid
from collections import defaultdict
from datetime import datetime, timedelta

from backend.config import get_config

logger = logging.getLogger(__name__)

_running_tasks: dict[str, dict] = {}


class BacktestEngine:
    def __init__(self, config: dict):
        self.cfg = config
        self.initial_cash: float = config.get("initial_cash", 1_000_000)
        self.cash: float = self.initial_cash
        self.positions: dict[str, dict] = {}
        self.nav_curve: list[dict] = []
        self.orders: list[dict] = []
        self.universe: list[str] = [
            str(c).split(".")[0].zfill(6) for c in config.get("universe", [])
        ]
        self.start_date: str = config["start_date"]
        self.end_date: str = config["end_date"]

        risk_cfg = get_config().get("risk", {})
        risk_overrides = config.get("risk_overrides") or {}
        self.max_position_pct: float = risk_overrides.get("max_position_pct", risk_cfg.get("max_position_pct", 0.2))
        self.max_stocks: int = risk_overrides.get("max_stocks", risk_cfg.get("max_stocks", 5))
        self.stop_loss_pct: float = risk_overrides.get("stop_loss_pct", risk_cfg.get("stop_loss_pct", 0.08))
        self.take_profit_pct: float = risk_overrides.get("take_profit_pct", risk_cfg.get("take_profit_pct", 0.2))
        self.top_n: int = config.get("top_n", 3)

        match_cfg = get_config().get("matching", {})
        self.commission_rate: float = match_cfg.get("commission_rate", 0.0003)
        self.commission_min: float = match_cfg.get("commission_min", 5.0)
        self.stamp_duty_rate: float = match_cfg.get("stamp_duty_rate", 0.001)
        self.lot_size: int = match_cfg.get("lot_size", 100)

        self.strategies: list[str] = config.get("strategies") or [
            "布林线均值回归", "均线/EMA", "KDJ+MACD", "RSI/StochRSI",
            "ARBR情绪", "Aroon趋势", "RSRS择时",
        ]
        # 自定义因子权重 {因子名: 权重}，为空时用 evaluate_symbol 默认权重
        self.factor_weights: dict[str, float] | None = config.get("factor_weights") or None

        self.task_id: str = ""
        self._progress: dict = {}

    def run(self, task_id: str) -> dict:
        self.task_id = task_id
        self._update_progress(0, "预取K线数据...")

        from backend.engine.qbot_strategies import prefetch_bars
        fetch_start = (datetime.strptime(self.start_date, "%Y-%m-%d") - timedelta(days=300)).strftime("%Y-%m-%d")
        # 预取一律拉到今天：避免把"截止回测结束日"的旧数据留在共享缓存里污染实盘路径
        fetch_end = max(self.end_date, datetime.now().strftime("%Y-%m-%d"))
        prefetch_bars(self.universe, fetch_start, fetch_end)
        self._update_progress(10, "K线预取完成，开始回测...")

        trading_days = self._get_trading_days()
        if not trading_days:
            return self._build_result("error", "无交易日数据")

        total = len(trading_days)
        for i, day in enumerate(trading_days):
            self._simulate_day(day)
            if (i + 1) % max(1, total // 20) == 0 or i == total - 1:
                pct = 10 + int(80 * (i + 1) / total)
                self._update_progress(pct, f"回测进度 {i+1}/{total} ({day})")

        self._update_progress(95, "计算回测指标...")
        result = self._build_result("done")
        self._update_progress(100, "回测完成")
        return result

    def _simulate_day(self, date_str: str):
        from backend.engine.qbot_strategies import evaluate_symbol, get_close_price

        for code in list(self.positions.keys()):
            price = get_close_price(code, date_str)
            if price and price > 0:
                self.positions[code]["current_price"] = price

        sell_codes = []
        for code, pos in self.positions.items():
            price = pos.get("current_price", 0)
            cost = pos["cost_price"]
            if cost <= 0:
                continue
            pnl_pct = (price - cost) / cost
            if pnl_pct <= -self.stop_loss_pct:
                self._execute_sell(code, price, date_str, f"止损 {pnl_pct:.1%}")
                sell_codes.append(code)
            elif pnl_pct >= self.take_profit_pct:
                self._execute_sell(code, price, date_str, f"止盈 {pnl_pct:.1%}")
                sell_codes.append(code)
        for c in sell_codes:
            self.positions.pop(c, None)

        if len(self.positions) < self.max_stocks:
            scores = []
            for code in self.universe:
                if code in self.positions:
                    continue
                result = evaluate_symbol(code, as_of_date=date_str)
                if self.factor_weights:
                    from backend.engine.factor_composer import compose_score
                    score = compose_score(result.get("signals", []), self.factor_weights)
                else:
                    score = result.get("score", 0.5)
                if score >= 0.6:
                    scores.append((code, score, result))
            scores.sort(key=lambda x: x[1], reverse=True)
            slots = self.max_stocks - len(self.positions)
            for code, score, result in scores[:min(self.top_n, slots)]:
                price = get_close_price(code, date_str)
                if price and price > 0:
                    self._execute_buy(code, price, date_str, score, eval_result=result)

        total_assets = self.cash
        for pos in self.positions.values():
            total_assets += pos.get("current_price", pos["cost_price"]) * pos["quantity"]

        nav = total_assets / self.initial_cash
        daily_return = 0.0
        if self.nav_curve:
            prev_nav = self.nav_curve[-1]["nav"]
            daily_return = (nav - prev_nav) / prev_nav if prev_nav else 0

        self.nav_curve.append({
            "date": date_str,
            "nav": round(nav, 6),
            "total_assets": round(total_assets, 2),
            "daily_return": round(daily_return, 6),
            "cash": round(self.cash, 2),
            "position_count": len(self.positions),
        })

    def _execute_buy(self, code: str, price: float, date_str: str, score: float,
                     eval_result: dict | None = None):
        total_assets = self.cash
        for pos in self.positions.values():
            total_assets += pos.get("current_price", pos["cost_price"]) * pos["quantity"]

        max_amount = total_assets * self.max_position_pct
        qty = int(max_amount / price / self.lot_size) * self.lot_size
        if qty <= 0:
            return

        amount = price * qty
        commission = max(amount * self.commission_rate, self.commission_min)
        total_cost = amount + commission
        if total_cost > self.cash:
            qty = int(self.cash / price / self.lot_size) * self.lot_size
            if qty <= 0:
                return
            amount = price * qty
            commission = max(amount * self.commission_rate, self.commission_min)
            total_cost = amount + commission
            if total_cost > self.cash:
                return

        self.cash -= total_cost
        self.positions[code] = {
            "quantity": qty,
            "cost_price": price,
            "current_price": price,
            "buy_date": date_str,
        }
        order = {
            "date": date_str, "code": code, "action": "买入",
            "price": round(price, 4), "quantity": qty,
            "amount": round(amount, 2), "commission": round(commission, 2),
            "stamp_duty": 0, "score": round(score, 3),
        }
        # 记录买入时的技术特征，供 Umpire 裁判训练
        try:
            from backend.engine.qbot_strategies import extract_features
            feats = extract_features(code, as_of_date=date_str, eval_result=eval_result)
            if feats:
                order["features"] = feats
        except Exception:
            pass
        self.orders.append(order)

    def _execute_sell(self, code: str, price: float, date_str: str, reason: str):
        pos = self.positions.get(code)
        if not pos:
            return
        qty = pos["quantity"]
        amount = price * qty
        commission = max(amount * self.commission_rate, self.commission_min)
        stamp_duty = amount * self.stamp_duty_rate
        net = amount - commission - stamp_duty
        self.cash += net

        pnl = (price - pos["cost_price"]) * qty - commission - stamp_duty
        self.orders.append({
            "date": date_str, "code": code, "action": "卖出",
            "price": round(price, 4), "quantity": qty,
            "amount": round(amount, 2), "commission": round(commission, 2),
            "stamp_duty": round(stamp_duty, 2), "reason": reason,
            "pnl": round(pnl, 2),
            "hold_days": self._hold_days(pos["buy_date"], date_str),
        })

    def _get_trading_days(self) -> list[str]:
        from backend.engine.qbot_strategies import _bars_cache
        all_dates: set[str] = set()
        for symbol in self.universe:
            cached = _bars_cache.get(symbol)
            if cached and cached[0] is not None:
                df = cached[0]
                if "date" in df.columns:
                    dates = df["date"].astype(str).tolist()
                    all_dates.update(dates)
        sorted_dates = sorted(all_dates)
        return [d for d in sorted_dates if self.start_date <= d <= self.end_date]

    def _hold_days(self, buy_date: str, sell_date: str) -> int:
        try:
            d1 = datetime.strptime(buy_date, "%Y-%m-%d")
            d2 = datetime.strptime(sell_date, "%Y-%m-%d")
            return (d2 - d1).days
        except Exception:
            return 0

    def _build_result(self, status: str, error: str | None = None) -> dict:
        metrics = self._calc_metrics() if status == "done" else {}
        return {
            "task_id": self.task_id,
            "status": status,
            "error": error,
            "config": self.cfg,
            "nav_curve": self.nav_curve,
            "orders": self.orders,
            "metrics": metrics,
            "created_at": datetime.now().isoformat(),
        }

    def _calc_metrics(self) -> dict:
        if not self.nav_curve:
            return {}

        final_nav = self.nav_curve[-1]["nav"]
        total_return = final_nav - 1.0
        total_assets = self.nav_curve[-1]["total_assets"]

        days = len(self.nav_curve)
        annual_factor = 252 / days if days > 0 else 1
        annual_return = (1 + total_return) ** annual_factor - 1 if days > 10 else total_return

        navs = [p["nav"] for p in self.nav_curve]
        peak = navs[0]
        max_dd = 0.0
        for n in navs:
            if n > peak:
                peak = n
            dd = (peak - n) / peak if peak > 0 else 0
            if dd > max_dd:
                max_dd = dd

        returns = [p["daily_return"] for p in self.nav_curve if p["daily_return"] != 0]
        if len(returns) > 5:
            avg_r = sum(returns) / len(returns)
            std_r = (sum((r - avg_r) ** 2 for r in returns) / len(returns)) ** 0.5
            sharpe = (avg_r / std_r * math.sqrt(252)) if std_r > 0 else 0
        else:
            sharpe = 0

        sell_orders = [o for o in self.orders if o["action"] == "卖出"]
        wins = [o for o in sell_orders if o.get("pnl", 0) > 0]
        losses = [o for o in sell_orders if o.get("pnl", 0) <= 0]
        win_rate = len(wins) / len(sell_orders) if sell_orders else 0
        avg_win = sum(o["pnl"] for o in wins) / len(wins) if wins else 0
        avg_loss = abs(sum(o["pnl"] for o in losses) / len(losses)) if losses else 1
        profit_factor = avg_win / avg_loss if avg_loss > 0 else float("inf")

        return {
            "total_return": round(total_return * 100, 2),
            "annual_return": round(annual_return * 100, 2),
            "max_drawdown": round(max_dd * 100, 2),
            "sharpe": round(sharpe, 3),
            "win_rate": round(win_rate * 100, 1),
            "profit_factor": round(profit_factor, 2),
            "total_trades": len(sell_orders),
            "total_days": days,
            "final_assets": round(total_assets, 2),
            "avg_hold_days": round(
                sum(o.get("hold_days", 0) for o in sell_orders) / len(sell_orders), 1
            ) if sell_orders else 0,
        }

    def _update_progress(self, pct: int, msg: str):
        self._progress = {"pct": pct, "message": msg}
        if self.task_id in _running_tasks:
            _running_tasks[self.task_id]["progress"] = self._progress
        logger.info(f"[BACKTEST {self.task_id[:8]}] {pct}% {msg}")


def run_backtest_task(config: dict) -> str:
    task_id = uuid.uuid4().hex[:12]
    _running_tasks[task_id] = {
        "status": "running",
        "progress": {"pct": 0, "message": "初始化..."},
        "result": None,
        "config": config,
        "created_at": datetime.now().isoformat(),
    }

    import threading
    def _worker():
        try:
            engine = BacktestEngine(config)
            result = engine.run(task_id)
            _running_tasks[task_id]["status"] = "done"
            _running_tasks[task_id]["result"] = result
            _save_result(result)
        except Exception as e:
            logger.error(f"回测任务 {task_id} 失败: {e}", exc_info=True)
            _running_tasks[task_id]["status"] = "error"
            _running_tasks[task_id]["result"] = {
                "task_id": task_id, "status": "error", "error": str(e),
            }

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return task_id


def get_task_status(task_id: str) -> dict | None:
    return _running_tasks.get(task_id)


def get_backtest_history(limit: int = 20) -> list[dict]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return []
        docs = list(
            db["backtest_results"]
            .find({"status": "done"}, {"nav_curve": 0, "orders": 0})
            .sort("created_at", -1)
            .limit(limit)
        )
        for d in docs:
            d["_id"] = str(d["_id"])
        return docs
    except Exception as e:
        logger.error(f"读取回测历史失败: {e}")
        return []


def get_backtest_result(task_id: str) -> dict | None:
    task = _running_tasks.get(task_id)
    if task and task.get("result"):
        return task["result"]
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db["backtest_results"].find_one({"task_id": task_id})
        if doc:
            doc["_id"] = str(doc["_id"])
        return doc
    except Exception:
        return None


def _save_result(result: dict):
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        db["backtest_results"].insert_one(dict(result))
        logger.info(f"回测结果已保存: {result.get('task_id')}")
    except Exception as e:
        logger.error(f"保存回测结果失败: {e}")
