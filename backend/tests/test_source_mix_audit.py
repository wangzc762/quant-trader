"""`backend/scripts/source_mix_audit` 的单元测试（全假数据，不联网、不连库）。

覆盖五层：

1. `source_segments` / `switch_points`：单源、两源、三源、正负跳变、缺 src、
   乱序日期、重复日期、脏日期、缺 close；
2. `summarize` / `filter_switches`：键集合、`max_jump_pct` 取绝对值、
   `min-jump` 含端点且丢弃 None；
3. `to_csv` / `build_payload`：列顺序、排序（None 最后）、CSV 里的空格子；
4. `load_rows` 与 CLI：一次 `find` + 投影、空结果不当错误、Mongo 不可用
   → 退出码 2 且不抛栈、`--json`/`--csv`/`--quiet`、参数/文件错误 → 2；
5. 2026-11 恢复流水线的新增参数：`--pool-file` 取交集、`--repair-out` 只写
   混源且按字典序、空结果写 0 字节、父目录自动创建、写失败 → 2，
   `mix_count` 对 `sources` 缺键/空值/单源的口径，以及**不传新参数时
   stdout 与 JSON 与改造前逐字节相同**（金标钉死）。

库/网络边界只有两个，测试各打一次桩：

- `audit.load_rows`：CLI 用例直接给它一个 `{code: rows}` 字典；
- `backend.db.get_db`：`load_rows` 的默认集合来源，用它验证「连不上 Mongo
  要退出 2」，不需要真的装 Mongo。

跑法：`python -m unittest backend.tests.test_source_mix_audit -v`
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from unittest import mock

from backend.scripts import source_mix_audit as audit

# 用来区分「显式传 None」与「这个键根本不存在」。
_OMIT = object()
_MISSING = object()


def _two_source_rows(prev_close=100.0, next_close=103.0):
    """tx → em 的最小两段序列；`_OMIT` 表示该行没有 `close` 键。"""
    prev = {"date": "2026-10-23", "src": "tx"}
    nxt = {"date": "2026-10-26", "src": "em"}
    if prev_close is not _OMIT:
        prev["close"] = prev_close
    if next_close is not _OMIT:
        nxt["close"] = next_close
    return [prev, nxt]


class _FakeCollection:
    """只实现 `find`：记录调用参数，按原样吐出预置文档。"""

    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.calls = []

    def find(self, query, projection=None):
        self.calls.append((query, projection))
        if self.error is not None:
            raise self.error
        return list(self.docs)


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


# ── 段与切换点 ──────────────────────────────────────────────────────────────

class SegmentsTest(unittest.TestCase):
    def test_single_source_has_no_switch(self):
        rows = [
            {"date": "2026-10-23", "src": "em", "close": 10.0},
            {"date": "2026-10-26", "src": "em", "close": 10.1},
            {"date": "2026-10-27", "src": "em", "close": 10.2},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual(segments, [{"src": "em", "first": "2026-10-23",
                                     "last": "2026-10-27", "n": 3}])
        self.assertEqual(audit.switch_points(segments, rows), [])
        summary = audit.summarize("000001", segments, [])
        self.assertTrue(summary["pure"])
        self.assertEqual(summary["n_segments"], 1)
        self.assertIsNone(summary["max_jump_pct"])

    def test_two_sources_split_segments_and_positive_jump(self):
        # 300760 的形态：tx 两段收在 102 → em 第一根 105.1
        rows = [
            {"date": "2026-10-22", "src": "tx", "close": 100.0},
            {"date": "2026-10-23", "src": "tx", "close": 102.0},
            {"date": "2026-10-26", "src": "em", "close": 105.1},
            {"date": "2026-10-27", "src": "em", "close": 106.0},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual(segments, [
            {"src": "tx", "first": "2026-10-22", "last": "2026-10-23", "n": 2},
            {"src": "em", "first": "2026-10-26", "last": "2026-10-27", "n": 2},
        ])
        switches = audit.switch_points(segments, rows)
        self.assertEqual(len(switches), 1)
        point = switches[0]
        self.assertEqual(point["date"], "2026-10-26")
        self.assertEqual((point["from_src"], point["to_src"]), ("tx", "em"))
        self.assertEqual((point["prev_close"], point["next_close"]),
                         (102.0, 105.1))
        self.assertAlmostEqual(point["jump_pct"], (105.1 - 102.0) / 102.0 * 100)

        summary = audit.summarize("300760", segments, switches)
        self.assertFalse(summary["pure"])
        self.assertEqual(summary["sources"], ["tx", "em"])
        self.assertAlmostEqual(summary["max_jump_pct"], 3.0392, places=4)

    def test_negative_jump_keeps_sign(self):
        rows = _two_source_rows(prev_close=100.0, next_close=97.0)
        segments = audit.source_segments(rows)
        point = audit.switch_points(segments, rows)[0]

        self.assertEqual(point["jump_pct"], -3.0)
        # 报表按幅度排，所以摘要里是绝对值；符号留给切换点明细
        self.assertEqual(audit.summarize("300760", segments, [point])
                         ["max_jump_pct"], 3.0)

    def test_three_sources_make_two_switches(self):
        rows = [
            {"date": "2026-10-22", "src": "tx", "close": 100.0},
            {"date": "2026-10-23", "src": "tx", "close": 101.0},
            {"date": "2026-10-26", "src": "em", "close": 103.0},
            {"date": "2026-10-27", "src": "bs", "close": 104.0},
            {"date": "2026-10-28", "src": "bs", "close": 105.0},
        ]
        segments = audit.source_segments(rows)
        switches = audit.switch_points(segments, rows)

        self.assertEqual([s["src"] for s in segments], ["tx", "em", "bs"])
        self.assertEqual([s["n"] for s in segments], [2, 1, 2])
        self.assertEqual([p["date"] for p in switches],
                         ["2026-10-26", "2026-10-27"])
        self.assertEqual([(p["from_src"], p["to_src"]) for p in switches],
                         [("tx", "em"), ("em", "bs")])
        self.assertEqual(switches[0]["prev_close"], 101.0)
        self.assertEqual(switches[0]["next_close"], 103.0)
        self.assertEqual(switches[1]["prev_close"], 103.0)
        self.assertEqual(switches[1]["next_close"], 104.0)

        summary = audit.summarize("300760", segments, switches)
        self.assertEqual(summary["sources"], ["tx", "em", "bs"])
        self.assertAlmostEqual(summary["max_jump_pct"],
                               abs((103.0 - 101.0) / 101.0 * 100))

    def test_missing_src_becomes_unknown(self):
        rows = [
            {"date": "2026-10-23", "close": 100.0},          # 没有 src
            {"date": "2026-10-26", "src": "", "close": 101.0},  # 空白 src
            {"date": "2026-10-27", "src": "em", "close": 103.0},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual(segments, [
            {"src": "unknown", "first": "2026-10-23", "last": "2026-10-26",
             "n": 2},
            {"src": "em", "first": "2026-10-27", "last": "2026-10-27", "n": 1},
        ])
        point = audit.switch_points(segments, rows)[0]
        self.assertEqual((point["from_src"], point["to_src"]),
                         ("unknown", "em"))

    def test_unsorted_dates_are_sorted_before_segmentation(self):
        rows = [
            {"date": "2026-10-26", "src": "em", "close": 103.0},
            {"date": "2026-10-22", "src": "tx", "close": 100.0},
            {"date": "2026-10-27", "src": "em", "close": 104.0},
            {"date": "2026-10-23", "src": "tx", "close": 101.0},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual([s["src"] for s in segments], ["tx", "em"])
        self.assertEqual((segments[0]["first"], segments[0]["last"]),
                         ("2026-10-22", "2026-10-23"))
        self.assertEqual((segments[1]["first"], segments[1]["last"]),
                         ("2026-10-26", "2026-10-27"))
        self.assertEqual(segments[0]["n"], 2)
        self.assertEqual(segments[1]["n"], 2)

    def test_duplicate_dates_keep_last_row(self):
        # 同一日期两条（其中一条用 datetime 写）：后写覆盖先写，src 与 close
        # 一起换掉。若保留第一条，切换点会变成 tx→em@101 而不是 103。
        rows = [
            {"date": "2026-10-23", "src": "tx", "close": 100.0},
            {"date": "2026-10-26", "src": "tx", "close": 101.0},
            {"date": datetime(2026, 10, 26), "src": "em", "close": 103.0},
            {"date": "2026-10-27", "src": "em", "close": 104.0},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual(segments, [
            {"src": "tx", "first": "2026-10-23", "last": "2026-10-23", "n": 1},
            {"src": "em", "first": "2026-10-26", "last": "2026-10-27", "n": 2},
        ])
        point = audit.switch_points(segments, rows)[0]
        self.assertEqual(point["date"], "2026-10-26")
        self.assertEqual((point["prev_close"], point["next_close"]),
                         (100.0, 103.0))

    def test_datetime_and_slash_dates_are_normalized(self):
        rows = [
            {"date": datetime(2026, 10, 23, 15, 0), "src": "tx", "close": 100.0},
            {"date": "2026/10/26", "src": "em", "close": 103.0},
            {"date": "2026-10-27 15:00:00", "src": "em", "close": 104.0},
            {"date": "20261029", "src": "em", "close": 105.0},
        ]
        segments = audit.source_segments(rows)

        self.assertEqual(segments, [
            {"src": "tx", "first": "2026-10-23", "last": "2026-10-23", "n": 1},
            {"src": "em", "first": "2026-10-26", "last": "2026-10-29", "n": 3},
        ])

    def test_unparseable_dates_are_dropped(self):
        rows = [
            {"date": "not-a-date", "src": "tx", "close": 1.0},
            {"date": None, "src": "tx", "close": 2.0},
            {"date": "", "src": "tx", "close": 3.0},
            {"date": "2026-13-40", "src": "tx", "close": 4.0},
            {"date": "2026-10-23", "src": "em", "close": 5.0},
        ]
        self.assertEqual(audit.source_segments(rows),
                         [{"src": "em", "first": "2026-10-23",
                           "last": "2026-10-23", "n": 1}])

    def test_non_mapping_rows_are_ignored(self):
        rows = [None, "2026-10-23", 3,
                {"date": "2026-10-23", "src": "em", "close": 5.0}]
        self.assertEqual(audit.source_segments(rows),
                         [{"src": "em", "first": "2026-10-23",
                           "last": "2026-10-23", "n": 1}])


class SwitchPointTest(unittest.TestCase):
    def test_missing_close_gives_none_without_guessing(self):
        cases = {
            "缺 next_close": _two_source_rows(next_close=_OMIT),
            "缺 prev_close": _two_source_rows(prev_close=_OMIT),
            "close 不是数字": _two_source_rows(next_close="abc"),
            "close 是 NaN": _two_source_rows(next_close=float("nan")),
        }
        for label, rows in cases.items():
            with self.subTest(label=label):
                segments = audit.source_segments(rows)
                point = audit.switch_points(segments, rows)[0]
                self.assertIsNone(point["jump_pct"])
                self.assertNotEqual(point["jump_pct"], 0.0,
                                    "缺 close 不能用 0 冒充")

    def test_zero_previous_close_gives_none(self):
        rows = _two_source_rows(prev_close=0, next_close=1.0)
        segments = audit.source_segments(rows)
        point = audit.switch_points(segments, rows)[0]

        self.assertEqual((point["prev_close"], point["next_close"]),
                         (0.0, 1.0))
        self.assertIsNone(point["jump_pct"], "前收为 0 时除法无意义")


# ── 摘要与过滤 ──────────────────────────────────────────────────────────────

class SourceMixSummarizeTest(unittest.TestCase):
    def _segments(self):
        return [
            {"src": "tx", "first": "2026-10-22", "last": "2026-10-23", "n": 2},
            {"src": "em", "first": "2026-10-26", "last": "2026-10-27", "n": 2},
        ]

    def test_shape_and_absolute_max(self):
        switches = [{"date": "2026-10-26", "from_src": "tx", "to_src": "em",
                     "prev_close": 102.0, "next_close": 99.0,
                     "jump_pct": -3.0}]
        summary = audit.summarize("300760", self._segments(), switches)

        self.assertEqual(set(summary),
                         {"code", "pure", "n_segments", "sources",
                          "max_jump_pct", "switches"})
        self.assertEqual(summary["code"], "300760")
        self.assertFalse(summary["pure"])
        self.assertEqual(summary["n_segments"], 2)
        self.assertEqual(summary["sources"], ["tx", "em"])
        self.assertEqual(summary["max_jump_pct"], 3.0)
        self.assertEqual(summary["switches"], switches)

    def test_none_jump_does_not_participate_in_max(self):
        switches = [{"jump_pct": None}, {"jump_pct": 2.0}]
        summary = audit.summarize("300760", self._segments(), switches)

        self.assertEqual(summary["max_jump_pct"], 2.0)
        self.assertIsNone(audit.summarize("300760", self._segments(),
                                          [{"jump_pct": None}])
                          ["max_jump_pct"])

    def test_empty_series(self):
        summary = audit.summarize("600000", [], [])

        self.assertEqual(summary, {"code": "600000", "pure": True,
                                   "n_segments": 0, "sources": [],
                                   "max_jump_pct": None, "switches": []})

    def test_sources_keep_first_appearance_order(self):
        # tx → em → tx：3 段但只有 2 个来源，方向必须按时间序保留
        segments = [
            {"src": "tx", "first": "2026-10-20", "last": "2026-10-21", "n": 2},
            {"src": "em", "first": "2026-10-22", "last": "2026-10-23", "n": 2},
            {"src": "bs", "first": "2026-10-24", "last": "2026-10-25", "n": 2},
        ]
        summary = audit.summarize("300760", segments, [])
        self.assertEqual(summary["sources"], ["tx", "em", "bs"])
        self.assertEqual(summary["n_segments"], 3)


class SourceMixFilterTest(unittest.TestCase):
    def test_threshold_is_inclusive_and_none_is_dropped(self):
        switches = [
            {"date": "d1", "jump_pct": 0.5},
            {"date": "d2", "jump_pct": -1.0},
            {"date": "d3", "jump_pct": 2.0},
            {"date": "d4", "jump_pct": None},
            {"date": "d5", "jump_pct": 1.0},
        ]
        kept = audit.filter_switches(switches, 1.0)

        # -1.0 与 1.0 都在端点上：>= 含等号
        self.assertEqual([point["date"] for point in kept],
                         ["d2", "d3", "d5"])
        self.assertEqual(
            [point["date"] for point in audit.filter_switches(switches, 0)],
            ["d1", "d2", "d3", "d5"])
        self.assertEqual(
            [point["date"] for point in audit.filter_switches(switches)],
            ["d2", "d3", "d5"], "默认阈值是 1.0")


# ── CSV / JSON 纯函数 ───────────────────────────────────────────────────────

class SourceMixCsvTest(unittest.TestCase):
    def _items(self):
        return [
            {"code": "600519", "pure": False, "n_segments": 2,
             "sources": ["tx", "em"], "max_jump_pct": 1.5,
             "switches": [{"jump_pct": 1.5}]},
            {"code": "300760", "pure": False, "n_segments": 2,
             "sources": ["tx", "em"], "max_jump_pct": 3.63,
             "switches": [{"jump_pct": 3.63}]},
            {"code": "000001", "pure": True, "n_segments": 1,
             "sources": ["em"], "max_jump_pct": None, "switches": []},
        ]

    def test_header_column_order_sort_and_empty_cells(self):
        text = audit.to_csv(self._items())
        lines = text.splitlines()

        self.assertEqual(lines[0],
                         "code,pure,n_segments,sources,max_jump_pct,"
                         "n_switches")
        # 按 max_jump_pct 降序，None 最后；1.5 展示成两位小数
        self.assertEqual(lines[1:], [
            "300760,0,2,tx/em,3.63,1",
            "600519,0,2,tx/em,1.50,1",
            "000001,1,1,em,,0",
        ])
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("\ufeff", text)

    def test_none_max_is_last_then_code_ascending(self):
        items = [
            {"code": "600000", "pure": True, "n_segments": 0,
             "sources": [], "max_jump_pct": None, "switches": []},
            {"code": "000001", "pure": True, "n_segments": 1,
             "sources": ["em"], "max_jump_pct": None, "switches": []},
        ]
        codes = [line.split(",")[0]
                 for line in audit.to_csv(items).splitlines()[1:]]
        self.assertEqual(codes, ["000001", "600000"])


class PayloadTest(unittest.TestCase):
    def test_payload_shape_and_max_tiebreak(self):
        items = [
            {"code": "600519", "pure": False, "n_segments": 2,
             "sources": ["tx", "em"], "max_jump_pct": 2.0,
             "switches": [{"date": "2026-10-26", "from_src": "tx",
                           "to_src": "em", "prev_close": 100.0,
                           "next_close": 102.0, "jump_pct": 2.0}]},
            {"code": "300760", "pure": False, "n_segments": 2,
             "sources": ["tx", "em"], "max_jump_pct": 2.0,
             "switches": []},
        ]
        payload = audit.build_payload(items, min_jump_pct=2.0,
                                      codes_file="codes.txt")

        self.assertEqual(set(payload),
                         {"min_jump_pct", "codes_file", "n_codes", "mixed",
                          "pure", "max", "rows"})
        self.assertEqual((payload["n_codes"], payload["mixed"],
                          payload["pure"]), (2, 2, 0))
        # 同分取 code 小的；rows 的顺序也是 300760 在前
        self.assertEqual(payload["max"],
                         {"code": "300760", "max_jump_pct": 2.0})
        self.assertEqual([row["code"] for row in payload["rows"]],
                         ["300760", "600519"])
        self.assertEqual(payload["rows"][1]["switches"], [
            {"date": "2026-10-26", "from_src": "tx", "to_src": "em",
             "prev_close": 100.0, "next_close": 102.0, "jump_pct": 2.0},
        ])


# ── 池过滤 / 混源计数 / 重建清单 ────────────────────────────────────────────

class PoolFilterTest(unittest.TestCase):
    """`--pool-file` 的核心：只做减法（交集），池里多出来的代码不凭空出现。"""

    def _rows(self):
        return [
            {"code": "300760", "sources": ["tx", "em"]},
            {"code": "000001", "sources": ["em"]},
            {"code": "600000", "sources": []},
        ]

    def test_keeps_only_intersection_in_row_order(self):
        kept = audit.filter_by_pool(self._rows(),
                                    ["600000", "300760", "999999"])

        self.assertEqual([row["code"] for row in kept], ["300760", "600000"])

    def test_pool_codes_absent_from_rows_add_nothing(self):
        self.assertEqual(audit.filter_by_pool(self._rows(),
                                              ["999999", "123456"]), [])

    def test_empty_pool_or_empty_rows(self):
        self.assertEqual(audit.filter_by_pool(self._rows(), []), [])
        self.assertEqual(audit.filter_by_pool([], ["300760"]), [])
        self.assertEqual(audit.filter_by_pool(None, ["300760"]), [])

    def test_blank_pool_entries_and_non_mapping_rows_are_skipped(self):
        rows = self._rows() + [None, "300760", 3, {"no_code": 1}]
        kept = audit.filter_by_pool(rows, ["300760", "", None, "  "])

        self.assertEqual([row["code"] for row in kept], ["300760"])

    def test_codes_are_compared_after_strip(self):
        rows = [{"code": " 300760 "}]
        self.assertEqual(audit.filter_by_pool(rows, ["300760"]), rows)


class MixCountTest(unittest.TestCase):
    """`mix_count` 的口径：来源数 >1 才算混源（事故当天 252/775 的口径）。"""

    def test_counts_rows_with_two_or_more_sources(self):
        rows = [
            {"code": "300760", "sources": ["tx", "em"]},
            {"code": "600519", "sources": ["tx", "em", "bs"]},
            {"code": "000001", "sources": ["em"]},
        ]
        self.assertEqual(audit.mix_count(rows), 2)

    def test_missing_key_none_and_empty_are_not_mixed(self):
        rows = [
            {"code": "600000"},                          # 缺 sources 键
            {"code": "600001", "sources": None},
            {"code": "600002", "sources": []},
            {"code": "600003", "sources": ""},
            {"code": "600004", "sources": "   "},
            {"code": "600005", "sources": ["  ", None]},
            {"code": "600006", "sources": ["em"]},       # 单源
            {"code": "600007", "sources": "em"},         # 裸字符串单源
        ]
        self.assertEqual(audit.mix_count(rows), 0)

    def test_duplicate_sources_count_as_one(self):
        # `["tx", "tx"]` 不是混源：否则单源票会被写进重建清单，白跑一次重建。
        self.assertEqual(audit.mix_count([{"sources": ["tx", "tx"]}]), 0)
        self.assertEqual(
            audit.mix_count([{"sources": ["tx", " em ", "em"]}]), 1)
        self.assertEqual(audit.mix_count([{"sources": "tx/em"}]), 1)

    def test_non_mapping_and_odd_values_are_ignored(self):
        rows = [None, "300760", 7, {"sources": 3}]
        self.assertEqual(audit.mix_count(rows), 0)

    def test_empty_inputs(self):
        self.assertEqual(audit.mix_count([]), 0)
        self.assertEqual(audit.mix_count(None), 0)

    def test_matches_repair_list_length(self):
        items = [
            {"code": "300760", "sources": ["tx", "em"]},
            {"code": "000001", "sources": ["em"]},
            {"code": "600519", "sources": ["tx", "em"]},
        ]
        self.assertEqual(audit.mix_count(items),
                         len(audit.repair_codes(items)))


class RepairListTest(unittest.TestCase):
    """`write_repair_list`：只写混源、字典序、`\\n` 结尾、空结果 0 字节。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _mixed(self, code, sources=("tx", "em")):
        return {"code": code, "sources": list(sources)}

    def test_writes_only_mixed_codes_in_lexicographic_order(self):
        rows = [
            self._mixed("600519"),
            {"code": "000001", "sources": ["em"]},
            self._mixed("300760"),
            {"code": "600000", "sources": []},
        ]
        path = os.path.join(self.dir, "repair.txt")
        written = audit.write_repair_list(path, rows)

        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertEqual(written, 2)
        self.assertEqual(raw, b"300760\n600519\n")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "不能带 BOM")
        self.assertNotIn(b"\r", raw, "不能是 CRLF")
        self.assertTrue(raw.endswith(b"\n"))

    def test_empty_result_creates_zero_byte_file(self):
        path = os.path.join(self.dir, "repair.txt")
        written = audit.write_repair_list(
            path, [{"code": "000001", "sources": ["em"]}])

        self.assertEqual(written, 0)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.path.getsize(path), 0)

    def test_parent_directories_are_created(self):
        path = os.path.join(self.dir, "logs", "2026-11", "repair.txt")
        written = audit.write_repair_list(path, [self._mixed("300760")])

        self.assertEqual(written, 1)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"300760\n")

    def test_rewrite_truncates_previous_content(self):
        path = os.path.join(self.dir, "repair.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("600519\n000001\n")

        written = audit.write_repair_list(path, [self._mixed("300760")])

        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"300760\n")
        self.assertEqual(written, 1)

    def test_repair_codes_dedupes_and_sorts(self):
        rows = [self._mixed("600519"), self._mixed("300760"),
                self._mixed("300760"), {"code": "000001", "sources": ["em"]}]
        self.assertEqual(audit.repair_codes(rows), ["300760", "600519"])
        self.assertEqual(audit.repair_codes([]), [])

    def test_write_failure_raises_oserror(self):
        # 目标是个已存在的目录：建目录成功、open 必失败（POSIX
        # IsADirectoryError / Windows PermissionError，都是 OSError）。
        path = os.path.join(self.dir, "a_directory")
        os.makedirs(path)
        with self.assertRaises(OSError):
            audit.write_repair_list(path, [self._mixed("300760")])


# ── 唯一的库读取入口 ────────────────────────────────────────────────────────

class LoadRowsTest(unittest.TestCase):
    def _docs(self):
        return [
            {"code": "600519", "date": "2026-10-23", "src": "em",
             "close": 1500.0},
            {"code": "000858", "date": "2026-10-26", "src": "tx",
             "close": 120.0},
        ]

    def test_groups_by_code_with_one_find(self):
        coll = _FakeCollection(self._docs())
        grouped = audit.load_rows(["600519", "000858"], coll=coll)

        self.assertEqual(grouped["600519"], [self._docs()[0]])
        self.assertEqual(grouped["000858"], [self._docs()[1]])
        self.assertEqual(len(coll.calls), 1, "整批只应查一次库")
        query, projection = coll.calls[0]
        self.assertEqual(query, {"code": {"$in": ["600519", "000858"]}})
        self.assertEqual(projection,
                         {"_id": 0, "code": 1, "date": 1, "src": 1,
                          "close": 1})

    def test_empty_result_is_not_an_error(self):
        grouped = audit.load_rows(["600519", "000858"],
                                  coll=_FakeCollection([]))

        self.assertEqual(grouped, {"600519": [], "000858": []})

    def test_only_requested_codes_are_grouped(self):
        docs = self._docs() + [
            {"code": "999999", "date": "2026-10-23", "src": "em"},
            None,
            "not-a-doc",
        ]
        grouped = audit.load_rows(["600519"], coll=_FakeCollection(docs))

        self.assertEqual(grouped, {"600519": [self._docs()[0]]})
        self.assertNotIn("999999", grouped)

    def test_empty_codes_short_circuits(self):
        coll = _FakeCollection(error=AssertionError("不该查库"))
        self.assertEqual(audit.load_rows([], coll=coll), {})
        self.assertEqual(coll.calls, [])

    def test_default_coll_comes_from_get_db(self):
        db = _FakeDB(_FakeCollection([]))
        with mock.patch("backend.db.get_db", return_value=db):
            grouped = audit.load_rows(["600519"])

        self.assertEqual(grouped, {"600519": []})
        self.assertEqual(db.names, ["daily_bars"])

    def test_mongo_unavailable_raises(self):
        with mock.patch("backend.db.get_db", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                audit.load_rows(["600519"])

        self.assertIn("Mongo 不可用", str(ctx.exception))

    def test_find_failure_is_wrapped(self):
        coll = _FakeCollection(error=ValueError("boom"))
        with self.assertRaises(RuntimeError) as ctx:
            audit.load_rows(["600519"], coll=coll)

        self.assertIn("读取 daily_bars 失败", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, ValueError)


# ── CLI ─────────────────────────────────────────────────────────────────────

class SourceMixCliTest(unittest.TestCase):
    def setUp(self):
        # 失败路径会 logger.warning，测试输出里不需要这些噪声
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.codes = os.path.join(self.dir, "codes.txt")
        self._write("# 混源审计候选\n300760\n\n000001\n600000\n")

    def _write(self, text):
        with open(self.codes, "w", encoding="utf-8-sig", newline="\n") as fh:
            fh.write(text)

    def _mapping(self):
        """300760 混源、000001 单源、600000 无数据。"""
        return {
            "300760": [
                {"code": "300760", "date": "2026-10-23", "src": "tx",
                 "close": 100.0},
                {"code": "300760", "date": "2026-10-26", "src": "em",
                 "close": 103.63},
            ],
            "000001": [
                {"code": "000001", "date": "2026-10-23", "src": "em",
                 "close": 10.0},
                {"code": "000001", "date": "2026-10-26", "src": "em",
                 "close": 10.2},
            ],
            "600000": [],
        }

    def _run(self, argv, rows=_MISSING):
        out, err = io.StringIO(), io.StringIO()
        if rows is _MISSING:
            ctx = contextlib.nullcontext()
        else:
            ctx = mock.patch.object(audit, "load_rows", return_value=rows)
        with ctx, redirect_stdout(out), redirect_stderr(err):
            code = audit.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _write_pool(self, text, name="pool.txt"):
        """池文件与 `--codes-file` 同一套格式（BOM 也要能读）。"""
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8-sig", newline="\n") as fh:
            fh.write(text)
        return path

    def _repair_rows(self):
        """600519 / 300760 都是混源，但 600519 跳变更大（报表排第一）。

        用来钉住「重建清单是字典序，不是报表的跳变降序」：300760 必须排在
        600519 前面。
        """
        return {
            "300760": [
                {"date": "2026-10-23", "src": "tx", "close": 100.0},
                {"date": "2026-10-26", "src": "em", "close": 103.63},
            ],
            "600519": [
                {"date": "2026-10-23", "src": "tx", "close": 1500.0},
                {"date": "2026-10-26", "src": "em", "close": 1600.0},
            ],
            "000001": [
                {"date": "2026-10-23", "src": "em", "close": 10.0},
                {"date": "2026-10-26", "src": "em", "close": 10.2},
            ],
        }

    def test_stdout_table_and_summary(self):
        rc, out, _err = self._run(["--codes-file", self.codes],
                                  rows=self._mapping())

        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], "code 段数 源 最大跳变% 切换点数")
        self.assertEqual(lines[1], "300760 2 tx/em 3.63 1")
        self.assertEqual(lines[2], "000001 1 em - 0")
        self.assertEqual(lines[3], "600000 0 - - 0")
        self.assertEqual(lines[4], "")
        self.assertEqual(lines[5],
                         "混源 1 只 / 单源 2 只 / 最大跳变 3.63%（300760）")
        self.assertEqual(len(lines), 6)
        self.assertTrue(out.endswith(
            "混源 1 只 / 单源 2 只 / 最大跳变 3.63%（300760）\n"))

    def test_min_jump_filters_switches_but_not_purity(self):
        # 3.63% 被 5% 阈值挡掉：切换点数归零、max 变 None，但段数仍是 2，
        # 「混源」的身份不因阈值而改变。
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--min-jump", "5"],
            rows=self._mapping())

        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[1], "000001 1 em - 0")
        self.assertEqual(lines[2], "300760 2 tx/em - 0")
        self.assertEqual(lines[3], "600000 0 - - 0")
        self.assertEqual(lines[-1],
                         "混源 1 只 / 单源 2 只 / 最大跳变 -")

    def test_json_payload_structure(self):
        path = os.path.join(self.dir, "out.json")
        rc, _out, _err = self._run(
            ["--codes-file", self.codes, "--json", path],
            rows=self._mapping())
        self.assertEqual(rc, 0)

        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "不能带 BOM")
        payload = json.loads(raw.decode("utf-8"))

        self.assertEqual(set(payload),
                         {"min_jump_pct", "codes_file", "n_codes", "mixed",
                          "pure", "max", "rows"})
        self.assertEqual(payload["min_jump_pct"], 1.0)
        self.assertEqual(payload["codes_file"], self.codes)
        self.assertEqual((payload["n_codes"], payload["mixed"],
                          payload["pure"]), (3, 1, 2))
        self.assertEqual(payload["max"],
                         {"code": "300760", "max_jump_pct": 3.63})

        rows = payload["rows"]
        self.assertEqual([row["code"] for row in rows],
                         ["300760", "000001", "600000"])
        first = rows[0]
        self.assertEqual(set(first), {"code", "pure", "n_segments", "sources",
                                      "max_jump_pct", "n_switches",
                                      "switches"})
        self.assertFalse(first["pure"])
        self.assertEqual(first["n_segments"], 2)
        self.assertEqual(first["sources"], ["tx", "em"])
        self.assertEqual(first["max_jump_pct"], 3.63)
        self.assertEqual(first["n_switches"], 1)
        self.assertEqual(first["switches"], [{
            "date": "2026-10-26", "from_src": "tx", "to_src": "em",
            "prev_close": 100.0, "next_close": 103.63, "jump_pct": 3.63,
        }])
        self.assertTrue(rows[1]["pure"])
        self.assertEqual(rows[1]["max_jump_pct"], None)
        self.assertEqual(rows[2]["n_segments"], 0)
        self.assertEqual(rows[2]["switches"], [])

    def test_csv_matches_stdout_order(self):
        path = os.path.join(self.dir, "out.csv")
        rc, _out, _err = self._run(
            ["--codes-file", self.codes, "--csv", path],
            rows=self._mapping())
        self.assertEqual(rc, 0)

        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8")
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.splitlines(), [
            "code,pure,n_segments,sources,max_jump_pct,n_switches",
            "300760,0,2,tx/em,3.63,1",
            "000001,1,1,em,,0",
            "600000,1,0,,,0",
        ])

    def test_empty_data_exits_zero(self):
        self._write("600519\n")
        rc, out, _err = self._run(["--codes-file", self.codes],
                                  rows={"600519": []})

        self.assertEqual(rc, 0, "空结果是没有数据，不是错误")
        lines = out.splitlines()
        self.assertEqual(lines[0], "code 段数 源 最大跳变% 切换点数")
        self.assertEqual(lines[1], "600519 0 - - 0")
        self.assertEqual(lines[-1], "混源 0 只 / 单源 1 只 / 最大跳变 -")

    def test_missing_close_switch_is_none_and_sorts_last(self):
        # 300760 切到 em 的那根没有 close：段数仍是 2，但切换点幅度未知，
        # 被 min-jump 过滤（切换点数 0）；max 是 None，必须排在真有跳变的
        # 000001 后面（不能当 0 参与排序）。
        self._write("300760\n000001\n")
        rows = {
            "300760": [
                {"date": "2026-10-23", "src": "tx", "close": 100.0},
                {"date": "2026-10-26", "src": "em"},
            ],
            "000001": [
                {"date": "2026-10-23", "src": "em", "close": 10.0},
                {"date": "2026-10-26", "src": "tx", "close": 12.0},
            ],
        }
        rc, out, _err = self._run(["--codes-file", self.codes], rows=rows)

        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[1], "000001 2 em/tx 20.00 1")
        self.assertEqual(lines[2], "300760 2 tx/em - 0")
        self.assertEqual(lines[-1],
                         "混源 2 只 / 单源 0 只 / 最大跳变 20.00%（000001）")

    def test_quiet_prints_only_summary(self):
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--quiet"], rows=self._mapping())

        self.assertEqual(rc, 0)
        self.assertEqual(out,
                         "混源 1 只 / 单源 2 只 / 最大跳变 3.63%（300760）\n")

    # ── --pool-file / --repair-out（2026-11 恢复流水线） ────────────────────

    def test_pool_file_keeps_only_intersection(self):
        # 池里 "1" 是 Excel 吃掉前导零的写法（补成 000001），999999 不在
        # --codes-file 里：交集里没有它，不查也不报。
        pool = self._write_pool("# 灾后池\n1\n300760\n\n999999\n")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--pool-file", pool],
            rows=self._mapping())

        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], "code 段数 源 最大跳变% 切换点数")
        self.assertEqual(lines[1], "300760 2 tx/em 3.63 1")
        self.assertEqual(lines[2], "000001 1 em - 0")
        self.assertEqual([line.split()[0] for line in lines[1:3]],
                         ["300760", "000001"])
        self.assertNotIn("600000", out, "池外代码不能被带进报表")
        self.assertEqual(lines[3], "")
        self.assertEqual(lines[4],
                         "混源 1 只 / 单源 1 只 / 最大跳变 3.63%（300760）")
        self.assertEqual(lines[5], "混源 1 只 / 单源 1 只")
        self.assertEqual(len(lines), 6)

    def test_pool_file_missing_exits_two_before_query(self):
        missing = os.path.join(self.dir, "no_such_pool.txt")
        with mock.patch.object(audit, "load_rows") as loader:
            rc, out, err = self._run(
                ["--codes-file", self.codes, "--pool-file", missing])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--pool-file", err)
        self.assertIn(missing, err)
        self.assertNotIn("Traceback", err)
        loader.assert_not_called()

    def test_pool_file_without_valid_codes_exits_two_before_query(self):
        pool = self._write_pool("# 只有注释\n\n abc \n")
        with mock.patch.object(audit, "load_rows") as loader:
            rc, out, err = self._run(
                ["--codes-file", self.codes, "--pool-file", pool])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("没有任何有效代码", err)
        loader.assert_not_called()

    def test_pool_file_without_intersection_exits_two(self):
        pool = self._write_pool("600519\n")
        rc, out, err = self._run(
            ["--codes-file", self.codes, "--pool-file", pool],
            rows=self._mapping())

        self.assertEqual(rc, 2, "池与清单没有交集是参数错，不是「没有混源」")
        self.assertEqual(out, "", "没有可审的代码时 stdout 不能有半张表")
        self.assertIn("[fatal]", err)
        self.assertIn("没有交集", err)

    def test_repair_out_writes_mixed_codes_in_lexicographic_order(self):
        self._write("600519\n300760\n000001\n")
        path = os.path.join(self.dir, "rebuild.txt")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--repair-out", path],
            rows=self._repair_rows())

        self.assertEqual(rc, 0)
        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertEqual(raw, b"300760\n600519\n",
                         "清单是字典序，不是报表的最大跳变降序")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)
        lines = out.splitlines()
        self.assertEqual([line.split()[0] for line in lines[1:4]],
                         ["600519", "300760", "000001"],
                         "stdout 仍按最大跳变降序")
        self.assertEqual(lines[-1],
                         f"混源 2 只 / 单源 1 只（已写入 {path}）")

    def test_repair_out_empty_writes_zero_byte_file_and_note(self):
        self._write("000001\n600000\n")
        path = os.path.join(self.dir, "rebuild.txt")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--repair-out", path],
            rows=self._mapping())

        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(path), "没有混源也要写（空）文件")
        self.assertEqual(os.path.getsize(path), 0)
        lines = out.splitlines()
        self.assertEqual(lines[-2], "混源 0 只 / 单源 2 只 / 最大跳变 -")
        self.assertEqual(
            lines[-1],
            f"混源 0 只 / 单源 2 只（没有混源代码，已写入空文件 {path}）")

    def test_repair_out_creates_missing_parent_directories(self):
        path = os.path.join(self.dir, "logs", "2026-11", "rebuild.txt")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--repair-out", path],
            rows=self._mapping())

        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isdir(os.path.dirname(path)))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"300760\n")
        self.assertEqual(out.splitlines()[-1],
                         f"混源 1 只 / 单源 2 只（已写入 {path}）")

    def test_repair_out_write_failure_exits_two(self):
        path = os.path.join(self.dir, "rebuild.txt")
        with mock.patch.object(audit, "write_repair_list",
                               side_effect=OSError("disk full")):
            rc, out, err = self._run(
                ["--codes-file", self.codes, "--repair-out", path],
                rows=self._mapping())

        self.assertEqual(rc, 2)
        self.assertEqual(out, "", "写失败时 stdout 不能有半张表")
        self.assertIn("[fatal]", err)
        self.assertIn("--repair-out", err)
        self.assertIn("disk full", err)
        self.assertNotIn("Traceback", err)

    def test_repair_out_pointing_at_directory_exits_two_before_query(self):
        with mock.patch.object(audit, "load_rows") as loader:
            rc, out, err = self._run(
                ["--codes-file", self.codes, "--repair-out", self.dir])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--repair-out", err)
        self.assertIn("目录", err)
        loader.assert_not_called()

    def test_pool_and_repair_out_together(self):
        pool = self._write_pool("# 灾后池\n300760\n000001\n")
        repair = os.path.join(self.dir, "logs", "rebuild.txt")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--pool-file", pool,
             "--repair-out", repair], rows=self._mapping())

        self.assertEqual(rc, 0)
        with open(repair, "rb") as fh:
            self.assertEqual(fh.read(), b"300760\n", "池外的混源不能进清单")
        self.assertEqual(out.splitlines()[-1],
                         f"混源 1 只 / 单源 1 只（已写入 {repair}）")

    def test_quiet_with_repair_out_still_prints_footer(self):
        path = os.path.join(self.dir, "rebuild.txt")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--quiet", "--repair-out", path],
            rows=self._mapping())

        self.assertEqual(rc, 0)
        self.assertEqual(out,
                         "混源 1 只 / 单源 2 只 / 最大跳变 3.63%（300760）\n"
                         f"混源 1 只 / 单源 2 只（已写入 {path}）\n")

    def test_json_mix_count_appears_only_in_new_mode(self):
        legacy = os.path.join(self.dir, "legacy.json")
        pool = self._write_pool("300760\n000001\n600000\n")
        modern = os.path.join(self.dir, "modern.json")
        repair = os.path.join(self.dir, "rebuild.txt")

        rc, _out, _err = self._run(
            ["--codes-file", self.codes, "--json", legacy], rows=self._mapping())
        self.assertEqual(rc, 0)
        rc, _out, _err = self._run(
            ["--codes-file", self.codes, "--json", modern, "--pool-file", pool],
            rows=self._mapping())
        self.assertEqual(rc, 0)
        with_repair = os.path.join(self.dir, "repair.json")
        rc, _out, _err = self._run(
            ["--codes-file", self.codes, "--json", with_repair,
             "--repair-out", repair], rows=self._mapping())
        self.assertEqual(rc, 0)

        with open(legacy, "rb") as fh:
            old = json.loads(fh.read().decode("utf-8"))
        with open(modern, "rb") as fh:
            new = json.loads(fh.read().decode("utf-8"))
        with open(with_repair, "rb") as fh:
            repaired = json.loads(fh.read().decode("utf-8"))

        self.assertNotIn("mix_count", old, "不传新参数时 JSON 不能多键")
        self.assertEqual(new["mix_count"], 1)
        self.assertEqual(repaired["mix_count"], 1)
        self.assertEqual(repaired["mix_count"],
                         len(audit.repair_codes(repaired["rows"])),
                         "mix_count 必须与重建清单条数一致")

    def test_legacy_stdout_and_json_are_byte_identical(self):
        """不传新参数：stdout 与 JSON 与改造前**逐字节**相同（金标）。

        这条是向后兼容的闸门：`mix_count` 与末尾那行计数都不许在这里出现，
        否则已经在 diff 这两份产物的脚本会莫名多一行/多一个键。
        """
        path = os.path.join(self.dir, "out.json")
        rc, out, _err = self._run(
            ["--codes-file", self.codes, "--json", path], rows=self._mapping())

        self.assertEqual(rc, 0)
        self.assertEqual(out,
                         "code 段数 源 最大跳变% 切换点数\n"
                         "300760 2 tx/em 3.63 1\n"
                         "000001 1 em - 0\n"
                         "600000 0 - - 0\n"
                         "\n"
                         "混源 1 只 / 单源 2 只 / 最大跳变 3.63%（300760）\n")

        expected = {
            "min_jump_pct": 1.0,
            "codes_file": self.codes,
            "n_codes": 3,
            "mixed": 1,
            "pure": 2,
            "max": {"code": "300760", "max_jump_pct": 3.63},
            "rows": [
                {"code": "300760", "pure": False, "n_segments": 2,
                 "sources": ["tx", "em"], "max_jump_pct": 3.63,
                 "n_switches": 1,
                 "switches": [{"date": "2026-10-26", "from_src": "tx",
                               "to_src": "em", "prev_close": 100.0,
                               "next_close": 103.63, "jump_pct": 3.63}]},
                {"code": "000001", "pure": True, "n_segments": 1,
                 "sources": ["em"], "max_jump_pct": None, "n_switches": 0,
                 "switches": []},
                {"code": "600000", "pure": True, "n_segments": 0,
                 "sources": [], "max_jump_pct": None, "n_switches": 0,
                 "switches": []},
            ],
        }
        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertEqual(raw.decode("utf-8"),
                         json.dumps(expected, ensure_ascii=False, indent=2)
                         + "\n")

    def test_empty_codes_file_exits_two(self):
        self._write("# 只有注释\n\n   \n")
        rc, out, err = self._run(["--codes-file", self.codes])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("[fatal]", err)
        self.assertIn("没有任何有效代码", err)

    def test_missing_codes_file_exits_two(self):
        missing = os.path.join(self.dir, "nope.txt")
        rc, out, err = self._run(["--codes-file", missing])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes-file", err)
        self.assertIn(missing, err)
        self.assertNotIn("Traceback", err)

    def test_mongo_failure_exits_two_without_traceback(self):
        cases = {
            "get_db 返回 None": {"return_value": None},
            "get_db 抛异常": {"side_effect": RuntimeError("Mongo 断了")},
        }
        for label, kwargs in cases.items():
            with self.subTest(label=label):
                with mock.patch("backend.db.get_db", **kwargs):
                    rc, out, err = self._run(["--codes-file", self.codes])

                self.assertEqual(rc, 2)
                self.assertEqual(out, "", "失败时 stdout 不能有半张表")
                self.assertIn("[fatal]", err)
                self.assertIn("Mongo", err)
                self.assertNotIn("Traceback", err)

    def test_negative_min_jump_exits_two_before_query(self):
        with mock.patch.object(audit, "load_rows") as loader:
            rc, _out, err = self._run(
                ["--codes-file", self.codes, "--min-jump", "-1"])

        self.assertEqual(rc, 2)
        self.assertIn("--min-jump", err)
        loader.assert_not_called()

    def test_non_numeric_min_jump_exits_two(self):
        with mock.patch.object(audit, "load_rows") as loader:
            rc, _out, err = self._run(
                ["--codes-file", self.codes, "--min-jump", "abc"])

        self.assertEqual(rc, 2)
        self.assertIn("[fatal]", err)
        loader.assert_not_called()

    def test_bad_output_dir_exits_two_before_query(self):
        bad = os.path.join(self.dir, "no_such_dir", "out.json")
        with mock.patch.object(audit, "load_rows") as loader:
            rc, _out, err = self._run(
                ["--codes-file", self.codes, "--json", bad])

        self.assertEqual(rc, 2)
        self.assertIn("--json", err)
        loader.assert_not_called()

    def test_missing_required_argument_exits_two(self):
        rc, out, err = self._run([])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("[fatal]", err)
        self.assertIn("codes-file", err)

    def test_help_lists_contract_flags(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            audit.main(["--help"])

        self.assertEqual(ctx.exception.code, 0)
        text = out.getvalue()
        for flag in ("--codes-file", "--min-jump", "--json", "--csv",
                     "--quiet", "--pool-file", "--repair-out"):
            self.assertIn(flag, text)


if __name__ == "__main__":
    unittest.main()
