"""预热评分缓存：把 (代码, 交易日) 的分数并行算好，正式跑批几乎全命中。

为什么需要这个脚本
------------------
`backtest_walk_forward` 冷跑每段 60–70 秒，瓶颈不在回测循环，而在逐日逐标的
调用 `evaluate_symbol`：未命中缓存时每个点 1–3 ms，776 只 × 60 天 ≈ 46,560 个
点，光算分就是几分钟。`ScoreCache` 能把结果跨进程复用，但第一次总得有人把
格子算出来 —— 本脚本就是那个「先算的人」：按 (代码 × 交易日) 展开成点，切块
丢进进程池并行算，算完由父进程统一写缓存。之后正式跑批（引擎 `--score-cache on`）
读到的是同一批记录，几乎全命中。

谁算、谁写（边界）
------------------
- **子进程只算**：每个任务是一批点，子进程里惰性 import `evaluate_symbol`，
  返回纯 Python 的精简 dict（`code/date/score/evaluable/data_gap`）。精简既是
  为了能 pickle，也让回传量小 —— 原结果里还有 signals/coverage/summary。
- **父进程只写**：所有 `ScoreCache.put/flush` 都在父进程。理由：
  1. 多个进程各自写库会同时 upsert 同一批 key，在 `(namespace, code, date)`
     唯一索引上互相踩，重试只会让写更慢；
  2. `ScoreCache` 是「内存 memo + 攒够 batch_size 条一起 bulk_write」的结构，
     写入口只有一个才攒得成批；每个子进程各攒一小把等于把 bulk 打回逐条；
  3. 写入条数/失败数只有父进程看得到，统计才可信。

缓存里写什么
------------
`evaluable=False` **也写**：K 线不足、上市太晚这类缺口是确定性的，重算同样
拿不到分；写下来正式跑批才能直接跳过（score_cache 的设计里缺口约占 20% 的
miss）。单点异常（网络抖动、临时故障）**不写** —— 否则一次抖动会被固化成
「这只票没数据」。

已知口径边界
------------
精简记录只有 5 个字段，没有 `signals`/`coverage`。默认权重口径下引擎命中后
直接采信 `score`，没问题；但引擎若配了 `factor_weights`（且没配
`score_weights`），命中记录会被 `compose_score([], factor_weights)` 折成 0.5
中性分，与冷跑不一致。这类实验请换一个 `--namespace`（回测也传同一个），或
先清掉对应记录。配了 `score_weights` 的运行 tag 不匹配、又没有 signals 可重算，
引擎会就地重算并覆盖：结果正确，只是省不到时间。

离线口径
--------
父进程打印 `qbot_strategies.bars_offline()` 与 `bar_store.COLL`；子进程继承
环境变量（脚本不自己改环境），所以算分与正式跑批看到的是同一份 K 线快照。

用法
----
    python -m backend.scripts.warm_score_cache --codes-file codes.txt \\
        --start 2023-01-01 --end 2025-12-31 --workers 8 --json warm.json

    # 只数任务：不读缓存、不算分、不写库
    python -m backend.scripts.warm_score_cache --codes-file codes.txt \\
        --start 2023-01-01 --end 2025-12-31 --dry-run

退出码：0 正常（单点错误也算正常）；2 参数/代码清单/交易日历错误。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime

from backend.engine import score_cache

Point = tuple[str, str]

INDEX_CODE = "IDX000300"      # 交易日历来源：沪深300指数在 K 线库里的键
DEFAULT_WORKERS = 4
DEFAULT_CHUNK = 200
WRITE_BATCH = 500             # 攒够 500 条一次 bulk_write（与 ScoreCache 默认一致）
ERROR_PRINT_LIMIT = 5         # 只回放前 5 条错误，避免几万个点刷屏
MAX_ERROR_TEXT = 300


def _fail(message: str) -> int:
    """参数/输入错误：打到 stderr 并给退出码 2（与仓库其它脚本一致）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _force_utf8_output() -> None:
    """Windows 本地控制台默认 cp936：不切编码，中文提示会变成乱码。

    只影响本进程的 stdout/stderr；`StringIO`（单测）没有 reconfigure，
    静默跳过即可。与 backend/scripts/backtest_noise_sweep.py 同一做法。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _norm_code(value) -> str:
    """归一化代码：去掉 `.SH` 后缀与空白，非空则补到 6 位。"""
    if value is None:
        return ""
    text = str(value).split(".")[0].strip()
    return text.zfill(6) if text else ""


def _norm_date(value) -> str:
    """日期归一化成 `YYYY-MM-DD`（只取前 10 位）；空值返回 ""。"""
    if value is None:
        return ""
    text = str(value).strip()
    return text[:10] if text else ""


def _parse_day(value) -> str | None:
    """把 `YYYY-MM-DD` 解析成规范写法；不合法返回 None（CLI 转 rc 2）。"""
    try:
        return datetime.strptime(str(value or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_codes(codes) -> list[str]:
    """去 `.SH` 后缀、补 6 位、去空、去重、升序 —— 让任务顺序稳定可复现。"""
    return sorted({code for code in map(_norm_code, codes or ()) if code})


def load_calendar(start: str, end: str) -> list[str]:
    """交易日历 = 沪深300指数在 `bar_store` 里的 date 列（升序、去重、按区间截断）。

    用指数而不是「所有股票的并集」：停牌/退市不影响日历，指数有 bar 就说明
    那天开过市。`bar_store` 惰性 import（它会把 pymongo 拉起来）；单测直接替换
    这个钩子，就不会碰库。
    """
    from backend.engine import bar_store

    frame = bar_store.load_bars(INDEX_CODE, start, end)
    if frame is None or "date" not in getattr(frame, "columns", []):
        return []
    dates = {_norm_date(value) for value in frame["date"].tolist()}
    return sorted(date for date in dates if date and start <= date <= end)


def make_points(codes, dates) -> list[Point]:
    """(代码 × 交易日) 的笛卡尔积：两边各自去重排序，**先日期、后代码**展开。

    先日期后代码是为了让同一个 `--chunk` 尽量落在同一天：父进程的命中检查
    （`prefetch`）是按天一次查询的，切块顺着日期走，prefetch 的次数就接近
    交易日数而不是任务数。
    """
    clean_codes = normalize_codes(codes)
    clean_dates = sorted({date for date in map(_norm_date, dates or ()) if date})
    return [(code, date) for date in clean_dates for code in clean_codes]


def chunk_points(points, size: int) -> list[list[Point]]:
    """把点按 `size` 切块；最后一块可以不足。"""
    items = list(points or ())
    step = max(1, int(size))
    return [items[i:i + step] for i in range(0, len(items), step)]


def _as_float(value) -> float | None:
    """转 float；转不了返回 None（不让一个怪值毁掉整行）。"""
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _as_text(value) -> str | None:
    """转成短文本；None/空串返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _signals_of(result) -> list:
    """取出可缓存的 `signals` 列表；不是 list 或为空一律返回 `[]`。

    缓存里存 `signals` 是为了让引擎能按当前 `factor_weights` 重算分数
    （`BacktestEngine._score_of`）。这里只做形状校验，不复制内容 —— 子进程
    pickle 过来的就是普通 dict/list，父进程直接还给缓存即可。
    """
    if not isinstance(result, dict):
        return []
    signals = result.get("signals")
    if not isinstance(signals, list):
        return []
    return [s for s in signals if isinstance(s, dict)]


def score_batch(points) -> list[dict]:
    """算一批点；这是**子进程入口**，只返回可 pickle 的精简 dict。

    每个点独立 try：单个点抛异常只让那一行带上 `error`，整批照常返回 —— 一个
    坏点不该让几百个点的任务全废。`evaluable=False` 是正常结果（K 线不足），
    原样保留 `score` 与 `data_gap`，由父进程决定写不写。

    惰性 import `evaluate_symbol`：子进程里第一次调用会拉起 pandas，这也是
    `--chunk` 别切太小的原因（每个进程只付一次）。
    """
    from backend.engine.qbot_strategies import evaluate_symbol

    rows: list[dict] = []
    for point in points or ():
        code, date = _norm_code(point[0]), _norm_date(point[1])
        try:
            result = evaluate_symbol(code, as_of_date=date)
            if not isinstance(result, dict):
                raise TypeError(f"evaluate_symbol 返回 {type(result).__name__}，预期 dict")
            rows.append({
                "code": code,
                "date": date,
                "score": _as_float(result.get("score")),
                # 缺这个键的历史结果按「未参与评分」算：宁可让回测跳过，也不要
                # 拿中性分去成交。
                "evaluable": bool(result.get("evaluable", False)),
                "data_gap": _as_text(result.get("data_gap")),
                # `signals` 必须一起存：引擎的 `_score_of` 在配了
                # `screening.factor_weights`（生产就是这样）且没配 `score_weights`
                # 时，会用 `compose_score(result["signals"], factor_weights)` 重算
                # 分数；只存 score 的话它拿到空列表会折成 0.5，回测读数被悄悄改写。
                "signals": _signals_of(result),
                "coverage": _as_float(result.get("coverage")),
            })
        except Exception as exc:                      # noqa: BLE001 - 单点失败不中断整批
            rows.append({
                "code": code,
                "date": date,
                "score": None,
                "evaluable": False,
                "data_gap": None,
                "error": f"{type(exc).__name__}: {exc}"[:MAX_ERROR_TEXT],
            })
    return rows


def write_points(cache, rows) -> int:
    """把一批结果写进缓存（父进程唯一写入口），返回入队的点数。

    - `evaluable=False` 照写：缺口是确定性的，写下来正式跑批才能跳过；
    - 带 `error` 的行不写：临时异常不能被固化成「没数据」；
    - 缺 `score` 的行按 0.5 中性分落库 —— 与引擎未命中时的
      `result.get("score", 0.5)` 口径一致，避免缓存里出现 `None` 让排序崩掉；
    - `put` 只入队，`flush` 留到 main 末尾一次做（攒批）。
    """
    written = 0
    for row in rows or ():
        if not isinstance(row, dict) or row.get("error"):
            continue
        code, date = _norm_code(row.get("code")), _norm_date(row.get("date"))
        if not code or not date:
            continue
        score = _as_float(row.get("score"))
        payload = {
            "score": 0.5 if score is None else score,
            "evaluable": bool(row.get("evaluable")),
            "data_gap": _as_text(row.get("data_gap")),
        }
        # 见 `score_batch` 的注释：`signals` 决定引擎能否按当前 factor_weights
        # 重算分数，缺了就会折成 0.5。空列表视为「没有」，不写这个键，让引擎
        # 走「当作未命中、现算覆盖」的安全分支。
        signals = _signals_of(row)
        if signals:
            payload["signals"] = signals
        coverage = _as_float(row.get("coverage"))
        if coverage is not None:
            payload["coverage"] = coverage
        cache.put(code, date, payload)
        written += 1
    return written


def make_cache(namespace: str = "", batch_size: int = WRITE_BATCH):
    """建一个启用的 `ScoreCache`；单测替换这个钩子就不碰 Mongo。"""
    return score_cache.ScoreCache(
        enabled=True,
        namespace=str(namespace or ""),
        batch_size=int(batch_size),
    )


def runtime_banner() -> dict:
    """父进程要打印的运行口径：离线开关 + bars 集合（子进程继承同一份环境）。"""
    from backend.engine import bar_store
    from backend.engine.qbot_strategies import bars_offline

    return {"offline": bool(bars_offline()), "bars_collection": str(bar_store.COLL)}


def read_codes(path: str) -> list[str]:
    """读代码清单（复用 `backtest_pool.read_codes_file`：utf-8-sig、跳过空行/`#`）。

    惰性 import：`backtest_pool` 顶层会把 argparse/csv 一整套拉进来，而 `--help`
    不该为它付启动时间。
    """
    from backend.scripts.backtest_pool import read_codes_file

    return read_codes_file(path)


def cached_points(cache, points) -> set[Point]:
    """用 `prefetch(date, codes)` + `get` 找出已经缓存过的点。

    按天分组、一天一次 `prefetch`：`ScoreCache.prefetch` 就是按天查一批代码的，
    逐点查询会退化成 N 次往返。`get` 只读 prefetch 拉回的内存 memo，很便宜。
    """
    hits: set[Point] = set()
    by_date: dict[str, list[str]] = {}
    for code, date in points or ():
        by_date.setdefault(date, []).append(code)
    for date, codes in by_date.items():
        cache.prefetch(date, codes)
        for code in codes:
            if cache.get(code, date) is not None:
                hits.add((code, date))
    return hits


def write_json(path: str, payload: dict) -> int:
    """把统计落成 JSON（utf-8、缩进 2，与仓库其它脚本一致）；失败返回 2。"""
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        print(f"错误：写不了 --json {path}：{exc}", file=sys.stderr)
        return 2
    print(f"写出 {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="warm_score_cache",
        description="并行预热 (代码, 交易日) 的评分缓存，供回测直接命中",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m backend.scripts.warm_score_cache --codes-file codes.txt \\\n"
            "      --start 2023-01-01 --end 2025-12-31 --workers 8 --json warm.json\n"
            "  python -m backend.scripts.warm_score_cache --codes-file codes.txt \\\n"
            "      --start 2023-01-01 --end 2025-12-31 --dry-run\n"
        ),
    )
    parser.add_argument("--codes-file", default="", metavar="PATH",
                        help="代码清单：每行一个代码，空行与 # 注释跳过（必需）")
    parser.add_argument("--start", default="", metavar="YYYY-MM-DD",
                        help="起始交易日（含，必需）")
    parser.add_argument("--end", default="", metavar="YYYY-MM-DD",
                        help="结束交易日（含，必需）")
    parser.add_argument("--namespace", default="", metavar="TEXT",
                        help="缓存命名空间；默认 score_cache.default_namespace()，"
                             "与回测引擎默认口径一致")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"进程数（默认 {DEFAULT_WORKERS}）")
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK,
                        help=f"每个任务处理多少个点（默认 {DEFAULT_CHUNK}；"
                             "子进程首次 import 约 1 秒，别切太小）")
    parser.add_argument("--json", default="", metavar="PATH", help="统计结果写成 JSON")
    parser.add_argument("--dry-run", action="store_true",
                        help="只统计交易日/点数/任务数，不读缓存、不算分、不写库")
    return parser


def main(argv: list[str] | None = None) -> int:
    _force_utf8_output()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:            # --help 或 argparse 参数错：转成返回值
        return 0 if not exc.code else 2

    start, end = _parse_day(args.start), _parse_day(args.end)
    if start is None or end is None:
        return _fail("--start/--end 必须是 YYYY-MM-DD")
    if start > end:
        return _fail(f"--start 不能晚于 --end：{start} > {end}")
    if int(args.workers) < 1:
        return _fail(f"--workers 必须 ≥ 1，收到 {args.workers}")
    if int(args.chunk) < 1:
        return _fail(f"--chunk 必须 ≥ 1，收到 {args.chunk}")

    codes_path = str(args.codes_file or "").strip()
    if not codes_path:
        return _fail("--codes-file 不能为空")
    try:
        raw_codes = read_codes(codes_path)
    except FileNotFoundError:
        return _fail(f"--codes-file 不存在：{codes_path}")
    except (OSError, UnicodeDecodeError) as exc:
        return _fail(f"读不了 --codes-file {codes_path}：{exc}")
    codes = normalize_codes(raw_codes)
    if not codes:
        return _fail(f"--codes-file {codes_path} 里没有可用代码")

    banner = runtime_banner()
    print(f"离线模式 offline={banner['offline']} bars 集合={banner['bars_collection']}")
    print(f"代码={len(codes)} 区间={start}..{end}")

    dates = load_calendar(start, end)
    if not dates:
        return _fail(f"{start}..{end} 没有交易日"
                     f"（{INDEX_CODE} 在 {banner['bars_collection']} 里没 K 线？）")

    points = make_points(codes, dates)
    planned = chunk_points(points, int(args.chunk))
    print(f"交易日={len(dates)} 点数={len(points)} 任务数={len(planned)} "
          f"workers={args.workers} chunk={args.chunk}")

    json_path = str(args.json or "").strip()
    if args.dry_run:
        print("dry-run：只统计任务数，不读缓存、不算分、不写库")
        if not json_path:
            return 0
        return write_json(json_path, {
            "dry_run": True,
            "start": start,
            "end": end,
            "codes": len(codes),
            "days": len(dates),
            "points": len(points),
            "tasks": len(planned),
            "workers": int(args.workers),
            "chunk": int(args.chunk),
        })

    namespace = str(args.namespace or "").strip()
    if not namespace:
        namespace = score_cache.default_namespace()
    print(f"命名空间={namespace}")

    cache = make_cache(namespace)
    hits = cached_points(cache, points)
    pending = [point for point in points if point not in hits]
    tasks = chunk_points(pending, int(args.chunk))
    print(f"命中跳过={len(hits)} 待处理={len(pending)} 待跑任务数={len(tasks)}")

    started = time.monotonic()
    processed = evaluable = errors = written = 0
    error_lines: list[str] = []

    def _note_error(text: str) -> None:
        if len(error_lines) < ERROR_PRINT_LIMIT:
            error_lines.append(text)

    if tasks:
        with ProcessPoolExecutor(max_workers=int(args.workers)) as pool:
            futures: dict = {}
            for batch in tasks:
                try:
                    futures[pool.submit(score_batch, batch)] = batch
                except Exception as exc:              # noqa: BLE001 - 提交失败只丢这一批
                    errors += len(batch)
                    _note_error(f"提交 {len(batch)} 点失败：{type(exc).__name__}: {exc}")
            done = 0
            for future in as_completed(futures):
                done += 1
                batch = futures[future]
                try:
                    rows = future.result() or []
                except Exception as exc:              # noqa: BLE001 - 整批失败不该拖垮整轮
                    errors += len(batch)
                    _note_error(f"整批 {len(batch)} 点失败：{type(exc).__name__}: {exc}")
                    continue
                processed += len(batch)
                for row in rows:
                    if row.get("error"):
                        errors += 1
                        _note_error(f"{row.get('code')}@{row.get('date')} {row['error']}")
                    elif row.get("evaluable"):
                        evaluable += 1
                written += write_points(cache, rows)
                if done % max(1, len(tasks) // 10) == 0 or done == len(tasks):
                    print(f"进度 {done}/{len(tasks)} 写入={written} 错误={errors}", flush=True)

    flushed = 0
    try:
        flushed = int(cache.flush() or 0)
    except Exception as exc:              # noqa: BLE001 - 落盘失败不影响已算出的统计
        print(f"警告：缓存 flush 失败：{type(exc).__name__}: {exc}", file=sys.stderr)

    elapsed = time.monotonic() - started
    ratio = (evaluable / processed) if processed else 0.0
    persisted = int(getattr(cache, "writes", flushed) or 0)
    if written and persisted < written:
        print(f"警告：缓存只落库 {persisted}/{written} 条（库不可用？），"
              "预热结果可能没存下来", file=sys.stderr)

    print(f"完成：处理点数={processed}/{len(pending)} 命中跳过={len(hits)} "
          f"evaluable={evaluable} ({ratio:.1%}) 写入={written} 错误={errors} "
          f"耗时={elapsed:.2f}s")
    for line in error_lines:
        print(f"  错误：{line}", file=sys.stderr)

    if not json_path:
        return 0
    return write_json(json_path, {
        "namespace": namespace,
        "start": start,
        "end": end,
        "codes": len(codes),
        "days": len(dates),
        "points": len(points),
        "skipped": len(hits),
        "tasks": len(tasks),
        "processed": processed,
        "evaluable": evaluable,
        "evaluable_ratio": round(ratio, 4),
        "written": written,
        "persisted": persisted,
        "errors": errors,
        "error_samples": list(error_lines),
        "elapsed_seconds": round(elapsed, 3),
        "workers": int(args.workers),
        "chunk": int(args.chunk),
        "offline": banner["offline"],
        "bars_collection": banner["bars_collection"],
    })


if __name__ == "__main__":
    raise SystemExit(main())
