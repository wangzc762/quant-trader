"""回测参数矩阵：每个格子一个独立子进程，主进程只负责编排与汇总。

为什么必须一格一进程
--------------------
同一个 Python 进程里连续跑多个窗口，读数会漂：实测 3y→y3 让 y3 从 −9.96%/21 笔
变成 −0.85%/20 笔，怀疑是引擎里的 `_bars_cache` / `_EVAL_CACHE` 跨任务复用。
根因修好之前，矩阵只能靠进程隔离保证「每格的环境都是干净的」—— 所以这里既
不用线程跑引擎，也不用 `multiprocessing.Pool`（fork 会把父进程的缓存带过去）。

分层
----
- `build_windows` / `build_cells` / `cell_label` / `build_config` / `summarize` /
  `parse_worker_output` 是纯函数：不触库、不 import 回测引擎，单测直接调；
- 引擎只在 worker 的 `_run_backtest()` 里延迟 import —— 主进程完全不知道
  pandas/akshare 的存在，`--help` 与参数校验也就不会拉起重依赖；
- 每个 worker 在自己进程内、构造引擎前用 `_preload_metrics()` 预载**本格**
  universe 的资金流历史行；父进程不预载 —— `metrics_store` 的快照是进程内
  字典，父进程预载对子进程无效；
- 代码清单读取、类型过滤与 orders 指纹直接复用 `backtest_pool.read_codes_file` /
  `backtest_pool.filter_by_type` / `backtest_repeat.hash_orders`，口径与其它
  脚本一致，不复制实现。

只读默认（prefetch_write）
--------------------------
本脚本是**测量工具**，不是数据修复工具：`prefetch_bars` 在库覆盖不足时会联网补
K 线并写库，同一格跑两遍就可能读到不同数据（2026-11-05 一次 16 格对照期间有
16,054 条 `daily_bars` 文档被实验自己改写）。所以 `build_config()` 默认写
`"prefetch_write": False`（不依赖引擎默认值）：缺的 K 线不联网、不写库。父进程
用 `--prefetch-write` 显式打开时，这个布尔值随 payload 下发，由每一格的 worker
带进引擎 config —— 默认只读，子进程也一样。

worker 协议
-----------
子进程只跑一格，把结果作为 stdout **最后一行**打出来，前缀固定 `RESULT_JSON:`
（前面允许有任意日志；父进程从后往前找第一条带前缀的行）：

    RESULT_JSON:{"cell": {...}, "metrics": {...}, "orders_sha1": "…", "sec": 1.23}

父进程用 `python -m backend.scripts.backtest_matrix --worker --payload <payload.json>`
拉起子进程，payload 是 `{"cell", "universe", "cash", "prefetch_write"}`（旧载荷
缺 `prefetch_write` 时按 False = 只读处理）。失败时子进程打
`RESULT_JSON:{"cell": {...}, "error": "..."}` 并以 1 退出；父进程记录
`{cell, error, stderr_tail}` 后继续跑其余格子。

协议行用 `ensure_ascii=True` 序列化：子进程 stdout 在 Windows 上按本地代码页
编码，父进程 `text=True` 也按同一代码页解码；把非 ASCII 转成 `\\uXXXX` 后，
两边编码不一致也不会让解析失败（中文只在日志里，解析器本来就跳过日志行）。

跑法
----
    python -m backend.scripts.backtest_matrix --codes-file codes.txt \
        --start 2023-11-01 --end 2024-10-31 \
        --max-stocks 5,8 --top-n 2,3 --hold-days 0,10 --stop-losers 0,45 \
        --workers 4 --out matrix.json

    # 多窗口：start 与 end 的个数必须一一对应
    python -m backend.scripts.backtest_matrix --codes-file codes.txt \
        --start 2023-11-01,2024-11-01 --end 2024-10-31,2025-10-31

    # 只跑清单前 20 只：截的是清单文件序，不是随机抽样；父进程截完随 cell
    # 下发给 worker，子进程不再读清单、也不会再截一次
    python -m backend.scripts.backtest_matrix --codes-file codes.txt --limit 20 \
        --max-stocks 5,8 --top-n 2,3 --workers 4

退出码：0 全部成功；1 至少一格失败；2 参数/代码清单/输出文件错误。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

# 只复用纯函数与口径常量；本模块顶层不 import 回测引擎。
from backend.scripts.backtest_pool import (
    DEFAULT_CASH,
    DEFAULT_END,
    DEFAULT_MAX_STOCKS,
    DEFAULT_START,
    DEFAULT_TOP_N,
    FILTER_TYPES,
    PRELOAD_KIND,
    filter_by_type,
    read_codes_file,
)
from backend.scripts.backtest_repeat import hash_orders

logger = logging.getLogger(__name__)

# 子进程结果行的固定前缀；父进程只认这一种标记。
RESULT_PREFIX = "RESULT_JSON:"
WORKER_MODULE = "backend.scripts.backtest_matrix"

# `backend/scripts/backtest_matrix.py` 往上三层就是仓库根：子进程必须以仓库根
# 为 cwd，`python -m backend.scripts.backtest_matrix` 才能找到包。
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_WORKERS = 2
DEFAULT_TIMEOUT = 900.0
DEFAULT_OUT = "backtest_matrix.json"

# 失败格只留 stderr 尾部：整段 traceback 可能有几十 KB，塞进 JSON 会把报告撑爆。
STDERR_TAIL_CHARS = 2000

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class MatrixError(Exception):
    """worker 输出不符合协议：没有 RESULT_JSON 行、JSON 非法、不是对象。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _as_int(value) -> int:
    """转 int，脏值退回 0（只用于展示 label，不用于参数校验）。"""
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return 0


def _as_text(value) -> str:
    """子进程输出可能是 bytes（`TimeoutExpired.stderr`），统一成 str。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _tail(text, limit: int = STDERR_TAIL_CHARS) -> str:
    """stderr 只留尾部 `limit` 个字符，前面加省略号。"""
    body = _as_text(text).strip()
    if len(body) <= limit:
        return body
    return "…" + body[-limit:]


# ── 纯函数：窗口 / 格子 / 标签 / 配置 ──────────────────────────────────────

def build_windows(starts, ends) -> list[dict]:
    """把逗号拆出来的 start/end 列表拼成窗口，重复窗口只保留第一次出现。

    两个列表必须等长（多窗口一一对应）；日期必须是合法的 `YYYY-MM-DD` 且
    start ≤ end，否则抛 `ValueError`（CLI 转成退出码 2）。窗口前缀固定为
    `"<start>_<end>"`，用来区分同一份参数在不同区间下的格子。
    """
    starts = [_text(value) for value in (starts or ())]
    ends = [_text(value) for value in (ends or ())]
    if len(starts) != len(ends):
        raise ValueError(
            f"--start 给了 {len(starts)} 个、--end 给了 {len(ends)} 个："
            "多窗口必须一一对应")
    if not starts:
        raise ValueError("至少需要一个窗口")

    windows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for start, end in zip(starts, ends):
        for label, value in (("--start", start), ("--end", end)):
            if not _DATE_RE.match(value):
                raise ValueError(f"{label} 需要 YYYY-MM-DD，收到 {value!r}")
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"{label} 不是合法日期：{value!r}") from None
        if start > end:
            raise ValueError(f"--start {start} 晚于 --end {end}")

        key = (start, end)
        if key in seen:
            continue
        seen.add(key)
        windows.append({
            "start": start,
            "end": end,
            "window": f"{start}_{end}",
        })
    return windows


def build_cells(windows, max_stocks, top_n, hold_days, stop_losers) -> list[dict]:
    """笛卡尔积生成格子，顺序固定为 窗口 → m → t → h → sl，每个维度升序。

    每个维度的取值先去重再排序：`--max-stocks 5,5,8` 与 `5,8` 必须得到同一批
    格子，否则报告里会出现两行完全一样的读数、还都占一个 worker 名额。
    窗口顺序按调用方给的顺序保留（CLI 就是用户输入顺序），重复窗口只算一次。
    """
    stocks = sorted({int(value) for value in (max_stocks or ())})
    tops = sorted({int(value) for value in (top_n or ())})
    holds = sorted({int(value) for value in (hold_days or ())})
    stops = sorted({int(value) for value in (stop_losers or ())})

    cells: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for window in windows or ():
        start = _text(window.get("start"))
        end = _text(window.get("end"))
        prefix = _text(window.get("window")) or f"{start}_{end}"
        key = (start, end)
        if key in seen:
            continue
        seen.add(key)
        for max_stock in stocks:
            for top in tops:
                for hold in holds:
                    for stop in stops:
                        cells.append({
                            "window": prefix,
                            "start": start,
                            "end": end,
                            "max_stocks": max_stock,
                            "top_n": top,
                            "hold_days": hold,
                            "stop_losers": stop,
                        })
    return cells


def cell_label(cell) -> str:
    """稳定、可读的格子标签：`<window> m5 t2 h0 sl45`。

    只依赖字段值，不依赖 dict 的插入顺序；`window` 缺失时退回 `<start>_<end>`，
    这样半成品 cell（例如失败记录只留了 start/end）也能打出一致的标签。
    """
    cell = cell or {}
    window = _text(cell.get("window"))
    if not window:
        window = f"{_text(cell.get('start'))}_{_text(cell.get('end'))}"
    return (f"{window} m{_as_int(cell.get('max_stocks'))} "
            f"t{_as_int(cell.get('top_n'))} "
            f"h{_as_int(cell.get('hold_days'))} "
            f"sl{_as_int(cell.get('stop_losers'))}")


def build_config(cell, codes, cash, prefetch_write: bool = False) -> dict:
    """拼 `BacktestEngine` 的 config，字段与 `backtest_pool.py:441-448` 一致。

    易错点（踩过）：引擎只认 `risk_overrides.max_stocks` 与
    `rotation.max_hold_days` / `rotation.stop_losers_after_days`；把 `cash` 写成
    `cash`、把 `max_stocks` 写在顶层，引擎会**静默忽略** —— 跑完一圈才发现所有
    格子其实是同一组参数。rotation 只在取值 > 0 时出现（0 是「关闭」的默认值，
    写进配置没意义，还会让 `config` 比对多出一堆噪声）。

    `prefetch_write` 默认 False（只读）：实验不能改实验数据，缺的 K 线不联网、
    不写库；只有父进程显式 `--prefetch-write` 时，payload 里才会带 True。这里
    显式落键，不依赖引擎默认值。
    """
    cell = cell or {}
    config = {
        "universe": [str(code) for code in (codes or ())],
        "start_date": _text(cell.get("start")),
        "end_date": _text(cell.get("end")),
        "initial_cash": float(cash),
        "top_n": _as_int(cell.get("top_n")),
        "risk_overrides": {"max_stocks": _as_int(cell.get("max_stocks"))},
        "prefetch_write": bool(prefetch_write),
    }

    rotation: dict = {}
    hold_days = _as_int(cell.get("hold_days"))
    stop_losers = _as_int(cell.get("stop_losers"))
    if hold_days > 0:
        rotation["max_hold_days"] = hold_days
    if stop_losers > 0:
        rotation["stop_losers_after_days"] = stop_losers
    if rotation:
        config["rotation"] = rotation
    return config


def _total_return(row):
    """从记录里取 `metrics.total_return`，转 float；缺键/None/不可转都返回 None。"""
    metrics = row.get("metrics") if isinstance(row, dict) else None
    if not isinstance(metrics, dict):
        return None
    value = metrics.get("total_return")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rank_key(row):
    """收益降序、平票按 label 升序；缺 total_return 的排在有值的后面。"""
    ret = _total_return(row)
    return (
        0 if ret is not None else 1,
        -ret if ret is not None else 0.0,
        cell_label(row.get("cell") or {}),
    )


def summarize(rows) -> dict:
    """把逐格记录折成报告：成功行按收益降序，失败行附在最后。

    返回 `{"cells", "ok", "failed", "best", "rows"}`。`rows` 里成功行在前
    （`total_return` 降序，平票按 label 升序），失败行在后（按 label 升序，
    保持稳定），这样人读表格与机器消费都不需要再排一次。没有成功行时
    `best` 为 None —— 空结果不能假装有冠军。
    """
    items = [dict(row) for row in (rows or ())]
    ok = [row for row in items if not row.get("error")]
    failed = [row for row in items if row.get("error")]
    ok.sort(key=_rank_key)
    failed.sort(key=lambda row: cell_label(row.get("cell") or {}))

    best = None
    if ok:
        top = ok[0]
        best = {
            "label": cell_label(top.get("cell") or {}),
            "total_return": _total_return(top),
            "cell": top.get("cell"),
        }

    return {
        "cells": len(items),
        "ok": len(ok),
        "failed": len(failed),
        "best": best,
        "rows": ok + failed,
    }


def parse_worker_output(stdout) -> dict:
    """从 worker 的 stdout 里取最后一条 `RESULT_JSON:` 行并解析成 dict。

    从后往前扫：引擎/日志可能把任意内容打到 stdout，但约定结果行是最后一行；
    非前缀行（日志、空行、进度条）一律跳过。找不到标记、JSON 非法、解析结果
    不是对象都抛 `MatrixError` —— 把「没拿到结果」当成「结果是空 dict」会让
    失败格悄悄混进成功行。
    """
    for line in reversed(_as_text(stdout).splitlines()):
        text = line.strip()
        if not text.startswith(RESULT_PREFIX):
            continue
        body = text[len(RESULT_PREFIX):].strip()
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise MatrixError(f"RESULT_JSON 不是合法 JSON：{exc}") from None
        if not isinstance(payload, dict):
            raise MatrixError(
                f"RESULT_JSON 不是对象，收到 {type(payload).__name__}")
        return payload
    raise MatrixError("worker 输出里没有 RESULT_JSON 行")


# ── 子进程：单格执行（worker 模式） ────────────────────────────────────────

def _preload_metrics(codes) -> dict:
    """把一个格子的 universe 资金流历史行取进本 worker 进程的池快照。

    必须在子进程里调：`metrics_store._snapshot` 是**进程内**字典，父进程预载
    不会被 `subprocess` 起来的 worker 继承（这里也不用 fork/multiprocessing，
    理由见模块 docstring）。延迟 import 的理由同 `_run_backtest()`。

    `preload()` 自己承诺不抛异常，但预载只是加速手段 —— 这里再兜一层，
    异常一律降级为按需缓存，不能让「省时间的那步」把整格判成失败。
    """
    from backend.engine import metrics_store

    try:
        result = metrics_store.preload(PRELOAD_KIND, codes)
    except Exception as exc:                    # noqa: BLE001 - 预载失败不影响结果
        logger.debug("指标预载失败，退回按需缓存：%s", exc)
        return {"codes": 0, "rows": 0}
    logger.debug("指标预载完成：%r", result)
    return result


def _run_backtest(config: dict, task_id: str) -> dict:
    """唯一的引擎入口：延迟 import，测试/worker 之外不会拉起 Mongo/行情库。"""
    from backend.engine.backtest import BacktestEngine

    return BacktestEngine(config).run(task_id)


def _task_id(cell) -> str:
    """引擎任务名：把 label 的空格换成 `-`，便于在日志里按格子 grep。"""
    return f"matrix-{cell_label(cell).replace(' ', '-')}"


def _worker_record(cell, result, sec: float) -> dict:
    """校验引擎返回值并折成协议记录；契约不符抛 `MatrixError`。"""
    if not isinstance(result, dict):
        raise MatrixError(f"回测引擎返回了 {type(result).__name__}，不是 dict")
    status = result.get("status")
    if status != "done":
        detail = _text(result.get("error")) or "（引擎未给出错误信息）"
        raise MatrixError(f"回测未完成（status={status!r}）：{detail}")

    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    return {
        "cell": cell,
        "metrics": metrics,
        "orders_sha1": hash_orders(result.get("orders")),
        "sec": round(float(sec), 3),
    }


def _emit_result(payload: dict) -> None:
    """把结果行打到 stdout 最后一行；ASCII 化见模块 docstring 的说明。"""
    print(RESULT_PREFIX + json.dumps(payload, ensure_ascii=True,
                                     sort_keys=True, default=str),
          flush=True)


def _worker_main(payload_text=None, payload_path=None) -> int:
    """worker 入口：读载荷 → 跑一格 → 打 RESULT_JSON 行。

    载荷错误（文件读不了 / JSON 非法 / 缺字段）按参数错误返回 2，不打结果行；
    引擎异常或 status != "done" 打一条带 `error` 的结果行并返回 1，让父进程
    能把这格标成失败、同时保留引擎给的原因。
    """
    try:
        if payload_text is not None:
            raw = payload_text
        else:
            with open(payload_path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        payload = json.loads(raw)
    except OSError as exc:
        return _fail(f"worker 载荷读取失败：{exc}")
    except json.JSONDecodeError as exc:
        return _fail(f"worker 载荷不是合法 JSON：{exc}")

    if not isinstance(payload, dict):
        return _fail(
            f"worker 载荷必须是 JSON 对象，收到 {type(payload).__name__}")
    cell = payload.get("cell")
    universe = payload.get("universe")
    if not isinstance(cell, dict):
        return _fail("worker 载荷缺 cell 对象")
    if not isinstance(universe, list) or not universe:
        return _fail("worker 载荷的 universe 必须是非空列表")
    try:
        cash = float(payload.get("cash"))
    except (TypeError, ValueError):
        return _fail("worker 载荷的 cash 不是数字")
    if not cash > 0:
        return _fail(f"worker 载荷的 cash 必须 > 0，收到 {cash!r}")
    # 父进程显式 --prefetch-write 才会带 True；旧载荷缺键时按只读处理 ——
    # 测量工具不能因为载荷少一个字段就默认写库。
    prefetch_write = bool(payload.get("prefetch_write", False))

    started = time.monotonic()
    try:
        config = build_config(cell, universe, cash,
                              prefetch_write=prefetch_write)
        # 预载用 `build_config()` 归一后的 universe，保证和引擎拿到的 codes
        # 是同一份（本格真实标的，而非父进程的全量清单或别的格子）。
        _preload_metrics(config["universe"])
        result = _run_backtest(config, _task_id(cell))
        record = _worker_record(cell, result, time.monotonic() - started)
    except Exception as exc:                    # noqa: BLE001 - 必须原样报出来
        logger.debug("worker 回测异常详情", exc_info=True)
        _emit_result({"cell": cell,
                      "error": f"{type(exc).__name__}: {exc}"})
        return 1

    _emit_result(record)
    return 0


# ── 主进程：编排 ────────────────────────────────────────────────────────────

def _failure(cell, error: str, stderr_tail: str) -> dict:
    """失败格记录：字段固定 `{cell, error, stderr_tail}`。"""
    return {"cell": cell, "error": str(error), "stderr_tail": stderr_tail}


def _worker_command(payload_path: str) -> list[str]:
    """worker 子进程命令行。

    `--worker` 是布尔开关（`action="store_true"`），载荷必须走 `--payload PATH`；
    早先写成 `--worker <path>` 会被 argparse 判成「多余的位置参数」而退出 2，
    且单测只直接调 `_run_cli()`，没人覆盖这条拼装路径，所以线上第一次跑才暴露。
    """
    return [sys.executable, "-m", WORKER_MODULE, "--worker",
            "--payload", payload_path]


def _run_cell(cell, codes, cash, timeout, workdir: str, index: int,
              prefetch_write: bool = False) -> dict:
    """跑一格：写载荷 → `subprocess.run` → 解析 → 记录（永不抛给上层）。"""
    label = cell_label(cell)
    payload_path = os.path.join(workdir, f"cell-{index:03d}.json")
    payload = {
        "cell": cell,
        "universe": [str(code) for code in codes],
        "cash": float(cash),
        # 随载荷下发给 worker：子进程用它构造引擎 config，父进程不跑引擎。
        "prefetch_write": bool(prefetch_write),
    }
    try:
        with open(payload_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
    except OSError as exc:
        logger.error("%s 载荷写入失败：%s", label, exc)
        return _failure(cell, f"写不了 worker 载荷：{exc}", "")

    command = _worker_command(payload_path)
    try:
        completed = subprocess.run(
            command,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        logger.error("%s 超时（%ss）", label, timeout)
        return _failure(cell, f"超时（{timeout:g}s）",
                        _tail(_as_text(exc.stderr)))
    except OSError as exc:
        logger.error("%s 子进程启动失败：%s", label, exc)
        return _failure(cell, f"启动子进程失败：{exc}", "")

    stdout = _as_text(completed.stdout)
    stderr = _as_text(completed.stderr)
    returncode = completed.returncode

    try:
        result = parse_worker_output(stdout)
    except MatrixError as exc:
        if returncode != 0:
            # 子进程可能死在 import/语法错误上：stderr 尾部才是真正线索。
            logger.error("%s worker 退出码 %s", label, returncode)
            return _failure(cell, f"worker 退出码 {returncode}", _tail(stderr))
        logger.error("%s 结果行解析失败：%s", label, exc)
        return _failure(cell, str(exc), _tail(stderr))

    if returncode != 0:
        detail = _text(result.get("error")) or f"worker 退出码 {returncode}"
        logger.error("%s worker 退出码 %s：%s", label, returncode, detail)
        return _failure(cell, detail, _tail(stderr))

    if result.get("error"):
        logger.error("%s worker 报错：%s", label, result["error"])
        return _failure(cell, str(result["error"]), _tail(stderr))

    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        return _failure(cell, "worker 结果缺 metrics 对象", _tail(stderr))

    sec = None
    try:
        sec = float(result["sec"])
    except (KeyError, TypeError, ValueError):
        pass
    sha = result.get("orders_sha1")
    return {
        "cell": cell,
        "metrics": metrics,
        "orders_sha1": sha if isinstance(sha, str) else None,
        "sec": sec,
    }


def _run_matrix(cells, codes, cash, workers: int, timeout: float,
                prefetch_write: bool = False) -> list[dict]:
    """并发跑所有格子，按输入顺序返回记录；单格异常不打断整批。"""
    def work(index: int, cell) -> dict:
        try:
            return _run_cell(cell, codes, cash, timeout, workdir, index,
                             prefetch_write=prefetch_write)
        except Exception as exc:                # noqa: BLE001 - 兜底，不能炸整批
            logger.debug("格子执行异常详情", exc_info=True)
            return _failure(cell, f"未预期异常：{type(exc).__name__}: {exc}", "")

    with tempfile.TemporaryDirectory(prefix="backtest-matrix-") as workdir:
        jobs = list(enumerate(cells, start=1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(lambda job: work(*job), jobs))
    return rows


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_matrix",
        description=("参数矩阵回测：每个格子 spawn 一个独立子进程跑 BacktestEngine，"
                     "主进程只做编排与汇总。"),
        epilog=("示例：python -m backend.scripts.backtest_matrix "
                "--codes-file codes.txt --max-stocks 5,8 --top-n 2,3 "
                "--hold-days 0,10 --stop-losers 0,45 --workers 4"),
    )
    parser.add_argument("--codes-file", default=None, metavar="PATH",
                        help="代码清单：每行一个代码，跳过空行与 # 注释（必填）")
    parser.add_argument("--filter-type", default="all",
                        help=f"标的类型过滤：{'/'.join(FILTER_TYPES)}（默认 all）")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help=("只跑清单前 N 只（0 = 不截断）；截的是清单文件序，"
                              "不是随机抽样：先做 --filter-type 过滤再取前 N 只。"
                              "截断后的清单随 cell 下发给 worker"))
    parser.add_argument("--start", default=DEFAULT_START, metavar="DATE[,DATE…]",
                        help=f"起始日，可逗号分隔多个窗口（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="DATE[,DATE…]",
                        help=f"结束日，个数必须与 --start 一致（默认 {DEFAULT_END}）")
    parser.add_argument("--max-stocks", default=str(DEFAULT_MAX_STOCKS),
                        metavar="N[,N…]",
                        help=f"risk_overrides.max_stocks 网格（默认 {DEFAULT_MAX_STOCKS}）")
    parser.add_argument("--top-n", default=str(DEFAULT_TOP_N), metavar="N[,N…]",
                        help=f"top_n 网格（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--hold-days", default="0", metavar="N[,N…]",
                        help="rotation.max_hold_days 网格；0 = 关闭（默认 0）")
    parser.add_argument("--stop-losers", default="0", metavar="N[,N…]",
                        help="rotation.stop_losers_after_days 网格；0 = 关闭（默认 0）")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, metavar="N",
                        help=f"并发子进程数（默认 {DEFAULT_WORKERS}）")
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=f"报告 JSON 路径（默认 {DEFAULT_OUT}）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC",
                        help=f"每格子进程超时秒数（默认 {DEFAULT_TIMEOUT:.0f}）")
    parser.add_argument("--prefetch-write", action="store_true",
                        help=("允许引擎联网补 K 线并写库。默认关闭：实验不能改"
                              "实验数据（prefetch_write=False，缺的 K 线不联网、"
                              "不写库，子进程同样只读）；确实需要先补数时才显式打开"))
    parser.add_argument("--quiet", action="store_true",
                        help="不打逐格结果（失败行与汇总照常输出）")

    # 隐藏的内部模式：父进程拉起子进程时用；不给用户看，也不进 --help。
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--payload", default=None, metavar="PATH",
                        help=argparse.SUPPRESS)
    parser.add_argument("--worker-json", default=None, metavar="JSON",
                        help=argparse.SUPPRESS)
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/输出文件都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _split_csv(text, label: str) -> list[str]:
    """逗号拆多值；空项直接报错（`--start a,,b` 不该悄悄少一个窗口）。"""
    raw = _text(text)
    if not raw:
        raise ValueError(f"{label} 不能为空")
    parts = [part.strip() for part in raw.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"{label} 有空项：{text!r}")
    return parts


def _int_list(text, label: str, minimum: int) -> list[int]:
    """逗号拆整数网格并校验下界；返回去重升序（与 build_cells 口径一致）。"""
    values = []
    for token in _split_csv(text, label):
        try:
            values.append(int(token))
        except ValueError:
            raise ValueError(
                f"{label} 需要逗号分隔的整数，收到 {token!r}") from None
    if any(value < minimum for value in values):
        raise ValueError(f"{label} 必须 ≥ {minimum}，收到 {text!r}")
    return sorted(set(values))


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不用 argparse 的 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()`
    的契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    if not _text(args.codes_file):
        return "缺少 --codes-file"
    filter_type = _text(args.filter_type)
    if filter_type not in FILTER_TYPES:
        return (f"--filter-type 只能是 {'/'.join(FILTER_TYPES)}，"
                f"收到 {args.filter_type!r}")
    if args.workers < 1:
        return f"--workers 必须 ≥ 1，收到 {args.workers}"
    # 非整数由 argparse 的 `type=int` 挡下（同样退出 2，stderr 带 `--limit`）；
    # 负数只有到这里才看得出来，两条路径的 stderr 都以 `--limit` 打头。
    if args.limit < 0:
        return f"--limit 需要非负整数，收到 '{args.limit}'"
    if not args.timeout > 0:
        return f"--timeout 必须 > 0，收到 {args.timeout!r}"
    if not args.cash > 0:
        return f"--cash 必须 > 0，收到 {args.cash!r}"
    return None


def _format_row(index: int, total: int, row: dict) -> str:
    """逐格结果行：`[1/8] 2024-01-01_2024-03-01 m5 t2 h0 sl0 ret=+12.34% …`。"""
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    trades = metrics.get("total_trades", metrics.get("trade_count"))
    sec = row.get("sec")
    return (f"[{index}/{total}] {cell_label(row.get('cell') or {})} "
            f"ret={_fmt_pct(_total_return(row))} "
            f"trades={_fmt_int(trades)} "
            f"sec={'-' if sec is None else f'{float(sec):.2f}s'} "
            f"sha={row.get('orders_sha1') or '-'}")


def _fmt_pct(value) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):+.2f}%"
    except (TypeError, ValueError):
        return "-"


def _fmt_int(value) -> str:
    if value is None:
        return "-"
    try:
        return str(int(float(value)))
    except (TypeError, ValueError):
        return "-"


def _print_report(summary: dict, quiet: bool) -> None:
    """逐格结果（quiet 时跳过）+ 失败行（stderr）+ 汇总结论。"""
    rows = summary["rows"]
    if not quiet:
        for index, row in enumerate(rows, start=1):
            if row.get("error"):
                continue
            print(_format_row(index, len(rows), row))

    for row in rows:
        if row.get("error"):
            print(f"错误：{cell_label(row.get('cell') or {})}：{row['error']}",
                  file=sys.stderr)

    print(f"cells={summary['cells']} ok={summary['ok']} "
          f"failed={summary['failed']}")
    best = summary.get("best")
    if best is not None:
        print(f"best {best['label']} ret={_fmt_pct(best.get('total_return'))}")


def _write_report(path: str, payload: dict) -> None:
    """写报告 JSON：父目录自动创建，`indent=2` + 末尾换行（与其它脚本一致）。"""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：`--help` 是 0，缺值/类型错误是 2。
        # 转成返回值，`main(argv)` 的契约就始终是「返回 int」而不是抛异常。
        return 0 if not exc.code else 2

    # 内部 worker 模式先于一切参数校验：它没有 --codes-file，也不该读清单。
    if args.worker_json is not None:
        return _worker_main(payload_text=args.worker_json)
    if args.worker:
        if not args.payload:
            return _fail("--worker 需要 --payload PATH")
        return _worker_main(payload_path=args.payload)

    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    problem = _validate_args(args)
    if problem is not None:
        return _fail(problem)

    try:
        windows = build_windows(
            _split_csv(args.start, "--start"),
            _split_csv(args.end, "--end"),
        )
        cells = build_cells(
            windows,
            _int_list(args.max_stocks, "--max-stocks", 1),
            _int_list(args.top_n, "--top-n", 1),
            _int_list(args.hold_days, "--hold-days", 0),
            _int_list(args.stop_losers, "--stop-losers", 0),
        )
    except ValueError as exc:
        return _fail(str(exc))
    if not cells:
        return _fail("参数网格为空：至少需要一个窗口与一组参数")

    try:
        codes = read_codes_file(args.codes_file)
    except OSError as exc:
        return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
    if not codes:
        return _fail(f"--codes-file {args.codes_file} 里没有可用代码")

    filter_type = _text(args.filter_type)
    try:
        codes = filter_by_type(codes, filter_type)
    except ValueError as exc:                   # 理论上已被 _validate_args 挡住
        return _fail(str(exc))
    if not codes:
        return _fail(f"--filter-type {filter_type} 过滤后没有可用代码")

    # `--limit` 的落点：类型过滤之后、编排之前。截的是 `read_codes_file()` 原样
    # 保留的清单文件序（不排序、不抽样）；截断后的清单随 cell 下发（`_run_cell`
    # 写进 payload["universe"]），worker 只从 payload 拿 universe，不会再读清单
    # 文件、也不会再截一次。0 = 不截断，与不传完全一致。
    if args.limit > 0:
        codes = codes[:args.limit]

    logger.info("矩阵开跑：codes=%d windows=%d cells=%d workers=%d timeout=%ss",
                len(codes), len(windows), len(cells), args.workers, args.timeout)
    rows = _run_matrix(cells, codes, args.cash, args.workers, args.timeout,
                       prefetch_write=bool(args.prefetch_write))
    summary = summarize(rows)
    _print_report(summary, args.quiet)

    report = {
        "codes": [str(code) for code in codes],
        "cash": float(args.cash),
        "workers": int(args.workers),
        "timeout": float(args.timeout),
        "windows": windows,
        "grid": {
            "max_stocks": sorted({cell["max_stocks"] for cell in cells}),
            "top_n": sorted({cell["top_n"] for cell in cells}),
            "hold_days": sorted({cell["hold_days"] for cell in cells}),
            "stop_losers": sorted({cell["stop_losers"] for cell in cells}),
        },
        "summary": {
            "cells": summary["cells"],
            "ok": summary["ok"],
            "failed": summary["failed"],
            "best": summary["best"],
        },
        "rows": summary["rows"],
    }
    try:
        _write_report(args.out, report)
    except OSError as exc:
        return _fail(f"写不了 --out {args.out}：{exc}")

    logger.info("矩阵完成：out=%s ok=%d failed=%d",
                args.out, summary["ok"], summary["failed"])
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
