# -*- coding: utf-8 -*-
"""``ab_history_replay`` 的离线单测：解析 / 跳过 / prompt 只差 history / 一致率。

覆盖（对应任务要求的四项）：
1. orders JSON 的两种形态（裸数组、``{"orders": [...]}``）都能解析；
2. ``evaluable=False``（以及 K 线 < 35 根）的点被跳过并计数，且**不调模型**；
3. full / bare 两版 prompt 只有 ``历史结论`` 段不同（真实 ``build_fast_prompt``
   + 轻量假数据，``_invoke_quick_llm`` 打桩，不联网）；
4. 汇总一致率按 2/4 计算正确，失败点不进分母。

另外锁两条最容易回归的约束：
5. as-of 历史只取 ``created_at < 回放日`` 的记录 —— 未来与当日结论一律不取；
6. 参数/文件错误 ``main()`` 返回 2，模型失败只计数不中断。
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch

from backend.engine import analyst
from backend.engine import signal_history
from backend.scripts import ab_history_replay as replay

TECH_OK = {
    "score": 0.623,
    "summary": "均线/EMA、KDJ+MACD 给出偏多信号，RSRS 偏弱",
    "signals": [
        {"name": "均线/EMA", "vote": 1, "reason": "价格站上 20 日线"},
        {"name": "RSRS择时", "vote": -1, "reason": "阻力支撑偏弱"},
    ],
    "coverage": 0.857,
    "evaluable": True,
    "data_gap": None,
}

ORDERS = [
    {"date": "2024-05-06", "code": "600519", "action": "买入",
     "price": 1680.5, "features": {"score": 0.62}},
    {"date": "2024-05-08", "code": "000858", "action": "卖出", "price": 152.3},
    {"date": "2024-05-09", "code": "600036", "action": "持有", "price": 35.1},
]

HISTORY = [{
    "时间": "2024-05-03 09:30", "结论": "买入", "置信": 0.6,
    "理由": "均线多头排列",
}]


def _write_json(directory: str, payload, name: str = "orders.json") -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def _decisions(*actions):
    """按顺序返回 (action, confidence) 的假模型输出。"""
    queue = list(actions)

    def _invoke(prompt, llm_cfg, prompt_sections=None):
        action, conf = queue.pop(0)
        return ({"action": action, "confidence": conf}, "fake-model", "")

    return _invoke


class LoadOrdersTests(unittest.TestCase):
    """orders JSON 解析：两种顶层形态 + 结构错误的报错路径。"""

    def test_plain_list_is_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            path = _write_json(td, ORDERS)
            raw = replay.load_orders(path)
        self.assertEqual(len(raw), 3)
        self.assertEqual(raw[0]["code"], "600519")

    def test_object_with_orders_key_is_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            path = _write_json(td, {"meta": {"since": "2024-01-01"},
                                    "orders": ORDERS})
            raw = replay.load_orders(path)
        self.assertEqual([r["code"] for r in raw],
                         ["600519", "000858", "600036"])

    def test_utf8_bom_is_tolerated(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bom.json")
            with open(path, "w", encoding="utf-8-sig") as f:
                json.dump(ORDERS, f, ensure_ascii=False)
            raw = replay.load_orders(path)
        self.assertEqual(len(raw), 3)

    def test_missing_file_raises_orders_error(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(replay.OrdersError):
                replay.load_orders(os.path.join(td, "不存在.json"))

    def test_invalid_json_raises_orders_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{不是JSON")
            with self.assertRaises(replay.OrdersError):
                replay.load_orders(path)

    def test_object_without_orders_key_raises(self):
        with tempfile.TemporaryDirectory() as td:
            path = _write_json(td, {"trades": ORDERS})
            with self.assertRaises(replay.OrdersError):
                replay.load_orders(path)

    def test_orders_must_be_list(self):
        with tempfile.TemporaryDirectory() as td:
            path = _write_json(td, {"orders": {"bad": True}})
            with self.assertRaises(replay.OrdersError):
                replay.load_orders(path)


class NormalizePointsTests(unittest.TestCase):
    """只回放买/卖点：日期、代码、动作都要归一化，坏项跳过而不是整轮失败。"""

    def test_buy_sell_kept_hold_and_bad_items_skipped(self):
        orders = ORDERS + [
            {"date": "20240510", "code": "600519.SH", "action": "BUY",
             "price": "1700"},
            {"date": "2024-05-11", "code": "600519", "action": "加仓"},
            {"date": "2024-05-12", "code": "600519"},
            {"date": "不是日期", "code": "600519", "action": "买入"},
            # 港股 5 位：不带市场类型会错配成 000700，必须当坏项
            {"date": "2024-05-13", "code": "00700.HK", "action": "买入"},
            "不是对象",
        ]
        points, skipped, samples = replay._normalize_points(orders)
        self.assertEqual([p["action"] for p in points],
                         ["买入", "卖出", "买入"])
        self.assertEqual(points[-1]["date"], "2024-05-10")
        self.assertEqual(points[-1]["code"], "600519")
        self.assertEqual(points[-1]["price"], 1700.0)
        self.assertEqual(skipped.get("hold"), 1)
        # 「加仓」是未知动作，缺 action 字段同样算 bad_action
        self.assertEqual(skipped.get("bad_action"), 2)
        self.assertEqual(skipped.get("bad_code"), 1)
        self.assertEqual(skipped.get("bad_date"), 1)
        self.assertEqual(skipped.get("bad_order"), 1)
        self.assertTrue(samples)


class SkipTests(unittest.TestCase):
    """数据不足（K 线 < 35 / evaluable=False）不参与一致率，也不调模型。"""

    def _run(self, points, bars, tech=None):
        with patch.object(replay, "_fetch_bars", return_value=bars), \
                patch.object(replay, "_evaluate",
                             return_value=tech or TECH_OK), \
                patch.object(replay, "_history_as_of",
                             return_value=([], "empty")), \
                patch.object(replay, "_call_llm",
                             side_effect=AssertionError("数据不足不该调模型")):
            return replay.run_replay(points, {"quick_model": "fake-model"},
                                     calibration="")

    def test_short_bars_are_skipped(self):
        points, _, _ = replay._normalize_points(ORDERS[:1])
        out = self._run(points, bars=list(range(34)))
        self.assertEqual(out["skipped"].get("bars_lt_35"), 1)
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["summary"]["n"], 0)
        self.assertEqual(out["history_sources"], {})

    def test_missing_bars_are_skipped(self):
        points, _, _ = replay._normalize_points(ORDERS[:1])
        out = self._run(points, bars=None)
        self.assertEqual(out["skipped"].get("bars_lt_35"), 1)
        self.assertEqual(out["n_points"], 1)

    def test_unevaluable_symbol_is_skipped(self):
        points, _, _ = replay._normalize_points(ORDERS[:1])
        tech = {"score": 0.5, "evaluable": False, "data_gap": "bars",
                "summary": "历史K线不足", "signals": []}
        out = self._run(points, bars=list(range(60)), tech=tech)
        self.assertEqual(out["skipped"].get("unevaluable"), 1)
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["history_sources"], {})


class PromptParityTests(unittest.TestCase):
    """两版 prompt 除 ``历史结论`` 外逐字节相同；模型只被打桩，不联网。"""

    def test_full_and_bare_differ_only_in_history(self):
        points, _, _ = replay._normalize_points(ORDERS[:1])
        prompts = []
        decisions = _decisions(("买入", 0.82), ("持有", 0.55))

        def _invoke(prompt, llm_cfg, prompt_sections=None):
            prompts.append(prompt)
            return decisions(prompt, llm_cfg, prompt_sections)

        with patch.object(replay, "_fetch_bars", return_value=list(range(60))), \
                patch.object(replay, "_evaluate", return_value=TECH_OK), \
                patch.object(replay, "_history_as_of",
                             return_value=(HISTORY, "storage_asof")), \
                patch.object(analyst, "_invoke_quick_llm",
                             side_effect=_invoke):
            out = replay.run_replay(points, {"quick_model": "fake-model"},
                                    calibration="")

        self.assertEqual(len(prompts), 2)
        full, bare = prompts
        # 指令、校准、输出格式、输入 JSON 的元信息前缀必须完全一致
        self.assertEqual(full.split("输入JSON：\n", 1)[0],
                         bare.split("输入JSON：\n", 1)[0])

        payload_full = json.loads(full.split("输入JSON：\n", 1)[1])
        payload_bare = json.loads(bare.split("输入JSON：\n", 1)[1])
        self.assertEqual(payload_full["历史结论"], HISTORY)
        self.assertEqual(payload_bare["历史结论"], [])
        payload_full.pop("历史结论")
        payload_bare.pop("历史结论")
        self.assertEqual(payload_full, payload_bare)

        # 新闻两版必须一致（固定中性占位），且日期/价格都是回放当日
        self.assertEqual(payload_full["新闻情绪分"], 0.0)
        self.assertEqual(payload_full["日期"], "2024-05-06")
        self.assertEqual(payload_full["现价"], 1680.5)

        self.assertEqual(out["history_sources"], {"storage_asof": 1})
        row = out["rows"][0]
        self.assertEqual(row["hist_n"], 1)
        self.assertEqual(row["chars_full"], len(full))
        self.assertEqual(row["chars_bare"], len(bare))
        self.assertLess(row["chars_bare"], row["chars_full"])
        self.assertEqual(row["action_full"], "买入")
        self.assertEqual(row["action_bare"], "持有")
        self.assertFalse(row["same_action"])
        self.assertEqual(row["order"], "full_first")
        self.assertEqual(out["summary"]["n"], 1)
        self.assertEqual(out["summary"]["mismatch"], 1)


class SummaryTests(unittest.TestCase):
    """一致率 2/4、均值只统计有值字段、失败点不进分母。"""

    @staticmethod
    def _row(action_full, action_bare, *, ms_full=100.0, ms_bare=50.0,
             chars_full=1000, chars_bare=600, hist_n=2, error=""):
        point = {"code": "600519", "date": "2024-05-06", "action": "买入"}
        dec_full = ({"action": action_full, "confidence": 0.7}
                    if action_full else None)
        dec_bare = ({"action": action_bare, "confidence": 0.5}
                    if action_bare else None)
        return replay._row(point=point, dec_full=dec_full, ms_full=ms_full,
                           dec_bare=dec_bare, ms_bare=ms_bare,
                           chars_full=chars_full, chars_bare=chars_bare,
                           hist_n=hist_n, order="full_first", error=error)

    def test_two_of_four_agree(self):
        rows = [
            self._row("买入", "买入"),
            self._row("卖出", "卖出"),
            self._row("买入", "持有"),
            self._row("卖出", "持有"),
        ]
        summary = replay._summarize(rows)
        self.assertEqual(summary["n"], 4)
        self.assertEqual(summary["same_action"], 2)
        self.assertEqual(summary["same_action_rate"], 0.5)
        self.assertEqual(summary["mismatch"], 2)
        self.assertEqual(summary["buy_sell_flip"], 0)
        self.assertEqual(summary["avg_ms_full"], 100.0)
        self.assertEqual(summary["avg_ms_bare"], 50.0)
        self.assertEqual(summary["avg_chars_full"], 1000.0)
        self.assertEqual(summary["avg_chars_bare"], 600.0)
        self.assertEqual(summary["nonempty_history"],
                         {"n": 4, "same_action": 2, "same_action_rate": 0.5})

    def test_buy_sell_flip_is_counted_separately(self):
        rows = [self._row("买入", "卖出"), self._row("持有", "持有")]
        summary = replay._summarize(rows)
        self.assertEqual(summary["mismatch"], 1)
        self.assertEqual(summary["buy_sell_flip"], 1)

    def test_failed_row_is_not_in_denominator(self):
        rows = [
            self._row("买入", "买入"),
            self._row("买入", None, ms_bare=None, error="timeout"),
        ]
        summary = replay._summarize(rows)
        self.assertEqual(summary["n"], 1)
        self.assertEqual(summary["same_action"], 1)
        self.assertEqual(summary["same_action_rate"], 1.0)
        self.assertEqual(summary["failed_pairs"], 1)


class HistoryAsOfTests(unittest.TestCase):
    """as-of 历史：未来/当日结论、超期记录、机械触发记录都不能进 prompt。"""

    def setUp(self):
        replay._reset_caches()

    def tearDown(self):
        replay._reset_caches()

    def test_future_same_day_and_stale_rows_are_filtered(self):
        rows = [
            # 未来（回放日之后）—— 绝对不能出现
            {"created_at": "2024-05-07 09:30:00", "action": "卖出",
             "confidence": 0.9, "reasoning": "分析结论：破位"},
            # 当日 —— 盘前决策看不到当天盘后的结论
            {"created_at": "2024-05-06 15:30:00", "action": "买入",
             "confidence": 0.8, "reasoning": "分析结论：放量"},
            # 机械止盈 —— 不是模型判断
            {"created_at": "2024-05-02 10:00:00", "action": "卖出",
             "confidence": 0.99, "reasoning": "止盈触发"},
            # 超过 15 天 —— 不具参考价值
            {"created_at": "2024-04-01 10:00:00", "action": "买入",
             "confidence": 0.7, "reasoning": "分析结论：超期"},
            # 唯一合法的历史
            {"created_at": "2024-05-03 09:30:00", "action": "持有",
             "confidence": 0.6, "reasoning": "分析结论：缩量整理"},
        ]
        with patch("backend.storage.list_signals", return_value=rows), \
                patch.object(signal_history, "for_prompt",
                             side_effect=AssertionError("不能用 now 语义")) as mocked:
            items, source = replay._history_as_of("600519", "2024-05-06")
            # 断言必须留在 patch 内：退出 with 后属性会还原成真函数
            self.assertEqual(mocked.call_count, 0)

        self.assertEqual(source, "storage_asof")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["结论"], "持有")
        self.assertEqual(items[0]["时间"], "2024-05-03 09:30")

    def test_storage_failure_is_reported_not_hidden(self):
        replay._reset_caches()
        with patch("backend.storage.list_signals",
                   side_effect=RuntimeError("db down")):
            items, source = replay._history_as_of("600519", "2024-05-06")
        self.assertEqual(items, [])
        # 查不了 ≠ 没有历史：报告里必须能区分
        self.assertEqual(source, "unavailable")

    def test_no_signal_rows_returns_empty_source(self):
        with patch("backend.storage.list_signals", return_value=[]):
            items, source = replay._history_as_of("600519", "2024-05-06")
        self.assertEqual(items, [])
        self.assertEqual(source, "empty")


class RunFailureTests(unittest.TestCase):
    """模型失败不中断循环：记录 error、计入 failed、不进一致率。"""

    def test_model_failure_is_counted_and_loop_continues(self):
        points, _, _ = replay._normalize_points(ORDERS[:2])
        calls = {"n": 0}

        def _invoke(prompt, llm_cfg, prompt_sections=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return None, "", "ReadTimeout: timed out"
            return ({"action": "卖出", "confidence": 0.66}, "fake-model", "")

        with patch.object(replay, "_fetch_bars", return_value=list(range(60))), \
                patch.object(replay, "_evaluate", return_value=TECH_OK), \
                patch.object(replay, "_history_as_of",
                             return_value=(HISTORY, "storage_asof")), \
                patch.object(analyst, "_invoke_quick_llm",
                             side_effect=_invoke):
            out = replay.run_replay(points, {"quick_model": "fake-model"},
                                    calibration="")

        self.assertEqual(len(out["rows"]), 2)
        self.assertEqual(out["failed"], 1)
        self.assertEqual(out["summary"]["n"], 1)   # 第一个点只有 bare 成功
        self.assertEqual(out["summary"]["failed_pairs"], 1)
        self.assertTrue(out["rows"][0]["error"].startswith("full:"))
        self.assertEqual(out["n_points"], 2)


class MainCliTests(unittest.TestCase):
    """参数/文件错误返回 2；明细写盘与默认输出路径。"""

    def test_missing_orders_returns_2(self):
        with tempfile.TemporaryDirectory() as td:
            rc = replay.main(["--orders", os.path.join(td, "nope.json")])
        self.assertEqual(rc, 2)

    def test_invalid_json_returns_2(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("[not json")
            self.assertEqual(replay.main(["--orders", path]), 2)

    def test_bad_limit_returns_2(self):
        self.assertEqual(
            replay.main(["--orders", "whatever.json", "--limit", "0"]), 2)

    def test_missing_required_orders_returns_2(self):
        self.assertEqual(replay.main([]), 2)

    def test_write_report_creates_parent_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "sub", "out.json")
            written = replay._write_report({"rows": [], "summary": {}}, path)
            self.assertTrue(written.is_file())
            with open(written, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["rows"], [])

    def test_default_out_path_on_windows_uses_tempdir(self):
        resolved = replay._resolve_out_path(replay.DEFAULT_OUT)
        self.assertTrue(str(resolved).endswith("ab_history_replay.json"))
        if os.name == "nt":
            self.assertEqual(resolved.parent,
                             replay.Path(tempfile.gettempdir()))


class UsageSceneTests(unittest.TestCase):
    """``_tag_usage_scene``：回放用量记 ab_replay，生产场景原样透传。"""

    def test_fast_quick_is_rewritten_and_other_scenes_pass_through(self):
        recorded = []

        def _record(model, llm_cfg, scene, latency_ms, prompt_chars,
                    completion_chars, ok, error=None, prompt_sections=None):
            recorded.append(scene)

        fake_module = mock.Mock()
        fake_module._record_llm = _record
        replay._tag_usage_scene(fake_module)

        fake_module._record_llm("m", {}, "fast_quick", 10, 100, 20, True,
                                None, None)
        fake_module._record_llm("m", {}, "fast_second", 10, 100, 20, True,
                                None, None)
        self.assertEqual(recorded, ["ab_replay", "fast_second"])
        # 幂等：重复打标不能无限套娃
        replay._tag_usage_scene(fake_module)
        fake_module._record_llm("m", {}, "fast_quick", 10, 100, 20, True,
                                None, None)
        self.assertEqual(recorded[-1], "ab_replay")
        self.assertEqual(len(recorded), 3)


class OutputSmokeTests(unittest.TestCase):
    """人可读输出不能因为空行 / 全 None 而崩。"""

    def test_table_and_summary_render(self):
        rows = [SummaryTests._row("买入", "卖出")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            replay._print_table(rows)
            replay._print_summary(replay._summarize(rows),
                                  {"bars_lt_35": 1}, failed=2, build_failed=0)
        text = buf.getvalue()
        self.assertIn("600519", text)
        self.assertIn("不一致 1", text)
        self.assertIn("买卖反转 1", text)

    def test_empty_rows_render(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            replay._print_table([])
            replay._print_summary(replay._summarize([]), {}, 0, 0)
        self.assertIn("日期", buf.getvalue())
        self.assertIn("可比点 0", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
