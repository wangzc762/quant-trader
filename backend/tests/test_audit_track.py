"""``backend.scripts.audit_production`` 的「推荐留痕」接线测试。

只测这一行：台账读取（``load_track_state``）→ ``build_report`` 末尾的 ``track``
键 → ``format_report`` 的那一行。既有的四块体检、告警规则、退出码全部由
``test_audit_production.py`` 负责，这里只补三条新契约：

1. 没有 track 时，``build_report`` 的键与不传参数时**完全相同**（顺序也算），
   ``format_report`` 的输出与冻结基线逐字节相同；
2. 有 track 时新键挂在**最后**，文本多一行且 <= ``LINE_WIDTH``，``--json``
   不另开字段；
3. 留痕不产生告警、不改 rc（``collect_warnings`` 的结果与有没有 track 无关）。

台账一律写在临时目录里，不碰仓库的 ``data/recommendation_track.jsonl``。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from backend.scripts import audit_production as m

#: 一条构造的留痕总览：行数/最新日/两个周期，5 日的均值超额是 ``+0.95pp``。
TRACK = {
    "rows": 4440,
    "latest_day": "2026-11-18",
    "horizons": {
        1: {
            "n": 4300,
            "mean_ret": 0.21,
            "mean_excess": -0.08,
            "median_excess": -0.11,
            "win_rate_excess": 0.47,
        },
        5: {
            "n": 972,
            "mean_ret": 1.42,
            "mean_excess": 0.9523,
            "median_excess": 0.61,
            "win_rate_excess": 0.55,
        },
    },
}

#: 手写的固定 report：不含任何「今天」类字段，冻结出来的文本不会被时钟带偏。
FIXED_REPORT = {
    "bars": {"newest": "2026-11-18", "codes": 5200, "fresh_days": 0, "stale": False},
    "screening": {
        "days": 30,
        "with_regime": 17,
        "last_date": "2026-11-18",
        "regime_counts": {"进攻": 2, "中性": 5, "防御": 10, "未知": 0},
        "executable_now": 0,
        "executable_affordability_only": 0,
        "executable_defense_etf": 0,
        "per_day": [],
    },
    "account": {
        "total_investment": 10000.0,
        "available_cash": 1179.0,
        "total_current_value": 0.0,
        "holdings": 0,
    },
    "regime": {
        "regime": "防御",
        "allow_buy": False,
        "close": 3900.0,
        "ma20": 3950.0,
        "ma60": 4000.0,
        "drawdown_pct": 12.5,
    },
    "budget": 235.8,
    "warnings": [],
}

#: 没有 ``track`` 键时的整份文本输出（逐字节基线：留痕接线不许动它一个字）。
FIXED_TEXT = """\
======================================================================
生产体检报告
======================================================================
日线      最新 2026-11-18  新鲜度 0 天  覆盖 5200 只  正常
筛选      最近 30 天  有档位 17 天  最新 2026-11-18
档位分布  进攻 2  中性 5  防御 10  未知 0
可执行    现状 0 天  只看买得起 0 天  防御放宽宽基 0 天
账户      净投入 10000.00 元  可用 1179.00 元  市值 0.00 元  持仓 0 只
大盘      防御  allow_buy=False  收盘 3900.00  MA20 3950.00  MA60 4000.00  回撤 12.50%
单笔预算  235.80 元
----------------------------------------------------------------------
告警      无
----------------------------------------------------------------------
每日明细（末尾三列是 0/1 标记，逐日求和 = 上面的「天」数）
日期        档位  候选  买得起  过线  宽基  现状  只看钱  防御放宽"""


def _row(day, code, horizon, *, ret_pct=None, excess_pct=None):
    """一行台账（``TRACK_KEYS`` 全给齐，未到期的收益留 ``None``）。"""
    return {
        "day": day,
        "code": code,
        "name": f"票{code}",
        "instrument_type": "stock",
        "rank": 1,
        "tech_score": 66.0,
        "score": 0.66,
        "can_buy": True,
        "qty": 100,
        "price": 10.0,
        "horizon": horizon,
        "ret_pct": ret_pct,
        "bench_ret_pct": None,
        "excess_pct": excess_pct,
    }


def _write_track(directory, rows):
    path = os.path.join(directory, "recommendation_track.jsonl")
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def _report_kwargs(**overrides):
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-18",
        "bars_codes": 5200,
        "account": {
            "total_investment": 10000.0,
            "available_cash": 1179.0,
            "total_current_value": 0.0,
        },
        "holdings": [],
        "regime": {
            "regime": "防御",
            "allow_buy": False,
            "close": 3900.0,
            "ma20": 3950.0,
            "ma60": 4000.0,
            "drawdown_pct": 12.5,
        },
        "today": "2026-11-18",
        "budget": 235.8,
    }
    kwargs.update(overrides)
    return kwargs


class _OfflineImport:
    """替身 ``importlib``：任何 import 都失败（净值取数 → 一条确定性告警）。"""

    @staticmethod
    def import_module(name, *args, **kwargs):
        raise ImportError(name)


def _run_main(argv, *, track):
    """跑一次 ``main``：四个取数打桩，离线 import，留痕用给定返回值。"""
    if isinstance(track, Exception):
        track_stub = mock.Mock(side_effect=track)
    else:
        track_stub = mock.Mock(return_value=track)
    stubs = {
        "load_screening_docs": mock.Mock(return_value=[]),
        "load_bars_state": mock.Mock(return_value=("2026-11-18", 5200)),
        "load_account_state": mock.Mock(
            return_value=({"total_investment": 10000.0,
                            "available_cash": 1179.0,
                            "total_current_value": 0.0}, [])),
        "load_regime": mock.Mock(return_value={"regime": "防御", "allow_buy": False}),
        "load_equity_trading_dates": mock.Mock(return_value=None),
        "load_track_state": track_stub,
        "importlib": _OfflineImport(),
    }
    out = io.StringIO()
    with mock.patch.multiple(m, **stubs), redirect_stdout(out):
        rc = m.main(argv)
    return rc, out.getvalue()


class AuditTrackLoadState(unittest.TestCase):
    """``load_track_state``：正常读回 / 读不到一律 ``None``。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def test_reads_rows_latest_day_and_horizons(self):
        path = _write_track(self.dir, [
            # 同一主键的旧版本在前：读回来只算最后一次写的（2.0 / +1.0），
            # 台账是「最终版本」而不是历史每一版。
            _row("2026-11-14", "600001", 5, ret_pct=9.9, excess_pct=9.9),
            _row("2026-11-14", "600001", 5, ret_pct=2.0, excess_pct=1.0),
            _row("2026-11-17", "600002", 5, ret_pct=0.5, excess_pct=-0.2),
            _row("2026-11-18", "600003", 1),        # 未到期：进周期，不进样本
        ])
        state = m.load_track_state(path)
        self.assertIsInstance(state, dict)
        self.assertEqual(state["rows"], 3)
        self.assertEqual(state["latest_day"], "2026-11-18")
        self.assertEqual(sorted(state["horizons"]), [1, 5])

        five = state["horizons"][5]
        self.assertEqual(five["n"], 2)
        self.assertAlmostEqual(five["mean_ret"], 1.25)
        self.assertAlmostEqual(five["mean_excess"], 0.4)
        self.assertAlmostEqual(five["median_excess"], 0.4)
        self.assertAlmostEqual(five["win_rate_excess"], 0.5)

        one = state["horizons"][1]
        self.assertEqual(one["n"], 0)
        self.assertIsNone(one["mean_ret"])
        self.assertIsNone(one["mean_excess"])

    def test_horizons_only_keep_the_five_summary_keys(self):
        path = _write_track(self.dir, [
            _row("2026-11-18", "600001", 5, ret_pct=1.0, excess_pct=0.5),
        ])
        state = m.load_track_state(path)
        cell = state["horizons"][5]
        self.assertEqual(set(cell), set(m.TRACK_CELL_KEYS))
        # summarize() 还给中位数收益率/胜率/样本标记，报表这一行不需要。
        for extra in ("median_ret", "win_rate", "sample", "code", "day"):
            self.assertNotIn(extra, cell)

    def test_absent_summary_fields_are_skipped_not_zero_filled(self):
        path = _write_track(self.dir, [
            _row("2026-11-18", "600001", 5, ret_pct=1.0, excess_pct=0.5),
        ])
        # 现在的 summarize() 五字段给齐；这里模拟「将来少给」，确认是跳过而不是补 0。
        with mock.patch("backend.engine.recommendation_track.summarize",
                        return_value={"horizons": [5],
                                      5: {"n": 1, "mean_excess": 0.5}}):
            state = m.load_track_state(path)
        self.assertEqual(state["horizons"], {5: {"n": 1, "mean_excess": 0.5}})

    def test_missing_file_returns_none(self):
        self.assertIsNone(m.load_track_state(os.path.join(self.dir, "nope.jsonl")))

    def test_empty_file_returns_none(self):
        path = os.path.join(self.dir, "empty.jsonl")
        with open(path, "w", encoding="utf-8"):
            pass
        self.assertIsNone(m.load_track_state(path))

    def test_blank_lines_only_return_none(self):
        path = os.path.join(self.dir, "blank.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n\n")
        self.assertIsNone(m.load_track_state(path))

    def test_bad_json_lines_do_not_sink_good_rows(self):
        path = os.path.join(self.dir, "mixed.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("{not json\n")
            handle.write(json.dumps(_row("2026-11-18", "600001", 5,
                                         ret_pct=1.0, excess_pct=0.5)) + "\n")
        state = m.load_track_state(path)
        self.assertEqual(state["rows"], 1)
        self.assertEqual(state["horizons"][5]["n"], 1)

    def test_engine_exception_returns_none(self):
        with mock.patch("backend.engine.recommendation_track.load_track",
                        side_effect=RuntimeError("boom")):
            self.assertIsNone(m.load_track_state(os.path.join(self.dir, "x.jsonl")))

    def test_summarize_exception_returns_none(self):
        path = _write_track(self.dir, [
            _row("2026-11-18", "600001", 5, ret_pct=1.0, excess_pct=0.5),
        ])
        with mock.patch("backend.engine.recommendation_track.summarize",
                        side_effect=ValueError("boom")):
            self.assertIsNone(m.load_track_state(path))

    def test_bad_path_type_returns_none(self):
        self.assertIsNone(m.load_track_state(object()))

    def test_default_path_is_repo_relative(self):
        default = m._default_track_path()
        self.assertTrue(os.path.isabs(default))
        # 默认路径拼的是仓库根，不是进程 cwd（调度可能从任意目录拉起）。
        self.assertEqual(os.path.normpath(default),
                         os.path.join(m._REPO_ROOT, "data",
                                      "recommendation_track.jsonl"))
        self.assertEqual(m.TRACK_DEFAULT_PATH, "data/recommendation_track.jsonl")

    def test_default_path_used_when_argument_omitted(self):
        with mock.patch.object(m, "_default_track_path",
                               return_value=os.path.join(self.dir, "none.jsonl")):
            self.assertIsNone(m.load_track_state())


class AuditTrackBuildReport(unittest.TestCase):
    """``build_report(track=...)``：没有就一个键都不加，有就挂在最后。"""

    def test_none_matches_omitted_exactly(self):
        without = m.build_report(**_report_kwargs())
        explicit_none = m.build_report(**_report_kwargs(), track=None)
        self.assertEqual(list(without), list(explicit_none))   # 键序是契约
        self.assertEqual(without, explicit_none)               # 值也逐键相同
        self.assertNotIn("track", without)
        self.assertNotIn("track", explicit_none)

    def test_track_key_is_last_and_not_copied(self):
        report = m.build_report(**_report_kwargs(), track=TRACK)
        keys = list(report)
        self.assertEqual(keys[-1], "track")
        self.assertIs(report["track"], TRACK)
        baseline = list(m.build_report(**_report_kwargs()))
        self.assertEqual(keys[:-1], baseline)

    def test_six_contract_keys_keep_their_order(self):
        report = m.build_report(**_report_kwargs(), track=TRACK)
        self.assertEqual(list(report)[:6],
                         ["bars", "screening", "account", "regime",
                          "budget", "warnings"])

    def test_non_mapping_track_is_ignored(self):
        for junk in ("x", 3, ["x"]):
            report = m.build_report(**_report_kwargs(), track=junk)
            self.assertNotIn("track", report)


class AuditTrackFormat(unittest.TestCase):
    """``format_report``：有留痕多一行，没有则逐字节等于冻结基线。"""

    def test_without_track_is_byte_identical(self):
        self.assertEqual(m.format_report(dict(FIXED_REPORT)), FIXED_TEXT)
        self.assertNotIn("留痕", FIXED_TEXT)

    def test_with_track_inserts_one_line_before_the_divider(self):
        track_line = m._track_line({"track": TRACK})
        self.assertEqual(
            track_line,
            "留痕：4440 行｜最新 2026-11-18｜5 日超额 +0.95pp（n=972）")
        expected = FIXED_TEXT.split("\n")
        # 第一条分隔线就是「单笔预算 / 为什么没买」之后那条。
        index = expected.index("-" * 70)
        expected.insert(index, track_line)
        rendered = m.format_report(dict(FIXED_REPORT, track=TRACK))
        self.assertEqual(rendered, "\n".join(expected))
        self.assertEqual(rendered.count("留痕："), 1)

    def test_line_width_holds(self):
        rendered = m.format_report(dict(FIXED_REPORT, track=TRACK))
        self.assertLessEqual(max(len(line) for line in rendered.split("\n")),
                             m.LINE_WIDTH)

    def test_non_mapping_track_renders_nothing(self):
        for junk in ("x", 3, ["x"], None):
            rendered = m.format_report(dict(FIXED_REPORT, track=junk))
            self.assertEqual(rendered, FIXED_TEXT)

    def test_missing_numbers_show_na(self):
        line = m._track_line({"track": {"rows": 3}})
        self.assertEqual(line, "留痕：3 行｜最新 n/a｜5 日超额 n/a（n=n/a）")
        self.assertNotIn("+", line)

    def test_other_horizon_is_labelled(self):
        line = m._track_line({"track": {
            "rows": 7, "latest_day": "2026-01-02",
            "horizons": {"20": {"n": 4, "mean_excess": 0.0}},
        }})
        self.assertEqual(line, "留痕：7 行｜最新 2026-01-02｜20 日超额 0.00pp（n=4）")

    def test_negative_excess_keeps_its_sign(self):
        line = m._track_line({"track": {
            "rows": 10, "latest_day": "2026-01-02",
            "horizons": {5: {"n": 2, "mean_excess": -1.234}},
        }})
        self.assertIn("5 日超额 -1.23pp（n=2）", line)

    def test_public_track_line_keeps_the_private_alias(self):
        # 日报复用公开名；老调用方仍走 _track_line，两者必须是同一个函数。
        self.assertTrue(callable(m.track_line))
        self.assertIs(m._track_line, m.track_line)

    def test_public_track_line_returns_empty_without_useful_track(self):
        for report in ({}, {"track": None}, {"track": "x"}):
            self.assertEqual(m.track_line(report), "")


class AuditTrackWarnings(unittest.TestCase):
    """留痕只读：不新增告警、不改 rc、``--json`` 不另开字段。"""

    def test_collect_warnings_ignores_track(self):
        without = m.build_report(**_report_kwargs())
        with_track = m.build_report(**_report_kwargs(), track=TRACK)
        self.assertEqual(m.collect_warnings(report=without),
                         m.collect_warnings(report=with_track))
        self.assertEqual(without["warnings"], with_track["warnings"])

    def test_main_json_rc_unchanged_and_track_rides_along(self):
        rc_none, out_none = _run_main(["--json", "--no-shadow"], track=None)
        rc_track, out_track = _run_main(["--json", "--no-shadow"], track=TRACK)
        self.assertEqual(rc_none, rc_track)
        payload_none = json.loads(out_none)
        payload_track = json.loads(out_track)
        self.assertNotIn("track", payload_none)
        # JSON 里 horizons 的 int 键会变成字符串（引擎展示层两种都认）。
        self.assertEqual(payload_track["track"]["rows"], 4440)
        self.assertEqual(payload_track["track"]["latest_day"], "2026-11-18")
        self.assertEqual(payload_track["track"]["horizons"]["5"],
                         {"n": 972, "mean_ret": 1.42, "mean_excess": 0.9523,
                          "median_excess": 0.61, "win_rate_excess": 0.55})
        self.assertEqual(payload_none["warnings"], payload_track["warnings"])
        # 除 track 外键集合完全一致：没有为留痕另开字段。
        self.assertEqual(set(payload_track) - {"track"}, set(payload_none))

    def test_main_text_gains_exactly_one_line(self):
        _, out_none = _run_main(["--no-shadow"], track=None)
        _, out_track = _run_main(["--no-shadow"], track=TRACK)
        self.assertEqual(out_none.count("留痕："), 0)
        self.assertEqual(out_track.count("留痕："), 1)
        track_line = m._track_line({"track": TRACK})
        # 把那一行（连同换行）摘掉，剩下的必须与没有留痕时逐字节相同。
        self.assertEqual(out_track.replace(track_line + "\n", "", 1), out_none)
        self.assertIn("留痕：4440 行｜最新 2026-11-18"
                      "｜5 日超额 +0.95pp（n=972）", out_track)

    def test_main_track_failure_is_silent(self):
        rc_ok, out_ok = _run_main(["--json", "--no-shadow"], track=None)
        rc_bad, out_bad = _run_main(["--json", "--no-shadow"],
                                    track=RuntimeError("boom"))
        self.assertEqual(rc_bad, rc_ok)
        self.assertNotIn("track", json.loads(out_bad))
        self.assertEqual(json.loads(out_bad)["warnings"],
                         json.loads(out_ok)["warnings"])


if __name__ == "__main__":
    unittest.main()
