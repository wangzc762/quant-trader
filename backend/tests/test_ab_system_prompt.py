# -*- coding: utf-8 -*-
"""``ab_system_prompt`` 的离线单测：不联网、不连库、不调模型。

测的是**这个 A/B 工具本身**能不能被信任，所以纯函数（``build_variant`` /
``load_buy_points`` / ``summarize``）一律跑真实实现，只有外部边界
（``evaluate_symbol`` 取 K 线、``score_news_sentiment``、``replay._history_as_of``
读信号表、``_review_calibration`` 读复盘、``_invoke_quick_llm`` 调模型、
``get_llm_config`` 读密钥、``_set_env`` 改进程环境）换成替身。

覆盖：
1. ``FULL_HEAD`` 与真实 ``build_fast_prompt`` 产出的前导逐字节一致（空校准段
   时整段前缀；非空时校准段插在规则与输出规格之间）；
2. ``build_variant`` 只换前言+规则，校准段/输出规格/payload 逐字节保留，锚点
   缺失或结构不认识返回 ``None``；
3. ``COMPACT_HEAD`` 在 ``FULL_HEAD`` 的 40%~60%、含输出规格原文、保留硬约束；
4. 样本提取：只取买入、按 code+date 去重、按日期排序、codes/日期过滤、limit
   在排序后生效；
5. 汇总：mixed action 的 agreement/action_changes、空样本 n=0 不炸；
6. CLI：dry-run 不调模型 / 不读 LLM 配置、奇数点 full 先、--json 落盘、
   坏参数/坏文件退出码 2、--quiet 关 stderr。
"""
import contextlib
import io
import json
import logging
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.engine import analyst
from backend.engine.analyst import (
    _FAST_PROMPT_OUTPUT_SPEC,
    _FAST_PROMPT_PREAMBLE,
    build_fast_prompt,
)
from backend.engine.signal_history import PROMPT_RULE
from backend.scripts import ab_calibration as cal
from backend.scripts import ab_history_replay as replay
from backend.scripts import ab_system_prompt as sp

# 生产 _review_calibration() 的一段真实输出（含战绩 + 置信度分档）。
CAL_TEXT = (
    "\n【本系统的历史战绩（信号复盘，仅用于校准 confidence，不是命令）】\n"
    "- 你过去给买入信号 23 条，5日后命中率 43%（平均收益 0.8%）\n"
    "- 你给的置信度与历史命中率的对应关系：0.7 → 41%"
)

TECH = {
    "score": 0.607,
    "summary": "八因子 5 多 3 空，EMA 多头、RSRS 偏弱",
    "signals": [{"name": "EMA", "vote": "多", "reason": "价格在 20 日线上方"}],
    "coverage": 0.75,
    "evaluable": True,
    "data_gap": None,
}

NEWS = {"score": None, "summary": "", "headlines": []}
HISTORY = [{"时间": "2020-01-02 10:30", "结论": "买入", "置信": 0.7,
            "理由": "测试历史"}]

LLM_CFG = {"provider": "test", "quick_model": "test-model",
           "base_url": "", "api_key": "test-key"}

BUY_ROWS = [
    {"date": "2020-01-05", "code": "600519", "action": "买入",
     "price": 1500.0, "name": "贵州茅台"},
    {"date": "2020-01-03", "code": "600036", "action": "买入",
     "price": 40.0, "name": "招商银行"},
    # 同一 code+date 的重复成交：提取时必须只留一条。
    {"date": "2020-01-05", "code": "600519", "action": "买入",
     "price": 1500.0, "name": "贵州茅台"},
    {"date": "2020-01-04", "code": "000001", "action": "卖出", "price": 12.0},
    {"date": "2020-01-02", "code": "000858", "action": "买入",
     "price": 120.0, "name": "五粮液"},
    {"date": "2020-01-03", "code": "600036", "action": "买入",
     "price": 40.0, "name": "招商银行"},
]


def _real_prompt(calibration: str = CAL_TEXT, *, tech=None, news=None,
                 history=()) -> str:
    """用**真实** build_fast_prompt 拼一份 prompt（除 calibration 外全部固定）。"""
    return build_fast_prompt(
        code="600519", name="贵州茅台", instrument_type="stock",
        analysis_date="2020-01-05", price=1500.0,
        tech=dict(tech if tech is not None else TECH),
        news=dict(news if news is not None else NEWS),
        history=list(history), calibration=calibration, prompt_rule=PROMPT_RULE,
    )


def _fake_llm(actions, calls):
    """按 (代码, 臂) 返回固定动作；臂由 prompt 是否以压缩头开头判定。"""
    def fake(prompt, llm_cfg, *args, **kwargs):
        compact_prefix = sp.COMPACT_PREAMBLE + sp.COMPACT_RULE
        arm = "compact" if prompt.startswith(compact_prefix) else "full"
        payload = json.loads(prompt.split("输入JSON：\n", 1)[1])
        calls.append({"code": payload["代码"], "arm": arm, "prompt": prompt})
        action, conf = actions.get((payload["代码"], arm), ("持有", 0.5))
        return ({"action": action, "confidence": conf, "target_price": None,
                 "risk_score": 0.5, "reasoning": "测试替身"}, "test-model", "")
    return fake


@contextlib.contextmanager
def _boundaries(*, calibration=CAL_TEXT, actions=None, llm=None,
                tech=None, history=()):
    """把 DB / 网络 / 模型 / 进程环境这几个外部边界换掉，其余跑真实代码。"""
    calls: list = []
    llm_mock = mock.MagicMock(
        side_effect=llm if llm is not None else _fake_llm(actions or {}, calls))
    tech_value = dict(tech if tech is not None else TECH)

    with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                    side_effect=lambda *a, **k: dict(tech_value)) as evaluate, \
            mock.patch("backend.engine.analyst._review_calibration",
                       return_value=calibration), \
            mock.patch("backend.engine.analyst._invoke_quick_llm", llm_mock), \
            mock.patch("backend.engine.analyst._set_env"), \
            mock.patch("backend.config.get_llm_config", return_value=LLM_CFG), \
            mock.patch("backend.engine.instrument_kind.kind",
                       return_value="stock"), \
            mock.patch.object(
                replay, "_history_as_of",
                side_effect=lambda code, day: (list(history), "storage_asof")), \
            mock.patch("backend.engine.news_sentiment.score_news_sentiment",
                       side_effect=AssertionError("历史点不该取实时新闻")):
        yield {"evaluate": evaluate, "llm": llm_mock, "calls": calls}


def _run_main(argv):
    """跑 main()，返回 (退出码, 每点 JSON 行, 汇总, stderr 文本)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sp.main(argv)
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    rows = [json.loads(line) for line in lines[:-1]]
    summary = json.loads(lines[-1]) if lines else {}
    return code, rows, summary, err.getvalue()


class _AbPromptTempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ab_sys_head_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_orders(self, rows, name="orders.json") -> str:
        path = self.tmp / name
        path.write_text(json.dumps({"orders": rows}, ensure_ascii=False),
                        encoding="utf-8")
        return str(path)


# ── 1. production 前导的逐字节事实 ────────────────────────────────────

class FullHeadTests(unittest.TestCase):
    def test_full_head_is_production_constants_concatenated(self):
        self.assertEqual(
            sp.FULL_HEAD,
            _FAST_PROMPT_PREAMBLE + PROMPT_RULE + _FAST_PROMPT_OUTPUT_SPEC)
        self.assertEqual(len(sp.FULL_HEAD),
                         len(_FAST_PROMPT_PREAMBLE) + len(PROMPT_RULE)
                         + len(_FAST_PROMPT_OUTPUT_SPEC))

    def test_real_prompt_starts_with_full_head_when_calibration_empty(self):
        # 没有校准段时，FULL_HEAD 就是 prompt 的逐字节前导；payload 从
        # 「输入JSON：」开始。这条钉住 FULL_HEAD 不是「大概拼一下」。
        prompt = _real_prompt("")
        self.assertTrue(prompt.startswith(sp.FULL_HEAD))
        self.assertTrue(prompt[len(sp.FULL_HEAD):].startswith("输入JSON：\n{"))

    def test_calibration_sits_between_rule_and_output_spec(self):
        # 非空校准段：preamble+rule 仍是前导，校准段紧贴输出规格之前。
        prompt = _real_prompt(CAL_TEXT)
        prefix = _FAST_PROMPT_PREAMBLE + PROMPT_RULE
        self.assertTrue(prompt.startswith(prefix))
        cal_at = len(prefix)
        self.assertEqual(prompt[cal_at:cal_at + len(CAL_TEXT)], CAL_TEXT)
        spec_at = cal_at + len(CAL_TEXT)
        self.assertTrue(prompt[spec_at:].startswith(_FAST_PROMPT_OUTPUT_SPEC))
        # FULL_HEAD 不含动态校准段，所以此时它不是整份 prompt 的前缀。
        self.assertFalse(prompt.startswith(sp.FULL_HEAD))
        self.assertEqual(sp.FULL_HEAD, prefix + _FAST_PROMPT_OUTPUT_SPEC)


# ── 2. build_variant：只动前言+规则 ───────────────────────────────────

class BuildVariantTests(unittest.TestCase):
    def setUp(self):
        self.full = _real_prompt(CAL_TEXT)

    def test_variant_keeps_payload_from_marker_byte_for_byte(self):
        got = sp.build_variant(self.full, sp.COMPACT_HEAD)
        self.assertIsNotNone(got)
        marker = sp.PAYLOAD_MARKER
        self.assertEqual(got[got.index(marker):], self.full[self.full.index(marker):])
        # 完整 payload 仍是合法 JSON，代码/名称/日期/现价都没有被截掉。
        payload = json.loads(got.split("输入JSON：\n", 1)[1])
        self.assertEqual(payload["代码"], "600519")
        self.assertEqual(payload["名称"], "贵州茅台")
        self.assertEqual(payload["日期"], "2020-01-05")
        self.assertEqual(payload["现价"], 1500.0)
        self.assertEqual(payload["技术综合评分"], 0.607)

    def test_variant_replaces_head_and_keeps_calibration_and_spec(self):
        got = sp.build_variant(self.full, sp.COMPACT_HEAD)
        self.assertIsNotNone(got)
        compact_prefix = sp.COMPACT_HEAD[: -len(_FAST_PROMPT_OUTPUT_SPEC)]
        self.assertTrue(got.startswith(compact_prefix))
        self.assertFalse(got.startswith(_FAST_PROMPT_PREAMBLE))
        self.assertEqual(got.count(CAL_TEXT), 1)
        self.assertEqual(got.count(_FAST_PROMPT_OUTPUT_SPEC), 1)
        # 两版长度差恒等于静态头长度差（校准段/payload 都没变）。
        self.assertEqual(len(got),
                         len(self.full) - (len(sp.FULL_HEAD) - len(sp.COMPACT_HEAD)))

    def test_variant_returns_none_when_marker_missing(self):
        prompt = "前面输入JSON：\n{\"代码\": \"600519\"}"
        self.assertIsNone(sp.build_variant(prompt, sp.COMPACT_HEAD))

    def test_variant_returns_none_when_layout_unrecognized(self):
        # 有 marker 和 JSON，但不是 production 的 preamble+rule+cal+spec 结构：
        # 不能猜校准段边界，必须返回 None 让调用方报错。
        prompt = "别的 prompt输入JSON：\n{\"技术综合评分\": 0.5}"
        self.assertIsNone(sp.build_variant(prompt, sp.COMPACT_HEAD))

    def test_variant_accepts_head_without_output_spec(self):
        # 传「只有压缩前言+规则」的头也成立：输出规格从 full prompt 原样取回。
        got = sp.build_variant(self.full, "压缩头")
        self.assertIsNotNone(got)
        self.assertTrue(got.startswith("压缩头" + CAL_TEXT))
        self.assertEqual(got.count(_FAST_PROMPT_OUTPUT_SPEC), 1)
        marker = sp.PAYLOAD_MARKER
        self.assertEqual(got[got.index(marker):], self.full[self.full.index(marker):])

    def test_variant_returns_none_on_empty_prompt_or_head(self):
        self.assertIsNone(sp.build_variant("", sp.COMPACT_HEAD))
        self.assertIsNone(sp.build_variant(self.full, ""))


# ── 3. COMPACT_HEAD：长度区间 + 输出规格原样 + 硬约束 ─────────────────

class CompactHeadTests(unittest.TestCase):
    def test_length_is_40_to_60_pct_of_full_head(self):
        ratio = len(sp.COMPACT_HEAD) / len(sp.FULL_HEAD)
        self.assertGreaterEqual(ratio, 0.40, f"压缩头太短: {ratio:.3f}")
        self.assertLessEqual(ratio, 0.60, f"压缩头太长: {ratio:.3f}")
        # 「少 40%~60%」与「占 40%~60%」是同一枚硬币的两面。
        self.assertGreaterEqual(1.0 - ratio, 0.40)
        self.assertLessEqual(1.0 - ratio, 0.60)

    def test_preamble_is_about_40_pct_of_production_preamble(self):
        ratio = len(sp.COMPACT_PREAMBLE) / len(_FAST_PROMPT_PREAMBLE)
        self.assertGreaterEqual(ratio, 0.35, f"preamble 压得太狠: {ratio:.3f}")
        self.assertLessEqual(ratio, 0.50, f"preamble 压得不够: {ratio:.3f}")

    def test_contains_output_spec_verbatim(self):
        self.assertTrue(sp.COMPACT_HEAD.endswith(_FAST_PROMPT_OUTPUT_SPEC))
        self.assertEqual(sp.COMPACT_HEAD.count(_FAST_PROMPT_OUTPUT_SPEC), 1)
        self.assertIn('"action":"买入|卖出|持有"', sp.COMPACT_HEAD)
        self.assertIn('"confidence":0~1', sp.COMPACT_HEAD)
        self.assertIn('"reasoning":"120字以内说明依据"', sp.COMPACT_HEAD)

    def test_keeps_hard_constraints(self):
        text = sp.COMPACT_HEAD
        for token in (
            "量化交易助手",       # 角色
            "输入JSON",           # 数据口径
            "不得编造", "财报", "内幕", "未来涨跌",  # 三条禁止编造
            "数据缺失", "降置信",  # 缺数据不许装作有把握
            "三选一", "confidence", "3 条", "不得编造数据",
            "历史结论", "反转",    # 历史结论只防买卖直接反转
        ):
            self.assertIn(token, text, token)

    def test_is_shorter_than_full_head_and_still_nonempty(self):
        self.assertLess(len(sp.COMPACT_HEAD), len(sp.FULL_HEAD))
        self.assertGreater(len(sp.COMPACT_HEAD), len(_FAST_PROMPT_OUTPUT_SPEC))


# ── 4. 样本提取 ───────────────────────────────────────────────────────

class LoadBuyPointsTests(_AbPromptTempDirCase):
    def test_dedupes_sorts_and_ignores_sells(self):
        path = self.write_orders(BUY_ROWS)
        points = sp.load_buy_points(path)
        self.assertEqual([p["code"] for p in points], ["000858", "600036", "600519"])
        self.assertEqual([p["date"] for p in points],
                         ["2020-01-02", "2020-01-03", "2020-01-05"])
        # 同一 (code, date) 只留一条
        self.assertEqual(len({(p["code"], p["date"]) for p in points}), len(points))
        # 纯卖出标的不能混进来
        self.assertNotIn("000001", [p["code"] for p in points])

    def test_limit_applies_after_sort(self):
        # 文件顺序是晚→早，limit=2 必须给最早的兩个，而不是文件里前两个。
        path = self.write_orders(BUY_ROWS)
        points = sp.load_buy_points(path, limit=2)
        self.assertEqual([(p["date"], p["code"]) for p in points],
                         [("2020-01-02", "000858"), ("2020-01-03", "600036")])

    def test_codes_and_date_range_filters(self):
        path = self.write_orders(BUY_ROWS)
        points = sp.load_buy_points(path, codes=["600519"], start="2020-01-04",
                                    end="2020-01-05")
        self.assertEqual([p["code"] for p in points], ["600519"])
        points = sp.load_buy_points(path, start="2020-01-03", end="2020-01-03")
        self.assertEqual([p["code"] for p in points], ["600036"])

    def test_empty_after_filter_raises(self):
        path = self.write_orders(BUY_ROWS)
        with self.assertRaises(cal.OrdersError):
            sp.load_buy_points(path, codes=["999999"])

    def test_invalid_date_filter_raises(self):
        path = self.write_orders(BUY_ROWS)
        with self.assertRaises(cal.OrdersError):
            sp.load_buy_points(path, start="2020-13-01")


# ── 5. 汇总 ───────────────────────────────────────────────────────────

class SummarizeTests(unittest.TestCase):
    @staticmethod
    def _row(*, agreement, chars_full=1000, chars_compact=800,
             latency_full=100.0, latency_compact=90.0,
             conf_full=0.6, conf_compact=0.7, tech_evaluable=True, error=""):
        return {
            "chars_full": chars_full, "chars_compact": chars_compact,
            "agreement": agreement, "tech_evaluable": tech_evaluable,
            "latency_ms_full": latency_full, "latency_ms_compact": latency_compact,
            "conf_full": conf_full, "conf_compact": conf_compact,
            "error": error, "news_mode": "unavailable_historical",
        }

    def test_mixed_actions_agree_and_changes(self):
        rows = [
            self._row(agreement=True),
            self._row(agreement=True),
            self._row(agreement=False),
        ]
        summary = sp.summarize(rows)
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["n_compared"], 3)
        self.assertEqual(summary["agree"], 2)
        self.assertEqual(summary["action_changes"], 1)
        self.assertEqual(summary["agree_pct"], 66.7)
        self.assertEqual(summary["chars_full"], 1000.0)
        self.assertEqual(summary["chars_compact"], 800.0)
        self.assertEqual(summary["reduction_pct"], 20.0)
        self.assertEqual(summary["latency_full"], 100.0)
        self.assertEqual(summary["latency_compact"], 90.0)
        self.assertAlmostEqual(summary["conf_delta"], 0.1)
        # 静态头的压缩目标独立于「整份 prompt 只省 20%」。
        self.assertGreaterEqual(summary["head_reduction_pct"], 40.0)
        self.assertLessEqual(summary["head_reduction_pct"], 60.0)
        self.assertGreaterEqual(summary["preamble_rule_reduction_pct"], 40.0)
        self.assertLessEqual(summary["preamble_rule_reduction_pct"], 60.0)

    def test_empty_rows_do_not_crash(self):
        summary = sp.summarize([])
        self.assertEqual(summary["n"], 0)
        self.assertEqual(summary["n_compared"], 0)
        self.assertEqual(summary["agree"], 0)
        self.assertEqual(summary["action_changes"], 0)
        self.assertIsNone(summary["agree_pct"])
        self.assertIsNone(summary["chars_full"])
        self.assertIsNone(summary["reduction_pct"])
        self.assertIsNone(summary["latency_full"])
        # 静态头长度不依赖样本，永远可报。
        self.assertEqual(summary["head_chars_full"], len(sp.FULL_HEAD))

    def test_unusable_tech_points_are_reported_separately(self):
        rows = [
            self._row(agreement=True),
            self._row(agreement=True, tech_evaluable=False),
        ]
        summary = sp.summarize(rows)
        self.assertEqual(summary["agree_pct"], 100.0)
        self.assertEqual(summary["n_usable"], 1)
        self.assertEqual(summary["agree_pct_usable"], 100.0)
        self.assertEqual(summary["n_no_data"], 1)


# ── 6. CLI / 编排 ─────────────────────────────────────────────────────

def _three_orders():
    return {"orders": [
        {"date": "2020-01-05", "code": "600519", "action": "买入",
         "price": 1500.0, "name": "贵州茅台"},
        {"date": "2020-01-04", "code": "000858", "action": "买入",
         "price": 120.0, "name": "五粮液"},
        {"date": "2020-01-06", "code": "600036", "action": "买入",
         "price": 40.0, "name": "招商银行"},
    ]}


AGREE_ACTIONS = {
    ("600519", "full"): ("买入", 0.62),
    ("600519", "compact"): ("买入", 0.70),
    ("000858", "full"): ("持有", 0.55),
    ("000858", "compact"): ("持有", 0.50),
    ("600036", "full"): ("买入", 0.66),
    ("600036", "compact"): ("持有", 0.52),
}


class CliTests(_AbPromptTempDirCase):
    def _path(self) -> str:
        return self.write_orders(_three_orders()["orders"])

    def test_dry_run_never_calls_model(self):
        boom = mock.MagicMock(side_effect=AssertionError("dry-run 不该调模型"))
        with _boundaries(llm=boom) as env:
            code, rows, summary, _ = _run_main(
                ["--orders", self._path(), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(env["llm"].call_count, 0)
        self.assertEqual(len(rows), 3)
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["n_compared"], 0)
        self.assertIsNotNone(summary["reduction_pct"])
        for row in rows:
            self.assertIsNone(row["action_full"])
            self.assertIsNone(row["action_compact"])
            self.assertIsNone(row["latency_ms_full"])
            self.assertIsNone(row["agreement"])
            self.assertLessEqual(row["chars_compact"], row["chars_full"])

    def test_dry_run_does_not_read_llm_config(self):
        def boom():
            raise AssertionError("dry-run 不该读 llm 配置")

        with _boundaries():
            with mock.patch("backend.config.get_llm_config", side_effect=boom):
                code, rows, _, _ = _run_main(
                    ["--orders", self._path(), "--dry-run", "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 3)

    def test_alternating_order_and_agreement(self):
        with _boundaries(actions=AGREE_ACTIONS) as env:
            code, rows, summary, _ = _run_main(
                ["--orders", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        # 按日期排序后：点1 000858（full 先）、点2 600519（compact 先）、
        # 点3 600036（full 先）。
        self.assertEqual([(c["code"], c["arm"]) for c in env["calls"]], [
            ("000858", "full"), ("000858", "compact"),
            ("600519", "compact"), ("600519", "full"),
            ("600036", "full"), ("600036", "compact"),
        ])
        self.assertEqual([row["order"] for row in rows],
                         ["full_first", "compact_first", "full_first"])
        self.assertEqual(summary["n_compared"], 3)
        self.assertEqual(summary["agree"], 2)
        self.assertEqual(summary["action_changes"], 1)
        self.assertEqual([row["agreement"] for row in rows], [True, True, False])
        self.assertEqual(env["evaluate"].call_count, 3)
        self.assertEqual(env["llm"].call_count, 6)

    def test_as_of_date_and_history_are_passed(self):
        with _boundaries(actions=AGREE_ACTIONS, history=HISTORY) as env:
            code, rows, _, _ = _run_main(
                ["--orders", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        env["evaluate"].assert_has_calls([
            mock.call("000858", "stock", as_of_date="2020-01-04"),
            mock.call("600519", "stock", as_of_date="2020-01-05"),
            mock.call("600036", "stock", as_of_date="2020-01-06"),
        ])
        self.assertEqual([row["history_n"] for row in rows], [1, 1, 1])
        self.assertEqual([row["history_source"] for row in rows],
                         ["storage_asof"] * 3)
        # 历史结论真的进了 prompt（两臂都有）。
        for call in env["calls"]:
            self.assertIn("2020-01-02 10:30", call["prompt"])

    def test_historical_news_is_not_fetched(self):
        with _boundaries(actions=AGREE_ACTIONS) as env:
            code, rows, _, _ = _run_main(
                ["--orders", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual([row["news_mode"] for row in rows],
                         ["unavailable_historical"] * 3)
        self.assertEqual([row["news_mode"] for row in rows if row["news_mode"] == "live"], [])
        for call in env["calls"]:
            self.assertIn("未获取（没有新闻数据，不要当成中性偏正面）", call["prompt"])

    def test_json_report_written(self):
        target = self.tmp / "out" / "nested" / "report.json"
        with _boundaries(actions=AGREE_ACTIONS):
            code, rows, summary, err = _run_main(
                ["--orders", self._path(), "--json", str(target)])
        self.assertEqual(code, 0)
        self.assertTrue(target.is_file())
        self.assertIn("明细写入", err)
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["rows"]), 3)
        self.assertEqual(payload["summary"]["agree"], 2)
        self.assertEqual(payload["compact_head"], sp.COMPACT_HEAD)
        self.assertEqual(payload["calibration_text"], CAL_TEXT)
        self.assertFalse(payload["dry_run"])

    def test_quiet_suppresses_stderr(self):
        with _boundaries(actions=AGREE_ACTIONS):
            code, _, _, err = _run_main(["--orders", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_missing_orders_file_returns_2(self):
        code, rows, _, _ = _run_main(
            ["--orders", str(self.tmp / "nope.json")])
        self.assertEqual(code, 2)
        self.assertEqual(rows, [])

    def test_bad_limit_and_bad_date_return_2(self):
        path = self._path()
        code, _, _, _ = _run_main(["--orders", path, "--limit", "0", "--quiet"])
        self.assertEqual(code, 2)
        code, _, _, _ = _run_main(["--orders", path, "--start", "2020-13-01",
                                   "--quiet"])
        self.assertEqual(code, 2)

    def test_unknown_flag_returns_2(self):
        path = self._path()
        code, _, _, _ = _run_main(["--orders", path, "--nope", "--quiet"])
        self.assertEqual(code, 2)

    def test_prompt_shape_failure_exits_2(self):
        # build_variant 返回 None 必须是硬失败：静默退回 full 会造出两臂相同的假数据。
        with _boundaries(actions=AGREE_ACTIONS):
            with mock.patch.object(sp, "build_variant", return_value=None):
                code, _, _, err = _run_main(["--orders", self._path(), "--quiet"])
        self.assertEqual(code, 2)
        self.assertIn("build_variant 返回 None", err)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
