"""``deep_cost_report`` 的单价口径必须与 ``deep_budget`` 逐位一致。

为什么单独一个文件
------------------
脚本原先自带 ``DEFAULT_PRICE_IN`` / ``DEFAULT_PRICE_OUT`` 与一套成本公式，
同一个「(prompt, completion) → 元」在 ``backend.scripts.deep_cost_report`` 和
``backend.engine.deep_budget`` 各写一遍，改一处就会让 ``/api/llm/usage`` 的
日报和这里的成本报表报出两个价钱。现在脚本把单价与金额整体委托给
``deep_budget``（惰性 import + 缺模块时兜底），本模块**专门钉住「同一个数」**：

1. 默认价下金额逐位相等（用 ``float.hex()`` 比较，不是 ``assertAlmostEqual``）；
2. ``QT_PRICE_IN_PER_MTOK=0`` 时输入侧为 0（``0`` 是合法价格），且仍与
   ``deep_budget`` 相等；
3. ``--price-in/--price-out`` 覆盖环境变量（env 设成别的值也不受影响）；
4. 环境变量是垃圾值（``"abc"`` / 负数 / ``inf``）→ 回落默认价、不抛；
5. ``deep_budget`` 被摘掉时走内置兜底，报表照出、不抛，金额仍与它一致；
6. ``--json`` 的键名与结构不变（只是数值口径统一）。

任务里说的 ``monkeypatch.setenv`` 在这套 ``unittest`` 里等价于
``mock.patch.dict(os.environ, ...)``（见 :func:`price_env`）。

跑法：``python -X utf8 -m unittest backend.tests.test_deep_cost_report_price -v``
"""
import contextlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from backend.engine import deep_budget
from backend.scripts import deep_cost_report as report
# 复用「假 Mongo + 跑 CLI」的夹具，避免第二份 _FakeDB 跟真驱动跑偏。
from backend.tests import test_deep_cost_report as harness

NOW = harness.NOW
_DOC = harness._doc
_DB = harness._db
_run_cli = harness._run_cli

# 逐位相等要覆盖的 (prompt, completion)：零、单侧、小数分位、负数、极端量级。
TOKEN_CASES = (
    (0, 0),
    (1, 0),
    (0, 1),
    (7, 13),
    (100_000, 11_000),        # 报表夹具：0.288 元 → 按分舍入成 0.29
    (111_111, 9_999),         # 两位都带零头，专门盯舍入边界
    (12_345, 6_789),
    (1_000_000, 0),
    (0, 1_000_000),
    (1_000_000, 1_000_000),
    (-5, 7),                  # 负数 token 按 0
)


@contextlib.contextmanager
def price_env(price_in=None, price_out=None):
    """清空 ``QT_PRICE_*`` 后按需设置，退出时恢复。

    对应任务里的 ``monkeypatch.setenv``：只影响 ``with`` 块，不会把开发机上
    真实导出的单价带进断言，也不会污染同进程的其他用例。``None`` = 不设置；
    脏值用字符串传（``"abc"`` / ``" "`` / ``"-1"``）。
    """
    keys = (deep_budget.PRICE_IN_ENV, deep_budget.PRICE_OUT_ENV)
    env = {key: value for key, value in os.environ.items() if key not in keys}
    if price_in is not None:
        env[deep_budget.PRICE_IN_ENV] = str(price_in)
    if price_out is not None:
        env[deep_budget.PRICE_OUT_ENV] = str(price_out)
    with mock.patch.dict(os.environ, env, clear=True):
        yield


@contextlib.contextmanager
def budget_missing():
    """把 ``backend.engine.deep_budget`` 从 ``sys.modules`` 里摘掉。

    ``sys.modules[name] = None`` 会让下一次 import 抛 ``ImportError``
    （"import of ... halted; None in sys.modules"），正好模拟「模块被裁掉 /
    依赖装不上」。退出时自动恢复，不影响其他用例。
    """
    with mock.patch.dict(sys.modules, {"backend.engine.deep_budget": None}):
        yield


def _run_json(argv, docs, env=None):
    """跑一次 CLI 并读回 ``--json`` 的 payload：``(code, out, err, payload)``。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cost.json")
        code, out, err = _run_cli(list(argv) + ["--json", path],
                                  db=_DB(docs), env=env)
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    return code, out, err, payload


# ── 口径来源：只有 deep_budget 一份 ────────────────────────────────────────

class DeepCostReportPriceSourceTest(unittest.TestCase):
    """脚本不再自带单价常量：默认价、环境变量名、金额都问 deep_budget。"""

    def test_no_local_price_constants_left(self):
        # 自带常量是「两套口径」的根：它们必须真的被删掉，而不是改个名字。
        for name in ("DEFAULT_PRICE_IN", "DEFAULT_PRICE_OUT",
                     "PRICE_IN_ENV", "PRICE_OUT_ENV"):
            self.assertFalse(hasattr(report, name),
                             f"{name} 不该再存在于 deep_cost_report")

    def test_defaults_come_from_deep_budget(self):
        self.assertEqual(report.default_price_in(),
                         deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
        self.assertEqual(report.default_price_out(),
                         deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)

    def test_env_names_come_from_deep_budget(self):
        self.assertEqual(report._env_name("in"), deep_budget.PRICE_IN_ENV)
        self.assertEqual(report._env_name("out"), deep_budget.PRICE_OUT_ENV)

    def test_prices_are_read_live_not_cached(self):
        # deep_budget 每次调用现读 env；脚本不许把它缓存成 import 期快照。
        with price_env(price_in="5", price_out="6"):
            self.assertEqual(report.price_in_per_mtok(), 5.0)
            self.assertEqual(report.price_out_per_mtok(), 6.0)
        with price_env():
            self.assertEqual(report.price_in_per_mtok(),
                             deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
            self.assertEqual(report.price_out_per_mtok(),
                             deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)


# ── ① 默认价：逐位相等 ─────────────────────────────────────────────────────

class DeepCostReportPriceParityTest(unittest.TestCase):
    """同一个 (prompt, completion) 在两边必须算出**同一个浮点数**。"""

    def test_default_prices_match_bit_for_bit(self):
        with price_env():
            for prompt, completion in TOKEN_CASES:
                with self.subTest(prompt=prompt, completion=completion):
                    self.assertEqual(
                        report.estimate_cost(prompt, completion).hex(),
                        deep_budget.estimate_cost(prompt, completion).hex())

    def test_explicit_default_prices_match_bit_for_bit(self):
        price_in = deep_budget.DEFAULT_PRICE_IN_PER_MTOK
        price_out = deep_budget.DEFAULT_PRICE_OUT_PER_MTOK
        with price_env():
            for prompt, completion in TOKEN_CASES:
                with self.subTest(prompt=prompt, completion=completion):
                    self.assertEqual(
                        report.estimate_cost(prompt, completion,
                                             price_in, price_out).hex(),
                        deep_budget.estimate_cost(
                            prompt, completion,
                            price_in=price_in, price_out=price_out).hex())

    def test_env_price_parity_is_bit_for_bit(self):
        # env 生效时也必须走同一条路径（脚本把 None 原样交给 deep_budget）。
        with price_env(price_in="3.5", price_out="9.25"):
            for prompt, completion in TOKEN_CASES:
                with self.subTest(prompt=prompt, completion=completion):
                    self.assertEqual(
                        report.estimate_cost(prompt, completion).hex(),
                        deep_budget.estimate_cost(prompt, completion).hex())

    def test_aggregate_costs_match_deep_budget(self):
        # summarize_docs / scene_breakdown 的 cost 也必须落在同一个数上。
        docs = [_DOC(prompt=100_000, completion=11_000),
                _DOC(prompt=11_000, completion=1_000)]
        summary = report.summarize_docs(docs)
        expected = deep_budget.estimate_cost(111_000, 12_000,
                                             price_in=2.0, price_out=8.0)
        self.assertEqual(summary["by_model"][0]["cost"], expected)
        self.assertEqual(summary["by_scene"][0]["cost"], expected)
        self.assertEqual(summary["by_day"][0]["cost"], expected)
        rows = list(report.scene_breakdown(docs).values())
        self.assertEqual(rows[0]["cost"], expected)

    def test_zero_tokens_cost_nothing(self):
        with price_env():
            self.assertEqual(report.estimate_cost(0, 0),
                             deep_budget.estimate_cost(0, 0))
            self.assertEqual(report.estimate_cost(0, 0), 0.0)


# ── ② 0 是合法价格 ────────────────────────────────────────────────────────

class DeepCostReportPriceZeroTest(unittest.TestCase):
    """``--price-in 0`` / ``QT_PRICE_IN_PER_MTOK=0``：输入侧必须真的归 0。"""

    def test_zero_input_env_zeroes_input_side(self):
        with price_env(price_in="0"):
            self.assertEqual(report.price_in_per_mtok(), 0.0)
            cost = report.estimate_cost(1_000_000, 1_000_000)
            self.assertEqual(cost, deep_budget.estimate_cost(1_000_000,
                                                             1_000_000))
            # 输入 1M token 免费，只剩输出侧 1M × 8 元。
            self.assertEqual(cost, 8.0)
            self.assertEqual(cost, deep_budget.estimate_cost(
                1_000_000, 1_000_000, price_in=0.0, price_out=8.0))

    def test_explicit_zero_input_price_matches_deep_budget(self):
        # env 里放别的值，显式传 0 仍然必须是 0（0 ≠ 「没设置」）。
        with price_env(price_in="7"):
            for prompt, completion in TOKEN_CASES:
                with self.subTest(prompt=prompt, completion=completion):
                    self.assertEqual(
                        report.estimate_cost(prompt, completion, 0, 8.0).hex(),
                        deep_budget.estimate_cost(
                            prompt, completion,
                            price_in=0, price_out=8.0).hex())
            self.assertEqual(report.estimate_cost(1_000_000, 1_000_000, 0, 8.0),
                             8.0)

    def test_cli_zero_input_price_zeroes_json_cost(self):
        docs = [_DOC(prompt=1_000_000, completion=1_000_000)]
        code, _, err, payload = _run_json(["--price-in", "0"], docs)
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertEqual(payload["prices"]["in"], 0.0)
        self.assertEqual(payload["prices"]["out"],
                         deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)
        self.assertEqual(payload["by_model"][0]["cost"], 8.0)
        self.assertEqual(payload["by_model"][0]["cost"],
                         deep_budget.estimate_cost(1_000_000, 1_000_000,
                                                   price_in=0.0, price_out=8.0))


# ── ③ 命令行 > 环境变量 ───────────────────────────────────────────────────

class DeepCostReportPriceCliTest(unittest.TestCase):
    def test_cli_price_beats_env(self):
        docs = [_DOC(prompt=100_000, completion=11_000)]
        code, _, err, payload = _run_json(
            ["--price-in", "3", "--price-out", "9"], docs,
            env={deep_budget.PRICE_IN_ENV: "70",
                 deep_budget.PRICE_OUT_ENV: "80"})
        self.assertEqual(code, 0)
        # env 是 70/80，但命令行是 3/9：命令行赢。
        self.assertEqual(payload["prices"]["in"], 3.0)
        self.assertEqual(payload["prices"]["out"], 9.0)
        expected = deep_budget.estimate_cost(100_000, 11_000,
                                             price_in=3.0, price_out=9.0)
        self.assertEqual(payload["by_model"][0]["cost"], expected)
        self.assertEqual(payload["by_day"][0]["cost"], expected)
        self.assertNotIn("[warn]", err)

    def test_env_price_used_when_no_cli_flag(self):
        docs = [_DOC(prompt=1_000_000, completion=0)]
        code, _, err, payload = _run_json(
            [], docs, env={deep_budget.PRICE_IN_ENV: "3.5"})
        self.assertEqual(code, 0)
        self.assertNotIn("[warn]", err)
        self.assertEqual(payload["prices"]["in"], 3.5)
        self.assertEqual(payload["prices"]["out"],
                         deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)
        self.assertEqual(payload["by_model"][0]["cost"], 3.5)
        self.assertEqual(payload["by_model"][0]["cost"],
                         deep_budget.estimate_cost(1_000_000, 0,
                                                   price_in=3.5, price_out=8.0))

    def test_json_shape_unchanged(self):
        # 只统一数值口径，键名与结构保持不变（下游可能在解析）。
        code, _, _, payload = _run_json([], [_DOC()])
        self.assertEqual(code, 0)
        self.assertEqual(set(payload), {
            "generated_at", "days", "scene", "quick_model", "deep_model",
            "prices", "window", "total", "by_day", "by_model", "by_scene",
            "scenes", "warnings",
        })
        self.assertEqual(set(payload["prices"]),
                         {"in", "out", "currency", "unit"})
        self.assertEqual(payload["prices"]["currency"], "CNY")
        self.assertEqual(payload["prices"]["unit"], "per_1m_tokens")
        self.assertEqual(set(payload["total"]), {
            "calls", "ok", "failed", "prompt_tokens", "completion_tokens",
            "tokens", "latency_p50", "latency_p90",
        })


# ── ④ 垃圾 env：回落默认、不抛 ────────────────────────────────────────────

class DeepCostReportPriceGarbageEnvTest(unittest.TestCase):
    def test_garbage_and_negative_env_fall_back_to_default(self):
        for raw in ("abc", "-1", "inf", "nan", " ", ""):
            with self.subTest(raw=raw), price_env(price_in=raw, price_out=raw):
                self.assertEqual(report.price_in_per_mtok(),
                                 deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
                self.assertEqual(report.price_out_per_mtok(),
                                 deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)
                self.assertEqual(report.estimate_cost(1_000_000, 1_000_000),
                                 deep_budget.estimate_cost(1_000_000,
                                                           1_000_000))

    def test_garbage_env_does_not_break_cli(self):
        docs = [_DOC(prompt=100_000, completion=11_000)]
        code, out, err, payload = _run_json(
            [], docs, env={deep_budget.PRICE_IN_ENV: "abc"})
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertIn("[warn]", err)          # 提示归提示，报表照出
        self.assertIn("调用：1 次", out)
        self.assertEqual(payload["prices"]["in"],
                         deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
        self.assertEqual(payload["by_model"][0]["cost"],
                         deep_budget.estimate_cost(100_000, 11_000,
                                                   price_in=2.0, price_out=8.0))

    def test_garbage_output_price_env_also_falls_back(self):
        docs = [_DOC(prompt=0, completion=1_000_000)]
        code, _, err, payload = _run_json(
            [], docs, env={deep_budget.PRICE_OUT_ENV: "abc"})
        self.assertEqual(code, 0)
        self.assertIn("[warn]", err)
        self.assertEqual(payload["prices"]["out"],
                         deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)
        self.assertEqual(payload["by_model"][0]["cost"], 8.0)


# ── ⑤ deep_budget 缺席：走兜底，不崩 ──────────────────────────────────────

class DeepCostReportPriceFallbackTest(unittest.TestCase):
    def test_probe_returns_none_when_module_missing(self):
        with budget_missing():
            self.assertIsNone(report._budget_module())

    def test_fallback_estimate_matches_deep_budget(self):
        # 兜底不是「另算一个近似值」：与 deep_budget 的计算结果逐位相等。
        expected = {case: deep_budget.estimate_cost(case[0], case[1],
                                                    price_in=2.0, price_out=8.0)
                    for case in TOKEN_CASES}
        with budget_missing():
            for case in TOKEN_CASES:
                with self.subTest(case=case):
                    self.assertEqual(
                        report.estimate_cost(case[0], case[1], 2.0, 8.0).hex(),
                        expected[case].hex())

    def test_fallback_honours_env_and_zero(self):
        with budget_missing(), price_env(price_in="0", price_out="9"):
            self.assertEqual(report.price_in_per_mtok(), 0.0)
            self.assertEqual(report.price_out_per_mtok(), 9.0)
            self.assertEqual(report.estimate_cost(1_000_000, 1_000_000), 9.0)
        with budget_missing():
            self.assertEqual(report.default_price_in(),
                             deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
            self.assertEqual(report.default_price_out(),
                             deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)

    def test_cli_still_reports_without_deep_budget(self):
        docs = [_DOC(prompt=100_000, completion=11_000)]
        with budget_missing():
            # 报表本身照出（走兜底），金额与 deep_budget 在时完全一致。
            code, out, err, payload = _run_json([], docs)
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertIn("按模型", out)
        self.assertEqual(payload["prices"]["in"],
                         deep_budget.DEFAULT_PRICE_IN_PER_MTOK)
        self.assertEqual(payload["prices"]["out"],
                         deep_budget.DEFAULT_PRICE_OUT_PER_MTOK)
        self.assertEqual(payload["by_model"][0]["cost"],
                         deep_budget.estimate_cost(100_000, 11_000,
                                                   price_in=2.0, price_out=8.0))

    def test_cli_price_flags_work_without_deep_budget(self):
        docs = [_DOC(prompt=100_000, completion=11_000)]
        with budget_missing():
            code, _, err, payload = _run_json(["--price-in", "3",
                                               "--price-out", "9"], docs)
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertEqual(payload["prices"]["in"], 3.0)
        self.assertEqual(payload["prices"]["out"], 9.0)
        self.assertEqual(payload["by_model"][0]["cost"],
                         deep_budget.estimate_cost(100_000, 11_000,
                                                   price_in=3.0, price_out=9.0))


# ── ⑥ 默认价下与改动前逐字节相同 ──────────────────────────────────────────

# 改动前脚本（HEAD 版）的 render 输出原文：默认价 2/8、未设 QT_PRICE_*。
# 选的两组 token 金额本身就落在「分」上（13.00 元），舍入不改变任何一位，
# 所以新旧输出必须逐字节相同——这份 golden 守的就是「纯重构」这条承诺。
EXPECTED_DEFAULT_REPORT = (
    "深度分析成本报表（全部 scene）\n"
    "调用：2 次（成功 2 / 失败 0）\n"
    "Token：2,750,000（输入 1,500,000 / 输出 1,250,000）\n"
    "金额：¥13.0000（输入 2.00 元/百万 token、输出 8.00 元/百万 token，估算）\n"
    "延迟：p50 235,000 ms / p90 327,000 ms\n"
    "按天（北京时间）：\n"
    "  2026-11-04  2 次  2,750,000 token  ¥13.0000\n"
    "按模型：\n"
    "  deepseek-v4.1-flash  2 次  2,750,000 token  ¥13.0000\n"
    "按 scene（占比看结构，金额列同口径）：\n"
    "  scene                   调用         token     占比         金额     占比           p50\n"
    "  deep_signal                1     2,000,000    72.7%     ¥10.0000    76.9%             —\n"
    "  quick_answer               1       750,000    27.3%      ¥3.0000    23.1%             —\n"
    "  合计                       2     2,750,000   100.0%     ¥13.0000   100.0%    235,000 ms\n"
    "合计：2 次 / 2,750,000 token / ¥13.0000（2 个 scene；单价 2.00 / 8.00 元/百万 token）\n"
    "告警：无"
)


class DeepCostReportPriceByteIdentityTest(unittest.TestCase):
    """不传价、env 也没设时，输出与改动前逐字节相同（金额恰好落在分上）。"""

    def test_default_price_report_is_byte_identical_to_before(self):
        docs = [_DOC(prompt=1_000_000, completion=1_000_000),
                _DOC(scene="quick_answer", prompt=500_000, completion=250_000,
                     latency=120_000)]
        with price_env():
            text = report.render(
                report.summarize_docs(docs),
                prices={"in": deep_budget.DEFAULT_PRICE_IN_PER_MTOK,
                        "out": deep_budget.DEFAULT_PRICE_OUT_PER_MTOK,
                        "currency": "CNY", "unit": "per_1m_tokens"},
                warnings=[])
        self.assertEqual(text, EXPECTED_DEFAULT_REPORT)

    def test_default_price_summary_is_unchanged(self):
        # 逐字节之外，结构化的 cost 也必须还是旧值（13.00 / 10.00 / 3.00）。
        docs = [_DOC(prompt=1_000_000, completion=1_000_000),
                _DOC(scene="quick_answer", prompt=500_000, completion=250_000,
                     latency=120_000)]
        with price_env():
            summary = report.summarize_docs(docs)
            scenes = report.scene_breakdown(docs)
        self.assertEqual(summary["total"]["tokens"], 2_750_000)
        self.assertEqual(summary["by_model"][0]["cost"], 13.0)
        self.assertEqual(summary["by_day"][0]["cost"], 13.0)
        self.assertEqual(scenes["deep_signal"]["cost"], 10.0)
        self.assertEqual(scenes["quick_answer"]["cost"], 3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
