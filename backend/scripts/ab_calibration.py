"""A/B 实验：快速分析 prompt 的「历史战绩校准」段，到底影不影响模型决策。

背景
----
快速分析（``analyze_stock_fast``）的 user prompt 里，``_review_calibration()``
（``analyst.py:356-455``）会把信号复盘的历史战绩拼进 system 段：实测约 392
字符，占 system 段（约 1153 字符）的 34%。它已经限制了「最多 5 行、样本 <10
只写样本不足」，但**没有任何证据**说明这段真的改变了模型的 action /
confidence。本脚本只做测量，不改生产 prompt。

做法
----
从回测 orders 里取「买入」单作为决策点（``--limit`` 截断），每个点：

1. ``evaluate_symbol(code, 类型, as_of_date=下单日)`` 取**当日**技术面（回测
   口径，不泄漏未来；类型由 ``instrument_kind.kind`` 判定后映射成
   ``etf`` / ``stock``）；
2. ``build_fast_prompt(...)`` 拼 **full** 版，calibration 用
   ``_review_calibration()`` 的原样输出；
3. ``compact_prompt(full, calibration)`` 把同一份 prompt 里的校准段换成固定
   一句 ``COMPACT_CALIBRATION``，得到 **compact** 版；
4. 两版各调一次 ``analyst._invoke_quick_llm``，记录
   chars / action / confidence / latency_ms / agreement；
5. 同一决策点的两次调用**交替顺序**（奇数点 full 先、偶数点 compact 先）：
   两版 prompt 前缀完全相同，网关侧前缀缓存会让后一次偏快，固定顺序等于把
   缓存收益全算给 compact。

除 calibration 段以外，两版的 tech / news / price / history / prompt_rule
完全一致 —— 唯一变量就是被测的那段，所以 action 的差异只能归因于它。

compact 的实现方式（为什么是 str.replace 而不是再拼一次）
-------------------------------------------------------
``build_fast_prompt`` 的签名里有 ``calibration: str``，且把它**原样**拼进
``PREAMBLE + prompt_rule + calibration + OUTPUT_SPEC + payload``（不转义、
不重排、不裁剪），所以「换掉校准段」有两条等价路径：

    (a) 再调一次 ``build_fast_prompt(calibration=COMPACT_CALIBRATION)``；
    (b) ``full.replace(calibration_text, COMPACT_CALIBRATION, 1)``。

脚本用 (b)：只要拿到 full 版字符串就能派生 compact 版，不用重跑一遍取值，
也让单测可以直接用 mock 的 ``build_fast_prompt`` 验证派生逻辑。两版等价性由
``test_ab_calibration.py`` 用**真实** ``build_fast_prompt`` 断言：
``compact_prompt(p, cal) == build_fast_prompt(calibration=COMPACT)``。

实测踩到的坑（``compact_prompt`` 已处理）
----------------------------------------
``_review_calibration()`` 在复盘不可用（``signal_review`` 抛错或
``available=False``）时返回**空串**。此时 full 版根本没有校准段，
``str.replace("")`` 是空操作 —— 两版字节相同、agreement 恒为 100%，看起来像
「校准段毫无影响」，实际是「这段压根没进 prompt」。所以空 calibration 走锚点
插入（插在校准段本该出现的位置，即输出格式段之前），并在每行标 ``trivial``；
汇总另给一份「去掉 trivial 点」的一致率。

口径
----
- ``chars_*``：``len(prompt)``，含 payload。
- ``latency_ms_*``：单次 ``_invoke_quick_llm`` 的墙钟耗时，**含内部重试**
  （主模型 2 次 + 可选第二模型），与生产口径一致；失败那次的耗时不可比，
  ``error`` 字段会带出来，汇总均值仍统计它（``avg_latency_ms_*``），看结论
  时请对照 ``n_compared``。
- ``conf_*``：``analyst._clamp01(decision["confidence"], 0.5)``，即生产真正
  落库的置信度。
- ``agreement``：两版 action 相同才为 True；任一版没拿到决策则为 None（不计入
  一致率分母）。
- 校准段是**当前**复盘统计，不是 as-of-date 的历史统计：``signal_review`` 没有
  按日期回溯的接口，所以这个实验回答的是「今天这段文字是否改变今天的判断」，
  而不是「历史上这段文字是否改变了历史判断」。读结论时别把它当成历史重放。

跑法
----
    python -m backend.scripts.ab_calibration --orders-json data/backtest_orders.json
    python -m backend.scripts.ab_calibration --orders-json ... --limit 10 --json out.json
    python -m backend.scripts.ab_calibration --orders-json ... --dry-run   # 只算 chars，不调模型

orders 文件形状（只取 ``action == "买入"`` 的行）：

    {"orders": [{"date": "2026-01-05", "code": "600519", "action": "买入",
                 "price": 1500.0, "name": "贵州茅台", "features": {...}}, ...]}

stdout：每个决策点一行 JSON，最后一行汇总 JSON（方便 ``| tail -1``）。
stderr：进度 / 警告 / 可读汇总；``--quiet`` 关掉 stderr 的进度与汇总。
退出码：0 成功；2 参数 / 文件 / prompt 结构错误（``--dry-run`` 不改变）。
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("ab_calibration")

DEFAULT_LIMIT = 5
USAGE_SCENE_PREFIX = "ab_"

# compact 版把整个校准段换成这一句。刻意比生产里「样本不足」那条
# （analyst.py:447「目前的历史样本还不足以校准置信度，请按技术面的实际强弱给分」）
# 更短、更中性：它要能代表「没有战绩信息时模型该有的行为」。
COMPACT_CALIBRATION = "\n【历史战绩】样本不足以校准置信度，请按技术面强弱给分。"

# build_fast_prompt 的拼接顺序是
#   PREAMBLE + prompt_rule + calibration + OUTPUT_SPEC + "输入JSON：\n" + payload
# 且 calibration 原样插入。空 calibration 时没有可替换的文本，只能靠
# OUTPUT_SPEC 的首句定位插入点。这个字面量就是 _FAST_PROMPT_OUTPUT_SPEC 的开头
# （analyst.py:688-692）；test_ab_calibration.py 里有一条用例拿**真实**
# build_fast_prompt 断言它存在且只出现一次 —— 生产一改文案那条用例先红，而不是
# 让 A/B 静默测出「两版一模一样」。
OUTPUT_SPEC_ANCHOR = "\n严格返回一个JSON对象"

REPO_MARKER = Path("backend") / "engine" / "analyst.py"
PROMPT_RULE_FALLBACK_MSG = "读不到 signal_history.PROMPT_RULE"


class OrdersError(Exception):
    """orders 文件不可用（读不到 / 不是合法 JSON / 结构不对 / 没有买入点）。"""


class PromptShapeError(Exception):
    """prompt 结构与预期不符，无法可靠地换掉校准段。"""


class _CLIError(Exception):
    """参数错误：main() 捕获后返回退出码 2，而不是让 argparse 直接 sys.exit。"""


# ── 环境准备 ──────────────────────────────────────────────────────────

def _force_utf8_output() -> None:
    """容器里是 UTF-8、Windows 本地是 GBK：不切编码，打中文 JSON 会崩/乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _bootstrap_repo_root() -> Path:
    """把仓库根塞进 ``sys.path``，让 ``backend`` 在任意 cwd 下都能 import。

    先从脚本自身位置向上找 ``backend/engine/analyst.py``，再从 cwd 向上找
    （容器里脚本被拷到 ``/tmp`` 时靠后者命中 ``/app``）。都找不到就抛
    RuntimeError —— 静默降级成 ImportError 更难查。
    """
    starts = [Path(__file__).resolve().parent]
    try:
        starts.append(Path.cwd().resolve())
    except OSError as e:  # 工作目录被删掉时 cwd() 会抛
        logger.debug("取当前工作目录失败: %s", e)

    seen: list[Path] = []
    for start in starts:
        for cand in (start, *start.parents):
            if cand in seen:
                continue
            seen.append(cand)
            if (cand / REPO_MARKER).is_file():
                root = str(cand)
                if root not in sys.path:
                    sys.path.insert(0, root)
                return cand
    raise RuntimeError(
        "找不到仓库根（需要包含 backend/engine/analyst.py）："
        + ", ".join(str(p) for p in seen[:8])
    )


# ── 纯函数：orders 载入 ───────────────────────────────────────────────

def normalize_code(value) -> str:
    """``600519`` / ``600519.SH`` / ``sh600519`` → ``600519``；认不出返回 ""。

    与 ``analyze_stock_fast`` 的 ``split(".")[0].zfill(6)`` 同源，但多认一种
    ``sh600519`` 的写法（回测导出里偶见）。只取前 6 位数字，不做业务判断。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    head = text.split(".")[0].strip()
    digits = "".join(ch for ch in head if ch.isdigit())
    if len(digits) < 6:
        digits = "".join(ch for ch in text if ch.isdigit())
    return digits[:6] if len(digits) >= 6 else ""


def normalize_date(value) -> str:
    """``2026-01-05`` / ``2026/1/5`` / ``20260105`` / 带时间 → ``2026-01-05``。

    认不出或是非法日期（2 月 30 日）返回 ""。``evaluate_symbol`` 的
    ``as_of_date`` 只接受 ``YYYY-MM-DD``（它按这个键做缓存分档），所以这里必须
    归一，不能把 ``20260105`` 原样传下去。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    m = re.search(r"(\d{4})\D?(\d{1,2})\D?(\d{1,2})", text)
    if not m:
        return ""
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date().isoformat()
    except ValueError:
        return ""


def load_orders(path, limit: int | None = DEFAULT_LIMIT) -> list[dict]:
    """读回测 orders，只留「买入」单，保序，再用 ``limit`` 截断。

    返回 ``[{"date", "code", "name", "price"}, ...]``，date 已归一成
    ``YYYY-MM-DD``、code 已归一成 6 位。``limit`` 统计的是**决策点个数**
    （先按买入过滤再截断），不是原始行数 —— 传 5 就是跑 5 个买入点，不管文件
    里夹了多少卖出单。``limit=None`` 表示不截断。

    坏文件（读不到 / 非法 JSON / 顶层不是对象 / ``orders`` 不是数组 / 过滤后
    一个点都不剩）抛 ``OrdersError``，由 ``main`` 转成退出码 2。单行缺
    date / code 或日期非法只跳过该行并告警：回测导出常带脏行，为一行报废整份
    文件不划算；但「一个买入点都没有」按文件错误处理 —— 「跑完了，什么都没测」
    是最难查的失败。
    """
    p = Path(path)
    try:
        # utf-8-sig：Windows 上 PowerShell 5.1 的 `>`/`Set-Content -Encoding utf8`
        # 和 Excel 导出都会带 BOM，用严格 utf-8 读会把一份好文件判成「非法 JSON」。
        text = p.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise OrdersError(f"读不了 orders 文件 {p}: {e}") from e
    except UnicodeDecodeError as e:
        raise OrdersError(f"orders 文件 {p} 不是 UTF-8: {e}") from e

    try:
        payload = json.loads(text)
    except ValueError as e:
        raise OrdersError(f"orders 文件 {p} 不是合法 JSON: {e}") from e

    if not isinstance(payload, dict):
        raise OrdersError(
            f"orders 文件 {p} 的顶层应为对象（形如 {{\"orders\": [...]}}），"
            f"实际是 {type(payload).__name__}")
    rows = payload.get("orders")
    if not isinstance(rows, list):
        raise OrdersError(
            f"orders 文件 {p} 缺少数组字段 orders（实际是 {type(rows).__name__}）")

    points: list[dict] = []
    skipped = 0
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            skipped += 1
            logger.warning("orders[%d] 不是对象，跳过", i)
            continue
        # 只认精确的「买入」：回测导出里也有 BUY/buy，但口径不统一时宁可漏，
        # 不要悄悄把别的动作混进决策点（那会让 A/B 的样本变成另一批决策）。
        if str(row.get("action") or "").strip() != "买入":
            continue
        code = normalize_code(row.get("code"))
        day = normalize_date(row.get("date"))
        if not code or not day:
            skipped += 1
            logger.warning("orders[%d] 缺 code/date 或日期非法（code=%r date=%r），跳过",
                           i, row.get("code"), row.get("date"))
            continue
        points.append({
            "date": day,
            "code": code,
            "name": str(row.get("name") or "").strip() or code,
            "price": row.get("price"),
        })

    if skipped:
        logger.warning("orders 里跳过 %d 行脏数据", skipped)
    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            raise OrdersError(f"limit 必须是 >= 1 的整数，收到 {limit!r}")
        points = points[:limit]
    if not points:
        raise OrdersError(
            f"orders 文件 {p} 里没有任何可用的「买入」决策点"
            f"（只认 action=买入 且 date/code 可识别的行）")
    return points


# ── 纯函数：prompt 派生 ───────────────────────────────────────────────

def compact_prompt(full: str, calibration_text: str) -> str:
    """把 full 版 prompt 里的校准段换成固定一句，得到 compact 版。

    两种输入都要处理（生产上都会出现）：

    - ``calibration_text`` 非空：``build_fast_prompt`` 把它原样拼进去了，直接
      ``replace(..., 1)``。找不到就抛 ``PromptShapeError`` —— 那说明
      ``build_fast_prompt`` 不再原样拼接 calibration（转义/重排/裁剪），
      str.replace 派生的前提已经失效，必须让调用方知道，不能静默复制一份。
    - ``calibration_text`` 为空：full 版没有校准段，``replace("")`` 是空操作，
      两版会一模一样。此时把固定句插到校准段**本该出现的位置**（输出格式段的
      锚点之前），并在行上标 trivial，提醒读结论的人这个点的 agreement 不可信。

    ``str.replace`` 只替换第一处，且会核对该处是否紧贴输出格式段；不紧贴只
    告警不失败（结构变了但仍能替换，硬失败会让测量工具比被测逻辑还脆）。
    """
    if not isinstance(full, str) or not full:
        raise PromptShapeError("full prompt 为空，无法替换校准段")

    text = calibration_text or ""
    if text:
        pos = full.find(text)
        if pos < 0:
            raise PromptShapeError(
                "full prompt 里找不到 calibration 文本（build_fast_prompt 可能已"
                "不再原样拼接 calibration，str.replace 派生失效）："
                f"{text[:60]!r}...")
        out = full.replace(text, COMPACT_CALIBRATION, 1)
        anchor = full.find(OUTPUT_SPEC_ANCHOR, pos + len(text))
        if anchor != pos + len(text):
            logger.warning(
                "校准段没有紧贴输出格式段（校准段结束于 %d，锚点在下标 %s）；"
                "替换位置可能不是校准块，请核对 build_fast_prompt 的拼接顺序",
                pos + len(text), anchor)
        return out

    idx = full.find(OUTPUT_SPEC_ANCHOR)
    if idx < 0:
        raise PromptShapeError(
            "calibration 为空，且 full prompt 里找不到输出格式段锚点 "
            f"{OUTPUT_SPEC_ANCHOR!r}，无法定位插入点")
    return full[:idx] + COMPACT_CALIBRATION + full[idx:]


def map_instrument_type(code: str) -> str:
    """``instrument_kind.kind`` 的三态 → ``evaluate_symbol`` 的两态。

    ``kind()`` 当前只返回 ``etf`` / ``stock`` / ``unknown``（没有 fund），
    所以这里：``etf`` → ``etf``，其余（含 unknown、以及未来可能出现的 fund）
    一律按 ``stock`` —— ``evaluate_symbol`` 只认这两个口径，未知类型当 stock
    是生产里 ``_code_to_type`` 的默认行为。判定失败也按 stock，不能因为分类
    器的异常让整个决策点消失。
    """
    try:
        from backend.engine.instrument_kind import kind
        k = str(kind(code) or "").strip().lower()
    except Exception as e:
        logger.warning("判定 %s 的类型失败，按 stock 处理: %s", code, e)
        return "stock"
    return "etf" if k == "etf" else "stock"


# ── 调用与结果整理 ────────────────────────────────────────────────────

def _decision_action(decision) -> str | None:
    if not isinstance(decision, dict):
        return None
    action = decision.get("action")
    return str(action) if action else None


def _decision_conf(decision) -> float | None:
    """取生产口径的置信度 ``_clamp01(confidence, 0.5)``（analyst.py:904）。"""
    if not isinstance(decision, dict):
        return None
    from backend.engine.analyst import _clamp01
    return round(_clamp01(decision.get("confidence"), 0.5), 4)


def _call_llm(prompt: str, llm_cfg: dict) -> dict:
    """调一次 ``_invoke_quick_llm``，返回该臂的结果 dict（含耗时与错误）。"""
    from backend.engine import analyst

    t0 = time.time()
    try:
        decision, used_model, err = analyst._invoke_quick_llm(prompt, llm_cfg)
    except Exception as e:  # _invoke_quick_llm 自己吞异常，这里防记账/导入炸
        return {"action": None, "conf": None, "model": "",
                "latency_ms": round((time.time() - t0) * 1000, 1),
                "error": f"{type(e).__name__}: {e}"[:200]}
    return {
        "action": _decision_action(decision),
        "conf": _decision_conf(decision),
        "model": str(used_model or ""),
        "latency_ms": round((time.time() - t0) * 1000, 1),
        "error": (err or "")[:200],
    }


def run_point(index: int, point: dict, *, calibration: str,
              llm_cfg: dict | None = None, dry_run: bool = False) -> dict:
    """跑一个决策点：取当日技术面 → 拼两版 prompt → （可选）两臂各调一次。

    ``index`` 从 1 开始，只用来决定顺序（奇数 full 先）。返回的行里
    ``trivial=True`` 表示 full 版没有校准段（``_review_calibration()`` 为空），
    这个点的 agreement 不能当证据。
    """
    from backend.engine import analyst

    code, day = point["code"], point["date"]
    instrument_type = map_instrument_type(code)

    tech_error = ""
    tech = {"score": 0.5, "summary": "", "signals": [],
            "evaluable": False, "data_gap": "bars"}
    try:
        from backend.engine.qbot_strategies import evaluate_symbol
        tech = evaluate_symbol(code, instrument_type, as_of_date=day) or tech
    except Exception as e:
        tech_error = f"{type(e).__name__}: {e}"[:200]
        logger.warning("[%s %s] 技术面取数失败，按「无数据」中性处理: %s",
                       code, day, tech_error)

    # news / history 固定占位：历史新闻与「当时的结论」都无法按回测日重建。
    # 两版完全相同，不影响「只改 calibration」这个对照；news.score 用 None 让
    # prompt 显式写「未获取」，避免模型把假的 0.5 当信号。
    news = {"score": None, "summary": "", "headlines": []}
    history: list = []

    try:
        from backend.engine.signal_history import PROMPT_RULE
    except Exception as e:  # 理论上不会发生；真发生了也不能让点消失
        PROMPT_RULE = ""
        logger.warning("%s: %s", PROMPT_RULE_FALLBACK_MSG, e)

    full = analyst.build_fast_prompt(
        code=code, name=point.get("name") or code,
        instrument_type=instrument_type, analysis_date=day,
        price=point.get("price"), tech=tech, news=news, history=history,
        calibration=calibration, prompt_rule=PROMPT_RULE,
    )
    compact = compact_prompt(full, calibration)

    row = {
        "i": index,
        "date": day,
        "code": code,
        "name": point.get("name") or code,
        "instrument_type": instrument_type,
        "chars_full": len(full),
        "chars_compact": len(compact),
        "chars_delta": len(compact) - len(full),
        "calibration_chars": len(calibration or ""),
        "trivial": not calibration,
        "tech_score": (tech or {}).get("score"),
        # 「无数据」点和 trivial 点一样会伪造「无影响」：evaluable=False 时生产
        # 口径是「历史K线不足，暂按中性处理」，两臂看到的技术面都是中性，
        # 模型自然给同一个 action —— 那不是校准段没影响，是这个点没信息。
        "tech_evaluable": (tech or {}).get("evaluable"),
        "tech_data_gap": str((tech or {}).get("data_gap") or ""),
        "tech_error": tech_error,
        "order": "full_first" if index % 2 == 1 else "compact_first",
        "action_full": None, "action_compact": None,
        "conf_full": None, "conf_compact": None,
        "latency_ms_full": None, "latency_ms_compact": None,
        "model_full": "", "model_compact": "",
        "agreement": None,
        "error": "",
    }

    if row["tech_evaluable"] is False:
        logger.warning("[%s %s] 技术面不可用（data_gap=%s）：两臂都会按中性处理，"
                       "该点的 agreement 不构成「校准段无影响」的证据",
                       code, day, row["tech_data_gap"] or "?")

    if dry_run:
        return row

    # 交替顺序：两版前缀完全相同，网关前缀缓存会让后一次偏快；固定「full 先」
    # 等于把缓存收益记到 compact 头上，凭空造出「compact 更快」。
    arms = [("full", full), ("compact", compact)]
    if index % 2 == 0:
        arms.reverse()

    results = {}
    for arm, prompt in arms:
        results[arm] = _call_llm(prompt, llm_cfg)

    for arm in ("full", "compact"):
        r = results[arm]
        row[f"action_{arm}"] = r["action"]
        row[f"conf_{arm}"] = r["conf"]
        row[f"latency_ms_{arm}"] = r["latency_ms"]
        row[f"model_{arm}"] = r["model"]

    af, ac = row["action_full"], row["action_compact"]
    row["agreement"] = None if (af is None or ac is None) else (af == ac)
    row["error"] = " | ".join(part for part in (
        f"full: {results['full']['error']}" if results["full"]["error"] else "",
        f"compact: {results['compact']['error']}" if results["compact"]["error"] else "",
    ) if part)
    return row


def _avg(values) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _pct(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def summarize(rows: list[dict]) -> dict:
    """算汇总。一致率只在「两臂都拿到决策」的点上算，均值只统计有值的字段。

    ``trivial`` 点（full 版没有校准段）和技术面不可用（``tech_evaluable is
    False``）的点的 agreement 都不构成「校准段无影响」的证据：前者两臂只差
    一句固定话术，后者两臂都被迫按中性处理。所以除了全部点的一致率，另报一份
    ``agreement_pct_usable``（只统计「有校准段 且 技术面可用 且 两臂都有决策」
    的点）—— 混在一起会系统性抬高「校准段没影响」的结论。
    """
    compared = [r for r in rows if r.get("agreement") is not None]
    same = sum(1 for r in compared if r["agreement"])
    nontrivial = [r for r in compared if not r.get("trivial")]
    same_nt = sum(1 for r in nontrivial if r["agreement"])
    usable = [r for r in nontrivial if r.get("tech_evaluable") is not False]
    same_usable = sum(1 for r in usable if r["agreement"])

    deltas = [r["chars_delta"] for r in rows if r.get("chars_full")]
    delta_pcts = [100.0 * r["chars_delta"] / r["chars_full"]
                  for r in rows if r.get("chars_full")]

    return {
        "n_points": len(rows),
        "n_compared": len(compared),
        "n_agree": same,
        "agreement_pct": _pct(same, len(compared)),
        "n_trivial": sum(1 for r in rows if r.get("trivial")),
        "n_compared_nontrivial": len(nontrivial),
        "agreement_pct_nontrivial": _pct(same_nt, len(nontrivial)),
        "n_no_data": sum(1 for r in rows if r.get("tech_evaluable") is False),
        "n_usable": len(usable),
        "agreement_pct_usable": _pct(same_usable, len(usable)),
        "avg_chars_full": _avg(r.get("chars_full") for r in rows),
        "avg_chars_compact": _avg(r.get("chars_compact") for r in rows),
        "avg_chars_delta": round(_avg(deltas), 1) if deltas else None,
        "avg_chars_delta_pct": round(sum(delta_pcts) / len(delta_pcts), 1) if delta_pcts else None,
        "avg_latency_ms_full": _avg(r.get("latency_ms_full") for r in rows),
        "avg_latency_ms_compact": _avg(r.get("latency_ms_compact") for r in rows),
        "avg_conf_full": _avg(r.get("conf_full") for r in rows),
        "avg_conf_compact": _avg(r.get("conf_compact") for r in rows),
        "avg_conf_delta": _conf_delta(rows),
        "n_errors": sum(1 for r in rows if r.get("error")),
    }


def _conf_delta(rows: list[dict]) -> float | None:
    """compact − full 的平均置信度差（只统计两臂都有 conf 的点，4 位小数）。

    这是「校准段是否压低了置信度」的直接读数：段里写着「confidence 必须如实
    反映历史水平」，如果它有效，compact 的置信度应当更高。
    """
    diffs = [r["conf_compact"] - r["conf_full"] for r in rows
             if r.get("conf_full") is not None and r.get("conf_compact") is not None]
    return round(sum(diffs) / len(diffs), 4) if diffs else None


# ── 用量记账旁路 ──────────────────────────────────────────────────────

def _tag_usage_scene(analyst_module):
    """给这次实验写进 ``token_usage`` 的 scene 加 ``ab_`` 前缀，返回还原函数。

    ``_invoke_quick_llm`` 内部会 ``_record_llm(..., "fast_quick", ...)``：N 个点
    直接混进生产用量，事后分不清哪几行是实验。实验真花了钱，不该不记 —— 所以
    只改 scene 名。签名一变（包装吃不下位置参数）就原样退回，不影响 A/B。

    包装是**进程级**的，所以必须还原：同进程里再跑生产分析、或测试模块之间串行
    执行时，残留的 ``ab_`` 前缀会把 ``fast_quick`` 记成 ``ab_fast_quick``（实测
    污染了 ``test_prompt_budget`` 的用量断言）。调用方必须放进 try/finally。
    """
    try:
        original = analyst_module._record_llm
        if getattr(original, "_ab_calibration_tagged", False):
            return lambda: None

        def _tagged(*args, **kwargs):
            if len(args) >= 3:
                args = (args[0], args[1], f"{USAGE_SCENE_PREFIX}{args[2]}", *args[3:])
            elif "scene" in kwargs:
                kwargs["scene"] = f"{USAGE_SCENE_PREFIX}{kwargs['scene']}"
            return original(*args, **kwargs)

        _tagged._ab_calibration_tagged = True  # type: ignore[attr-defined]
        _tagged._ab_calibration_original = original  # type: ignore[attr-defined]
        analyst_module._record_llm = _tagged

        def _restore() -> None:
            if getattr(analyst_module._record_llm,
                       "_ab_calibration_tagged", False):
                analyst_module._record_llm = original

        return _restore
    except Exception as e:  # pragma: no cover - 纯旁路
        logger.warning("token_usage 的 scene 打标失败，用量仍记为 fast_quick: %s", e)
        return lambda: None


# ── 输出 ──────────────────────────────────────────────────────────────

def _write_json(path, payload: dict) -> Path:
    p = Path(path)
    if p.parent and not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        # default=str：price / score 可能来自 pandas（numpy.float64 之类），
        # json 默认会 TypeError；明细是给人看的，转字符串比整份报告写不出去强。
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        f.write("\n")
    return p


def _fmt_arm(row: dict, arm: str) -> str:
    action = row.get(f"action_{arm}") or "-"
    conf = row.get(f"conf_{arm}")
    conf_text = "-" if conf is None else f"{conf:.2f}"
    return f"{action}/{conf_text}"


def _progress_line(row: dict) -> str:
    head = f"[{row['i']}] {row['code']} {row['date']} {row['instrument_type']}"
    if row.get("chars_full") is None:
        # 该点整体失败（构造 prompt 就炸了）：没有 chars 可报，只报错误。
        return f"{head} ERR {row.get('error') or '未知错误'}"
    if row.get("action_full") is None and row.get("action_compact") is None \
            and row.get("latency_ms_full") is None:
        # dry-run：只报 chars 与差值
        pct = (100.0 * row["chars_delta"] / row["chars_full"]
               if row.get("chars_full") else 0.0)
        return (f"{head} chars {row['chars_full']} -> {row['chars_compact']} "
                f"({row['chars_delta']:+d}, {pct:+.1f}%)"
                + (" [trivial: full 无校准段]" if row.get("trivial") else ""))
    same = row.get("agreement")
    same_text = "-" if same is None else ("same" if same else "DIFF")
    line = (f"{head} full={_fmt_arm(row, 'full')} "
            f"compact={_fmt_arm(row, 'compact')} {same_text} "
            f"chars {row['chars_full']} -> {row['chars_compact']} "
            f"({row['chars_delta']:+d}) "
            f"lat={row['latency_ms_full']}/{row['latency_ms_compact']}ms")
    if row.get("error"):
        line += f" ERR {row['error']}"
    return line


# ── CLI ───────────────────────────────────────────────────────────────

class _Parser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 变成异常，好让 ``main`` 返回 2 而不是退出。"""

    def error(self, message):  # noqa: D401 - argparse 钩子
        raise _CLIError(message)


def _build_parser() -> _Parser:
    p = _Parser(
        prog="ab_calibration",
        description="A/B 测量：快速分析 prompt 的「历史战绩校准」段是否影响模型决策。",
    )
    p.add_argument("--orders-json", required=True, metavar="PATH",
                   help='回测 orders 文件，形如 {"orders": [...]}；只取 action=买入')
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, metavar="N",
                   help=f"最多跑几个买入决策点（默认 {DEFAULT_LIMIT}，按买入过滤后截断）")
    p.add_argument("--dry-run", action="store_true",
                   help="只拼 prompt、只报两版 chars 与差值，不调模型")
    p.add_argument("--json", dest="json_path", metavar="PATH",
                   help="把明细（rows + summary）另存为 JSON")
    p.add_argument("--quiet", action="store_true",
                   help="关掉 stderr 的进度与汇总（stdout 的 JSON 行照旧）")
    return p


def _parse_args(argv) -> argparse.Namespace:
    ns = _build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    if ns.limit is None or ns.limit < 1:
        raise _CLIError(f"--limit 必须 >= 1，收到 {ns.limit}")
    return ns


def _collect_rows(rows: list[dict], points: list[dict], *, calibration: str,
                  llm_cfg, dry_run: bool, quiet: bool) -> int | None:
    """跑完所有决策点，结果追加进 ``rows``；PromptShapeError 时返回退出码 2。"""
    for idx, point in enumerate(points, 1):
        try:
            row = run_point(idx, point, calibration=calibration,
                            llm_cfg=llm_cfg, dry_run=dry_run)
        except PromptShapeError as e:
            # prompt 结构变了 = 这个工具的前提没了，继续跑只会得到假的 100%。
            print(f"[fatal] {point['code']} {point['date']}: {e}", file=sys.stderr)
            return 2
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:300]
            logger.error("[%s %s] 该点失败: %s", point["code"], point["date"], err)
            row = {"i": idx, "date": point["date"], "code": point["code"],
                   "name": point.get("name") or point["code"],
                   "instrument_type": None, "chars_full": None,
                   "chars_compact": None, "chars_delta": None,
                   "calibration_chars": len(calibration), "trivial": not calibration,
                   "tech_score": None, "tech_evaluable": None, "tech_data_gap": "",
                   "tech_error": "",
                   "order": "full_first" if idx % 2 == 1 else "compact_first",
                   "action_full": None, "action_compact": None,
                   "conf_full": None, "conf_compact": None,
                   "latency_ms_full": None, "latency_ms_compact": None,
                   "model_full": "", "model_compact": "",
                   "agreement": None, "error": err}
        rows.append(row)
        if not quiet:
            print(_progress_line(row), file=sys.stderr, flush=True)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    return None


def main(argv=None) -> int:
    _force_utf8_output()
    try:
        args = _parse_args(argv)
    except _CLIError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        print(_build_parser().format_usage().rstrip(), file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.ERROR if args.quiet else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s")

    try:
        repo_root = _bootstrap_repo_root()
    except RuntimeError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    try:
        points = load_orders(args.orders_json, args.limit)
    except OrdersError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    from backend.engine import analyst

    # 校准段是全站当前复盘统计，与决策点日期无关（signal_review 没有按日期
    # 回溯的接口）。所有点共用同一段文本 —— 被测的是「这段文字在不在」。
    calibration = analyst._review_calibration() or ""
    if not calibration:
        print("[warn] _review_calibration() 返回空串：full 版没有校准段，"
              "所有点都会标 trivial，agreement 不能当证据", file=sys.stderr)

    llm_cfg = None
    restore_usage = None
    if not args.dry_run:
        from backend.config import get_llm_config
        llm_cfg = get_llm_config()
        analyst._set_env(llm_cfg)   # 生产里紧挨着 _invoke_quick_llm 调，保持一致
        restore_usage = _tag_usage_scene(analyst)

    if not args.quiet:
        print(f"[info] repo={repo_root} orders={Path(args.orders_json).resolve()} "
              f"points={len(points)} dry_run={bool(args.dry_run)} "
              f"calibration_chars={len(calibration)}", file=sys.stderr)
        if not args.dry_run:
            print(f"[info] provider={llm_cfg.get('provider')} "
                  f"quick_model={llm_cfg.get('quick_model')}", file=sys.stderr)

    rows: list[dict] = []
    try:
        exit_code = _collect_rows(rows, points, calibration=calibration,
                                  llm_cfg=llm_cfg, dry_run=args.dry_run,
                                  quiet=args.quiet)
        if exit_code is not None:
            return exit_code
    finally:
        if restore_usage is not None:
            restore_usage()

    summary = summarize(rows)
    print(json.dumps(summary, ensure_ascii=False), flush=True)

    if not args.quiet:
        print(f"[summary] n={summary['n_points']} compared={summary['n_compared']} "
              f"agree={summary['n_agree']} ({summary['agreement_pct']}%) "
              f"chars {summary['avg_chars_full']}->{summary['avg_chars_compact']} "
              f"({summary['avg_chars_delta']}, {summary['avg_chars_delta_pct']}%) "
              f"lat={summary['avg_latency_ms_full']}/{summary['avg_latency_ms_compact']}ms "
              f"conf={summary['avg_conf_full']}->{summary['avg_conf_compact']} "
              f"delta={summary['avg_conf_delta']}",
              file=sys.stderr, flush=True)
        if summary["n_trivial"]:
            print(f"[warn] {summary['n_trivial']}/{summary['n_points']} 个点没有校准段"
                  f"（trivial），它们不构成「校准段无影响」的证据；"
                  f"去掉后的一致率 "
                  f"{summary['agreement_pct_nontrivial']}% "
                  f"(n={summary['n_compared_nontrivial']})",
                  file=sys.stderr, flush=True)
        if summary["n_no_data"]:
            print(f"[warn] {summary['n_no_data']}/{summary['n_points']} 个点技术面"
                  f"不可用（data_gap），两臂都被按中性处理，同样不算证据；"
                  f"可用点的一致率 {summary['agreement_pct_usable']}% "
                  f"(n={summary['n_usable']})", file=sys.stderr, flush=True)

    if args.json_path:
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "orders_json": str(Path(args.orders_json).resolve()),
            "limit": args.limit,
            "dry_run": bool(args.dry_run),
            "provider": (llm_cfg or {}).get("provider"),
            "quick_model": (llm_cfg or {}).get("quick_model"),
            "calibration_chars": len(calibration),
            "calibration_text": calibration,
            "compact_calibration": COMPACT_CALIBRATION,
            "rows": rows,
            "summary": summary,
        }
        try:
            written = _write_json(args.json_path, payload)
        except OSError as e:
            print(f"[fatal] 写不了 {args.json_path}: {e}", file=sys.stderr)
            return 2
        if not args.quiet:
            print(f"[info] 明细写入 {written}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
