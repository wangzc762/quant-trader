"""`exposure_report` 的单测：成本法推演、汇总、报表与 CLI。

全部用**内存里的合成订单**；只有 `load_orders` 与 CLI 用例会写临时 JSONL
（合成数据），不读仓库里的真实流水，不连 Mongo，不联网。

口径速查（详见 `backend/scripts/exposure_report.py` 的模块 docstring）：
`invested_cost` 是持仓**成本**而不是市值，
`ratio = invested_cost / (invested_cost + cash)`。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest

from backend.scripts import exposure_report as er


def _buy(day, code="000001", price=10.0, qty=100, **extra):
    """一条买入订单：默认带 `amount`，与生产流水的键一致。"""
    order = {"date": day, "code": code, "action": "买入", "price": price,
             "quantity": qty, "amount": price * qty}
    order.update(extra)
    return order


def _sell(day, code="000001", price=10.0, qty=100, **extra):
    """一条卖出订单。"""
    order = {"date": day, "code": code, "action": "卖出", "price": price,
             "quantity": qty, "amount": price * qty}
    order.update(extra)
    return order


def _run(argv):
    """跑一次 CLI，返回 (退出码, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = er.main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_jsonl(path, lines):
    """把给定的 JSON 对象 / 原始字符串逐行写成 JSONL（None 表示空行）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            if line is None:
                handle.write("\n")
            elif isinstance(line, str):
                handle.write(line + "\n")
            else:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")


class ExposureReportPositionFlowTest(unittest.TestCase):
    """`position_flow`：现金、成本基数、同日顺序、坏订单容错。"""

    def test_single_buy_ratio(self):
        flows = er.position_flow([_buy("2024-01-02", price=10.0, qty=50)],
                                 1000.0)
        self.assertEqual(len(flows), 1)
        row = flows[0]
        self.assertEqual(row["date"], "2024-01-02")
        self.assertAlmostEqual(row["cash"], 500.0)
        self.assertAlmostEqual(row["invested_cost"], 500.0)
        self.assertAlmostEqual(row["ratio"], 0.5)
        self.assertEqual((row["buys"], row["sells"]), (1, 0))

    def test_buy_then_sell_returns_to_cash(self):
        # 买入 1000 + 佣金 5；卖出 1100 - 佣金 5 - 印花税 0.55。
        flows = er.position_flow(
            [_buy("2024-01-02", commission=5.0),
             _sell("2024-01-03", price=11.0, commission=5.0, stamp_duty=0.55)],
            2000.0)
        self.assertEqual(len(flows), 2)
        first, last = flows
        self.assertAlmostEqual(first["cash"], 995.0)      # 2000 - 1000 - 5
        self.assertAlmostEqual(first["invested_cost"], 1000.0)
        self.assertAlmostEqual(last["cash"], 2089.45)     # 995 + 1100 - 5.55
        self.assertAlmostEqual(last["invested_cost"], 0.0)
        self.assertEqual(last["ratio"], 0.0)
        self.assertEqual((last["buys"], last["sells"]), (0, 1))

    def test_weighted_cost_after_partial_sell(self):
        # 两笔买入合并成加权平均成本 12 元/股；卖 150 股后剩 50 股、成本 600。
        flows = er.position_flow(
            [_buy("2024-01-02", price=10.0, qty=100),
             _buy("2024-01-02", price=14.0, qty=100),
             _sell("2024-01-03", price=15.0, qty=150)],
            5000.0)
        self.assertEqual(len(flows), 2)
        self.assertAlmostEqual(flows[0]["invested_cost"], 2400.0)
        self.assertAlmostEqual(flows[0]["ratio"], 2400.0 / 5000.0)
        self.assertAlmostEqual(flows[1]["invested_cost"], 600.0)
        self.assertAlmostEqual(flows[1]["cash"], 4850.0)
        # 脚本把 ratio 保留 6 位小数，这里也用 6 位比较。
        self.assertAlmostEqual(flows[1]["ratio"], 600.0 / 5450.0, places=6)

    def test_timestamp_dates_are_collapsed_to_one_day(self):
        # 同一天的两种时间戳格式：归一到自然日，只出一行日终快照。
        flows = er.position_flow(
            [_buy("2024-01-02 09:35:00", qty=100),
             _buy("2024-01-02T14:55:00", qty=100)],
            3000.0)
        self.assertEqual(len(flows), 1)
        row = flows[0]
        self.assertEqual(row["date"], "2024-01-02")
        self.assertEqual(row["buys"], 2)
        self.assertAlmostEqual(row["invested_cost"], 2000.0)
        self.assertAlmostEqual(row["cash"], 1000.0)

    def test_chinese_action_values(self):
        # 生产流水的方向键是 action，取值是中文「买入」/「卖出」。
        flows = er.position_flow(
            [_buy("2024-01-02", price=10.0, qty=100),
             _sell("2024-01-03", price=12.0, qty=100)],
            2000.0)
        self.assertEqual(flows[0]["buys"], 1)
        self.assertEqual(flows[-1]["sells"], 1)
        self.assertAlmostEqual(flows[-1]["cash"], 2200.0)
        self.assertAlmostEqual(flows[-1]["invested_cost"], 0.0)

    def test_english_side_and_qty_alias(self):
        # 旧版本可能用 side + qty，且没有 amount（退回 price * qty）。
        flows = er.position_flow(
            [{"date": "2024-01-02", "code": "600000", "side": "buy",
              "price": 20.0, "qty": 10}],
            1000.0)
        self.assertEqual(len(flows), 1)
        self.assertAlmostEqual(flows[0]["invested_cost"], 200.0)
        self.assertAlmostEqual(flows[0]["cash"], 800.0)

    def test_same_day_buys_run_before_sells(self):
        # 同一天先卖后买：买入被排到前面，卖出才有持仓可减。
        # 若按输入顺序推演，这笔卖出会被跳过，投入比例会是 1.0。
        flows = er.position_flow(
            [_sell("2024-01-02", code="000002", price=10.0, qty=100),
             _buy("2024-01-02", code="000002", price=10.0, qty=100)],
            1000.0)
        self.assertEqual(len(flows), 1)
        self.assertAlmostEqual(flows[0]["invested_cost"], 0.0)
        self.assertAlmostEqual(flows[0]["cash"], 1000.0)
        self.assertEqual((flows[0]["buys"], flows[0]["sells"]), (1, 1))

    def test_orders_with_missing_fields_are_skipped(self):
        orders = [
            _buy("2024-01-02", price=5.0, qty=100),          # 唯一有效订单
            {"date": "2024-01-02", "code": "000002", "action": "买入",
             "price": 5.0},                                   # 缺数量
            {"date": "2024-01-02", "code": "000003", "action": "买入",
             "quantity": 100},                                # 缺价格
            {"date": "2024-01-02", "code": "000004", "action": "持有",
             "price": 5.0, "quantity": 100},                  # 方向认不出
            {"date": "2024-01-02", "price": 5.0, "quantity": 100},  # 缺代码
            {"code": "000005", "price": 5.0, "quantity": 100},      # 缺日期
            "not-a-dict",
        ]
        flows = er.position_flow(orders, 1000.0)
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0]["buys"], 1)
        self.assertAlmostEqual(flows[0]["invested_cost"], 500.0)
        self.assertAlmostEqual(flows[0]["cash"], 500.0)

    def test_sell_without_holding_is_ignored(self):
        flows = er.position_flow([_sell("2024-01-02")], 1000.0)
        self.assertEqual(flows, [])

    def test_oversized_sell_is_capped_to_holding(self):
        # 卖 300 股但只持 100 股：按 100 股成交，金额从 3000 折算成 1000。
        flows = er.position_flow(
            [_buy("2024-01-02", price=10.0, qty=100),
             _sell("2024-01-03", price=10.0, qty=300)],
            1000.0)
        self.assertAlmostEqual(flows[-1]["invested_cost"], 0.0)
        self.assertAlmostEqual(flows[-1]["cash"], 1000.0)
        self.assertEqual(flows[-1]["sells"], 1)

    def test_empty_orders_have_no_flows(self):
        self.assertEqual(er.position_flow([], 1000.0), [])
        self.assertEqual(er.position_flow(None, 1000.0), [])

    def test_ratio_is_none_when_denominator_not_positive(self):
        # 初始现金 0、买入 1000：现金 -1000，成本 1000，分母恰好为 0。
        flows = er.position_flow([_buy("2024-01-02", price=10.0, qty=100)],
                                 0.0)
        self.assertEqual(len(flows), 1)
        self.assertAlmostEqual(flows[0]["invested_cost"], 1000.0)
        self.assertAlmostEqual(flows[0]["cash"], -1000.0)
        self.assertIsNone(flows[0]["ratio"])


class ExposureReportSummarizeTest(unittest.TestCase):
    """`summarize`：空输入与统计量。"""

    def test_empty_flows_summary_is_zero_and_none(self):
        summary = er.summarize([])
        self.assertEqual(summary["days"], 0)
        self.assertIsNone(summary["ratio_mean"])
        self.assertIsNone(summary["ratio_min"])
        self.assertIsNone(summary["ratio_max"])
        self.assertEqual(summary["cash_mean"], 0.0)
        self.assertEqual((summary["buys"], summary["sells"]), (0, 0))

    def test_summary_statistics(self):
        flows = er.position_flow(
            [_buy("2024-01-02", price=10.0, qty=100),
             _buy("2024-01-03", price=10.0, qty=100),
             _sell("2024-01-04", price=10.0, qty=100)],
            1000.0)
        summary = er.summarize(flows)
        ratios = [row["ratio"] for row in flows]
        self.assertEqual(summary["days"], 3)
        self.assertAlmostEqual(summary["ratio_mean"], sum(ratios) / len(ratios),
                               places=6)
        self.assertAlmostEqual(summary["ratio_min"], min(ratios), places=6)
        self.assertAlmostEqual(summary["ratio_max"], max(ratios), places=6)
        self.assertAlmostEqual(
            summary["cash_mean"],
            sum(row["cash"] for row in flows) / len(flows), places=6)
        self.assertEqual(summary["buys"], 2)
        self.assertEqual(summary["sells"], 1)


class ExposureReportBuildReportTest(unittest.TestCase):
    """`build_report` 与 `format_report`：行序、口径元数据、表格格式。"""

    def test_rows_are_sorted_by_label(self):
        records = [
            {"label": "b-seg", "orders": [_buy("2024-02-01", qty=100)]},
            {"label": "a-seg", "orders": [_buy("2024-01-02", qty=50)]},
        ]
        report = er.build_report(records, initial_cash=1000.0)
        self.assertEqual(report["base"],
                         {"initial_cash": 1000.0, "field": "ratio"})
        self.assertEqual([row["label"] for row in report["rows"]],
                         ["a-seg", "b-seg"])
        self.assertEqual(list(report["rows"][0]),
                         ["label", "days", "ratio_mean", "ratio_min",
                          "ratio_max", "cash_mean", "buys", "sells"])
        self.assertAlmostEqual(report["rows"][0]["ratio_mean"], 0.5)
        self.assertAlmostEqual(report["rows"][1]["ratio_mean"], 1.0)

    def test_unknown_field_raises(self):
        with self.assertRaises(ValueError):
            er.build_report([], initial_cash=1000.0, field="market_value")

    def test_format_report_shows_percent_and_missing(self):
        report = {
            "base": {"initial_cash": 1000.0, "field": "ratio"},
            "rows": [{
                "label": "2024-01-01_2024-04-01", "days": 2,
                "ratio_mean": 0.5, "ratio_min": None, "ratio_max": 1.0,
                "cash_mean": 1234.5, "buys": 3, "sells": 1,
            }],
        }
        text = er.format_report(report)
        lines = text.splitlines()
        for column in er._COLUMNS:
            self.assertIn(column, lines[0])
        self.assertIn("50.00%", text)
        self.assertIn("100.00%", text)
        self.assertIn("n/a", text)
        self.assertIn("1234.50", text)
        self.assertEqual(len(lines), 3)          # 表头 / 分隔线 / 一行数据

    def test_format_report_rows_fit_within_100_columns(self):
        report = {
            "base": {"initial_cash": 5600.0, "field": "ratio"},
            "rows": [{
                "label": "x" * 60, "days": 12,
                "ratio_mean": 0.9876, "ratio_min": 0.0, "ratio_max": None,
                "cash_mean": 5600.0, "buys": 120, "sells": 119,
            }],
        }
        text = er.format_report(report)
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)


class ExposureReportLoadOrdersTest(unittest.TestCase):
    """`load_orders`：JSONL 读取与坏数据计数。"""

    def test_reads_records_and_counts_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            _write_jsonl(path, [
                {"label": "seg-a",
                 "orders": [_buy("2024-01-02"), {"date": "2024-01-02"}]},
                None,                                  # 空行，不算坏行
                "{not-json",
                [1, 2, 3],                             # 顶层不是对象
                {"label": "seg-b", "orders": "nope"},  # orders 不是列表
            ])
            records = er.load_orders(path)
        self.assertIsInstance(records, list)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["label"], "seg-a")
        self.assertEqual(len(records[0]["orders"]), 1)   # 坏订单已被剔掉
        self.assertEqual(records.skipped, 3)
        self.assertEqual(records.skipped_orders, 1)

    def test_missing_file_raises_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nope.jsonl")
            with self.assertRaises(OSError):
                er.load_orders(path)

    def test_utf8_bom_at_file_start_is_tolerated(self):
        # Windows 导出工具常带 BOM；第一行不能被整行丢掉。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            payload = {"label": "seg", "orders": [_buy("2024-01-02")]}
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\ufeff" + json.dumps(payload, ensure_ascii=False)
                             + "\n")
            records = er.load_orders(path)
        self.assertEqual(records.skipped, 0)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(records[0]["orders"]), 1)


class ExposureReportCliTest(unittest.TestCase):
    """`main`：退出码、表格、`--json` 与 `--label-filter`。"""

    def test_missing_file_returns_1_with_one_line_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nope.jsonl")
            code, out, err = _run(["--orders", path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("读不了", err)
        self.assertEqual(err.count("\n"), 1, err)

    def test_no_usable_records_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "empty.jsonl")
            _write_jsonl(path, [{"label": "seg", "orders": []}])
            code, out, err = _run(["--orders", path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有任何可用记录", err)

    def test_missing_orders_argument_returns_1(self):
        code, out, err = _run([])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("参数错误", err)

    def test_success_prints_table_and_writes_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            json_path = os.path.join(tmp, "report.json")
            _write_jsonl(path, [
                {"label": "2024-01-01_2024-04-01",
                 "orders": [_buy("2024-01-02", price=10.0, qty=50)]},
                {"label": "2024-04-01_2024-07-01",
                 "orders": [_buy("2024-04-02", price=10.0, qty=100)]},
            ])
            code, out, err = _run(["--orders", path, "--initial-cash", "1000",
                                   "--json", json_path])
            with open(json_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(code, 0, err)
        self.assertIn("label", out)
        self.assertIn("inv_mean", out)
        self.assertIn("cash_mean", out)
        self.assertIn("50.00%", out)
        self.assertEqual(payload["base"],
                         {"initial_cash": 1000.0, "field": "ratio"})
        self.assertEqual([row["label"] for row in payload["rows"]],
                         ["2024-01-01_2024-04-01", "2024-04-01_2024-07-01"])
        self.assertAlmostEqual(payload["rows"][0]["ratio_mean"], 0.5)
        self.assertEqual(payload["rows"][0]["days"], 1)

    def test_label_filter_keeps_matching_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            json_path = os.path.join(tmp, "report.json")
            _write_jsonl(path, [
                {"label": "2024-01-01_2024-04-01",
                 "orders": [_buy("2024-01-02")]},
                {"label": "2024-04-01_2024-07-01",
                 "orders": [_buy("2024-04-02")]},
            ])
            code, out, err = _run(["--orders", path, "--label-filter", "2024-07",
                                   "--json", json_path])
            with open(json_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(code, 0, err)
        self.assertEqual([row["label"] for row in payload["rows"]],
                         ["2024-04-01_2024-07-01"])
        self.assertNotIn("2024-01-01_2024-04-01", out)

    def test_label_filter_without_match_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            _write_jsonl(path, [{"label": "2024-01-01_2024-04-01",
                                 "orders": [_buy("2024-01-02")]}])
            code, out, err = _run(["--orders", path, "--label-filter", "nope"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有 label 含", err)

    def test_negative_initial_cash_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            _write_jsonl(path, [{"label": "seg", "orders": [_buy("2024-01-02")]}])
            code, out, err = _run(["--orders", path, "--initial-cash=-5"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--initial-cash", err)


# ── 分段跑批（--band-orders） ──────────────────────────────────────────────

#: `--orders` 逐字节基线的固定 fixture。
FIXED_ORDERS_RECORDS = [
    {"label": "2024-01-01_2024-04-01",
     "orders": [
         {"date": "2024-01-02", "code": "000001", "action": "买入",
          "price": 10.0, "quantity": 50, "amount": 500.0},
         {"date": "2024-02-05", "code": "000001", "action": "卖出",
          "price": 12.0, "quantity": 20, "amount": 240.0}]},
    {"label": "2024-04-01_2024-07-01",
     "orders": [
         {"date": "2024-04-03", "code": "600000", "action": "买入",
          "price": 8.0, "quantity": 100, "amount": 800.0}]},
]

#: `--orders` 模式的逐字节基线：由**改动前**的版本（git HEAD 的
#: `backend/scripts/exposure_report.py`）在这份 fixture + `--initial-cash 1000`
#: 上跑出来。加 `--band-orders` 时动了共用的渲染（`_cells`）与过滤（`_keep_label`），
#: 这串字符是「没有顺手改坏老模式」的唯一证据 —— **不要**按新输出重新生成它。
EXPECTED_ORDERS_STDOUT = "\n".join([
    "label                  days  inv_mean  inv_min  inv_max  cash_mean  buys  sells",
    "-" * 79,
    "2024-01-01_2024-04-01     2    39.42%   28.85%   50.00%     620.00     1      1",
    "2024-04-01_2024-07-01     1    80.00%   80.00%   80.00%     200.00     1      0",
    "",
])


class ExposureBandLoadTest(unittest.TestCase):
    """`load_band_orders`：分段 JSONL 的读取、坏行 / 坏段计数与 label 兜底。"""

    def test_reads_two_segments_and_keeps_file_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "2024-01-01_2024-07-01",
                 "orders": [_buy("2024-01-02")]},
                {"label": "2024-07-01_2025-01-01",
                 "orders": [_buy("2024-07-02"), _sell("2024-08-02")]},
            ])
            loaded = er.load_band_orders(path)
        segments, skipped = loaded.segments, loaded.skipped
        self.assertEqual([label for label, _ in segments],
                         ["2024-01-01_2024-07-01", "2024-07-01_2025-01-01"])
        self.assertEqual([len(orders) for _, orders in segments], [1, 2])
        self.assertEqual(skipped, 0)
        self.assertEqual(loaded.skipped_lines, 0)

    def test_bad_json_lines_are_skipped_and_counted(self):
        # 空行与「不以 { 开头」的行静默跳过（分段跑批的目录里常混着别的东西）；
        # 只有以 { 开头却解不开的行才算坏行。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "seg-a", "orders": [_buy("2024-01-02")]},
                None,                                    # 空行
                "{not-json",                             # 坏行
                "[1, 2, 3]",                             # 不以 { 开头
                "label 不是 JSON 的杂行",                 # 同上
                {"label": "seg-b", "orders": [_buy("2024-02-02")]},
            ])
            loaded = er.load_band_orders(path)
        segments, skipped = loaded.segments, loaded.skipped
        self.assertEqual([label for label, _ in segments], ["seg-a", "seg-b"])
        self.assertEqual(skipped, 0)             # 坏行不算坏段
        self.assertEqual(loaded.skipped_lines, 1)

    def test_segments_without_orders_list_are_counted_as_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "no-orders"},
                {"label": "orders-is-str", "orders": "nope"},
                {"label": "ok", "orders": [_buy("2024-01-02")]},
            ])
            segments, skipped = er.load_band_orders(path)
        self.assertEqual([label for label, _ in segments], ["ok"])
        self.assertEqual(skipped, 2)

    def test_missing_label_uses_physical_line_number(self):
        # 缺 label 时用文件里的物理行号：表格和 warning 才能对回原文件那一行。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "seg-a", "orders": []},
                {"orders": [_buy("2024-01-02")]},
            ])
            segments, _ = er.load_band_orders(path)
        self.assertEqual(segments[1][0], "line 2")

    def test_missing_file_raises_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nope.jsonl")
            with self.assertRaises(OSError):
                er.load_band_orders(path)

    def test_returns_unpackable_pair_with_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "seg", "orders": [_buy("2024-01-02")]},
                {"label": "bad", "orders": 3},
            ])
            loaded = er.load_band_orders(path)
        self.assertIsInstance(loaded, tuple)
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0], loaded.segments)
        self.assertEqual(loaded[1], loaded.skipped)
        self.assertEqual(loaded.skipped, 1)

    def test_utf8_bom_at_file_start_is_tolerated(self):
        # Windows 导出带 BOM 时，第一行不能被整段丢掉（与 load_orders 同理）。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            payload = {"label": "seg", "orders": [_buy("2024-01-02")]}
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\ufeff" + json.dumps(payload, ensure_ascii=False)
                             + "\n")
            segments, skipped = er.load_band_orders(path)
        self.assertEqual(skipped, 0)
        self.assertEqual([label for label, _ in segments], ["seg"])


class ExposureBandReportTest(unittest.TestCase):
    """`band_report` / `format_band_report`：段内统计、按天加权、极值与渲染。"""

    def test_rows_use_band_field_names_and_per_segment_stats(self):
        # 段 a：两天各买 200（初始 1000）→ 20% / 40%，均值 30%、现金均值 700。
        report = er.band_report([
            ("seg-a", [_buy("2024-01-02", qty=20),
                       _buy("2024-01-03", qty=20)]),
            ("seg-b", [_buy("2024-02-02", qty=90)]),
        ], initial_cash=1000.0)
        self.assertEqual(report["mode"], "band")
        self.assertEqual(report["skipped_segments"], 0)
        self.assertEqual(list(report["segments"][0]),
                         ["label", "days", "inv_mean", "inv_min", "inv_max",
                          "cash_mean", "buys", "sells"])
        first = report["segments"][0]
        self.assertEqual(first["label"], "seg-a")
        self.assertEqual(first["days"], 2)
        self.assertAlmostEqual(first["inv_mean"], 0.3)
        self.assertAlmostEqual(first["inv_min"], 0.2)
        self.assertAlmostEqual(first["inv_max"], 0.4)
        self.assertAlmostEqual(first["cash_mean"], 700.0)
        self.assertEqual((first["buys"], first["sells"]), (2, 0))

    def test_total_inv_mean_is_day_weighted(self):
        # 段 a：3 天，比例 20% / 40% / 60%，均值 40%；段 b：1 天，90%。
        # 按天加权 = (3*0.4 + 1*0.9) / 4 = 52.5%；按段等权会得到 65%。
        # 用「不等权」的差值反过来证明加权真的发生了。
        total = er.band_report([
            ("seg-a", [_buy("2024-01-02", qty=20),
                       _buy("2024-01-03", qty=20),
                       _buy("2024-01-04", qty=20)]),
            ("seg-b", [_buy("2024-02-02", qty=90)]),
        ], initial_cash=1000.0)["total"]
        self.assertEqual(total["label"], "ALL")
        self.assertEqual(total["days"], 4)
        self.assertAlmostEqual(total["inv_mean"], 0.525, places=6)
        self.assertNotAlmostEqual(total["inv_mean"], 0.65, places=6)
        # 现金均值同样按天加权：(3*600 + 1*100) / 4 = 475。
        self.assertAlmostEqual(total["cash_mean"], 475.0, places=6)

    def test_total_uses_global_extremes_and_sums_counts(self):
        # 段 b 只卖 10 股（留 80 股），这样它的最高比例仍在买入当天（90%），
        # 又贡献一笔卖出；若清仓，段 b 的 min 会变成 0，极值断言就测不到东西了。
        segments = [
            ("seg-a", [_buy("2024-01-02", qty=20),
                       _buy("2024-01-03", qty=20),
                       _buy("2024-01-04", qty=20)]),
            ("seg-b", [_buy("2024-02-02", qty=90),
                       _sell("2024-02-03", qty=10)]),
        ]
        report = er.band_report(segments, initial_cash=1000.0)
        rows = report["segments"]
        total = report["total"]
        self.assertAlmostEqual(total["inv_min"],
                               min(row["inv_min"] for row in rows))
        self.assertAlmostEqual(total["inv_max"],
                               max(row["inv_max"] for row in rows))
        self.assertAlmostEqual(total["inv_min"], 0.2)     # 段 a 第一天
        self.assertAlmostEqual(total["inv_max"], 0.9)     # 段 b 买入当天
        self.assertEqual(total["days"], 5)
        self.assertEqual((total["buys"], total["sells"]), (4, 1))

    def test_label_filter_is_case_insensitive(self):
        report = er.band_report([
            ("wf_us_a", [_buy("2024-01-02")]),
            ("WF_US_B", [_buy("2024-01-02")]),
            ("wf_eu_c", [_buy("2024-01-02")]),
        ], label_filter="Us")
        self.assertEqual([row["label"] for row in report["segments"]],
                         ["wf_us_a", "WF_US_B"])
        self.assertEqual(report["total"]["days"], 2)

    def test_empty_segments_report_is_zero_and_none(self):
        report = er.band_report([], skipped_segments=2)
        self.assertEqual(report["segments"], [])
        total = report["total"]
        self.assertEqual(total["days"], 0)
        self.assertIsNone(total["inv_mean"])
        self.assertIsNone(total["inv_min"])
        self.assertIsNone(total["inv_max"])
        self.assertEqual(total["cash_mean"], 0.0)
        self.assertEqual((total["buys"], total["sells"]), (0, 0))
        self.assertEqual(report["skipped_segments"], 2)

    def test_format_escapes_non_ascii_and_fits_100_columns(self):
        segments = [
            ("第3段|中文", [_buy("2024-01-02")]),
            ("x" * 60, [_buy("2024-01-02")]),
            ("seg-b", [_buy("2024-01-02"), _buy("2024-01-03")]),
        ]
        text = er.format_band_report(
            er.band_report(segments, initial_cash=5600.0))
        lines = text.splitlines()
        for column in er._COLUMNS:
            self.assertIn(column, lines[0])
        for line in lines:
            self.assertLessEqual(len(line), 100, line)
        # 中文转成可见 ASCII，40 字符截断后再长的 label 也不撑破列。
        self.assertIn("\\u7b2c3\\u6bb5", text)     # 第3段
        self.assertNotIn("第3段", text)
        self.assertIn("x" * 40, text)
        self.assertNotIn("x" * 41, text)
        self.assertEqual(lines[-1].split()[0], "ALL")


class ExposureBandCliTest(unittest.TestCase):
    """`main` 的 `--band-orders` 分支：互斥、退出码、JSON 结构与老模式基线。"""

    def test_json_output_structure_and_field_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            json_path = os.path.join(tmp, "band.json")
            _write_jsonl(path, [
                {"label": "2024-01-01_2024-07-01",
                 "orders": [_buy("2024-01-02", qty=20)]},
                {"label": "bad", "orders": "nope"},
            ])
            code, out, err = _run(["--band-orders", path,
                                   "--initial-cash", "1000",
                                   "--json", json_path])
            with open(json_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(code, 0, err)
        self.assertEqual(list(payload),
                         ["mode", "segments", "total", "skipped_segments"])
        self.assertEqual(payload["mode"], "band")
        self.assertEqual(payload["skipped_segments"], 1)
        self.assertEqual(len(payload["segments"]), 1)
        self.assertEqual(list(payload["segments"][0]),
                         ["label", "days", "inv_mean", "inv_min", "inv_max",
                          "cash_mean", "buys", "sells"])
        self.assertEqual(list(payload["total"]), list(payload["segments"][0]))
        self.assertEqual(payload["total"]["label"], "ALL")
        self.assertEqual(payload["total"]["days"], 1)
        self.assertAlmostEqual(payload["total"]["inv_mean"], 0.2)
        self.assertIn("ALL", out)

    def test_label_filter_limits_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            json_path = os.path.join(tmp, "band.json")
            _write_jsonl(path, [
                {"label": "2024-01-01_2024-04-01",
                 "orders": [_buy("2024-01-02")]},
                {"label": "2024-04-01_2024-07-01",
                 "orders": [_buy("2024-04-02")]},
            ])
            code, out, err = _run(["--band-orders", path,
                                   "--label-filter", "2024-07",
                                   "--json", json_path])
            with open(json_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(code, 0, err)
        self.assertEqual([row["label"] for row in payload["segments"]],
                         ["2024-04-01_2024-07-01"])
        self.assertEqual(payload["total"]["days"], 1)
        self.assertNotIn("2024-01-01_2024-04-01", out)

    def test_band_and_orders_together_return_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [{"label": "seg", "orders": [_buy("2024-01-02")]}])
            code, out, err = _run(["--orders", path, "--band-orders", path])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("互斥", err)
        self.assertEqual(err.count("\n"), 1, err)

    def test_missing_band_file_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nope.jsonl")
            code, out, err = _run(["--band-orders", path])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("读不了 --band-orders", err)
        self.assertEqual(err.count("\n"), 1, err)

    def test_non_positive_initial_cash_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [{"label": "seg", "orders": [_buy("2024-01-02")]}])
            for value in ("0", "-1"):
                with self.subTest(initial_cash=value):
                    code, out, err = _run(["--band-orders", path,
                                           f"--initial-cash={value}"])
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertIn("--initial-cash", err)

    def test_empty_band_file_prints_all_row_and_returns_0(self):
        # 0 段不是错误：分段跑批可能整体没有成交，照样要给一行可读的 ALL。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [])
            code, out, err = _run(["--band-orders", path])
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)          # 表头 / 分隔线 / ALL
        self.assertEqual(lines[-1].split(),
                         ["ALL", "0", "n/a", "n/a", "n/a", "0.00", "0", "0"])

    def test_bad_lines_warn_on_stderr_and_still_return_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "band.jsonl")
            _write_jsonl(path, [
                {"label": "seg", "orders": [_buy("2024-01-02")]},
                "{broken",
                {"label": "bad", "orders": 3},
            ])
            code, out, err = _run(["--band-orders", path])
        self.assertEqual(code, 0, err)
        self.assertIn("跳过 1 条坏行", err)
        self.assertIn("1 个坏段", err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertIn("seg", out)

    def test_orders_mode_stdout_is_byte_identical(self):
        # 加 --band-orders 时改了共用的 _cells / _column_widths / label 过滤：
        # 这条用例钉住「老模式的 stdout 一个字节都没动」。
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.jsonl")
            _write_jsonl(path, FIXED_ORDERS_RECORDS)
            code, out, err = _run(["--orders", path, "--initial-cash", "1000"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, EXPECTED_ORDERS_STDOUT)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
