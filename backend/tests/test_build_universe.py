"""`build_universe` 单测：纯函数口径 + CLI 契约 + Mongo loader 打桩。

全部假数据、不连 Mongo：

- 纯函数（分档 / 市场解析 / 规整 / 选池 / 汇总 / 出文件）直接喂 dict；
- 两个 loader 用假集合（`_FakeCollection`）或 `mock.patch` 掉，覆盖
  「聚合管道形状」「只投影 code/list_date」「查询失败返回 None」；
- 「Mongo 不可用」把 `backend.db.get_db` 打成返回 None，走真实
  `load_coverage_rows` → 证明是 `[fatal]` + 退出码 2 而不是抛栈；
- 排序稳定性用「同一输入写两次逐字节比较」和「打乱入参顺序结果相同」两条。

口径上特意钉死的点：

1. 3y / 1y 边界含端点（首根正好等于起点、699/700、229/230），且两档**互斥**：
   够 3y 的不会落进 1y（`--tier 1y` 与 `--tier all` 在同一份数据上结果不同）；
2. `--markets` 用的是 `market_of(code)` 前缀，**不是**行里的 `market` 字段；
3. 上市日缺失保留并计数；`stock_meta` 读不到只跳过过滤，不影响出池；
4. `limit` 在上市日过滤之后截断，且顺序稳定（-n, code）。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
from unittest import mock

from backend.scripts import build_universe as bu

_UNSET = object()


def _row(code, n=700, first="2023-01-03", last="2026-10-30"):
    """一条聚合行（`normalize_rows` 输出 / 原始聚合文档都长这样）。"""
    return {"code": code, "n": n, "first": first, "last": last}


def _run_cli(argv):
    """跑 `main()` 并收 stdout / stderr，返回 `(退出码, stdout, stderr)`。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = bu.main(argv)
    return code, out.getvalue(), err.getvalue()


class _FakeCollection:
    """够用的假集合：记录调用、可配置抛错。"""

    def __init__(self, docs=None, fail=None):
        self.docs = list(docs or ())
        self.fail = fail
        self.aggregate_calls = []
        self.find_calls = []

    def aggregate(self, pipeline, **kwargs):
        self.aggregate_calls.append((pipeline, kwargs))
        if self.fail is not None:
            raise self.fail
        return list(self.docs)

    def find(self, query, projection=None, **kwargs):
        self.find_calls.append((query, projection, kwargs))
        if self.fail is not None:
            raise self.fail
        return list(self.docs)


class BuildUniverseClassifyTierTest(unittest.TestCase):
    """`classify_tier`：双条件、含端点、脏值不放大。"""

    def test_three_year_boundaries_are_inclusive(self):
        """首根正好等于 3y 起点、根数正好 700 → 3y（含端点）。"""
        self.assertEqual(bu.classify_tier(bu.START_3Y, 700), "3y")
        self.assertEqual(bu.classify_tier("2020-01-02", 5000), "3y")

    def test_three_year_needs_early_first_bar(self):
        """首根晚 1 天就落到 1y，哪怕根数足够。"""
        self.assertEqual(bu.classify_tier("2023-11-02", 900), "1y")

    def test_three_year_needs_bar_count(self):
        """首根够早但只有 699 根 → 1y，不是 3y。"""
        self.assertEqual(bu.classify_tier("2023-01-03", 699), "1y")

    def test_one_year_boundaries_are_inclusive(self):
        """1y 边界同样含端点：首根 == 起点、根数 == 230。"""
        self.assertEqual(bu.classify_tier(bu.START_1Y, 230), "1y")
        self.assertEqual(bu.classify_tier("2025-10-31", 230), "1y")

    def test_one_year_needs_early_first_bar(self):
        """首根晚于 1y 起点 1 天 → none。"""
        self.assertEqual(bu.classify_tier("2025-11-02", 9000), "none")

    def test_one_year_needs_bar_count(self):
        """229 根不够 1y（1y 阈值是 230，不是 200）。"""
        self.assertEqual(bu.classify_tier("2025-01-01", 229), "none")

    def test_unrecognised_first_date_is_none(self):
        """首根缺失 / 空串 / 非日期 → none（不能按「无穷早」处理）。"""
        for first in (None, "", "  ", "not-a-date", "2023-13-01"):
            self.assertEqual(bu.classify_tier(first, 5000), "none")

    def test_dirty_bar_count_is_zero(self):
        """脏条数归 0，不抛异常也不放大。"""
        self.assertEqual(bu.classify_tier("2023-01-03", None), "none")
        self.assertEqual(bu.classify_tier("2023-01-03", "abc"), "none")
        self.assertEqual(bu.classify_tier("2023-01-03", -1), "none")

    def test_datetime_first_is_normalised(self):
        """`daily_bars.date` 可能是 datetime，比较前先归一成字符串。"""
        self.assertEqual(
            bu.classify_tier(datetime(2023, 1, 3, 9, 30), 700), "3y")
        self.assertEqual(bu.classify_tier("20231101", 700), "3y")

    def test_thresholds_match_documented_contract(self):
        """常量就是需求口径：3y=700 根、1y=230 根、起点日期两个。"""
        self.assertEqual(bu.START_3Y, "2023-11-01")
        self.assertEqual(bu.START_1Y, "2025-11-01")
        self.assertEqual(bu.MIN_BARS_3Y, 700)
        self.assertEqual(bu.MIN_BARS_1Y, 230)

    def test_thresholds_can_be_overridden_per_call(self):
        """阈值可注入：把 3y 起点提前到首根之前，同一行只能落 1y。"""
        self.assertEqual(
            bu.classify_tier("2023-11-01", 700, start_3y="2023-10-01"), "1y")
        self.assertEqual(
            bu.classify_tier("2023-01-03", 700, min_bars_3y=701), "1y")


class BuildUniverseMarketsTest(unittest.TestCase):
    """`parse_markets`：多选、简写、归一、非法值。"""

    def test_stock_shorthand_expands_to_four_markets(self):
        """`stock` = sh + sz + star + bj，标签写回 stock。"""
        label, markets = bu.parse_markets("stock")
        self.assertEqual(label, "stock")
        self.assertEqual(markets, ("sh", "sz", "star", "bj"))

    def test_multi_select_is_canonical_order(self):
        """多选按 MARKET_ORDER 归一，`bj,sh` 与 `sh,bj` 同一种文字形态。"""
        label, markets = bu.parse_markets("bj,sh")
        self.assertEqual(label, "sh,bj")
        self.assertEqual(markets, ("sh", "bj"))
        self.assertEqual(bu.parse_markets("sh,bj"), (label, markets))

    def test_all_expands_to_every_market(self):
        """`all` 含 etf 与 unknown（判不出板块的代码只在 all 下入池）。"""
        label, markets = bu.parse_markets("all")
        self.assertEqual(label, "all")
        self.assertEqual(markets, bu.MARKET_ORDER)

    def test_case_space_and_duplicates_tolerated(self):
        """大小写、空格、重复值都容忍。"""
        label, markets = bu.parse_markets(" SH ; sh ,SZ ")
        self.assertEqual(label, "sh,sz")
        self.assertEqual(markets, ("sh", "sz"))

    def test_stock_plus_etf_is_five_market_set(self):
        """简写与单类可以混用（all 才禁止混用）。"""
        label, markets = bu.parse_markets("stock,etf")
        self.assertEqual(markets, ("sh", "sz", "star", "bj", "etf"))
        self.assertEqual(label, "sh,sz,star,bj,etf")

    def test_sequence_input_is_accepted(self):
        """非字符串序列也认（`select_pool` 内部会再解析一次）。"""
        label, markets = bu.parse_markets(["BJ", "sh"])
        self.assertEqual(label, "sh,bj")
        self.assertEqual(markets, ("sh", "bj"))

    def test_unknown_market_raises(self):
        """未知市场直接报错，不静默忽略。"""
        with self.assertRaises(ValueError) as ctx:
            bu.parse_markets("sh,us")
        self.assertIn("us", str(ctx.exception))

    def test_all_mixed_with_others_raises(self):
        """`all` 不能再拼别的值。"""
        with self.assertRaises(ValueError):
            bu.parse_markets("all,etf")

    def test_empty_market_raises(self):
        """空值 / 全分隔符 → ValueError。"""
        for raw in ("", "  ", ",", " ; "):
            with self.assertRaises(ValueError):
                bu.parse_markets(raw)


class BuildUniverseNormalizeTest(unittest.TestCase):
    """`normalize_rows`：代码归一、合并、重算、市场取前缀。"""

    def test_group_docs_become_rows_sorted_by_code(self):
        """聚合文档 → 规整行，按代码升序，tier/market 现算。"""
        docs = [
            {"_id": "600519", "n": 900, "first": "2023-01-03", "last": "2026-10-30"},
            {"_id": "000858", "n": 720, "first": "2023-06-01", "last": "2026-10-30"},
        ]
        rows = bu.normalize_rows(docs)
        self.assertEqual([row["code"] for row in rows], ["000858", "600519"])
        self.assertEqual(
            [(row["market"], row["tier"]) for row in rows],
            [("sz", "3y"), ("sh", "3y")])

    def test_market_and_tier_fields_in_documents_are_ignored(self):
        """行里写着 market=etf / tier=1y 也没用：市场按前缀、档位按首根+根数。"""
        docs = [{
            "code": "600519", "n": 900, "first": "2023-01-03",
            "last": "2026-10-30", "market": "etf", "tier": "1y",
        }]
        row = bu.normalize_rows(docs)[0]
        self.assertEqual(row["market"], "sh")
        self.assertEqual(row["tier"], "3y")

    def test_duplicate_codes_are_merged(self):
        """`600519` 与 `600519.SH` 归一后同码：n 取最大、first 最早、last 最晚。"""
        docs = [
            {"code": "600519", "n": 700, "first": "2023-02-01",
             "last": "2026-01-30"},
            {"code": "600519.SH", "n": 800, "first": "2023-01-03",
             "last": "2026-10-30"},
        ]
        rows = bu.normalize_rows(docs)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["n"], 800)
        self.assertEqual(rows[0]["first"], "2023-01-03")
        self.assertEqual(rows[0]["last"], "2026-10-30")
        self.assertEqual(rows[0]["tier"], "3y")

    def test_invalid_codes_are_dropped_with_warning(self):
        """认不出的代码丢弃并 warn，不静默消失。"""
        docs = [
            _row("600519"),
            _row("ABC"),
            _row("1234567"),
            _row("600519.X"),
            None,
        ]
        with self.assertLogs("backend.scripts.build_universe", level="WARNING") as cm:
            rows = bu.normalize_rows(docs)
        self.assertEqual([row["code"] for row in rows], ["600519"])
        self.assertIn("跳过", "\n".join(cm.output))

    def test_float_codes_are_restored(self):
        """整数值的 float 代码（pandas 导出）还原成 6 位字符串。"""
        rows = bu.normalize_rows([_row(600519.0)])
        self.assertEqual(rows[0]["code"], "600519")
        self.assertEqual(rows[0]["market"], "sh")

    def test_dirty_dates_and_counts_are_normalised(self):
        """`20231101` / 带时间的 datetime / `"700.0"` 都能吃。"""
        docs = [{
            "code": "600519", "n": "700.0", "first": "20231101",
            "last": datetime(2026, 10, 30, 15, 0),
        }]
        row = bu.normalize_rows(docs)[0]
        self.assertEqual(row["first"], "2023-11-01")
        self.assertEqual(row["last"], "2026-10-30")
        self.assertEqual(row["n"], 700)
        self.assertEqual(row["tier"], "3y")

    def test_empty_input_is_empty_list(self):
        """空输入不炸，也不产生行。"""
        self.assertEqual(bu.normalize_rows([]), [])
        self.assertEqual(bu.normalize_rows(None), [])


class BuildUniverseSelectTest(unittest.TestCase):
    """`select_pool`：档位 / 市场 / 排序 / 去重 / limit / 计数。"""

    def _rows(self):
        return [
            _row("600519", 900),          # sh, 3y
            _row("000858", 720),          # sz, 3y
            _row("688981", 705),          # star, 3y
            _row("830799", 650),          # bj, 1y
            _row("510300", 800),          # etf, 3y
            _row("900901", 800),          # unknown, 3y
        ]

    def test_tier_filter_selects_only_that_tier(self):
        """tier=3y 排除 1y 行；tier=1y 只留 1y 行。"""
        pool = bu.select_pool(self._rows(), markets="all", tier="3y")
        self.assertNotIn("830799", pool["universe"])
        self.assertEqual(len(pool["universe"]), 3 + 2)   # 600519/000858/688981 + 510300/900901
        one_year = bu.select_pool(self._rows(), markets="all", tier="1y")
        self.assertEqual(one_year["universe"], ["830799"])

    def test_tier_all_includes_all_tiers(self):
        """all 不筛档位。"""
        pool = bu.select_pool(self._rows(), markets="all", tier="all")
        self.assertEqual(len(pool["universe"]), 6)

    def test_market_filter_uses_code_prefix_not_row_field(self):
        """行里 market=etf 也不影响归属：600519 在 sh 里、不在 etf 里。"""
        rows = [
            {"code": "600519", "n": 900, "first": "2023-01-03",
             "last": "2026-10-30", "market": "etf", "tier": "1y"},
        ]
        self.assertEqual(
            bu.select_pool(rows, markets="sh", tier="3y")["universe"],
            ["600519"])
        self.assertEqual(
            bu.select_pool(rows, markets="etf", tier="3y")["universe"], [])
        # tier 也是重算的：行里写 1y，按首根+根数仍是 3y。
        self.assertEqual(
            bu.select_pool(rows, markets="sh", tier="1y")["universe"], [])

    def test_counts_cover_only_selected_markets_and_sum_to_total(self):
        """counts 只含所选市场（0 也留键），之和 == total。"""
        pool = bu.select_pool(self._rows(), markets="stock", tier="all")
        self.assertEqual(list(pool["counts"]), ["sh", "sz", "star", "bj"])
        self.assertEqual(pool["counts"],
                         {"sh": 1, "sz": 1, "star": 1, "bj": 1})
        self.assertEqual(sum(pool["counts"].values()), len(pool["universe"]))

        only_sh = bu.select_pool(self._rows(), markets="sh", tier="all")
        self.assertEqual(only_sh["counts"], {"sh": 1})
        self.assertEqual(only_sh["universe"], ["600519"])

    def test_unknown_market_only_in_all(self):
        """900901 判不出板块 → unknown，只在 all 下入池。"""
        pool = bu.select_pool(self._rows(), markets="all", tier="3y")
        self.assertIn("900901", pool["universe"])
        self.assertEqual(pool["counts"]["unknown"], 1)
        self.assertNotIn(
            "900901",
            bu.select_pool(self._rows(), markets="stock", tier="3y")["universe"])

    def test_equal_bar_counts_sort_by_code_and_limit_is_stable(self):
        """同根数按代码升序；limit 截断的就是这个顺序。"""
        rows = [_row("600519", 800), _row("000858", 800),
                _row("300750", 800), _row("688981", 800)]
        pool = bu.select_pool(rows, markets="stock", tier="3y", limit=2)
        self.assertEqual(pool["universe"], ["000858", "300750"])
        again = bu.select_pool(list(reversed(rows)), markets="stock",
                               tier="3y", limit=2)
        self.assertEqual(again["universe"], pool["universe"])

    def test_limit_zero_means_no_truncation(self):
        """limit=0 不截断；limit 大于池子也不报错。"""
        rows = [_row("600519"), _row("000858")]
        self.assertEqual(
            len(bu.select_pool(rows, markets="stock", tier="3y")["universe"]), 2)
        self.assertEqual(
            len(bu.select_pool(rows, markets="stock", tier="3y", limit=99)
                ["universe"]), 2)

    def test_duplicate_raw_rows_keep_the_largest(self):
        """原始行重复同码：排序后保留 n 最大的那条，只入池一次。"""
        rows = [_row("600519", 700), _row("600519", 900)]
        pool = bu.select_pool(rows, markets="sh", tier="3y")
        self.assertEqual(pool["universe"], ["600519"])
        self.assertEqual(pool["rows"][0]["n"], 900)

    def test_shuffled_input_produces_identical_output(self):
        """同一批行打乱顺序两次，universe / counts 完全一致（排序稳定）。"""
        rows = self._rows()
        first = bu.select_pool(rows, markets="all", tier="all")
        second = bu.select_pool(list(reversed(rows)), markets="all", tier="all")
        self.assertEqual(first["universe"], second["universe"])
        self.assertEqual(first["counts"], second["counts"])

    def test_invalid_arguments_raise(self):
        """非法 tier / limit / markets 都在纯函数入口报 ValueError。"""
        rows = [_row("600519")]
        with self.assertRaises(ValueError):
            bu.select_pool(rows, markets="stock", tier="none")
        with self.assertRaises(ValueError):
            bu.select_pool(rows, markets="stock", tier="3y", limit=-1)
        with self.assertRaises(ValueError):
            bu.select_pool(rows, markets="us", tier="3y")
        with self.assertRaises(ValueError):
            bu.select_pool(rows, markets="stock", tier="3y", limit="abc")

    def test_empty_pool_has_empty_universe_and_zero_counts(self):
        """没有候选时返回空池（由 CLI 转成 exit 2），纯函数本身不抛。"""
        pool = bu.select_pool([_row("830799", 650)], markets="stock", tier="3y")
        self.assertEqual(pool["universe"], [])
        self.assertEqual(pool["counts"],
                         {"sh": 0, "sz": 0, "star": 0, "bj": 0})
        self.assertEqual(pool["excluded_listing"], 0)
        self.assertEqual(pool["meta_missing"], 0)


class BuildUniverseListingTest(unittest.TestCase):
    """`filter_by_listing` / `select_pool(listed_before=...)` 的口径。"""

    def test_drops_late_keeps_early_and_missing(self):
        """上市日晚于截止日剔除；早的与缺失的都保留并计数。"""
        rows = [_row("600519"), _row("000858"), _row("300750")]
        kept, dropped, missing = bu.filter_by_listing(
            rows, "2023-11-01",
            {"600519": "2001-08-27", "000858": "2024-06-01"})
        self.assertEqual([row["code"] for row in kept], ["600519", "300750"])
        self.assertEqual(dropped, [("000858", "2024-06-01")])
        self.assertEqual(missing, 1)

    def test_listing_on_the_cutoff_day_is_kept(self):
        """list_date == 截止日算赶上了（含端点）。"""
        kept, dropped, _ = bu.filter_by_listing(
            [_row("600519")], "2023-11-01", {"600519": "2023-11-01"})
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_invalid_before_raises(self):
        """截止日无法识别 → ValueError（CLI 侧还会先拦一次）。"""
        with self.assertRaises(ValueError):
            bu.filter_by_listing([_row("600519")], "2023-13-01", {})

    def test_empty_metadata_keeps_everything_and_counts_missing(self):
        """查询成功但一只都没匹配到：全部保留，meta_missing == 候选数。"""
        pool = bu.select_pool(
            [_row("600519"), _row("000858")], markets="stock", tier="3y",
            listed_before="2023-11-01", list_dates={})
        self.assertEqual(len(pool["universe"]), 2)
        self.assertEqual(pool["meta_missing"], 2)
        self.assertEqual(pool["excluded_listing"], 0)

    def test_listing_filter_runs_before_limit(self):
        """先剔除再截断：被剔除的标的不占 limit 名额。"""
        rows = [_row("600519", 900), _row("000858", 800), _row("300750", 700)]
        pool = bu.select_pool(
            rows, markets="stock", tier="3y", limit=2,
            listed_before="2023-11-01",
            list_dates={"600519": "2024-05-01"})
        self.assertEqual(pool["universe"], ["000858", "300750"])
        self.assertEqual(pool["excluded_listing"], 1)

    def test_select_pool_reports_excluded_pairs(self):
        """被剔除的 (code, list_date) 留在 excluded 里便于核对。"""
        pool = bu.select_pool(
            [_row("301234"), _row("600519")], markets="stock", tier="3y",
            listed_before="2023-11-01",
            list_dates={"301234": "2024-03-01", "600519": "2001-08-27"})
        self.assertEqual(pool["excluded"], [("301234", "2024-03-01")])
        self.assertEqual(pool["universe"], ["600519"])


class BuildUniverseSummarizeTest(unittest.TestCase):
    """`summarize_pool` 的 JSON 契约。"""

    def _pool(self):
        return bu.select_pool(
            [_row("600519", 900), _row("000858", 800), _row("830799", 650)],
            markets="stock", tier="3y", listed_before="2023-11-01",
            list_dates={"600519": "2001-08-27"})

    def test_key_set_and_order_are_fixed(self):
        """键集合与顺序固定，两次运行可逐字节 diff。"""
        payload = bu.summarize_pool(
            self._pool(), tier="3y", markets="stock", start="2023-11-01",
            end=None, listed_before="2023-11-01")
        self.assertEqual(list(payload), [
            "tier", "markets", "start", "end", "listed_before", "universe",
            "counts", "total", "excluded_listing", "meta_missing"])
        self.assertTrue(all(isinstance(key, str) for key in payload))

    def test_values_are_copied_from_pool(self):
        """total 是 universe 长度，counts 与 excluded/missing 原样带上。"""
        payload = bu.summarize_pool(
            self._pool(), tier="3y", markets="stock", start="2023-11-01",
            end="2026-10-30", listed_before="2023-11-01")
        self.assertEqual(payload["universe"], ["600519", "000858"])
        self.assertEqual(payload["counts"],
                         {"sh": 1, "sz": 1, "star": 0, "bj": 0})
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["excluded_listing"], 0)
        self.assertEqual(payload["meta_missing"], 1)   # 000858 没有 list_date
        self.assertEqual(payload["end"], "2026-10-30")
        self.assertEqual(list(payload["counts"]), ["sh", "sz", "star", "bj"])

    def test_payload_is_json_serialisable_and_stable(self):
        """json.dumps 两次一致（键序 + 值序都不随机）。"""
        payload = bu.summarize_pool(
            self._pool(), tier="3y", markets="stock", start="2023-11-01")
        first = json.dumps(payload, ensure_ascii=False, sort_keys=False)
        second = json.dumps(payload, ensure_ascii=False, sort_keys=False)
        self.assertEqual(first, second)
        self.assertIsNone(json.loads(first)["end"])
        self.assertIsNone(json.loads(first)["listed_before"])

    def test_empty_pool_summarises_to_zero(self):
        """空池也产出合法结构（CLI 会在写文件前拦掉）。"""
        payload = bu.summarize_pool(
            {"universe": [], "counts": {"sh": 0}, "excluded_listing": 0,
             "meta_missing": 0},
            tier="3y", markets="stock", start="2023-11-01", end="2026-10-01")
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["universe"], [])
        self.assertEqual(payload["end"], "2026-10-01")


class BuildUniverseRenderTest(unittest.TestCase):
    """摘要行 / codes 文件文本 / 写盘稳定性。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="build_universe_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_summary_line_matches_contract(self):
        """摘要行与需求示例逐字一致。"""
        payload = {
            "tier": "3y", "markets": "stock", "total": 306,
            "counts": {"sh": 92, "sz": 111, "star": 19, "bj": 84},
            "listed_before": "2023-11-01", "excluded_listing": 12,
            "meta_missing": 0,
        }
        text = bu.render_summary(payload, "/path/codes.txt")
        self.assertEqual(
            text,
            "池：3y/stock 306 只（sh 92 / sz 111 / star 19 / bj 84；"
            "上市日过滤剔除 12）→ /path/codes.txt")

    def test_summary_notes_missing_listing_dates(self):
        """有缺失上市日时摘要补一句「已保留」。"""
        text = bu.render_summary(
            {"tier": "1y", "markets": "sh", "total": 5,
             "counts": {"sh": 5}, "listed_before": "2023-11-01",
             "excluded_listing": 1, "meta_missing": 3}, "/tmp/a.txt")
        self.assertIn("上市日过滤剔除 1", text)
        self.assertIn("上市日缺失 3 已保留", text)
        self.assertTrue(text.endswith("→ /tmp/a.txt"))

    def test_summary_notes_skipped_filter(self):
        """过滤被跳过时摘要写原因，且不说「剔除 0」。"""
        text = bu.render_summary(
            {"tier": "3y", "markets": "stock", "total": 3,
             "counts": {"sh": 3}, "listed_before": None,
             "excluded_listing": 0, "meta_missing": 0}, "/tmp/a.txt",
            filter_skipped=True)
        self.assertIn("上市日过滤未生效", text)
        self.assertNotIn("剔除", text)

    def test_codes_text_has_comment_header_and_sorted_codes(self):
        """codes 文本：前两行注释、随后每行一个代码、末尾换行。"""
        text = bu.render_codes(
            ["600519", "000858"], tier="3y", markets="stock",
            start="2023-11-01", end=None, listed_before="2023-11-01")
        lines = text.splitlines()
        self.assertEqual(
            lines[0],
            "# build_universe tier=3y markets=stock start=2023-11-01"
            " end=- listed_before=2023-11-01")
        self.assertTrue(lines[1].startswith("# 每行一个代码"))
        self.assertEqual(lines[2:], ["600519", "000858"])
        self.assertTrue(text.endswith("\n"))

    def test_codes_file_is_readable_by_backtest_pool(self):
        """写出的文件能被 `backtest_pool.read_codes_file` 直接读（注释被跳过）。"""
        for name in ("a.txt", "b.txt"):
            path = os.path.join(self.tmp, name)
            bu.write_codes_file(path, ["600519", "000858"], tier="3y",
                                markets="stock", start="2023-11-01")
            with open(path, "rb") as fh:
                self.assertNotIn(b"\r", fh.read(), "必须写 LF，不能带 CRLF")
        from backend.scripts.backtest_pool import read_codes_file
        path = os.path.join(self.tmp, "a.txt")
        self.assertEqual(read_codes_file(path), ["600519", "000858"])
        with open(os.path.join(self.tmp, "b.txt"), "rb") as left, \
                open(path, "rb") as right:
            self.assertEqual(left.read(), right.read(), "同一输入必须逐字节相同")

    def test_json_file_is_deterministic(self):
        """同一 payload 写两次逐字节相同，且带末尾换行。"""
        a, b = os.path.join(self.tmp, "a.json"), os.path.join(self.tmp, "b.json")
        payload = {"tier": "3y", "universe": ["600519"], "counts": {"sh": 1}}
        bu.write_json(a, payload)
        bu.write_json(b, payload)
        with open(a, "rb") as left, open(b, "rb") as right:
            self.assertEqual(left.read(), right.read())
        with open(a, "rb") as fh:
            self.assertTrue(fh.read().endswith(b"\n"))


class BuildUniverseLoaderTest(unittest.TestCase):
    """两个 loader：管道形状、异常收口、上市日只投影 code/list_date。"""

    def test_aggregate_pipeline_uses_group_min_max_and_disk(self):
        """$group：code / sum(1) / min(date) / max(date)，且 allowDiskUse=True。"""
        fake = _FakeCollection([
            {"code": "600519", "n": 900, "first": "2023-01-03",
             "last": "2026-10-30"},
        ])
        rows = bu.load_coverage_rows(coll=fake)
        self.assertEqual([row["code"] for row in rows], ["600519"])
        self.assertEqual(rows[0]["tier"], "3y")
        pipeline, kwargs = fake.aggregate_calls[0]
        self.assertEqual(kwargs, {"allowDiskUse": True})
        self.assertEqual(pipeline[0], {"$match": {"code": {
            "$exists": True, "$ne": None}}})
        self.assertEqual(pipeline[1]["$group"]["_id"], "$code")
        self.assertEqual(pipeline[1]["$group"]["n"], {"$sum": 1})
        self.assertEqual(pipeline[1]["$group"]["first"], {"$min": "$date"})
        self.assertEqual(pipeline[1]["$group"]["last"], {"$max": "$date"})
        self.assertEqual(pipeline[2]["$project"]["code"], "$_id")

    def test_aggregate_failure_becomes_universe_error(self):
        """聚合报错包装成 UniverseError（消息里带集合名，便于 [fatal] 指向数据）。"""
        fake = _FakeCollection(fail=RuntimeError("boom"))
        with self.assertRaises(bu.UniverseError) as ctx:
            bu.load_coverage_rows(coll=fake)
        self.assertIn("daily_bars", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_get_db_none_raises_universe_error(self):
        """Mongo 不可用（get_db 返回 None）→ UniverseError，不是 AttributeError。"""
        with mock.patch("backend.db.get_db", return_value=None):
            with self.assertRaises(bu.UniverseError) as ctx:
                bu._mongo_collection("daily_bars")
            self.assertIn("Mongo 不可用", str(ctx.exception))
            with self.assertRaises(bu.UniverseError):
                bu.load_coverage_rows()

    def test_listing_dates_projection_excludes_market(self):
        """上市日查询只投影 code/list_date —— 连读都不读 market。"""
        fake = _FakeCollection([
            {"code": "600519", "list_date": "2001-08-27"},
            {"code": "000858", "list_date": datetime(1998, 4, 27)},
        ])
        dates = bu.load_listing_dates(["000858", "600519", "ABC"], coll=fake)
        self.assertEqual(dates, {"600519": "2001-08-27", "000858": "1998-04-27"})
        query, projection, _ = fake.find_calls[0]
        self.assertEqual(query, {"code": {"$in": ["000858", "600519"]}})
        self.assertEqual(projection, {"_id": 0, "code": 1, "list_date": 1})
        self.assertNotIn("market", projection)

    def test_listing_dates_failure_returns_none(self):
        """查询失败返回 None（调用方据此跳过过滤），且记一条 warning。"""
        fake = _FakeCollection(fail=RuntimeError("mongo down"))
        with self.assertLogs("backend.scripts.build_universe", level="WARNING"):
            dates = bu.load_listing_dates(["600519"], coll=fake)
        self.assertIsNone(dates)

    def test_listing_dates_empty_result_is_not_failure(self):
        """查询成功但没匹配到 → {}（不是 None）：全部按缺失保留并计数。"""
        dates = bu.load_listing_dates(["600519"], coll=_FakeCollection([]))
        self.assertEqual(dates, {})

    def test_listing_dates_skips_unusable_codes(self):
        """没有可查代码时不触库，直接 {}。"""
        self.assertEqual(bu.load_listing_dates(["ABC"], coll=None), {})


class BuildUniverseCliTest(unittest.TestCase):
    """CLI 契约：退出码、摘要、JSON、空池 / 取数失败 / 参数校验。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="build_universe_cli_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = os.path.join(self.tmp, "codes.txt")
        self.json_path = os.path.join(self.tmp, "stats.json")

    def _happy_rows(self):
        return [
            _row("600519", 900, "2023-01-03"),
            _row("000858", 720, "2023-06-01"),
            _row("688981", 705, "2023-09-01"),
            _row("301234", 800, "2023-02-01"),   # 2024-03-01 上市
            _row("830799", 650, "2023-01-03"),   # 只有 1y
            _row("510300", 800, "2023-01-03"),   # etf
            _row("300750", 710, "2023-05-01"),   # 无上市日
        ]

    def _happy_dates(self):
        return {
            "600519": "2001-08-27", "000858": "1998-04-27",
            "688981": "2019-07-22", "301234": "2024-03-01",
            "830799": "2019-12-30", "510300": "2012-05-28",
        }

    def _run_with(self, argv, *, rows=None, dates=_UNSET):
        """在打桩的 loader 下跑 CLI（默认 happy 数据）。"""
        rows = self._happy_rows() if rows is None else rows
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(bu, "load_coverage_rows", return_value=rows))
            if dates is not _UNSET:
                stack.enter_context(
                    mock.patch.object(bu, "load_listing_dates",
                                      return_value=dates))
            return _run_cli(argv)

    def test_help_prints_and_returns_zero(self):
        """`--help` 打印 usage 与全部参数，退出码 0（不落到 fatal 路径）。"""
        code, output, err = _run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage:", output)
        for flag in ("--tier", "--markets", "--listed-before", "--start",
                     "--end", "--out", "--json", "--limit", "--quiet"):
            self.assertIn(flag, output)
        self.assertEqual(err, "")

    def test_help_spells_out_mutually_exclusive_tiers(self):
        """`--tier` 的 help 必须写清互斥语义，并点明 1y 不是「至少一年」。"""
        code, output, _ = _run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("互斥", output)
        self.assertIn("至少一年", output)

    def test_happy_path_writes_codes_and_json(self):
        """3y/stock + 上市日过滤：codes 顺序、JSON 结构、摘要行一次核对。"""
        code, output, err = self._run_with(
            ["--out", self.out, "--json", self.json_path,
             "--listed-before", "2023-11-01"], dates=self._happy_dates())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

        with open(self.out, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(
            lines[0],
            "# build_universe tier=3y markets=stock start=2023-11-01"
            " end=- listed_before=2023-11-01")
        self.assertEqual(lines[2:], ["600519", "000858", "300750", "688981"])

        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(list(payload), [
            "tier", "markets", "start", "end", "listed_before", "universe",
            "counts", "total", "excluded_listing", "meta_missing"])
        self.assertEqual(payload["tier"], "3y")
        self.assertEqual(payload["markets"], "stock")
        self.assertEqual(payload["start"], "2023-11-01")
        self.assertIsNone(payload["end"])
        self.assertEqual(payload["listed_before"], "2023-11-01")
        self.assertEqual(payload["universe"],
                         ["600519", "000858", "300750", "688981"])
        self.assertEqual(payload["counts"],
                         {"sh": 1, "sz": 2, "star": 1, "bj": 0})
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["excluded_listing"], 1)
        self.assertEqual(payload["meta_missing"], 1)

        self.assertEqual(
            output.strip(),
            "池：3y/stock 4 只（sh 1 / sz 2 / star 1 / bj 0；"
            "上市日过滤剔除 1；上市日缺失 1 已保留）→ " + self.out)

    def test_two_runs_are_byte_identical(self):
        """同一输入跑两次：codes 与 JSON 逐字节相同（无时间戳、无随机序）。"""
        out2 = os.path.join(self.tmp, "codes_2.txt")
        json2 = os.path.join(self.tmp, "stats_2.json")
        argv1 = ["--out", self.out, "--json", self.json_path,
                 "--listed-before", "2023-11-01"]
        argv2 = ["--out", out2, "--json", json2,
                 "--listed-before", "2023-11-01"]
        for argv in (argv1, argv2):
            code, _, _ = self._run_with(argv, dates=self._happy_dates())
            self.assertEqual(code, 0)
        for left, right in ((self.out, out2), (self.json_path, json2)):
            with open(left, "rb") as fh_left, open(right, "rb") as fh_right:
                self.assertEqual(fh_left.read(), fh_right.read())

    def test_cli_uses_prefix_market_even_if_rows_carry_market_field(self):
        """行里 market=etf 的 600519 仍按 sh 计数（CLI 全链路证据）。"""
        rows = [dict(_row("600519", 900), market="etf", tier="1y")]
        code, output, _ = self._run_with(
            ["--markets", "sh,etf", "--out", self.out, "--json", self.json_path],
            rows=rows, dates=_UNSET)
        self.assertEqual(code, 0)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["counts"], {"sh": 1, "etf": 0})
        self.assertEqual(payload["universe"], ["600519"])
        self.assertIn("sh 1 / etf 0", output)

    def test_no_listed_before_skips_metadata_query(self):
        """不给 --listed-before 就不查 stock_meta（loader 不该被调用）。"""
        loader = mock.MagicMock(return_value={})
        with mock.patch.object(bu, "load_coverage_rows",
                               return_value=self._happy_rows()), \
                mock.patch.object(bu, "load_listing_dates", loader):
            code, _, _ = _run_cli(["--out", self.out, "--json", self.json_path])
        self.assertEqual(code, 0)
        loader.assert_not_called()

    def test_tier_and_markets_flags_change_pool(self):
        """--tier 1y + --markets bj 只剩那只 650 根的北交所票。"""
        code, output, _ = self._run_with(
            ["--tier", "1y", "--markets", "bj", "--out", self.out])
        self.assertEqual(code, 0)
        self.assertIn("池：1y/bj 1 只（bj 1）", output)
        with open(self.out, encoding="utf-8") as fh:
            self.assertEqual(
                [line for line in fh.read().splitlines()
                 if not line.startswith("#")], ["830799"])

    def test_tier_1y_and_all_differ_on_the_same_rows(self):
        """同一份数据：--tier 1y 只出「够 1y 不够 3y」的那只，--tier all 出全部。

        这是「有 3 年数据的都归 3y、不会落进 1y」的回归证据：两个档位互斥，
        换 `--tier` 必须换出一批不同的标的，而不是 1y ⊂ all 的同一批。
        """
        one_year_out = os.path.join(self.tmp, "codes_1y.txt")
        all_out = os.path.join(self.tmp, "codes_all.txt")

        def codes_of(path):
            with open(path, encoding="utf-8") as fh:
                return [line for line in fh.read().splitlines()
                        if not line.startswith("#")]

        code, output, _ = self._run_with(
            ["--tier", "1y", "--markets", "stock", "--out", one_year_out])
        self.assertEqual(code, 0)
        code, all_output, _ = self._run_with(
            ["--tier", "all", "--markets", "stock", "--out", all_out])
        self.assertEqual(code, 0)

        one_year = codes_of(one_year_out)
        everything = codes_of(all_out)
        self.assertEqual(one_year, ["830799"])        # 650 根：够 1y、不够 3y
        self.assertEqual(everything,
                         ["600519", "301234", "000858", "300750", "688981",
                          "830799"])
        self.assertNotEqual(one_year, everything)
        self.assertNotIn("600519", one_year)          # 900 根的 3y 标的不在 1y 档
        self.assertIn("600519", everything)
        self.assertIn("池：1y/stock 1 只", output)
        self.assertIn("池：all/stock 6 只", all_output)

    def test_markets_all_includes_etf_and_unknown(self):
        """--markets all 把 etf / unknown 也算进 counts。"""
        rows = [_row("600519", 900), _row("510300", 800), _row("900901", 800)]
        code, output, _ = self._run_with(
            ["--markets", "all", "--out", self.out, "--json", self.json_path],
            rows=rows, dates=_UNSET)
        self.assertEqual(code, 0)
        self.assertIn("池：3y/all 3 只（sh 1 / sz 0 / star 0 / bj 0 / "
                      "etf 1 / unknown 1）", output)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(list(payload["counts"]),
                         ["sh", "sz", "star", "bj", "etf", "unknown"])
        self.assertEqual(payload["markets"], "all")

    def test_limit_truncates_after_listing_filter(self):
        """--limit 2 在上市日过滤之后截断：先剔 301234，再取前 2。"""
        code, output, _ = self._run_with(
            ["--limit", "2", "--listed-before", "2023-11-01",
             "--out", self.out], dates=self._happy_dates())
        self.assertEqual(code, 0)
        with open(self.out, encoding="utf-8") as fh:
            self.assertEqual(
                [line for line in fh.read().splitlines()
                 if not line.startswith("#")], ["600519", "000858"])
        self.assertIn("池：3y/stock 2 只", output)

    def test_listed_before_auto_uses_start(self):
        """auto = 用 --start：2024-01-01 起跑 → 301234 被剔。"""
        code, _, _ = self._run_with(
            ["--start", "2024-01-01", "--listed-before", "auto",
             "--out", self.out, "--json", self.json_path],
            dates=self._happy_dates())
        self.assertEqual(code, 0)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["start"], "2024-01-01")
        self.assertEqual(payload["listed_before"], "2024-01-01")
        self.assertEqual(payload["excluded_listing"], 1)
        self.assertNotIn("301234", payload["universe"])

    def test_stock_meta_unavailable_skips_filter_but_succeeds(self):
        """stock_meta 读不到：跳过过滤、warn、仍出池（不整体失败）。"""
        with self.assertLogs("backend.scripts.build_universe",
                             level="WARNING") as cm:
            code, output, err = self._run_with(
                ["--listed-before", "2023-11-01", "--out", self.out,
                 "--json", self.json_path], dates=None)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("跳过", "\n".join(cm.output))
        self.assertIn("上市日过滤未生效", output)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIsNone(payload["listed_before"])
        self.assertEqual(payload["excluded_listing"], 0)
        self.assertIn("301234", payload["universe"])
        self.assertIn("300750", payload["universe"])

    def test_empty_metadata_keeps_all_and_counts_missing(self):
        """stock_meta 查询成功但空：全部保留、meta_missing == 候选数。"""
        with self.assertLogs("backend.scripts.build_universe", level="WARNING"):
            code, output, _ = self._run_with(
                ["--listed-before", "2023-11-01", "--out", self.out,
                 "--json", self.json_path], dates={})
        self.assertEqual(code, 0)
        self.assertIn("上市日缺失 5 已保留", output)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["meta_missing"], 5)
        self.assertEqual(payload["excluded_listing"], 0)

    def test_empty_pool_exits_two(self):
        """池为空 → stderr `[fatal] 池为空` + 退出码 2。"""
        code, _, err = self._run_with(
            ["--tier", "3y", "--markets", "etf", "--out", self.out],
            rows=[_row("600519", 900)], dates=_UNSET)
        self.assertEqual(code, 2)
        self.assertIn("[fatal] 池为空", err)
        self.assertNotIn("Traceback", err)

    def test_mongo_unavailable_exits_two(self):
        """Mongo 不可用 → 真实 loader 抛 UniverseError，CLI 转 [fatal] + 2。

        这里刻意不 patch `load_coverage_rows`，只把 `get_db` 打成 None，
        走的是 `_mongo_collection` 的真实分支。
        """
        with mock.patch("backend.db.get_db", return_value=None):
            code, _, err = _run_cli(["--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("[fatal]", err)
        self.assertIn("Mongo 不可用", err)
        self.assertNotIn("Traceback", err)

    def test_loader_exception_exits_two_without_traceback(self):
        """聚合异常 → [fatal]，不抛栈、不留半成品 JSON。"""
        with mock.patch.object(bu, "load_coverage_rows",
                               side_effect=RuntimeError("boom")):
            code, _, err = _run_cli(
                ["--out", self.out, "--json", self.json_path])
        self.assertEqual(code, 2)
        self.assertIn("[fatal] 读取 daily_bars 覆盖失败：boom", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(os.path.exists(self.json_path))

    def test_unwritable_out_path_exits_two(self):
        """--out 写不了 → [fatal] + 2，不抛 FileNotFoundError 栈。"""
        missing = os.path.join(self.tmp, "no_such_dir", "codes.txt")
        code, _, err = self._run_with(["--out", missing])
        self.assertEqual(code, 2)
        self.assertIn("[fatal] 写不了 --out", err)
        self.assertNotIn("Traceback", err)

    def test_invalid_tier_exits_two(self):
        """--tier 只允许 3y/1y/all。"""
        code, _, err = _run_cli(["--tier", "5y", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("--tier 只能是 3y/1y/all", err)

    def test_invalid_markets_exits_two(self):
        """--markets 非法值先于取数被拦。"""
        code, _, err = _run_cli(["--markets", "sh,us", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("未知的市场", err)

    def test_all_mixed_markets_exits_two(self):
        """`all` 与其他值混用 → 2。"""
        code, _, err = _run_cli(["--markets", "all,sh", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("不能与其他值混用", err)

    def test_negative_limit_exits_two(self):
        """--limit 不能为负。"""
        code, _, err = _run_cli(["--limit", "-1", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("--limit 不能为负", err)

    def test_bad_limit_type_exits_two(self):
        """`--limit abc` 由 argparse 拦下：返回 2（捕获 SystemExit，不冒泡）。"""
        code, _, err = _run_cli(["--limit", "abc", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_invalid_start_date_exits_two(self):
        """--start 必须是 YYYY-MM-DD（不做模糊解析）。"""
        code, _, err = _run_cli(["--start", "2023/11/01", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("--start 需要 YYYY-MM-DD", err)

    def test_invalid_listed_before_exits_two(self):
        """--listed-before 只收 YYYY-MM-DD 或 auto。"""
        code, _, err = _run_cli(
            ["--listed-before", "2023-13-01", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("--listed-before 需要 YYYY-MM-DD 或 auto", err)

    def test_start_after_end_exits_two(self):
        """--start 晚于 --end 是配置错误，直接拦。"""
        code, _, err = _run_cli(
            ["--start", "2025-01-01", "--end", "2023-11-01", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("晚于 --end", err)

    def test_end_is_recorded_in_json_and_header(self):
        """--end 只记录：写进 JSON 与文件头，不影响档位。"""
        code, _, _ = self._run_with(
            ["--end", "2026-10-30", "--out", self.out,
             "--json", self.json_path])
        self.assertEqual(code, 0)
        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["end"], "2026-10-30")
        with open(self.out, encoding="utf-8") as fh:
            self.assertIn("end=2026-10-30", fh.read().splitlines()[0])
        self.assertEqual(payload["total"], 5)   # 3y/stock 未截断时的只数


if __name__ == "__main__":
    unittest.main()
