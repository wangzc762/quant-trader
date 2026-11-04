"""选股单轮耗时体检：命名阶段 + 四个关键函数的墙钟探针 + JSON 报告。

为什么需要它
------------
每轮排查「选股为什么慢」都在手写一段 cProfile 临时脚本，结论还不可复用：
cProfile 按 Python 帧统计，**只测主线程**，而 `_apply_qbot_strategy_scores`
把因子计算派给 ThreadPoolExecutor，主线程只是在 `future.result()` 上等。
生产实测总耗时 118.3s，该函数 52.9s 里 52.7s 是线程等待 —— cProfile 会把
这段记成「等待」，看不出 worker 里到底烧了多少 CPU，也看不出四个关键函数
各自占了多少墙钟。

本工具提供三层能力：
1. `Stage` / `format_stages` / `build_report` / `summarize_result`：纯函数与
   计时原语，可在任何脚本里复用，自己决定把哪些阶段记进 `dict[str, float]`。
2. `install_stage_probes()`：临时把 `backend.engine.screener` 的
   `_fetch_spot_data` / `_prewarm_qbot_review` / `_apply_qbot_strategy_scores`
   / `_apply_llm_news_assessment` 包成计时包装。只计时，不改参数、不改返回值；
   `restore()` 幂等、异常安全。
3. CLI：跑一轮 `run_screening(..., save=False, return_result=True)`，按耗时
   降序打印阶段，并可写 JSON。

跑法
----
    python -m backend.scripts.screening_profile --scenario sim --json profile.json
    python -m backend.scripts.screening_profile --scenario real --quiet --json profile.json

退出码：0 正常；2 选股抛异常或写 JSON 失败（stderr 只一行，不打印栈）。

为什么不覆盖线程内 CPU（os 级限制）
------------------------------------
`time.perf_counter()` 只能量到调用线程自己看到的墙钟。`_apply_qbot_strategy_scores`
内部的 `ThreadPoolExecutor` worker 是独立的 OS 线程，主线程包在函数外面的
计时器对它们不可见；即使 worker 里 100% 烧 CPU，探针也只看到「主线程等
future」的时间。这是观测粒度问题，不是实现能绕过的：Python 没有跨线程的
「此函数在别的线程里花了多少 CPU」的自动归因。

本工具因此只回答「哪一段墙钟最贵」，并明确：探针耗时可包含线程等待。
另外 `_prewarm_qbot_review` 是被 `_apply_qbot_strategy_scores` 调用的，两者的
计时天然重叠；所以 stages 的 share 是「占全部阶段合计」的比例，不是一轮耗时
的互不重叠切分，不能相加当预算看。
要拆线程内 CPU，后续可以：
- 在起线程**之前**调用 `threading.setprofile(profiler)`（只影响之后创建的
  线程），或 3.12+ 的 `threading.setprofile_all_threads(profiler)`；
- 直接在 worker 函数（如 `_apply_qbot_strategy_scores._evaluate_one`）里用
  `perf_counter` 打点，按只数/总秒数回传；
- 把同一批标的的「等待」与「CPU」分两个 dict 记，报告里并列展示。
本脚本不偷偷替换线程工厂，也不改任何现有文件的行为。
"""
from __future__ import annotations

import argparse
import functools
import importlib
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

logger = logging.getLogger(__name__)

SCREENER_MODULE = "backend.engine.screener"

# 生产排查里最常怀疑的四段：行情拉取、复核池预热、Qbot 技术评分、LLM 新闻研判。
PROBE_TARGETS = (
    "_fetch_spot_data",
    "_prewarm_qbot_review",
    "_apply_qbot_strategy_scores",
    "_apply_llm_news_assessment",
)

SCENARIOS = ("sim", "real")
DEFAULT_SCENARIO = "sim"

_MISSING = object()


# ── 纯函数：阶段归一 / 排序 / 格式化 ────────────────────────────────────────

def _coerce_seconds(value: Any) -> float | None:
    """把阶段耗时归一成有限、非负的 float；不可用返回 None。

    负耗时、NaN、inf、bool、非数字字符串都不是「一个阶段花了多久」，直接丢弃。
    允许数字字符串是为了让 JSON/日志里读出来的 `"1.25"` 也能进报告。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _normalise_stages(stages: Mapping[str, float] | None) -> dict[str, float]:
    """过滤坏值并按名字合并；同名阶段累加（重复 `with Stage(...)` 不丢时间）。

    返回新 dict，不改调用方传入的对象。
    """
    clean: dict[str, float] = {}
    if not isinstance(stages, Mapping):
        return clean
    try:
        items = list(stages.items())
    except Exception:            # 自定义 Mapping 的 items() 坏了也不能让报告炸
        return clean
    for raw_name, raw_seconds in items:
        seconds = _coerce_seconds(raw_seconds)
        if seconds is None:
            continue
        name = str(raw_name)
        clean[name] = clean.get(name, 0.0) + seconds
    return clean


def _ranked(stages: Mapping[str, float] | None) -> tuple[dict[str, float], list[tuple[str, float]]]:
    """返回 (归一后的 dict, 按耗时降序、同耗时按名字升序的列表)。

    同耗时按名字排序是为了输出稳定：否则 dict 插入顺序会让两次报告的顺序不同，
    对比两份 profile 时看不出差异到底来自耗时还是来自顺序。
    """
    clean = _normalise_stages(stages)
    return clean, sorted(clean.items(), key=lambda item: (-item[1], item[0]))


def format_stages(stages: Mapping[str, float] | None) -> list[str]:
    """按耗时降序输出 `name=1.2s (34.5%)`，最后一行 `TOTAL=…`。

    `share` 的分母是**所有阶段的合计**，不是 wall clock；CLI 的总耗时另行打印。
    空输入也返回 `["TOTAL=0.0s"]`，调用方不必先判空。
    """
    clean, ranked = _ranked(stages)
    total = sum(clean.values())
    lines: list[str] = []
    for name, seconds in ranked:
        share = seconds / total * 100.0 if total > 0 else 0.0
        # 阶段名可能来自调用方，压成一行，避免报告被换行拆散。
        label = " ".join(str(name).split()) or "(unnamed)"
        lines.append(f"{label}={seconds:.1f}s ({share:.1f}%)")
    lines.append(f"TOTAL={total:.1f}s")
    return lines


class Stage:
    """一个命名阶段的计时上下文管理器。

    用法::

        stages: dict[str, float] = {}
        with Stage("fetch_spot", stages):
            ...
        with Stage("score", stages):
            ...

    行为：
    - 进入时记 `started_at`，退出时记 `ended_at` 与 `seconds`（perf_counter）；
    - 同名阶段在同一个 sink 里**累加**，不会互相覆盖；
    - 异常照常向外抛（`__exit__` 返回 False），同时把异常实例留在
      `self.exception`，把已耗时写进 sink —— 失败的那次调用也要能看到花了多久；
    - 不传 `stages` 时使用实例自己的 dict（`self.stages`），适合单点调试。

    `started_at` / `ended_at` 是 `time.perf_counter()` 的读数，只用于相减，
    不是墙钟时间戳。
    """

    def __init__(self, name: str, stages: MutableMapping[str, float] | None = None):
        self.name = str(name)
        self.stages: MutableMapping[str, float] = {} if stages is None else stages
        self.started_at: float | None = None
        self.ended_at: float | None = None
        self.seconds: float = 0.0
        self.exception: BaseException | None = None
        self._entered = False

    def __enter__(self) -> "Stage":
        # 同一个实例重入会把 started_at 覆盖掉，计时结果变成「最后一段」；
        # 这种用法一定是调用方写错了，直接报出来比悄悄给个错数字好。
        if self._entered:
            raise RuntimeError(f"Stage {self.name!r} 不可重入")
        self._entered = True
        self.started_at = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.ended_at = time.perf_counter()
        if self.started_at is not None:
            self.seconds = max(0.0, self.ended_at - self.started_at)
        else:                    # pragma: no cover - 只有手工调用 __exit__ 才会走到
            self.seconds = 0.0
        self.stages[self.name] = self.stages.get(self.name, 0.0) + self.seconds
        if exc is not None:
            self.exception = exc
        self._entered = False
        # 不吞异常：Stage 是观测工具，不是错误处理边界。
        return False


# ── 纯函数：从 run_screening 返回值里尽力取摘要 ─────────────────────────────

def _lookup(obj: Any, key: str) -> Any:
    """从 dict 或对象上取字段；取不到或属性抛异常都返回 `_MISSING`。

    `run_screening(return_result=True)` 正常返回 dict，但测试桩、旧版本、别的
    调用方可能给 dataclass/SimpleNamespace，甚至给一个属性会抛异常的对象。
    摘要必须「尽力取」，不能因为一个字段把整份体检报告打挂。
    """
    if obj is None or obj is _MISSING:
        return _MISSING
    if isinstance(obj, Mapping):
        try:
            return obj.get(key, _MISSING)
        except Exception:
            return _MISSING
    try:
        return getattr(obj, key, _MISSING)
    except Exception:
        return _MISSING


def _as_count(value: Any) -> int | None:
    """候选数/可买数：接受整数或任何有长度的容器（list/Series/DataFrame）。"""
    if value is _MISSING or value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if math.isfinite(number) and number >= 0:
            return int(number)
        return None
    if isinstance(value, (str, bytes, bytearray)):
        return None                  # "15" 不是「15 只」，别猜
    try:
        return len(value)
    except Exception:
        return None


def _as_score(value: Any) -> float | None:
    """最高分：只接受有限 float；NaN/None 视为「没有分数」而不是 0。"""
    if value is _MISSING or value is None or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def _candidate_rows(value: Any) -> list[Any]:
    """把 candidates 字段摊成可逐行读取的列表；不是容器就返回空列表。"""
    if value is _MISSING or value is None or isinstance(value, (str, bytes, bytearray)):
        return []
    if isinstance(value, Mapping):
        return list(value.values())
    try:
        return list(value)
    except Exception:
        return []


def _top_score_from_rows(rows: list[Any]) -> float | None:
    """从候选行里取最高分；`score` 优先，缺失时退到 Qbot 技术分。

    落库的 candidates 没有 `top_score` 字段，但每行有 `score`（最终可比分）和
    `qbot_strategy_score`。逐行只取第一个可用键，避免同一行两个分数被拿来比较；
    行与行之间则是「每行自己的最高可用分」再取 max。
    """
    best: float | None = None
    for row in rows:
        for key in ("top_score", "score", "qbot_strategy_score"):
            score = _as_score(_lookup(row, key))
            if score is not None:
                if best is None or score > best:
                    best = score
                break
    return best


def summarize_result(result: Any) -> dict[str, Any]:
    """从 `run_screening(..., return_result=True)` 的返回值里取三项摘要。

    支持两种形态、两条路径：
    - dict 或对象（属性访问）：`result.candidates` / `result.buyable` /
      `result.top_score`；
    - 嵌套 `result.summary.*`（dict 或对象）。

    取数优先级（「尽力」而非严格 schema）：
    - candidates：顶层 `candidates`（list → len，int → 原值）→
      `summary.candidates` → `summary.total_count` → `summary.total` → 顶层 `total`；
    - buyable：顶层 `buyable` → `summary.buyable` → `summary.buyable_count` →
      `summary.buy_count`；
    - top_score：顶层 `top_score` → `summary.top_score` → 从 candidates 行的
      `score` / `qbot_strategy_score` 算最大值。

    缺字段一律 None，永不抛异常。`candidates`/`buyable`/`top_score` 都是 None
    不是 0：0 是「确实一只都没有」，None 是「返回值里根本没有这个信息」。
    """
    if isinstance(result, (list, tuple, set, frozenset)):
        # 兼容 `return_result=False` 的旧返回值：只有代码列表，候选数就是长度。
        return {"candidates": len(result), "buyable": None, "top_score": None}

    summary = _lookup(result, "summary")
    summary_obj = None if summary is _MISSING else summary

    candidates: int | None = None
    for container, key in (
        (result, "candidates"),
        (summary_obj, "candidates"),
        (summary_obj, "total_count"),
        (summary_obj, "total"),
        (result, "total"),
    ):
        count = _as_count(_lookup(container, key))
        if count is not None:
            candidates = count
            break

    buyable: int | None = None
    for container, key in (
        (result, "buyable"),
        (summary_obj, "buyable"),
        (summary_obj, "buyable_count"),
        (summary_obj, "buy_count"),
    ):
        count = _as_count(_lookup(container, key))
        if count is not None:
            buyable = count
            break

    top_score: float | None = None
    for container, key in ((result, "top_score"), (summary_obj, "top_score")):
        score = _as_score(_lookup(container, key))
        if score is not None:
            top_score = score
            break
    if top_score is None:
        top_score = _top_score_from_rows(_candidate_rows(_lookup(result, "candidates")))

    return {"candidates": candidates, "buyable": buyable, "top_score": top_score}


def build_report(stages: Mapping[str, float] | None, *, result: Any = None,
                 elapsed: float | None = None) -> dict[str, Any]:
    """组装可直接 `json.dump` 的体检报告。

    返回键固定为：
    - `elapsed_s`：整轮墙钟；`elapsed` 缺失/非法时退化为 stages 合计；
    - `stages`：`[{"name", "seconds", "share"}]`，按耗时降序；`share` 是占
      **stages 合计**的比例（0~1），不是占 `elapsed_s`；
    - `candidates` / `buyable` / `top_score`：来自 `summarize_result(result)`，
      缺失即 None。

    空 stages、result=None 都返回完整结构，不抛异常。
    """
    clean, ranked = _ranked(stages)
    total = sum(clean.values())
    elapsed_value = _coerce_seconds(elapsed) if elapsed is not None else None
    if elapsed_value is None:
        elapsed_value = total

    stage_rows: list[dict[str, Any]] = []
    for name, seconds in ranked:
        share = seconds / total if total > 0 else 0.0
        stage_rows.append({
            "name": name,
            "seconds": round(seconds, 6),
            "share": round(share, 6),
        })

    summary = summarize_result(result)
    return {
        "elapsed_s": round(elapsed_value, 6),
        "stages": stage_rows,
        "candidates": summary["candidates"],
        "buyable": summary["buyable"],
        "top_score": summary["top_score"],
    }


# ── 可选 monkeypatch 打点：只计时，不改参数与返回值 ─────────────────────────

def _timed_probe(name: str, func: Callable[..., Any],
                 sink: MutableMapping[str, float], lock: threading.Lock):
    """生成一个只加计时的包装；异常照常穿透，finally 里也会记账。"""

    @functools.wraps(func)
    def timed(*args, **kwargs):
        started = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            seconds = time.perf_counter() - started
            # 目前四个目标都在主线程调用，但计时器以后可能被复用到 worker 里；
            # dict 的 += 不是原子读改写，加锁比事后怀疑丢了几毫秒便宜。
            with lock:
                sink[name] = sink.get(name, 0.0) + seconds

    return timed


def install_stage_probes(screener_module: Any = None, *,
                         stages: MutableMapping[str, float] | None = None):
    """临时包装 screener 的四个关键函数并计时；返回 `restore()`。

    参数：
    - `screener_module`：默认延迟 import `backend.engine.screener`；单测可传
      假模块，避免碰真实 screener；
    - `stages`：计时写入的 dict；缺省新建一个，并挂在返回值的 `.stages` 上。

    约束：
    - **只计时**：`*args/**kwargs` 原样转发，返回值原样返回，`functools.wraps`
      保留 `__name__`/`__doc__`/`__wrapped__`；
    - 目标函数不存在或不可调用时跳过（例如旧版本没有某个私有函数），不报错；
    - 被包装函数抛异常时先记账再原样抛出，不会被包装层吞掉；
    - `restore()` 幂等：重复调用直接返回；只恢复「当前仍是自己的包装」的属性，
      若期间别人又改过该属性，不覆盖对方的改动（异常安全）。

    返回值是函数对象，额外带两个属性：
    - `restore.stages`：本次计时写入的 dict；
    - `restore.wrapped`：实际被包装的函数名 tuple。
    """
    module = screener_module
    if module is None:
        module = importlib.import_module(SCREENER_MODULE)

    sink: MutableMapping[str, float] = {} if stages is None else stages
    if not isinstance(sink, MutableMapping):
        raise TypeError("stages 必须是可变映射（通常是 dict）")

    lock = threading.Lock()
    patched: list[tuple[str, Any, Any]] = []
    for name in PROBE_TARGETS:
        original = getattr(module, name, None)
        if not callable(original):
            continue
        wrapper = _timed_probe(name, original, sink, lock)
        setattr(module, name, wrapper)
        patched.append((name, original, wrapper))

    restored = False

    def restore() -> None:
        nonlocal restored
        if restored:
            return
        # 先置位：即使下面某个 setattr 意外失败，第二次调用也不会重复恢复/半恢复。
        restored = True
        for name, original, wrapper in patched:
            try:
                if getattr(module, name, None) is wrapper:
                    setattr(module, name, original)
            except Exception:    # 属性被设成只读等极端情况：恢复失败不该盖住主异常
                logger.debug("恢复探针 %s 失败（忽略）", name, exc_info=True)

    restore.stages = sink           # type: ignore[attr-defined]
    restore.wrapped = tuple(name for name, _original, _wrapper in patched)  # type: ignore[attr-defined]
    return restore


# ── CLI ─────────────────────────────────────────────────────────────────────

def run_screening(*args, **kwargs):
    """`backend.engine.screener.run_screening` 的延迟导入代理。

    顶层不 import screener（导入轻，但保持本模块可独立 import），CLI 调用这个
    名字，单测直接 patch `screening_profile.run_screening` 即可，不会碰真选股。
    """
    from backend.engine.screener import run_screening as implementation
    return implementation(*args, **kwargs)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.screening_profile",
        description="选股单轮耗时体检：四个关键函数的墙钟打点 + JSON 报告。",
        epilog=("示例：python -m backend.scripts.screening_profile "
                "--scenario sim --json profile.json"),
    )
    parser.add_argument("--scenario", choices=SCENARIOS, default=DEFAULT_SCENARIO,
                        help=f"选股模式（默认 {DEFAULT_SCENARIO}）")
    parser.add_argument("--json", default="", metavar="PATH",
                        help="把 build_report() 的 JSON 写到该路径")
    parser.add_argument("--quiet", action="store_true",
                        help="不往 stdout 打报告（--json 仍会写）")
    return parser


def _one_line(exc: BaseException) -> str:
    """异常 → 单行文本：stderr 只留一行，且不丢异常类型。"""
    detail = str(exc).strip()
    text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return " ".join(text.split()) or "未知错误"


def _stderr_error(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)


def _write_json(path: str, report: Mapping[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _fmt_summary_value(value: Any) -> str:
    if value is None:
        return "—"                   # 缺数据，和 0 区分开
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _summary_line(report: Mapping[str, Any]) -> str:
    return (f"总耗时={report['elapsed_s']:.1f}s "
            f"候选={_fmt_summary_value(report['candidates'])} "
            f"可买={_fmt_summary_value(report['buyable'])} "
            f"最高分={_fmt_summary_value(report['top_score'])}")


def _profile(args: argparse.Namespace) -> int:
    """跑一轮并输出；所有异常交给 `main()` 统一转成退出码 2。"""
    restore = None
    started = time.perf_counter()
    try:
        restore = install_stage_probes()
        stages = restore.stages
        result = run_screening(args.scenario, save=False, return_result=True)
        elapsed = time.perf_counter() - started
    finally:
        # 无论成功、异常还是 KeyboardInterrupt，都必须把真实的 screener 函数放回去。
        if restore is not None:
            restore()

    report = build_report(stages, result=result, elapsed=elapsed)

    if args.json:
        try:
            _write_json(args.json, report)
        except (OSError, TypeError, ValueError) as exc:
            _stderr_error(f"写不了 --json {args.json}：{exc}")
            return 2

    if not args.quiet:
        for line in format_stages(stages):
            print(line)
        print(_summary_line(report))
        if args.json:
            print(f"报告已写入 {args.json}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回 0/2，不向外抛栈（argparse 的参数错误仍走 SystemExit 2）。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        return _profile(args)
    except Exception as exc:         # noqa: BLE001 - CLI 边界：统一 2 + 单行 stderr
        _stderr_error(_one_line(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
