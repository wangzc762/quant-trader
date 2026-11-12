"""执行层指标：把「买不起一手」这类静默丢单变成日报里看得见的一行。

背景（2026-11-12 实盘）：账户 5,600 元，单标上限 = 总资产 × max_position_pct(20%)
× 大盘系数(0.5) ≈ 558 元；一手 100 股 → 股价 > 5.58 元的票根本买不起。调度器在
`backend/scheduler.py::_enrich_signal_decision` 里给这类买入写一条
`decision_status="资金不足以成手"` 的决策记录（落在 `backend/storage.py` 的
signals 表），但此前没有任何汇总：日报上看不出「今天有几个名额是被钱吃掉的」。

本模块只做**纯计算**：不连库、不发网络请求、不读全局配置。记录由调用方取好后
传进来（日报侧是 `backend.job_defs._exec_stats_for_report`），因此单测可以用
假记录跑，也方便以后从别的数据源（台账、回测产物）复用。

字段名以 `backend/scheduler.py` / `backend/storage.py::save_signal` 为准（不猜）：

- ``action``：`backend.models.Action` 的中文值，买入 = ``"买入"``；
- ``decision_stage``：``executable`` / ``blocked`` / ``watch`` / ``confirmed`` /
  ``error``；
- ``decision_status``：中文结论，如 ``"资金不足以成手"``；
- ``decision_reason`` / ``exec_reason``：人话理由（含金额、『一手』等关键词）；
- ``exec_status``：``filled`` / ``rejected`` / ``not_executed``，由模拟盘撮合
  （`backend/engine/paper.py`）或实盘对账（`backend/engine/execution_sync.py`）
  写入；老台账/只写决策的记录没有这一列。

统计口径（与 `backend/engine/backtest.py` 的 ``lot_size_skips`` / ``cash_skips``
对齐，但这里统计的是「决策记录」而不是回测撮合）：

- 成交：``action`` 为买入，且（记录里有 ``exec_status`` 时）只认 ``filled``；
  没有该列的老记录退回 ``decision_stage == "executable"``（决策层「可执行」）。
- 买不起一手：买入被一手门槛挡住（实盘「资金不足以成手」、候选路径「资金不足
  或低于一手」、撮合拒单「数量不足一手」）。
- 现金不足：撮合层明确因账户现金不够拒单（「现金不足」「资金不足（需…）」），
  不含一手门槛；同一条记录两类词都沾时按「一手门槛」算（单标上限比账户现金
  更常是卡死名额的那个约束）。
- 未分配额度：选股那一步就没分到买入额度（「选股未分配买入额度」），单独一桶，
  免得把它算进「现金不足」误导读账户余额的人。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

__all__ = ["STATUS_UNKNOWN", "format_exec_line", "summarize_decisions"]

#: ``decision_status`` 缺失或为空时的分桶名，保证统计总数与分桶之和一致。
STATUS_UNKNOWN = "（未标注）"

#: 买入的 action 取值：中文枚举值（实盘/模拟盘台账）+ 英文写法（外部导入的台账）。
_BUY_ACTIONS = frozenset({"买入", "buy"})

#: 「一手门槛」判定词。实盘写「资金不足以成手」；候选路径写「资金不足或低于
#: 一手」；模拟盘撮合拒单写「数量不足一手」。
_LOT_MARKERS = ("一手", "成手")

#: 「账户现金不够」判定词（撮合层拒单文案，见 `backend/engine/paper.py`）。
_CASH_MARKERS = ("现金不足", "资金不足", "可用资金")

#: 「选股没发额度」判定词（B 路径「选股未分配买入额度」）。
_ALLOC_MARKERS = ("未分配", "额度")

_EXEC_FILLED = "filled"
_EXEC_REJECTED = "rejected"
_STAGE_EXECUTABLE = "executable"
_STAGE_BLOCKED = "blocked"


def _field(record: Any, name: str) -> Any:
    """取一条记录的字段；记录可能是 dict（storage 行）也可能是信号对象。"""
    if isinstance(record, Mapping):
        return record.get(name)
    return getattr(record, name, None)


def _is_record(record: Any) -> bool:
    """判断一个元素像不像决策记录：dict 或带 action/decision_status 的对象。"""
    if isinstance(record, Mapping):
        return True
    return hasattr(record, "action") or hasattr(record, "decision_status")


def _status_of(record: Any) -> str:
    """取 ``decision_status`` 并归一成非空字符串，缺失记 ``（未标注）``。"""
    raw = _field(record, "decision_status")
    text = str(raw).strip() if raw is not None else ""
    return text or STATUS_UNKNOWN


def _action_of(record: Any) -> str:
    """取 ``action`` 并归一：枚举取 value，小写去空白（"买入" / "buy"）。"""
    raw = _field(record, "action")
    value = getattr(raw, "value", raw)
    return str(value or "").strip().lower()


def _is_buy(record: Any) -> bool:
    return _action_of(record) in _BUY_ACTIONS


def _is_filled(record: Any) -> bool:
    """买入是否成交/可执行：有 ``exec_status`` 只认 ``filled``，否则看 stage。"""
    exec_status = str(_field(record, "exec_status") or "").strip().lower()
    if exec_status:
        return exec_status == _EXEC_FILLED
    stage = str(_field(record, "decision_stage") or "").strip().lower()
    return stage == _STAGE_EXECUTABLE


def _skip_kind(record: Any) -> str | None:
    """把一次「买不进去」归到 ``lot`` / ``cash`` / ``alloc``，不属于任何一桶返回 None。

    只认执行层的两类证据：决策阶段被拦下（``blocked``），或撮合层明确拒单
    （``exec_status == "rejected"``）；``watch`` / ``confirmed`` / ``error`` 这类
    还在等人工确认或分析失败的记录不算丢单。
    """
    if _is_filled(record):
        return None
    exec_status = str(_field(record, "exec_status") or "").strip().lower()
    stage = str(_field(record, "decision_stage") or "").strip().lower()
    if exec_status != _EXEC_REJECTED and stage != _STAGE_BLOCKED:
        return None
    text = " ".join(
        str(_field(record, name) or "")
        for name in ("decision_status", "decision_reason", "exec_reason")
    )
    if any(marker in text for marker in _LOT_MARKERS):
        return "lot"
    if any(marker in text for marker in _CASH_MARKERS):
        return "cash"
    if any(marker in text for marker in _ALLOC_MARKERS):
        return "alloc"
    return None


def summarize_decisions(records: Iterable[Any] | None) -> dict[str, Any]:
    """统计一批决策记录，返回可直接交给 :func:`format_exec_line` 的字典。

    Args:
        records: 决策记录序列（``storage.list_signals`` 返回的 dict 或带同名
            属性的信号对象）；``None`` / 空列表按「没有记录」处理。不是记录的
            元素（字符串、None 等）会被跳过，不影响总数。

    Returns:
        ``{"total", "by_status", "buy_total", "buy_ok", "lot_skips",
        "cash_skips", "alloc_skips", "other_skips"}``：

        - ``total``：有效记录数；
        - ``by_status``：按 ``decision_status`` 分桶计数，缺失/空值记
          ``（未标注）``；按次数倒序排列（次数相同按名字），保证输出稳定；
        - ``buy_total``：``action`` 为买入的记录数；
        - ``buy_ok``：买入且成交/可执行的条数（口径见 :func:`_is_filled`）；
        - ``lot_skips``：被「一手门槛」挡掉的买入；
        - ``cash_skips``：撮合层因账户现金不足拒掉的买入（不含一手门槛）；
        - ``alloc_skips``：选股那一步就没分到额度的买入；
        - ``other_skips``：买入但没成交、又不属于上面三桶的余量（风控拦截、
          等人工确认、分析失败……）。**它保证 ``buy_total == buy_ok +
          lot + cash + alloc + other``**，否则「今天有几个买入信号消失」
          在日报上仍然不可对账。

    纯函数：不改动传入的记录（不写入、不排序原列表），也不做任何 IO。
    """
    rows = [record for record in (records or []) if _is_record(record)]

    by_status: Counter[str] = Counter(_status_of(record) for record in rows)
    buy_total = 0
    buy_ok = 0
    skip_counts = {"lot": 0, "cash": 0, "alloc": 0}

    for record in rows:
        if not _is_buy(record):
            continue
        buy_total += 1
        if _is_filled(record):
            buy_ok += 1
            continue
        kind = _skip_kind(record)
        if kind is not None:
            skip_counts[kind] += 1

    return {
        "total": len(rows),
        "by_status": dict(
            sorted(by_status.items(), key=lambda item: (-item[1], item[0]))
        ),
        "buy_total": buy_total,
        "buy_ok": buy_ok,
        "lot_skips": skip_counts["lot"],
        "cash_skips": skip_counts["cash"],
        "alloc_skips": skip_counts["alloc"],
        # 余量：买入信号既没成交、也不在任何一个已知原因里（风控拦截、待确认等）。
        # 用 max(0, ...) 兜住「历史台账把同一条记录既算成交又算丢单」这种脏数据。
        "other_skips": max(
            0,
            buy_total - buy_ok - skip_counts["lot"]
            - skip_counts["cash"] - skip_counts["alloc"],
        ),
    }


def _count(stats: Mapping[str, Any], key: str) -> int:
    """从统计字典里取一个非负整数；缺键/None/非数字一律按 0，避免日报被脏数据弄挂。"""
    try:
        return max(int(stats.get(key) or 0), 0)
    except (TypeError, ValueError):
        return 0


def format_exec_line(stats: Mapping[str, Any] | None) -> str:
    """把 :func:`summarize_decisions` 的结果排成一行中文；全 0 时返回空串。

    Args:
        stats: 统计字典（允许缺键，缺的按 0 处理）；``None`` 视为没有统计。

    Returns:
        形如 ``"执行层：决策 12 条，成交 3 笔，买不起一手 7 次，现金不足 2 次"``
        的一行；没有任何非零项时返回 ``""``（日报据此一个字符都不追加）。

    ``other_skips``（买入但没成交、原因不在三桶里）排在三桶之后，写成
    「其他未成交 N 次」—— 它的用途是让「有买入信号、报表却什么都没发生」这种
    情况可见（风控拦截、等人工确认都落在这一桶）。

    中文没有单复数，所以「边界」只指 0 / 1 / 多与批量计数：计数为 0 的短语不
    输出，负数与 ``None`` 按 0 处理，计数一律取整数部分。
    """
    if not isinstance(stats, Mapping):
        return ""

    total = _count(stats, "total")
    buy_ok = _count(stats, "buy_ok")
    lot_skips = _count(stats, "lot_skips")
    cash_skips = _count(stats, "cash_skips")
    alloc_skips = _count(stats, "alloc_skips")
    other_skips = _count(stats, "other_skips")

    parts: list[str] = []
    if total:
        parts.append(f"决策 {total} 条")
    if buy_ok:
        parts.append(f"成交 {buy_ok} 笔")
    if lot_skips:
        parts.append(f"买不起一手 {lot_skips} 次")
    if cash_skips:
        parts.append(f"现金不足 {cash_skips} 次")
    if alloc_skips:
        parts.append(f"未分配额度 {alloc_skips} 次")
    if other_skips:
        parts.append(f"其他未成交 {other_skips} 次")
    if not parts:
        return ""
    return "执行层：" + "，".join(parts)
