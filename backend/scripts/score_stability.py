"""分数稳定性回放：换个「滞后 K 个交易日」的 K 线口径，排名还站得住吗？

为什么需要它
------------
2026-11-24 做过一次对照：同一批 15 只候选，``as_of=2026-11-24`` 与
``as_of=2026-11-17`` 各算一遍技术分，Spearman 只有 **−0.293**，Top5 只重合
**1/5**。也就是说「今天排第一」这件事，很大程度上是「今天的 K 线正好长这样」
的结果 —— 换一周前的口径，名次几乎重排。

一次对照只能说明那一天。这个脚本把同一次测量变成可重复的：从 ``--end`` 往前
逐日取历史筛选文档，每天都拿「当天」和「往前第 ``--lag`` 个交易日」两个口径
重算同一批候选的分数，再按天汇总 Spearman 与 Top-K 重合。于是「排名到底有多
不稳」从一句印象变成一个带天数的分位数。

口径
----
- **交易日历**：``shadow_benchmark.load_trading_dates``（底层是指数
  ``IDX000300`` 的日线日期）。第 K 个前序交易日必须从日历里数，**不能**用
  ``timedelta(days=K)`` —— 周末、长假会让「7 个自然日前」和「5 个交易日前」
  差出两三天，滞后口径当场失真。
- **分数**：``qbot_strategies.evaluate_symbol(code, instrument_type,
  as_of_date=day)`` 的 ``"score"``，且必须**有限**；缺失 / NaN / ±inf /
  bool 一律跳过该代码（``True`` 会被 ``float()`` 当成 1.0，混进来就是一条凭
  空出现的高分记录）。
- **可评估**：同一份文档里，两个口径**都能**算出分数的代码不少于 3 个，才
  算这一天可评估（``MIN_USABLE``）。样本 1~2 个时的 Spearman 只会是 ±1 的
  噪声，不如直接跳过并说明原因。
- **汇总**：``backend.engine.rank_stability`` 的 ``pairwise`` / ``summarize``
  / ``aggregate``（纯函数，同一份代码被其它脚本共用，这里不重复实现）。

只读
----
不写 Mongo、不写文件、不调模型：``load_documents`` 是只读查询，
``evaluate_symbol`` 只读 K 线（生产容器把它指向 ``daily_bars_frozen`` 时才可
横比），其余全是进程内计算。

两种模式
--------
- **文档模式（默认）**：候选来自 ``screening_results`` 的每日筛选文档，与改动
  前逐字节一致。
- **宇宙模式（``--codes-file PATH``）**：候选来自代码清单（复用
  ``basket_replay._read_codes``），每天用**同一批代码**，不再读
  ``screening_results``。取日历上最后 ``--window`` 个交易日（默认 40）作为
  测量日；宇宙模式不传 ``--days``，``--window`` 才决定测量天数。

多档滞后
--------
``--lags 1,2,3,5,10,20`` 一次跑多档（逗号分隔、去重升序）。单档仍可用
``--lag K``；两者同时给是参数错误。多档时文本按 lag 分节，JSON 的 ``rows``
每行带 ``lag``，``aggregate`` 是**第一档**（最小 lag）的汇总，另给
``ladders`` 列出每一档的 ``days/usable/rho_mean/rho_median/top_overlap_mean``。
``ladder()`` 优先取 ``backend.engine.rank_stability.ladder``；该函数尚未落地时
使用本文件的兜底实现（见 ``_fallback_ladder``）。

用法
----
    python -m backend.scripts.score_stability
    python -m backend.scripts.score_stability --days 20 --lag 5
    python -m backend.scripts.score_stability --end 2026-11-24 --k 10
    python -m backend.scripts.score_stability --days 10 --json > stability.json
    python -m backend.scripts.score_stability --codes-file pool.txt --window 40
    python -m backend.scripts.score_stability --codes-file pool.txt --lags 1,2,5,10

退出码
------
0 正常；2 参数不合法（``--days`` / ``--lag`` / ``--lags`` / ``--window`` /
``--k`` / ``--end`` / argparse），以及宇宙模式的代码清单读不到或为空；1 取数
失败（Mongo 读不到、交易日历为空）或**一天都跑不出来**（零个可评估日）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone

from backend.engine.rank_stability import aggregate, summarize

#: 默认回看多少个筛选日。
DEFAULT_DAYS = 10
#: 默认滞后多少个交易日（与 2026-11-24 那次对照一致：11-24 vs 11-17）。
DEFAULT_LAG = 5
#: 默认 Top-K（与生产「前 5 名」口径一致）。
DEFAULT_TOP = 5
#: 宇宙模式默认取日历上最后多少个交易日作为测量日。
DEFAULT_WINDOW = 40
#: 两个口径都可算分的最少代码数；更少的一天没有统计意义。
MIN_USABLE = 3
#: 与 ``rank_stability.aggregate`` 的 verdict 门槛一致：可用天数少于 5 天时
#: 它给 ``insufficient``，这里只负责把同样的门槛说成人话。
MIN_VERDICT_DAYS = 5
#: 东八区（生产按 Asia/Shanghai 切日）。
SHANGHAI = timezone(timedelta(hours=8))
#: 文档 / 日历查询窗口的**最小**自然日跨度；实际按 ``--days``/``--lag`` 放大。
WINDOW_DAYS_MIN = 60

#: 跳过原因（稳定标识，进 JSON；文本输出另配中文标签）。
SKIP_NO_DATE = "no_date"
SKIP_NOT_TRADING = "not_trading_day"
SKIP_NO_LAG_DAY = "no_lag_day"
SKIP_THIN = "thin_candidates"

SKIP_LABELS = {
    SKIP_NO_DATE: "文档没有合法日期",
    SKIP_NOT_TRADING: "文档日不在交易日历里",
    SKIP_NO_LAG_DAY: "交易日历里没有前序第 K 个交易日",
    SKIP_THIN: "两个口径都可算分的候选不足 3 个",
}

TEXT_TITLE = "分数稳定性（同一批候选：当天 vs 滞后 K 个交易日重算）"


# ── 惰性取数：库边界集中在四个薄封装里 ────────────────────────────────────

def load_documents(start: str | None = None,
                   end: str | None = None) -> list[dict]:
    """读 ``screening_results`` 历史文档（只读；惰性 import，单测打桩）。

    顶层 import 会把 ``pymongo`` 拖进来 —— ``--help`` 和整套单测都不该为了
    一句帮助信息去建连。延迟到真正取数时才 import。
    """
    from backend.scripts.recommendation_review import load_documents as _load

    return _load(start, end)


def load_trading_dates(start: str, end: str) -> list[str]:
    """读 ``[start, end]`` 的交易日历（惰性 import，单测打桩）。

    返回空列表表示日历不可用；调用方负责把它变成「一天也跑不了」而不是
    「每天都跳过」—— 后者会被读成「市场没数据」，掩盖掉取数故障。
    """
    from backend.scripts.shadow_benchmark import load_trading_dates as _load

    return _load(start, end)


def load_codes(path: str) -> list[str]:
    """读宇宙模式的代码清单（复用 ``basket_replay._read_codes``）。

    清单格式与 basket_replay / shadow_benchmark 的 ``--pool-file`` 完全一致：
    一行一个代码，``#`` 开头是注释，行尾 ``#`` 之后与逗号之后的内容忽略，
    按首次出现去重。惰性 import 既避免顶层拖依赖，也方便单测打桩。
    """
    from backend.scripts.basket_replay import _read_codes

    return list(_read_codes(path) or ())


def _qbot_strategies():
    """惰性拿 ``qbot_strategies`` 模块（顶层 import 会拉起 pandas 一整条链）。"""
    from backend.engine import qbot_strategies

    return qbot_strategies


def detect_instrument_type(code: str) -> str:
    """按代码前缀判标的类型（ETF 必须走 ETF 分支，否则打分口径不同）。

    复用 ``ab_history_replay._detect_type``：ETF → ``etf_sector``、转债 →
    ``bond_convert``、其余 → ``stock``。宇宙模式的代码清单里混着 ETF（776 只
    池子里约 1/4 是 ETF），一律按 ``stock`` 会把它们送进个股因子链，算出的
    分与线上不是一回事。任何异常都退回 ``stock`` —— 宁可口径保守，也不要
    因为一只代码的类型探测失败让整轮度量中断。
    """
    try:
        from backend.scripts.ab_history_replay import _detect_type

        return _detect_type(code) or "stock"
    except Exception:                         # noqa: BLE001 - 类型探测失败即降级
        return "stock"


def evaluate_symbol(code: str, instrument_type: str | None,
                    day: str) -> dict:
    """按 ``as_of_date=day`` 算一只候选的技术分（薄封装，便于打桩）。"""
    return _qbot_strategies().evaluate_symbol(
        code, instrument_type, as_of_date=day)


# ── 纯函数：分数 / 日期 / 日历 ─────────────────────────────────────────────

def _as_score(value) -> float | None:
    """把各种来源的分数归一成有限 float；不可用返回 None。

    刻意不收 ``bool``：``True`` 会被 ``float()`` 当成 1.0，混进排名就是一条
    凭空的满分记录。NaN / ±inf 同 None —— 它们不是「很大的分」。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)          # 兼容 numpy.float64 / Decimal / "0.61"
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iso_day(value) -> str | None:
    """把日期归一到 ``YYYY-MM-DD``；不合法返回 None。

    Mongo 里正常是 ``datetime``，历史文档里出现过字符串；``str()`` 后取前 10
    位对两者都对。``date.fromisoformat`` 只用于**校验**，拒绝 ``2026-11-31``
    这种能过字符串比较、但根本不存在的一天。
    """
    if value is None:
        return None
    text = str(value).strip()
    if len(text) < 10:
        return None
    day = text[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def _doc_day(doc) -> str | None:
    """文档日：优先 ``date``，缺失时退回 ``screened_at``。"""
    if not isinstance(doc, dict):
        return None
    return _iso_day(doc.get("date")) or _iso_day(doc.get("screened_at"))


def _today() -> str:
    """今天（Asia/Shanghai）的 ``YYYY-MM-DD``。"""
    return datetime.now(SHANGHAI).date().isoformat()


def lag_day(calendar, day: str, lag: int) -> str | None:
    """``calendar`` 里 ``day`` 往前第 ``lag`` 个交易日；不够长返回 None。

    ``day`` 必须**本身在日历里**：不在日历里说明它是周末 / 长假 / 脏文档日，
    这时「往前第 K 个交易日」没有唯一解释，宁可不猜。
    """
    days = sorted({str(item)[:10] for item in calendar or ()})
    if day not in days:
        return None
    index = days.index(day)
    if lag <= 0 or index - lag < 0:
        return None
    return days[index - lag]


def parse_lags(text: str) -> list[int]:
    """解析 ``--lags``：逗号分隔的正整数 → 去重、升序。

    非法值（空串 / 空项 / 非整数 / 0 / 负数）一律抛 ``ValueError``，由
    ``main`` 翻成 stderr 一行中文 + rc 2。这里**不静默丢弃**：少跑一档却不
    报错，比直接失败更容易把结论读错。
    """
    values: set[int] = set()
    for part in str(text or "").split(","):
        token = part.strip()
        if not token:
            raise ValueError("逗号之间不能有空项")
        try:
            value = int(token)
        except ValueError:
            raise ValueError(f"{token!r} 不是整数") from None
        if value <= 0:
            raise ValueError(f"{token!r} 必须 >= 1")
        values.add(value)
    if not values:
        raise ValueError("至少要给一个滞后档位")
    return sorted(values)


def measurement_days(calendar, window: int, end: str) -> list[str]:
    """日历里 ``<= end`` 的最后 ``window`` 个交易日（升序）。

    宇宙模式用「日历上最后 N 个交易日」而不是「文档里最后 N 天」：代码清单
    固定，测量日必须由交易日历决定，否则长假前会凭空少几天。
    """
    if window <= 0:
        return []
    days = sorted({str(item)[:10] for item in calendar or ()
                   if str(item)[:10] <= end})
    return days[-window:]


def _candidates(doc) -> list[tuple[str, str | None]]:
    """文档候选 → ``[(code, instrument_type)]``（按原顺序去重）。

    非 dict 候选 / 缺 ``code`` 的候选直接跳过：它们算不出分数，留着只会在
    分母里制造噪声。去重按首次出现，保证同一份文档两次跑的顺序一致。
    """
    if not isinstance(doc, dict):
        return []
    raw = doc.get("candidates")
    if not isinstance(raw, (list, tuple)):
        return []
    seen: set[str] = set()
    pairs: list[tuple[str, str | None]] = []
    for candidate in raw:
        if not isinstance(candidate, dict):
            continue
        code = candidate.get("code")
        if code is None:
            continue
        text = str(code).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        instrument = candidate.get("instrument_type")
        pairs.append((text, None if instrument is None else str(instrument)))
    return pairs


def scores_for(day: str, pairs) -> dict[str, float]:
    """``[(code, instrument_type)]`` → ``{code: score}``（当天口径）。

    单只代码抛异常只丢它自己，不带崩整天的结果：一只票的 K 线坏了，不该让
    这一天的统计整块消失（那才是真正的「静默缩分母」）。
    """
    scores: dict[str, float] = {}
    for code, instrument_type in pairs or ():
        try:
            result = evaluate_symbol(code, instrument_type, day)
        except Exception:              # noqa: BLE001 - 单只失败 = 该只不可用
            continue
        if not isinstance(result, dict):
            continue
        score = _as_score(result.get("score"))
        if score is None:
            continue
        scores[code] = score
    return scores


def evaluate_with_before(day: str, before: str, pairs, k: int) -> dict:
    """同一批 ``pairs`` 在 ``day`` / ``before`` 两个口径下算一天。

    两个口径**都有**分数的代码才配对；只在一边出现的代码配进去等于偷偷换
    样本。可配对的少于 ``MIN_USABLE`` 时返回 ``{"day", "skipped"}``。
    """
    today_scores = scores_for(day, pairs)
    before_scores = scores_for(before, pairs)
    common = [code for code, _ in pairs
              if code in today_scores and code in before_scores]
    if len(common) < MIN_USABLE:
        return {"day": day, "skipped": SKIP_THIN}

    row = {"day": day, "lag_day": before}
    row.update(summarize(
        {code: today_scores[code] for code in common},
        {code: before_scores[code] for code in common},
        k,
    ))
    return row


def evaluate_document(doc, calendar, lag: int, k: int) -> dict:
    """算一天：返回可评估行 ``{"day","lag_day",...}`` 或跳过行。

    跳过行只带 ``{"day", "skipped"}``（原因见 ``SKIP_*``）；可评估行把
    ``summarize`` 的全部键平铺进来（``n`` / ``rho`` / ``top_overlap`` /
    ``k`` / ``top_today`` / ``top_before``）。
    """
    day = _doc_day(doc)
    if day is None:
        return {"day": "", "skipped": SKIP_NO_DATE}
    before = lag_day(calendar, day, lag)
    if before is None:
        # 两种原因分开报：非交易日是数据口径问题，历史不够是窗口问题。
        reason = (SKIP_NO_LAG_DAY if day in _calendar_set(calendar)
                  else SKIP_NOT_TRADING)
        return {"day": day, "skipped": reason}

    pairs = _candidates(doc)
    if len(pairs) < MIN_USABLE:
        return {"day": day, "skipped": SKIP_THIN}
    return evaluate_with_before(day, before, pairs, k)


def evaluate_universe_day(day: str, pairs, calendar, lag: int, k: int) -> dict:
    """宇宙模式算一天：候选固定，只有「前序交易日」可能缺失。"""
    before = lag_day(calendar, day, lag)
    if before is None:
        return {"day": day, "skipped": SKIP_NO_LAG_DAY}
    return evaluate_with_before(day, before, pairs, k)


def _calendar_set(calendar) -> set[str]:
    """日历 → 集合（只为判断「这一天到底在不在日历里」）。"""
    return {str(item)[:10] for item in calendar or ()}


def collect(docs, calendar, days: int, lag: int, k: int,
            end: str) -> tuple[list[dict], list[dict]]:
    """从 ``end`` 往前收集至多 ``days`` 个可评估日。

    返回 ``(rows, skipped)``：``rows`` 按日期**降序**（新的在前，读起来就是
    时间倒序），``skipped`` 同样降序。同一日期有多份文档时取最后一份（
    ``load_documents`` 按 ``date`` 升序，最后一份即当日最新快照）。

    跳过不占 ``days`` 配额：``--days 10`` 要的是 10 个**能算**的日子，不是
    「10 份文档里碰巧有几天能算」。
    """
    by_day: dict[str, dict] = {}
    for doc in docs or ():
        day = _doc_day(doc)
        if day is None or day > end:
            continue
        by_day[day] = doc                 # 同日多份：后写入的覆盖（更新的快照）

    rows: list[dict] = []
    skipped: list[dict] = []
    for day in sorted(by_day, reverse=True):
        if len(rows) >= days:
            break
        row = evaluate_document(by_day[day], calendar, lag, k)
        if "skipped" in row:
            skipped.append(row)
        else:
            rows.append(row)
    return rows, skipped


def _tag_lag(rows, lag: int) -> list[dict]:
    """给多档的行前置 ``"lag"``（新 dict，不改调用方持有的行）。"""
    tagged: list[dict] = []
    for row in rows or ():
        item = {"lag": lag}
        item.update(row)
        tagged.append(item)
    return tagged


def collect_lags(docs, calendar, days: int, lags, k: int,
                 end: str) -> tuple[list[dict], list[dict]]:
    """文档模式的多档收集：每档各跑一次 ``collect``，行带 ``lag``。"""
    rows: list[dict] = []
    skipped: list[dict] = []
    for lag in lags:
        lag_rows, lag_skipped = collect(docs, calendar, days, lag, k, end)
        rows.extend(_tag_lag(lag_rows, lag))
        skipped.extend(_tag_lag(lag_skipped, lag))
    return rows, skipped


def collect_universe(pairs, calendar, window: int, lag: int, k: int,
                     end: str) -> tuple[list[dict], list[dict]]:
    """宇宙模式的单档收集：测量日来自日历，候选固定为 ``pairs``。

    窗口取日历上最后 ``window`` 个 ``<= end`` 的交易日；早于日历起点、导致
    没有前序第 ``lag`` 个交易日的测量日，按 ``SKIP_NO_LAG_DAY`` 跳过。
    """
    rows: list[dict] = []
    skipped: list[dict] = []
    for day in reversed(measurement_days(calendar, window, end)):
        row = evaluate_universe_day(day, pairs, calendar, lag, k)
        if "skipped" in row:
            skipped.append(row)
        else:
            rows.append(row)
    return rows, skipped


def collect_universe_lags(pairs, calendar, window: int, lags, k: int,
                          end: str) -> tuple[list[dict], list[dict]]:
    """宇宙模式的多档收集。"""
    rows: list[dict] = []
    skipped: list[dict] = []
    for lag in lags:
        lag_rows, lag_skipped = collect_universe(
            pairs, calendar, window, lag, k, end)
        rows.extend(_tag_lag(lag_rows, lag))
        skipped.extend(_tag_lag(lag_skipped, lag))
    return rows, skipped


def _fallback_ladder(rows, k: int = 5) -> list[dict]:
    """兜底 ladder：按 ``lag`` 分组后复用 ``aggregate``。

    只在 ``backend.engine.rank_stability.ladder`` 尚未落地（或被显式移除）时
    使用。键与正式实现对齐：``lag/days/usable/rho_mean/rho_median/
    top_overlap_mean``；``days`` 含跳过日，``usable`` 是 rho 可算的天数。
    """
    groups: dict[int, list[dict]] = {}
    try:
        items = list(rows)
    except TypeError:
        items = []
    for row in items:
        if not isinstance(row, dict):
            continue
        lag = row.get("lag")
        if isinstance(lag, bool) or not isinstance(lag, int) or lag <= 0:
            continue
        groups.setdefault(lag, []).append(row)

    ladder: list[dict] = []
    for lag in sorted(groups):
        summary = aggregate(groups[lag], k)
        ladder.append({
            "lag": lag,
            "days": summary.get("days"),
            "usable": summary.get("days_usable"),
            "rho_mean": summary.get("rho_mean"),
            "rho_median": summary.get("rho_median"),
            "top_overlap_mean": summary.get("top_overlap_mean"),
        })
    return ladder


def build_ladders(rows, k: int = 5) -> list[dict]:
    """优先用 ``rank_stability.ladder``；没有就用本地兜底。

    惰性 import + ``getattr`` 是为了不被另一个 worker 的进度阻塞：函数落地
    后自动切换，落地前也有一份同语义的实现。
    """
    from backend.engine import rank_stability

    func = getattr(rank_stability, "ladder", None)
    if callable(func):
        return func(rows, k)
    return _fallback_ladder(rows, k)


# ── 展示 ──────────────────────────────────────────────────────────────────

def _num(value, digits: int = 3, sign: bool = False) -> str:
    """有限数按固定小数位输出；None / 非数 → ``n/a``。

    固定精度是硬要求：``-0.29300000000000004`` 这种浮点尾巴既难读，也会让
    「同样的输入、同样的输出」这条确定性断言在最后一位上翻车。
    """
    if value is None or isinstance(value, bool):
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(number):
        return "n/a"
    return f"{number:+.{digits}f}" if sign else f"{number:.{digits}f}"


def _count(value) -> str:
    """计数类字段：整数原样，其余按 3 位小数。"""
    if value is None or isinstance(value, bool):
        return "n/a"
    if isinstance(value, int):
        return str(value)
    return _num(value, 3)


def _overlap(value, k: int) -> str:
    """Top-K 重合：整数按 ``x/k``（``summarize`` 给的是重合个数），其余按小数。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value}/{k}"
    return _num(value)


def _day_line(row: dict) -> str:
    """一行逐日明细（可评估）。"""
    if "skipped" in row:
        reason = row.get("skipped") or "未知"
        label = SKIP_LABELS.get(reason, reason)
        return f"  {row.get('day') or '?'}  跳过（{label}）"
    return ("  {day}  vs {lag_day}  n={n}  rho={rho}  "
            "Top{k} 重合 {overlap}").format(
        day=row.get("day") or "?",
        lag_day=row.get("lag_day") or "?",
        n=_count(row.get("n")),
        rho=_num(row.get("rho"), 3, sign=True),
        k=_count(row.get("k")),
        overlap=_overlap(row.get("top_overlap"), int(row.get("k") or 0)),
    )


def _params_line(params: dict) -> str:
    """参数行；不带 ``--codes-file`` 的文档模式保持改动前的逐字节格式。"""
    if params.get("lags") is not None:
        lags = ",".join(str(lag) for lag in params.get("lags") or ())
        if "window" in params:
            return ("参数：end={end}  window={window}（交易日）  "
                    "lags={lags}（交易日）  k={k}").format(
                end=params.get("end"), window=params.get("window"),
                lags=lags, k=params.get("k"))
        return ("参数：end={end}  days={days}  lags={lags}（交易日）  "
                "k={k}").format(
            end=params.get("end"), days=params.get("days"),
            lags=lags, k=params.get("k"))
    if "window" in params:
        return ("参数：end={end}  window={window}（交易日）  "
                "lag={lag}（交易日）  k={k}").format(
            end=params.get("end"), window=params.get("window"),
            lag=params.get("lag"), k=params.get("k"))
    return "参数：end={end}  days={days}  lag={lag}（交易日）  k={k}".format(
        end=params.get("end"), days=params.get("days"),
        lag=params.get("lag"), k=params.get("k"))


def insufficient_notice(agg: dict) -> str | None:
    """``aggregate`` 判 ``insufficient`` 时给一句人话；其它 verdict 返回 None。"""
    if not isinstance(agg, dict) or agg.get("verdict") != "insufficient":
        return None
    usable = agg.get("days_usable")
    if isinstance(usable, bool) or not isinstance(usable, int):
        usable = 0
    return (f"注意：可用天数不足（{usable} < {MIN_VERDICT_DAYS}），"
            "以下数字仅供参考")


def _detail_lines(rows, skipped, agg: dict, params: dict) -> list[str]:
    """逐日块 + 汇总块（``format_report`` 与多档分节共用）。"""
    lines = ["逐日（新的在前；n = 两个口径都可算分的候选数）"]
    if rows:
        lines.extend(_day_line(row) for row in rows)
    else:
        lines.append("  （没有可评估的日子）")
    for row in skipped:
        lines.append(_day_line(row))

    usable = agg.get("days_usable")
    total = agg.get("days")
    if total is None:
        total = len(rows)
    lines.append("汇总：天数 {days}（可用 {usable}）；跳过 {skipped}；n 合计 {n}".format(
        days=_count(total), usable=_count(usable),
        skipped=len(skipped), n=_count(agg.get("n_total"))))
    lines.append("  rho 均值 {mean}  中位数 {median}  低于 0.5 的天数 {below}".format(
        mean=_num(agg.get("rho_mean"), 3, sign=True),
        median=_num(agg.get("rho_median"), 3, sign=True),
        below=_count(agg.get("days_rho_below_half"))))
    lines.append("  Top {k} 重合均值 {mean}".format(
        k=params.get("k"), mean=_num(agg.get("top_overlap_mean"))))
    lines.append(f"  结论：{agg.get('verdict')}")
    return lines


def format_report(rows, skipped, agg: dict, params: dict) -> str:
    """文本报表：逐日块 + 汇总块（固定精度，无 ANSI）。"""
    lines = [TEXT_TITLE, _params_line(params)]
    notice = insufficient_notice(agg)
    if notice:
        lines.append(notice)
    lines.extend(_detail_lines(rows, skipped, agg, params))
    return "\n".join(lines)


def format_ladder_report(rows, skipped, aggregates: dict, params: dict) -> str:
    """多档文本：每档一个小节，各自带逐日行与汇总。

    行按 ``lag`` 分节而不是按日期交错：同一档内的「新的在前」才读得出趋势，
    跨档交错会把两套日期混在一起。
    """
    lines = [TEXT_TITLE, _params_line(params)]
    notice = insufficient_notice(aggregates.get(params.get("lag")))
    if notice:
        lines.append(notice)

    for lag in params.get("lags") or ():
        lines.append("")
        lines.append(f"[lag={lag}]")
        lag_rows = [row for row in rows if row.get("lag") == lag]
        lag_skipped = [row for row in skipped if row.get("lag") == lag]
        lines.extend(_detail_lines(
            lag_rows, lag_skipped, aggregates.get(lag) or {}, params))
    return "\n".join(lines)


def build_payload(rows, skipped, agg: dict, params: dict) -> dict:
    """JSON 载荷：``{"params", "rows", "aggregate"}``。

    ``rows`` 里既有可评估行，也有 ``{"day", "skipped"}`` 跳过行 —— 跳过原因
    是要被读的结论（「日历不够」「候选太薄」），藏起来就等于没发生。
    ``aggregate`` 是 ``aggregate()`` 的原样返回，只补一个 ``skipped`` 计数，
    让汇总块自己说清分母。
    """
    summary = dict(agg or {})
    summary["skipped"] = len(skipped)
    return {
        "params": dict(params or {}),
        "rows": list(rows or ()) + list(skipped or ()),
        "aggregate": summary,
    }


def build_multi_payload(rows, skipped, aggregates: dict, params: dict,
                        ladders: list[dict]) -> dict:
    """多档 JSON：``rows`` 含全部档，``aggregate`` 是第一档，另附 ``ladders``。

    ``aggregate`` 与 ``params["lag"]``（第一档）保持一致；每档自己的
    ``days/usable/rho_*`` 在 ``ladders`` 里。这样既保留旧消费者认识的
    ``aggregate`` 结构，也不会把不同滞后的天数混成一个分母。
    """
    primary = params.get("lag")
    primary_rows = [row for row in rows if row.get("lag") == primary]
    primary_skipped = [row for row in skipped if row.get("lag") == primary]
    payload = build_payload(
        primary_rows, primary_skipped, aggregates.get(primary) or {}, params)
    payload["rows"] = list(rows or ()) + list(skipped or ())
    payload["ladders"] = list(ladders or ())
    return payload


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.score_stability",
        description="分数稳定性回放：同一批候选在「当天」与「滞后 K 个交易日」"
                    "两个口径下的排名一致性（只读）。",
        epilog="只读：不写库、不写文件、不联网。",
    )
    parser.add_argument("--days", type=int, default=None, metavar="N",
                        help=f"回看多少个可评估的筛选日（默认 {DEFAULT_DAYS}；"
                             "宇宙模式下不起作用——那里由 --window 决定测量天数）")
    parser.add_argument("--lag", type=int, default=None, metavar="K",
                        help=f"滞后多少个交易日（默认 {DEFAULT_LAG}；"
                             "与 --lags 二选一）")
    parser.add_argument("--lags", default=None, metavar="K1,K2,...",
                        help="一次跑多档滞后（逗号分隔、去重升序；"
                             "与 --lag 二选一）")
    parser.add_argument("--codes-file", dest="codes_file", default=None,
                        metavar="PATH",
                        help="宇宙模式：代码清单（一行一个；给了它就不读筛选文档）")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW, metavar="N",
                        help=f"宇宙模式取日历上最后多少个交易日"
                             f"（默认 {DEFAULT_WINDOW}；文档模式忽略）")
    parser.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                        help="窗口右端（默认今天，Asia/Shanghai）")
    parser.add_argument("--k", type=int, default=DEFAULT_TOP, metavar="TOP",
                        help=f"Top-K 口径（默认 {DEFAULT_TOP}）")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（键序固定，便于逐字节比对）")
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"分数稳定性：{message}", file=sys.stderr)
    return code


def _window_days(days: int, lag: int) -> int:
    """文档 / 日历查询要往回翻多少个自然日。

    交易日约是自然日的 5/7，再留一倍余量给长假与文档缺口：宁可多查几份，
    也不要因为窗口太短把「历史不够」误报成「日历不可用」。
    """
    return max(WINDOW_DAYS_MIN, (int(days) + int(lag)) * 3)


def _run_universe(args, end: str, lags: list[int], primary_lag: int,
                  multi: bool) -> int:
    """宇宙模式：代码清单固定，测量日来自交易日历。"""
    if args.days is not None:
        print("分数稳定性：宇宙模式忽略 --days，测量天数由 --window 决定",
              file=sys.stderr)
    try:
        codes = load_codes(args.codes_file)
    except Exception as exc:                  # noqa: BLE001 - 清单读不到 → 2
        return _fail(f"读取代码清单失败：{exc}", 2)
    codes = [str(code).strip() for code in codes or () if str(code).strip()]
    if not codes:
        return _fail(f"代码清单为空：{args.codes_file}", 2)
    pairs = [(code, detect_instrument_type(code)) for code in codes]

    span = _window_days(args.window, max(lags))
    start = (date.fromisoformat(end) - timedelta(days=span)).isoformat()
    try:
        calendar = load_trading_dates(start, end)
    except Exception as exc:                  # noqa: BLE001 - 日历读不到 → 1
        return _fail(f"读取交易日历失败：{exc}", 1)
    if not calendar:
        return _fail("交易日历不可用（IDX000300 没有 K 线）", 1)

    days = measurement_days(calendar, args.window, end)
    if multi:
        rows, skipped = collect_universe_lags(
            pairs, calendar, args.window, lags, args.k, end)
    else:
        rows, skipped = collect_universe(
            pairs, calendar, args.window, primary_lag, args.k, end)
    if not rows:
        return _fail(
            f"{start} ~ {end} 的 {len(days)} 个测量日里没有一天可评估"
            f"（跳过 {len(skipped)} 天）",
            1,
        )

    if multi:
        aggregates = {
            lag: aggregate(
                [row for row in rows if row.get("lag") == lag], args.k)
            for lag in lags
        }
        params = {"end": end, "window": args.window, "lag": primary_lag,
                  "lags": lags, "k": args.k, "codes_file": args.codes_file}
        ladders = build_ladders(list(rows) + list(skipped), args.k)
        payload = build_multi_payload(rows, skipped, aggregates, params, ladders)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             allow_nan=False))
            return 0
        print(format_ladder_report(rows, skipped, aggregates, params))
        return 0

    agg = aggregate(rows, args.k)
    params = {"end": end, "window": args.window, "lag": primary_lag,
              "k": args.k, "codes_file": args.codes_file}
    payload = build_payload(rows, skipped, agg, params)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    print(format_report(rows, skipped, agg, params))
    return 0


def _configure_stderr() -> None:
    """把 CLI 的 stderr 统一成 UTF-8。

    Windows PowerShell 5.1 用 UTF-8 解码原生命令的 stderr，而 Python 在
    ``chcp 936`` 下默认按 GBK 写；不统一就会把中文错误显示成乱码。单测把
    stderr 换成 ``StringIO`` 时没有 ``reconfigure``，自动跳过，不影响断言。
    """
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def main(argv=None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。"""
    _configure_stderr()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                 # --help / 参数类型错：不抛给调用方
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.lag is not None and args.lags is not None:
        return _fail("--lag 与 --lags 都给了：单档用 --lag，多档用 --lags", 2)
    if args.days is not None and args.days < 1:
        return _fail("--days 必须 >= 1", 2)
    if args.k < 1:
        return _fail("--k 必须 >= 1", 2)
    if args.window < 1:
        return _fail("--window 必须 >= 1", 2)

    if args.lags is not None:
        try:
            lags = parse_lags(args.lags)
        except ValueError as exc:
            return _fail(f"--lags 不合法：{exc}", 2)
        multi = True
        primary_lag = lags[0]
    else:
        primary_lag = DEFAULT_LAG if args.lag is None else args.lag
        if primary_lag < 1:
            return _fail("--lag 必须 >= 1", 2)
        lags = [primary_lag]
        multi = False

    end = _iso_day(args.end) if args.end is not None else _today()
    if end is None:
        return _fail("--end 必须是 YYYY-MM-DD", 2)

    if args.codes_file is not None:
        return _run_universe(args, end, lags, primary_lag, multi)

    days = DEFAULT_DAYS if args.days is None else args.days
    span = _window_days(days, max(lags))
    start = (date.fromisoformat(end) - timedelta(days=span)).isoformat()

    try:
        docs = load_documents(start, end)
    except Exception as exc:                  # noqa: BLE001 - Mongo 不可用 → 1
        return _fail(f"读取 screening_results 失败：{exc}", 1)
    docs = [doc for doc in (docs or ()) if isinstance(doc, dict)]
    if not docs:
        return _fail(f"{start} ~ {end} 没有 screening_results 文档", 1)

    try:
        calendar = load_trading_dates(start, end)
    except Exception as exc:                  # noqa: BLE001 - 日历读不到 → 1
        return _fail(f"读取交易日历失败：{exc}", 1)
    if not calendar:
        return _fail("交易日历不可用（IDX000300 没有 K 线）", 1)

    if multi:
        rows, skipped = collect_lags(
            docs, calendar, days, lags, args.k, end)
    else:
        rows, skipped = collect(
            docs, calendar, days, primary_lag, args.k, end)
    if not rows:
        return _fail(
            f"{start} ~ {end} 有 {len(docs)} 份文档，但没有一天可评估"
            f"（跳过 {len(skipped)} 天）",
            1,
        )

    if multi:
        aggregates = {
            lag: aggregate(
                [row for row in rows if row.get("lag") == lag], args.k)
            for lag in lags
        }
        params = {"end": end, "days": days, "lag": primary_lag,
                  "lags": lags, "k": args.k}
        ladders = build_ladders(list(rows) + list(skipped), args.k)
        payload = build_multi_payload(rows, skipped, aggregates, params, ladders)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             allow_nan=False))
            return 0
        print(format_ladder_report(rows, skipped, aggregates, params))
        return 0

    agg = aggregate(rows, args.k)
    params = {"end": end, "days": days, "lag": primary_lag, "k": args.k}
    payload = build_payload(rows, skipped, agg, params)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    print(format_report(rows, skipped, agg, params))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
