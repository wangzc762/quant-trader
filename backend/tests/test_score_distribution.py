"""`backend/scripts/score_distribution` 的单元测试（全打桩，不联网、不连库）。

打桩点只有库边界那一处：`--mongo` 分支里 `_load_docs_from_mongo` 才 import
`backend.db.get_mongo_client`，测试把 `backend.db.get_mongo_client` 换成假客户端
即可，既不建连也不需要 pymongo 真装好。四个纯函数（取分 / 分位 / 占比 / 逐日）
一律用真代码跑，不打桩 —— 它们才是这份审计的口径，桩掉就什么都没测了。

另外两条守则是回归性质的，不是「顺手加的」：

- `test_module_top_level_does_not_import_mongo`：脚本顶层一旦 import
  `backend.db`/pymongo，`--orders` 分支和所有单测都会被动拉起 Mongo；
- `test_cli_*` 全部断言**返回码**（而不是 SystemExit）：`main()` 必须返回 int，
  否则调度器/CI 拿不到失败信号。
"""
from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from backend.scripts import score_distribution as soc

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_cli(argv):
    """跑一次 `main(argv)`，返回 `(退出码, stdout, stderr)`。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = soc.main(argv)
    return code, out.getvalue(), err.getvalue()


def _buy(date, score=None, features=None, **extra):
    """构造一张买入单；`features` 只在显式给出时才写进 dict。

    `score=None` 表示「不写这个键」（不是写 null）—— 两者对被审计代码的含义相同，
    但显式省略更贴近 `extract_features()` 返回 None 时订单的真实形状。
    """
    order = {"date": date, "code": "600519", "action": soc.BUY_ACTION,
             "price": 1.0, "quantity": 100, "amount": 100.0}
    if score is not None:
        order["score"] = score
    if features is not None:
        order["features"] = features
    order.update(extra)
    return order


class _FakeCollection:
    """只实现 `find(query, projection=...)` 的假集合；记录 query 供断言。"""

    def __init__(self, docs=None, error: Exception | None = None):
        self.docs = list(docs or [])
        self.error = error
        self.queries: list[tuple] = []

    def find(self, query, projection=None):
        self.queries.append((query, projection))
        if self.error is not None:
            raise self.error
        return list(self.docs)


class _FakeDatabase:
    def __init__(self, collection):
        self.collection = collection
        self.names: list[str] = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


class _FakeClient:
    def __init__(self, collection):
        self.database = _FakeDatabase(collection)
        self.names: list[str] = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.database


class ScoreDistOrderScoresTest(unittest.TestCase):
    """`scores_from_orders`：只取买入单，features.score 优先，脏分数跳过。"""

    def test_features_score_wins_over_top_level(self):
        payload = {"metrics": {"total_return": 0.1}, "orders": [
            _buy("2024-05-06", score=0.55, features={"score": 0.62}),
        ]}
        self.assertEqual(soc.scores_from_orders(payload), [0.62])

    def test_falls_back_to_top_level_score(self):
        payload = {"orders": [
            _buy("2024-05-06", score=0.58),                        # 没有 features 键
            _buy("2024-05-07", score=0.59, features={}),            # features 里没 score
            _buy("2024-05-08", score=0.61, features=None),          # features 不是 dict
            _buy("2024-05-09", score=0.63, features={"score": None}),  # 不可用 → 回退
            _buy("2024-05-10", score=0.65, features={"score": "nan"}),  # NaN → 回退
        ]}
        self.assertEqual(soc.scores_from_orders(payload), [0.58, 0.59, 0.61, 0.63, 0.65])

    def test_non_buy_actions_are_ignored(self):
        payload = {"orders": [
            _buy("2024-05-06", score=0.62),
            {"date": "2024-05-07", "action": "卖出", "score": 0.99},
            {"date": "2024-05-08", "action": "观察", "score": 0.99},
            {"date": "2024-05-09", "score": 0.99},                  # 没有 action
            {"date": "2024-05-10", "action": None, "score": 0.99},
        ]}
        self.assertEqual(soc.scores_from_orders(payload), [0.62])

    def test_unusable_scores_are_skipped(self):
        payload = {"orders": [
            _buy("2024-05-06", score="nan"),
            _buy("2024-05-07", score="NaN"),
            _buy("2024-05-08", score="abc"),
            _buy("2024-05-09", score=None),
            _buy("2024-05-10", score={}),
            {"date": "2024-05-11", "action": soc.BUY_ACTION},       # 两个 score 都缺
            {"date": "2024-05-12", "action": soc.BUY_ACTION, "score": True},  # bool 不是分数
            _buy("2024-05-13", score=" 0.66 "),                     # 带空白的数字可以
        ]}
        self.assertEqual(soc.scores_from_orders(payload), [0.66])

    def test_empty_and_malformed_payload(self):
        self.assertEqual(soc.scores_from_orders(None), [])
        self.assertEqual(soc.scores_from_orders({}), [])
        self.assertEqual(soc.scores_from_orders([]), [])
        self.assertEqual(soc.scores_from_orders({"orders": None}), [])
        self.assertEqual(soc.scores_from_orders({"orders": "not-a-list"}), [])
        self.assertEqual(soc.scores_from_orders({"orders": [None, 1, "x"]}), [])
        self.assertEqual(soc.scores_from_orders("garbage"), [])

    def test_bare_list_payload_and_whitespace_action(self):
        # 调试时经常直接把 orders 数组喂进来；action 带空白也不能漏单
        orders = [{"date": "2024-05-06", "action": " 买入 ", "score": 0.61}]
        self.assertEqual(soc.scores_from_orders(orders), [0.61])


class ScoreDistScreeningScoresTest(unittest.TestCase):
    """`scores_from_screening_docs`：跳过 qbot_evaluable 显式 False 的占位分。"""

    def test_collects_candidate_scores_in_order(self):
        docs = [
            {"candidates": [{"code": "600519", "score": 0.61},
                            {"code": "000858", "score": "0.7"}]},
            {"candidates": [{"code": "600036", "score": 0.55,
                             "qbot_evaluable": True}]},
        ]
        self.assertEqual(soc.scores_from_screening_docs(docs), [0.61, 0.7, 0.55])

    def test_skips_qbot_unevaluable_candidates(self):
        docs = [{"candidates": [
            {"score": 0.90, "qbot_evaluable": False},   # 数据不足的中性占位分 → 跳过
            {"score": 0.50},                            # 老文档没有这个键 → 保留
            {"score": 0.60, "qbot_evaluable": None},    # None → 保留
            {"score": 0.70, "qbot_evaluable": 0},       # 0 视作 False
            {"score": 0.80, "qbot_evaluable": "false"},  # 历史文档里的字符串 False
            {"score": 0.75, "qbot_evaluable": "False"},
        ]}]
        self.assertEqual(soc.scores_from_screening_docs(docs), [0.5, 0.6])

    def test_bad_scores_and_malformed_docs_are_skipped(self):
        docs = [
            None,
            "not-a-doc",
            {"candidates": None},
            {"candidates": "not-a-list"},
            {"candidates": [None, "candidate", 1]},
            {"candidates": [{"score": None}, {"score": "nan"},
                            {"score": "abc"}, {"score": True}]},
        ]
        self.assertEqual(soc.scores_from_screening_docs(docs), [])

    def test_empty_docs(self):
        self.assertEqual(soc.scores_from_screening_docs(None), [])
        self.assertEqual(soc.scores_from_screening_docs([]), [])


class ScoreDistPercentilesTest(unittest.TestCase):
    """`percentiles`：线性插值（inclusive）、n=1 退化、空输入全 None。"""

    def test_empty_input_has_none_values(self):
        expected = {"n": 0, "min": None, "p25": None, "p50": None,
                    "p75": None, "p90": None, "max": None}
        self.assertEqual(soc.percentiles([]), expected)
        self.assertEqual(soc.percentiles(None), expected)
        self.assertEqual(set(soc.percentiles([])), set(expected))

    def test_single_value_degenerates_to_itself(self):
        stats = soc.percentiles([0.42])
        self.assertEqual(stats["n"], 1)
        for key in ("min", "p25", "p50", "p75", "p90", "max"):
            self.assertEqual(stats[key], 0.42, key)

    def test_linear_interpolation_matches_inclusive_method(self):
        # 1..10：pos=(n-1)*q → p25=3.25、p90=9.1（numpy.percentile 默认口径）
        stats = soc.percentiles(list(range(1, 11)))
        self.assertEqual(stats["n"], 10)
        self.assertEqual(stats["min"], 1)
        self.assertAlmostEqual(stats["p25"], 3.25)
        self.assertAlmostEqual(stats["p50"], 5.5)
        self.assertAlmostEqual(stats["p75"], 7.75)
        self.assertAlmostEqual(stats["p90"], 9.1)
        self.assertEqual(stats["max"], 10)

    def test_input_order_does_not_matter(self):
        self.assertEqual(soc.percentiles([3, 1, 2]), soc.percentiles([1, 2, 3]))
        two = soc.percentiles([0.8, 0.4])
        self.assertAlmostEqual(two["p50"], 0.6)
        self.assertAlmostEqual(two["p25"], 0.5)
        self.assertAlmostEqual(two["p90"], 0.76)


class ScoreDistShareAndDailyTest(unittest.TestCase):
    """`above_share` 与 `daily_max`：边界含端点 / 严格小于才算 below。"""

    def test_above_share_empty_is_none(self):
        self.assertIsNone(soc.above_share([]))
        self.assertIsNone(soc.above_share(None))

    def test_above_share_counts_threshold_itself(self):
        values = [0.59, 0.60, 0.61]
        self.assertAlmostEqual(soc.above_share(values), 2 / 3)
        self.assertAlmostEqual(soc.above_share(values, 0.61), 1 / 3)
        self.assertAlmostEqual(soc.above_share(values, 0.0), 1.0)

    def test_above_share_single_sided_data(self):
        self.assertEqual(soc.above_share([0.9, 0.8, 0.7]), 1.0)   # 全部达标
        self.assertEqual(soc.above_share([0.1, 0.2, 0.3]), 0.0)   # 全部不达标

    def test_daily_max_sorted_and_boundary_equal_is_not_below(self):
        rows = soc.daily_max({
            "2024-05-08": [0.61],
            "2024-05-06": [0.60, 0.50],   # max 恰好等于阈值 → 不算 below
            "2024-05-07": [0.20],
        })
        self.assertEqual([row["date"] for row in rows],
                         ["2024-05-06", "2024-05-07", "2024-05-08"])
        self.assertEqual(rows[0]["max"], 0.60)
        self.assertEqual(rows[0]["n"], 2)
        self.assertFalse(rows[0]["below_threshold"])
        self.assertTrue(rows[1]["below_threshold"])
        self.assertFalse(rows[2]["below_threshold"])

    def test_daily_max_custom_threshold_boundary(self):
        rows = soc.daily_max({"2024-05-06": [0.70]}, threshold=0.70)
        self.assertFalse(rows[0]["below_threshold"])
        rows = soc.daily_max({"2024-05-06": [0.69]}, threshold=0.70)
        self.assertTrue(rows[0]["below_threshold"])

    def test_daily_max_skips_empty_days_and_bad_keys(self):
        self.assertEqual(soc.daily_max({"2024-05-06": []}), [])
        self.assertEqual(soc.daily_max({"": [0.7], None: [0.7]}), [])
        self.assertEqual(soc.daily_max({}), [])
        self.assertEqual(soc.daily_max(None), [])

    def test_daily_max_all_below(self):
        rows = soc.daily_max({"2024-05-06": [0.1], "2024-05-07": [0.2]})
        self.assertEqual([row["below_threshold"] for row in rows], [True, True])


class ScoreDistDailyGroupingTest(unittest.TestCase):
    """逐日归组的两个来源：回测按 `date`，筛选文档 `date` → `screened_at`。"""

    def test_orders_grouped_by_date(self):
        payload = {"orders": [
            _buy("2024-05-06", score=0.62),
            _buy("2024-05-06", score=0.55),
            {"date": "2024-05-06", "action": "卖出", "score": 0.99},
            _buy(None, score=0.70),                     # 没有日期：只进全局分布
        ]}
        self.assertEqual(soc.scores_by_date_from_orders(payload),
                         {"2024-05-06": [0.62, 0.55]})

    def test_screening_docs_grouped_with_screened_at_fallback(self):
        docs = [
            {"date": "2024-05-06",
             "candidates": [{"score": 0.61}, {"score": 0.55}]},
            {"screened_at": datetime(2024, 5, 7, 18, 30),
             "candidates": [{"score": 0.58}]},
            {"candidates": [{"score": 0.99}]},          # 两个日期都缺 → 丢
            {"date": "2024-05-08",
             "candidates": [{"score": 0.9, "qbot_evaluable": False}]},  # 全被跳过
        ]
        self.assertEqual(soc.scores_by_date_from_screening_docs(docs),
                         {"2024-05-06": [0.61, 0.55], "2024-05-07": [0.58]})


class ScoreDistCliTest(unittest.TestCase):
    """CLI：来源互斥 / 参数错误走 2，读库与写 CSV 失败走 1。"""

    def test_both_sources_exit_2(self):
        code, _, err = _run_cli(["--orders", "any.json", "--mongo"])
        self.assertEqual(code, 2)
        self.assertIn("只能给一个", err)

    def test_missing_source_exit_2(self):
        code, _, err = _run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("必须给一个来源", err)

    def test_nonexistent_orders_file_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nope.json")
            code, _, err = _run_cli(["--orders", path])
        self.assertEqual(code, 2)
        self.assertIn("不存在", err)

    def test_invalid_json_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            code, _, err = _run_cli(["--orders", path])
        self.assertEqual(code, 2)
        self.assertIn("不是合法 JSON", err)

    def test_non_positive_days_exit_2(self):
        collection = _FakeCollection()
        client = _FakeClient(collection)
        with mock.patch("backend.db.get_mongo_client", return_value=client) as getter:
            for days in ("0", "-1"):
                with self.subTest(days=days):
                    code, _, err = _run_cli(["--mongo", "--days", days])
                    self.assertEqual(code, 2)
                    self.assertIn("--days", err)
            getter.assert_not_called()      # 参数没通过就不该碰库

    def test_orders_report_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            orders_path = os.path.join(tmp, "orders.json")
            out_path = os.path.join(tmp, "daily.csv")
            payload = {"metrics": {"total_return": 0.1}, "orders": [
                _buy("2024-05-06", score=0.55, features={"score": 0.62}),
                _buy("2024-05-07", score=0.58),
                {"date": "2024-05-07", "action": "卖出", "score": 0.99},
            ]}
            with open(orders_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)

            code, out, err = _run_cli(["--orders", orders_path, "--out", out_path])

            self.assertEqual(code, 0, err)
            self.assertIn("分数分布", out)
            self.assertIn("p90", out)
            self.assertIn(">= 0.60 占比 50.0%（n=2）", out)
            self.assertIn("低于阈值的天数占比 50.0%（1/2 天）", out)

            with open(out_path, "rb") as handle:
                raw = handle.read()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))   # 无 BOM
            self.assertNotIn(b"\r\n", raw)                      # LF 行尾
            text = raw.decode("utf-8")
            self.assertEqual(text.splitlines(), [
                "date,n,max,below_threshold",
                "2024-05-06,1,0.6200,false",
                "2024-05-07,1,0.5800,true",
            ])

    def test_orders_with_no_buy_scores_exits_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sells.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"orders": [
                    {"date": "2024-05-06", "action": "卖出", "score": 0.99}]}, handle)
            code, out, err = _run_cli(["--orders", path])
        self.assertEqual(code, 0, err)
        self.assertIn(">= 0.60 占比 无数据（n=0）", out)
        self.assertIn("低于阈值的天数占比 无数据（0/0 天）", out)

    def test_quiet_suppresses_percentile_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "orders.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"orders": [_buy("2024-05-06", score=0.62)]}, handle)
            code, out, err = _run_cli(["--orders", path, "--quiet"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("p90", out)
        self.assertNotIn("分数分布", out)
        self.assertIn(">= 0.60 占比 100.0%（n=1）", out)

    def test_mongo_source_with_stubbed_client(self):
        collection = _FakeCollection([
            {"date": "2024-05-06", "screened_at": datetime(2024, 5, 6, 18, 30),
             "candidates": [{"code": "600519", "score": 0.62},
                            {"code": "000858", "score": 0.55,
                             "qbot_evaluable": False}]},
        ])
        client = _FakeClient(collection)
        with mock.patch("backend.db.get_mongo_client", return_value=client):
            code, out, err = _run_cli(["--mongo", "--days", "7"])

        self.assertEqual(code, 0, err)
        self.assertIn(">= 0.60 占比 100.0%（n=1）", out)
        self.assertIn("--mongo 近 7 天", out)
        # 集合名与聚合库名都按约定走
        self.assertEqual(client.names, [os.getenv("MONGODB_DATABASE", "quant_trader")])
        self.assertEqual(client.database.names, [soc.COLLECTION])
        # 查询同时给了 datetime 与字符串边界（兼容历史文档）
        query = collection.queries[0][0]
        bounds = [clause["screened_at"]["$gte"] for clause in query["$or"]]
        self.assertIsInstance(bounds[0], datetime)
        self.assertIsInstance(bounds[1], str)
        self.assertRegex(bounds[1], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_mongo_unavailable_exit_1(self):
        with mock.patch("backend.db.get_mongo_client", return_value=None):
            code, _, err = _run_cli(["--mongo"])
        self.assertEqual(code, 1)
        self.assertIn("Mongo", err)

    def test_mongo_read_error_exit_1(self):
        collection = _FakeCollection(error=RuntimeError("boom"))
        with mock.patch("backend.db.get_mongo_client", return_value=_FakeClient(collection)):
            code, _, err = _run_cli(["--mongo"])
        self.assertEqual(code, 1)
        self.assertIn("读取 Mongo", err)

    def test_csv_write_failure_exit_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            orders_path = os.path.join(tmp, "orders.json")
            out_path = os.path.join(tmp, "daily.csv")
            with open(orders_path, "w", encoding="utf-8") as handle:
                json.dump({"orders": [_buy("2024-05-06", score=0.62)]}, handle)

            real_open = open

            def fake_open(file, *args, **kwargs):
                # 只让写 CSV 那一次失败；读 orders / 单测自己的临时目录照常
                if os.path.abspath(str(file)) == os.path.abspath(out_path):
                    raise OSError("disk full")
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=fake_open):
                code, _, err = _run_cli(["--orders", orders_path,
                                         "--out", out_path, "--quiet"])
        self.assertEqual(code, 1)
        self.assertIn("写不了", err)
        self.assertFalse(os.path.exists(out_path))


class ScoreDistImportIsolationTest(unittest.TestCase):
    """模块顶层不许碰 Mongo：这是 `--orders` 与整套单测能脱库运行的前提。"""

    def test_module_top_level_does_not_import_mongo(self):
        source = Path(soc.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_level: list[str] = []
        for node in tree.body:                 # 只看模块体，函数内部的延迟 import 不算
            if isinstance(node, ast.Import):
                top_level.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                top_level.append(node.module or "")
        offenders = [name for name in top_level
                     if name.split(".")[0] in ("pymongo", "backend")
                     or name.startswith("backend.db")]
        self.assertEqual(offenders, [], f"顶层不应 import 库/网络模块：{top_level}")

    def test_fresh_interpreter_imports_without_mongo(self):
        code = (
            "import sys;"
            "import backend.scripts.score_distribution;"
            "assert 'pymongo' not in sys.modules, 'pymongo 被顶上来了';"
            "assert 'backend.db' not in sys.modules, 'backend.db 被顶上来了';"
            "print('clean')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(_REPO_ROOT),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("clean", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
