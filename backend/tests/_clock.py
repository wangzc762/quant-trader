"""测试用的「假时钟」小工具。

为什么需要它：仓库里有若干测试的断言建立在「今天」上（体检的 7 天窗口、净值缺口、
日线滞后…）。它们今天绿、换一天可能红，而且红得像代码回归。第 7 轮的实验
（把 `datetime.date` 换成 +365 天的偏移版跑全量）证明这类用例只有极少数，
但每一条都应在测试里**显式钉住时钟**，而不是碰运气。

用法：

    from backend.tests._clock import fixed_date, pin

    with pin(audit_production, date(2026, 11, 4)):
        ...                       # 该模块里 date.today() 返回 2026-11-04

注意：大部分模块写的是 ``from datetime import date``，import 时就把类抓走了，
所以全局替换 ``datetime.date`` 对它们无效 —— 必须 patch **被测模块自己的**
``date`` 属性。这也是本模块只提供 ``pin(module, day)`` 的原因。
"""

from __future__ import annotations

import contextlib
from datetime import date as _date
from typing import Any, Iterator


def fixed_date(day: _date) -> type:
    """返回一个 ``date`` 子类，其 ``today()`` 恒为 ``day``。"""

    if not isinstance(day, _date):
        raise TypeError(f"day 必须是 date，收到 {type(day).__name__}")
    return type("FixedDate", (_date,), {"today": classmethod(lambda cls: day)})


@contextlib.contextmanager
def pin(module: Any, day: _date) -> Iterator[type]:
    """把 ``module.date`` 临时换成固定日期类；退出时恢复。"""

    if not hasattr(module, "date"):
        raise AttributeError(f"{getattr(module, '__name__', module)!r} 没有 date 属性")
    original = module.date
    replacement = fixed_date(day)
    module.date = replacement
    try:
        yield replacement
    finally:
        module.date = original
