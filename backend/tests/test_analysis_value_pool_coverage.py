# -*- coding: utf-8 -*-
"""``analysis_value --bench pool``：未配平原因拆分 + ``--bench-bars`` 的契约测试。

本文件按 lead 给的契约**先写**（实现由另一路并行落地）：

* 未配平拆成两个原因：``out_of_range``（信号日之后不足 horizon 个交易日，
  持有期还没走完）与 ``no_pool``（当天没有池子均值：文档缺失 / 可用候选 <
  ``MIN_POOL_SIZE``）。二者都是「该信号所有 horizon 都配不上」的子集，
  且必须满足 ``pool_out_of_range + pool_no_pool == pool_unmatched``。
* ``--bench-bars {frozen,live}``（默认 ``frozen``）只影响「池内基准」的取数
  集合：``live`` 用 ``daily_bars``；``--bench index`` 时该参数被忽略、不告警。
* 文本：``配平：18/49（未到期 30｜池子缺失 1）``；某项为 0 不写该项；两项都
  为 0 时退回 ``配平：18/49``（无括号）。单行显示宽度 <= ``LINE_WIDTH``。
* JSON：``pool_unmatched`` 之后追加 ``pool_out_of_range`` / ``pool_no_pool`` /
  ``bench_bars``，``bench`` 仍是最后一个键。

全部用假 signals + 假 K 线 + 假筛选文档，不连 Mongo、不读真实 K 线。
类名统一 ``AnalysisValuePoolCoverage`` 前缀（``test_suite_integrity`` 要求
TestCase 类名全仓库唯一）。
"""
from __future__ import annotations

import io
import json
import unittest
from collections import OrderedDict
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.engine.recommendation_track import _display_width
from backend.scripts import analysis_value as av

# 2026-03-02（周一）起 8 个交易日：horizon=5 时下标 0/1/2 的出口仍在日历内，
# 下标 3 及之后的出口越界。日期写死，手算可复核，不依赖系统日期。
CALENDAR = (
    "2026-03-02",
    "2026-03-03",
    "2026-03-04",
    "2026-03-05",
    "2026-03-06",
    "2026-03-09",
    "2026-03-10",
    "2026-03-11",
)
SHORT_CALENDAR = CALENDAR[:3]
DAY0 = CALENDAR[0]
HORIZON = 5
POOL_CODES = ("P1", "P2", "P3", "P4", "P5")
INDEX = av.DEFAULT_BENCHMARK
SIGNAL_CODE = "AAA"


def _record(day, code, action="买入", confidence=0.5):
    return {
        "day": day,
        "stock_code": code,
        "action": action,
        "confidence": confidence,
    }


def _documents(day, codes=POOL_CODES):
    """一份筛选文档：``{"date": day, "candidates": [{"code": ...}]}``。"""
    return {"date": day, "candidates": [{"code": code} for code in codes]}


def _market(calendar=CALENDAR, pool_pct=1.0, signal_price=100.0):
    """``code -> (dates, closes)`` 的假取数器。

    指数与信号票在每个方案里都一样；5 只候选在信号日入场、第 ``HORIZON`` 个
    交易日收盘（日历够长时才有）赚 ``pool_pct`` 个百分点。
    """
    dates = list(calendar)
    count = len(dates)
    table = {
        INDEX: (dates[:], [3000.0] * count),
        SIGNAL_CODE: (dates[:], [signal_price] * count),
    }
    for code in POOL_CODES:
        closes = [100.0] * count
        if count > HORIZON:
            closes[HORIZON] = 100.0 * (1.0 + pool_pct / 100.0)
        table[code] = (dates[:], closes)

    def series_for(code):
        return table.get(str(code))

    return series_for


def _documents_for(days):
    return [_documents(day) for day in days]


def _run(argv, signals, series_for=None, documents=()):
    """跑 ``main``：signals / K 线 / 筛选文档全部注入，不碰真实数据源。"""
    from backend.scripts import recommendation_review

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(
        recommendation_review, "load_documents", return_value=list(documents)
    ) as loader:
        with redirect_stdout(out), redirect_stderr(err):
            code = av.main(
                argv,
                signals_loader=lambda since=None: list(signals),
                # 兼容实现按集合名取数：默认 / frozen 只会不传或传 frozen 名字。
                series_for_factory=lambda collection=None: series_for,
            )
    return code, out.getvalue(), err.getvalue(), loader


def _json(argv, signals, series_for=None, documents=()):
    code, out, err, loader = _run(argv, signals, series_for, documents)
    if code != 0:
        raise AssertionError(f"main 返回 {code}，stderr={err!r}")
    return json.loads(out, object_pairs_hook=OrderedDict), err, loader


def _match_lines(text):
    return [line for line in text.splitlines() if line.startswith("配平：")]


def _excess_mean(payload, action="买入"):
    section = payload["horizons"][0]
    rows = {row["action"]: row for row in section["excess"]["rows"]}
    return rows[action]["mean"]


class _Frame:
    """``bar_store.load_bars`` 的最小 DataFrame 替身（``_series_pair`` 只认 get）。"""

    def __init__(self, dates, closes):
        self._dates = list(dates)
        self._closes = list(closes)

    def get(self, key):
        if key == "date":
            return list(self._dates)
        if key == "close":
            return list(self._closes)
        return None


def _bar_table(calendar, pool_pct):
    """一份「集合」里的 K 线：指数 / 信号票相同，候选收益由 ``pool_pct`` 决定。"""
    dates = list(calendar)
    count = len(dates)
    table = {
        INDEX: (dates[:], [3000.0] * count),
        SIGNAL_CODE: (dates[:], [100.0] * count),
    }
    for code in POOL_CODES:
        closes = [100.0] * count
        closes[HORIZON] = 100.0 * (1.0 + pool_pct / 100.0)
        table[code] = (dates[:], closes)
    return table


def _run_with_bar_store(argv, signals, documents, tables):
    """不注入 factory，直接替换 ``bar_store.load_bars``，记录每次取数的集合名。"""
    from backend.engine import bar_store
    from backend.scripts import recommendation_review

    loads = []

    def fake_load(code, start=None, end=None):
        collection = bar_store.COLL
        key = str(code).strip()
        loads.append((collection, key))
        item = tables.get(collection, {}).get(key)
        return None if item is None else _Frame(*item)

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(bar_store, "load_bars", side_effect=fake_load), \
            mock.patch.object(
                recommendation_review, "load_documents", return_value=list(documents)
            ):
        with redirect_stdout(out), redirect_stderr(err):
            code = av.main(
                argv,
                signals_loader=lambda since=None: list(signals),
            )
    return code, out.getvalue(), err.getvalue(), loads


class AnalysisValuePoolCoverageBreakdownTest(unittest.TestCase):
    """``pool_out_of_range`` / ``pool_no_pool`` 的计数与不变量。"""

    def test_every_signal_out_of_range_is_counted_unexpired(self):
        """全部信号都因持有期越界而配不上 → 只记 out_of_range，no_pool 为 0。

        日历只有 3 天、horizon=5，任何信号日之后都不足 5 个交易日。筛选文档
        故意照常给足 5 只候选（只是出口日不在日历里），这样 ``no_pool`` 的
        「文档缺失 / 候选不足」两条都不成立，原因只可能是 out_of_range。
        """
        signals = [_record(day, SIGNAL_CODE) for day in SHORT_CALENDAR]
        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(SHORT_CALENDAR),
            _documents_for(SHORT_CALENDAR),
        )

        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["pool_unmatched"], 3)
        self.assertEqual(payload["pool_out_of_range"], 3)
        self.assertEqual(payload["pool_no_pool"], 0)

    def test_every_signal_without_pool_is_counted_missing(self):
        """全部信号的持有期都走完了，只是当天没有池子 → 反向：no_pool=3。"""
        signals = [_record(day, SIGNAL_CODE) for day in CALENDAR[:3]]
        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents=[],
        )

        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["pool_unmatched"], 3)
        self.assertEqual(payload["pool_out_of_range"], 0)
        self.assertEqual(payload["pool_no_pool"], 3)

    def test_mixed_unmatched_signals_split_by_reason(self):
        """3 条越界 + 2 条无池 + 1 条配平 → 两键分别 3 / 2，文本带两段。

        越界的三天也放了 5 只候选文档（出口日越界，算不出收益），确保它们不会
        被误记成「文档缺失」；无池的两天则一份文档都不给。
        """
        signals = [_record(day, SIGNAL_CODE) for day in CALENDAR[:6]]
        documents = [_documents(DAY0)] + _documents_for(CALENDAR[3:6])
        code, out, err, _ = _run(
            ["--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents,
        )
        self.assertEqual(code, 0, err)

        self.assertEqual(
            _match_lines(out), ["配平：1/6（未到期 3｜池子缺失 2）"]
        )
        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents,
        )
        self.assertEqual(payload["rows"], 6)
        self.assertEqual(payload["pool_unmatched"], 5)
        self.assertEqual(payload["pool_out_of_range"], 3)
        self.assertEqual(payload["pool_no_pool"], 2)

    def test_reason_counts_sum_to_pool_unmatched(self):
        """不变量：两个原因之和恒等于 ``pool_unmatched``（三套夹具逐一验）。"""
        cases = (
            (
                "all-out",
                SHORT_CALENDAR,
                [_record(day, SIGNAL_CODE) for day in SHORT_CALENDAR],
                _documents_for(SHORT_CALENDAR),
            ),
            (
                "all-no-pool",
                CALENDAR,
                [_record(day, SIGNAL_CODE) for day in CALENDAR[:3]],
                [],
            ),
            (
                "mixed",
                CALENDAR,
                [_record(day, SIGNAL_CODE) for day in CALENDAR[:6]],
                [_documents(DAY0)] + _documents_for(CALENDAR[3:6]),
            ),
        )
        for name, calendar, signals, documents in cases:
            with self.subTest(case=name):
                payload, _, _ = _json(
                    ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
                    signals,
                    _market(calendar),
                    documents,
                )
                self.assertEqual(
                    payload["pool_out_of_range"] + payload["pool_no_pool"],
                    payload["pool_unmatched"],
                )

    def test_no_unmatched_signals_has_zero_reasons(self):
        """全部配平 → 两键都是 0，文本退回无括号的 ``配平：1/1``。"""
        signals = [_record(DAY0, SIGNAL_CODE)]
        code, out, err, _ = _run(
            ["--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            [_documents(DAY0)],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(_match_lines(out), ["配平：1/1"])

        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            [_documents(DAY0)],
        )
        self.assertEqual(payload["pool_unmatched"], 0)
        self.assertEqual(payload["pool_out_of_range"], 0)
        self.assertEqual(payload["pool_no_pool"], 0)

    def test_pool_json_appends_reason_keys_before_bench(self):
        """JSON 键序：pool_unmatched → 两个原因 → bench_bars → bench（最后）。"""
        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            [_record(DAY0, SIGNAL_CODE)],
            _market(),
            [_documents(DAY0)],
        )
        self.assertEqual(
            list(payload)[-5:],
            [
                "pool_unmatched",
                "pool_out_of_range",
                "pool_no_pool",
                "bench_bars",
                "bench",
            ],
        )
        self.assertEqual(payload["bench"], "pool")
        self.assertEqual(payload["bench_bars"], "frozen")

    def test_empty_signal_payload_keeps_reason_keys(self):
        """没有信号时 JSON 形状不变：三个新键仍在，bench 仍是最后一个。"""
        payload, _, _ = _json(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            [],
            None,
            documents=[],
        )
        self.assertEqual(
            list(payload)[-5:],
            [
                "pool_unmatched",
                "pool_out_of_range",
                "pool_no_pool",
                "bench_bars",
                "bench",
            ],
        )
        self.assertEqual(payload["pool_unmatched"], 0)
        self.assertEqual(payload["pool_out_of_range"], 0)
        self.assertEqual(payload["pool_no_pool"], 0)
        self.assertEqual(payload["bench_bars"], "frozen")
        self.assertEqual(payload["bench"], "pool")


class AnalysisValuePoolCoverageTextTest(unittest.TestCase):
    """文本形态与行宽。"""

    def test_mixed_reasons_text_is_exact(self):
        """两段都 >0 时用全角括号 + ``｜``，文案与契约逐字一致。"""
        signals = [_record(day, SIGNAL_CODE) for day in CALENDAR[:6]]
        documents = [_documents(DAY0)] + _documents_for(CALENDAR[3:6])
        code, out, err, _ = _run(
            ["--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            _match_lines(out), ["配平：1/6（未到期 3｜池子缺失 2）"]
        )
        # 配平行出现在池子口径说明之后、指数基准行之前。
        lines = out.splitlines()
        pool_at = lines.index(av.BENCH_POOL_LINE)
        match_at = lines.index("配平：1/6（未到期 3｜池子缺失 2）")
        bench_at = next(
            index for index, line in enumerate(lines)
            if line.startswith(f"基准 {INDEX}：")
        )
        self.assertLess(pool_at, match_at)
        self.assertLess(match_at, bench_at)

    def test_pool_report_lines_fit_line_width(self):
        """带两段原因的文本，每一行显示宽度都 <= ``LINE_WIDTH``（100）。"""
        signals = [_record(day, SIGNAL_CODE) for day in CALENDAR[:6]]
        documents = [_documents(DAY0)] + _documents_for(CALENDAR[3:6])
        code, out, err, _ = _run(
            ["--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents,
        )
        self.assertEqual(code, 0, err)
        too_wide = [
            (line, _display_width(line))
            for line in out.splitlines()
            if _display_width(line) > av.LINE_WIDTH
        ]
        self.assertEqual(too_wide, [])
        match = _match_lines(out)[0]
        self.assertLessEqual(_display_width(match), av.LINE_WIDTH)


class AnalysisValuePoolCoverageBarsTest(unittest.TestCase):
    """``--bench-bars``：默认 frozen、live 读 daily_bars、index 模式忽略。"""

    def test_parser_defaults_bench_bars_to_frozen(self):
        parser = av.build_parser()
        self.assertEqual(parser.parse_args([]).bench_bars, "frozen")
        self.assertEqual(
            parser.parse_args(["--bench-bars", "live"]).bench_bars, "live"
        )
        with redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            parser.parse_args(["--bench-bars", "nope"])
        self.assertEqual(caught.exception.code, 2)

    def test_default_bench_bars_equals_explicit_frozen(self):
        """不传 ``--bench-bars`` 与显式 ``frozen`` 输出逐字节一致。"""
        signals = [_record(DAY0, SIGNAL_CODE)]
        documents = [_documents(DAY0)]
        base = _run(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            _market(),
            documents,
        )
        frozen = _run(
            [
                "--json",
                "--bench",
                "pool",
                "--horizons",
                str(HORIZON),
                "--bench-bars",
                "frozen",
            ],
            signals,
            _market(),
            documents,
        )
        self.assertEqual(base[0], 0, base[2])
        self.assertEqual(frozen[0], 0, frozen[2])
        self.assertEqual(base[1], frozen[1])
        self.assertEqual(base[2], frozen[2])
        payload = json.loads(base[1], object_pairs_hook=OrderedDict)
        self.assertEqual(payload["bench_bars"], "frozen")

    def test_live_bench_bars_reads_daily_bars(self):
        """``live`` 的池内候选从 ``daily_bars`` 取；默认仍走 frozen。

        两个集合里指数与信号票完全相同、只有 5 只候选的收益不同（frozen +1%、
        live +9%），所以超额从 −1.0 变成 −9.0，能证明实际参与计算的是 live
        那份数据，而不是只看参数名。
        """
        signals = [_record(DAY0, SIGNAL_CODE)]
        documents = [_documents(DAY0)]
        tables = {
            "daily_bars_frozen": _bar_table(CALENDAR, 1.0),
            "daily_bars": _bar_table(CALENDAR, 9.0),
        }

        code, out, err, loads = _run_with_bar_store(
            [
                "--json",
                "--bench",
                "pool",
                "--horizons",
                str(HORIZON),
                "--bench-bars",
                "live",
            ],
            signals,
            documents,
            tables,
        )
        self.assertEqual(code, 0, err)
        live = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(live["bench_bars"], "live")
        self.assertEqual(live["pool_unmatched"], 0)
        self.assertAlmostEqual(_excess_mean(live), -9.0, places=6)
        self.assertTrue(
            any(collection == "daily_bars" and code in POOL_CODES
                for collection, code in loads),
            f"live 模式的候选没有从 daily_bars 取数：{loads!r}",
        )

        code, out, err, loads = _run_with_bar_store(
            ["--json", "--bench", "pool", "--horizons", str(HORIZON)],
            signals,
            documents,
            tables,
        )
        self.assertEqual(code, 0, err)
        frozen = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(frozen["bench_bars"], "frozen")
        self.assertAlmostEqual(_excess_mean(frozen), -1.0, places=6)
        self.assertFalse(
            any(collection == "daily_bars" and code in POOL_CODES
                for collection, code in loads),
            f"默认 frozen 不该读 daily_bars：{loads!r}",
        )

    def test_index_mode_ignores_bench_bars(self):
        """``--bench index`` 下加 ``--bench-bars live``：输出不变、stderr 为空。

        同时把 ``make_series_for`` 钉成「一调用就炸」，确保 index 模式不会因为
        这个参数偷偷去建 live 取数器。
        """
        signals = [_record(DAY0, SIGNAL_CODE)]
        series_for = _market()
        arguments = ["--horizons", str(HORIZON), "--bench", "index"]

        base = _run(arguments, signals, series_for, documents=[])
        with mock.patch.object(
            av,
            "make_series_for",
            side_effect=AssertionError("index 模式不该按集合名取数"),
        ):
            live = _run(
                [*arguments, "--bench-bars", "live"],
                signals,
                series_for,
                documents=[],
            )

        self.assertEqual(base[0], 0, base[2])
        self.assertEqual(live[0], 0, live[2])
        self.assertEqual(base[1], live[1])
        self.assertEqual(base[2], "")
        self.assertEqual(live[2], "")

        # JSON 形态同样不受影响：不出现 bench_bars，键序仍是旧 payload。
        json_arguments = [*arguments, "--json", "--bench-bars", "live"]
        code, out, err, _ = _run(json_arguments, signals, series_for, documents=[])
        self.assertEqual(code, 0, err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("bench_bars", payload)


if __name__ == "__main__":
    unittest.main()
