"""到价条件提醒：自定义价格条件，盘中价格同步时检查，触发即邮件通知。

存储：MongoDB price_alerts
{_id, stock_code, name, condition: above|below, target_price,
 note, enabled, created_at, triggered_at, triggered_price}
触发后自动置 enabled=False（一次性），可在前端重新启用。
"""
from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def list_alerts() -> list[dict]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return []
        docs = list(db["price_alerts"].find({}).sort("created_at", -1))
        for d in docs:
            d["_id"] = str(d["_id"])
        return docs
    except Exception as e:
        logger.error("读取到价提醒失败: %s", e)
        return []


def create_alert(data: dict) -> str:
    from backend.db import get_db
    db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用")
    doc = {
        "stock_code": str(data["stock_code"]).split(".")[0].zfill(6),
        "name": data.get("name", ""),
        "condition": data["condition"],           # above / below
        "target_price": float(data["target_price"]),
        "note": data.get("note", ""),
        "enabled": True,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "triggered_at": None,
        "triggered_price": None,
    }
    result = db["price_alerts"].insert_one(doc)
    return str(result.inserted_id)


def delete_alert(alert_id: str) -> bool:
    from bson import ObjectId
    from backend.db import get_db
    db = get_db()
    if db is None:
        return False
    return db["price_alerts"].delete_one({"_id": ObjectId(alert_id)}).deleted_count > 0


def toggle_alert(alert_id: str, enabled: bool) -> bool:
    from bson import ObjectId
    from backend.db import get_db
    db = get_db()
    if db is None:
        return False
    update = {"enabled": enabled}
    if enabled:   # 重新启用时清掉旧触发记录
        update.update({"triggered_at": None, "triggered_price": None})
    return db["price_alerts"].update_one(
        {"_id": ObjectId(alert_id)}, {"$set": update}).modified_count > 0


def is_triggered(condition: str, target: float, price: float) -> bool:
    """触发判断（纯函数，可单测）。"""
    if condition == "above":
        return price >= target
    if condition == "below":
        return price <= target
    return False


def check_alerts() -> dict:
    """检查所有启用中的提醒，触发即标记 + 邮件（由价格同步任务调用）。

    返回扫描账本 `{active, priced, fired, unpriced}`。行情源没返回价格时不能
    静默 `return` —— 用户设了「跌破 X 提醒我」却没被检查，和没设是一样的。
    """
    from backend.db import get_db
    from backend.feed import get_batch_prices

    db = get_db()
    if db is None:
        return {"active": 0, "priced": 0, "fired": 0, "unpriced": []}
    active = list(db["price_alerts"].find({"enabled": True}))
    if not active:
        return {"active": 0, "priced": 0, "fired": 0, "unpriced": []}

    codes = list({a["stock_code"] for a in active})
    prices = get_batch_prices(codes)
    if not prices:
        logger.warning("[到价提醒] %d 条启用中的提醒本次没有检查：行情源没有返回任何价格",
                       len(active))
        return {"active": len(active), "priced": 0, "fired": 0,
                "unpriced": sorted(codes)}

    fired = []
    unpriced = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for a in active:
        price = prices.get(a["stock_code"])
        if not price or price <= 0:
            unpriced.append(a["stock_code"])
            continue
        if is_triggered(a["condition"], float(a["target_price"]), float(price)):
            db["price_alerts"].update_one(
                {"_id": a["_id"]},
                {"$set": {"enabled": False, "triggered_at": now,
                          "triggered_price": float(price)}})
            a["triggered_price"] = float(price)
            fired.append(a)

    if unpriced:
        logger.warning("[到价提醒] %d 条提醒取不到价格，本次没有判断：%s",
                       len(unpriced), "、".join(sorted(set(unpriced))[:6]))
    if fired:
        logger.warning("[到价提醒] %d 条触发: %s", len(fired),
                       [f"{a['stock_code']}{'≥' if a['condition']=='above' else '≤'}{a['target_price']}" for a in fired])
        try:
            from backend.engine.email_sender import send_price_alert
            send_price_alert(fired)
        except Exception as e:
            logger.error("到价提醒邮件失败: %s", e)
    return {"active": len(active), "priced": len(active) - len(unpriced),
            "fired": len(fired), "unpriced": sorted(set(unpriced))}
