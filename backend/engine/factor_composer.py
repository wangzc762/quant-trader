"""策略因子组合：自定义权重重组 qbot 七大技术因子，并支持参数网格搜索。

evaluate_symbol 一次计算出全部 7 个因子信号，本模块负责：
1. 按用户权重重新组合出评分（替代内置固定权重）
2. 管理用户保存的策略预设（MongoDB strategy_configs）
3. 网格搜索：批量跑回测找最优参数组合
"""
from __future__ import annotations

import itertools
import logging
import threading
import uuid
from datetime import datetime

logger = logging.getLogger(__name__)

# 因子目录（前端展示 + 默认权重，与 qbot_strategies._combine_votes 保持一致）
FACTOR_CATALOG = [
    {"name": "布林线均值回归", "key": "boll",     "default_weight": 1.1,
     "description": "价格触及布林带上下轨的均值回归信号"},
    {"name": "均线/EMA",      "key": "ma",       "default_weight": 1.0,
     "description": "收盘价与 20 日均线、25 日 EMA 的位置关系"},
    {"name": "KDJ+MACD",     "key": "kdj_macd", "default_weight": 1.1,
     "description": "KDJ 与 MACD 金叉/多头共振"},
    {"name": "RSI/StochRSI",  "key": "rsi",      "default_weight": 1.0,
     "description": "RSI 与随机 RSI 的超买超卖判断"},
    {"name": "ARBR情绪",      "key": "arbr",     "default_weight": 0.8,
     "description": "AR/BR 人气与意愿情绪指标"},
    {"name": "Aroon趋势",     "key": "aroon",    "default_weight": 0.9,
     "description": "Aroon 上升/下降趋势强度"},
    {"name": "RSRS择时",      "key": "rsrs",     "default_weight": 1.0,
     "description": "高低价回归斜率标准分择时"},
    {"name": "主力资金流",     "key": "fund_flow", "default_weight": 1.0,
     "description": "东财主力净流入净占比（约120交易日内有效，更早回测中性）"},
    {"name": "ETF份额变化",   "key": "etf_share", "default_weight": 1.0,
     "description": "近 20 个交易日份额变化率（申赎口径的真实资金流向，仅 ETF 参与）"},
    {"name": "筹码分布",      "key": "chip",      "default_weight": 1.0,
     "description": "获利盘/价格位置/溢价/集中度，月检 RankIC 达标才参与投票（否则沉默）"},
]


def builtin_weights() -> dict[str, float]:
    """内置权重（唯一来源：上面的目录）。

    `qbot_strategies._combine_votes` 以前自己抄了一份 8 项的表；因子目录加了
    ETF 份额与筹码之后，抄来的那份不会跟着变，两边就会悄悄分叉。
    """
    return {f["name"]: float(f.get("default_weight") or 1.0) for f in FACTOR_CATALOG}


def compose_score(signals: list[dict], weights: dict[str, float]) -> float:
    """按自定义权重组合因子投票，输出 [0,1] 评分（0.5 中性）。

    weights: {因子名: 权重}。权重为 0 或缺失的因子不参与；
    **负权重 = 反着用**：IC 检验显示该因子是反指（因子值越高后续越跌）时，
    给负权重等于把投票取反 —— 反指也是预测力，扔了可惜。
    归一化按 |权重| 之和，正负权重地位对等。
    """
    total_w = 0.0
    weighted = 0.0
    for s in signals:
        w = float(weights.get(s.get("name", ""), 0) or 0)
        if w == 0:
            continue
        total_w += abs(w)
        weighted += w * float(s.get("vote", 0))
    if total_w <= 0:
        return 0.5
    raw = weighted / total_w
    return max(0.0, min(1.0, 0.5 + raw * 0.35))


# ── 策略预设 CRUD（MongoDB）─────────────────────────────────────────

def list_strategies() -> list[dict]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return []
        docs = list(db["strategy_configs"].find({}).sort("updated_at", -1))
        for d in docs:
            d["_id"] = str(d["_id"])
        return docs
    except Exception as e:
        logger.error("读取策略预设失败: %s", e)
        return []


def save_strategy(data: dict) -> str:
    from backend.db import get_db
    db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    doc = {
        "name": data["name"],
        "factor_weights": data.get("factor_weights") or {},
        "risk_overrides": data.get("risk_overrides") or {},
        "top_n": data.get("top_n", 3),
        "description": data.get("description", ""),
        "updated_at": now,
    }
    existing = db["strategy_configs"].find_one({"name": doc["name"]})
    if existing:
        db["strategy_configs"].update_one({"_id": existing["_id"]}, {"$set": doc})
        return str(existing["_id"])
    doc["created_at"] = now
    result = db["strategy_configs"].insert_one(doc)
    return str(result.inserted_id)


def delete_strategy(strategy_id: str) -> bool:
    from bson import ObjectId
    from backend.db import get_db
    db = get_db()
    if db is None:
        return False
    r = db["strategy_configs"].delete_one({"_id": ObjectId(strategy_id)})
    return r.deleted_count > 0


# ── 网格搜索 ────────────────────────────────────────────────────────

_grid_tasks: dict[str, dict] = {}

_GRID_PARAM_KEYS = {"stop_loss_pct", "take_profit_pct", "top_n", "max_stocks",
                    "atr_stop_multiplier"}
_MAX_COMBOS = 30


def run_grid_search(config: dict) -> str:
    """提交网格搜索任务。config 含 start_date/end_date/universe/initial_cash/
    factor_weights + param_grid: {参数名: [候选值...]}。"""
    param_grid = {
        k: v for k, v in (config.get("param_grid") or {}).items()
        if k in _GRID_PARAM_KEYS and isinstance(v, list) and v
    }
    if not param_grid:
        raise ValueError("param_grid 为空或参数名无效，"
                         f"支持: {', '.join(sorted(_GRID_PARAM_KEYS))}")

    keys = sorted(param_grid.keys())
    combos = list(itertools.product(*(param_grid[k] for k in keys)))
    if len(combos) > _MAX_COMBOS:
        raise ValueError(f"参数组合数 {len(combos)} 超过上限 {_MAX_COMBOS}，请减少候选值")

    task_id = uuid.uuid4().hex[:12]
    _grid_tasks[task_id] = {
        "status": "running",
        "progress": {"done": 0, "total": len(combos), "message": "初始化..."},
        "results": [],
        "created_at": datetime.now().isoformat(),
    }

    def _worker():
        from backend.engine.backtest import BacktestEngine
        task = _grid_tasks[task_id]
        try:
            for i, combo in enumerate(combos):
                params = dict(zip(keys, combo))
                # 基础 risk_overrides（如 stop_loss_mode=atr）+ 本组合的搜索参数
                overrides = dict(config.get("risk_overrides") or {})
                overrides.update({
                    k: params[k] for k in
                    ("stop_loss_pct", "take_profit_pct", "max_stocks", "atr_stop_multiplier")
                    if k in params
                })
                bt_config = {
                    "start_date": config["start_date"],
                    "end_date": config["end_date"],
                    "initial_cash": config.get("initial_cash", 1_000_000),
                    "universe": config.get("universe", []),
                    "top_n": params.get("top_n", config.get("top_n", 3)),
                    "factor_weights": config.get("factor_weights") or None,
                    "risk_overrides": overrides,
                }
                task["progress"] = {
                    "done": i, "total": len(combos),
                    "message": f"组合 {i+1}/{len(combos)}: {params}",
                }
                engine = BacktestEngine(bt_config)
                result = engine.run(f"{task_id}-{i}")
                task["results"].append({
                    "params": params,
                    "metrics": result.get("metrics", {}),
                })
            # 按夏普降序排名
            task["results"].sort(
                key=lambda r: r["metrics"].get("sharpe", -999), reverse=True)
            task["progress"] = {"done": len(combos), "total": len(combos), "message": "完成"}
            task["status"] = "done"
        except Exception as e:
            logger.error("网格搜索 %s 失败: %s", task_id, e, exc_info=True)
            task["status"] = "error"
            task["error"] = str(e)

    threading.Thread(target=_worker, daemon=True).start()
    return task_id


def get_grid_task(task_id: str) -> dict | None:
    return _grid_tasks.get(task_id)
