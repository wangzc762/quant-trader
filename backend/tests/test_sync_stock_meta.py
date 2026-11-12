"""`backend/scripts/sync_stock_meta` 的单元测试：全假数据，不联网、不连库。

打桩点只有两个，都在外部边界上：

- `sm.fetch_rows`：网络边界。真实实现里才 `import akshare`，测试里连包都不碰；
- `sm._collection`：库边界（`get_db()` 的薄封装）。给 `side_effect` 抛错就能
  证明 `--dry-run` 真的没读也没写；给 `FakeColl` 就能验证 upsert 的批量与 `_id`。

纯函数（`normalize_code` / `normalize_date` / `parse_rows` / `etf_records` /
`merge_meta` / `find_market_mismatches` / `repair_market` / `changed_fields` /
`listed_before` / `summarize` / `stats_line`）一律跑真代码。

为什么这些断言值得写
--------------------
上市日期是回测 universe 的过滤器。错一位代码（补零、少一位）会让另一只股票
混进候选；错一个日期会让新股出现在它还没上市的窗口里。所以这里对「非法值」
的期望一律是**空结果**（宁可漏，不可错），而不是「尽量修一下」。

跑法：python -m unittest backend.tests.test_sync_stock_meta -v
"""
import io
import json
import logging
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from unittest import mock

from backend.scripts import sync_stock_meta as sm


def setUpModule():
    """整个模块关掉日志。

    脚本在抓取失败时会 `logger.warning` 一句中文，测试进程没有 handler 时
    logging 会走 lastResort 直接写 stderr —— 混在用例输出里既像失败，也可能
    撞上控制台编码。这里统一掐掉，异常仍然靠返回值/`errors` 断言。
    """
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


# ── 夹具：两种列名变体、脏行、重复代码 ──────────────────────────────────────

def _sh_row(code, name, listed):
    """akshare 1.18 沪市返回的形状（上市日期是 datetime.date）。"""
    return {"证券代码": code, "证券简称": name, "上市日期": listed}


def _sz_row(code, name, listed):
    """akshare 1.18 深市返回的形状（日期是字符串）。"""
    return {"A股代码": code, "A股简称": name, "A股上市日期": listed}


class _FakeFrame:
    """只认 `to_dict("records")` 的最小 DataFrame 替身（不引 pandas）。"""

    def __init__(self, records):
        self._records = list(records)

    def to_dict(self, orient="records"):
        if orient != "records":
            raise TypeError(orient)
        return [dict(r) for r in self._records]


class FakeColl:
    """假集合：记下每次 `bulk_write` 的 ops，`find` 返回预置文档。"""

    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.batches = []

    def find(self, *args, **kwargs):
        return list(self.docs)

    def bulk_write(self, ops, ordered=False):
        self.batches.append(list(ops))
        return None


def _empty_fetch():
    return {"sh": [], "sz": [], "errors": {}}


class StockMetaNormalizeCodeTest(unittest.TestCase):
    """代码归一：6 位数字，别的都不认。"""

    def test_strips_prefix_and_suffix(self):
        for raw in ("600519", " sh600519 ", "600519.SH", "sh.600519", "SH600519"):
            self.assertEqual(sm.normalize_code(raw), "600519", raw)
        for raw in ("000001", "SZ000001", "sz.000001", "000001.SZ"):
            self.assertEqual(sm.normalize_code(raw), "000001", raw)

    def test_accepts_int_and_float_but_keeps_six_digits(self):
        self.assertEqual(sm.normalize_code(600519), "600519")
        self.assertEqual(sm.normalize_code(600519.0), "600519")

    def test_leading_zeros_are_preserved_from_strings(self):
        self.assertEqual(sm.normalize_code("000001"), "000001")
        self.assertNotEqual(sm.normalize_code("000001"), sm.normalize_code(1))

    def test_rejects_illegal_input(self):
        # 不足 / 超出 6 位、非数字、None、空串、NaN、小数一律空串。
        # 特别注意不做 zfill：源数据丢了前导零时补零等于凭空造一只股票。
        for raw in ("60051", "6005199", "abcdef", "600 519", "", None,
                    1, 600519.5, float("nan"), "sh", ".SH"):
            self.assertEqual(sm.normalize_code(raw), "", repr(raw))


class NormalizeDateTest(unittest.TestCase):
    """日期归一：统一成 `YYYY-MM-DD`，非法空串。"""

    def test_accepts_four_shapes(self):
        self.assertEqual(sm.normalize_date("2020-01-02"), "2020-01-02")
        self.assertEqual(sm.normalize_date("20200102"), "2020-01-02")
        self.assertEqual(sm.normalize_date("2020/1/2"), "2020-01-02")
        self.assertEqual(sm.normalize_date("2020-1-2"), "2020-01-02")

    def test_accepts_datetime_date_and_timestamp_text(self):
        self.assertEqual(sm.normalize_date(datetime(2020, 1, 3, 15, 30)), "2020-01-03")
        self.assertEqual(sm.normalize_date(date(2020, 1, 4)), "2020-01-04")
        self.assertEqual(sm.normalize_date("2020-01-02 00:00:00"), "2020-01-02")

    def test_rejects_invalid(self):
        # 2020-02-30 是「格式对、日子不存在」：必须判非法，不能顺延成 03-01
        for raw in ("", None, "abc", "2020-02-30", "202001", "nan", "None",
                    float("nan"), "2020年1月2日"):
            self.assertEqual(sm.normalize_date(raw), "", repr(raw))


class ParseRowsTest(unittest.TestCase):
    """列名变体 / 缺列 / 重复代码 / 脏行。"""

    def test_sh_columns(self):
        rows = [_sh_row("600519", "贵州茅台", date(2001, 8, 27)),
                _sh_row("600036", "招商银行", "2002-04-09")]
        parsed = sm.parse_rows(rows, "sh")

        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed.skipped, 0)
        self.assertEqual(parsed[0], {"code": "600519", "name": "贵州茅台",
                                     "list_date": "2001-08-27", "market": "sh",
                                     "source": "akshare.stock_info_sh_name_code"})
        self.assertEqual(parsed[1]["list_date"], "2002-04-09")

    def test_sz_columns(self):
        parsed = sm.parse_rows([_sz_row("000001", "平安银行", "1991-04-03")], "sz")

        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["code"], "000001")
        self.assertEqual(parsed[0]["market"], "sz")
        self.assertEqual(parsed[0]["source"], "akshare.stock_info_sz_name_code")

    def test_old_version_column_names_still_match(self):
        # 老版本 / 新版本的候选列名（上市时间 / 名称 / 代码）必须也能解析
        rows = [{"代码": "600519", "名称": "贵州茅台", "上市时间": "2001-08-27"}]
        parsed = sm.parse_rows(rows, "sh")

        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["name"], "贵州茅台")
        self.assertEqual(parsed[0]["list_date"], "2001-08-27")

    def test_missing_date_column_skips_everything_without_raising(self):
        # 整个日期列改名且不认识：不是崩，而是整批跳过并计数
        rows = [{"证券代码": "600519", "证券简称": "贵州茅台"} for _ in range(3)]
        parsed = sm.parse_rows(rows, "sh")

        self.assertEqual(len(parsed), 0)
        self.assertEqual(parsed.skipped, 3)

    def test_dirty_rows_are_skipped_and_counted(self):
        rows = [
            _sh_row("600519", "贵州茅台", "2001-08-27"),   # 唯一正常行
            None,                                          # 非 dict
            "not-a-row",                                   # 非 dict
            {"证券简称": "无代码", "上市日期": "2001-08-27"},
            {"证券代码": "600036", "证券简称": "无日期"},
            _sh_row("abcdef", "代码非法", "2002-04-09"),
            _sh_row("601988", "日期非法", "not-a-date"),
        ]
        parsed = sm.parse_rows(rows, "sh")

        self.assertEqual([d["code"] for d in parsed], ["600519"])
        self.assertEqual(parsed.skipped, 6)

    def test_duplicate_code_last_wins(self):
        rows = [_sh_row("600519", "旧简称", "2001-08-27"),
                _sh_row("600519", "贵州茅台", "2001-08-27")]
        parsed = sm.parse_rows(rows, "sh")

        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["name"], "贵州茅台")     # 以后者为准
        self.assertEqual(parsed.duplicates, 1)

    def test_dataframe_like_input_is_accepted(self):
        frame = _FakeFrame([_sz_row("000001", "平安银行", "1991-04-03")])

        self.assertEqual(len(sm.parse_rows(frame, "sz")), 1)
        self.assertEqual(len(sm.parse_rows(None, "sz")), 0)


class ParseRowsNewMarketsTest(unittest.TestCase):
    """科创板 / 北交所：列名变体、脏行计数、来源标注。"""

    def test_star_uses_sh_column_names(self):
        parsed = sm.parse_rows([
            {"证券代码": "688981", "证券简称": "中芯国际", "上市日期": "2020-07-16"},
            {"证券代码": "688111", "证券简称": "金山办公", "上市日期": "2019-11-18"},
        ], "star")
        self.assertEqual([d["code"] for d in parsed], ["688981", "688111"])
        self.assertEqual(parsed[0], {
            "code": "688981",
            "name": "中芯国际",
            "list_date": "2020-07-16",
            "market": "star",
            "source": "akshare.stock_info_sh_name_code",
        })
        self.assertEqual(parsed.skipped, 0)
        self.assertEqual(parsed.duplicates, 0)

    def test_bj_accepts_variant_columns(self):
        parsed = sm.parse_rows([
            {"代码": "835185", "名称": "贝特瑞", "上市时间": "2020-07-10"},
            {"证券代码": "430047", "证券简称": "诺思兰德", "上市日期": "2020-09-25"},
        ], "bj")
        self.assertEqual([d["code"] for d in parsed], ["835185", "430047"])
        self.assertEqual(parsed[0]["list_date"], "2020-07-10")
        self.assertEqual(parsed[0]["market"], "bj")
        self.assertEqual(parsed[0]["source"], "akshare.stock_info_bj_name_code")
        self.assertEqual(parsed[1]["name"], "诺思兰德")

    def test_dirty_rows_are_counted_not_fatal(self):
        parsed = sm.parse_rows([
            {"证券代码": "688999", "证券简称": "重复一", "上市日期": "2020-01-02"},
            {"证券代码": "688999", "证券简称": "重复二", "上市日期": "2020-01-02"},
            {"证券代码": "ABC", "证券简称": "坏代码", "上市日期": "2020-01-02"},
            {"证券代码": "688888", "证券简称": "无日期", "上市日期": ""},
            {"证券代码": "688777", "证券简称": "", "上市日期": "2021-03-04"},
            {"证券代码": "", "证券简称": "无代码", "上市日期": "2021-03-04"},
        ], "star")
        # 空简称仍算有效（ETF 也允许空 name），只有坏代码 / 无日期 / 空代码被跳过。
        self.assertEqual([d["code"] for d in parsed], ["688999", "688777"])
        self.assertEqual(parsed.duplicates, 1)
        self.assertEqual(parsed.skipped, 3)


class EtfRecordsTest(unittest.TestCase):
    def test_record_shape_and_invalid_rows(self):
        parsed = sm.etf_records({
            "510300": "2012-05-28",
            "BAD": "2020-01-01",
            "159915": "",
        })
        self.assertEqual(parsed, [{
            "code": "510300",
            "name": "",
            "list_date": "2012-05-28",
            "market": "etf",
            "source": "akshare.fund_etf_hist_em",
        }])
        self.assertEqual(parsed.skipped, 2)


class MergeMetaTest(unittest.TestCase):
    """合并：只更新有变化的字段，保留旧键，不改入参。"""

    OLD = {
        "code": "600519",
        "name": "贵州茅台",
        "list_date": "2001-08-27",
        "market": "sh",
        "source": "akshare.stock_info_sh_name_code",
        "updated_at": "2026-01-01 00:00:00",
        "note": "上游来的人工备注",
    }

    def _incoming(self, **over):
        doc = {"code": "600519", "name": "贵州茅台", "list_date": "2001-08-27",
               "market": "sh", "source": "akshare.stock_info_sh_name_code"}
        doc.update(over)
        return [doc]

    def test_new_code_is_added(self):
        merged = sm.merge_meta({}, self._incoming())

        self.assertEqual(set(merged), {"600519"})
        self.assertEqual(merged["600519"]["name"], "贵州茅台")
        self.assertNotIn("updated_at", merged["600519"])   # 时间戳由写库层加

    def test_changed_field_is_updated_and_others_untouched(self):
        existing = {"600519": dict(self.OLD)}
        merged = sm.merge_meta(existing, self._incoming(name="贵州茅台酒"))

        self.assertEqual(merged["600519"]["name"], "贵州茅台酒")
        self.assertEqual(merged["600519"]["list_date"], "2001-08-27")
        self.assertEqual(merged["600519"]["updated_at"], "2026-01-01 00:00:00")

    def test_keys_missing_from_incoming_are_preserved(self):
        merged = sm.merge_meta({"600519": dict(self.OLD)},
                               self._incoming(list_date="1999-01-01"))

        self.assertEqual(merged["600519"]["note"], "上游来的人工备注")
        self.assertIn("updated_at", merged["600519"])

    def test_unchanged_record_is_not_dirty(self):
        # 内容完全一样时：合并结果与原记录相等，差异为空 → 写库层不会发 op
        existing = {"600519": dict(self.OLD)}
        merged = sm.merge_meta(existing, self._incoming())

        self.assertEqual(merged["600519"], existing["600519"])
        self.assertEqual(sm.changed_fields(existing["600519"], merged["600519"]), {})
        self.assertEqual(merged["600519"]["updated_at"], "2026-01-01 00:00:00")

    def test_inputs_are_not_mutated(self):
        existing = {"600519": dict(self.OLD)}
        incoming = self._incoming(name="贵州茅台酒")
        snapshot_existing = {k: dict(v) for k, v in existing.items()}
        snapshot_incoming = [dict(incoming[0])]

        merged = sm.merge_meta(existing, incoming)

        self.assertIsNot(merged, existing)
        self.assertEqual(existing, snapshot_existing)
        self.assertEqual(incoming, snapshot_incoming)

    def test_changed_fields_ignores_id_and_timestamp(self):
        diff = sm.changed_fields({"updated_at": "旧"}, {"updated_at": "新",
                                                       "_id": "x", "name": "新"})

        self.assertEqual(diff, {"name": "新"})


    def test_list_date_moves_earlier(self):
        existing = {"600000": {"_id": "600000", "code": "600000", "name": "浦发银行",
                               "list_date": "2020-01-02", "source": "akshare",
                               "updated_at": "2024-01-01T00:00:00"}}
        merged = sm.merge_meta(existing, [{
            "code": "600000", "name": "浦发银行", "list_date": "2019-05-06",
            "source": "akshare",
        }])
        doc = merged["600000"]
        self.assertEqual(doc["list_date"], "2019-05-06")
        self.assertEqual(sm.changed_fields(existing["600000"], doc),
                         {"list_date": "2019-05-06"})

    def test_list_date_never_moves_later(self):
        existing = {"600000": {"_id": "600000", "code": "600000", "name": "浦发银行",
                               "list_date": "2020-01-02", "source": "akshare",
                               "updated_at": "2024-01-01T00:00:00"}}
        merged = sm.merge_meta(existing, [{
            "code": "600000", "name": "浦发银行", "list_date": "2021-04-01",
            "source": "akshare",
        }])
        # ETF 的历史首日可能比股票现有日期晚：不能把已有值改晚，也不能产生写入。
        self.assertEqual(merged["600000"]["list_date"], "2020-01-02")
        self.assertEqual(sm.changed_fields(existing["600000"], merged["600000"]), {})

    def test_same_list_date_produces_no_change(self):
        existing = {"510300": {"_id": "510300", "code": "510300", "name": "沪深300ETF",
                               "list_date": "2012-05-28", "source": "akshare",
                               "updated_at": "2024-01-01T00:00:00"}}
        merged = sm.merge_meta(existing, [{
            "code": "510300", "name": "沪深300ETF", "list_date": "2012-05-28",
            "source": "akshare",
        }])
        self.assertEqual(merged["510300"]["list_date"], "2012-05-28")
        self.assertEqual(sm.changed_fields(existing["510300"], merged["510300"]), {})


class ListedBeforeTest(unittest.TestCase):
    """按日期筛 universe：`list_date <= date`，缺失的不进集合。"""

    META = {
        "600519": {"code": "600519", "list_date": "2001-08-27"},
        "601988": {"code": "601988", "list_date": "2006-07-05"},
        "301999": {"code": "301999", "list_date": "2023-11-15"},     # 等于窗口起点
        "688999": {"code": "688999", "list_date": "2023-11-01"},     # 早于窗口起点
        "000000": {"code": "000000"},                                 # 缺日期
        "600000": {"code": "600000", "list_date": "不是日期"},         # 非法日期
    }

    def test_earlier_equal_later(self):
        # 2023-11-14：688999 已上市，301999 还没上市 —— 新股偏差就靠这里滤掉
        self.assertEqual(sm.listed_before(self.META, "2023-11-14"),
                         {"600519", "601988", "688999"})
        # 边界：等于当天算「已上市」（上市日即可交易）
        self.assertEqual(sm.listed_before(self.META, "2023-11-15"),
                         {"600519", "601988", "688999", "301999"})
        self.assertEqual(sm.listed_before(self.META, "2001-08-26"), set())
        self.assertEqual(sm.listed_before(self.META, "2001-08-27"), {"600519"})

    def test_missing_or_invalid_list_date_is_excluded(self):
        # 宁可漏一只老股，也不要把上市日期未知的票放进历史候选
        chosen = sm.listed_before(self.META, "2030-01-01")

        self.assertEqual(chosen, {"600519", "601988", "301999", "688999"})
        self.assertNotIn("000000", chosen)
        self.assertNotIn("600000", chosen)

    def test_bad_cutoff_returns_empty(self):
        for cutoff in ("", None, "not-a-date", "2023-02-30"):
            self.assertEqual(sm.listed_before(self.META, cutoff), set(), repr(cutoff))
        self.assertEqual(sm.listed_before({}, "2023-11-01"), set())


class StockMetaSummarizeTest(unittest.TestCase):
    def test_counts_and_line_format(self):
        parsed = sm.parse_rows([_sh_row("600519", "贵州茅台", "2001-08-27"),
                                _sh_row("600036", "招商银行", "2002-04-09")], "sh")
        # 沪深两批拼在一起：`skipped` 必须跟着走，否则统计行会报「跳过 0 条」
        # 而实际漏了一条缺日期的行
        parsed.extend(sm.parse_rows([_sz_row("000001", "平安银行", "1991-04-03"),
                                     {"A股代码": "000002"}], "sz"))
        summary = sm.summarize(parsed, 2)

        self.assertEqual(summary["total"], 3)
        self.assertEqual((summary["sh"], summary["sz"]), (2, 1))
        self.assertEqual(summary["written"], 2)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(
            sm.stats_line(summary),
            "沪市 2 只 / 深市 1 只 / 写入 2 只 / 跳过 1 条（缺代码或日期） / "
            "科创板 0 只 / 北交所 0 只 / ETF 0 只")

    def test_empty_is_all_zero(self):
        self.assertEqual(sm.stats_line(sm.summarize([], 0)),
                         "沪市 0 只 / 深市 0 只 / 写入 0 只 / 跳过 0 条（缺代码或日期） / "
                         "科创板 0 只 / 北交所 0 只 / ETF 0 只")


class WriteMetaTest(unittest.TestCase):
    """写入层：upsert 的 `_id`、批量上限、无变化不写。"""

    def _record(self, code, **over):
        doc = {"code": code, "name": "某股", "list_date": "2020-01-02",
               "market": "sh", "source": "akshare.stock_info_sh_name_code"}
        doc.update(over)
        return doc

    def test_batches_are_capped_at_500_and_id_is_code(self):
        coll = FakeColl()
        records = [self._record(f"{600000 + i:06d}") for i in range(501)]

        written = sm.write_meta(records, existing={}, coll=coll,
                                now=datetime(2026, 1, 1, 9, 30, 0))

        self.assertEqual(written, 501)
        self.assertEqual([len(b) for b in coll.batches], [500, 1])
        ops = [op for batch in coll.batches for op in batch]
        self.assertEqual(len(ops), 501)
        for op, rec in zip(ops, records):
            self.assertEqual(op._filter, {"_id": rec["code"]})
            self.assertTrue(op._upsert)
            self.assertEqual(op._doc["$set"]["updated_at"], "2026-01-01 09:30:00")

    def test_only_changed_fields_are_set(self):
        existing = {"600519": {"code": "600519", "name": "旧名",
                               "list_date": "2001-08-27", "market": "sh",
                               "source": "akshare.stock_info_sh_name_code",
                               "updated_at": "2026-01-01 00:00:00"}}
        coll = FakeColl()
        record = self._record("600519", name="新名", list_date="2001-08-27")

        written = sm.write_meta([record], existing=existing, coll=coll,
                                now="2026-02-02 10:00:00")

        self.assertEqual(written, 1)
        self.assertEqual(len(coll.batches), 1)
        payload = coll.batches[0][0]._doc["$set"]
        self.assertEqual(set(payload), {"name", "updated_at"})
        self.assertEqual(payload["name"], "新名")

    def test_unchanged_records_produce_no_write(self):
        existing = {"600519": self._record("600519")}
        coll = FakeColl()

        written = sm.write_meta([self._record("600519")], existing=existing, coll=coll)

        self.assertEqual(written, 0)
        self.assertEqual(coll.batches, [])

    def test_mongo_unavailable_raises(self):
        with mock.patch.object(sm, "_collection", return_value=None):
            with self.assertRaises(RuntimeError):
                sm.write_meta([self._record("600519")])
            with self.assertRaises(RuntimeError):
                sm.load_existing()

    def test_load_existing_keys_by_code_and_drops_bad_ids(self):
        coll = FakeColl(docs=[{"_id": "600519", "name": "贵州茅台"},
                              {"_id": "bad-id", "name": "脏数据"}])

        existing = sm.load_existing(coll=coll)

        self.assertEqual(set(existing), {"600519"})
        self.assertEqual(existing["600519"]["name"], "贵州茅台")


class FetchRowsTest(unittest.TestCase):
    """抓取层：可注入、单市场失败不拖垮另一个（不 import akshare）。"""

    def test_injected_fetchers_are_used(self):
        out = sm.fetch_rows(
            sh_fetch=lambda: [_sh_row("600519", "贵州茅台", "2001-08-27")],
            sz_fetch=lambda: _FakeFrame([_sz_row("000001", "平安银行", "1991-04-03")]),
        )

        self.assertEqual(out["errors"], {})
        self.assertEqual(out["sh"][0]["证券代码"], "600519")
        self.assertEqual(out["sz"][0]["A股代码"], "000001")

    def test_one_market_failure_is_recorded_not_raised(self):
        def boom():
            raise RuntimeError("szse 超时")

        out = sm.fetch_rows(sh_fetch=lambda: [_sh_row("600519", "贵州茅台", "2001-08-27")],
                            sz_fetch=boom)

        self.assertEqual(len(out["sh"]), 1)
        self.assertEqual(out["sz"], [])
        self.assertIn("szse 超时", out["errors"]["sz"])
        self.assertNotIn("sh", out["errors"])


class FetchEtfListingDatesTest(unittest.TestCase):
    """ETF 上市日：只取最早日期；空表 / 异常只计数不抛；并发结果不串。"""

    class _Frame:
        """最小 DataFrame 替身，只提供 _as_rows 需要的 to_dict。"""

        def __init__(self, records):
            self._records = list(records)

        def to_dict(self, orient="records"):
            return [dict(r) for r in self._records]

    def test_earliest_date_is_kept(self):
        frame = self._Frame([
            {"日期": "2020-01-03", "收盘": 3.95},
            {"日期": "2012-05-28", "收盘": 2.31},
            {"日期": "2019-07-01", "收盘": 2.88},
            {"日期": "2012-05-28", "收盘": 2.31},
        ])
        result = sm.fetch_etf_listing_dates(["510300"],
                                            hist_fetch=lambda code: frame)
        self.assertEqual(result, {"510300": "2012-05-28"})
        self.assertEqual(result.requested, 1)
        self.assertEqual(result.skipped, 0)

    def test_english_date_column_is_accepted(self):
        frame = self._Frame([{"date": "2014-08-11", "close": 2.5},
                             {"date": "2018-01-02", "close": 2.7}])
        result = sm.fetch_etf_listing_dates(["159915"],
                                            hist_fetch=lambda code: frame)
        self.assertEqual(result, {"159915": "2014-08-11"})

    def test_empty_table_is_skipped_silently(self):
        result = sm.fetch_etf_listing_dates(["159915"],
                                            hist_fetch=lambda code: self._Frame([]))
        self.assertEqual(result, {})
        self.assertEqual(result.empty, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.skipped, 1)

    def test_single_failure_does_not_raise(self):
        def boom(code):
            raise RuntimeError("网络抖动")

        result = sm.fetch_etf_listing_dates(["159915"], hist_fetch=boom)
        self.assertEqual(result, {})
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.empty, 0)
        self.assertEqual(result.skipped, 1)

    def test_workers_keep_each_code_own_date(self):
        mapping = {
            "510300": "2012-05-28",
            "510500": "2013-03-22",
            "159915": "2014-08-11",
            "512880": "2016-08-08",
        }

        def hist(code):
            # 每个 code 返回两条，确认并发下不会把别的 code 日期串进来。
            return self._Frame([
                {"日期": "2020-01-02"},
                {"日期": mapping[code]},
            ])

        # 传字符串也支持（内部走 _parse_code_list），workers>1 时映射仍按 code 正确。
        result = sm.fetch_etf_listing_dates("510300,510500,159915,512880",
                                            hist_fetch=hist, workers=4)
        self.assertEqual(dict(result), mapping)
        self.assertEqual(result.requested, 4)
        self.assertEqual(result.skipped, 0)


    def test_default_fetcher_calls_akshare_with_expected_args(self):
        fake_akshare = mock.MagicMock()
        fake_akshare.fund_etf_hist_em.return_value = self._Frame(
            [{"日期": "2013-03-22"}])
        with mock.patch.dict(sys.modules, {"akshare": fake_akshare}):
            result = sm.fetch_etf_listing_dates(["510500"], now="2024-06-30")
        self.assertEqual(result, {"510500": "2013-03-22"})
        fake_akshare.fund_etf_hist_em.assert_called_once_with(
            symbol="510500", period="daily", start_date="19900101",
            end_date="20240630", adjust="")


class SyncStockMetaCliTest(unittest.TestCase):
    def test_include_etf_without_codes_warns_and_skips(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=_empty_fetch()), \
                mock.patch.object(sm, "fetch_etf_listing_dates") as fetch_etf, \
                mock.patch.object(sm, "_collection", side_effect=self._boom_collection), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stdout(out), redirect_stderr(err):
            rc = sm.main(["--dry-run", "--include-etf"])
        self.assertEqual(rc, 0)
        self.assertIn("[warn] --include-etf 需要 --etf-codes/--etf-from-file",
                      err.getvalue())
        self.assertIn("ETF 0 只", out.getvalue())
        fetch_etf.assert_not_called()

    def test_etf_code_sources_are_mutually_exclusive(self):
        rc, _, err = self._run(["--include-etf", "--etf-codes", "510300",
                                "--etf-from-file", "codes.txt"])
        self.assertEqual(rc, 2)
        self.assertIn("not allowed with argument", err)

    def test_stats_include_star_bj_etf_counts(self):
        fetched = {
            "sh": [], "sz": [], "errors": {},
            "star": [{"证券代码": "688981", "证券简称": "中芯国际",
                      "上市日期": "2020-07-16"}],
            "bj": [{"代码": "835185", "名称": "贝特瑞", "上市时间": "2020-07-10"}],
        }
        rc, out, _ = self._run(
            ["--dry-run", "--include-star", "--include-bj", "--include-etf",
             "--etf-codes", "510300,159915"],
            fetched=fetched, etf_dates={"510300": "2012-05-28"})
        self.assertEqual(rc, 0)
        self.assertIn("科创板 1 只 / 北交所 1 只 / ETF 1 只", out)

    """命令行：dry-run 不碰库、参数错误 2、统计行格式、写库路径。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    # ── 工具 ────────────────────────────────────────────────────────────

    def _boom_collection(self):
        raise AssertionError("这条路径不该访问数据库")

    def _run(self, argv, fetched=None, etf_dates=None):
        """跑 main()：抓取打桩；库默认「一碰就炸」，要写库的用例显式传 coll。"""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=fetched or _empty_fetch()), \
                mock.patch.object(sm, "fetch_etf_listing_dates",
                                  return_value=etf_dates or {}), \
                mock.patch.object(sm, "_collection", side_effect=self._boom_collection), \
                mock.patch.object(sm.logging, "basicConfig"):
            with redirect_stdout(out), redirect_stderr(err):
                rc = sm.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def _run_with_coll(self, argv, fetched, coll, etf_dates=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=fetched), \
                mock.patch.object(sm, "fetch_etf_listing_dates",
                                  return_value=etf_dates or {}), \
                mock.patch.object(sm, "_collection", return_value=coll), \
                mock.patch.object(sm.logging, "basicConfig"):
            with redirect_stdout(out), redirect_stderr(err):
                rc = sm.main(argv)
        return rc, out.getvalue(), err.getvalue()

    @staticmethod
    def _two_markets(dirty=False):
        sh = [_sh_row("600519", "贵州茅台", "2001-08-27"),
              _sh_row("600036", "招商银行", "2002-04-09")]
        if dirty:
            sh.append({"证券代码": "600999", "证券简称": "缺日期"})
        return {"sh": sh,
                "sz": [_sz_row("000001", "平安银行", "1991-04-03")],
                "errors": {}}

    # ── dry-run：只抓取解析，绝不碰库 ───────────────────────────────────

    def test_dry_run_does_not_touch_db(self):
        # `_collection` 被换成「一碰就炸」：能跑通就证明没读写数据库
        rc, out, _err = self._run(["--dry-run"], self._two_markets())

        self.assertEqual(rc, 0)
        self.assertIn("600519", out)                       # 前 5 条样例
        self.assertIn("2001-08-27", out)
        self.assertIn("沪市 2 只 / 深市 1 只 / 写入 0 只 / 跳过 0 条（缺代码或日期）", out)

    def test_stats_line_counts_skipped_rows(self):
        rc, out, _err = self._run(["--dry-run"], self._two_markets(dirty=True))

        self.assertEqual(rc, 0)
        self.assertIn("沪市 2 只 / 深市 1 只 / 写入 0 只 / 跳过 1 条（缺代码或日期）",
                      out)

    def test_dry_run_with_market_filter_only_parses_that_market(self):
        rc, out, _err = self._run(["--dry-run", "--market", "sz"], self._two_markets())

        self.assertEqual(rc, 0)
        self.assertIn("沪市 0 只 / 深市 1 只 / 写入 0 只 / 跳过 0 条（缺代码或日期）", out)
        self.assertNotIn("600519", out)

    def test_limit_truncates_before_stats(self):
        rc, out, _err = self._run(["--dry-run", "--limit", "1"], self._two_markets())

        self.assertEqual(rc, 0)
        self.assertIn("沪市 1 只 / 深市 0 只 / 写入 0 只 / 跳过 0 条（缺代码或日期）", out)

    # ── 参数 / 抓取失败 → 退出码 2 ──────────────────────────────────────

    def test_invalid_market_returns_2(self):
        rc, _out, err = self._run(["--market", "bj"], self._two_markets())

        self.assertEqual(rc, 2)
        self.assertIn("--market", err)

    def test_negative_limit_returns_2(self):
        rc, _out, err = self._run(["--dry-run", "--limit", "-1"])

        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)

    def test_all_markets_failed_returns_2(self):
        fetched = {"sh": [], "sz": [], "errors": {"sh": "RuntimeError: 沪市挂了",
                                                  "sz": "RuntimeError: 深市挂了"}}

        rc, _out, err = self._run(["--dry-run"], fetched)

        self.assertEqual(rc, 2)
        self.assertIn("抓取失败", err)

    def test_one_market_failure_still_succeeds(self):
        fetched = {"sh": [_sh_row("600519", "贵州茅台", "2001-08-27")],
                   "sz": [], "errors": {"sz": "RuntimeError: 深市挂了"}}

        rc, out, _err = self._run(["--dry-run"], fetched)

        self.assertEqual(rc, 0)
        self.assertIn("沪市 1 只 / 深市 0 只", out)

    # ── 写库路径 ────────────────────────────────────────────────────────

    def test_write_path_upserts_by_code(self):
        coll = FakeColl()
        rc, out, _err = self._run_with_coll([], self._two_markets(), coll)

        self.assertEqual(rc, 0)
        self.assertIn("沪市 2 只 / 深市 1 只 / 写入 3 只 / 跳过 0 条（缺代码或日期）", out)
        ops = [op for batch in coll.batches for op in batch]
        self.assertEqual([op._filter["_id"] for op in ops],
                         ["600519", "600036", "000001"])
        self.assertTrue(all(op._upsert for op in ops))
        self.assertTrue(all("updated_at" in op._doc["$set"] for op in ops))

    def test_second_identical_run_writes_nothing(self):
        # 第一次写进去的三条，原样再喂一遍：不应该再产生任何 op
        first = FakeColl()
        self._run_with_coll([], self._two_markets(), first)
        stored = [{**op._doc["$set"], "_id": op._filter["_id"]}
                  for batch in first.batches for op in batch]

        second = FakeColl(docs=stored)
        rc, out, _err = self._run_with_coll([], self._two_markets(), second)

        self.assertEqual(rc, 0)
        self.assertEqual(second.batches, [])
        self.assertIn("写入 0 只", out)
        self.assertIn("元数据无变化", out)

    def test_write_failure_returns_1(self):
        class BrokenColl(FakeColl):
            def bulk_write(self, ops, ordered=False):
                raise RuntimeError("write concern 超时")

        coll = BrokenColl()
        rc, _out, err = self._run_with_coll([], self._two_markets(), coll)

        self.assertEqual(rc, 1)
        self.assertIn("写入 stock_meta 失败", err)
        self.assertIn("write concern 超时", err)

    # ── --json ──────────────────────────────────────────────────────────

    def test_json_is_written_utf8_without_bom(self):
        path = os.path.join(self.dir, "meta.json")

        rc, _out, _err = self._run(["--dry-run", "--json", path], self._two_markets())

        self.assertEqual(rc, 0)
        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["market"], "all")
        self.assertEqual([s["code"] for s in payload["stocks"]],
                         ["600519", "600036", "000001"])

    def test_json_write_failure_returns_1(self):
        bad = os.path.join(self.dir, "no_such_dir", "meta.json")

        rc, _out, err = self._run(["--dry-run", "--json", bad], self._two_markets())

        self.assertEqual(rc, 1)
        self.assertIn("--json", err)


class EtfRecordsFilterTest(unittest.TestCase):
    """ETF 清单混入个股：只产 ETF 记录（2026-11 那 84 只个股的回归用例）。"""

    def test_stock_codes_in_etf_list_are_dropped(self):
        parsed = sm.etf_records({
            "510300": "2012-05-28",
            "600519": "2001-08-27",      # 贵州茅台：个股，不是 ETF
            "000001": "1991-04-03",      # 平安银行：个股
            "159915": "2014-08-11",
        })

        self.assertEqual([d["code"] for d in parsed], ["510300", "159915"])
        self.assertTrue(all(d["market"] == "etf" for d in parsed))
        self.assertEqual(parsed.non_etf, 2)
        self.assertEqual(parsed.skipped, 0)

    def test_all_non_etf_is_empty_and_not_an_error(self):
        parsed = sm.etf_records({"600519": "2001-08-27", "000001": "1991-04-03"})

        self.assertEqual(len(parsed), 0)
        self.assertEqual(parsed.non_etf, 2)
        self.assertEqual(parsed.skipped, 0)          # 非 ETF 不算「跳过行」


class MergeMetaMarketGuardTest(unittest.TestCase):
    """`market` 只信代码前缀：个股不会被 ETF 记录改名，脏值不会被覆盖。"""

    def _stock(self, code="600519", market="sh", **over):
        doc = {"_id": code, "code": code, "name": "贵州茅台",
               "list_date": "2001-08-27", "market": market,
               "source": "akshare.stock_info_sh_name_code",
               "updated_at": "2026-01-01 00:00:00"}
        doc.update(over)
        return doc

    def _etf_record(self, code, listed="2012-05-28"):
        return {"code": code, "name": "", "list_date": listed,
                "market": "etf", "source": "akshare.fund_etf_hist_em"}

    def test_stock_cannot_be_rebranded_as_etf(self):
        existing = {"600519": self._stock()}
        merged = sm.merge_meta(existing, [self._etf_record("600519")])

        self.assertEqual(merged.rejected, 1)
        self.assertEqual(merged["600519"]["market"], "sh")
        self.assertEqual(sm.changed_fields(existing["600519"], merged["600519"]), {})

    def test_rejected_stock_is_not_inserted_when_absent(self):
        merged = sm.merge_meta({}, [self._etf_record("000001")])

        self.assertEqual(merged.rejected, 1)
        self.assertNotIn("000001", merged)          # 整条不写：连新文档都不该出现

    def test_dirty_etf_market_is_not_rewritten_by_etf_record(self):
        # 事故留下的脏值：600519 的 market 已经是 "etf"，再来 ETF 记录也不能写
        existing = {"600519": self._stock(market="etf")}
        merged = sm.merge_meta(existing, [self._etf_record("600519")])

        self.assertEqual(merged.rejected, 1)
        self.assertEqual(merged["600519"]["market"], "etf")
        self.assertEqual(sm.changed_fields(existing["600519"], merged["600519"]), {})

    def test_real_etf_code_keeps_etf_market(self):
        existing = {"510300": {"_id": "510300", "code": "510300", "market": "etf",
                               "list_date": "2012-05-28"}}
        merged = sm.merge_meta(existing, [self._etf_record("510300")])

        self.assertEqual(merged.rejected, 0)
        self.assertEqual(merged["510300"]["market"], "etf")

    def test_missing_market_is_filled_from_prefix(self):
        existing = {"600519": {"_id": "600519", "code": "600519", "name": "贵州茅台"}}
        merged = sm.merge_meta(existing, [{"code": "600519", "name": "贵州茅台",
                                           "market": "sh"}])

        self.assertEqual(merged["600519"]["market"], "sh")
        self.assertEqual(sm.changed_fields(existing["600519"], merged["600519"]),
                         {"market": "sh"})

    def test_inconsistent_market_protects_existing_value_only(self):
        # 000001 是深市；库里的 "sh" 是错的。一条同样标错的记录不许覆盖已有值，
        # 但名称 / 日期仍可正常更新 —— 不能让一个标签错误冻住整条元数据。
        existing = {"000001": {"_id": "000001", "code": "000001", "name": "平安银行",
                               "list_date": "1991-04-03", "market": "sh"}}
        merged = sm.merge_meta(existing, [{
            "code": "000001", "name": "平安银行（新）",
            "list_date": "1991-04-03", "market": "sh",
        }])

        self.assertEqual(merged["000001"]["market"], "sh")            # 不覆盖
        self.assertEqual(merged["000001"]["name"], "平安银行（新）")   # 其它字段照常
        self.assertEqual(sm.changed_fields(existing["000001"], merged["000001"]),
                         {"name": "平安银行（新）"})

    def test_consistent_market_overwrites_wrong_existing(self):
        # 记录自称 sz 且与 market_of 一致：允许把库里的错误值纠正回来
        existing = {"000001": {"_id": "000001", "code": "000001",
                               "market": "sh", "list_date": "1991-04-03"}}
        merged = sm.merge_meta(existing, [{"code": "000001", "market": "sz"}])

        self.assertEqual(merged["000001"]["market"], "sz")
        self.assertEqual(sm.changed_fields(existing["000001"], merged["000001"]),
                         {"market": "sz"})


class RepairMarketTest(unittest.TestCase):
    """`--repair-market` 的纯函数层：找差异、dry-run 不写、apply 只写 market。"""

    DOCS = {
        "600519": {"_id": "600519", "code": "600519", "name": "贵州茅台",
                   "market": "etf", "list_date": "2001-08-27"},   # 事故脏值 → sh
        "000001": {"_id": "000001", "code": "000001", "market": "sh"},  # → sz
        "510300": {"_id": "510300", "code": "510300", "market": "etf"},  # 本来就对
        "900901": {"_id": "900901", "code": "900901", "market": "sh"},   # B 股 → unknown
        "600000": {"_id": "600000", "code": "600000"},                   # 缺 market → sh
    }

    def test_find_mismatches_targets_prefix_and_skips_unknown(self):
        repairs = sm.find_market_mismatches(self.DOCS)

        self.assertEqual([r["code"] for r in repairs], ["600519", "000001", "600000"])
        self.assertEqual([r["market"] for r in repairs], ["sh", "sz", "sh"])
        self.assertEqual(repairs[0]["market_before"], "etf")
        self.assertEqual(repairs.skipped, 1)         # 900901 前缀判不出，跳过

    def test_dry_run_writes_nothing(self):
        coll = FakeColl()

        stats = sm.repair_market(self.DOCS, apply=False, coll=coll)

        self.assertEqual(stats, {"pending": 3, "fixed": 0, "skipped": 1})
        self.assertEqual(coll.batches, [])

    def test_apply_sets_market_and_updated_at_only(self):
        coll = FakeColl()

        stats = sm.repair_market(self.DOCS, apply=True, coll=coll,
                                 now="2026-11-05 12:00:00")

        self.assertEqual(stats["fixed"], 3)
        ops = [op for batch in coll.batches for op in batch]
        self.assertEqual([op._filter["_id"] for op in ops],
                         ["600519", "000001", "600000"])
        for op in ops:
            self.assertEqual(set(op._doc["$set"]), {"market", "updated_at"})
            self.assertEqual(op._doc["$set"]["updated_at"], "2026-11-05 12:00:00")
        by_id = {op._filter["_id"]: op._doc["$set"]["market"] for op in ops}
        self.assertEqual(by_id, {"600519": "sh", "000001": "sz", "600000": "sh"})
        self.assertNotIn("900901", by_id)

    def test_unknown_only_is_noop(self):
        coll = FakeColl()
        stats = sm.repair_market({"900901": {"_id": "900901", "market": "sh"}},
                                 apply=True, coll=coll)

        self.assertEqual(stats, {"pending": 0, "fixed": 0, "skipped": 1})
        self.assertEqual(coll.batches, [])

    def test_repair_line_format(self):
        self.assertEqual(sm.repair_line({"pending": 84, "fixed": 0, "skipped": 2}),
                         "修复 market：待修 84 条 / 已修 0 条 / 跳过 2 条")


class RejectedStatTest(unittest.TestCase):
    """`rejected` 只追加在统计行尾部，旧契约逐字节不变。"""

    def test_old_contract_has_no_rejected_tail(self):
        line = sm.stats_line(sm.summarize([], 0))

        self.assertNotIn("拒绝", line)
        self.assertEqual(line, "沪市 0 只 / 深市 0 只 / 写入 0 只 / "
                               "跳过 0 条（缺代码或日期） / 科创板 0 只 / "
                               "北交所 0 只 / ETF 0 只")

    def test_explicit_zero_is_printed(self):
        summary = sm.summarize([], 0, rejected=0)

        self.assertEqual(summary["rejected"], 0)
        self.assertTrue(sm.stats_line(summary).endswith(" / 拒绝 0 条"))
        self.assertTrue(sm.stats_line(summary).startswith("沪市 0 只 / 深市 0 只"))

    def test_rejected_counts_from_merge(self):
        merged = sm.merge_meta({}, [{"code": "600519", "market": "etf",
                                     "list_date": "2001-08-27"}])
        summary = sm.summarize([], 0, rejected=merged.rejected)

        self.assertEqual(summary["rejected"], 1)
        self.assertIn("拒绝 1 条", sm.stats_line(summary))


class RepairMarketCliTest(unittest.TestCase):
    """`--repair-market` 的 CLI 语义：默认 dry-run、`--apply` 才写、`--dry-run` 优先。"""

    DOCS = RepairMarketTest.DOCS

    def _run(self, argv, coll):
        out = io.StringIO()
        with mock.patch.object(sm, "fetch_rows",
                               side_effect=AssertionError("修复不该抓行情")), \
                mock.patch.object(sm, "fetch_etf_listing_dates",
                                  side_effect=AssertionError("修复不该抓 ETF")), \
                mock.patch.object(sm, "_collection", return_value=coll), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stdout(out):
            rc = sm.main(argv)
        return rc, out.getvalue()

    def test_default_is_dry_run(self):
        coll = FakeColl(docs=list(self.DOCS.values()))

        rc, out = self._run(["--repair-market"], coll)

        self.assertEqual(rc, 0)
        self.assertIn("修复 market：待修 3 条 / 已修 0 条 / 跳过 1 条", out)
        self.assertIn("600519 etf → sh", out)       # 样例给出「旧值 → 新值」
        self.assertIn("dry-run", out)
        self.assertEqual(coll.batches, [])          # 一个写操作都没发

    def test_apply_writes(self):
        coll = FakeColl(docs=list(self.DOCS.values()))

        rc, out = self._run(["--repair-market", "--apply"], coll)

        self.assertEqual(rc, 0)
        self.assertIn("已修 3 条", out)
        ops = [op for batch in coll.batches for op in batch]
        self.assertEqual([op._filter["_id"] for op in ops],
                         ["600519", "000001", "600000"])
        self.assertEqual({op._filter["_id"]: op._doc["$set"]["market"] for op in ops},
                         {"600519": "sh", "000001": "sz", "600000": "sh"})

    def test_dry_run_wins_over_apply(self):
        coll = FakeColl(docs=list(self.DOCS.values()))

        rc, out = self._run(["--repair-market", "--apply", "--dry-run"], coll)

        self.assertEqual(rc, 0)
        self.assertIn("已修 0 条", out)
        self.assertEqual(coll.batches, [])

    def test_apply_without_repair_market_is_arg_error(self):
        err = io.StringIO()
        with mock.patch.object(sm, "_collection",
                               side_effect=AssertionError("参数错误不该读库")), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stderr(err):
            rc = sm.main(["--apply"])

        self.assertEqual(rc, 2)
        self.assertIn("--repair-market", err.getvalue())

    def test_help_prints_without_touching_db(self):
        out = io.StringIO()
        with mock.patch.object(sm, "_collection",
                               side_effect=AssertionError("--help 不该读库")), \
                redirect_stdout(out):
            rc = sm.main(["--help"])

        self.assertEqual(rc, 0)
        self.assertIn("--repair-market", out.getvalue())
        self.assertIn("--apply", out.getvalue())


class EtfCliGuardTest(unittest.TestCase):
    """`--etf-from-file` 混入个股：抓取前过滤、统计里报数、全非 ETF 不写库。"""

    def test_mixed_list_only_fetches_real_etf_codes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "codes3y.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("510300\n600519  # 贵州茅台\n000001\n159915\n")

        out = io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=_empty_fetch()), \
                mock.patch.object(sm, "fetch_etf_listing_dates",
                                  return_value={"510300": "2012-05-28",
                                                "159915": "2014-08-11"}) as fetch_etf, \
                mock.patch.object(sm, "_collection",
                                  side_effect=AssertionError("dry-run 不该碰库")), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stdout(out):
            rc = sm.main(["--dry-run", "--include-etf", "--etf-from-file", path])

        self.assertEqual(rc, 0)
        self.assertIn("ETF 清单跳过非 ETF 2 只", out.getvalue())
        self.assertIn("ETF 2 只", out.getvalue())
        fetch_etf.assert_called_once_with(["510300", "159915"])

    def test_all_non_etf_fetches_nothing_and_writes_nothing(self):
        coll = FakeColl()
        out = io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=_empty_fetch()), \
                mock.patch.object(sm, "fetch_etf_listing_dates",
                                  side_effect=AssertionError("全非 ETF 不该抓 ETF")) as fetch_etf, \
                mock.patch.object(sm, "_collection", return_value=coll), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stdout(out):
            rc = sm.main(["--include-etf", "--etf-codes", "600519,000001"])

        self.assertEqual(rc, 0)                      # 不是错误
        self.assertIn("ETF 清单跳过非 ETF 2 只", out.getvalue())
        self.assertIn("都不是 ETF", out.getvalue())
        self.assertIn("ETF 0 只", out.getvalue())
        self.assertEqual(fetch_etf.call_count, 0)    # 过滤后没有 ETF 可抓
        self.assertEqual(coll.batches, [])           # 没有 ETF 记录可写

    def test_cli_stats_line_ends_with_rejected_zero(self):
        out = io.StringIO()
        with mock.patch.object(sm, "fetch_rows", return_value=_empty_fetch()), \
                mock.patch.object(sm, "_collection",
                                  side_effect=AssertionError("dry-run 不该碰库")), \
                mock.patch.object(sm.logging, "basicConfig"), \
                redirect_stdout(out):
            rc = sm.main(["--dry-run", "--market", "sh"])

        self.assertEqual(rc, 0)
        self.assertIn("ETF 0 只 / 拒绝 0 条", out.getvalue())


if __name__ == "__main__":
    unittest.main()
