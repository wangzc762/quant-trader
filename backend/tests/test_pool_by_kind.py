"""`pool_by_kind` 单测：读池口径 + 分类兜底 + 落盘字节 + CLI 契约。

全部用 `tempfile.TemporaryDirectory()` 造假输入/假输出，不碰真实数据文件、
不连库（本模块本来就不 import pymongo / pandas）。

口径上特意钉死的点：

1. 读池：`#` 之后整段丢弃（行尾注释也算）、空行跳过、转大写、**按首次出现
   去重保序**，`utf-8-sig` 能吃掉 Excel 的 BOM；
2. 分类：真实代码（600000/000001/300750 个股，510300/159915/588000 ETF）；
   `is_etf` 可注入，判定抛异常一律按个股处理并计数，不整批失败；
3. 落盘：UTF-8 + LF + 结尾换行（断言字节里没有 `\\r`），空桶写 0 字节文件，
   目录不存在会创建；
4. 报告：三列定宽、每行等长，`share` 一位小数且 `all` 恒 100.0%；
5. CLI：正常 0、空池 1、文件不存在 1、`--dry-run` 一个文件都不写（连目录都
   不建），`--json` 的键集合与路径完全对得上。
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from backend.scripts import pool_by_kind as pbk

_STOCK_CODES = ("600000", "000001", "300750")
_ETF_CODES = ("510300", "159915", "588000")
_MIXED_TEXT = "# 池子\n600000\n510300\n\n000001  # 平安银行\n600000\n"


def _write(path: str, text: str, encoding: str = "utf-8") -> None:
    """写一份假池子文件（显式 LF，避免 Windows 默认 CRLF 干扰断言）。"""
    with open(path, "w", encoding=encoding, newline="\n") as fh:
        fh.write(text)


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _run_cli(argv):
    """跑 `main()` 并收 stdout / stderr，返回 `(退出码, stdout, stderr)`。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = pbk.main(argv)
    return code, out.getvalue(), err.getvalue()


class PoolByKindReadCodesTest(unittest.TestCase):
    """`read_codes`：注释 / 空行 / 大小写 / 去重保序 / BOM。"""

    def test_strips_inline_comments_and_blank_lines(self):
        """`#` 之后整段丢弃；空行、纯空白行、纯注释行都不进结果。"""
        text = "# 全池注释\n600000   # 浦发银行\n   # 缩进注释\n\n   \n000001\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.txt")
            _write(path, text)
            self.assertEqual(pbk.read_codes(path), ["600000", "000001"])

    def test_uppercases_codes(self):
        """`sh600519` / `000001.sz` 统一转大写，写法本身不改。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.txt")
            _write(path, "sh600519\n000001.sz\n")
            self.assertEqual(pbk.read_codes(path), ["SH600519", "000001.SZ"])

    def test_dedupes_preserving_first_occurrence(self):
        """重复代码只留首次出现的位置，顺序原样；大小写不同也算同一只。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.txt")
            _write(path, "600000\n000001\nSH600519\n600000\nsh600519\n000001\n")
            self.assertEqual(pbk.read_codes(path), ["600000", "000001", "SH600519"])

    def test_reads_bom_prefixed_file(self):
        """Excel 导出的 BOM 不能粘在第一只代码上。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.txt")
            _write(path, "\ufeff600000\n600519\n")
            self.assertEqual(pbk.read_codes(path), ["600000", "600519"])

    def test_missing_file_raises_oserror(self):
        """文件不存在时让 `OSError` 穿透，由 `main` 统一收口成退出码 1。"""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                pbk.read_codes(os.path.join(tmp, "nope.txt"))


class PoolByKindSplitCodesTest(unittest.TestCase):
    """`split_codes`：真实代码分类、空桶防御、判定异常兜底、注入。"""

    def test_classifies_real_stock_and_etf_codes(self):
        """用真实代码钉住口径：600000/000001/300750 个股，510300/159915/588000 ETF。"""
        split = pbk.split_codes(list(_STOCK_CODES) + list(_ETF_CODES))
        self.assertEqual(split["stock"], list(_STOCK_CODES))
        self.assertEqual(split["etf"], list(_ETF_CODES))
        self.assertEqual(split["empty"], [])
        self.assertEqual(split["errors"], 0)

    def test_fund_prefixes_are_treated_as_etf(self):
        """口径记录：LOF（501xxx/160xxx）与 REITs（508xxx/180xxx）也落 `etf`。

        这是 `is_etf_code` 的「基金」口径而不是严格 ETF —— 写成用例是为了让
        下次有人想「顺手改成纯 ETF」时先看到这条行为差异。
        """
        split = pbk.split_codes(["501018", "508000", "160105", "180101", "511010"])
        self.assertEqual(split["stock"], [])
        self.assertEqual(split["etf"], ["501018", "508000", "160105", "180101", "511010"])

    def test_empty_and_none_codes_go_to_empty_bucket(self):
        """去空白后为空的代码（含 None）落 `empty`，不算进任何一类资产。"""
        split = pbk.split_codes(["", "   ", None, "600000"])
        self.assertEqual(split["empty"], ["", "", ""])
        self.assertEqual(split["stock"], ["600000"])
        self.assertEqual(split["etf"], [])

    def test_injected_classifier_wins_over_prefix_table(self):
        """`is_etf` 可注入：判定完全由它说了算，不走过真实前缀表。"""
        split = pbk.split_codes(["600000", "510300"],
                                is_etf=lambda code: code.startswith("5"))
        self.assertEqual(split["stock"], ["600000"])
        self.assertEqual(split["etf"], ["510300"])

    def test_classifier_exception_falls_back_to_stock_and_counts(self):
        """判定抛异常 → 该代码按个股处理，`errors` 加一，其余照常分类。"""
        def boom(code):
            if code == "510300":
                raise RuntimeError("假分类器炸了")
            return False

        split = pbk.split_codes(["600000", "510300"], is_etf=boom)
        self.assertEqual(split["stock"], ["600000", "510300"])
        self.assertEqual(split["etf"], [])
        self.assertEqual(split["errors"], 1)

    def test_all_classifier_failures_still_return_stock(self):
        """全炸也不抛：整批落个股，`errors` 等于只数。"""
        def boom(_code):
            raise ValueError("永远失败")

        split = pbk.split_codes(["600000", "000001"], is_etf=boom)
        self.assertEqual(split["stock"], ["600000", "000001"])
        self.assertEqual(split["errors"], 2)


class PoolByKindWritePoolsTest(unittest.TestCase):
    """`write_pools`：文件内容 / 行尾 / 建目录 / 空桶 / 返回路径。"""

    def test_writes_one_code_per_line_with_trailing_lf(self):
        """每行一个代码、结尾换行、字节里没有 `\\r`（Windows 也不能写 CRLF）。"""
        split = {"stock": ["600000", "000001"], "etf": ["510300"], "empty": []}
        with tempfile.TemporaryDirectory() as tmp:
            paths = pbk.write_pools(split, tmp)
            self.assertEqual(_read_bytes(paths["stock"]), b"600000\n000001\n")
            self.assertEqual(_read_bytes(paths["etf"]), b"510300\n")
            self.assertNotIn(b"\r", _read_bytes(paths["stock"]))

    def test_creates_missing_out_dir(self):
        """输出目录不存在（含多级）时自动创建。"""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "a", "b", "c")
            paths = pbk.write_pools({"stock": ["600000"], "etf": []}, out_dir)
            self.assertTrue(os.path.isdir(out_dir))
            self.assertTrue(os.path.isfile(paths["stock"]))

    def test_empty_bucket_writes_zero_byte_file(self):
        """桶为空时文件照样存在，只是 0 字节：这就是「这次一只都没有」的证据。"""
        with tempfile.TemporaryDirectory() as tmp:
            paths = pbk.write_pools({"stock": [], "etf": []}, tmp)
            self.assertEqual(_read_bytes(paths["stock"]), b"")
            self.assertEqual(_read_bytes(paths["etf"]), b"")

    def test_default_and_custom_prefix_name_the_files(self):
        """默认前缀 `pool`；自定义前缀只换文件名，不换目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            default = pbk.write_pools({"stock": [], "etf": []}, tmp)
            custom = pbk.write_pools({"stock": [], "etf": []}, tmp, prefix="pool_777")
            self.assertEqual(set(default), {"stock", "etf"})
            self.assertEqual(os.path.basename(default["stock"]), "pool_stock.txt")
            self.assertEqual(os.path.basename(default["etf"]), "pool_etf.txt")
            self.assertEqual(os.path.basename(custom["stock"]), "pool_777_stock.txt")
            self.assertEqual(os.path.basename(custom["etf"]), "pool_777_etf.txt")
            self.assertEqual(os.path.dirname(custom["stock"]), tmp)


class PoolByKindReportTest(unittest.TestCase):
    """`format_report`：百分比口径、列宽、零总数、异常尾注。"""

    def _report(self):
        return pbk.format_report(
            {"all": 776, "stock": 412, "etf": 364, "empty": 0, "errors": 0})

    def test_share_percentages_and_row_order(self):
        """`all` 行恒 100.0%，stock/etf 相对 all 取一位小数，行序固定。"""
        tokens = [line.split() for line in self._report().splitlines()]
        self.assertEqual(tokens[0], ["pool", "codes", "share"])
        self.assertEqual(tokens[2], ["all", "776", "100.0%"])
        self.assertEqual(tokens[3], ["stock", "412", "53.1%"])
        self.assertEqual(tokens[4], ["etf", "364", "46.9%"])
        self.assertEqual(tokens[5], ["empty", "0", "0.0%"])

    def test_every_line_has_the_same_width(self):
        """定宽：表头、分隔行、数据行长度完全一致（右对齐的列不会错位）。"""
        lines = self._report().splitlines()
        self.assertGreaterEqual(len(lines), 5)
        self.assertEqual(len({len(line) for line in lines}), 1)

    def test_shares_scale_with_a_small_pool(self):
        """小池子同样一位小数：1/4 = 25.0%，3/4 = 75.0%。"""
        text = pbk.format_report({"all": 4, "stock": 1, "etf": 3, "empty": 0})
        tokens = [line.split() for line in text.splitlines()]
        self.assertEqual(tokens[3], ["stock", "1", "25.0%"])
        self.assertEqual(tokens[4], ["etf", "3", "75.0%"])

    def test_zero_total_does_not_divide_by_zero(self):
        """总数为 0 也照常出表：全列 0.0%，不抛异常。"""
        text = pbk.format_report({"all": 0, "stock": 0, "etf": 0, "empty": 0})
        self.assertIn("0.0%", text)
        self.assertNotIn("100.0%", text)

    def test_accepts_total_as_the_denominator_key(self):
        """总数键接受 `all` 或 `total`（报告不该因为上游少一个键就崩）。"""
        text = pbk.format_report({"total": 4, "stock": 2, "etf": 2})
        tokens = [line.split() for line in text.splitlines()]
        self.assertEqual(tokens[2], ["all", "4", "100.0%"])

    def test_errors_show_up_as_a_trailing_note(self):
        """判定失败只出尾注，不占表格行（否则 share 会被重复计数）。"""
        text = pbk.format_report(
            {"all": 2, "stock": 2, "etf": 0, "empty": 0, "errors": 1})
        self.assertIn("note: 1 codes fell back to stock", text)
        # 6 行表格（表头 + 分隔 + all/stock/etf/empty）+ 1 行尾注
        self.assertEqual(len(text.splitlines()), 7)


class PoolByKindCliTest(unittest.TestCase):
    """`main`：正常落盘、`--dry-run`、`--json`、空池与读不到文件。"""

    def test_reads_splits_and_writes_both_files(self):
        """正常路径：rc 0，两份文件按池子内容生成，stdout 里有报告与路径。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "pool_777.txt")
            _write(src, _MIXED_TEXT)
            out_dir = os.path.join(tmp, "out")
            code, out, _err = _run_cli(["--source", src, "--out-dir", out_dir])

            self.assertEqual(code, 0)
            stock_path = os.path.join(out_dir, "pool_stock.txt")
            etf_path = os.path.join(out_dir, "pool_etf.txt")
            self.assertEqual(_read_bytes(stock_path), b"600000\n000001\n")
            self.assertEqual(_read_bytes(etf_path), b"510300\n")
            self.assertIn("pool", out)
            self.assertIn("100.0%", out)
            self.assertIn(stock_path, out)
            self.assertIn(etf_path, out)

    def test_dry_run_writes_nothing(self):
        """`--dry-run` 只打报告：不建目录、不写 codes、`--json` 也不写。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "pool.txt")
            _write(src, _MIXED_TEXT)
            out_dir = os.path.join(tmp, "out")
            json_path = os.path.join(tmp, "split.json")
            code, out, _err = _run_cli(["--source", src, "--out-dir", out_dir,
                                        "--json", json_path, "--dry-run"])

            self.assertEqual(code, 0)
            self.assertFalse(os.path.exists(out_dir))
            self.assertFalse(os.path.exists(json_path))
            self.assertIn("dry-run", out)
            self.assertIn("100.0%", out)

    def test_empty_pool_returns_one(self):
        """只有注释 / 空行的池子：stderr 一行错误、rc 1、不建输出目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "empty.txt")
            _write(src, "# 全注释\n\n   \n")
            out_dir = os.path.join(tmp, "out")
            code, out, err = _run_cli(["--source", src, "--out-dir", out_dir])

            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertEqual(len(err.strip().splitlines()), 1)
            self.assertTrue(err.startswith("[error]"))
            self.assertFalse(os.path.exists(out_dir))

    def test_missing_source_returns_one(self):
        """源文件不存在：rc 1，一行错误，不写任何东西。"""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "out")
            code, _out, err = _run_cli(
                ["--source", os.path.join(tmp, "nope.txt"), "--out-dir", out_dir])
            self.assertEqual(code, 1)
            self.assertTrue(err.startswith("[error]"))
            self.assertFalse(os.path.exists(out_dir))

    def test_directory_as_source_returns_one(self):
        """源路径是目录（不可读）也走同一个 rc 1 分支，不抛栈。"""
        with tempfile.TemporaryDirectory() as tmp:
            code, _out, err = _run_cli(
                ["--source", tmp, "--out-dir", os.path.join(tmp, "out")])
            self.assertEqual(code, 1)
            self.assertIn("[error]", err)

    def test_json_payload_is_complete(self):
        """`--json` 的键集合固定，计数与两个路径和实际文件对得上。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "pool.txt")
            _write(src, _MIXED_TEXT)
            out_dir = os.path.join(tmp, "out")
            json_path = os.path.join(tmp, "split.json")
            code, _out, _err = _run_cli(["--source", src, "--out-dir", out_dir,
                                         "--prefix", "p777", "--json", json_path])

            self.assertEqual(code, 0)
            with open(json_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(set(payload), {"source", "prefix", "total", "stock",
                                            "etf", "stock_codes_path",
                                            "etf_codes_path"})
            self.assertEqual(payload["source"], os.path.abspath(src))
            self.assertEqual(payload["prefix"], "p777")
            self.assertEqual(payload["total"], 3)
            self.assertEqual(payload["stock"], 2)
            self.assertEqual(payload["etf"], 1)
            self.assertEqual(payload["stock_codes_path"],
                             os.path.join(os.path.abspath(out_dir), "p777_stock.txt"))
            self.assertEqual(payload["etf_codes_path"],
                             os.path.join(os.path.abspath(out_dir), "p777_etf.txt"))
            self.assertTrue(os.path.isfile(payload["stock_codes_path"]))
            self.assertTrue(os.path.isfile(payload["etf_codes_path"]))

    def test_custom_prefix_is_used_for_both_files(self):
        """`--prefix` 只改文件名，两只文件都在 `--out-dir` 下。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "pool.txt")
            _write(src, "600000\n510300\n")
            out_dir = os.path.join(tmp, "out")
            code, _out, _err = _run_cli(["--source", src, "--out-dir", out_dir,
                                         "--prefix", "codes3y"])
            self.assertEqual(code, 0)
            self.assertEqual(sorted(os.listdir(out_dir)),
                             ["codes3y_etf.txt", "codes3y_stock.txt"])

    def test_missing_required_argument_returns_two(self):
        """缺 `--source` / `--out-dir` 是用法错误：argparse 打 usage，rc 2。"""
        code, _out, err = _run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage", err)

    def test_help_returns_zero(self):
        """`--help` 归 0（argparse 自己打 usage，不当作错误）。"""
        code, out, _err = _run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--source", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
