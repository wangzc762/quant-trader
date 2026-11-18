"""「离恢复买入还差多远」—— 把防御档拆成三个可核对的缺口。

`market_regime` 只回答「现在能不能买」（`allow_buy`）；日报/体检里真正被反复
问到的是「还差多少」。本模块只做换算，**不改判定**：输入就是 `get_regime()` /
`regime_as_of()` 返回的那份 dict，输出三条条件 + 一行结论。

三个缺口（顺序固定，与判定里的三道闸一一对应）：

  均线  `_judge()` 里「双破」才算防御（`close < MA20 and close < MA60`），
        所以只要站上更近的那根就算过 —— 目标是 min(MA20, MA60)。
  回撤  `drawdown >= 10%` 单独也是防御。要回到 10% 以内，要么收盘涨到
        `60 日高点 × 0.9`，要么高点自己回落到 `收盘 / 0.9`。
  宽度  上涨家数占比 `< 20%` 直接把档位压到防御 0 仓（见 `_judge` 尾部），
        历史回放没有宽度快照时按「不阻断」处理。

两条口径必须先说清楚：

1. `drawdown_pct` 在 `_judge()` 里被 `round(..., 2)` 过，用它反推 60 日高点
   （`close / (1 - dd)`）带进来的误差不是 0：以 15.86 为例，真实高点落在
   4725.7~4726.3，反推出 4726.00，收盘缺口的第三位小数会跟着晃（±0.01%）。
   所以这里的数字只用于「还差多少」的展示，**不参与任何下单/风控计算** ——
   真要精确金额，得让上游把未舍入的 high60 一起带出来。
2. 任何缺失、非数值、NaN、inf 一律按「数据缺失（不阻断）」放行（唯一的例外是
   `breadth is None`：那表示真的没有宽度快照，写「市场宽度未知」）：本模块是
   解释器，不是第二道闸门。行情坏了应该由 `degraded` 报警，而不是让它在这里
   顺手把买入永久关掉，更不能抛异常把日报整篇打没。

文字结论之外，`gap_numbers()` 只把同样的三个缺口换算成带符号数字（供时间序列
/ 画图用），不产出文案，也不影响 `resume_conditions()` 的任何输出。
"""
from __future__ import annotations

# 与 market_regime 的阈值保持一致（那边是 DEEP_DRAWDOWN=0.10、宽度 0.20）。
# 这里按「百分数」写，因为输入/输出都是给人看的百分比。
DRAWDOWN_LIMIT_PCT = 10.0
BREADTH_LIMIT_PCT = 20.0

MISSING = "数据缺失（不阻断）"
DRAWDOWN_ANOMALY = "回撤数据异常"


def _num(value) -> float | None:
    """取一个有限浮点数；bool/None/字符串/NaN/inf 一律当「没有这个数」。

    `bool` 要单独挡：它是 int 的子类，`float(True)` 会得到 1.0，而 `True` 出现
    在 `breadth` 里只可能是上游写错了字段。
    NaN 的比较恒为 False，所以 `v > -inf and v < inf` 一条就把 NaN 和 ±inf
    都挡住 —— 不用 import math。
    """
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError：`float(10**400)` 抛它。一个 400 位整数同样属于
        # 「没有这个数」，但它是**数值**类坏输入，不是缺失 —— 都当 None 处理，
        # 且绝不能让它把日报正文或留痕整条打断。
        return None
    if not (v > float("-inf") and v < float("inf")):
        return None
    return v


def _cond(key: str, label: str, ok: bool, detail: str) -> dict:
    """一条条件。键固定为 key/label/ok/detail —— 调用方（日报、体检页）直接取。"""
    return {"key": key, "label": label, "ok": ok, "detail": detail}


def _ma_condition(close: float | None, ma20: float | None,
                  ma60: float | None) -> tuple[dict, str | None]:
    """均线闸：返回 (条件, 缺口短标签)。短标签只在未满足时给。"""
    # close <= 0 也算缺失：下面要拿它做除数，非正数不是指数价格。
    if close is None or ma20 is None or ma60 is None or close <= 0:
        return _cond("ma", "均线", True, MISSING), None

    if close < ma20 and close < ma60:
        # 与 _judge() 的「双破」完全同构：只破一根不拦，两根都在脚下才拦。
        target = min(ma20, ma60)
        gap = (target - close) / close * 100.0
        return (_cond("ma", "均线", False,
                      f"收盘 {close:.2f}，需站上 {target:.2f}（{gap:+.2f}%）"),
                f"均线 {gap:+.2f}%")

    if close > ma20 and close > ma60:
        return _cond("ma", "均线", True, "已站上 MA20 与 MA60"), None
    if close > ma20:
        # 只破 MA60：判定里 ok（不是双破），文案就只说站上了 MA20。
        return _cond("ma", "均线", True, f"已站上 MA20 {ma20:.2f}"), None
    if close > ma60:
        # 只站上 MA60（MA20 还在头上）。ok 仍为真，但不能写成「已站上 MA20」，
        # 否则日报会替一个没发生的事背书。
        return (_cond("ma", "均线", True,
                      f"已站上 MA60 {ma60:.2f}，仍在 MA20 {ma20:.2f} 下方"),
                None)
    # 退化边界：ok 为真只可能是 close == ma20（或 close == ma60）。
    return (_cond("ma", "均线", True,
                  f"收盘 {close:.2f} 与 MA20 {ma20:.2f} 持平，未站上 MA60 {ma60:.2f}"),
            None)


def _drawdown_condition(close: float | None,
                        drawdown_pct: float | None) -> tuple[dict, str | None]:
    """回撤闸：`drawdown_pct < 10` 才算过（等于 10.00 不算）。"""
    if close is None or close <= 0 or drawdown_pct is None:
        return _cond("drawdown", "回撤", True, MISSING), None

    dd = drawdown_pct / 100.0
    if dd >= 1.0:
        # 反推高点要除以 (1-dd)：dd == 1 是 ZeroDivisionError，dd > 1 会得到
        # 负的「高点」和 inf% 的缺口 —— 一个都不可能进日报。
        return _cond("drawdown", "回撤", False, DRAWDOWN_ANOMALY), "回撤 数据异常"
    if dd < 0:
        # 收盘高于 60 日高点：dict 内部不自洽。这里放行（不是双破那种硬信号），
        # 只把问题写在 detail 上；否则一个坏数就能把买入关掉。
        return _cond("drawdown", "回撤", True, "回撤数据异常（不阻断）"), None

    if drawdown_pct < DRAWDOWN_LIMIT_PCT:
        return _cond("drawdown", "回撤", True,
                     f"回撤 {drawdown_pct:.2f}%（<10%）"), None

    # 反推 60 日高点，再给出两条等价路径：收盘涨上去，或高点跌下来。
    high60 = close / (1.0 - dd)
    close_needed = high60 * 0.9
    gap = (close_needed - close) / close * 100.0
    peak_needed = close / 0.9
    if round(gap, 2) <= 0.0:
        # dd 恰好 10.00%（dd 由上游 round 到 2 位，所以这是唯一能出现「缺口为 0
        # 但没低于 10%」的情形）：收盘价已经等于「回到 9 折」所需的价位，但判定是
        # `dd >= 10` 即防御 —— 此时该等的是高点回落，不是收盘再涨。
        # 写成「+0.00%」会让人读成「已经满足」，这里改成明确的一句话。
        return (_cond("drawdown", "回撤", False,
                      f"回撤 {drawdown_pct:.2f}%，已到上限："
                      f"需 60 日高点回落到 ≤{peak_needed:.2f}（收盘再涨不再改善）"),
                "回撤 已到上限")
    detail = (f"回撤 {drawdown_pct:.2f}%，需低于 10%：收盘 ≥{close_needed:.2f}"
              f"（{gap:+.2f}%）或 60 日高点回落到 ≤{peak_needed:.2f}")
    return _cond("drawdown", "回撤", False, detail), f"回撤 {gap:+.2f}%"


def _breadth_condition(breadth) -> tuple[dict, str | None]:
    """宽度闸：`>= 20%` 才算过；None 表示没数据，不阻断。"""
    if breadth is None:
        return _cond("breadth", "市场宽度", True, "市场宽度未知（不阻断）"), None

    b = _num(breadth)
    if b is None:
        # 有值但取不出有限数（字符串/NaN/inf）：与「没有宽度快照」不是一回事，
        # 按「数据缺失」写，避免把上游写坏的字段说成「市场没数据」。
        return _cond("breadth", "市场宽度", True, MISSING), None

    # 上游两种口径都出现过：`_breadth()` 给小数（0.45），外部快照可能给百分数
    # （45）。以 1.0 为界；注意 1.2 属于百分数口径 = 1.2%，远低于 20%。
    pct = b * 100.0 if b <= 1.0 else b
    if pct >= BREADTH_LIMIT_PCT:
        return _cond("breadth", "市场宽度", True,
                     f"宽度 {pct:.0f}%（≥20%）"), None
    return (_cond("breadth", "市场宽度", False, f"宽度 {pct:.0f}%，需 ≥20%"),
            f"宽度 {BREADTH_LIMIT_PCT - pct:.0f}pp")


def resume_conditions(regime: dict) -> dict:
    """把一份 regime dict 换算成「离恢复买入还差多远」。

    返回 `{"blocked": bool, "conditions": [ma, drawdown, breadth], "line": str}`：
      blocked     `regime == "防御"` 或 `allow_buy is False`。只看这两个字段，
                  不看 `allow_buy_broad`（宽基 ETF 的半仓例外不该让整行结论变绿）。
      conditions  三条永远都返回 —— 即使当前可以买，调用方仍要展示「离下次
                  降档还有多远」/「已经满足几项」。
      line        只在 blocked 且有未满足项时非空，顺序固定 ma→drawdown→breadth。

    纯函数：不读全局、不联网、不抛异常（坏输入降级成「数据缺失」）。
    """
    r = regime if isinstance(regime, dict) else {}
    close = _num(r.get("close"))

    ma_cond, ma_gap = _ma_condition(close, _num(r.get("ma20")), _num(r.get("ma60")))
    dd_cond, dd_gap = _drawdown_condition(close, _num(r.get("drawdown_pct")))
    # breadth 传原始值而不是 _num() 的结果：要区分「没有快照（None）」和
    # 「有值但不是数」，两者给调用方的解释不同（见 _breadth_condition）。
    b_cond, b_gap = _breadth_condition(r.get("breadth"))
    conditions = [ma_cond, dd_cond, b_cond]

    # `allow_buy` 用 `is False` 是为了区分「明确禁止」和「字段缺失/未知」：
    # 缺失时不能猜成禁止（那会把日报写成「不许买」），也不能猜成允许。
    blocked = r.get("regime") == "防御" or r.get("allow_buy") is False
    if not blocked:
        return {"blocked": False, "conditions": conditions, "line": ""}

    # 按 ma→drawdown→breadth 固定顺序拼，None 表示该项没有可展示的数字。
    gaps = [s for s in (ma_gap, dd_gap, b_gap) if s]
    line = "离买入还差：" + "、".join(gaps) if gaps else ""
    return {"blocked": True, "conditions": conditions, "line": line}


def gap_numbers(regime: dict) -> dict:
    """三个带符号的「距离阈值」数字，拿不到给 None（不是 0）。

    返回 `{"ma_gap_pct": float|None, "dd_gap_pp": float|None,
    "breadth_gap_pp": float|None}`，键序固定；只做数值换算，不产出任何文案，
    也不改变 `resume_conditions()` 的返回。

    口径（正 = 还差多少，负 = 已超出多少）：

      ma_gap_pct      `(min(ma20, ma60) - close) / close * 100`。正值 = 收盘
                      还差多少百分比才站上更近的那根均线，负值 = 已站上多少。
                      close/ma20/ma60 任一缺失或非有限数、close <= 0 → None。
      dd_gap_pp       `drawdown_pct - 10`。正值 = 超过 10% 上限几个百分点，
                      负值 = 距上限还剩多少余量。**只依赖 drawdown_pct，不看
                      close** —— 这里不需要反推高点，少一个收盘价不该让整段
                      回撤缺口断掉（文字结论那边缺 close 才只能写「数据缺失」）。
                      drawdown_pct 缺失/非数值/NaN/inf → None；>= 100 或 < 0
                      → None（与 `_drawdown_condition()` 的异常口径一致）。
      breadth_gap_pp  `20 - pct`。两种口径都认：`<= 1.0` 视为小数
                      （0.45 → 45%），否则视为百分数（45 → 45%）。注意 1.2
                      属于百分数口径 = 1.2%，缺口 18.8pp（不是 120%）。
                      breadth 为 None、非数值、NaN/inf、bool → None。

    「真值 0」与「缺失」分得开：`ma_gap_pct == 0.0` 只在 close 恰好等于
    min(ma20, ma60) 时出现；拿不到数字一律 None，绝不拿 0 顶替。坏输入只
    降级、不抛异常（超大整数转 float 的 OverflowError 也按缺失处理）。
    """
    r = regime if isinstance(regime, dict) else {}

    def _safe(key: str) -> float | None:
        # `float(10**400)` 抛 OverflowError，而 `_num()` 只挡 TypeError/ValueError；
        # 一个 400 位整数同样属于「没有这个数」，不能让它打断整条时间序列。
        try:
            return _num(r.get(key))
        except OverflowError:
            return None

    close = _safe("close")
    ma20 = _safe("ma20")
    ma60 = _safe("ma60")

    ma_gap_pct = None
    if close is not None and close > 0 and ma20 is not None and ma60 is not None:
        ma_gap_pct = (min(ma20, ma60) - close) / close * 100.0

    dd = _safe("drawdown_pct")
    dd_gap_pp = None
    if dd is not None and 0.0 <= dd < 100.0:
        # 只看 drawdown_pct 本身：0 ≤ dd < 100 才是能换算的区间。
        dd_gap_pp = dd - DRAWDOWN_LIMIT_PCT

    b = _safe("breadth")
    breadth_gap_pp = None
    if b is not None:
        # 与 `_breadth_condition()` 同一把尺子：<= 1.0 是小数口径，否则百分数。
        pct = b * 100.0 if b <= 1.0 else b
        breadth_gap_pp = BREADTH_LIMIT_PCT - pct

    return {"ma_gap_pct": ma_gap_pct, "dd_gap_pp": dd_gap_pp,
            "breadth_gap_pp": breadth_gap_pp}
