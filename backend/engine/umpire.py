"""ML 交易裁判（Umpire）：从回测历史学习，否决低胜率买入信号。

灵感来自 Abu 量化的裁判系统：主策略产生信号后，用机器学习模型
基于历史回测的盈亏结果做二次审查，拦截特征上接近历史亏损交易的信号。
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from threading import Lock

logger = logging.getLogger(__name__)

MODEL_PATH = Path("data/umpire_model.joblib")

_instance = None
_lock = Lock()


def get_umpire() -> "UmpireFilter":
    global _instance
    with _lock:
        if _instance is None:
            _instance = UmpireFilter()
        return _instance


class UmpireFilter:
    def __init__(self):
        self._bundle: dict | None = None
        self._load()

    @property
    def available(self) -> bool:
        return self._bundle is not None

    @property
    def reason(self) -> str:
        """不可用时的原因。这条「二次审查」缺席必须能说明白，否则台账上
        「审查通过」和「根本没有审查」没有区别。"""
        if self._bundle is not None:
            return ""
        if not MODEL_PATH.exists():
            return f"裁判模型未训练（{MODEL_PATH} 不存在）"
        return self._load_error or "裁判模型加载失败"

    def _load(self):
        self._load_error = ""
        if not MODEL_PATH.exists():
            return
        try:
            import joblib
            self._bundle = joblib.load(MODEL_PATH)
            logger.info("Umpire 模型已加载: %s 样本, 准确率 %.1f%%",
                        self._bundle.get("n_samples"), self._bundle.get("accuracy", 0) * 100)
        except Exception as e:
            logger.error("Umpire 模型加载失败: %s", e)
            self._bundle = None
            self._load_error = f"裁判模型加载失败：{e}"

    # ── 训练 ─────────────────────────────────────────────────────────

    def train(self, min_samples: int = 30, veto_threshold: float = 0.4,
              min_positives: int = 20) -> dict:
        """从 MongoDB 回测结果构建训练集并训练 LightGBM。

        Returns:
            {n_samples, accuracy, win_ratio, feature_importance, trained_at}

        Raises:
            ValueError: 样本不足（总数或盈利样本不足）
        """
        X, y = self._build_dataset()
        if len(X) < min_samples:
            raise ValueError(
                f"训练样本不足：当前 {len(X)} 笔已平仓交易（含特征），"
                f"至少需要 {min_samples} 笔。请先多跑几次长区间回测。")
        pos = int(sum(y))
        neg = len(y) - pos
        # 盈利样本太少时，模型学到的只是「绝大多数交易不赚钱」的先验：
        # 概率全落在 base_rate 附近，任何固定阈值（0.4）都会把买入全否决。
        # 2026-10-27 生产实测：95 笔里只有 12 笔盈利（12.6%），这种模型
        # 训练出来的效果是「永久停牌」，比没有裁判更糟 —— 宁可继续说
        # 「证据不足」，也不要给一个假裁判。
        if pos < min_positives:
            raise ValueError(
                f"盈利样本不足：当前 {len(X)} 笔里只有 {pos} 笔盈利"
                f"（胜率 {pos / len(X):.1%}），至少需要 {min_positives} 笔盈利样本。"
                "样本这么偏时训出的模型会把所有买入都判成低概率 —— 那不是裁判，是停牌。")

        import numpy as np
        import pandas as pd
        from lightgbm import LGBMClassifier
        from sklearn.model_selection import cross_val_score
        from backend.engine.qbot_strategies import FEATURE_NAMES

        X_arr = pd.DataFrame(X, columns=FEATURE_NAMES).astype(float)
        y_arr = np.array(y, dtype=int)
        base_rate = float(y_arr.mean())

        model = LGBMClassifier(
            n_estimators=120, max_depth=4, learning_rate=0.08,
            num_leaves=15, min_child_samples=5,
            subsample=0.9, colsample_bytree=0.9,
            # 类别极不均衡时把正例权重抬起来，否则输出概率被先验压死，
            # predict() 的阈值再合理也没用。
            scale_pos_weight=min(max(neg / max(pos, 1), 1.0), 20.0),
            verbose=-1, random_state=42,
        )
        # 交叉验证估计泛化准确率（样本少时折数取 3）
        folds = 5 if len(X) >= 100 else 3
        try:
            scores = cross_val_score(model, X_arr, y_arr, cv=folds, scoring="accuracy")
            accuracy = float(scores.mean())
        except Exception:
            accuracy = 0.0
        model.fit(X_arr, y_arr)

        importance = {
            name: int(imp)
            for name, imp in zip(FEATURE_NAMES, model.feature_importances_)
        }
        bundle = {
            "model": model,
            "feature_names": FEATURE_NAMES,
            "n_samples": len(X),
            "positives": pos,
            "win_ratio": round(base_rate, 3),
            "base_rate": round(base_rate, 4),
            "accuracy": round(accuracy, 3),
            "veto_threshold": veto_threshold,
            "feature_importance": importance,
            "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        import joblib
        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(bundle, MODEL_PATH)
        self._bundle = bundle
        logger.info("Umpire 训练完成: %d 样本, CV准确率 %.1f%%", len(X), accuracy * 100)

        return {k: v for k, v in bundle.items() if k != "model"}

    def _build_dataset(self) -> tuple[list, list]:
        """从回测订单构建 (X, y)：买入特征 → 该笔交易最终是否盈利。"""
        from backend.db import get_db
        from backend.engine.qbot_strategies import FEATURE_NAMES

        db = get_db()
        if db is None:
            return [], []

        X, y = [], []
        for doc in db["backtest_results"].find({"status": "done"}, {"orders": 1}):
            pending: dict[str, list[dict]] = {}
            for o in doc.get("orders", []):
                code = o.get("code")
                if o.get("action") == "买入" and o.get("features"):
                    pending.setdefault(code, []).append(o["features"])
                elif o.get("action") == "卖出" and o.get("pnl") is not None:
                    feats_list = pending.get(code)
                    if feats_list:
                        feats = feats_list.pop(0)
                        X.append([float(feats.get(n, 0)) for n in FEATURE_NAMES])
                        y.append(1 if o["pnl"] > 0 else 0)
        return X, y

    # ── 预测 ─────────────────────────────────────────────────────────

    def predict(self, features: dict) -> dict | None:
        """对一组特征做裁决。返回 {verdict, probability, reason}，模型不可用返回 None。"""
        if not self.available:
            return None
        try:
            import pandas as pd
            names = self._bundle["feature_names"]
            X = pd.DataFrame([[float(features.get(n, 0)) for n in names]], columns=names)
            proba = float(self._bundle["model"].predict_proba(X)[0, 1])
            # 阈值不能低于无条件胜率：低于「什么都不看就买」的水平才该否决。
            # 只写死 0.4 时，样本胜率 12.6% 的模型会把所有买入都否决掉。
            base_rate = float(self._bundle.get("base_rate") or 0.0)
            threshold = max(float(self._bundle.get("veto_threshold", 0.4)), base_rate)
            if proba < threshold:
                verdict, reason = "veto", f"预测盈利概率 {proba:.0%}，低于阈值 {threshold:.0%}"
            else:
                verdict, reason = "pass", f"预测盈利概率 {proba:.0%}"
            return {"verdict": verdict, "probability": round(proba, 3), "reason": reason}
        except Exception as e:
            logger.warning("Umpire 预测异常: %s", e)
            return None

    def judge(self, code: str, instrument_type: str | None = None) -> dict | None:
        """提取当前特征并裁决。特征提取失败或模型不可用返回 None（放行）。"""
        if not self.available:
            return None
        from backend.engine.qbot_strategies import extract_features
        feats = extract_features(str(code).split(".")[0].zfill(6), instrument_type)
        if not feats:
            return None
        return self.predict(feats)

    # ── 状态 ─────────────────────────────────────────────────────────

    def status(self) -> dict:
        n_available, positives = 0, 0
        try:
            X, y = self._build_dataset()
            n_available = len(X)
            positives = int(sum(y))
        except Exception:
            pass
        if not self.available:
            return {"trained": False, "available_samples": n_available,
                    "available_positives": positives,
                    "reason": self.reason,
                    "min_positives": 20}
        b = self._bundle
        return {
            "trained": True,
            "n_samples": b.get("n_samples"),
            "positives": b.get("positives"),
            "available_samples": n_available,
            "new_samples": max(n_available - (b.get("n_samples") or 0), 0),
            "win_ratio": b.get("win_ratio"),
            "base_rate": b.get("base_rate"),
            "accuracy": b.get("accuracy"),
            "veto_threshold": b.get("veto_threshold"),
            "feature_importance": b.get("feature_importance"),
            "trained_at": b.get("trained_at"),
        }
