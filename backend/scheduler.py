"""定时任务：盘前分析 + 盘后结算 + 盘中价格同步。"""
import logging
import math
import os
import random
import threading
import time
import uuid
import zlib
from datetime import date, datetime, timezone, timedelta

from backend.config import get_config
from backend.feed import get_realtime_price, is_trading_day

logger = logging.getLogger(__name__)

# 全项目统一使用上海时区；服务器 TZ 不可依赖（P0-2 冲突窗口计算依赖它）
SHANGHAI = timezone(timedelta(hours=8))

# apscheduler 只在「进程内自调度」这一条路径上需要（生产用独立的
# scheduler_service 进程，API 进程根本不启动它）。放在模块级 import 会让
# 老实现：用 APScheduler 直接 add_job，时刻读 config.yaml 的 schedule.pre_market
# （08:45）。这条路径有两个致命问题，已于 2026-10-21 删除：
#   1) sim 与 real 排在同一分钟，丢掉「实盘盘前必须提前到 08:50、避开 09:00
#      新浪行情交易日翻转」的结论（2026-10-12~10-16 实盘连续 0 候选的根因）；
#   2) 与 backend.scheduler_service 的任务注册表形成两套调度（重复执行、台账
#      对不上）。现在调度**只**由 `backend/scheduler_service.py` +
#      `backend/job_defs.py` 负责，时刻的唯一来源是 DEFAULT_SCHEDULE。
_scheduler = None


def stop():
    """保留接口：老的 APScheduler 实例已不再创建，这里恒为空操作。"""


def enabled() -> bool:
    """本进程是否应该持有调度领导权（规格书 §6.1）。

    生产：quant-backend 设 false，quant-scheduler 设 true，避免 API 多 worker
    或重启时重复注册任务。本地单进程开发默认 true，保持既有行为不变。
    """
    raw = os.getenv("SCHEDULER_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


# ── 核心流程 ──────────────────────────────────────────────────────────────────

def _send_daily_email(signals: list, mode: str, scope: dict | None = None) -> None:
    """发日报邮件，并把「到底发没发出去」变成可观测状态。

    邮件是这个系统唯一的外发通道；SMTP 抖一晚上，日志里只会多一行，
    而用户那边就是「今天没收到，明天也没收到」。发失败必须进告警中心。
    """
    from backend.engine.email_sender import send_analysis_email
    regime = None
    try:
        from backend.engine.market_regime import get_regime
        regime = get_regime()
    except Exception as e:            # 拿不到大盘状态不该挡住日报
        logger.warning("日报邮件取大盘状态失败: %s", e)
    try:
        ok = send_analysis_email(signals, mode, scope, regime)
    except Exception as e:            # 发送函数自身抛异常也不能静默
        logger.exception("日报邮件发送异常: %s", e)
        ok = False
    _report_email_result(bool(ok), mode)


def _report_email_result(ok: bool, mode: str) -> None:
    key = f"email:daily_failed:{mode}"
    try:
        from backend import alerts as alerts_mod
        if ok:
            alerts_mod.resolve([key])
            return
        alerts_mod.emit([alerts_mod.Alert(
            key=key,
            severity=alerts_mod.SEV_WARNING,
            title=f"每日分析邮件未发出（{mode}）",
            detail=("今天的分析邮件没能发出去（SMTP 失败或邮件未启用）。"
                    "邮件是唯一的外发通道，收不到就等于系统静默。"),
            context={"mode": mode},
        )])
    except Exception:
        logger.exception("邮件状态告警失败")


def run_pre_market(mode: str = "sim", manual: bool = False, fast: bool = False):
    """盘前主流程入口：全程捕获控制台日志到 MongoDB（日志页展示）。

    fast=True → 快速巡检模式：跳过多智能体辩论，单次 LLM 合成技术/新闻信号。

    返回值统一是 dict（早期返回也带 {"skipped": True, "reason": ...}）：
    调度侧要靠它把「配置关掉了分析」如实记成 skipped，而不是记成一次
    什么都没做的 succeeded。以前这里返回 None，于是 sim.auto_analyze=false
    也照样每天跑、每天发邮件，而界面上那个开关其实从来没生效过。
    """
    if not manual and not is_trading_day():
        logger.info("今日非交易日，跳过分析")
        return {"skipped": True, "reason": "非交易日"}
    from backend.engine.analysis_logger import start_run, end_run
    run_id = start_run(mode, ("manual_fast" if fast else "manual") if manual else "auto",
                       stage="analysis_fast" if fast else "analysis")
    status = "done"
    try:
        return _run_pre_market_impl(mode, manual, fast)
    except Exception:
        status = "error"
        raise
    finally:
        end_run(run_id, status)


# ── ML 裁判状态负载 ─────────────────────────────────────────────────────────
# 正常路径（umpire.judge）返回的字典自带 probability；「不可用」「异常」两条
# 路径原来只有 available/verdict/reason，前端只能靠猜区分「没有概率」和
# 「这条记录根本没有概率字段」。这里显式补一个 probability: None，让 null
# 只代表「裁判没给出概率」，而不是「字段缺失」。

def _umpire_state_unavailable(umpire) -> dict:
    """裁判未训练/未加载时的状态负载（不含任何概率）。"""
    return {
        "available": False,
        "verdict": "unavailable",
        "probability": None,
        "reason": getattr(umpire, "reason", "") or "裁判模型不可用",
    }


def _umpire_state_error(exc) -> dict:
    """裁判调用抛异常时的状态负载（不含任何概率）。"""
    return {
        "available": False,
        "verdict": "error",
        "probability": None,
        "reason": f"裁判异常：{exc}",
    }


# ── 深度分析日预算 ─────────────────────────────────────────────────────────
# 一次深度分析实测 111k token / 350s（16 次模型调用）。deep_analyze_limit=5
# 时一轮盘前约 55 万 token，而此前没有任何上限：把候选数或并行度调大一点，
# 成本就线性放大，而且看不出是哪天花掉的。这里在「每只标的选分析器」的那
# 一步做一次闸门判定，超预算就把这只降级成快速分析 —— 宁可少一份深度观点，
# 也不能让盘前任务烧穿额度或跑过开盘。

# 单只深度分析的兜底预估。历史值 111k 是「fast 路径」的旧数据：第 31 轮实测
# 57 次 deep_signal 的 p50 是 295k、p90 是 565k（多智能体辩论 + 风险讨论）。
# 因此这个常量只当**下限**用，实际预留由 ``_resolve_deep_reserve()`` 按最近
# p90 抬上去 —— 常量与实测差 4 倍时，批内预扣会「看起来没超线、实际烧了 4 倍」。
DEFAULT_DEEP_TOKEN_RESERVE = 120000
# 批内重读「今日已用」的间隔（秒）。一批 6 只并发跑 40 分钟，只在批首读一次库
# 的话，中途已经烧穿也无人知晓。
DEEP_SPEND_REFRESH_SECONDS = 60.0


def _beijing_day_start_utc_iso() -> str:
    """今天 00:00（上海）对应的 UTC ISO 时间串，用于查「今日」用量。"""
    now_bj = datetime.now(timezone.utc).astimezone(SHANGHAI)
    start_bj = now_bj.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_bj.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _deep_spend_today() -> dict:
    """今天已花掉的深度分析额度（读 token_usage 的 deep_signal 文档）。

    实现已下沉到 ``backend.engine.deep_budget.spend_today``：API 侧也要读同一
    份数字，而从 API 导入本模块会连带 apscheduler。这里只保留薄封装，行为
    不变 —— MongoDB 不可用或查询失败时返回零值并标 ``unavailable=True``
    （读不到账不等于已经花完，把深度分析全关掉会让盘前直接降级成瞎子），
    准确性由调用方的日志兜底。
    """
    from backend.engine import deep_budget

    try:
        return deep_budget.spend_today()
    except Exception as e:       # pragma: no cover - 兜底，spend_today 本身不抛
        logger.warning("[deep_budget] 读取今日深度分析用量失败，本次不拦截: %s", e)
        return {"tokens": 0, "calls": 0, "failed": 0, "unavailable": True}


def deep_budget_collection() -> str:
    """token_usage 的集合名，避免两处硬编码字符串漂移。"""
    try:
        from backend.engine.llm_usage import COLL
        return COLL
    except Exception:   # 计量模块缺失时退回字面量
        return "token_usage"


def _reserve_deep_slot(limits: dict, spend: dict, reserve: int) -> dict:
    """判定并预扣一次深度分析额度。调用方负责加锁（并发安全靠外层锁）。

    预扣而不是「跑完再记」：深度分析是并发执行的，若等结束才累加，
    同一批几只会在判定时都看到「还有余额」而一起越过上限。
    """
    from backend.engine import deep_budget

    verdict = deep_budget.allow(spend, limits)
    if verdict.get("allow"):
        need = max(0, int(reserve or 0))
        try:
            used = int(spend.get("tokens") or 0)
        except (TypeError, ValueError):
            used = 0
        try:
            token_limit = int((limits or {}).get("token_limit") or 0)
        except (TypeError, ValueError):
            token_limit = 0
        if need and token_limit and used + need > token_limit:
            # 只判「当前余额够不够」会放过一只预扣后会越线的标的：8 路并发
            # 各看到「还有余额」，实测 300k 限额 / 120k 预留会放 3 只 = 360k。
            # 这里连预扣后的余额一起判，宁可少跑一只深分析。
            return {"allow": False, "reason": "insufficient_headroom",
                    "tokens_left": max(0, token_limit - used),
                    "calls_left": verdict.get("calls_left")}
        try:
            spend["calls"] = int(spend.get("calls") or 0) + 1
            spend["tokens"] = used + need
        except (TypeError, ValueError):
            # 脏值只影响下一次判定的精度，不影响这只能不能跑。
            pass
    return verdict


def _deep_token_ceiling(limits: dict) -> int | None:
    """日限额作为预留值的上限：``> 0`` 才算，缺失/0/脏值 → ``None``（不封顶）。"""
    try:
        raw = (limits or {}).get("token_limit")
    except AttributeError:
        return None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 else None


def _resolve_deep_reserve(analysis_cfg: dict, limits: dict, *,
                          default: int = DEFAULT_DEEP_TOKEN_RESERVE) -> int:
    """单只深度分析要预留多少 token。

    第 31 轮事故：预留写死 120k，而实测 p50 295k / p90 565k（一次 analyze_stock
    是「多智能体辩论全部内部调用」的聚合）。批内按 120k 预扣，5 只「恰好 600k
    不超线」，真实烧到 2.57M = 限额的 4.28 倍，下一批读库剩 0 直接停机。

    取值顺序：
    1. ``analysis.deep_token_reserve`` 显式配置（人说了算，可为 0 = 不预扣；
       配得比日限额还高 = 彻底关掉深度分析，下面的封顶不作用于显式配置）；
    2. ``analysis.deep_reserve_mode = "static"`` → 退回旧的常量口径；
    3. 默认（adaptive）→ ``max(兜底值, 最近 14 天 p90)``，读不到历史就退回兜底值，
       最后**夹到日限额**（``limits["token_limit"]``，``> 0`` 才生效）。

    为什么 adaptive 必须夹：生产 p90 = 629411 而日限额 = 600000，
    ``0 + 629411 > 600000`` 恒成立，闸门会把深度分析永久拦成 **0 次**；而真实
    情况是「额度恰好够一次」。夹到限额后 ``0 + 600000 > 600000`` 不成立，第一次
    放行、第二次因已用 >= 限额被拦 —— 正是「一天一次」。要彻底关掉深析，请显式
    配 ``analysis.deep_token_reserve`` 高于日限额（显式配置最高优先，不被夹）。
    """
    try:
        explicit = (analysis_cfg or {}).get("deep_token_reserve")
        if explicit not in (None, ""):
            return max(0, int(explicit))
    except (TypeError, ValueError):
        pass
    floor = max(0, int(default or 0))
    mode = str((analysis_cfg or {}).get("deep_reserve_mode") or "adaptive").strip().lower()
    if mode == "static":
        return floor
    ceiling = _deep_token_ceiling(limits)
    try:
        from backend.engine import deep_budget
        try:
            estimate = int(deep_budget.reserve_from_history(floor=floor,
                                                           ceiling=ceiling))
        except TypeError:
            # 旧版 deep_budget 还没有 ceiling 形参：退回两参调用，下面照样夹。
            estimate = int(deep_budget.reserve_from_history(floor=floor))
    except Exception as e:      # 预算模块缺失/读库失败：退回兜底值，不拦分析
        logger.debug("[deep_budget] 预留估算失败，退回 %s: %s", floor, e)
        return floor
    value = max(floor, max(0, estimate))
    # 夹同样在这里做一遍：ceiling 已交给 deep_budget，但预留值不能依赖被调用方
    # 一定支持这个形参（旧部署 / 桩）。
    return value if ceiling is None else min(value, ceiling)


def _nav_budget(analysis_cfg: dict, total_assets) -> dict | None:
    """按资产比例折算深度分析日预算；未配置/算不出 → None。

    返回 ``{"pct": float, "yuan": float, "tokens": int}``。

    ``analysis.deep_budget_pct_of_nav`` 是**年化**百分比（``0.5`` = 一年最多拿
    总资产的 0.5% 付推理费），除以每年的交易日数得到「每天可花多少元」，再按
    输入 token 单价折成 token 上限。两步换算都在
    :mod:`backend.engine.deep_budget` 里（``budget_from_nav`` /
    ``tokens_for_yuan``），调度器不复制一份单价逻辑 —— 单价的唯一来源在那边，
    抄一份就会和日报的金额漂移。

    **永不抛异常**：配置缺失/写成脏值、账户总资产读不到、预算模块还没升级到
    带这两个函数的版本（惰性 import + ``getattr`` 兜底）一律返回 ``None`` =
    「未配置」，调用方按原限额走。深度分析是旁路能力，一个新旋钮不能把整轮
    盘前分析搞失败。

    数值口径与 :mod:`backend.engine.deep_budget` 一致：只收 ``int`` / ``float``
    的真数（``bool``、数字字符串都算配置写错，不当数字用），``pct <= 0`` /
    ``NAV_PCT_MAX`` 之外 / ``total_assets <= 0`` 都返回 ``None``。
    """
    if not isinstance(analysis_cfg, dict):
        return None
    raw_pct = analysis_cfg.get("deep_budget_pct_of_nav")
    if raw_pct is None or isinstance(raw_pct, bool):
        return None
    if not isinstance(raw_pct, (int, float)):
        return None
    try:
        pct = float(raw_pct)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(pct) or pct <= 0:
        return None
    if total_assets is None or isinstance(total_assets, bool):
        return None
    if not isinstance(total_assets, (int, float)):
        return None
    try:
        nav = float(total_assets)
    except (TypeError, ValueError, OverflowError):
        # 超大的 int（10**400）在 float() 处溢出：算不出来，不是配置错误。
        return None
    if not math.isfinite(nav) or nav <= 0:
        return None
    try:
        from backend.engine import deep_budget
        budget_from_nav = getattr(deep_budget, "budget_from_nav", None)
        tokens_for_yuan = getattr(deep_budget, "tokens_for_yuan", None)
    except Exception as e:      # 预算模块本身缺失：按未配置处理
        logger.debug("[deep_budget] 按资产折算预算不可用: %s", e)
        return None
    if budget_from_nav is None or tokens_for_yuan is None:
        # 部署里装着旧版 deep_budget（或测试替身）。绝不能抛异常：盘前分析
        # 的主路径不该因为「预算模块少一个函数」而整体失败。
        logger.debug("[deep_budget] 按资产折算预算不可用：deep_budget 缺 "
                     "budget_from_nav / tokens_for_yuan（未升级？）")
        return None
    try:
        yuan = budget_from_nav(nav, pct)
        if yuan is None:
            return None
        tokens = tokens_for_yuan(yuan)
        if tokens is None:
            return None
        yuan = float(yuan)
        tokens = int(tokens)
    except Exception as e:      # 换算函数内部抛错也只降级
        logger.debug("[deep_budget] 按资产折算预算失败: %s", e)
        return None
    if not math.isfinite(yuan) or yuan < 0 or tokens < 0:
        return None
    return {"pct": pct, "yuan": yuan, "tokens": tokens}


def _merge_nav_limit(deep_limits: dict, nav_budget: dict | None) -> dict:
    """把「按资产折算的 token 上限」并进日限额，与配置上限**取小**。

    Args:
        deep_limits: ``deep_budget.read_limits()`` 的返回值（``token_limit=0``
            在 :mod:`backend.engine.deep_budget` 里表示「不限」）。
        nav_budget: :func:`_nav_budget` 的返回值。``None`` / 空 dict → 原样
            返回**同一个对象**：未配置 ``deep_budget_pct_of_nav`` 时，键集合、
            值与后续日志行都必须和改动前完全一致（既有用例逐项断言）。

    Returns:
        新的 dict（不改入参）：``token_limit`` 取两者较小值，并带上
        ``nav_budget`` 键供调用方打日志。配置侧为 0（不限）时直接采用资产
        折算值，否则取 ``min``。

    注意 ``nav_budget["tokens"] == 0`` 的情形：合并后 ``token_limit`` 也是 0，
    而下游 ``deep_budget.allow(..., token_limit=0)`` 的语义是「不限」—— 这里是
    如实按「取小」公式落值，调用方必须用日志/闸门把「0 元预算」和「没配预算」
    区分开（:func:`tokens_for_yuan` 的文档也专门提醒过这一点）。
    """
    if not nav_budget:
        return deep_limits
    try:
        existing = int((deep_limits or {}).get("token_limit") or 0)
    except (TypeError, ValueError):
        existing = 0
    try:
        nav_tokens = int(nav_budget.get("tokens") or 0)
    except (TypeError, ValueError):
        nav_tokens = 0
    merged = dict(deep_limits or {})
    merged["token_limit"] = (nav_tokens if existing <= 0
                             else min(existing, nav_tokens))
    if nav_tokens <= 0:
        # 下游 ``token_limit == 0`` 是「不限」，把「折算出来是 0 元/天」原样
        # 落下去会**放开**闸门（正好相反）。落 1 让闸门保持启用：第一只跑完
        # 之后 ``used_tokens >= 1``，当天不会再放行 —— 这是既有 ``allow()``
        # 语义下能做到的最紧一档，配合调用方的 WARNING 足以说明「额度为 0」。
        merged["token_limit"] = 1
    merged["nav_budget"] = nav_budget
    return merged


def _refresh_deep_spend_if_stale(state: dict, *, now: float | None = None,
                                 interval: float = DEEP_SPEND_REFRESH_SECONDS) -> bool:
    """批内到期时重读「今日已用」，返回是否真的重读。

    ``state`` 由调用方持有：``{"spend": dict, "reserved": int, "at": float}``。
    ``reserved`` 是「已预扣但还没落库」的 token（一次深析要跑几分钟，库里要等
    结束才有一条记录），重读时把它加回去，否则会把自己刚预扣的额度又当成
    「还没花」而重复放行。
    """
    now = time.monotonic() if now is None else float(now)
    try:
        last = float(state.get("at") or 0.0)
    except (TypeError, ValueError):
        # 时间戳坏了 = 不知道上次什么时候读的 → 当作「早就该读了」，
        # 宁可多读一次库，也不要揣着一个可能过期的余额继续放行。
        last = float("-inf")
    if interval > 0 and (now - last) < interval:
        return False
    fresh = _deep_spend_today()
    if fresh.get("unavailable"):
        # 读不到账不等于花完了：保持原值，等下一个周期再试。
        return False
    try:
        in_flight = max(0, int(state.get("reserved") or 0))
    except (TypeError, ValueError):
        in_flight = 0
    try:
        fresh["tokens"] = int(fresh.get("tokens") or 0) + in_flight
    except (TypeError, ValueError):
        pass
    state["spend"] = fresh
    state["reserved"] = 0
    state["at"] = now
    return True


def _want_deep_analysis(*, fast: bool, skip_deep_today: bool,
                        holdings_fast: bool, is_holding: bool) -> bool:
    """这一只是否走深度分析（纯函数，便于单测三个开关的组合）。"""
    if fast or skip_deep_today:
        return False
    if holdings_fast and is_holding:
        return False
    return True


def _analysis_kind(want_deep: bool) -> str:
    """这次分析**实际**走的是深度还是快速（写进 `signals.analysis_kind`）。

    必须在所有降级分支之后再调用：`fast=True`、`skip_deep_today`、深析名额
    没轮到、预算不足都会把 ``want_deep`` 改成 False，此时台账应记 "fast"。
    记成 "deep" 就成了「本来想深析」，按分析模式拆分命中率会全错。
    """
    return "deep" if want_deep else "fast"


# ── 深析名额排序 ──────────────────────────────────────────────────
# 日额度通常只够 1 次深析（600k 限额 / 单只预留约 573k），而 8 路并发下
# 「谁先抢到锁谁拿名额」纯看调度顺序：日志里只剩「预算用尽，X 降级」，
# 事后无法回答「为什么是它」。这里在开跑前先按「持仓市值 → 候选评分」
# 排一个固定次序，名额只发给排在前面（rank < 名额）的标的；名额够所有
# 标的时计划不启用，行为与改动前完全一致。


def _to_float(value) -> float:
    """排序用的脏值一律当 0：市值/评分写坏了也不能把盘前主流程带挂。"""
    try:
        return float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _position_market_values(positions) -> dict[str, float]:
    """sim 持仓 → ``{代码: 市值}``；现价缺失时回落成本价（与总资产同口径）。"""
    values: dict[str, float] = {}
    for pos in positions or ():
        if not isinstance(pos, dict):
            continue
        code = _norm_code(pos.get("stock_code"))
        price = pos.get("current_price") or pos.get("avg_cost") or 0
        values[code] = _to_float(price) * _to_float(pos.get("quantity"))
    return values


def _deep_slot_quota(limits: dict, spend: dict, reserve: int) -> int | None:
    """今天按 ``reserve`` 的口径还能放行几次深析；``None`` = 不设名额。

    口径必须与 ``_reserve_deep_slot`` 一致，否则会出现「计划说还能跑 N 次、
    闸门却因为预扣越线拦掉」：token 维度 ``(token_limit - used) // reserve``，
    调用维度 ``call_limit - calls``，两个维度取小；某维度限额为 0（= 不限）
    就不参与。

    ``None`` 的两种情况都表示「不构成名额」：两项限额都没配（原本就是全放
    行）；或只配了 token 限额而 ``reserve <= 0``（不预扣 = 花不出 token）。
    """
    try:
        token_limit = int((limits or {}).get("token_limit") or 0)
    except (TypeError, ValueError):
        token_limit = 0
    try:
        call_limit = int((limits or {}).get("call_limit") or 0)
    except (TypeError, ValueError):
        call_limit = 0
    if token_limit <= 0 and call_limit <= 0:
        return None
    try:
        need = int(reserve or 0)
    except (TypeError, ValueError):
        need = 0
    slots: list[int] = []
    if token_limit > 0 and need > 0:
        try:
            used = int((spend or {}).get("tokens") or 0)
        except (TypeError, ValueError):
            used = 0
        slots.append(max(0, token_limit - used) // need)
    if call_limit > 0:
        try:
            used_calls = int((spend or {}).get("calls") or 0)
        except (TypeError, ValueError):
            used_calls = 0
        slots.append(max(0, call_limit - used_calls))
    return min(slots) if slots else None


DEEP_SLOT_STRATEGY_DEFAULT = "top"
_DEEP_SLOT_STRATEGIES = ("top", "random")
_deep_slot_strategy_warned = False          # 只 warning 一次


def _deep_slot_strategy(value) -> str:
    """解析 analysis.deep_slot_strategy；未知值 warning 一次后回落 top。

    ``None`` / 空串 = 没配（默认 top，静默）；字符串会先 strip + lower，
    所以 ``" RANDOM "`` 也是 random。非字符串（``True``、``1`` 之类，YAML
    里写错类型很常见）与未知字符串同待遇：warning 一次、回落 top，绝不抛
    异常 —— 这个开关只影响名额分给谁，不该让整轮盘前分析失败。
    """
    global _deep_slot_strategy_warned
    if value is None:
        return DEEP_SLOT_STRATEGY_DEFAULT
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return DEEP_SLOT_STRATEGY_DEFAULT
        if text in _DEEP_SLOT_STRATEGIES:
            return text
    # 到这里只剩「未知字符串」和「非字符串」；各模块只 warning 一次，
    # 盘前每 5 分钟一轮，重复刷屏没有信息量。
    if not _deep_slot_strategy_warned:
        _deep_slot_strategy_warned = True
        logger.warning("深析名额策略未知（%r），回落到 top", value)
    return DEEP_SLOT_STRATEGY_DEFAULT


def _deep_slot_plan(*, codes, position_codes, holding_values, candidate_map,
                    limits: dict, spend: dict, reserve: int,
                    strategy: str = DEEP_SLOT_STRATEGY_DEFAULT,
                    day: str | None = None) -> dict | None:
    """把今日深析名额排成一个固定次序（纯函数，不碰数据库/文件）。

    次序：持仓按市值降序 → 候选按评分降序 → 其余不在名单里的标的没有 rank。
    排序是稳定的：市值/评分相同就保持分析队列里的原顺序，复盘时次序可复现。

    ``strategy="random"`` 时在**这个既有次序**上做确定性无放回抽样：种子只取
    ``day``（``zlib.crc32``），同一天反复调用结果完全一致，不同日期则把名额
    摊到不同分数排名上 —— 否则「深析 vs 快速」的对照永远只落在当天评分最高
    的那只候选上，样本被分数排名污染。``day`` 缺失/非字符串时退回 top 次序
    （纯函数不猜日期）。``strategy`` 不是已知值同样走 top。

    Returns:
        ``None`` 表示**不启用**名额计划，调用方必须原样走既有的预算闸门
        （也因此不新增日志）：
        * 未配限额 / 今天一次都放不了（quota 为 ``None`` 或 ``<= 0``）；
        * 名额 ≥ 标的数（没有稀缺到需要分配，全员照旧可深析）；
        * 名单里一只都没有（例如 sim 自选股 + 当日无候选的批次 —— 此时
          拦掉未排名的标的等于把整批深析关掉，不能这么干）。
        否则返回 ``{"order", "ranks", "quota", "total", "labels", "strategy"}``；
        ``"strategy"`` 是**实际生效**的策略（random 因缺 day 回落时写 top）。
    """
    quota = _deep_slot_quota(limits, spend, reserve)
    if quota is None or quota <= 0:
        return None
    base = list(dict.fromkeys(
        _norm_code(c) for c in (codes or ()) if c))
    if not base or quota >= len(base):
        return None
    held = {_norm_code(c) for c in (position_codes or ()) if c}
    values = holding_values or {}
    order: list[str] = [c for c in base if c in held]
    order.sort(key=lambda c: -_to_float(values.get(c)))
    labels = {c: "持仓市值 %.2f 元" % _to_float(values.get(c)) for c in order}
    picked = set(order)
    rest = [c for c in base if c not in picked and c in (candidate_map or {})]
    rest.sort(key=lambda c: -_to_float((candidate_map.get(c) or {}).get("score")))
    for c in rest:
        order.append(c)
        labels[c] = "候选评分 %.3f" % _to_float(
            (candidate_map.get(c) or {}).get("score"))
    if not order:
        return None
    used = strategy if strategy in _DEEP_SLOT_STRATEGIES else DEEP_SLOT_STRATEGY_DEFAULT
    if used == "random":
        if isinstance(day, str) and day.strip():
            # 种子只取日期：同一天内多轮盘前/重跑都拿到同一个次序。
            rnd = random.Random(zlib.crc32(str(day).encode("utf-8")))
            order = rnd.sample(order, len(order))
        else:
            used = DEEP_SLOT_STRATEGY_DEFAULT   # 没有日期就不猜：退回 top 次序
    return {"order": order,
            "ranks": {c: i for i, c in enumerate(order)},
            "quota": int(quota),
            "total": len(base),
            "labels": labels,
            "strategy": used}


def _deep_slot_rank(plan: dict | None, code) -> int | None:
    """这只标的在今日深析次序里的 rank；不在名单里返回 ``None``。"""
    if not plan:
        return None
    try:
        return (plan.get("ranks") or {}).get(_norm_code(code))
    except Exception:             # 脏 code 不该挡住分析
        return None


def _deep_slot_allows(plan: dict | None, code) -> bool:
    """这只标的是否被名额计划允许走深析（``plan is None`` = 不启用，都允许）。"""
    if not plan:
        return True
    rank = _deep_slot_rank(plan, code)
    if rank is None:
        return False
    return rank < int(plan.get("quota") or 0)


def _log_deep_slot_plan(plan: dict | None, mode: str) -> str | None:
    """把「这个名额给了谁、按什么排的」打成一行 INFO。

    不启用计划时静默（名额 0 / 全部被闸门跳过 / 名额够所有人都不打印）。
    返回消息串，便于测试直接断言格式。
    """
    if not plan:
        return None
    order = list(plan.get("order") or ())
    if not order:
        return None
    head = order[0]
    label = (plan.get("labels") or {}).get(head) or ""
    # random 只在名额后面加标记，top 的文案连空格都不变（既有日志被断言钉住）
    suffix = "（random）" if plan.get("strategy") == "random" else ""
    message = "深析名额 %d/%d%s：给 %s（%s）" % (
        min(int(plan.get("quota") or 0), len(order)),
        int(plan.get("total") or 0), suffix, head, label)
    logger.info("[%s] %s", mode, message)
    return message


def _sim_total_assets() -> float | None:
    """模拟账户总资产（现金 + 持仓市值）；算不出来返回 None。"""
    try:
        from backend import storage
        account = storage.get_account() or {}
        cash = float(account.get("cash") or 0.0)
        value = 0.0
        for pos in storage.list_positions() or []:
            price = pos.get("current_price") or pos.get("avg_cost") or 0
            value += float(price or 0) * float(pos.get("quantity") or 0)
        return cash + value
    except Exception as e:
        logger.debug("[deep_gate] 模拟账户总资产读取失败: %s", e)
        return None


def _deep_skip_all_candidates(cfg: dict, candidate_map: dict, codes, mode: str,
                              total_assets: float | None = None,
                              position_codes=None) -> tuple[bool, str]:
    """当日没有任何「闸门允许 + 一手买得起」的候选时，是否该整批跳过深度分析。

    ``analysis.deep_skip_when_no_executable`` 为真才生效（默认关）。返回值是
    ``(是否跳过, 原因)``；任何异常都返回 ``(False, "")``（宁可按原样跑，也不
    因为判定器自己出错而少分析）。

    **有持仓时永不跳过**（``position_codes`` 非空即返回 False）：持仓日的深度分析
    产出的是卖出建议，跳过它省下的钱远远抵不上一个没卖出去的仓位。

    这条护栏原先只是「碰巧」成立 —— 调用点的 ``fixed_stocks`` 在 real 模式下恰好
    就是持仓清单，于是 ``not fixed_stocks`` 顺带排除了有持仓的日子。可 ``fixed_stocks``
    的语义是「必跑清单」（sim 模式下是自选股），不是「持仓」；一旦有人重构它，
    跳过就会在持仓日悄悄生效，而且日志里看不出异常。所以这里改成显式判定。

    空集合是可信的「真空仓」：real 模式的持仓来自 ``get_holdings(strict=True)``，
    读不到会直接抛错终止整轮（见 ``run_analysis`` 开头），所以走到这里时
    ``position_codes`` 为空只可能是真的没持仓。

    为什么值得跳：深度分析一次 ≈50 万 token ≈2 元，而 2026-11-03 起的 11 个交易日
    共花 79.10 元、**100% 落在「可执行数 = 0」的日子**（`data/r37_deep_days.py`）。
    """
    # 护栏优先于开关：与开关是否打开无关，这条永远成立。
    held = {c for c in (position_codes or ()) if c}
    if held:
        logger.debug("[deep_gate] 有持仓 %d 只（%s），不跳过深度分析",
                     len(held), ",".join(sorted(held)[:5]))
        return False, ""
    analysis_cfg = (cfg or {}).get("analysis", {}) or {}
    if not analysis_cfg.get("deep_skip_when_no_executable"):
        return False, ""
    try:
        from backend.engine import deep_gate
        from backend.engine import market_regime
        from backend.engine import screener
    except Exception as e:
        logger.debug("[deep_gate] 模块不可用，按原样跑: %s", e)
        return False, ""
    try:
        risk_cfg = (cfg or {}).get("risk", {}) or {}
        pct = float(risk_cfg.get("max_position_pct") or 0.0)
    except (TypeError, ValueError):
        pct = 0.0
    if total_assets is None and mode != "real":
        total_assets = _sim_total_assets()
    if not total_assets or total_assets <= 0 or pct <= 0:
        return False, ""
    try:
        regime = market_regime.get_regime() or {}
    except Exception as e:
        logger.debug("[deep_gate] 档位读取失败，按未知档位放行: %s", e)
        regime = {}
    items = []
    for code in codes or []:
        key = _norm_code(code)
        cand = (candidate_map or {}).get(key) or {}
        items.append({
            "code": key,
            "price": cand.get("price"),
            "instrument_type": cand.get("instrument_type"),
        })
    try:
        verdict = deep_gate.should_skip_deep(
            items, budget=total_assets * pct, regime=regime,
            classify=screener._classify_etf)
    except Exception as e:
        logger.debug("[deep_gate] 判定失败，按原样跑: %s", e)
        return False, ""
    if verdict.get("skip"):
        return True, str(verdict.get("reason") or "没有可执行候选")
    return False, ""


def _apply_deep_skip_gate(cfg: dict, candidate_map: dict, codes, mode: str, *,
                          total_assets: float | None = None,
                          position_codes=None, state=None) -> bool:
    """把「今天要不要整批跳过深度分析」判定接到调用点上，并把结论记进 ``state``。

    这个函数存在的唯一理由是**让接线本身可被单测**。判定逻辑
    （``_deep_skip_all_candidates``）早就被单测覆盖了，但真正决定护栏是否生效的，
    是调用点有没有把 ``position_codes`` 传下去 —— 谁把这一行改成不传，护栏就静默
    失效，而既有测试全绿、日志里也看不出异常。把「调用 + 记账」收成一个小函数后，
    测试就能 ``mock.patch.object`` 掉底层，断言 kwargs 里 ``position_codes`` /
    ``total_assets`` 原样透传、``skip`` 原样返回、``state`` 的两个键写入时机不变。

    为什么护栏必须在有持仓时生效：持仓日深度分析产出的是**卖出建议**，跳过它省下的
    那点 token 钱，抵不上一个没卖出去的仓位。护栏本身在 ``_deep_skip_all_candidates``
    里（``position_codes`` 非空即返回 ``False``），这里只负责别在接线时把它弄丢。

    ``state`` 非 dict（含 ``None``）时跳过记账、不报错：不是每条调用路径都有状态字典，
    接线不该因此抛异常。底层已保证自己不抛，所以这里也不包 try/except。
    """
    skip, reason = _deep_skip_all_candidates(
        cfg, candidate_map, codes, mode,
        total_assets=total_assets, position_codes=position_codes)
    if isinstance(state, dict):
        state["skip_deep"] = skip
        state["skip_reason"] = reason
    return skip


def _repo_root() -> str:
    """仓库根目录（跟踪路径的基准）。

    不让 ``build_status`` 用 cwd：调度器进程的工作目录由镜像的 WORKDIR 决定，
    而 ``docker exec -w /app`` 手动跑脚本时又是另一个 cwd —— 同一个检查在两处
    得出不同答案最难排查。这里统一从 ``backend`` 包的位置推，永远指向代码根。
    """
    try:
        import backend as _backend_pkg
        return os.path.dirname(os.path.dirname(
            os.path.abspath(_backend_pkg.__file__)))
    except Exception:                 # noqa: BLE001 - 推不出来就退回 cwd
        return "."


def _log_build_status(mode: str) -> None:
    """打一行「进程启动时间 vs 跟踪文件 mtime」，陈旧时升级为 WARNING。

    生产代码经 bind mount 进容器，改文件**不会**重启进程：2026-11-18 发现调度器
    已经 5 天没重启，那 5 天合并的功能（深度跳过闸门、三行日报）一行都没生效，
    日志里也没有任何提示。容器里没有 git、没有 ps，所以用 ``/proc/<pid>`` 目录的
    mtime 当启动时间，与关键文件的 mtime 比 —— 不依赖仓库、只读、毫秒级。

    pid 取**当前进程**：这段代码跑在调度器里，它的启动时间就是服务启动时间；
    在测试或 CLI 里则等于本进程启动时刻，不会误报。**永不抛异常**：这是一个
    旁路提示，不能把盘前主流程带挂。
    """
    try:
        from backend.engine import runtime_build

        root = _repo_root()
        # 跟踪路径必须传**绝对**路径：file_mtimes 用 target 直接做存在性检查
        # （相对 cwd），root 只决定返回键的相对形式。只给 root 不给绝对路径，
        # 在 cwd≠仓库根时（如 docker exec -w /tmp）会扫到 0 个文件而误判「新」。
        paths = tuple(os.path.join(root, p)
                      for p in runtime_build.DEFAULT_TRACKED)
        status = runtime_build.build_status(pid=os.getpid(), paths=paths,
                                            root=root)
        stale = status.get("stale") or []
        if status.get("up_to_date") is False and stale:
            logger.warning(
                "[%s] 进程启动于 %s，但有 %s 个文件在那之后被修改（%s）—— "
                "新代码尚未生效，请 docker restart quant-scheduler",
                mode, status.get("started_at"), len(stale),
                ", ".join(stale[:3]))
        else:
            logger.debug("[%s] 代码版本检查：started=%s up_to_date=%s",
                         mode, status.get("started_at"),
                         status.get("up_to_date"))
    except Exception as e:            # noqa: BLE001 - 旁路提示绝不拖垮主流程
        logger.debug("[%s] 代码版本检查不可用: %s", mode, e)


def _run_pre_market_impl(mode: str = "sim", manual: bool = False, fast: bool = False):
    """
    盘前主流程。
    mode="sim"  → 分析 watchlist 中的标的
    mode="real" → 分析 MySQL holdings 中的实盘标的
    manual=True → 手动触发，忽略 auto_analyze/auto_screen 开关
    fast=True   → 快速巡检（跳过辩论，约 10~30 秒/只）
    """
    if not manual and not is_trading_day():
        logger.info("今日非交易日，跳过分析")
        return

    from backend import storage
    from backend.engine.analyst import analyze_stock, analyze_stock_fast
    from backend.engine.paper import PaperEngine
    from backend.engine.risk import RiskEngine
    from backend.engine.screener import run_screening, get_latest_screening
    from backend.engine.progress import start_task, update_step, update_total, finish_task, fail_task
    from backend.engine import signal_history
    from backend.ws import broadcast
    from backend.config import get_watch_codes
    from backend.models import Action

    _log_build_status(mode)
    cfg      = get_config()
    sim_cfg  = cfg.get("sim",  {})
    real_cfg = cfg.get("real", {})
    task_id  = str(uuid.uuid4())[:8]

    # ── 决定分析目标 ──────────────────────────────────────────────
    real_holdings: list[dict] = []
    real_summary: dict | None = None
    portfolio_ctx: dict[str, dict] = {}   # code → 持仓上下文，注入信号富化

    if mode == "real":
        from backend.mysql_db import get_holdings, get_account_summary
        # 读不到持仓 ≠ 空仓。老实现用非 strict 版本，MySQL 抛错时静默返回 []，
        # 于是「有持仓」被当成「没持仓」继续分析：卖出被降级成持有、仓位按
        # 空账户算成 0，整批信号看起来一切正常（2026-10 真实发生过：
        # 六次盘中任务被记成 succeeded）。宁可整轮失败，也不要输出一批
        # 基于空账户的判断。
        real_holdings = get_holdings(strict=True)
        real_summary = get_account_summary()
        if real_summary is None:
            raise RuntimeError(
                "实盘账户数据不可用（account_summary 读取失败）—— 不能用空账户继续分析，"
                "否则仓位/成本/可卖数量会全部按 0 计算")
        fixed_stocks = [str(h["stock_code"]).zfill(6) for h in real_holdings if h.get("stock_code")]
        do_screen    = real_cfg.get("auto_screen", True) if not manual else True
        do_analyze   = True if manual else real_cfg.get("auto_analyze", False)
        # 构建每只持仓的上下文快照
        from backend.mysql_db import account_equity
        total_assets = account_equity(real_summary, real_holdings)
        for h in real_holdings:
            code = _norm_code(str(h.get("stock_code", "")))
            if not code:
                continue
            cost = float(h.get("avg_cost") or 0)
            price = h.get("current_price") or cost
            cnt = h.get("count") or 0
            mv = round(price * cnt, 2) if price else 0
            pnl = round(mv - cost * cnt, 2) if cost else 0
            pnl_pct = round((price - cost) / cost, 4) if cost else 0
            weight = round(mv / total_assets, 4) if total_assets > 0 else 0
            portfolio_ctx[code] = {
                "holding": True,
                "cost_price": cost,
                "current_price": price,
                "quantity": cnt,
                "market_value": mv,
                "profit": pnl,
                "profit_pct": pnl_pct,
                "weight_pct": weight,
                "module": h.get("module", ""),
                "stock_name": h.get("stock_name", ""),
            }
    else:
        fixed_stocks = get_watch_codes()
        do_screen    = sim_cfg.get("auto_screen", True) if not manual else False
        do_analyze   = True if manual else sim_cfg.get("auto_analyze", True)

    if not do_analyze:
        logger.info(f"[{mode}] 未开启自动分析，跳过")
        return {"skipped": True,
                "reason": f"配置未开启自动分析（{mode}.auto_analyze=false）"}

    # ── 启动统一任务（选股+分析 合并为一个进度条，避免中间 "已完成" 闪烁）──
    est_total = (1 if do_screen else 0) + len(fixed_stocks)
    if start_task(task_id, "analyzing", mode, est_total,
                  f"[{mode}] 准备分析 {len(fixed_stocks)} 只标的...") is None:
        # P2-1：同模式任务已在运行（手动选股/分析占用中），不覆盖他人进度
        logger.warning(f"[{mode}] 已有同模式任务在运行，本次启动跳过")
        return {"skipped": True, "reason": "同模式任务已在运行"}
    logger.info(f"[{mode}] 盘前流程开始：选股={do_screen}，固定={fixed_stocks}")

    # ── 选股（作为任务的第一步，不单独 finish）────────────────────
    screened = []
    candidate_map: dict[str, dict] = {}
    if do_screen:
        update_step("全市场选股", "running", "拉取全市场实时行情...", mode=mode)
        try:
            screened = run_screening(mode=mode)
            candidate_map = _build_candidate_map(get_latest_screening(mode).get("candidates", []))
            update_step("全市场选股", "done",
                        f"选出 {len(screened)} 只候选股", f"+{len(screened)} 只", mode=mode)
        except Exception as e:
            update_step("全市场选股", "error", str(e)[:80], mode=mode)
            logger.error(f"选股失败: {e}")
    else:
        candidate_map = _build_candidate_map(get_latest_screening(mode).get("candidates", []))

    # ── 深度分析上限：只裁选股候选（按评分序取前 N），持仓/监控标的不受限 ──
    screening_cfg = cfg.get("screening", {})
    deep_limit = int(screening_cfg.get("deep_analyze_limit", 5) or 0)
    if deep_limit > 0 and len(screened) > deep_limit:
        logger.info(f"[{mode}] 深度分析上限 {deep_limit}：选股候选 {len(screened)} 只取前 {deep_limit} 只（持仓不受限）")
        screened = screened[:deep_limit]

    # ── 更新真实总步骤数 ──────────────────────────────────────────
    all_stocks = list(dict.fromkeys(fixed_stocks + screened))
    if not all_stocks:
        finish_task(f"[{mode}] 无可分析标的", task_id=task_id, mode=mode)
        return {"skipped": True, "reason": "无可分析标的"}
    update_total((1 if do_screen else 0) + len(all_stocks), mode=mode)
    # 混合模式：持仓只是巡检（走快速分析），候选才是决策（走深度分析）。
    # 每天省 5 只持仓 × 7 次推理模型调用，套餐额度消耗降一大半。
    holdings_fast = (not fast
                     and bool(cfg.get("analysis", {}).get("holdings_fast", False)))
    holding_codes = {_norm_code(c) for c in fixed_stocks}
    # 「有没有持仓」必须看真实仓位：real 用券商回报，sim 用本地持仓表。
    # 不能用 holding_codes —— sim 的 fixed_stocks 是自选股，不是持仓。
    if mode == "real":
        position_codes = {_norm_code(h.get("stock_code")) for h in (real_holdings or [])}
        # 名额排序用：portfolio_ctx 里已按现价（缺失回落成本价）算好每只的市值。
        holding_values = {c: _to_float((portfolio_ctx.get(c) or {}).get("market_value"))
                          for c in position_codes}
    else:
        _sim_positions = storage.list_positions() or []
        position_codes = {_norm_code(p.get("stock_code")) for p in _sim_positions}
        holding_values = _position_market_values(_sim_positions)
    mode_label = ("快速巡检" if fast else
                  "深度分析（持仓快速巡检）" if holdings_fast else "深度分析")
    logger.info(f"[{mode}] 分析队列（{mode_label}）：{all_stocks}")

    risk  = RiskEngine()
    paper = PaperEngine()
    # T+1 解锁必须发生在「今天第一笔卖出判断」之前。原先它只在盘后
    # run_post_market() 里跑，于是昨天买的仓位今天盘前仍是「可卖 0」，
    # 止损卖单被记成「T+1 未解禁」跳过 —— 实际把 T+1 拖成了 T+2。
    # 今天新买的仓位 buy_date=今天，不会被这次解锁放开，规则不变。
    if mode == "sim":
        paper.t1_unlock()
    collected_signals: list[dict] = []   # 收集本次所有信号，用于邮件推送
    analysis_errors: list[str] = []
    # ML 裁判没生效时记在这里：这条「二次审查」是买入前的最后一道，
    # 它静默缺席的话，台账上看起来和「审查通过」完全一样。
    umpire_gaps: list[str] = []
    # 本次分析批次标识：同一次 run_pre_market 的所有信号共享，前端据此分组
    batch_id = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ── 止损止盈检查 ──────────────────────────────────────────────
    if mode == "sim":
        stop_signals = risk.generate_stop_signals()
        for sig in stop_signals:
            sig_dict = sig.model_dump()
            sig_dict["mode"] = mode
            sig_dict["batch"] = batch_id
            _enrich_signal_decision(sig_dict, None, mode, {})
            sig_id = storage.save_signal(sig_dict)
            qty = _get_available_qty(sig.stock_code)
            order = (paper.place_order(sig_id, sig.stock_code, sig.action, qty)
                     if qty > 0 else None)
            _record_execution(sig_dict, sig_id, order,
                              "可卖数量为 0（无持仓或 T+1 未解禁），未下单")
            broadcast({"type": "signal", "data": sig_dict})
            collected_signals.append(sig_dict)
    elif mode == "real" and real_holdings:
        stop_signals = risk.generate_stop_signals_real(real_holdings)
        for sig in stop_signals:
            sig_dict = sig.model_dump()
            sig_dict["mode"] = mode
            sig_dict["batch"] = batch_id
            _enrich_signal_decision(sig_dict, None, mode, portfolio_ctx)
            stop_sig_id = storage.save_signal(sig_dict)
            # 实盘只出建议：止损卖出也必须在台账里写明「没有下单」。
            _record_execution(sig_dict, stop_sig_id, None,
                              "实盘模式不下单（仅生成建议）",
                              status="not_executed")
            broadcast({"type": "signal", "data": sig_dict})
            collected_signals.append(sig_dict)

    # ── 逐只分析（支持并行）──────────────────────────────────────
    from backend.engine.analysis_logger import ensure_attached
    order_lock = threading.Lock()   # 撮合下单串行化，防止并行时资金竞态

    def _error_signal(code: str, reason: str) -> dict:
        """分析失败也要进台账：否则邮件/复盘里这只标的凭空消失。"""
        return _build_error_signal(code, reason, mode, batch_id)

    def _analyze_one(code: str):
        nonlocal deep_spend          # 批内重读「今日已用」会换掉这个 dict
        ensure_attached()   # 防止第三方库清空 root handlers 导致日志捕获中断
        update_step(code, "running", f"正在分析 {code}...", mode=mode)
        # 走到分析器之后才知道真实模式（降级会改写 want_deep）；异常若发生在
        # 这个点之前就保持 None —— 那时「实际用了哪种分析」根本不成立。
        analysis_kind = None
        try:
            candidate = candidate_map.get(_norm_code(code))
            itype = (candidate or {}).get("instrument_type")
            # 混合模式：持仓走快速巡检，候选走深度分析
            want_deep = _want_deep_analysis(
                fast=fast, skip_deep_today=skip_deep_today,
                holdings_fast=holdings_fast, is_holding=code in holding_codes)
            if want_deep and not _deep_slot_allows(deep_plan, code):
                # 名额不够时只做快速分析：次序在开跑前就定了，先抢到锁不再有用。
                # 不预扣、也不计入 deep_budget_skips —— 这是「没排上」，不是
                # 「预算用尽」，后者才该是 WARNING。
                logger.debug("[%s] 深析名额未轮到 %s，走快速分析", mode, code)
                want_deep = False
            if want_deep and (deep_limits.get("token_limit")
                              or deep_limits.get("call_limit")):
                verdict = {"allow": True, "reason": None}
                try:
                    with deep_budget_lock:
                        if _refresh_deep_spend_if_stale(deep_state):
                            deep_spend = deep_state["spend"]
                        before = int(deep_spend.get("tokens") or 0)
                        verdict = _reserve_deep_slot(deep_limits, deep_spend,
                                                     deep_reserve)
                        after = int(deep_spend.get("tokens") or 0)
                        if after > before:
                            deep_state["reserved"] = (int(deep_state.get("reserved") or 0)
                                                      + (after - before))
                except Exception as e:   # 预算模块异常不能挡住分析
                    logger.debug("[%s] 深度分析预算判定失败，放行: %s", mode, e)
                if not verdict.get("allow"):
                    want_deep = False
                    deep_budget_skips.append(code)
                    logger.warning("[%s] 深度分析预算用尽（%s）：%s 降级为快速分析",
                                   mode, verdict.get("reason"), code)
            analyzer = analyze_stock if want_deep else analyze_stock_fast
            # 降级（名额 / 预算 / fast）已经把 want_deep 改成 False，这里取到
            # 的就是真正跑的分析模式，台账按它记，而不是按「本来想跑哪种」。
            analysis_kind = _analysis_kind(want_deep)
            signal = analyzer(code, instrument_type=itype)
            if signal.reasoning.startswith("分析异常:"):
                sig_dict = _error_signal(
                    code, signal.reasoning.split(":", 1)[-1].strip())
                sig_dict["analysis_kind"] = analysis_kind
                storage.save_signal(sig_dict)
                collected_signals.append(sig_dict)
                analysis_errors.append(code)
                update_step(code, "error", "模型分析失败，请查看日志", mode=mode)
                broadcast({"type": "signal", "data": sig_dict})
                return
            # 空仓标的没有「卖出」可言 —— 卖出是「这只标的值不值得持有」的
            # 观点，不是处置指令。留着它只会在邮件里生成一条永远无法执行的
            # 卖出（2026-10-20 511130/511090 空仓卖出还被风控记成
            # 「实盘单日亏损超限」）。未持有时降为持有，判断留在理由里。
            # 实盘与模拟同口径：模拟账户空仓时，「卖出 xxx」同样没有执行含义。
            if signal.action == Action.SELL:
                final_action, note = signal_history.downgrade_unheld_sell(
                    signal.action.value, _norm_code(code) in position_codes)
                if note:
                    signal.action = Action.HOLD
                    signal.reasoning = note + signal.reasoning
                    logger.warning(f"[{mode}] {code} {note}")
            # 实盘/模拟分路风控
            if mode == "real":
                passed, reason = risk.check_signal_real(signal, real_holdings, real_summary)
            else:
                passed, reason = risk.check_signal(signal, mode)
            signal.passed_risk = passed
            signal.reject_reason = reason

            # ML 裁判：对通过风控的买入信号做二次审查
            umpire_verdict = None
            umpire_state = None
            if passed and signal.action == Action.BUY:
                try:
                    from backend.engine.umpire import get_umpire
                    umpire = get_umpire()
                    if umpire.available:
                        umpire_verdict = umpire.judge(code, itype)
                        if umpire_verdict and umpire_verdict["verdict"] == "veto":
                            signal.passed_risk = False
                            signal.reject_reason = f"ML裁判否决：{umpire_verdict['reason']}"
                            passed = False
                    else:
                        # 裁判没训练/没加载：这条买入没有二次审查。写进台账，
                        # 否则「审查通过」和「根本没有审查」长得一模一样。
                        umpire_state = _umpire_state_unavailable(umpire)
                        umpire_gaps.append(code)
                except Exception as e:
                    logger.warning(f"Umpire 裁判异常 {code}: {e}")
                    umpire_state = _umpire_state_error(e)
                    umpire_gaps.append(code)

            sig_dict = signal.model_dump()
            sig_dict["mode"] = mode          # 记录模式，前端按模式隔离
            sig_dict["batch"] = batch_id     # 分析批次，前端据此分组
            sig_dict["analysis_kind"] = analysis_kind   # deep / fast，事后可按模式复盘
            if umpire_verdict:
                sig_dict["umpire"] = umpire_verdict
            elif umpire_state:
                sig_dict["umpire"] = umpire_state
            _enrich_signal_decision(sig_dict, candidate, mode, portfolio_ctx)
            sig_id = storage.save_signal(sig_dict)
            collected_signals.append(sig_dict)

            if mode == "sim" and passed and signal.action != Action.HOLD:
                with order_lock:
                    order = None
                    fallback = "未下单"
                    if signal.action == Action.BUY:
                        # 模型不一定会给 target_price。原来这里回落到 1.0 —— 那是
                        # 按「每份 1 元」算数量，再用真实价成交，实际占用资金会是
                        # 仓位上限的若干倍（ETF 越贵倍数越大）。宁可不下单，也不
                        # 能用假价格算出一个假数量。
                        price = signal.target_price or get_realtime_price(code) or 0
                        qty = risk.calc_buy_quantity(code, price, itype) if price > 0 else 0
                        fallback = "没有可用价格，未下单"
                        if qty > 0:
                            order = paper.place_order(sig_id, code, signal.action, qty)
                        else:
                            logger.warning(
                                "[%s] %s 没有可用价格或可用数量（target_price=%s，现价=%s），本次不下单",
                                mode, code, signal.target_price, price)
                    elif signal.action == Action.SELL:
                        qty = _get_available_qty(code)
                        fallback = "可卖数量为 0（无持仓或 T+1 未解禁），未下单"
                        if qty > 0:
                            order = paper.place_order(sig_id, code, signal.action, qty)
                        else:
                            logger.warning("[%s] %s 可卖数量为 0，本次不下单", mode, code)
                    _record_execution(sig_dict, sig_id, order, fallback)
            elif mode == "real" and passed and signal.action != Action.HOLD:
                # 实盘当前只出建议、不下单（execution_guard 里也是这么声明的）。
                # 但「不下单」必须写进台账：否则复盘会把从未发生的交易
                # 当成真实战绩算命中率。
                _record_execution(sig_dict, sig_id, None,
                                  "实盘模式不下单（仅生成建议）",
                                  status="not_executed")

            if not passed:
                result = f"风控拦截: {reason}"
            else:
                result = f"{signal.action.value} 置信度{int(signal.confidence*100)}%"
            broadcast({"type": "signal", "data": sig_dict})
            update_step(code, "done", result, result, mode=mode)
        except Exception as e:
            analysis_errors.append(code)
            logger.error(f"处理 {code} 异常: {e}", exc_info=True)
            # 异常也要落台账：原来只往 collected_signals 塞一个最小 dict，
            # 库里没有记录、复盘看不到，邮件里也只能显示成一次 0% 的持有。
            try:
                sig_dict = _error_signal(code, f"标的处理失败: {e}")
                if analysis_kind:
                    sig_dict["analysis_kind"] = analysis_kind
                storage.save_signal(sig_dict)
            except Exception as e2:   # 落库失败不能再炸一次
                logger.error(f"写入异常信号失败 {code}: {e2}")
                sig_dict = _error_signal(code, f"标的处理失败: {e}")
            collected_signals.append(sig_dict)
            broadcast({"type": "signal", "data": sig_dict})
            update_step(code, "error", str(e)[:60], mode=mode)

    # 上限从 4 提到 8：实测单只 ETF 深度分析约 6.5~8 分钟（2 个分析师 + 1 轮
    # 辩论 + 1 轮风险讨论），15 只候选 2 路要 45~50 分钟，盘前 08:50 跑完已过
    # 09:30 开盘，买入建议等于迟到一个开盘。4 路并发在本机 64 核/61G 上实测
    # 无 429、无串行化（4 只 476 秒），6 路可在 09:10 前收工。
    parallel = max(1, min(int(screening_cfg.get("analyze_parallel", 2) or 1), 8))

    # ── 深度分析日预算（只拦深度路径；fast / 持仓巡检本来就不烧钱）──
    # 限额来自环境变量（QT_DEEP_DAILY_TOKEN_BUDGET / QT_DEEP_DAILY_CALL_LIMIT，
    # 0 或未设为不限）。默认不限：开了闸门却没人配额度，等于静默把深度分析
    # 全关掉；这里只在显式配置时才启用，并把「今天已用多少」打进日志。
    deep_limits = {"token_limit": 0, "call_limit": 0}
    deep_spend = {"tokens": 0, "calls": 0, "failed": 0}
    deep_reserve = DEFAULT_DEEP_TOKEN_RESERVE
    deep_budget_skips: list[str] = []
    deep_budget_lock = threading.Lock()
    deep_state: dict = {"spend": deep_spend, "reserved": 0, "at": time.monotonic()}
    # 今日深析名额次序（None = 不启用计划，走原有预算闸门）；稍后按
    # 「持仓市值 → 候选评分」排好再填，_analyze_one 只读它。
    deep_plan: dict | None = None
    try:
        from backend.engine import deep_budget as _deep_budget
        deep_limits = _deep_budget.read_limits()
        _analysis_cfg = cfg.get("analysis", {}) or {}

        # 按资产比例折算日预算：token 花的是账户的钱，配置里写「年化最多
        # 0.5% 总资产」比写死一个 token 数更贴近用户真正在意的东西；资产变了
        # 额度自己跟着变。与配置上限取小 —— 配置是硬上限，资产折算只是把
        # 上限再压低，绝不会放宽。
        nav_budget = None
        try:
            nav_budget = _nav_budget(_analysis_cfg, total_assets)
        except NameError:
            # fast / manual 路径在 real 分支之前就返回了，没有 total_assets。
            nav_budget = None
        if nav_budget:
            deep_limits = _merge_nav_limit(deep_limits, nav_budget)
            try:
                nav_days = int(getattr(_deep_budget, "TRADING_DAYS_PER_YEAR",
                                       250) or 250)
            except (TypeError, ValueError):
                nav_days = 250
            logger.info("[%s] 深度分析预算按资产折算：资产 %.2f 元 × %.2f%%/年 "
                        "÷ %s 天 = %.4f 元/天，折合 %s token；与配置上限取小后 = %s token",
                        mode, total_assets, nav_budget["pct"], nav_days,
                        nav_budget["yuan"], nav_budget["tokens"],
                        deep_limits.get("token_limit"))
            if int(nav_budget.get("tokens") or 0) <= 0:
                # 0 元预算（资产极小 / 单价极高）。下游 token_limit=0 的语义是
                # 「不限」，_merge_nav_limit 已把它夹到 1（只放开第一只），这句
                # WARNING 负责把「额度其实是 0」说清楚。
                logger.warning("[%s] 按资产折算的日额度为 0（%.6f 元/天），"
                               "今天最多放行 1 次深度分析", mode,
                               nav_budget.get("yuan") or 0)

        deep_reserve = _resolve_deep_reserve(_analysis_cfg, deep_limits)
        if deep_limits.get("token_limit") or deep_limits.get("call_limit"):
            deep_spend = _deep_spend_today()
            deep_state = {"spend": deep_spend, "reserved": 0, "at": time.monotonic()}
            logger.info("[%s] 深度分析预算：今日已用 %s token / %s 次，"
                        "限额 %s token / %s 次，单只预留 %s token",
                        mode, deep_spend.get("tokens"), deep_spend.get("calls"),
                        deep_limits.get("token_limit"), deep_limits.get("call_limit"),
                        deep_reserve)
            token_limit = int(deep_limits.get("token_limit") or 0)
            if token_limit and deep_reserve >= token_limit and not fast:
                # 单只预留已经顶到（或超过）整天的额度：今天最多跑 1 次深析，
                # 显式预留高于限额时连 1 次都跑不了。这不是「预留太保守」，而是
                # 额度（QT_DEEP_DAILY_TOKEN_BUDGET）本身就只够一次；不在这里改
                # 额度（钱是用户的），只把事实喊出来。
                # fast=True 时压根不会选深度分析器，喊这句只会变成噪声
                # （既有用例 test_fast_mode_bypasses_gate_when_budget_exhausted
                # 就断言 fast 模式不产生 WARNING）。
                runs_hint = ("今天最多 1 次深度分析" if deep_reserve <= token_limit
                             else "深度分析会被全部拦下（显式预留高于限额 = 关掉深析）")
                logger.warning(
                    "[%s] 单只预留 %s token 已达日限额 %s token：%s，"
                    "其余会降级为快速分析。这不是预留太保守，而是额度只够一次；"
                    "要提高额度请改 QT_DEEP_DAILY_TOKEN_BUDGET",
                    mode, deep_reserve, token_limit, runs_hint)
            if deep_spend.get("unavailable"):
                logger.warning("[%s] 今日深度分析用量读不到，本轮不做预算拦截", mode)
    except Exception as e:
        logger.warning("[%s] 深度分析预算初始化失败，不做拦截: %s", mode, e)

    # ── 当日「没有任何可执行标的」时整批跳过深度分析（默认关）─────────
    # 深度分析一次 ≈50 万 token ≈2 元；防御档 / 买不起一手的日子，它产生的
    # 观点不可能变成成交。开关打开才生效，且只在「必跑清单」全是候选时判定
    # （有持仓巡检的日子照旧，因为卖出建议确实影响决策）。
    skip_deep_today, skip_deep_reason = False, ""
    if not fast and not manual and not fixed_stocks:
        gate_assets = None
        if mode == "real":
            try:
                gate_assets = total_assets        # 上面用 account_equity 算过
            except NameError:
                gate_assets = None
        skip_deep_today = _apply_deep_skip_gate(
            cfg, candidate_map, screened, mode,
            total_assets=gate_assets, position_codes=position_codes, state=deep_state)
        skip_deep_reason = deep_state.get("skip_reason") or ""
        if skip_deep_today:
            logger.warning("[%s] 今日没有可执行候选（%s），%s 只候选全部降级为快速分析",
                           mode, skip_deep_reason, len(screened))

    # ── 深析名额排序：开跑前定好「谁配拿这一个名额」，并发抢锁不再决定结果 ──
    # 只对「本来就有资格深析」的标的排序（fast / 全部跳过 / holdings_fast 的
    # 持仓天然不参与）；排序/打日志失败都不许挡住分析，退回原预算闸门。
    try:
        deep_slot_codes = [
            c for c in all_stocks
            if _want_deep_analysis(fast=fast, skip_deep_today=skip_deep_today,
                                   holdings_fast=holdings_fast,
                                   is_holding=c in holding_codes)
        ]
        # 策略开关只影响「名额给谁」；day 取本批次 batch_id 的日期前缀
        # （上面按 datetime.now().strftime("%Y-%m-%d %H:%M:%S") 生成，与同一次
        # 盘前流程的批次日期天然一致，不另取时钟）。
        deep_slot_strategy = _deep_slot_strategy(
            (cfg.get("analysis") or {}).get("deep_slot_strategy"))
        deep_plan = _deep_slot_plan(
            codes=deep_slot_codes, position_codes=position_codes,
            holding_values=holding_values, candidate_map=candidate_map,
            limits=deep_limits, spend=deep_spend, reserve=deep_reserve,
            strategy=deep_slot_strategy, day=(batch_id or "")[:10])
        _log_deep_slot_plan(deep_plan, mode)
    except Exception as e:        # 排序是旁路，算不出来就按原样跑
        logger.debug("[%s] 深析名额排序失败，按原预算闸门执行: %s", mode, e)
        deep_plan = None

    # ── 新闻预热：顺序打分 15 只要 30+ 秒，先并发把缓存填好 ──
    # 放在分析循环之前、候选已定的位置；失败不影响主流程（缓存自然冷启动）。
    try:
        from backend.engine import news_sentiment as _ns
        _warm_types = {}
        for _c in all_stocks:
            _k = _norm_code(_c)
            _warm_types[_k] = (candidate_map.get(_k) or {}).get("instrument_type")
        _warm = _ns.prewarm([_norm_code(c) for c in all_stocks], _warm_types,
                            max_workers=max(1, min(4, parallel)), timeout_s=45)
        logger.info(f"[{mode}] 新闻预热：{_warm}")
    except Exception as e:
        logger.info(f"[{mode}] 新闻预热跳过：{e}")

    if parallel <= 1 or len(all_stocks) <= 1:
        for code in all_stocks:
            _analyze_one(code)
    else:
        from concurrent.futures import ThreadPoolExecutor
        logger.info(f"[{mode}] 并行分析启用：{parallel} 路 × {len(all_stocks)} 只标的")
        with ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="analyze") as pool:
            list(pool.map(_analyze_one, all_stocks))

    complete_task = fail_task if analysis_errors else finish_task
    complete_task(f"[{mode}] 分析{'不完整' if analysis_errors else '完成'}，共 {len(all_stocks)} 只标的，失败 {len(analysis_errors)} 只",
                     task_id=task_id, mode=mode)
    broadcast({"type": "refresh", "data": {}})

    # ── 冲突回写：今天 AI 说卖的，抑制选股结果中的买入建议 ──────
    if do_screen and collected_signals:
        _suppress_sold_candidates(collected_signals, mode)

    # ── 邮件推送（后台线程，不阻塞主流程）─────────────────────────
    if collected_signals:
        # scope：把「本次有没有做全市场选股」带进邮件。模拟任务默认
        # sim.auto_screen=false，每天只巡检自选股那几只；不说清楚的话，
        # 「今日无买卖信号」会被读成「今天全市场没有机会」（实测如此）。
        # candidates/deep_limit：选股出 15 只、只深度分析前 5 只，邮件里得写出来，
        # 否则「只有 5 只标的」看起来像全市场只有 5 只。
        scope = {
            "screened": bool(do_screen),
            "queued": len(all_stocks),
            "candidates": len(screened),
            "deep_limit": deep_limit,
        }
        threading.Thread(
            target=_send_daily_email,
            args=(collected_signals, mode, scope),
            daemon=True,
        ).start()
    logger.info(f"[{mode}] 盘前分析完成")
    if analysis_errors:
        raise RuntimeError(f"分析不完整：{len(analysis_errors)}/{len(all_stocks)} 只标的失败")
    # 止损/止盈扫描账本一并带回：模拟盘与实盘同口径，缺价/缺成本要能被看见，
    # 否则「今天没触发止损」和「今天压根没扫到」在台账里长得一样。
    return {"skipped": False, "analyzed": len(all_stocks),
            "failed": len(analysis_errors), "signals": len(collected_signals),
            "screened": bool(do_screen),
            "umpire_unavailable": len(umpire_gaps),
            "deep_budget_skips": len(deep_budget_skips),
            "deep_skip_reason": skip_deep_reason,
            "deep_reserve": int(deep_reserve or 0),
            "stop_scan": dict(getattr(risk, "stop_scan", {}) or {})}


def run_post_market():
    from backend.engine.paper import PaperEngine
    from backend.engine.portfolio import record_daily_nav
    from backend.engine.price_sync import record_today_pnl
    paper = PaperEngine()
    paper.t1_unlock()
    record_daily_nav()
    try:
        record_today_pnl()
    except Exception as e:
        logger.error(f"实盘盈亏记录失败: {e}")
    # 收盘后补齐当日 K 线，次日盘前分析就是纯读库，不用现场联网
    try:
        from backend.engine.bar_store import warmup
        logger.info("K线库补齐：%s", warmup(years=3).get("message"))
    except Exception as e:
        logger.warning(f"K线库补齐失败（不影响结算）: {e}")
    # 信号复盘：每条 AI 信号 5 日后的实际表现（纯本地计算，K线补齐之后跑）
    try:
        from backend.engine import signal_review
        signal_review.review()
    except Exception as e:
        logger.warning(f"信号复盘失败（不影响结算）: {e}")
    # 新闻同理：每天收一次，量是累积的，某天某源抽风也不影响历史
    try:
        from backend.engine import news_ingest, news_store
        r = news_ingest.ingest(force=True)
        n = news_store.prune()
        logger.info("新闻汇集：新增 %d 条，清理过期 %d 条，库存 %d 条",
                    r.get("added", 0), n, r.get("total", 0))
    except Exception as e:
        logger.warning(f"新闻汇集失败（不影响结算）: {e}")
    # 每日指标（资金流/停牌/估值）：按交易日批量取，一次拿回全市场
    try:
        from backend.engine import metrics_ingest, metrics_store
        r = metrics_ingest.ingest_day()
        metrics_store.prune()
        metrics_store.prune_irrelevant()   # 关注范围会变（如移出自选池）
        logger.info("指标汇集：%s", {k: v for k, v in r.items() if k != "date"})
    except Exception as e:
        logger.warning(f"指标汇集失败（不影响结算）: {e}")
    # 筹码单独一条：东财是按标的取（一次回 90 天）而不是按日取全市场，
    # 所以只刷「最新数据超过 30 天」的那些，摊下来每天几次请求。
    try:
        from backend.engine import chip_ingest
        logger.info("筹码汇集：%s", chip_ingest.refresh())
    except Exception as e:
        logger.warning(f"筹码汇集失败（不影响结算）: {e}")
    # ETF 份额：申赎口径的真实资金流向，上交所+深交所各一次调用
    try:
        from backend.engine import metrics_ingest
        logger.info("ETF份额汇集：%s", metrics_ingest.ingest_etf_share())
    except Exception as e:
        logger.warning(f"ETF份额汇集失败（不影响结算）: {e}")
    # 持仓相关性：几只 ETF 是否真的分散（纯本地计算）
    try:
        from backend.engine import portfolio_corr
        r = portfolio_corr.update_real()
        if r.get("available"):
            logger.info("持仓相关性：平均两两相关 %.3f（%s）",
                        r.get("avg_pairwise_corr"),
                        "分散不足，建议留意" if r.get("warning") else "正常")
    except Exception as e:
        logger.warning(f"持仓相关性失败（不影响结算）: {e}")
    logger.info("盘后结算完成")


def run_price_sync():
    """盘中/收盘价格同步。

    **返回结构化结果**，不能再吞掉异常后 `return None`。

    真实生产事故：正式账本（MySQL）不可用时，`sync_realtime_prices()` 内部
    先 `get_holdings()` 拿到空列表、随后静默返回；本函数又用裸 `except`
    把一切异常吞掉并返回 None，调度层的 `_stage` 只看到「函数正常跑完」，
    于是 `intraday_sync_am` 连续 6 次被记成 `succeeded`。
    台账上的「成功」与实际「什么都没同步」完全脱节。

    现在把每个子步骤的结果显式返回，由 `_stage`/`_overall` 判定
    failed / partial。价格同步本身失败属于**核心失败**。
    """
    from backend.engine.price_sync import sync_realtime_prices
    from backend.ws import broadcast

    result = {"price_sync": "skipped", "stops": "skipped", "alerts": "skipped",
              "stops_scan": None, "alerts_scan": None, "errors": []}

    try:
        sync_realtime_prices()
        broadcast({"type": "price_update", "data": {}})
        result["price_sync"] = "ok"
    except Exception as e:
        logger.error(f"价格同步失败: {e}")
        result["price_sync"] = "failed"
        result["errors"].append(f"价格同步失败: {e}")

    # 价格已更新，顺带做盘中止损/止盈监控（独立 try，同步失败不阻断）
    try:
        result["stops_scan"] = _check_intraday_stops()
        result["stops"] = "ok"
    except Exception as e:
        logger.error(f"盘中止损监控异常: {e}")
        result["stops"] = "failed"
        result["errors"].append(f"盘中止损监控异常: {e}")

    # 到价条件提醒
    try:
        from backend.engine.price_alerts import check_alerts
        result["alerts_scan"] = check_alerts()
        result["alerts"] = "ok"
    except Exception as e:
        logger.error(f"到价提醒检查异常: {e}")
        result["alerts"] = "failed"
        result["errors"].append(f"到价提醒检查异常: {e}")

    return result


# {date_str: {stock_code, ...}} 当日已提醒的标的，防止每 5 分钟重复轰炸
_stop_alerted: dict[str, set] = {}


def run_chip_monthly_check():
    """筹码因子月检：IC 达标自动纳入评分投票，不达标保持沉默。"""
    if not is_trading_day():
        logger.info("今日非交易日，跳过筹码月检")
        return
    try:
        from backend.engine.chip_signal import monthly_check
        monthly_check()
    except Exception as e:
        logger.warning(f"筹码月检失败: {e}")


def _check_intraday_stops() -> dict:
    """盘中止损/止盈监控总入口：模拟盘真平仓，实盘只出建议。

    **为什么模拟盘必须盘中扫**：`PaperEngine` 是这套系统里唯一真正会成交的
    通道。如果止损只在 08:40 盘前判断一次，那么盘中跌破 -8% 的仓位要等到
    第二天早上才可能被处理 —— 所谓「止损」变成「隔夜再看」。而盘前那次用的
    还是昨天的收盘价，等于用旧数据判断新风险。

    实盘仍只生成信号 + 邮件（实盘不下单是既定设计），账本不可用时实盘部分
    必须抛异常（由 `run_price_sync` 记 failed），但模拟盘不受 MySQL 影响。
    """
    sim_scan = None
    try:
        sim_scan = _check_intraday_stops_sim()
    except Exception as e:
        logger.error(f"模拟盘盘中止损监控异常: {e}")
        sim_scan = {"error": str(e)[:200]}

    real_scan = _check_intraday_stops_real()
    merged = dict(real_scan)
    merged["sim"] = sim_scan
    return merged


def _check_intraday_stops_sim() -> dict:
    """模拟盘盘中止损：取不到现价要记账，触发即按 PaperEngine 实际卖出。"""
    from datetime import date
    from backend import storage
    from backend.engine.paper import PaperEngine
    from backend.engine.risk import RiskEngine
    from backend.ws import broadcast

    scan = {"holdings": 0, "priced": 0, "triggered": 0,
            "unpriced": [], "cost_missing": []}
    positions = storage.list_positions()
    scan["holdings"] = len(positions)
    if not positions:
        _report_stop_scan(scan, mode="sim")
        return scan

    engine = RiskEngine()
    signals = engine.generate_stop_signals()
    book = dict(engine.stop_scan or {})
    for k in ("holdings", "priced", "unpriced", "cost_missing"):
        if k in book:
            scan[k] = book[k]
    _report_stop_scan(scan, mode="sim")
    if not signals:
        return scan

    paper = PaperEngine()
    today = date.today().isoformat()
    alerted = _stop_alerted.setdefault(f"sim:{today}", set())
    for stale in [k for k in _stop_alerted if not k.endswith(today)]:
        _stop_alerted.pop(stale, None)

    fresh = [s for s in signals if s.stock_code not in alerted]
    if not fresh:
        return scan

    placed = []
    for sig in fresh:
        alerted.add(sig.stock_code)
        sig_dict = sig.model_dump()
        sig_dict["mode"] = "sim"
        sig_dict["batch"] = "盘中监控 " + datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sig_dict["decision_stage"] = "executable"
        sig_dict["decision_status"] = "盘中风控触发"
        _enrich_signal_decision(sig_dict, None, "sim", {})
        sig_id = storage.save_signal(sig_dict)
        qty = _get_available_qty(sig.stock_code)
        order = (paper.place_order(sig_id, sig.stock_code, sig.action, qty)
                 if qty > 0 else None)
        _record_execution(sig_dict, sig_id, order,
                          "可卖数量为 0（无持仓或 T+1 未解禁），未下单")
        broadcast({"type": "signal", "data": sig_dict})
        placed.append(sig_dict)

    scan["triggered"] = len(placed)
    logger.warning(f"[盘中监控·模拟盘] {len(placed)} 只持仓触发止损/止盈: "
                   f"{[d['stock_code'] for d in placed]}")
    try:
        from backend.engine.email_sender import send_stop_alert
        send_stop_alert(placed)
    except Exception as e:
        logger.warning(f"模拟盘止损邮件发送失败: {e}")
    return scan


def _check_intraday_stops_real() -> dict:
    """盘中止损/止盈监控：检查实盘持仓，触发即存信号 + 邮件提醒（每日每股一次）。

    账本不可用时**必须抛异常**（由 `run_price_sync` 记为 failed），
    不能像老实现那样 `return` —— 那会让「连不上数据库」看起来像
    「没有持仓需要监控」，进而让整个盘中任务报 succeeded。
    「没有持仓」（空列表）是合法业务状态，静默返回；
    「查不到」（连接失败）是故障，抛出。

    返回扫描账本：`{holdings, priced, triggered, unpriced, cost_missing}`。
    有持仓却取不到现价时，止损等于没在监控 —— 这条要进告警中心，不能只留日志。
    """
    from datetime import date
    from backend import storage
    from backend.engine.risk import RiskEngine
    from backend.mysql_db import get_holdings, is_available
    from backend.ws import broadcast

    if not is_available():
        raise RuntimeError("正式账本（MySQL）不可用，无法执行盘中止损监控")
    holdings = get_holdings(strict=True)
    if not holdings:
        _report_stop_scan({"holdings": 0, "priced": 0, "unpriced": [],
                           "cost_missing": []})
        return {"holdings": 0, "priced": 0, "triggered": 0,
                "unpriced": [], "cost_missing": []}

    engine = RiskEngine()
    signals = engine.generate_stop_signals_real(holdings)
    scan = dict(engine.stop_scan or {})
    scan["triggered"] = 0
    _report_stop_scan(scan)
    if not signals:
        return scan

    today = date.today().isoformat()
    _stop_alerted.setdefault(today, set())
    for stale in [d for d in _stop_alerted if d != today]:
        _stop_alerted.pop(stale, None)

    fresh = [s for s in signals if s.stock_code not in _stop_alerted[today]]
    if not fresh:
        return scan

    fresh_dicts = []
    for sig in fresh:
        _stop_alerted[today].add(sig.stock_code)
        d = sig.model_dump()
        d["mode"] = "real"
        d["batch"] = "盘中监控 " + datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        d["decision_stage"] = "executable"
        d["decision_status"] = "盘中风控触发"
        storage.save_signal(d)
        fresh_dicts.append(d)
        broadcast({"type": "signal", "data": d})
    scan["triggered"] = len(fresh_dicts)
    logger.warning(f"[盘中监控] {len(fresh_dicts)} 只持仓触发止损/止盈: "
                   f"{[d['stock_code'] for d in fresh_dicts]}")

    from backend.engine.email_sender import send_stop_alert
    send_stop_alert(fresh_dicts)
    return scan


def _report_stop_scan(scan: dict, mode: str = "real") -> None:
    """「有持仓却取不到现价」= 止损没在监控，必须上升沿告警（恢复即解析）。"""
    key = f"risk:stop_unpriced:{mode}"
    unpriced = scan.get("unpriced") or []
    try:
        from backend import alerts as alerts_mod
        if not unpriced:
            alerts_mod.resolve([key])
            return
        alerts_mod.emit([alerts_mod.Alert(
            key=key,
            severity=alerts_mod.SEV_WARNING,
            title=("盘中止损无法判断：部分持仓取不到现价" if mode == "real"
                   else "盘中模拟盘止损无法判断：部分持仓取不到现价"),
            detail=(f"{len(unpriced)}/{scan.get('holdings')} 只持仓取不到现价，"
                    f"这些标的的止损/止盈本次没有判断：{'、'.join(unpriced[:6])}。"
                    "行情源抖动时会出现，持续出现要查行情链路。"),
            context={"unpriced": unpriced[:20],
                     "holdings": scan.get("holdings"),
                     "priced": scan.get("priced")},
        )])
    except Exception:
        logger.exception("止损扫描状态告警失败")


# ── 手动触发 ──────────────────────────────────────────────────────────────────

def trigger_now(mode: str = "sim", fast: bool = False):
    t = threading.Thread(target=run_pre_market, args=(mode, True, fast), daemon=True)
    t.start()


def _get_available_qty(stock_code: str) -> int:
    from backend import storage
    for p in storage.list_positions():
        if p["stock_code"] == stock_code:
            return p["available"]
    return 0


def _record_execution(sig_dict: dict, sig_id: int, order: dict | None,
                      fallback_reason: str, status: str | None = None) -> None:
    """把撮合结果写回信号台账（风控通过 ≠ 成交）。

    `PaperEngine.place_order` 遇到涨停、资金不足、可卖为 0 时只返回 rejected，
    不抛异常。不记录它就等于「台账说买了/卖了，账户没动」——2026-10-23 之前
    台账与邮件都只写「风控通过」，读起来像已经成交。
    """
    if not order:
        order = {"status": "rejected", "reason": fallback_reason}
    status = status or order.get("status") or "unknown"
    sig_dict["exec_status"] = status
    sig_dict["exec_reason"] = order.get("reason")
    if sig_id:
        from backend import storage
        storage.update_signal_execution(sig_id, status, order.get("reason"))
    if status != "filled":
        logger.warning("[%s] %s %s 未成交：%s", sig_dict.get("mode"),
                       sig_dict.get("stock_code"), sig_dict.get("action"),
                       order.get("reason"))


def _build_candidate_map(candidates: list[dict]) -> dict[str, dict]:
    return {_norm_code(c.get("code")): c for c in candidates if c.get("code")}


def _norm_code(code) -> str:
    """归一化股票代码：去掉市场前缀和后缀，补足 6 位。

    600000 / sh600000 / SH.600000 / 600000.SH 都是同一只标的。
    冲突比对和持仓匹配都依赖它 —— 前缀没剥干净会导致同一只股票
    被当成两个标的，风控门就会漏拦。
    """
    text = str(code or "").strip().upper()
    for suffix in (".SH", ".SZ", ".BJ", ".SS", ".HK"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    if "." in text:
        text = text.split(".")[0]
    for prefix in ("SH", "SZ", "BJ", "SS"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
    return text.strip().zfill(6)


_name_cache: dict[str, str] = {}   # code -> name，避免重复查行情


def _resolve_stock_name(code: str, candidate: dict | None, ctx: dict | None) -> str:
    """按优先级解析股票名称：候选 → 持仓 → 监控列表 → 行情源（缓存）。"""
    if candidate and candidate.get("name"):
        return candidate["name"]
    if ctx and ctx.get("stock_name"):
        return ctx["stock_name"]
    try:
        from backend.config import get_watchlist
        for w in get_watchlist():
            if _norm_code(w.get("code")) == code and w.get("name"):
                return w["name"]
    except Exception:
        pass
    if code in _name_cache:
        return _name_cache[code]
    try:
        from backend.feed import get_batch_quotes
        q = get_batch_quotes([code]) or {}
        name = (q.get(code) or {}).get("name") or ""
        if name:
            _name_cache[code] = name
        return name
    except Exception:
        return ""


def _build_error_signal(code: str, reason: str, mode: str, batch_id: str) -> dict:
    """构造「分析失败」的信号记录（字段齐全，能进台账与邮件）。

    原来异常分支只往 collected_signals 塞一个 `{stock_code, action, reasoning,
    passed_risk}` 的最小 dict：库里没有记录、复盘/校准看不到这只标的，邮件里
    也只能显示成一次 0% 置信度的持有。
    """
    from backend.models import Action as _Action, Signal

    # 类型要一起记：这条是「分析失败」而不是「没有类型」，台账里空着会让
    # 复盘把它们和早期没有该列的旧记录混成同一类。
    try:
        from backend.engine.screener import _code_to_type as _ctt
        _itype = _ctt(_norm_code(code))
    except Exception:
        _itype = None
    sig = Signal(stock_code=code, action=_Action.HOLD, confidence=0.0,
                 risk_score=1.0, reasoning=f"分析异常: {reason}",
                 instrument_type=_itype)
    sig.passed_risk = False
    sig.reject_reason = "分析失败，禁止作为交易建议"
    d = sig.model_dump()
    d.update(mode=mode, batch=batch_id, decision_stage="error",
             decision_status="分析失败", decision_reason=sig.reject_reason)
    return d


def _enrich_signal_decision(sig: dict, candidate: dict | None, mode: str,
                            portfolio_ctx: dict[str, dict] | None = None):
    """Attach screening context, portfolio context, and a final executable suggestion.

    Args:
        sig: Signal dict to enrich (mutated in place).
        candidate: Screening candidate dict (None if not from screener).
        mode: 'sim' or 'real'.
        portfolio_ctx: {code: {holding, cost_price, quantity, profit_pct, weight_pct, ...}}
                       Only used for real mode.
    """
    action = _action_value(sig.get("action"))
    passed = bool(sig.get("passed_risk"))
    code = _norm_code(sig.get("stock_code"))
    ctx = (portfolio_ctx or {}).get(code, {})

    # ── 附加上下文 ──────────────────────────────────────────────
    if candidate:
        sig.update({
            "candidate_name": candidate.get("name"),
            "candidate_type": candidate.get("instrument_type"),
            "candidate_score": candidate.get("score"),
            "candidate_price": candidate.get("price"),
            "candidate_reason": candidate.get("recommend_reason"),
            "candidate_detail": candidate.get("detail"),
            "candidate_amount": candidate.get("recommend_amount"),
            "candidate_quantity": candidate.get("recommend_quantity"),
            "candidate_weight_pct": candidate.get("recommend_weight_pct"),
            "available_cash": candidate.get("available_cash"),
        })

    # 实盘：附上持仓上下文
    if mode == "real" and ctx.get("holding"):
        sig.update({
            "holding_cost": ctx.get("cost_price"),
            "holding_quantity": ctx.get("quantity"),
            "holding_pnl_pct": ctx.get("profit_pct"),
            "holding_weight_pct": ctx.get("weight_pct"),
            "holding_name": ctx.get("stock_name"),
        })

    # 统一补全股票名称（候选/持仓无名时，查监控列表 → 行情源）
    if not sig.get("candidate_name"):
        sig["candidate_name"] = _resolve_stock_name(code, candidate, ctx)

    # ── 风控拦截 ────────────────────────────────────────────────
    if not passed:
        sig.update({
            "decision_stage": "blocked",
            "decision_status": "风控拦截",
            "decision_reason": sig.get("reject_reason") or "未通过风控规则，暂不执行。",
        })
        return

    # ═══════════════════════════════════════════════════════════════
    #  买入
    # ═══════════════════════════════════════════════════════════════
    if action == "买入":
        # 路径 A：来自选股池（candidate 有完整资金计划）
        qty = int((candidate or {}).get("recommend_quantity") or 0)
        amount = float((candidate or {}).get("recommend_amount") or 0)
        if candidate and qty > 0 and amount > 0:
            is_held = candidate.get("_is_held") or ctx.get("holding")
            label = "加仓" if is_held else "新开仓"
            holding_note = "（已持有，此为加仓量）" if is_held else ""
            plan_qty = qty
            # 模拟盘会按 `RiskEngine.calc_buy_quantity` 真正下单（把仓位上限一次
            # 用满），而选股计划是把可用资金分摊给多只候选 —— 两者不是一个数。
            # 台账记计划、实际成交是另一个数，事后没法评估策略，所以这里直接按
            # 下单口径重算，并把选股计划留在 candidate_quantity 里对比。
            if mode == "sim":
                try:
                    from backend.engine.risk import RiskEngine
                    px = float(sig.get("target_price")
                               or ctx.get("current_price")
                               or candidate.get("price") or 0)
                    exec_qty = RiskEngine().calc_buy_quantity(
                        code, px, candidate.get("instrument_type")) if px > 0 else 0
                    if exec_qty > 0:
                        qty, amount = exec_qty, round(px * exec_qty, 2)
                    else:
                        # 计算不出数量就不会下单，台账不能写「建议买入 N 股」
                        sig.update({
                            "final_amount": 0,
                            "final_quantity": 0,
                            "decision_stage": "blocked",
                            "decision_status": "模拟盘算不出可买数量",
                            "decision_reason": (
                                f"选股计划给出 {plan_qty} 股，但按模拟盘仓位上限"
                                f"计算的可买数量为 0（现价 {px or 0:.3f}）。"),
                        })
                        return
                except Exception as e:
                    logger.warning("[%s] %s 重算模拟盘下单量失败，沿用选股计划: %s",
                                   mode, code, e)
            size_note = ""
            if mode == "sim" and qty != plan_qty:
                size_note = (f"（选股计划 {plan_qty} 股，模拟盘按单只仓位上限"
                             f"实际下单 {qty} 股）")
            sig.update({
                "final_amount": amount,
                "final_quantity": qty,
                "decision_stage": "executable",
                "decision_status": f"AI确认，建议{label}",
                "decision_reason": (
                    f"该标的先通过选股池，再获得 AI 买入信号，"
                    f"按持仓感知后的资金计划给出可执行买入数量{holding_note}{size_note}。"
                ),
            })
            return

        # 路径 B：来自选股池但资金不足以成手（可能因为已持仓占用仓位上限）
        if candidate:
            is_held = candidate.get("_is_held") or ctx.get("holding")
            if is_held:
                status = "仓位已满，暂不建议加仓"
            elif not (candidate.get("recommend_quantity") or 0):
                # 选股那一步就没分到额度（名额/预算用满、或一手超单标上限），
                # 写成「资金不足或低于一手」会让人误以为账户没钱
                status = "选股未分配买入额度"
            else:
                status = "资金不足或低于一手"
            sig.update({
                "decision_stage": "blocked",
                "decision_status": status,
                "decision_reason": candidate.get("recommend_reason") or "候选标的通过分析，但当前可用资金无法形成有效买入手数。",
            })
            return

        # 路径 C：实盘模式 — 基于 MySQL 可用资金计算
        if mode == "real":
            try:
                from backend.mysql_db import get_account_summary, get_holdings
                summary = get_account_summary()
                holdings = get_holdings()
                from backend.engine.risk import RiskEngine
                risk = RiskEngine()
                price = sig.get("target_price") or ctx.get("current_price") or 0
                itype = candidate.get("instrument_type") if candidate else None
                real_qty = risk.calc_buy_quantity_real(code, price, holdings, summary, itype)
                real_amt = round(price * real_qty, 2) if price and real_qty else 0
                available_cash = float((summary or {}).get("available_cash") or 0)
                if real_qty > 0:
                    position_label = "加仓" if ctx.get("holding") else "新开仓"
                    sig.update({
                        "final_amount": real_amt,
                        "final_quantity": real_qty,
                        "available_cash": available_cash,
                        "decision_stage": "executable",
                        "decision_status": f"AI确认，建议{position_label}",
                        "decision_reason": (
                            f"AI 给出买入信号（置信度 {int(sig.get('confidence',0)*100)}%），"
                            f"当前可用资金 ¥{available_cash:,.2f}，"
                            f"按仓位上限 {RiskEngine().max_position_pct:.0%} 计算可买 {real_qty} 股。"
                        ),
                    })
                    return
                else:
                    sig.update({
                        "final_quantity": 0,
                        "decision_stage": "blocked",
                        "decision_status": "资金不足以成手",
                        "decision_reason": f"可用资金 ¥{available_cash:,.2f} 不足以买入一手。",
                    })
                    return
            except Exception:
                pass  # fall through 到通用逻辑

        # 路径 D：sim 模式无筛选候选 — 通用建议
        sig.update({
            "decision_stage": "confirmed",
            "decision_status": "AI确认，缺少选股资金建议",
            "decision_reason": "该标的产生买入信号，但不是本次选股候选，需在交易页手动确认买入金额。",
        })
        return

    # ═══════════════════════════════════════════════════════════════
    #  卖出
    # ═══════════════════════════════════════════════════════════════
    if action == "卖出":
        total_qty = (
            _get_real_available_qty(sig.get("stock_code")) if mode == "real"
            else _get_available_qty(sig.get("stock_code"))
        )
        price = sig.get("target_price") or candidate.get("price") if candidate else ctx.get("current_price")

        if total_qty <= 0:
            sig.update({
                "final_quantity": 0,
                "final_amount": None,
                "decision_stage": "blocked",
                "decision_status": "无可卖数量",
                "decision_reason": "AI 给出卖出信号，但没有查到可卖持仓数量。",
            })
            return

        # 如果选股也有买入建议，标注分歧（不抑制，供人工判断）
        candidate_buy = (
            candidate and candidate.get("can_buy")
            and (candidate.get("recommend_quantity") or 0) > 0
        )
        if candidate_buy:
            cand_score = candidate.get("score", 0)
            cand_qty = candidate.get("recommend_quantity", 0)
            sig["_screener_conflict"] = {
                "type": "ai_sell_vs_screener_buy",
                "screener_score": cand_score,
                "screener_buy_qty": cand_qty,
                "screener_reason": (candidate.get("recommend_reason") or "")[:300],
                "interpretation": (
                    f"选股引擎（技术面+量价）评分 {float(cand_score):.2f} 建议买入 {cand_qty} 股，"
                    f"但 AI 多智能体综合判断后给出卖出。"
                    f"可能原因：技术指标短期向好，但 AI 从基本面/情绪/风险维度看到了隐患。"
                    f"建议对比双方理由后人工决策。"
                ),
            }

        # 实盘：按信号强度分档卖出量（不全清）
        if mode == "real":
            conf = sig.get("confidence") or 0
            # 止损止盈信号：confidence=1.0 → 全清
            if conf >= 0.95:
                sell_qty = total_qty
                level = "全仓清空"
            elif conf >= 0.80:
                sell_qty = max(int(total_qty * 0.67 / 100) * 100, 100)  # 卖 2/3
                level = "减仓 2/3"
            elif conf >= 0.65:
                sell_qty = max(int(total_qty * 0.5 / 100) * 100, 100)   # 卖一半
                level = "减仓一半"
            else:
                sell_qty = max(int(total_qty * 0.33 / 100) * 100, 100)  # 卖 1/3
                level = "减仓 1/3"
            sell_qty = min(sell_qty, total_qty)
            if sell_qty < 100:
                sell_qty = total_qty  # 不够一手就全卖
                level = "全仓清空（持仓量小）"
            cost_info = ""
            if ctx.get("cost_price") and ctx.get("profit_pct") is not None:
                cost_info = (
                    f"当前成本 ¥{ctx['cost_price']:.2f}，"
                    f"浮{'盈' if ctx['profit_pct'] >= 0 else '亏'} "
                    f"{abs(ctx['profit_pct']):.1%}"
                )
            sig.update({
                "final_quantity": sell_qty,
                "final_amount": round(float(price or 0) * sell_qty, 2),
                "holding_cost": ctx.get("cost_price"),
                "holding_pnl_pct": ctx.get("profit_pct"),
                "decision_stage": "executable",
                "decision_status": f"AI确认，建议{level}",
                "decision_reason": (
                    f"AI 给出卖出信号（置信度 {int(conf*100)}%），"
                    f"{cost_info}，建议卖出 {sell_qty} 股（{level}）。"
                ),
            })
        else:
            sig.update({
                "final_quantity": total_qty,
                "final_amount": round(float(price or 0) * total_qty, 2) if price else None,
                "decision_stage": "executable" if total_qty > 0 else "blocked",
                "decision_status": "AI确认，可卖出" if total_qty > 0 else "无可卖数量",
                "decision_reason": "AI 给出卖出信号，风控已确认当前持仓可卖。" if total_qty > 0 else "AI 给出卖出信号，但没有查到可卖持仓数量。",
            })
        return

    # ═══════════════════════════════════════════════════════════════
    #  持有
    # ═══════════════════════════════════════════════════════════════
    hold_extra = {}
    if mode == "real" and ctx.get("holding"):
        cost_info = ""
        if ctx.get("cost_price") and ctx.get("profit_pct") is not None:
            cost_info = (
                f"成本 ¥{ctx['cost_price']:.2f}，"
                f"浮{'盈' if ctx['profit_pct'] >= 0 else '亏'} "
                f"{abs(ctx['profit_pct']):.1%}，"
                f"仓位 {ctx['weight_pct']:.1%}"
            )
        hold_extra = {
            "decision_reason": f"AI 当前建议持有。（{cost_info}）",
            "holding_cost": ctx.get("cost_price"),
            "holding_pnl_pct": ctx.get("profit_pct"),
            "holding_weight_pct": ctx.get("weight_pct"),
        }
    sig.update({
        "decision_stage": "watch",
        "decision_status": "继续观察",
        "decision_reason": "AI 当前建议持有，不产生买卖执行数量。",
    } | hold_extra)


def _action_value(action) -> str:
    return getattr(action, "value", str(action or ""))


def _conflict_confidence_threshold() -> float:
    """卖出冲突硬阻断的置信度阈值，可配置，默认 0.6。"""
    try:
        cfg = get_config().get("risk", {}) or {}
        return float(cfg.get("sell_conflict_confidence", 0.6))
    except (TypeError, ValueError, KeyError):
        return 0.6


def _signal_is_fresh(sig: dict, max_age_days: int | None = None) -> bool:
    """卖出信号是否仍在有效窗口内。无时间戳的历史信号视为新鲜（向后兼容）。"""
    if max_age_days is None:
        try:
            max_age_days = int(
                (get_config().get("risk", {}) or {}).get("sell_conflict_max_age_days", 3)
            )
        except (TypeError, ValueError, KeyError):
            max_age_days = 3

    raw = sig.get("signal_date") or sig.get("date") or sig.get("created_at") or sig.get("time")
    if raw is None:
        return True
    try:
        if isinstance(raw, datetime):
            ts = raw
        elif isinstance(raw, date):
            ts = datetime(raw.year, raw.month, raw.day)
        else:
            text = str(raw).strip().replace("/", "-")
            ts = datetime.fromisoformat(text[:19])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=SHANGHAI)
        age = (datetime.now(SHANGHAI) - ts).days
        return age <= max_age_days
    except Exception:
        # 解析不了就不阻断，避免误伤；宁可漏拦也不能凭坏数据冻结交易建议
        logger.debug("卖出信号时间戳无法解析，按新鲜处理: %r", raw)
        return True


def _suppress_sold_candidates(signals: list[dict], mode: str):
    """AI 给出有效卖出信号的标的，硬阻断选股结果中的买入建议（P0-2）。

    风控否决优先级最高：AI 只能解释或进一步否决，不能覆盖程序化决定。
    命中的标的强制 can_buy=false、recommend_quantity=0、recommend_amount=0，
    并把双方理由保留在 detail 里供人工查看。
    """
    threshold = _conflict_confidence_threshold()

    sell_sigs: dict[str, dict] = {}
    for sig in signals:
        action = _action_value(sig.get("action"))
        if action != "卖出" or not sig.get("passed_risk"):
            continue
        try:
            conf = float(sig.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        # 置信度未达阈值：只提示不阻断
        if conf < threshold:
            continue
        if not _signal_is_fresh(sig):
            logger.info("卖出信号已过期，不再阻断买入: %s", sig.get("stock_code"))
            continue
        code = _norm_code(sig.get("stock_code"))
        sell_sigs[code] = sig

    if not sell_sigs:
        return

    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        doc = db["screening_results"].find_one(
            {"mode": mode}, sort=[("screened_at", -1)]
        )
        if not doc or not doc.get("candidates"):
            return

        modified = 0
        for candidate in doc["candidates"]:
            code = _norm_code(candidate.get("code"))
            sig = sell_sigs.get(code)
            if not sig:
                continue

            old_qty = candidate.get("recommend_quantity", 0)
            old_reason = candidate.get("recommend_reason", "")
            old_amount = candidate.get("recommend_amount", 0)
            cand_score = candidate.get("score", 0)
            ai_conf = sig.get("confidence", 0)
            ai_reason = (sig.get("reasoning") or "")[:200]

            # 构建冲突分析
            conflict_note = (
                f"⛔ 冲突阻断：选股引擎评分 {float(cand_score):.2f}（技术面偏多），"
                f"但 AI 多智能体分析置信度 {int(ai_conf*100)}% 给出卖出（阈值 "
                f"{int(threshold*100)}%）。买入建议已由程序化风控强制归零。"
                f"AI 理由：{ai_reason}"
            )

            # 硬约束：数量与金额归零，禁止 AI 或前端恢复
            candidate["can_buy"] = False
            candidate["recommend_quantity"] = 0
            candidate["recommend_amount"] = 0
            candidate["decision_stage"] = "conflict_blocked"
            candidate["decision_status"] = "冲突观察"
            candidate["recommend_reason"] = (
                f"{conflict_note}\n原选股建议（已阻断）：{old_reason}"
                if old_reason else conflict_note
            )

            detail = candidate.get("detail") or {}
            if isinstance(detail, dict):
                detail["signal_conflict"] = {
                    "action": "卖出",
                    "confidence": ai_conf,
                    "threshold": threshold,
                    "policy": "hard_block_ai_sell_vs_screener_buy",
                    "screener_score": cand_score,
                    "ai_reasoning": ai_reason,
                    "original_quantity": old_qty,
                    "original_amount": old_amount,
                    "resolution": (
                        "程序化硬阻断：有效卖出信号存在时买入数量强制为 0。"
                        "双方理由保留供人工查看，AI 与前端均不得恢复非零数量。"
                    ),
                }
                # 冲突风险提示
                old_risk = detail.get("risk_note") or ""
                detail["risk_note"] = (
                    f"{old_risk}；AI 卖出 vs 选股买入冲突，已强制阻断买入"
                    if old_risk else "AI 卖出 vs 选股买入冲突，已强制阻断买入"
                )
                candidate["detail"] = detail
            modified += 1
            logger.warning(
                "冲突硬阻断：%s 买入建议 %s 股 / %s 元 → 0（卖出置信度 %d%%）",
                code, old_qty, old_amount, int(float(ai_conf) * 100),
            )

        if modified:
            db["screening_results"].update_one(
                {"_id": doc["_id"]},
                {"$set": {"candidates": doc["candidates"]}},
            )
            logger.info(
                "冲突硬阻断完成：%d 只标的买入建议归零 %s",
                modified,
                {c: int(float(sell_sigs[c].get("confidence", 0)) * 100) for c in sell_sigs},
            )
    except Exception as e:
        logger.exception("冲突阻断失败，终止本次分析结果发布: %s", e)
        raise RuntimeError("卖出/买入冲突安全门执行失败") from e


def _get_real_available_qty(stock_code: str) -> int:
    try:
        from backend.mysql_db import get_holdings
        code = _norm_code(stock_code)
        for h in get_holdings():
            if _norm_code(h.get("stock_code")) == code:
                return int(h.get("count") or 0)
    except Exception as e:
        logger.warning("读取实盘可卖数量失败: %s", e)
    return 0
