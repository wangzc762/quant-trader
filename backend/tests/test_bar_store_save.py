"""save_bars：只写真正变化的行。

背景（2026-11-06）：`save_bars` 以前对传入 DataFrame 的每一行都发
`UpdateOne(..., {"$set": doc})`，于是盘后 warmup 把三年历史重拉一遍时，数值一个都
没变的历史行也照样刷新 `updated_at` —— 生产 15:25 的预热实测改写 1.8 万条历史行
（Mongo CPU 76%），实验侧更没法再用 `updated_at` 判断「数据真的变了」还是
「只是被重写了一遍」：当天一个回测格子因此被污染成 −61.60%（同一配置单独重跑
是 +9.17%）。

这里钉住逐行判定：日期不存在 / 数值变 / `src` 变 / `partial` 翻 / 老文档缺列
才发 op；全都一样就跳过且不刷新 `updated_at`；读失败退回全量写；`ops` 为空时
根本不该碰 Mongo。

全部打桩 `bar_store._coll()`，不连真实 Mongo。
"""
from __future__ import annotations

import unittest
from unittest import mock

import pandas as pd

from backend.engine import bar_store

CODE = "999999"
D1, D2, D3, D4 = "2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"


def _row(date: str, close: float = 10.0, **over) -> dict:
    row = {"date": date, "open": close, "high": close + 0.5, "low": close - 0.5,
           "close": close, "volume": 1000.0, "amount": round(close * 1000, 2)}
    row.update(over)
    return row


def _stored(date: str, close: float = 10.0, src: str = "em",
            partial: bool = False, **over) -> dict:
    """库里已有的一行。带 `_id`：真实文档都有，upsert/modified 计数靠它。"""
    doc = {"_id": f"{CODE}_{date}", "code": CODE, **_row(date, close),
           "src": src, "partial": partial, "updated_at": "2026-11-01 09:00:00"}
    doc.update(over)
    return doc


def _frame(rows) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


class _Result:
    def __init__(self, upserted: int = 0, modified: int = 0):
        self.upserted_count = upserted
        self.modified_count = modified


class _FakeColl:
    """够用的假集合：find 按 code 过滤并套投影，bulk_write 记录 ops。"""

    def __init__(self, docs=None, find_error: Exception | None = None):
        self.docs = list(docs or [])
        self.find_error = find_error
        self.find_calls: list[tuple] = []
        self.bulk_calls: list[list] = []

    def find(self, query, projection=None):
        self.find_calls.append((query, projection))
        if self.find_error is not None:
            raise self.find_error
        rows = []
        for doc in self.docs:
            if doc.get("code") != query.get("code"):
                continue
            if projection:
                # 真 Mongo 的投影只返回点名的字段（`_id` 除外，这里也没有）。
                doc = {k: v for k, v in doc.items() if k in projection}
            rows.append(doc)
        return rows

    def bulk_write(self, ops, ordered=False):
        self.bulk_calls.append(list(ops))
        upserted = modified = 0
        for op in ops:
            _id = op._filter["_id"]
            fields = op._doc["$set"]
            hit = next((d for d in self.docs if d.get("_id") == _id), None)
            if hit is None:
                upserted += 1
                self.docs.append({"_id": _id, **fields})
            else:
                modified += 1
                hit.update(fields)
        return _Result(upserted, modified)


def _ops(coll) -> list:
    """本次唯一一次 bulk_write 的 ops（没有调用时返回空列表）。"""
    assert len(coll.bulk_calls) <= 1, f"bulk_write 调了 {len(coll.bulk_calls)} 次"
    return coll.bulk_calls[0] if coll.bulk_calls else []


def _ids(ops) -> list[str]:
    return [op._filter["_id"] for op in ops]


class SaveBarsOnlyChangedTest(unittest.TestCase):
    def setUp(self):
        self.coll = _FakeColl()
        patcher = mock.patch.object(bar_store, "_coll", return_value=self.coll)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_symbol_upserts_every_row(self):
        """全新标的：N 行 → N 个 upsert，bulk_write 只调一次。"""
        n = bar_store.save_bars(CODE, _frame([_row(d) for d in (D1, D2, D3, D4)]))

        self.assertEqual(n, 4)
        ops = _ops(self.coll)
        self.assertEqual(len(ops), 4)
        self.assertEqual(sorted(_ids(ops)),
                         sorted(f"{CODE}_{d}" for d in (D1, D2, D3, D4)))
        self.assertTrue(all(op._upsert for op in ops), "新行必须 upsert")

        # 只查一次；投影取需要的字段，且不取 `_id`
        self.assertEqual(len(self.coll.find_calls), 1, "只需一次查询取已有行")
        query, projection = self.coll.find_calls[0]
        self.assertEqual(query, {"code": CODE})
        for col in ("date", "open", "high", "low", "close", "volume", "amount",
                    "src", "partial", "updated_at"):
            self.assertEqual(projection.get(col), 1, f"投影缺少 {col}")
        self.assertNotIn("_id", projection)

    def test_unchanged_rows_are_skipped(self):
        """3 行完全相同 + 1 行新增 → 只有新增那行进 ops。"""
        self.coll.docs = [_stored(d) for d in (D1, D2, D3)]
        before = [d["updated_at"] for d in self.coll.docs]

        n = bar_store.save_bars(
            CODE, _frame([_row(D1), _row(D2), _row(D3), _row(D4)]))

        ops = _ops(self.coll)
        self.assertEqual(len(ops), 1)
        self.assertEqual(_ids(ops), [f"{CODE}_{D4}"])
        self.assertEqual(n, 1, "返回值仍是 upserted + modified")
        self.assertEqual([d["updated_at"] for d in self.coll.docs[:3]], before,
                         "没变化的行不该被刷新 updated_at")

    def test_numeric_change_is_written(self):
        """数值变了 → 该行进 ops（数量 1）。"""
        self.coll.docs = [_stored(D1), _stored(D2)]

        n = bar_store.save_bars(CODE, _frame([_row(D1), _row(D2, close=11.5)]))

        ops = _ops(self.coll)
        self.assertEqual(_ids(ops), [f"{CODE}_{D2}"])
        self.assertEqual(ops[0]._doc["$set"]["close"], 11.5)
        self.assertEqual(n, 1)

    def test_partial_flip_alone_is_written(self):
        """只有 partial 变（True→False，数值一样）→ 必须写。"""
        self.coll.docs = [_stored(D1, partial=True)]

        n = bar_store.save_bars(CODE, _frame([_row(D1)]))

        ops = _ops(self.coll)
        self.assertEqual(_ids(ops), [f"{CODE}_{D1}"],
                         "数值一样，但 partial 要翻成 False")
        self.assertIs(ops[0]._doc["$set"]["partial"], False)
        self.assertEqual(n, 1)

    def test_src_change_is_written(self):
        """src 变（em→tx）→ 该行进 ops。"""
        self.coll.docs = [_stored(D1, src="em")]

        bar_store.save_bars(CODE, _frame([_row(D1)]), src="tx")

        ops = _ops(self.coll)
        self.assertEqual(_ids(ops), [f"{CODE}_{D1}"])
        self.assertEqual(ops[0]._doc["$set"]["src"], "tx")

    def test_legacy_doc_missing_column_is_written(self):
        """老文档缺某列（如没有 amount），新数据有 → 该行进 ops。"""
        legacy = _stored(D1)
        legacy.pop("amount")
        self.coll.docs = [legacy]

        bar_store.save_bars(CODE, _frame([_row(D1)]))

        ops = _ops(self.coll)
        self.assertEqual(_ids(ops), [f"{CODE}_{D1}"])
        self.assertEqual(ops[0]._doc["$set"]["amount"], 10000.0)

    def test_find_failure_falls_back_to_writing_all(self):
        """读库失败 → 回退旧行为（全都写），宁可多写不能漏写。"""
        self.coll.docs = [_stored(D1), _stored(D2)]
        self.coll.find_error = RuntimeError("mongo down")

        with self.assertLogs("backend.engine.bar_store", level="DEBUG") as logs:
            n = bar_store.save_bars(CODE, _frame([_row(D1), _row(D2), _row(D3)]))

        ops = _ops(self.coll)
        self.assertEqual(len(ops), 3, "读失败就要把每一行都写一遍")
        self.assertEqual(n, 3)
        self.assertTrue(any("全量写入" in line for line in logs.output),
                        f"应留下一条 debug 日志，实际：{logs.output}")

    def test_empty_input_returns_zero_without_touching_mongo(self):
        """空 DataFrame / 没有 date 列 → 返回 0，且不碰 Mongo。"""
        fake = _FakeColl()
        with mock.patch.object(bar_store, "_coll", return_value=fake) as coll:
            self.assertEqual(bar_store.save_bars(CODE, pd.DataFrame()), 0)
            self.assertEqual(
                bar_store.save_bars(CODE, pd.DataFrame([{"close": 1.0}])), 0)
            coll.assert_not_called()
        self.assertEqual(fake.bulk_calls, [])

    def test_all_identical_never_calls_bulk_write(self):
        """全都没变 → 返回 0，连 bulk_write 都不发。"""
        self.coll.docs = [_stored(d) for d in (D1, D2, D3)]

        n = bar_store.save_bars(CODE, _frame([_row(d) for d in (D1, D2, D3)]))

        self.assertEqual(n, 0)
        self.assertEqual(self.coll.bulk_calls, [], "没有变化行就不该调用 Mongo")


if __name__ == "__main__":
    unittest.main(verbosity=2)
