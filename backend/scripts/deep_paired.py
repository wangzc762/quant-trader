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

退出码
------
0 正常；1 内部分依赖缺失或运行中断；2 参数错误；3 预算不足。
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.deep_paired",
        description="同一候选上同时跑快速与深度分析，只写自己的 JSONL。",
    )
    parser.add_argument(
        "--codes",
        required=True,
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


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_ARGS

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

    if args.dry_run:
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

    if not decision.get("allow"):
        _err(BUDGET_DENY_FMT.format(decision.get("reason") or "unknown"))
        return EXIT_BUDGET

    reserve, runs_left = _plan_values(budget, spend, limits)
    if runs_left is not None and runs_left < 1:
        _err(BUDGET_HEADROOM_FMT.format(runs_left, reserve))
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
