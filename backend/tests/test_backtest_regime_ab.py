"""`backend.scripts.backtest_regime_ab` 的单元测试：只验契约，不跑真回测。

真回测要读 Mongo/K 线、跑四个窗口，单测既慢又依赖生产数据；这里按仓库既有
做法 patch 掉 `BacktestEngine`，让 `run()` 返回构造好的 metrics，专注验证脚本
自己的责任：
  - 两窗口 × 两模式是否产出 4 条固定字段的 JSON 行、stdout 是否同步、
    汇总是否以 `DONE 4` 收尾；
  - 单个窗口抛异常时是否只坏一条、其余照跑、退出码仍为 0、汇总里有失败数；
  - 未知窗口 / 代码文件不存在是否在跑回测之前就以非 0 退出，且 stderr 说清原因；
  - `max_drawdown` 回落、`market_regime` 缺失记 None 这些引擎兼容分支。

测试用 `tempfile.mkdtemp` 隔离产物，`redirect_stdout/redirect_stderr` 捕获
CLI 输出，避免污染真实 `/app/data`。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from backend.scripts import backtest_regime_ab as ab


def _metrics(**overrides) -> dict:
    """构造一份引擎口径的 metrics；overrides 用来模拟缺键/替代键。"""
    metrics = {
        "total_return": 12.5,
        "benchmark_return": 4.0,
        "excess_return": 8.5,
        "max_drawdown": -6.25,
        "sharpe": 1.5,
        "total_trades": 20,
        "skipped_no_data": 2,
        "exit_reasons": {"take_profit": 7},
        "data_snapshot": {
            "max_updated_at": "2026-10-31T15:00:00",
            "docs": 500,
            "mixed": False,
            "codes": 50,
        },
        "market_regime": {
            "enabled": True,
            "regime_days": {"进攻": 0, "中性": 30, "防御": 90, "未知": 0},
            "blocked_buys": 8,
            "scaled_buys": 3,
            "regime_errors": 0,
        },
    }
    metrics.update(overrides)
    return metrics


class RegimeAbTestCase(unittest.TestCase):
    """公共夹具：临时目录、代码清单、CLI 调用与产物读取。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="regime_ab_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("# 测试代码清单\n000001\n600519\n\n")
        # 故意多一层目录：顺便验证脚本会创建父目录。
        self.out_path = os.path.join(self.tmp, "out", "regime_ab.json")
        self.log_path = os.path.join(self.tmp, "out", "regime_ab.log")

    def _run(self, argv: list[str]):
        """在重定向的 stdout/stderr 里跑一次 main，返回 (rc, stdout, stderr)。"""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = ab.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _stub_pool_bh(self, value=12.34):
        """打桩池子基准：联调时它要连 Mongo，单测只需要一个确定的值。"""
        return mock.patch.object(ab, "pool_buy_hold", return_value=value)

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]


class HappyPathTest(RegimeAbTestCase):
    def test_two_windows_two_modes_write_four_records(self) -> None:
        """正常路径：4 条记录、字段齐全、配置正确、DONE 4、退出码 0。"""
        with mock.patch(
                "backend.scripts.backtest_regime_ab.BacktestEngine") as engine_cls, \
                self._stub_pool_bh(12.34):
            off_metrics = _metrics()
            off_metrics.pop("market_regime")       # off 模式引擎不挂闸门键
            engine_cls.return_value.run.side_effect = [
                {"status": "done", "metrics": off_metrics},
                {"status": "done", "metrics": _metrics()},
                {"status": "done", "metrics": off_metrics},
                {"status": "done", "metrics": _metrics()},
            ]
            code, stdout, stderr = self._run([
                "--codes-file", self.codes_path,
                "--windows", "y1a,y2",
                "--modes", "off,on",
                "--out", self.out_path,
                "--log", self.log_path,
            ])

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

        records = self._records()
        self.assertEqual(len(records), 4)
        self.assertEqual(
            [(record["win"], record["mode"]) for record in records],
            [("y1a", "off"), ("y1a", "on"), ("y2", "off"), ("y2", "on")])
        for record in records:
            self.assertEqual(tuple(record), ab.RECORD_KEYS)
            self.assertIsInstance(record["sec"], float)
            self.assertGreaterEqual(record["sec"], 0.0)

        first = records[0]
        self.assertEqual(first["ret"], 12.5)
        self.assertEqual(first["bench"], 4.0)
        self.assertEqual(first["excess"], 8.5)
        self.assertEqual(first["dd"], -6.25)
        self.assertEqual(first["sharpe"], 1.5)
        self.assertEqual(first["trades"], 20)
        self.assertEqual(first["skip_data"], 2)
        self.assertEqual(first["exits"], {"take_profit": 7})
        self.assertIsNone(first["regime"])          # off 模式没有闸门快照
        self.assertEqual(first["pool_bh"], 12.34)   # 每行都带同一窗口的池子基准
        self.assertEqual(records[3]["pool_bh"], 12.34)
        self.assertEqual(records[1]["regime"], {
            "enabled": True,
            "regime_days": {"进攻": 0, "中性": 30, "防御": 90, "未知": 0},
            "blocked_buys": 8,
            "scaled_buys": 3,
            "regime_errors": 0,
        })
        self.assertEqual(records[1]["regime"]["regime_days"]["防御"], 90)
        self.assertEqual(first["snapshot"], {
            "max_updated_at": "2026-10-31T15:00:00",
            "docs": 500,
            "mixed": False,
        })

        # 四条配置都要显式带 market_regime，且 off/on 只差这一个开关。
        configs = [call.args[0] for call in engine_cls.call_args_list]
        self.assertEqual(len(configs), 4)
        self.assertEqual([config["market_regime"] for config in configs],
                         [False, True, False, True])
        for config in configs:
            self.assertFalse(config["prefetch_write"])
            self.assertEqual(config["risk_overrides"], {"max_stocks": 5})
            self.assertEqual(config["top_n"], 3)
            self.assertEqual(config["initial_cash"], 100000.0)
            self.assertEqual(config["universe"], ["000001", "600519"])
        self.assertEqual(configs[0]["start_date"], "2023-11-01")
        self.assertEqual(configs[0]["end_date"], "2024-10-31")
        self.assertEqual(configs[2]["start_date"], "2024-11-01")
        self.assertEqual(configs[2]["end_date"], "2025-10-31")

        # stdout 前四行是 JSON，且与落盘逐字一致；末行是 DONE。
        lines = stdout.splitlines()
        json_lines = [json.loads(line) for line in lines if line.startswith("{")]
        self.assertEqual(json_lines, records)
        self.assertEqual(lines[-1], "DONE 4")
        self.assertNotIn("失败", stdout)

        with open(self.log_path, encoding="utf-8") as handle:
            log_text = handle.read()
        self.assertIn("DONE 4", log_text)
        self.assertIn("windows=y1a,y2", log_text)


class ErrorToleranceTest(RegimeAbTestCase):
    def test_window_error_is_recorded_and_rest_continue(self) -> None:
        """单窗口异常只坏一条；其余照跑；rc 0；汇总有失败数、DONE 4。"""
        with mock.patch(
                "backend.scripts.backtest_regime_ab.BacktestEngine") as engine_cls, \
                self._stub_pool_bh(None):
            engine_cls.return_value.run.side_effect = [
                RuntimeError("x" * 400),          # y1a/off 炸
                {"metrics": _metrics()},          # y1a/on
                {"metrics": _metrics()},          # y2/off
                {"metrics": _metrics(market_regime=None)},  # y2/on：闸门未上线
            ]
            code, stdout, stderr = self._run([
                "--codes-file", self.codes_path,
                "--windows", "y1a,y2",
                "--modes", "off,on",
                "--out", self.out_path,
            ])

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0], {
            "win": "y1a", "mode": "off", "error": "x" * ab.ERROR_LIMIT})
        self.assertNotIn("ret", records[0])
        for record in records[1:]:
            self.assertIn("ret", record)
            self.assertNotIn("error", record)
        # 引擎还没带 market_regime 时记 None，而不是伪造 0。
        self.assertIsNone(records[3]["regime"])

        self.assertEqual(stdout.splitlines()[-1], "DONE 4")
        self.assertIn("失败 1：y1a/off", stdout)
        self.assertEqual(engine_cls.return_value.run.call_count, 4)

        # 未给 --log：默认与 --out 同目录同名 .log。
        self.assertTrue(os.path.exists(self.log_path))
        with open(self.log_path, encoding="utf-8") as handle:
            self.assertIn("DONE 4", handle.read())


class ArgumentErrorTest(RegimeAbTestCase):
    def test_unknown_window_exits_before_running(self) -> None:
        """未知窗口：非 0、stderr 指出窗口名、不构造引擎、不产出文件。"""
        with mock.patch(
                "backend.scripts.backtest_regime_ab.BacktestEngine") as engine_cls:
            code, stdout, stderr = self._run([
                "--codes-file", self.codes_path,
                "--windows", "bogus",
                "--out", self.out_path,
            ])

        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("未知窗口", stderr)
        self.assertIn("bogus", stderr)
        engine_cls.assert_not_called()
        self.assertFalse(os.path.exists(self.out_path))

    def test_missing_codes_file_exits_before_running(self) -> None:
        """代码清单不存在：非 0、stderr 带路径、不构造引擎、不产出文件。"""
        missing = os.path.join(self.tmp, "does-not-exist.txt")
        with mock.patch(
                "backend.scripts.backtest_regime_ab.BacktestEngine") as engine_cls:
            code, stdout, stderr = self._run([
                "--codes-file", missing,
                "--out", self.out_path,
            ])

        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("读不了 --codes-file", stderr)
        self.assertIn(missing, stderr)
        engine_cls.assert_not_called()
        self.assertFalse(os.path.exists(self.out_path))


class BuildRecordTest(unittest.TestCase):
    def test_missing_regime_and_max_drawdown_fallback(self) -> None:
        """`max_dd` 优先、否则读 `max_drawdown`；缺失的 regime/snapshot 记 None。"""
        record = ab.build_record(
            "y2", "on", {"metrics": {
                "total_return": 1.0,
                "max_drawdown": -2.0,
                "total_trades": 3,
            }}, 1.239)
        self.assertEqual(record["dd"], -2.0)
        self.assertEqual(record["sec"], 1.24)
        self.assertEqual(record["trades"], 3)
        self.assertIsNone(record["bench"])
        self.assertIsNone(record["regime"])
        self.assertIsNone(record["snapshot"])

        preferred = ab.build_record(
            "y2", "off", {"metrics": {
                "max_dd": -3.0, "max_drawdown": -9.0}}, 0.1)
        self.assertEqual(preferred["dd"], -3.0)

    def test_bars_missing_reads_prefetch_and_defaults_none(self) -> None:
        """预取缺口进记录；没有这个键时记 None（不是 0 —— 不知道≠零缺口）。"""
        with_prefetch = ab.build_record(
            "y2", "off", {"metrics": {
                "total_return": 1.0,
                "prefetch": {"total": 776, "missing_count": 12}}}, 0.5)
        self.assertEqual(with_prefetch["bars_missing"], 12)

        without = ab.build_record(
            "y2", "off", {"metrics": {"total_return": 1.0}}, 0.5)
        self.assertIsNone(without["bars_missing"])

        # prefetch 存在但形状不对（不是 dict）时同样回落 None，不能崩。
        broken = ab.build_record(
            "y2", "off", {"metrics": {"total_return": 1.0,
                                      "prefetch": [1, 2]}}, 0.5)
        self.assertIsNone(broken["bars_missing"])


class PoolBuyHoldTest(unittest.TestCase):
    """池子基准：等权买入持有，只认首末两根收盘，坏数据跳过而不是整份失败。"""

    @staticmethod
    def _fake_store(mapping):
        class _Bars:
            def __init__(self, closes):
                self._closes = closes

            def to_dict(self, _orient="records"):
                return [{"close": close} for close in self._closes]

        def _load(code, start=None, end=None):
            value = mapping[code]
            if isinstance(value, Exception):
                raise value
            return value if value is None else _Bars(value)

        store = mock.MagicMock()
        store.load_bars.side_effect = _load
        return store

    def test_equal_weight_of_first_and_last_close(self) -> None:
        store = self._fake_store({"A": [10.0, 15.0, 11.0],
                                  "B": [20.0, 18.0, 22.0]})
        with mock.patch("backend.engine.bar_store", store, create=True):
            value = ab.pool_buy_hold(["A", "B"], "2024-01-01", "2024-12-31")
        self.assertAlmostEqual(value, 10.0)   # (+10% + +10%) / 2

    def test_skips_short_failing_and_empty(self) -> None:
        store = self._fake_store({"A": [10.0, 11.0],       # +10%
                                  "B": [10.0],             # 只有一根：跳过
                                  "C": RuntimeError("boom"),
                                  "D": None})
        with mock.patch("backend.engine.bar_store", store, create=True):
            value = ab.pool_buy_hold(["B", "C", "D", "A"], "2024-01-01",
                                     "2024-12-31")
        self.assertAlmostEqual(value, 10.0)

    def test_returns_none_when_nothing_usable(self) -> None:
        store = self._fake_store({"A": None})
        with mock.patch("backend.engine.bar_store", store, create=True):
            self.assertIsNone(ab.pool_buy_hold(["A"], "2024-01-01", "2024-12-31"))
        self.assertIsNone(ab.pool_buy_hold([], "2024-01-01", "2024-12-31"))


class PoolBuyHoldDetailTest(unittest.TestCase):
    """池子基准的「收益 + 最大回撤」：等权、逐日前向填充、缺数据当天不参与。"""

    @staticmethod
    def _store(mapping):
        class _Bars:
            def __init__(self, rows):
                self._rows = rows

            def to_dict(self, _orient="records"):
                return list(self._rows)

        def _load(code, start=None, end=None):
            value = mapping[code]
            if isinstance(value, Exception):
                raise value
            return value if value is None else _Bars(value)

        store = mock.MagicMock()
        store.load_bars.side_effect = _load
        return store

    def test_returns_ret_and_drawdown(self) -> None:
        # A: 1.0 → 1.5 → 1.1；B: 1.0 → 0.9 → 1.1；等权净值 1.0 → 1.2 → 1.1
        store = self._store({
            "A": [{"close": 10.0}, {"close": 15.0}, {"close": 11.0}],
            "B": [{"close": 20.0}, {"close": 18.0}, {"close": 22.0}],
        })
        with mock.patch("backend.engine.bar_store", store, create=True):
            detail = ab.pool_buy_hold_detail(["A", "B"], "2024-01-01",
                                             "2024-12-31")
        self.assertIsNotNone(detail)
        self.assertAlmostEqual(detail["ret"], 10.0)
        self.assertAlmostEqual(detail["dd"], (1.2 - 1.1) / 1.2 * 100.0, places=2)

    def test_single_series_has_zero_drawdown_when_monotone(self) -> None:
        store = self._store({"A": [{"close": 10.0}, {"close": 11.0}]})
        with mock.patch("backend.engine.bar_store", store, create=True):
            detail = ab.pool_buy_hold_detail(["A"], "2024-01-01", "2024-12-31")
        self.assertAlmostEqual(detail["ret"], 10.0)
        self.assertAlmostEqual(detail["dd"], 0.0)

    def test_missing_day_is_forward_filled_not_dropped(self) -> None:
        # B 缺中间那天：净值应沿用上一已知值，而不是把 B 踢出组合
        store = self._store({
            "A": [{"date": "2024-01-01", "close": 10.0},
                  {"date": "2024-01-02", "close": 10.0},
                  {"date": "2024-01-03", "close": 10.0}],
            "B": [{"date": "2024-01-01", "close": 10.0},
                  {"date": "2024-01-03", "close": 20.0}],
        })
        with mock.patch("backend.engine.bar_store", store, create=True):
            detail = ab.pool_buy_hold_detail(["A", "B"], "2024-01-01",
                                             "2024-12-31")
        # 1.0 → 1.0（B 沿用 1.0）→ 1.5（A 1.0、B 2.0）
        self.assertAlmostEqual(detail["ret"], 50.0)
        self.assertAlmostEqual(detail["dd"], 0.0)

    def test_returns_none_when_nothing_usable(self) -> None:
        store = self._store({"A": None, "B": RuntimeError("boom"),
                             "C": [{"close": 10.0}]})
        with mock.patch("backend.engine.bar_store", store, create=True):
            self.assertIsNone(
                ab.pool_buy_hold_detail(["A", "B", "C"], "2024-01-01",
                                        "2024-12-31"))
        self.assertIsNone(ab.pool_buy_hold_detail([], "2024-01-01", "2024-12-31"))

    def test_wrapper_matches_detail(self) -> None:
        store = self._store({"A": [{"close": 10.0}, {"close": 12.0}]})
        with mock.patch("backend.engine.bar_store", store, create=True):
            self.assertAlmostEqual(
                ab.pool_buy_hold(["A"], "2024-01-01", "2024-12-31"), 20.0)


class RiskOverrideTest(unittest.TestCase):
    """`--risk-override` 的字面量解析与 build_config 合并语义。"""

    def test_parse_literals(self) -> None:
        extra = ab.parse_risk_overrides([
            "intraday_stops=true", "max_sector_etf=1", "floor=0.25",
            "mode=atr", "same=1", "same=2",
        ])
        self.assertEqual(extra, {
            "intraday_stops": True, "max_sector_etf": 1, "floor": 0.25,
            "mode": "atr", "same": 2,
        })
        self.assertIs(extra["intraday_stops"], True)
        self.assertIsInstance(extra["max_sector_etf"], int)

    def test_parse_rejects_malformed(self) -> None:
        for bad in ("no_equals", "=1", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ab.RegimeAbError):
                    ab.parse_risk_overrides([bad])
        self.assertEqual(ab.parse_risk_overrides([]), {})
        self.assertEqual(ab.parse_risk_overrides(None), {})

    def test_build_config_merges_extra_risk(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off", max_stocks=3,
                              extra_risk={"intraday_stops": True,
                                          "max_stocks": 9})
        self.assertEqual(cfg["risk_overrides"],
                         {"max_stocks": 9, "intraday_stops": True},
                         "命令行的显式覆盖优先于 --max-stocks")
        self.assertFalse(cfg["market_regime"])
        # 不传 extra 时键表与旧行为逐字一致（不要凭空多键）
        base = ab.build_config(["600519"], "y2", "off", max_stocks=3)
        self.assertEqual(base["risk_overrides"], {"max_stocks": 3})

    def test_config_level_keys_are_rejected(self) -> None:
        """顶层 config 键不能塞进 risk_overrides（第 26 轮踩过的静默空转）。"""
        for key in ("market_regime", "prefetch_write", "initial_cash",
                    "top_n", "universe", "start_date", "selection_rank"):
            with self.subTest(key=key):
                with self.assertRaises(ab.RegimeAbError) as ctx:
                    ab.build_config(["600519"], "y2", "off",
                                    extra_risk={key: True})
                self.assertIn("顶层配置键", str(ctx.exception))
                self.assertIn(key, str(ctx.exception))

    def test_market_regime_hint_points_at_modes(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            ab.build_config(["600519"], "y2", "off",
                            extra_risk={"market_regime": True})
        self.assertIn("--modes on", str(ctx.exception),
                      "报错要直接告诉用户该用 --modes on")

    def test_selection_rank_hint_points_at_flag(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            ab.build_config(["600519"], "y2", "off",
                            extra_risk={"selection_rank": "reverse"})
        self.assertIn("--selection-rank", str(ctx.exception),
                      "报错要直接告诉用户该用 --selection-rank")


class SelectionRankTest(unittest.TestCase):
    """`--selection-rank` 是顶层 config，必须显式落键。"""

    def test_default_is_score_and_self_documenting(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off")
        self.assertEqual(cfg["selection_rank"], "score",
                         "默认值也要显式写进 config，不靠引擎缺省")

    def test_reverse_is_passed_through(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off", selection_rank="reverse")
        self.assertEqual(cfg["selection_rank"], "reverse")

    def test_case_and_whitespace_normalized(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off", selection_rank=" Reverse ")
        self.assertEqual(cfg["selection_rank"], "reverse")

    def test_unknown_rank_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            ab.build_config(["600519"], "y2", "off", selection_rank="ascending")
        self.assertIn("ascending", str(ctx.exception))

    def test_cli_flag_rejects_unknown_value(self) -> None:
        rc = ab.main(["--codes-file", "does-not-matter.txt",
                      "--selection-rank", "bogus"])
        self.assertEqual(rc, 2)


class SelectionSeedTest(unittest.TestCase):
    """`--selection-seed` 只在给了值时落键，绝不替引擎编种子。"""

    def test_absent_by_default(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off")
        self.assertNotIn("selection_random_seed", cfg,
                         "没给 seed 就要让引擎自己把 random 落回 score")

    def test_zero_is_kept(self) -> None:
        cfg = ab.build_config(["600519"], "y2", "off", selection_rank="random",
                              selection_seed=0)
        self.assertEqual(cfg["selection_random_seed"], 0)
        self.assertEqual(cfg["selection_rank"], "random")

    def test_negative_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError):
            ab.build_config(["600519"], "y2", "off", selection_seed=-1)

    def test_bool_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError):
            ab.build_config(["600519"], "y2", "off", selection_seed=True)

    def test_cli_rejects_negative(self) -> None:
        rc = ab.main(["--codes-file", "does-not-matter.txt",
                      "--selection-seed", "-3"])
        self.assertEqual(rc, 2)


class AbPrefilterTest(unittest.TestCase):
    """`--selection-prefilter-top` → `config["selection_prefilter_top"]`（纯函数层）。

    口径与 walk-forward 侧一致：None = **不落键**（默认配置形状与历史逐字节
    一致）；`0` 是合法值，照原样落 0（「显式不过滤」由引擎解释）；负数与非整数
    （含 bool）抛 `RegimeAbError`，与 CLI 的 rc 2 同一个判据。
    """

    CODES = ["600519"]

    def test_absent_by_default(self) -> None:
        self.assertNotIn("selection_prefilter_top",
                         ab.build_config(self.CODES, "y2", "off"))

    def test_default_key_order_unchanged(self) -> None:
        """默认配置的键序一位不动（历史 JSONL 才能逐字节对照）。"""
        self.assertEqual(
            tuple(ab.build_config(self.CODES, "y2", "off")),
            ("start_date", "end_date", "initial_cash", "top_n", "universe",
             "risk_overrides", "prefetch_write", "market_regime",
             "selection_rank"))

    def test_positive_value_is_written(self) -> None:
        cfg = ab.build_config(self.CODES, "y2", "off",
                              selection_prefilter_top=10)
        self.assertEqual(cfg["selection_prefilter_top"], 10)

    def test_zero_is_written_as_explicit_no_filter(self) -> None:
        cfg = ab.build_config(self.CODES, "y2", "off",
                              selection_prefilter_top=0)
        self.assertIn("selection_prefilter_top", cfg)
        self.assertEqual(cfg["selection_prefilter_top"], 0)

    def test_negative_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            ab.build_config(self.CODES, "y2", "off",
                            selection_prefilter_top=-1)
        self.assertIn("selection_prefilter_top", str(ctx.exception))

    def test_bool_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError):
            ab.build_config(self.CODES, "y2", "off",
                            selection_prefilter_top=True)

    def test_risk_override_hint_points_at_flag(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            ab.build_config(self.CODES, "y2", "off",
                            extra_risk={"selection_prefilter_top": 10})
        self.assertIn("--selection-prefilter-top", str(ctx.exception),
                      "报错要直接告诉用户该用 --selection-prefilter-top")


class AbPrefilterCliTest(RegimeAbTestCase):
    """端到端：预筛参数落进 config、回显在启动日志，边界值按 rc 2 挡住。"""

    ARGS = ("--windows", "y1a", "--modes", "off")

    def _run_once(self, *extra: str):
        """跑一个窗口一个模式，返回 (rc, stderr, 引擎配置列表, 启动日志首行)。"""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(ab, "BacktestEngine") as engine_cls, \
                self._stub_pool_bh():
            engine_cls.return_value.run.return_value = {
                "status": "done", "metrics": _metrics()}
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = ab.main(["--codes-file", self.codes_path,
                                "--out", self.out_path,
                                "--log", self.log_path, *self.ARGS, *extra])
            configs = [call.args[0] for call in engine_cls.call_args_list]
        start_line = ""
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as handle:
                start_line = handle.readline()
        return code, stderr.getvalue(), configs, start_line

    def test_absent_by_default_keeps_config_and_log_unchanged(self) -> None:
        code, stderr, configs, start_line = self._run_once()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(len(configs), 1)
        self.assertNotIn("selection_prefilter_top", configs[0])
        self.assertIn("selection_seed=None", start_line)
        self.assertNotIn("selection_prefilter_top", start_line)

    def test_value_is_written_and_logged(self) -> None:
        code, stderr, configs, start_line = self._run_once(
            "--selection-prefilter-top", "10")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(configs[0]["selection_prefilter_top"], 10)
        self.assertIn("selection_prefilter_top=10", start_line)

    def test_zero_is_accepted_and_kept(self) -> None:
        """0 = 显式「不过滤」，合法：键照落 0、日志照显 0，不熔成「没传」。"""
        code, stderr, configs, start_line = self._run_once(
            "--selection-prefilter-top", "0")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(configs[0]["selection_prefilter_top"], 0)
        self.assertIn("selection_prefilter_top=0", start_line)

    def test_negative_is_rc2_before_touching_output(self) -> None:
        code, stderr, configs, _ = self._run_once(
            "--selection-prefilter-top", "-1")
        self.assertEqual(code, 2)
        self.assertIn("--selection-prefilter-top", stderr)
        self.assertIn("-1", stderr)
        self.assertEqual(configs, [])
        self.assertFalse(os.path.exists(self.out_path))

    def test_non_numeric_is_rc2(self) -> None:
        code, stderr, configs, _ = self._run_once(
            "--selection-prefilter-top", "ten")
        self.assertEqual(code, 2)
        self.assertIn("--selection-prefilter-top", stderr)
        self.assertIn("invalid int value", stderr)
        self.assertEqual(configs, [])
        self.assertFalse(os.path.exists(self.out_path))


if __name__ == "__main__":
    unittest.main()
