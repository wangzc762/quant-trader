# -*- coding: utf-8 -*-
"""重启守卫的纯计算层：把调度表展开成窗口，判断「此刻是否在窗口内」。

背景
----
生产容器里的调度器按 :data:`backend.schedule_spec.DEFAULT_SCHEDULE` 的时刻跑
任务。运维 ``docker restart`` 时若正好有任务在跑，进程会被腰斩，下次启动那条
运行记录会被标成 ``StaleRun`` 失败。所以重启前要先问一句：现在是不是刚好处在
某个任务的调度窗口里。本模块只回答这个问题，**不连数据库、不读环境变量、
不发网络请求、不打印任何东西**，方便在容器外、CI、shell 包装脚本里直接调用。

判定口径
--------
* 窗口是 ``[任务开始, 任务开始 + slack)``，左闭右开。``slack`` 默认
  :data:`DEFAULT_SLACK_MINUTES` 分钟，是一个保守的「可能还在跑」长度。
* ``days`` 只认三个值：``"*"``（每天）、``"mon-fri"``（周一至周五）、
  ``"sat"``（周六）。其它值（含大小写不同的写法）一律视为永不匹配 ——
  不猜运维的意图，也不抛异常。
* 跨午夜窗口用「分钟数 + 1440」比较；``end_minutes`` 允许大于 1440
  （23:50 + 30 = 1460），``start`` / ``end`` 字符串仍按 24 小时制显示
  （``23:50`` / ``00:20``）。
* ``now`` 只看传入 ``datetime`` 的本地字段（``weekday()`` / ``hour`` /
  ``minute``），**不做时区换算**，由调用方负责给本地时间。
* 文本宽度按仓库统一口径：``unicodedata.east_asian_width`` 的 ``W`` / ``F``
  算 2 列，其余（含 ambiguous 的 ``…`` / ``–``）算 1 列，上限 100 列。

坏输入一律降级
--------------
调度表来自配置文件，可能是手改坏的。所有入口对坏输入都返回空值而不是抛异常：
:func:`parse_entry` 返回 ``None``、:func:`schedule_windows` 跳过坏项、
:func:`window_for` 返回 ``None``、:func:`format_window_line` 返回空串。
守卫自己炸掉，会让运维在事故现场失去判断依据。
"""
from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from datetime import datetime

#: 默认窗口长度（分钟）：任务开始后这么久都算「可能还在跑」。
DEFAULT_SLACK_MINUTES = 15

#: 运维提示的显示宽度上限（终端列数，CJK 算 2 列）。
MAX_LINE_WIDTH = 100

_MINUTES_PER_DAY = 24 * 60


def _is_int(value) -> bool:
    """真正的 int；``bool`` 是 ``int`` 的子类，必须单独排掉。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _days_match(days: str, weekday: int) -> bool:
    """``days`` 是否覆盖这个 ``weekday()``（周一 0、周日 6）。

    只认白名单。未列出的值一律不匹配，避免把 ``"sun"`` / ``"MON-FRI"``
    这类拼写差异误当成匹配 —— 漏判只是少提示一次，误判会让运维以为
    很安全。
    """
    if days == "*":
        return True
    if days == "mon-fri":
        return weekday < 5
    if days == "sat":
        return weekday == 5
    return False


def _clock(total_minutes: int) -> str:
    """分钟数 → ``HH:MM``；超过一天的按 24 小时取模（跨午夜显示 ``00:20``）。"""
    minutes = total_minutes % _MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_entry(entry) -> tuple[int, int, str] | None:
    """把一条调度项解析成 ``(hour, minute, days)``；非法输入返回 ``None``。

    合法条件（缺一不可）：

    * ``entry`` 是 ``Mapping``；
    * ``hour`` 是 0-23 的整数；
    * ``minute`` 是 0-59 的整数；
    * ``days`` 是 ``str``。

    ``bool`` 虽然通过 ``isinstance(x, int)``，但 ``True`` / ``False`` 不是
    有意义的小时或分钟，按非法处理。``days`` 只校验类型，具体取值交给
    :func:`window_for` —— 未知值意味着「永不匹配」，不是「解析失败」。
    """
    if not isinstance(entry, Mapping):
        return None
    hour = entry.get("hour")
    minute = entry.get("minute")
    days = entry.get("days")
    if not _is_int(hour) or not 0 <= hour <= 23:
        return None
    if not _is_int(minute) or not 0 <= minute <= 59:
        return None
    if not isinstance(days, str):
        return None
    return hour, minute, days


def schedule_windows(schedule, *, slack_minutes=DEFAULT_SLACK_MINUTES) -> list[dict]:
    """把整个调度表展开成窗口列表，按开始时间升序。

    每个窗口的键是 ``job`` / ``start`` / ``end`` / ``days`` /
    ``start_minutes`` / ``end_minutes``。``end_minutes`` 可以大于 1440，
    表示窗口跨过午夜；``start`` / ``end`` 字符串始终是 24 小时制。

    * ``schedule`` 不是 ``Mapping`` → 返回 ``[]``；
    * 某一项非法（见 :func:`parse_entry`）→ 跳过该项，其它照常；
    * ``slack_minutes`` 不是正整数（含 ``bool``）→ 回落到
      :data:`DEFAULT_SLACK_MINUTES`；
    * 非 ``str`` 的任务名不是合法的 ``job``，跳过（窗口契约里 ``job`` 是
      ``str``，这里不做 ``str()`` 隐式转换，免得把 ``1`` 和 ``"1"`` 混成
      同一个任务）。

    同一开始时刻的窗口按任务名排序，保证同一份调度表每次展开的顺序都一样。
    """
    if not isinstance(schedule, Mapping):
        return []

    slack = slack_minutes
    if isinstance(slack, bool) or not isinstance(slack, int) or slack <= 0:
        slack = DEFAULT_SLACK_MINUTES

    windows: list[dict] = []
    for job, entry in schedule.items():
        parsed = parse_entry(entry)
        if parsed is None or not isinstance(job, str):
            continue
        hour, minute, days = parsed
        start_minutes = hour * 60 + minute
        end_minutes = start_minutes + slack
        windows.append({
            "job": job,
            "start": _clock(start_minutes),
            "end": _clock(end_minutes),
            "days": days,
            "start_minutes": start_minutes,
            "end_minutes": end_minutes,
        })

    windows.sort(key=lambda window: (window["start_minutes"], window["job"]))
    return windows


def window_for(now, windows) -> dict | None:
    """``now`` 落在哪个窗口里就返回哪个；都不在则返回 ``None``。

    * ``now`` 必须是 :class:`datetime.datetime`（``date`` 不行），否则
      ``None``；
    * 先看 ``days`` 是否匹配，再看时间；
    * 区间左闭右开 ``[start, end)``；跨午夜时把「凌晨的分钟数 + 1440」
      再与 ``start_minutes`` / ``end_minutes`` 比较；
    * 多个窗口重叠时返回 ``start_minutes`` 最小的那个；同开始时刻时返回
      列表里靠前的那个（列表通常来自 :func:`schedule_windows`，已按
      ``(start_minutes, job)`` 排好）。

    ``windows`` 里的坏项（不是 ``Mapping``、缺字段、字段类型不对）直接跳过，
    不让一条脏数据把整次判断变成异常。
    """
    if not isinstance(now, datetime):
        return None
    try:
        candidates = iter(windows)
    except TypeError:
        return None

    now_minutes = now.hour * 60 + now.minute
    weekday = now.weekday()
    best: dict | None = None
    best_start: int | None = None

    for window in candidates:
        if not isinstance(window, Mapping):
            continue
        start_minutes = window.get("start_minutes")
        end_minutes = window.get("end_minutes")
        days = window.get("days")
        if not _is_int(start_minutes) or not _is_int(end_minutes):
            continue
        if not isinstance(days, str) or not _days_match(days, weekday):
            continue

        # 左闭右开；now 在 start 之前时把它看成一觉睡到第二天的凌晨。
        offset = (now_minutes if now_minutes >= start_minutes
                  else now_minutes + _MINUTES_PER_DAY)
        if start_minutes <= offset < end_minutes:
            if best is None or start_minutes < best_start:
                best = window
                best_start = start_minutes

    return best


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列（与仓库其它报表一致）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """字符串的显示宽度（CJK 算 2）；不是 ``len``。"""
    return sum(_char_width(char) for char in text)


def _fit(line: str, width: int = MAX_LINE_WIDTH) -> str:
    """按显示宽度截断，超宽时用 ``…`` 收尾，保证结果 ``<= width`` 列。"""
    if _display_width(line) <= width:
        return line
    if width < 2:  # 只够放省略号时也别返回半行；正常不会走到这里
        return "…"[:width]

    budget = width - 1
    kept: list[str] = []
    used = 0
    for char in line:
        size = _char_width(char)
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def format_window_line(job, start, end) -> str:
    """给运维看的一行中文；任一参数为空串或非 ``str`` 时返回 ``""``。

    形如::

        当前处在 post_market_data 的调度窗口（15:25–15:40），重启会打断它

    中间的 ``–`` 是 en dash（U+2013），不是 ASCII 连字符。整行显示宽度
    不超过 :data:`MAX_LINE_WIDTH`（100 列），超宽时截断并以 ``…`` 收尾。
    """
    for part in (job, start, end):
        if not isinstance(part, str) or not part:
            return ""
    line = f"当前处在 {job} 的调度窗口（{start}–{end}），重启会打断它"
    return _fit(line)
