# -*- coding: utf-8 -*-
"""快速/深度配对测量 CLI：同一候选上同时跑两条分析路径，比较动作。

背景
----
生产上的深度分析被闸门挡了两个多月，信号表中 analysis_kind="deep" 的记录
一直是 0。为了判断深度路径是否值得恢复，需要在一个候选上同时跑快速与深度，
看两边给出的动作是否一致。单次深度约 11 分钟、1.4 元，所以默认只跑 3 只。

定位
----
这是测量工具，不是交易路径：
* 只把配对结果追加到 --out 指向的 JSONL，一行一条；
* 不 import 任何持久化层，也不调用任何写库函数；
* 预算闸优先，预算不足时一个模型都不调。

惰性 import
-----------
analyst / deep_budget / pair_compare 都在函数体内用 importlib 加载，模块
顶层只有标准库。这样 CLI 启动快，测试也能干净地替换依赖。

用法
----
    python -m backend.scripts.deep_paired --codes 688772,688518 --dry-run
    python -m backend.scripts.deep_paired --codes 688772 --day 2026-11-20
    python -m backend.scripts.deep_paired --codes 688772 --json
    python -m backend.scripts.deep_paired --codes 688772,688518 --plan
    python -m backend.scripts.deep_paired --codes 688772,688518 --loop 3
    python -m backend.scripts.deep_paired --status
    python -m backend.scripts.deep_paired --status --json

批量（``--loop``）与计划（``--plan``）
-------------------------------------
深度一次约 11 分钟，所以攒样本得靠批量跑：``--loop N`` 顺序跑 N 只，**每只之前
都重新读一遍预算**（一次跑完再算已经太晚），余量不足就停下并报「已跑几只、还差
几只」，退出码 3。已经写在 ``--out`` 里的代码按 ``code`` 字段跳过，因此同一批
命令重跑是幂等的，不会产生重复配对。每只跑完立刻 append + flush，中途崩了也不
丢已经花掉的钱。``--plan`` 只回答「今天余量还能跑几次」，零模型调用、零写盘。

状态查询（``--status``，零成本）
--------------------------------
只读 ``--out`` 的 JSONL，回答「攒了几对」：先打一行台账绝对路径与条数，正文直接
复用 ``pair_compare.format_table()`` 的输出行（不另写一套统计格式）。它**不**
import ``deep_budget`` / ``analyst``、不调用 ``_budget_gate()``、不写盘，也不要求
``--codes`` —— 读台账不需要任何模型或预算。台账不存在时只打印
``台账：未找到（还没有配对样本）`` 并 rc=0；台账里全是坏行（非 JSON、非对象）
则按 0 条统计，同样 rc=0。``--status --json`` 在 ``records`` / ``summary`` 之后
追加 ``status`` 键（绝对路径、行数、``summarize`` 的原样结果）。

这个开关用 ``argparse.SUPPRESS`` 注册（``--help`` / usage 里看不到它）：
``--status`` 是新增能力，但其他模式的 ``--help``、usage、错误输出必须与改动前
逐字节相同，而任何可见的 option 都会改动 usage 行。仓库里
``backend/scripts/backtest_matrix.py`` 对内部开关用的是同一套办法。

退出码
------
0 正常；1 内部分依赖缺失、运行中断或（``--loop`` 下）有单只失败；
2 参数错误；3 预算不足（``--loop`` 下可能已跑了几只才停）。
``--status`` 是只读查询：台账缺失或全是坏行都仍是 0，只有 ``pair_compare``
缺失这类内部依赖问题才是 1。
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_OUT = "data/deep_paired.jsonl"
DEFAULT_MAX_CODES = 3
LINE_WIDTH = 100

ANALYST_MODULE = "backend.engine.analyst"
ANALYST_FILE = "backend/engine/analyst.py"
BUDGET_MODULE = "backend.engine.deep_budget"
BUDGET_FILE = "backend/engine/deep_budget.py"
PAIR_COMPARE_MODULE = "backend.engine.pair_compare"
PAIR_COMPARE_FILE = "backend/engine/pair_compare.py"

EXIT_OK = 0
EXIT_MISSING = 1
EXIT_ARGS = 2
EXIT_BUDGET = 3

BUDGET_DENY_FMT = "预算不允许深度分析：{}"
BUDGET_HEADROOM_FMT = "预算按单次预留算已不够再跑一次（今日余量 {} 次，单次预留 {} token）：今天不再发起深度分析"
PLAN_TODAY_FMT = "今天还能跑 {} 次（今日余量 {} 次，单次预留 {} token）"
SKIP_DONE_FMT = "跳过已配对：{}"
LOOP_CAP_FMT = "按 --loop {} 只执行，另有 {} 只本轮不跑"
LOOP_STOP_FMT = "预算不足提前停止：已跑 {} 只，还差 {} 只"
LOOP_DRY_FMT = "批量模式（loop）：最多跑 {} 只，已配对跳过 {} 只"
STATUS_LEDGER_FMT = "台账：{}（{} 条）"
STATUS_MISSING_TEXT = "台账：未找到（还没有配对样本）"


class MissingDependency(Exception):
    """内部分依赖缺失，main 统一转成 rc=1 并打印人话路径。"""

    def __init__(self, display_path: str):
        self.display_path = display_path
        super().__init__("缺少 {}".format(display_path))


def _positive_int(text: str) -> int:
    """argparse 类型：--max-codes 必须是 >=1 的整数。"""
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("必须是整数") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("必须 >= 1")
    return value


def build_parser(require_codes: bool = True) -> argparse.ArgumentParser:
    """构造 CLI 解析器。

    ``require_codes=False`` 只给 ``--status`` 用：读台账不需要候选列表。默认值保证
    其他模式的解析器（以及它的 usage 文本）与改动前完全一致。
    """
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.deep_paired",
        description="同一候选上同时跑快速与深度分析，只写自己的 JSONL。",
    )
    parser.add_argument(
        "--codes",
        required=require_codes,
        help="逗号分隔的股票代码，去重保序，例如 688772,688518",
    )
    parser.add_argument(
        "--day",
        default=None,
        help="分析日期 YYYY-MM-DD，缺省用北京时间当天",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT,
        help="配对结果 JSONL 路径（追加写），默认 {}".format(DEFAULT_OUT),
    )
    parser.add_argument(
        "--max-codes",
        type=_positive_int,
        default=DEFAULT_MAX_CODES,
        help="最多跑几只，默认 {}".format(DEFAULT_MAX_CODES),
    )
    # default=None 是「没有显式给 --loop」的哨兵：只有显式给了才走新批量路径，
    # 不带时默认行为与旧版逐字节一致（连 --loop 1 也不等于旧路径：批量会跳过
    # 已配对的代码，旧路径不会）。
    parser.add_argument(
        "--loop",
        type=_positive_int,
        default=None,
        help="顺序跑 N 只（默认 1，即不带时只跑一只）：每只之前重算预算，已配对跳过",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="只打印「今天余量还能跑几次」，不调模型、不写文件",
    )
    # 查询开关：新增能力，但必须让其他模式的 --help/usage/错误输出一个字节都不变，
    # 所以用 SUPPRESS 从 usage 与 help 里隐藏（backtest_matrix 的内部开关同款）。
    parser.add_argument(
        "--status",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印计划，不调模型、不写文件",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="把结果以单个 JSON 对象打到 stdout（这是唯一 stdout 输出）",
    )
    return parser


def parse_codes(raw: str) -> list[str]:
    """逗号分隔、去空白、去重保序；整串为空报 ValueError。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("--codes 不能为空")
    codes: list[str] = []
    seen: set[str] = set()
    for chunk in text.split(","):
        code = chunk.strip()
        if not code or code in seen:
            continue
        seen.add(code)
        codes.append(code)
    if not codes:
        raise ValueError("--codes 没有有效代码")
    return codes


def _today_beijing() -> str:
    return datetime.now(SHANGHAI).date().isoformat()


def resolve_day(value: str | None) -> str:
    """校验并规范化 --day；缺省返回北京时间当天。"""
    if value is None:
        return _today_beijing()
    text = str(value).strip()
    if not text:
        raise ValueError("--day 不能为空")
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("--day 不是 YYYY-MM-DD：{}".format(text)) from exc
    if parsed.isoformat() != text:
        raise ValueError("--day 不是 YYYY-MM-DD：{}".format(text))
    return text


def _load_module(module_name: str, display_path: str):
    """惰性加载内部模块；ImportError 转成带人话路径的 MissingDependency。"""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise MissingDependency(display_path) from exc


def _short_error(exc: BaseException, limit: int = 300) -> str:
    text = "{}: {}".format(type(exc).__name__, exc).strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _clip_line(text: object, width: int = LINE_WIDTH) -> str:
    """把任意值压成一行并裁到 width，保证文本输出不超宽。"""
    line = str(text).replace("\r", " ").replace("\n", " ")
    if width <= 0 or len(line) <= width:
        return line
    if width == 1:
        return "…"
    return line[: width - 1] + "…"


def _print_line(text: object, stream=None) -> None:
    print(_clip_line(text), file=stream or sys.stdout)


def _err(text: object) -> None:
    _print_line(text, stream=sys.stderr)


def _limit_text(value: object) -> str:
    if value is None:
        return "未配置"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int) and value <= 0:
        return "0（不限）"
    return str(value)


def _budget_snapshot(budget):
    """读预算并做一次判定；返回 (limits, spend, decision) 三个 dict。"""
    limits = budget.read_limits()
    spend = budget.spend_today()
    decision = budget.allow(spend, limits)
    if not isinstance(limits, Mapping):
        limits = {}
    if not isinstance(spend, Mapping):
        spend = {}
    if not isinstance(decision, Mapping):
        decision = {"allow": False, "reason": "invalid_budget_decision"}
    # 保留原对象，方便调用方（以及测试）核对 deep_budget 的入参。
    return limits, spend, decision


def _plan_values(budget, spend, limits):
    """dry-run 用的预留与今日余量；拿不到就显示 n/a，不影响计划输出。"""
    try:
        reserve = budget.reserve_from_history()
    except Exception:
        reserve = None
    runs_left = None
    if reserve is not None:
        try:
            runs_left = budget.runs_left(spend, limits, reserve)
        except Exception:
            runs_left = None
    return reserve, runs_left


def _budget_gate(budget, snapshot=None):
    """跑**一只之前**过一遍预算闸；返回 ``(limits, spend, decision, reserve,
    runs_left, reason)``，``reason is None`` 表示可以跑。

    ``--loop`` 每一轮都必须重新调用本函数：一次跑完再算已经太晚，第 4 只就会
    撞日限额。判定顺序与 ``main`` 原来的内联写法逐字一致（先 ``allow``、再按
    单次预留算余量），两条停跑文案沿用既有常量，所以默认路径的输出不变。

    ``snapshot`` 可以传 ``main`` 开头已经读过的 ``(limits, spend, decision)``，
    免得默认路径为了复用这里再读一次库（``spend_today`` 是真实查询）。
    """
    if snapshot is None:
        limits, spend, decision = _budget_snapshot(budget)
    else:
        limits, spend, decision = snapshot
    if not decision.get("allow"):
        reason = BUDGET_DENY_FMT.format(decision.get("reason") or "unknown")
        return limits, spend, decision, None, None, reason
    reserve, runs_left = _plan_values(budget, spend, limits)
    if runs_left is not None and runs_left < 1:
        reason = BUDGET_HEADROOM_FMT.format(runs_left, reserve)
        return limits, spend, decision, reserve, runs_left, reason
    return limits, spend, decision, reserve, runs_left, None


def _plan_info(runs_left, reserve) -> dict:
    """``--plan`` 的机器可读部分：今天还能跑几次、按什么预留算出来的。"""
    return {"runs": runs_left, "runs_left": runs_left, "reserve": reserve}


def _plan_text(plan) -> str:
    """把 :func:`_plan_info` 压成一行；算不出的值显示 n/a，绝不抛。"""
    runs = plan.get("runs")
    left = plan.get("runs_left")
    reserve = plan.get("reserve")
    return PLAN_TODAY_FMT.format(
        "n/a" if runs is None else runs,
        "n/a" if left is None else left,
        "n/a" if reserve is None else reserve,
    )


def _print_plan(
    codes,
    day,
    limits,
    spend,
    decision,
    reserve,
    runs_left,
    out,
    as_json,
    plan=None,
) -> None:
    out_text = str(out)
    if as_json:
        payload = {
            "day": day,
            "codes": list(codes),
            "records": [],
            "summary": {},
            "dry_run": True,
            "budget": {
                "limits": dict(limits),
                "spend": dict(spend),
                "allow": dict(decision),
            },
            "reserve": reserve,
            "runs_left": runs_left,
            "out": out_text,
        }
        # --plan 时把「今天还能跑几次」放到最后一个键，既有键一个都不动。
        if plan is not None:
            payload["plan"] = dict(plan)
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return

    allow_text = "允许"
    if not decision.get("allow"):
        allow_text = "不允许（reason={}）".format(decision.get("reason") or "unknown")
    lines = [
        "深度/快速配对测量（dry-run）：不调模型、不写文件",
        "代码（codes）：{}（{} 只）".format(", ".join(codes), len(codes)),
        "日期（day）：{}".format(day),
        "预算限额（limits）：token_limit={}，call_limit={}".format(
            _limit_text(limits.get("token_limit")),
            _limit_text(limits.get("call_limit")),
        ),
        "预算已用（spend）：tokens={}，calls={}，failed={}{}".format(
            spend.get("tokens", 0),
            spend.get("calls", 0),
            spend.get("failed", 0),
            "，unavailable=True" if spend.get("unavailable") else "",
        ),
        "预算判定（allow）：{}".format(allow_text),
        "单次预留（reserve）：{}".format(
            "n/a" if reserve is None else "{} token".format(reserve)
        ),
        "今日余量（runs_left）：{}".format("n/a" if runs_left is None else runs_left),
        "输出（out）：{}".format(out_text),
    ]
    for line in lines:
        _print_line(line)


def _analyze_one(code: str, day: str, analyst, pair_compare) -> dict:
    """先快速后深度；两侧异常各自捕获，绝不因一只失败中断整批。"""
    # pair_compare.normalise_side 认 Exception：把异常原样传过去，它自己会
    # 生成 "类型名: 消息" 的 error；成功侧则传 Signal。
    fast_value = None
    fast_error = None
    started = time.monotonic()
    try:
        fast_value = analyst.analyze_stock_fast(code, analysis_date=day)
    except Exception as exc:  # noqa: BLE001 - 测量工具要记录而不是中断
        fast_value = exc
        fast_error = _short_error(exc)
    fast_seconds = round(time.monotonic() - started, 3)

    deep_value = None
    deep_error = None
    started = time.monotonic()
    try:
        deep_value = analyst.analyze_stock(code, analysis_date=day)
    except Exception as exc:  # noqa: BLE001 - 同上
        deep_value = exc
        deep_error = _short_error(exc)
    deep_seconds = round(time.monotonic() - started, 3)

    try:
        record = pair_compare.pair_record(
            code,
            day,
            fast_value,
            deep_value,
            fast_seconds=fast_seconds,
            deep_seconds=deep_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - 记录层坏了也要留下测量痕迹
        pair_error = _short_error(exc)
        _err("{} 配对记录失败：{}".format(code, pair_error))
        record = {
            "code": code,
            "day": day,
            "fast_error": fast_error,
            "deep_error": deep_error,
            "fast_seconds": fast_seconds,
            "deep_seconds": deep_seconds,
            "pair_error": pair_error,
        }
    if not isinstance(record, dict):
        record = {"value": record}
    record.setdefault("code", code)
    record.setdefault("day", day)
    record["fast_error"] = fast_error
    record["deep_error"] = deep_error

    if fast_error:
        _err("{} 快速分析失败：{}".format(code, fast_error))
    if deep_error:
        _err("{} 深度分析失败：{}".format(code, deep_error))
    return record


def _write_record(handle, record: dict) -> None:
    line = json.dumps(record, ensure_ascii=False, default=str)
    handle.write(line + "\n")
    handle.flush()


def _print_summary(pair_compare, summary, as_json: bool) -> int:
    if as_json:
        return EXIT_OK
    try:
        lines = pair_compare.format_table(summary)
    except Exception as exc:  # noqa: BLE001 - 汇总失败不掩盖已写入的记录
        _err("表格生成失败：{}".format(_short_error(exc)))
        return EXIT_MISSING
    if isinstance(lines, str):
        lines = lines.splitlines()
    for line in lines or []:
        _print_line(line)
    return EXIT_OK


def _absolute_path(path) -> str:
    """绝对路径（``--status`` 的台账行与 JSON 都用它）；解析失败就退回原样。"""
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError, ValueError):
        return str(path)


def _read_ledger_rows(path) -> list[dict]:
    """读出 JSONL 里的全部配对行（``--status`` 统计用）。

    坏行的判定与 :func:`_read_done_codes` 完全一致：空行、不是 JSON、不是 JSON
    对象都跳过；文件不存在、读不动、编码坏了则返回空列表。区别只是这里保留整条
    ``dict``（统计要用全部字段），而不是只取 ``code``。绝不抛异常。
    """
    rows: list[dict] = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            rows.append(record)
    return rows


def _read_done_codes(path) -> set:
    """读出 JSONL 里已经配对过的 ``code``（``--loop`` 幂等跳过用）。

    文件不存在、读不动、编码坏了都当「没有历史」—— 这只会让工具多跑一只，
    不会让它写坏文件；单行不是 JSON 或不是对象则跳过，不因为一行脏数据停摆。
    """
    done: set = set()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return done
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        code = record.get("code")
        if isinstance(code, str) and code:
            done.add(code)
    return done


def _record_error(record) -> bool:
    """这一只是不是「失败」：快速/深度任一侧报错，或配对记录本身失败。"""
    return any(record.get(key) for key in ("fast_error", "deep_error", "pair_error"))


def _run_status(args) -> int:
    """``--status``：只读台账并打印摘要，返回退出码。

    契约（「零成本」的全部含义）：
    * 只加载 ``pair_compare``，**不** import ``analyst`` / ``deep_budget``：
      本函数在 ``main`` 读预算之前就返回了；
    * 不调 ``_budget_gate()`` / 不调任何模型 / 不写盘；
    * 台账不存在：一行「未找到」，rc=0；存在但全是坏行：按 0 条统计，rc=0；
    * 正文复用 :func:`_print_summary`（即 ``pair_compare.format_table``），
      统计格式只此一份。

    存在性用 ``Path.exists()`` 判断，而不是「摘要是否为空」：坏行台账是真的存在、
    只是没有一条能读出来，那种情况按 0 条打印。
    """
    path = Path(args.out)
    exists = path.exists()
    rows = _read_ledger_rows(path)

    try:
        pair_compare = _load_module(PAIR_COMPARE_MODULE, PAIR_COMPARE_FILE)
    except MissingDependency as exc:
        _err(str(exc))
        return EXIT_MISSING

    try:
        summary = pair_compare.summarize(rows)
    except Exception as exc:  # noqa: BLE001 - 台账已读出，汇总失败单独报
        _err("汇总失败：{}".format(_short_error(exc)))
        return EXIT_MISSING

    path_text = _absolute_path(path)
    if args.json:
        # 既有键（records / summary）在前，status 固定在最后 —— 与 --plan 追加
        # plan 键的口径一致；新键永远只加在末尾。
        payload = {
            "records": [],
            "summary": summary,
            "status": {
                "path": path_text,
                "rows": len(rows),
                "summary": summary,
            },
        }
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return EXIT_OK

    if not exists:
        _print_line(STATUS_MISSING_TEXT)
        return EXIT_OK
    _print_line(STATUS_LEDGER_FMT.format(path_text, len(rows)))
    return _print_summary(pair_compare, summary, False)


def _run_loop(args, codes, day, budget) -> int:
    """``--loop``：顺序跑最多 N 只，返回退出码。

    契约：
    * 每只之前重新 :func:`_budget_gate`，余量不足就停（rc=3，报已跑/还差几只）；
    * ``--out`` 里已有的 ``code`` 跳过，stderr 一行一只（幂等，不产生重复配对）；
    * 单只失败记录后继续，最后有失败则 rc=1；
    * 每只跑完立刻 append + flush；一只都没跑起来就不建输出文件。
    """
    try:
        pair_compare = _load_module(PAIR_COMPARE_MODULE, PAIR_COMPARE_FILE)
        analyst = _load_module(ANALYST_MODULE, ANALYST_FILE)
    except MissingDependency as exc:
        _err(str(exc))
        return EXIT_MISSING

    done = _read_done_codes(args.out)
    skipped = [code for code in codes if code in done]
    for code in skipped:
        _err(SKIP_DONE_FMT.format(code))
    pending = [code for code in codes if code not in done]
    target = pending[: args.loop]
    if len(pending) > len(target):
        _err(LOOP_CAP_FMT.format(args.loop, len(pending) - len(target)))

    out_path = Path(args.out)
    handle = None
    records: list[dict] = []
    failures: list[str] = []
    stopped = False
    try:
        for code in target:
            try:
                _, _, _, _, _, blocked = _budget_gate(budget)
            except Exception as exc:  # noqa: BLE001 - 预算读不出来不能硬跑
                _err("读取预算失败：{}".format(_short_error(exc)))
                return EXIT_MISSING
            if blocked is not None:
                _err(blocked)
                stopped = True
                break
            if handle is None:
                try:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    handle = out_path.open("a", encoding="utf-8", newline="\n")
                except OSError as exc:
                    _err(
                        "无法写入输出文件 {}：{}".format(
                            out_path, _short_error(exc)
                        )
                    )
                    return EXIT_MISSING
            record = _analyze_one(code, day, analyst, pair_compare)
            _write_record(handle, record)
            records.append(record)
            if _record_error(record):
                failures.append(code)
    except Exception as exc:  # noqa: BLE001 - 写盘等意外统一 rc=1
        _err("运行中断：{}".format(_short_error(exc)))
        return EXIT_MISSING
    finally:
        if handle is not None:
            handle.close()

    if stopped:
        _err(LOOP_STOP_FMT.format(len(records), len(target) - len(records)))

    try:
        summary = pair_compare.summarize(records)
    except Exception as exc:  # noqa: BLE001 - 记录已落盘，汇总失败单独报
        _err("汇总失败：{}".format(_short_error(exc)))
        return EXIT_BUDGET if stopped else EXIT_MISSING

    rc = EXIT_OK
    if args.json:
        payload = {
            "day": day,
            "codes": codes,
            "records": records,
            "summary": summary,
        }
        print(json.dumps(payload, ensure_ascii=False, default=str))
    else:
        rc = _print_summary(pair_compare, summary, False)
    if failures:
        rc = EXIT_MISSING
    if stopped:
        rc = EXIT_BUDGET
    return rc


def main(argv=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # --status 在 usage 里是隐藏的（见 build_parser），所以先探一眼：只有它需要
    # 免掉 --codes。探不到时 require_codes=True，解析器与改动前完全一致。
    parser = build_parser(require_codes="--status" not in raw)
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_ARGS

    if args.status:
        # 只读台账：不解析 --codes/--day、不读预算、不加载 analyst。这个 return
        # 必须留在预算模块加载之前，否则「零成本」就不成立了。
        return _run_status(args)

    try:
        codes = parse_codes(args.codes)
        day = resolve_day(args.day)
    except ValueError as exc:
        _err("参数错误：{}".format(exc))
        return EXIT_ARGS

    if len(codes) > args.max_codes:
        dropped = len(codes) - args.max_codes
        _err("只跑前 {} 只（另有 {} 只未跑）".format(args.max_codes, dropped))
        codes = codes[: args.max_codes]

    try:
        budget = _load_module(BUDGET_MODULE, BUDGET_FILE)
        limits, spend, decision = _budget_snapshot(budget)
    except MissingDependency as exc:
        _err(str(exc))
        return EXIT_MISSING
    except Exception as exc:  # noqa: BLE001 - 预算读不出来不能硬跑
        _err("读取预算失败：{}".format(_short_error(exc)))
        return EXIT_MISSING

    if args.plan:
        # 只算今天余量：不加载 analyst/pair_compare，一个模型都不调，也不建输出文件。
        reserve, runs_left = _plan_values(budget, spend, limits)
        plan = _plan_info(runs_left, reserve)
        if args.json:
            _print_plan(
                codes,
                day,
                limits,
                spend,
                decision,
                reserve,
                runs_left,
                args.out,
                True,
                plan=plan,
            )
        else:
            _print_line(_plan_text(plan))
        return EXIT_OK

    if args.dry_run:
        if args.loop is not None:
            # 组合 --loop：只打印「将要跑哪些代码」，读 --out 算跳过但不写盘。
            done = _read_done_codes(args.out)
            pending = [code for code in codes if code not in done]
            reserve, runs_left = _plan_values(budget, spend, limits)
            if not args.json:
                _print_line(
                    LOOP_DRY_FMT.format(args.loop, len(codes) - len(pending))
                )
            _print_plan(
                pending[: args.loop],
                day,
                limits,
                spend,
                decision,
                reserve,
                runs_left,
                args.out,
                args.json,
            )
            return EXIT_OK
        reserve, runs_left = _plan_values(budget, spend, limits)
        _print_plan(
            codes,
            day,
            limits,
            spend,
            decision,
            reserve,
            runs_left,
            args.out,
            args.json,
        )
        return EXIT_OK

    if args.loop is not None:
        return _run_loop(args, codes, day, budget)

    # 默认路径的预算闸：复用同一套判定（不另写一份），并把 main 开头读到的
    # 快照传进去，避免为了复用再查一次 spend_today。
    _, _, _, _, _, blocked = _budget_gate(budget, (limits, spend, decision))
    if blocked is not None:
        _err(blocked)
        return EXIT_BUDGET

    try:
        pair_compare = _load_module(PAIR_COMPARE_MODULE, PAIR_COMPARE_FILE)
        analyst = _load_module(ANALYST_MODULE, ANALYST_FILE)
    except MissingDependency as exc:
        _err(str(exc))
        return EXIT_MISSING

    out_path = Path(args.out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        handle = out_path.open("a", encoding="utf-8", newline="\n")
    except OSError as exc:
        _err("无法写入输出文件 {}：{}".format(out_path, _short_error(exc)))
        return EXIT_MISSING

    records: list[dict] = []
    try:
        for code in codes:
            record = _analyze_one(code, day, analyst, pair_compare)
            _write_record(handle, record)
            records.append(record)
    except Exception as exc:  # noqa: BLE001 - 写盘等意外统一 rc=1
        _err("运行中断：{}".format(_short_error(exc)))
        return EXIT_MISSING
    finally:
        handle.close()

    try:
        summary = pair_compare.summarize(records)
    except Exception as exc:  # noqa: BLE001 - 记录已落盘，汇总失败单独报
        _err("汇总失败：{}".format(_short_error(exc)))
        return EXIT_MISSING

    if args.json:
        payload = {
            "day": day,
            "codes": codes,
            "records": records,
            "summary": summary,
        }
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return EXIT_OK

    return _print_summary(pair_compare, summary, args.json)


if __name__ == "__main__":
    raise SystemExit(main())
