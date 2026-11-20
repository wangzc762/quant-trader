"""``--by-source`` 逐行口径的目标行为。

目标：每一行独立判断 —— ``decision_source`` 有可识别的值就用它（组名不带
后缀）；缺字段 / NULL 回退 ``reasoning`` 推断（组名带 ``(推断)``）；列里写了
认不出的非空值记 ``unknown``，不猜。列口径组和推断组可以在同一张表里并存，
各组合计行数恒等于输入行数。

只构造最小字典行，不连 Mongo / MySQL、不读 K 线、不碰磁盘。
"""
from __future__ import annotations

import unittest

from backend.scripts import analysis_value as av

_NO_FIELD = object()


def _row(decision_source=_NO_FIELD, reasoning=_NO_FIELD, **extra):
    """构造最小信号行；``_NO_FIELD`` 表示这个键整个不存在。"""
    row = dict(extra)
    if decision_source is not _NO_FIELD:
        row["decision_source"] = decision_source
    if reasoning is not _NO_FIELD:
        row["reasoning"] = reasoning
    return row


def _shape(rows):
    """``[(组名, 行数), ...]``，只比分组结构和行数，不比行对象身份。"""
    return [(name, len(items)) for name, items in av.source_groups(rows)]


class AnalysisValueSourceMixedTest(unittest.TestCase):
    """列值、推断、unknown 在同一张表里并存时的逐行分组。"""

    def test_mixed_table_splits_rows_per_row(self):
        rows = [
            # 列值优先：这一行即使 reasoning 带升级标记也不该被推断改写。
            _row(decision_source="model", reasoning=av.SOURCE_UPGRADE_MARK),
            _row(decision_source=None, reasoning="模型原判"),
            _row(decision_source=None, reasoning="模型原判，无规则标记"),
            _row(
                decision_source=None,
                reasoning="前面" + av.SOURCE_UPGRADE_MARK + "后面",
            ),
        ]
        groups = av.source_groups(rows)
        self.assertEqual(
            [(name, len(items)) for name, items in groups],
            [
                (av.SOURCE_MODEL, 1),
                (av.SOURCE_INFERRED_UPGRADE, 1),
                (av.SOURCE_INFERRED_MODEL, 2),
            ],
        )
        self.assertNotIn(av.SOURCE_UNKNOWN, [name for name, _ in groups])
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))

    def test_whole_column_null_matches_missing_column(self):
        reasoning = [
            "普通结论",
            av.SOURCE_UPGRADE_MARK + " 规则命中",
            "",
            None,
            123,
        ]
        null_rows = [
            _row(decision_source=None, reasoning=text) for text in reasoning
        ]
        missing_rows = [_row(reasoning=text) for text in reasoning]
        expected = [
            (av.SOURCE_INFERRED_UPGRADE, 1),
            (av.SOURCE_INFERRED_MODEL, 4),
        ]
        self.assertEqual(_shape(null_rows), expected)
        self.assertEqual(_shape(missing_rows), expected)
        self.assertEqual(_shape(null_rows), _shape(missing_rows))

    def test_missing_column_infers_every_row(self):
        rows = [
            _row(reasoning="普通结论"),
            {},
            _row(reasoning=av.SOURCE_UPGRADE_MARK),
        ]
        groups = av.source_groups(rows)
        self.assertEqual(
            [(name, len(items)) for name, items in groups],
            [(av.SOURCE_INFERRED_UPGRADE, 1), (av.SOURCE_INFERRED_MODEL, 2)],
        )
        self.assertTrue(
            all(name.endswith(av.SOURCE_INFERRED_SUFFIX) for name, _ in groups)
        )

    def test_unrecognised_column_value_is_unknown_not_inferred(self):
        # 「列里写了但看不懂」和「列里没有」是两回事：不允许回退推断。
        for value in ("加仓", "manual", "unknown"):
            with self.subTest(value=value):
                row = _row(
                    decision_source=value,
                    reasoning="前面" + av.SOURCE_UPGRADE_MARK + "后面",
                )
                self.assertEqual(
                    _shape([row]),
                    [(av.SOURCE_UNKNOWN, 1)],
                )
                self.assertEqual(av.normalise_source(row), av.SOURCE_UNKNOWN)

    def test_reasoning_shapes_never_raise_and_default_to_inferred_model(self):
        weird_reasoning = ["", None, 123, 4.5, True, b"x", ["［自动升级］"]]
        for text in weird_reasoning:
            with self.subTest(reasoning=text):
                self.assertEqual(
                    av.normalise_source(_row(reasoning=text)),
                    av.SOURCE_INFERRED_MODEL,
                )
        rows = [
            _row(decision_source=None, reasoning=text)
            for text in weird_reasoning
        ]
        self.assertEqual(
            _shape(rows),
            [(av.SOURCE_INFERRED_MODEL, len(weird_reasoning))],
        )

    def test_non_mapping_rows_are_unknown(self):
        for row in (None, "字符串", 123, ["model"], ("model",)):
            with self.subTest(row=row):
                self.assertEqual(av.normalise_source(row), av.SOURCE_UNKNOWN)
        rows = [None, "字符串", _row(decision_source="model")]
        groups = av.source_groups(rows)
        self.assertEqual(
            [(name, len(items)) for name, items in groups],
            [(av.SOURCE_MODEL, 1), (av.SOURCE_UNKNOWN, 2)],
        )
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))

    def test_row_counts_are_conserved_for_any_input(self):
        cases = {
            "empty": [],
            "all_column": [
                _row(decision_source="model"),
                _row(decision_source="rule_upgrade"),
            ],
            "all_null": [
                _row(decision_source=None),
                _row(decision_source=None, reasoning="x"),
            ],
            "missing": [_row(reasoning="x"), {}],
            "unrecognised": [_row(decision_source="加仓")],
            "non_mapping": [None, "x", 1],
            "mixed": [
                _row(decision_source="model"),
                _row(decision_source=None, reasoning=av.SOURCE_UPGRADE_MARK),
                _row(decision_source="加仓"),
            ],
            "duplicates": [
                _row(decision_source="model"),
                _row(decision_source="model"),
                _row(decision_source=None),
                _row(decision_source=None),
            ],
        }
        for label, rows in cases.items():
            with self.subTest(case=label):
                groups = av.source_groups(rows)
                self.assertEqual(
                    sum(len(items) for _, items in groups), len(rows)
                )
                names = [name for name, _ in groups]
                self.assertTrue(all(items for _, items in groups))
                self.assertEqual(len(names), len(set(names)))
                self.assertTrue(all(name in av.SOURCE_ORDER for name in names))

    def test_group_order_follows_source_order(self):
        rows = [
            _row(decision_source="加仓"),
            _row(decision_source=None, reasoning="普通"),
            _row(decision_source="rule_floor"),
            _row(decision_source=None, reasoning=av.SOURCE_UPGRADE_MARK),
            _row(decision_source="model"),
            _row(decision_source="rule_upgrade"),
        ]
        groups = av.source_groups(rows)
        self.assertEqual([name for name, _ in groups], list(av.SOURCE_ORDER))
        self.assertEqual([len(items) for _, items in groups], [1] * 6)

        # 空组跳过，但剩余组仍按 SOURCE_ORDER 的固定顺序输出。
        partial = av.source_groups(
            [
                _row(decision_source=None, reasoning="普通"),
                _row(decision_source="rule_floor"),
            ]
        )
        self.assertEqual(
            [name for name, _ in partial],
            [av.SOURCE_RULE_FLOOR, av.SOURCE_INFERRED_MODEL],
        )

    def test_column_value_wins_over_reasoning_mark(self):
        for value, expected in (
            ("model", av.SOURCE_MODEL),
            (" Model ", av.SOURCE_MODEL),
            ("RULE_UPGRADE", av.SOURCE_RULE_UPGRADE),
            ("rule_floor", av.SOURCE_RULE_FLOOR),
        ):
            with self.subTest(value=value):
                row = _row(
                    decision_source=value,
                    reasoning="前面" + av.SOURCE_UPGRADE_MARK + "后面",
                )
                self.assertEqual(av.normalise_source(row), expected)

    def test_analyse_by_source_uses_per_row_judgement(self):
        rows = [
            {
                "day": "2026-01-05",
                "stock_code": "A",
                "action": "买入",
                "decision_source": "model",
            },
            {
                "day": "2026-01-05",
                "stock_code": "B",
                "action": "买入",
                "decision_source": None,
                "reasoning": "模型原判",
            },
            {
                "day": "2026-01-05",
                "stock_code": "C",
                "action": "买入",
                "decision_source": None,
                "reasoning": av.SOURCE_UPGRADE_MARK,
            },
            {
                "day": "2026-01-05",
                "stock_code": "D",
                "action": "买入",
                "decision_source": "加仓",
                "reasoning": av.SOURCE_UPGRADE_MARK,
            },
        ]
        payload = av.analyse(
            rows,
            lambda code: None,
            horizons=(1,),
            benchmark="",
            by_source=True,
        )
        buckets = payload["sources"]["buckets"]
        self.assertEqual(
            [(bucket["source"], bucket["n"]) for bucket in buckets],
            [
                (av.SOURCE_MODEL, 1),
                (av.SOURCE_INFERRED_UPGRADE, 1),
                (av.SOURCE_INFERRED_MODEL, 1),
                (av.SOURCE_UNKNOWN, 1),
            ],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in buckets), payload["rows"]
        )


if __name__ == "__main__":
    unittest.main()
