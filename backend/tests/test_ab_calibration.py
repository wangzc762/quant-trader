# -*- coding: utf-8 -*-
"""``ab_calibration`` 的离线单测：不联网、不连库、不读环境变量。

测的是**这个测量工具本身**能不能被信任，所以：

- ``load_orders`` / ``compact_prompt`` 是纯函数，直接用真实实现测，不 mock；
- ``compact_prompt`` 与生产 ``build_fast_prompt`` 的等价性，用**真实**的
  ``build_fast_prompt`` + 真实 ``PROMPT_RULE`` 断言（不 mock）—— 这是
  「str.replace 派生 compact 版」这个实现选择的唯一证据；
- 编排层只把三个**外部边界**（``evaluate_symbol`` 取 K 线/因子、
  ``build_fast_prompt`` 之外的取数、``_invoke_quick_llm`` 调模型）以及
  ``_review_calibration``（读复盘库）、``get_llm_config``（读 Mongo 密钥）、
  ``_set_env``（改进程环境变量）换成替身；决策点过滤、顺序交替、limit、一致率
  统计、dry-run 分流、退出码都是被测逻辑，一律跑真实代码。

覆盖：
1. orders 载入：只留买入、保序、limit 在买入过滤之后生效、脏行跳过、坏文件抛
   ``OrdersError``；
2. compact_prompt：非空替换、空 calibration 锚点插入、找不到文本/锚点报错；
3. 真实 build_fast_prompt 等价性（非空 + 空 calibration），以及锚点只出现一次；
4. CLI：缺参 / 文件不存在 / ``--limit 0`` 都返回 2；
5. 编排：交替顺序、limit 生效、3 点 2 一致 → 66.7%、dry-run 不调模型、
   类型映射、``--json`` 落盘、空 calibration 标 trivial、``--quiet`` 关 stderr。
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
from backend.engine.signal_history import PROMPT_RULE
from backend.scripts import ab_calibration as cal

# 生产 _review_calibration() 的一段真实输出（含两块战绩 + 置信度分档）。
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

LLM_CFG = {"provider": "test", "quick_model": "test-model",
           "base_url": "", "api_key": "test-key"}

BUY_ROWS = [
    {"date": "2026-01-05", "code": "600519", "action": "买入",
     "price": 1500.0, "name": "贵州茅台"},
    {"date": "2026-01-06", "code": "000858", "action": "卖出", "price": 120.0},
    {"date": "2026-01-07", "code": "600036", "action": "买入", "price": 40.0},
    # 带交易所后缀 / 纯数字日期：载入时必须归一，不能原样传给 as_of_date。
    {"date": "20260108", "code": "sh601318", "action": "买入", "price": 50.0},
]


# ── 替身 ──────────────────────────────────────────────────────────────

def _fake_build(**kw):
    """替身 build_fast_prompt：结构与生产一致（calibration 紧贴输出格式段）。"""
    payload = {"代码": kw["code"], "日期": kw["analysis_date"],
               "类型": kw["instrument_type"], "现价": kw["price"]}
    return ("前置指令" + kw["prompt_rule"] + kw["calibration"]
            + cal.OUTPUT_SPEC_ANCHOR + "：\n{}\n\n输入JSON：\n"
            + json.dumps(payload, ensure_ascii=False))


def _fake_llm(action_map, calls):
    """按 (代码, 臂) 返回固定动作；臂由 prompt 里有没有固定句判定。"""
    def fake(prompt, llm_cfg, *args, **kwargs):
        arm = "compact" if cal.COMPACT_CALIBRATION in prompt else "full"
        payload = json.loads(prompt.split("输入JSON：\n", 1)[1])
        code = payload["代码"]
        calls.append({"code": code, "arm": arm, "prompt": prompt})
        action, conf = action_map.get((code, arm), ("持有", 0.5))
        return ({"action": action, "confidence": conf, "target_price": None,
                 "risk_score": 0.5, "reasoning": "测试替身"}, "test-model", "")
    return fake


@contextlib.contextmanager
def _boundaries(*, calibration=CAL_TEXT, actions=None, kind_fn=None,
                eval_side_effect=None, llm_side_effect=None,
                llm_cfg_side_effect=None):
    """把 DB / 网络 / 模型 / 进程环境这几个外部边界换掉，其余逻辑全跑真实代码。"""
    actions = actions or {}
    calls: list = []
    llm = mock.MagicMock(
        side_effect=llm_side_effect if llm_side_effect is not None
        else _fake_llm(actions, calls))
    if llm_cfg_side_effect is None:
        cfg_patch = mock.patch("backend.config.get_llm_config",
                               return_value=LLM_CFG)
    else:
        cfg_patch = mock.patch("backend.config.get_llm_config",
                               side_effect=llm_cfg_side_effect)
    with mock.patch("backend.engine.qbot_strategies.evaluate_symbol") as ev, \
            mock.patch("backend.engine.analyst.build_fast_prompt",
                       side_effect=_fake_build) as bf, \
            mock.patch("backend.engine.analyst._invoke_quick_llm", llm), \
            mock.patch("backend.engine.analyst._review_calibration",
                       return_value=calibration) as rc, \
            mock.patch("backend.engine.analyst._set_env"), \
            mock.patch("backend.engine.instrument_kind.kind",
                       side_effect=kind_fn or (lambda code: "stock")), \
            cfg_patch:
        ev.side_effect = (eval_side_effect
                          or (lambda code, instrument_type, **kw: dict(TECH)))
        yield {"evaluate": ev, "build": bf, "llm": llm,
               "review": rc, "calls": calls}


def _run_main(argv):
    """跑 main()，返回 (退出码, 每点 JSON 行, 汇总, stderr 文本)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cal.main(argv)
    lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
    rows = [json.loads(ln) for ln in lines[:-1]]
    summary = json.loads(lines[-1]) if lines else {}
    return code, rows, summary, err.getvalue()


def _real_prompt(calibration: str) -> str:
    """用**真实** build_fast_prompt 拼一份 prompt（除 calibration 外全部固定）。"""
    return analyst.build_fast_prompt(
        code="600519", name="贵州茅台", instrument_type="stock",
        analysis_date="2026-01-05", price=1500.0,
        tech=TECH, news={"score": None, "summary": "", "headlines": []},
        history=[], calibration=calibration, prompt_rule=PROMPT_RULE,
    )


class _TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ab_cal_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_orders(self, payload, name="orders.json") -> str:
        path = self.tmp / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def write_raw(self, text, name="orders.json") -> str:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)


# ── 1. orders 载入 ────────────────────────────────────────────────────

class LoadOrdersTests(_TmpDirCase):
    """只取「买入」单、保序、limit 按决策点截断、坏文件抛 OrdersError。"""

    def test_only_buy_orders_kept_in_file_order(self):
        path = self.write_orders({"orders": BUY_ROWS})
        points = cal.load_orders(path, limit=10)
        self.assertEqual([p["code"] for p in points],
                         ["600519", "600036", "601318"])
        # date / code 都归一过了：20260108 → 2026-01-08，sh601318 → 601318
        self.assertEqual([p["date"] for p in points],
                         ["2026-01-05", "2026-01-07", "2026-01-08"])
        self.assertEqual(points[0]["name"], "贵州茅台")
        # 卖出单不参与，也不能因为它在中间而打乱顺序
        self.assertNotIn("000858", [p["code"] for p in points])

    def test_limit_counts_buy_points_not_raw_rows(self):
        rows = ([{"date": "2026-02-01", "code": "000001", "action": "卖出"}] * 3
                + [{"date": "2026-02-02", "code": "600000", "action": "买入"},
                   {"date": "2026-02-03", "code": "600004", "action": "买入"},
                   {"date": "2026-02-04", "code": "600006", "action": "买入"}])
        points = cal.load_orders(self.write_orders({"orders": rows}), limit=2)
        self.assertEqual(len(points), 2)
        self.assertEqual([p["code"] for p in points], ["600000", "600004"])

    def test_limit_none_keeps_all_points(self):
        points = cal.load_orders(self.write_orders({"orders": BUY_ROWS}), limit=None)
        self.assertEqual(len(points), 3)

    def test_limit_must_be_positive(self):
        path = self.write_orders({"orders": BUY_ROWS})
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(path, limit=0)

    def test_missing_file_raises_orders_error(self):
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(str(self.tmp / "nope.json"))

    def test_invalid_json_raises_orders_error(self):
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(self.write_raw("{not json"))

    def test_top_level_must_be_object(self):
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(self.write_orders([{"action": "买入"}]))

    def test_orders_field_must_be_list(self):
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(self.write_orders({"orders": {"a": 1}}))

    def test_dirty_rows_are_skipped_not_fatal(self):
        rows = [
            {"date": "2026-01-05", "action": "买入"},                  # 缺 code
            {"code": "600519", "action": "买入"},                      # 缺 date
            {"date": "2026-02-30", "code": "600036", "action": "买入"},  # 非法日期
            "不是对象",                                                 # 非 dict
            {"date": "2026-01-09", "code": "600887", "action": "买入"},
        ]
        points = cal.load_orders(self.write_orders({"orders": rows}))
        self.assertEqual([p["code"] for p in points], ["600887"])

    def test_utf8_bom_file_is_accepted(self):
        # Windows 导出（PowerShell 5.1 / Excel）常带 BOM：带 BOM 不是坏文件，
        # 不能因为一个不可见字节就让整份回测样本跑不起来。
        path = self.tmp / "bom.json"
        body = json.dumps({"orders": BUY_ROWS}, ensure_ascii=False).encode("utf-8")
        path.write_bytes(b"\xef\xbb\xbf" + body)
        self.assertEqual([p["code"] for p in cal.load_orders(str(path))],
                         ["600519", "600036", "601318"])

    def test_no_buy_points_raises_orders_error(self):
        rows = [{"date": "2026-01-05", "code": "600519", "action": "卖出"}]
        with self.assertRaises(cal.OrdersError):
            cal.load_orders(self.write_orders({"orders": rows}))


# ── 2. compact_prompt ─────────────────────────────────────────────────

class CompactPromptTests(unittest.TestCase):
    """校准段替换：非空走文本替换，空走锚点插入，结构不符必须报错。"""

    def test_replaces_nonempty_calibration_and_keeps_rest(self):
        full = "前面" + CAL_TEXT + cal.OUTPUT_SPEC_ANCHOR + "后面"
        got = cal.compact_prompt(full, CAL_TEXT)
        self.assertEqual(got, "前面" + cal.COMPACT_CALIBRATION
                         + cal.OUTPUT_SPEC_ANCHOR + "后面")
        self.assertNotIn(CAL_TEXT, got)
        self.assertNotIn("命中率 43%", got)

    def test_empty_calibration_inserts_at_output_spec_anchor(self):
        full = "前面" + cal.OUTPUT_SPEC_ANCHOR + "后面"
        got = cal.compact_prompt(full, "")
        self.assertEqual(got, "前面" + cal.COMPACT_CALIBRATION
                         + cal.OUTPUT_SPEC_ANCHOR + "后面")
        # 只插一次，且没有把全文复制一遍
        self.assertEqual(got.count(cal.COMPACT_CALIBRATION), 1)
        self.assertEqual(len(got), len(full) + len(cal.COMPACT_CALIBRATION))

    def test_raises_when_calibration_text_not_in_prompt(self):
        full = "前面" + cal.OUTPUT_SPEC_ANCHOR + "后面"
        with self.assertRaises(cal.PromptShapeError):
            cal.compact_prompt(full, CAL_TEXT)

    def test_raises_when_no_calibration_and_no_anchor(self):
        with self.assertRaises(cal.PromptShapeError):
            cal.compact_prompt("完全认不出的 prompt", "")

    def test_raises_on_empty_prompt(self):
        with self.assertRaises(cal.PromptShapeError):
            cal.compact_prompt("", CAL_TEXT)


class RealPromptEquivalenceTests(unittest.TestCase):
    """用真实 build_fast_prompt 证明 str.replace 派生与「再拼一次」完全等价。

    这是 compact 实现方式的唯一证据：如果生产改了拼接顺序/转义方式，这两条会
    先红，而不是让 A/B 静默测出「两版一样」。
    """

    def test_anchor_appears_once_and_calibration_sits_right_before_it(self):
        full = _real_prompt(CAL_TEXT)
        self.assertEqual(full.count(cal.OUTPUT_SPEC_ANCHOR), 1)
        anchor_at = full.index(cal.OUTPUT_SPEC_ANCHOR)
        cal_at = full.index(CAL_TEXT)
        self.assertEqual(cal_at + len(CAL_TEXT), anchor_at)

    def test_equivalence_with_nonempty_calibration(self):
        full = _real_prompt(CAL_TEXT)
        got = cal.compact_prompt(full, CAL_TEXT)
        want = _real_prompt(cal.COMPACT_CALIBRATION)
        self.assertEqual(got, want)
        self.assertLess(len(got), len(full))

    def test_equivalence_with_empty_calibration(self):
        full = _real_prompt("")
        got = cal.compact_prompt(full, "")
        want = _real_prompt(cal.COMPACT_CALIBRATION)
        self.assertEqual(got, want)
        # 空 calibration 时 compact 版反而更长：多了一句固定话术
        self.assertGreater(len(got), len(full))


# ── 3. CLI 退出码 ─────────────────────────────────────────────────────

class CliExitCodeTests(_TmpDirCase):
    def test_main_without_args_returns_2(self):
        # argparse 的 error() 被换成异常，main 必须返回 2 而不是 SystemExit
        self.assertEqual(cal.main([]), 2)

    def test_main_missing_orders_file_returns_2(self):
        code, rows, summary, _ = _run_main(
            ["--orders-json", str(self.tmp / "nope.json")])
        self.assertEqual(code, 2)
        self.assertEqual(rows, [])

    def test_main_limit_zero_returns_2(self):
        path = self.write_orders({"orders": BUY_ROWS})
        self.assertEqual(cal.main(["--orders-json", path, "--limit", "0"]), 2)

    def test_main_unknown_flag_returns_2(self):
        path = self.write_orders({"orders": BUY_ROWS})
        self.assertEqual(cal.main(["--orders-json", path, "--nope"]), 2)


# ── 4. 编排：交替 / limit / 一致率 / dry-run / 映射 / 落盘 ────────────

def _three_orders() -> dict:
    return {"orders": [
        {"date": "2026-01-05", "code": "600519", "action": "买入",
         "price": 1500.0, "name": "贵州茅台"},
        {"date": "2026-01-06", "code": "000858", "action": "买入",
         "price": 120.0, "name": "五粮液"},
        {"date": "2026-01-07", "code": "600036", "action": "买入",
         "price": 40.0, "name": "招商银行"},
    ]}


# 3 个点里 2 个一致（600519、000858 一致；600036 两臂不同）→ 66.7%
AGREE_ACTIONS = {
    ("600519", "full"): ("买入", 0.62),
    ("600519", "compact"): ("买入", 0.70),
    ("000858", "full"): ("持有", 0.55),
    ("000858", "compact"): ("持有", 0.50),
    ("600036", "full"): ("买入", 0.66),
    ("600036", "compact"): ("持有", 0.52),
}


class OrchestrationTests(_TmpDirCase):
    def _path(self) -> str:
        return self.write_orders(_three_orders())

    def test_alternating_order_full_first_on_odd_points(self):
        with _boundaries(actions=AGREE_ACTIONS) as env:
            code, rows, summary, _ = _run_main(
                ["--orders-json", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        # 顺序：点1 full→compact，点2 compact→full，点3 full→compact
        self.assertEqual([(c["code"], c["arm"]) for c in env["calls"]], [
            ("600519", "full"), ("600519", "compact"),
            ("000858", "compact"), ("000858", "full"),
            ("600036", "full"), ("600036", "compact"),
        ])
        self.assertEqual([r["order"] for r in rows],
                         ["full_first", "compact_first", "full_first"])
        # 交替必须是「同一份 prompt 的两臂」：每点的两臂 prompt 长度差恒等于
        # 校准段与固定句的长度差（说明除 calibration 外没有别的东西变了）
        for r in rows:
            self.assertEqual(r["chars_delta"],
                             len(cal.COMPACT_CALIBRATION) - len(CAL_TEXT))

    def test_limit_caps_points_and_model_calls(self):
        with _boundaries(actions=AGREE_ACTIONS) as env:
            code, rows, summary, _ = _run_main(
                ["--orders-json", self._path(), "--limit", "2", "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(summary["n_points"], 2)
        self.assertEqual([c["code"] for c in env["calls"]],
                         ["600519", "600519", "000858", "000858"])
        self.assertEqual(env["evaluate"].call_count, 2)
        self.assertEqual(env["llm"].call_count, 4)

    def test_agreement_two_of_three_is_66_7_pct(self):
        with _boundaries(actions=AGREE_ACTIONS):
            code, rows, summary, _ = _run_main(
                ["--orders-json", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(summary["n_compared"], 3)
        self.assertEqual(summary["n_agree"], 2)
        self.assertEqual(summary["agreement_pct"], 66.7)
        self.assertEqual([r["agreement"] for r in rows], [True, True, False])
        # 置信度差：compact − full = (+0.08, −0.05, −0.14) → 均值 −0.0367
        self.assertAlmostEqual(summary["avg_conf_delta"], -0.0367, places=4)

    def test_dry_run_reports_chars_and_never_calls_model(self):
        with _boundaries(actions=AGREE_ACTIONS,
                         llm_side_effect=AssertionError("dry-run 不该调模型")) as env:
            code, rows, summary, _ = _run_main(
                ["--orders-json", self._path(), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(env["llm"].call_count, 0)
        self.assertEqual(env["build"].call_count, 3)
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r["chars_delta"],
                             len(cal.COMPACT_CALIBRATION) - len(CAL_TEXT))
            self.assertIsNone(r["action_full"])
            self.assertIsNone(r["action_compact"])
            self.assertIsNone(r["latency_ms_full"])
            self.assertIsNone(r["agreement"])
            self.assertFalse(r["trivial"])
        self.assertEqual(summary["n_compared"], 0)
        self.assertIsNone(summary["agreement_pct"])

    def test_dry_run_never_reads_llm_config(self):
        # dry-run 必须在碰 Mongo 密钥之前就短路：密钥此刻不可读也不能影响出数。
        def boom():
            raise RuntimeError("dry-run 不该读 llm 配置")

        with _boundaries(actions=AGREE_ACTIONS, llm_cfg_side_effect=boom) as env:
            code, rows, summary, _ = _run_main(
                ["--orders-json", self._path(), "--dry-run", "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 3)
        self.assertEqual(env["llm"].call_count, 0)

    def test_instrument_type_mapped_and_as_of_date_passed(self):
        path = self.write_orders({"orders": [
            {"date": "2026-01-05", "code": "510880", "action": "买入", "price": 3.2},
            {"date": "2026-03-09", "code": "600519", "action": "买入", "price": 1500.0},
        ]})
        kind_fn = lambda code: "etf" if code == "510880" else "unknown"  # noqa: E731

        def eval_fn(code, instrument_type, *, as_of_date=None):
            return dict(TECH)

        with _boundaries(actions={}, kind_fn=kind_fn, eval_side_effect=eval_fn) as env:
            code, rows, _, _ = _run_main(["--orders-json", path, "--quiet"])
        self.assertEqual(code, 0)
        env["evaluate"].assert_has_calls([
            mock.call("510880", "etf", as_of_date="2026-01-05"),
            mock.call("600519", "stock", as_of_date="2026-03-09"),
        ])
        self.assertEqual([r["instrument_type"] for r in rows], ["etf", "stock"])

    def test_no_data_points_do_not_count_as_evidence(self):
        # evaluable=False（K线不足）时两臂都被迫中性 → 恒 same，会伪造「无影响」。
        # 这里 600519 就是这种点：整体一致率 66.7%，但可用点只有 50%。
        actions = dict(AGREE_ACTIONS)
        actions[("600519", "full")] = ("持有", 0.5)
        actions[("600519", "compact")] = ("持有", 0.5)

        def eval_fn(code, instrument_type, *, as_of_date=None):
            tech = dict(TECH)
            if code == "600519":
                tech.update({"evaluable": False, "data_gap": "bars",
                             "summary": "历史K线不足，暂按中性处理", "signals": []})
            return tech

        with _boundaries(actions=actions, eval_side_effect=eval_fn):
            code, rows, summary, err = _run_main(["--orders-json", self._path()])
        self.assertEqual(code, 0)
        self.assertEqual([r["tech_evaluable"] for r in rows], [False, True, True])
        self.assertEqual([r["tech_data_gap"] for r in rows], ["bars", "", ""])
        self.assertEqual(summary["n_no_data"], 1)
        self.assertEqual(summary["n_usable"], 2)
        self.assertEqual(summary["agreement_pct"], 66.7)        # 含不可用点
        self.assertEqual(summary["agreement_pct_usable"], 50.0)  # 只算可用点
        self.assertIn("技术面不可用", err)

    def test_json_report_written(self):
        target = self.tmp / "out" / "nested" / "report.json"
        with _boundaries(actions=AGREE_ACTIONS):
            code, rows, summary, err = _run_main(
                ["--orders-json", self._path(), "--json", str(target)])
        self.assertEqual(code, 0)
        self.assertTrue(target.is_file())
        self.assertIn("明细写入", err)
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["rows"]), 3)
        self.assertEqual(payload["summary"]["agreement_pct"], 66.7)
        self.assertEqual(payload["calibration_chars"], len(CAL_TEXT))
        self.assertEqual(payload["calibration_text"], CAL_TEXT)
        self.assertEqual(payload["compact_calibration"], cal.COMPACT_CALIBRATION)
        self.assertFalse(payload["dry_run"])

    def test_empty_calibration_marks_trivial_and_hides_agreement(self):
        # 复盘不可用时 _review_calibration() 返回 ""：full 版没有校准段。
        # 这时两臂仍有一句固定话术的差别，但 agreement 不构成「校准段无影响」的证据。
        with _boundaries(calibration="", actions=AGREE_ACTIONS):
            code, rows, summary, err = _run_main(
                ["--orders-json", self._path()])
        self.assertEqual(code, 0)
        self.assertTrue(all(r["trivial"] for r in rows))
        self.assertEqual(summary["n_trivial"], 3)
        self.assertEqual(summary["n_compared"], 3)
        self.assertEqual(summary["n_compared_nontrivial"], 0)
        self.assertIsNone(summary["agreement_pct_nontrivial"])
        self.assertIn("trivial", err)

    def test_quiet_suppresses_stderr_progress(self):
        with _boundaries(actions=AGREE_ACTIONS):
            code, rows, summary, err = _run_main(
                ["--orders-json", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_point_failure_does_not_abort_run(self):
        calls = {"n": 0}

        def flaky_build(**kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("这一点的 prompt 拼不出来")
            return _fake_build(**kw)

        with _boundaries(actions=AGREE_ACTIONS) as env:
            with mock.patch("backend.engine.analyst.build_fast_prompt",
                            side_effect=flaky_build):
                code, rows, summary, _ = _run_main(
                    ["--orders-json", self._path(), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 3)
        self.assertIn("这一点的 prompt 拼不出来", rows[1]["error"])
        self.assertIsNone(rows[1]["agreement"])
        self.assertEqual(summary["n_compared"], 2)

    def test_prompt_shape_error_exits_2(self):
        # build_fast_prompt 不再原样包含 calibration（比如被截断）：必须硬失败，
        # 不能静默产出一份「两版一样」的假数据。
        def broken_build(**kw):
            return "没有校准段的 prompt" + cal.OUTPUT_SPEC_ANCHOR

        with _boundaries(actions=AGREE_ACTIONS):
            with mock.patch("backend.engine.analyst.build_fast_prompt",
                            side_effect=broken_build):
                code, rows, _, err = _run_main(
                    ["--orders-json", self._path(), "--quiet"])
        self.assertEqual(code, 2)
        self.assertIn("找不到 calibration", err)


class UsageSceneTagTests(_TmpDirCase):
    """scene 打标必须是**可还原**的进程级改动。

    回归：``_tag_usage_scene`` 早期只包装不还原，导致同进程里后续任何
    ``_record_llm(..., "fast_quick", ...)`` 都被记成 ``ab_fast_quick``——
    实测把 ``test_prompt_budget`` 的用量断言弄挂（模块间执行顺序一变就红）。
    """

    def _path(self) -> str:
        return self.write_orders(_three_orders())

    def test_tag_prefixes_scene_and_restore_puts_it_back(self):
        recorded = []

        def original(*args, **kwargs):
            recorded.append((args, kwargs))
            return True

        module = mock.Mock(_record_llm=original)
        restore = cal._tag_usage_scene(module)

        module._record_llm("model", {}, "deep_signal", 1200, 10, 20, True, None)
        self.assertEqual(recorded[-1][0][2], "ab_deep_signal")

        restore()
        self.assertIs(module._record_llm, original)
        module._record_llm("model", {}, "fast_quick", 900, 5, 9, True, None)
        self.assertEqual(recorded[-1][0][2], "fast_quick")

    def test_restore_is_idempotent_and_tag_is_idempotent(self):
        recorded = []
        module = mock.Mock(_record_llm=lambda *a, **k: recorded.append(a))
        first = cal._tag_usage_scene(module)
        second = cal._tag_usage_scene(module)   # 已经打过标：不能套两层 ab_ab_
        module._record_llm("m", {}, "fast_quick", 1, 2, 3, True, None)
        self.assertEqual(recorded[-1][2], "ab_fast_quick")
        second()
        first()
        first()
        module._record_llm("m", {}, "fast_quick", 1, 2, 3, True, None)
        self.assertEqual(recorded[-1][2], "fast_quick")

    def test_main_restores_record_llm_after_run(self):
        # 走一遍真实 main()：跑完 analyst._record_llm 不能还挂着 ab_ 包装。
        with _boundaries(actions=AGREE_ACTIONS):
            before = analyst._record_llm
            code, _, _, _ = _run_main(
                ["--orders-json", self._path(), "--quiet"])
            after = analyst._record_llm
        self.assertEqual(code, 0)
        self.assertIs(after, before)
        self.assertFalse(getattr(after, "_ab_calibration_tagged", False))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
