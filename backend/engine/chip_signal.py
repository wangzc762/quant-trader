"""筹码分布信号：月检通过后纳入评分投票。

筹码数据由 chip_ingest 本地计算、每日积累。chip_ic 每个月复检一次
各候选因子的 IC / RankIC，同号且 |RankIC| ≥ 0.03 才把最优因子纳入
投票（方向按 IC 符号）。月检不过的月份，筹码因子保持沉默 —— 只度量、
不投票的原则不变，只是把「人工看结果」变成「达标自动启用」。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

logger = logging.getLogger(__name__)

META_COLL = "chip_signal_meta"
_META_ID = "validated"
_VALID_DAYS = 31            # 月检结论有效期，过期自动沉默
_CHIP_KINDS = ("winner_rate", "price_pos", "premium", "concentration")


def monthly_check(save: bool = True) -> dict:
    """月度筹码 IC 检验：达标则记录「最优因子 + 方向」，并纳入权重。"""
    from backend.engine import chip_ic
    r = chip_ic.compute()
    if not isinstance(r, dict) or "因子" not in r:
        return {"error": str(r.get("error", "未知错误"))[:120], "结论": r.get("结论", "")}

    best_name, best_ric = None, 0.0
    for name, d in (r.get("因子") or {}).items():
        ic, ric = d.get("IC"), d.get("RankIC")
        if not isinstance(ic, float) or not isinstance(ric, float):
            continue
        # 与 chip_ic._verdict 同一套判据：IC 与 RankIC 同号且 |RankIC| 达标
        if ic * ric > 0 and abs(ric) >= 0.03 and abs(ric) > abs(best_ric):
            best_name, best_ric = name, ric

    verdict = {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "factor": best_name,
        "rank_ic": best_ric,
        "direction": (1 if best_ric > 0 else -1) if best_name else 0,
        "chip_ic": {k: v for k, v in (r.get("因子") or {}).items()},
        "结论": r.get("结论", ""),
    }
    if best_name:
        logger.info("筹码月检通过：%s RankIC=%+.3f，纳入评分投票",
                    best_name, best_ric)
        _set_factor_weight(best_name, 0.6)
    else:
        logger.info("筹码月检未通过（%s），筹码因子继续只度量不投票",
                    r.get("结论", "")[:60])

    if save:
        try:
            from backend.db import get_db
            db = get_db()
            if db is not None:
                db[META_COLL].update_one({"_id": _META_ID},
                                         {"$set": verdict}, upsert=True)
        except Exception as e:
            logger.warning("筹码月检落库失败: %s", e)
    return verdict


def _set_factor_weight(name: str, weight: float) -> None:
    """把筹码因子加进选股评分权重（0.6 起步，可在策略页再调）。"""
    try:
        from backend.config import get_config, reload_config
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        factor_name = f"筹码分布"
        db["user_config"].update_one(
            {"_id": "settings"},
            {"$set": {f"screening.factor_weights.{factor_name}": weight}},
            upsert=True)
        reload_config()
        logger.info("筹码因子已纳入评分权重：%s = %s", factor_name, weight)
    except Exception as e:
        logger.warning("写入筹码因子权重失败: %s", e)


def _validated() -> dict | None:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db[META_COLL].find_one({"_id": _META_ID})
        if not doc or not doc.get("factor") or not doc.get("direction"):
            return None
        try:
            age = (datetime.now()
                   - datetime.strptime(str(doc["checked_at"])[:19],
                                       "%Y-%m-%d %H:%M:%S")).days
        except Exception:
            age = _VALID_DAYS + 1
        if age > _VALID_DAYS:
            return None
        return doc
    except Exception:
        return None


def chip_signal(code: str, as_of_date: str | None = None):
    """筹码因子投票。月检未通过/结论过期/无数据时返回 None（不参与）。"""
    meta = _validated()
    if not meta:
        return None
    factor = meta.get("factor")
    direction = int(meta.get("direction") or 0)
    if factor not in _CHIP_KINDS or direction == 0:
        return None

    try:
        from backend.db import get_db
        from backend.engine import metrics_store
        db = get_db()
        if db is None:
            return None
        code = str(code).split(".")[0].zfill(6)
        q: dict = {"kind": "chip", "code": code}
        if as_of_date:
            # 回测/IC 会传历史日期 —— 绝不能读比它更新的筹码数据（前瞻偏差）
            q["date"] = {"$lte": as_of_date}
        rows = list(db[metrics_store.COLL].find(
            q, {"date": 1, factor: 1, "_id": 0}
        ).sort("date", -1).limit(60))
        vals = []
        for r in rows:
            try:
                v = float(r.get(factor))
                if v == v:
                    vals.append(v)
            except (TypeError, ValueError):
                continue
        if len(vals) < 20:
            return None
        if not as_of_date and metrics_store.is_live_stale(rows[0].get("date")):
            # 筹码快照断了：这份「历史分位」不是当前的，不能继续投票
            logger.info("筹码 %s 最新一日 %s 已落后，本次不投票",
                        code, rows[0].get("date"))
            return None
        latest = vals[0]
        hist = vals[1:]             # 用自身历史做基准，避免绝对阈值
        below = sum(1 for v in hist if v <= latest)
        pct = below / len(hist)     # 0~1，越大越「处于历史高位」
        vote = (pct - 0.5) * 2 * direction
        return {
            "name": "筹码分布",
            "vote": round(max(-1.0, min(1.0, vote)), 2),
            "reason": f"{factor} 处于自身历史 {pct * 100:.0f}% 分位"
                      f"（月检 RankIC {meta.get('rank_ic', 0):+.3f}）",
        }
    except Exception as e:
        logger.debug("筹码信号计算失败 %s: %s", code, e)
        return None
