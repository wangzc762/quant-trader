"""``backend/scripts/score_cache_prune.py`` 的单测：全程不连 Mongo。

脚本把所有会碰库的入口都收敛成了模块级函数（``load_namespaces`` /
``delete_namespace`` / ``default_namespace`` / ``data_fingerprint`` /
``default_collection``），这里统一用 ``mock.patch.object`` 换成假数据，断言的是
「三态判定 / 报告 / 删除边界 / 退出码」这一层；真实 Mongo 查询由手工运行覆盖。
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from backend.scripts import score_cache_prune as prune

# 当前默认命名空间与数据指纹（形状与 score_cache.default_namespace() 一致）。
CURRENT_NS = "daily_bars_frozen:ba71fdf25724:bo1:700385-2026-11-06"
CURRENT_FP = "700385-2026-11-06"
# 另一份数据算出来的键：指纹段与当前数据不一致。
STALE_NS = "daily_bars_frozen:ba71fdf25724:bo1:650000-2026-09-30"
STALE_FP = "650000-2026-09-30"
# 加指纹段之前写下的老键：名字里没有第 4 段。
OLD_NS = "daily_bars_frozen:ba71fdf25724:bo1"
# 指纹恰好等于当前、但名字不同的键：不能证明作废，按 unknown 处理。
RELABELED_NS = CURRENT_NS + ":shadow"


def _rows(*items) -> list[dict]:
    """``(namespace, count, fingerprint)`` 三元组 → ``load_namespaces`` 的返回形状。"""
    return [{"namespace": namespace, "count": count, "fingerprint": fingerprint}
            for namespace, count, fingerprint in items]


def _run_cli(argv) -> tuple[int, str, str]:
    """跑一次 ``main`` 并捕获 stdout/stderr；SystemExit 泄漏视为失败。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = prune.main(list(argv))
        except SystemExit as exc:  # pragma: no cover - main 不该漏出来
            raise AssertionError(f"main 漏出了 SystemExit({exc.code})") from exc
    return rc, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def _cli_env(load_returns, *, delete_returns=None, ns=CURRENT_NS,
             fp=CURRENT_FP, collection="score_cache"):
    """换掉 ``main`` 的全部外部边界。

    ``load_returns`` 是 ``load_namespaces`` 每次调用的返回值列表（删除模式会调
    两次：删除前 + 删除后）。``delete_returns`` 为 None 时删除被调用就抛
    AssertionError —— dry-run 测试用这种「自爆」证明一次都没删。
    """
    loader = mock.Mock(side_effect=list(load_returns))
    if delete_returns is None:
        deleter = mock.Mock(side_effect=AssertionError("本次调用不该删除任何文档"))
    else:
        values = (delete_returns if isinstance(delete_returns, list)
                  else [delete_returns])
        deleter = mock.Mock(side_effect=values)
    with contextlib.ExitStack() as stack:
        for patch in (
            mock.patch.object(prune, "default_namespace", lambda: ns),
            mock.patch.object(prune, "data_fingerprint", lambda: fp),
            mock.patch.object(prune, "default_collection", lambda: collection),
            mock.patch.object(prune, "load_namespaces", loader),
            mock.patch.object(prune, "delete_namespace", deleter),
        ):
            stack.enter_context(patch)
        yield loader, deleter


class ScoreCachePruneStateTest(unittest.TestCase):
    """三态判定：current / stale / unknown 的边界。"""

    def test_current_wins_even_when_sample_fingerprint_is_stale(self):
        # 同一命名空间被两个版本写过时绝不能进删除候选：名字优先。
        self.assertEqual(
            prune.classify_namespace(CURRENT_NS, CURRENT_NS, CURRENT_FP, STALE_FP),
            prune.STATE_CURRENT)

    def test_current_wins_even_when_current_fingerprint_unavailable(self):
        self.assertEqual(
            prune.classify_namespace(CURRENT_NS, CURRENT_NS, "", STALE_FP),
            prune.STATE_CURRENT)

    def test_stale_when_document_sample_differs_from_current(self):
        self.assertEqual(
            prune.classify_namespace(STALE_NS, CURRENT_NS, CURRENT_FP, STALE_FP),
            prune.STATE_STALE)

    def test_stale_when_only_name_segment_differs(self):
        # 文档里没有 fingerprint 字段时，名字里的指纹段就是证据。
        self.assertEqual(
            prune.classify_namespace(STALE_NS, CURRENT_NS, CURRENT_FP, ""),
            prune.STATE_STALE)

    def test_stale_when_only_document_sample_differs(self):
        # 老键没有指纹段，但样本字段带着另一份数据的指纹。
        self.assertEqual(
            prune.classify_namespace(OLD_NS, CURRENT_NS, CURRENT_FP,
                                     "123456-2026-01-02"),
            prune.STATE_STALE)

    def test_unknown_when_no_fingerprint_at_all(self):
        self.assertEqual(
            prune.classify_namespace(OLD_NS, CURRENT_NS, CURRENT_FP, ""),
            prune.STATE_UNKNOWN)

    def test_unknown_when_current_fingerprint_unavailable(self):
        self.assertEqual(
            prune.classify_namespace(STALE_NS, CURRENT_NS, "", STALE_FP),
            prune.STATE_UNKNOWN)
        self.assertEqual(
            prune.classify_namespace(OLD_NS, CURRENT_NS, "", ""),
            prune.STATE_UNKNOWN)

    def test_unknown_when_fingerprint_matches_but_name_differs(self):
        # 同一份数据换个 extra 标签：能证明「不是当前键」，但不能证明作废。
        self.assertEqual(
            prune.classify_namespace(RELABELED_NS, CURRENT_NS, CURRENT_FP, ""),
            prune.STATE_UNKNOWN)

    def test_unknown_when_bars_collection_differs(self):
        # 线上集合的缓存服务的是另一个回测口径：指纹当然不同，但绝不是「这批数据过期」。
        live_ns = "daily_bars:ba71fdf25724:bo1:703521-2026-11-19"
        self.assertEqual(
            prune.classify_namespace(live_ns, CURRENT_NS, CURRENT_FP, "703521-2026-11-19"),
            prune.STATE_UNKNOWN)

    def test_unknown_when_bars_mode_differs(self):
        # bo0（联网）与 bo1（离线）取到的分不是一回事，同样交给人工。
        online_ns = "daily_bars_frozen:ba71fdf25724:bo0:650000-2026-09-30"
        self.assertEqual(
            prune.classify_namespace(online_ns, CURRENT_NS, CURRENT_FP, STALE_FP),
            prune.STATE_UNKNOWN)

    def test_namespace_prefix_shapes(self):
        self.assertEqual(prune.namespace_prefix(CURRENT_NS),
                         "daily_bars_frozen:ba71fdf25724:bo1")
        self.assertEqual(prune.namespace_prefix(RELABELED_NS),
                         "daily_bars_frozen:ba71fdf25724:bo1")
        # 形状对不上的显式命名空间：整个名字当前缀，于是永远匹配不上当前配置。
        self.assertEqual(prune.namespace_prefix("my-experiment"), "my-experiment")
        self.assertEqual(prune.namespace_prefix("a:b:not-a-mode"), "a:b:not-a-mode")

    def test_fingerprint_from_name_shapes(self):
        self.assertEqual(prune.fingerprint_from_name(CURRENT_NS), CURRENT_FP)
        self.assertEqual(prune.fingerprint_from_name(OLD_NS), "")
        self.assertEqual(prune.fingerprint_from_name("a:b:bo1:not-a-fingerprint"), "")
        self.assertEqual(
            prune.fingerprint_from_name("a:b:bo1:700385-2026-11-06:extra"), CURRENT_FP)

    def test_fingerprint_evidence_dedupes(self):
        self.assertEqual(prune.fingerprint_evidence(OLD_NS), [])
        self.assertEqual(prune.fingerprint_evidence(CURRENT_NS, CURRENT_FP),
                         [CURRENT_FP])


class ScoreCachePruneReportTest(unittest.TestCase):
    """报告组装：字段顺序、排序、汇总。"""

    def test_build_report_orders_and_labels_rows(self):
        report = prune.build_report(
            _rows((OLD_NS, 5, ""), (STALE_NS, 20, STALE_FP), (CURRENT_NS, 100, "")),
            CURRENT_NS, CURRENT_FP)
        self.assertEqual([row["namespace"] for row in report],
                         [CURRENT_NS, STALE_NS, OLD_NS])
        self.assertEqual([row["state"] for row in report],
                         [prune.STATE_CURRENT, prune.STATE_STALE, prune.STATE_UNKNOWN])
        for row in report:
            self.assertEqual(list(row),
                             ["namespace", "count", "fingerprint", "state"])
        # 指纹列：文档字段优先，没有就退回名字里的段。
        self.assertEqual([row["fingerprint"] for row in report],
                         [CURRENT_FP, STALE_FP, ""])

    def test_build_report_sanitizes_counts_and_skips_dirty_rows(self):
        report = prune.build_report(
            [None,
             {"namespace": "   ", "count": 1},
             {"namespace": STALE_NS, "count": None},
             {"namespace": STALE_NS + ":x", "count": "42"},
             {"namespace": STALE_NS + ":y", "count": -3}],
            CURRENT_NS, CURRENT_FP)
        counts = sorted(row["count"] for row in report)
        self.assertEqual(counts, [0, 0, 42])
        self.assertTrue(all(row["namespace"] for row in report))

    def test_build_report_tie_breaks_by_namespace(self):
        report = prune.build_report(
            _rows((STALE_NS + ":b", 10, STALE_FP), (STALE_NS + ":a", 10, STALE_FP)),
            CURRENT_NS, CURRENT_FP)
        self.assertEqual([row["namespace"] for row in report],
                         [STALE_NS + ":a", STALE_NS + ":b"])

    def test_summarize_counts_only_stale_as_prunable(self):
        report = prune.build_report(
            _rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP), (OLD_NS, 5, "")),
            CURRENT_NS, CURRENT_FP)
        self.assertEqual(prune.summarize(report),
                         {"namespaces": 3, "documents": 125,
                          "prunable_namespaces": 1, "prunable_documents": 20})
        self.assertEqual(prune.summarize([]),
                         {"namespaces": 0, "documents": 0,
                          "prunable_namespaces": 0, "prunable_documents": 0})


class ScoreCachePruneDryRunTest(unittest.TestCase):
    """默认 dry-run：数字正确、绝不写库。"""

    def _before(self):
        return _rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP), (OLD_NS, 5, ""))

    def test_json_summary_is_correct_and_deleted_is_absent(self):
        with _cli_env([self._before()]) as (loader, deleter):
            rc, out, err = _run_cli(["--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(list(payload),
                         ["collection", "current_namespace", "data_fingerprint",
                          "namespaces", "summary"])
        self.assertEqual(payload["collection"], "score_cache")
        self.assertEqual(payload["current_namespace"], CURRENT_NS)
        self.assertEqual(payload["data_fingerprint"], CURRENT_FP)
        self.assertEqual(payload["summary"],
                         {"namespaces": 3, "documents": 125,
                          "prunable_namespaces": 1, "prunable_documents": 20})
        self.assertEqual(list(payload["namespaces"][0]),
                         ["namespace", "count", "fingerprint", "state"])
        self.assertNotIn("deleted", payload)
        deleter.assert_not_called()
        loader.assert_called_once_with("score_cache")

    def test_text_output_has_summary_and_dry_run_banner(self):
        with _cli_env([self._before()]) as (loader, deleter):
            rc, out, err = _run_cli([])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("合计 3 个命名空间 / 125 份文档；可清理 1 个（20 份文档）", out)
        self.assertIn("dry-run：未删除任何文档", out)
        self.assertNotIn("删除 1 个命名空间", out)
        deleter.assert_not_called()

    def test_collection_option_reaches_loader_and_payload(self):
        with _cli_env([self._before()], collection="other_cache") as (loader, deleter):
            rc, out, _err = _run_cli(["--collection", "other_cache", "--json"])
        self.assertEqual(rc, 0)
        loader.assert_called_once_with("other_cache")
        self.assertEqual(json.loads(out)["collection"], "other_cache")
        deleter.assert_not_called()

    def test_missing_current_fingerprint_degrades_to_unknown(self):
        with _cli_env([_rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP))],
                      fp="") as (_loader, deleter):
            rc, out, _err = _run_cli(["--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual([row["state"] for row in payload["namespaces"]],
                         [prune.STATE_CURRENT, prune.STATE_UNKNOWN])
        self.assertEqual(payload["summary"]["prunable_namespaces"], 0)
        self.assertEqual(payload["summary"]["prunable_documents"], 0)
        deleter.assert_not_called()


class ScoreCachePruneDeleteTest(unittest.TestCase):
    """``--delete-stale``：只删 stale，current 与 unknown 永不删。"""

    def test_delete_only_stale_and_reports_actual_counts(self):
        before = _rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP))
        after = _rows((CURRENT_NS, 100, ""))
        # Mongo 报告删了 7 条（与扫描时的 20 不一致时，以实际返回为准）。
        with _cli_env([before, after], delete_returns=7) as (loader, deleter):
            rc, out, err = _run_cli(["--delete-stale", "--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        deleter.assert_called_once_with("score_cache", STALE_NS)
        self.assertEqual(payload["deleted"], {"namespaces": 1, "documents": 7})
        self.assertEqual(list(payload)[-1], "deleted")
        # namespaces/summary 描述删除前快照。
        self.assertEqual(payload["summary"]["documents"], 120)
        self.assertEqual(len(payload["namespaces"]), 2)
        self.assertEqual(loader.call_count, 2)

    def test_delete_never_touches_unknown_and_exits_three(self):
        before = _rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP), (OLD_NS, 5, ""))
        after = _rows((CURRENT_NS, 100, ""), (OLD_NS, 5, ""))
        with _cli_env([before, after], delete_returns=20) as (_loader, deleter):
            rc, out, err = _run_cli(["--delete-stale", "--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 3)
        deleter.assert_called_once_with("score_cache", STALE_NS)
        self.assertEqual(payload["deleted"], {"namespaces": 1, "documents": 20})
        self.assertIn("提示：", err)
        self.assertIn("未知", err)

    def test_delete_with_nothing_stale_is_a_noop_but_unknown_still_exits_three(self):
        before = _rows((CURRENT_NS, 100, ""), (OLD_NS, 5, ""))
        with _cli_env([before]) as (loader, deleter):
            rc, out, _err = _run_cli(["--delete-stale", "--json"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out)["deleted"],
                         {"namespaces": 0, "documents": 0})
        deleter.assert_not_called()
        self.assertEqual(loader.call_count, 1)  # 没删东西就不做删除后复查

    def test_text_delete_prints_deleted_and_rescan_lines(self):
        before = _rows((CURRENT_NS, 100, ""), (STALE_NS, 20, STALE_FP))
        after = _rows((CURRENT_NS, 100, ""))
        with _cli_env([before, after], delete_returns=20) as (_loader, deleter):
            rc, out, err = _run_cli(["--delete-stale"])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("删除 1 个命名空间 / 20 份文档", out)
        self.assertIn("删除后：合计 1 个命名空间 / 100 份文档", out)
        self.assertNotIn("提示：", out)
        deleter.assert_called_once_with("score_cache", STALE_NS)

    def test_text_delete_with_unknown_prints_hint(self):
        before = _rows((CURRENT_NS, 100, ""), (OLD_NS, 5, ""))
        with _cli_env([before]) as (_loader, deleter):
            rc, out, _err = _run_cli(["--delete-stale"])
        self.assertEqual(rc, 3)
        self.assertIn("没有可清理的「陈旧」命名空间", out)
        self.assertIn("提示：仍有 1 个「未知」命名空间未删除", out)
        deleter.assert_not_called()


class ScoreCachePruneExitCodeTest(unittest.TestCase):
    """rc 约定：0 / 3 / 2 / 1。"""

    def test_dry_run_ignores_unknown_and_returns_zero(self):
        rows = _rows((CURRENT_NS, 1, ""), (OLD_NS, 2, ""))
        with _cli_env([rows]) as (_loader, deleter):
            rc, _out, _err = _run_cli([])
        self.assertEqual(rc, 0)
        deleter.assert_not_called()

    def test_unknown_option_is_two(self):
        rc, out, err = _run_cli(["--no-such-option"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("unrecognized arguments", err)

    def test_empty_collection_value_is_two(self):
        rc, _out, err = _run_cli(["--collection", ""])
        self.assertEqual(rc, 2)
        self.assertTrue(err.startswith("错误："))
        self.assertIn("不能为空", err)

    def test_illegal_collection_value_is_two(self):
        rc, _out, err = _run_cli(["--collection", "bad$name"])
        self.assertEqual(rc, 2)
        self.assertTrue(err.startswith("错误："))
        self.assertIn("取值非法", err)

    def test_system_collection_is_two(self):
        rc, _out, err = _run_cli(["--collection", "system.profile"])
        self.assertEqual(rc, 2)
        self.assertTrue(err.startswith("错误："))
        self.assertIn("system.*", err)

    def test_loader_failure_is_one_and_stderr_starts_with_error(self):
        with _cli_env([]) as (loader, deleter):
            loader.side_effect = RuntimeError("Mongo 不可用")
            rc, out, err = _run_cli([])
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("错误："))
        self.assertIn("RuntimeError: Mongo 不可用", err)
        deleter.assert_not_called()

    def test_delete_failure_is_one(self):
        before = _rows((CURRENT_NS, 1, ""), (STALE_NS, 2, STALE_FP))
        with _cli_env([before]) as (_loader, deleter):
            deleter.side_effect = RuntimeError("写失败")
            rc, _out, err = _run_cli(["--delete-stale"])
        self.assertEqual(rc, 1)
        self.assertTrue(err.startswith("错误："))
        self.assertIn("写失败", err)

    def test_help_is_zero(self):
        rc, out, err = _run_cli(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("usage:", out)
        self.assertIn("--delete-stale", out)
        self.assertEqual(err, "")


class ScoreCachePruneWidthTest(unittest.TestCase):
    """文本输出每行 ≤100 显示列（中文按 2 列）。"""

    def test_display_width_counts_cjk_as_two(self):
        self.assertEqual(prune.display_width("abc"), 3)
        self.assertEqual(prune.display_width("中文"), 4)
        self.assertEqual(prune.display_width(""), 0)

    def test_clip_line_truncates_with_ellipsis(self):
        self.assertEqual(prune.clip_line("abc"), "abc")
        clipped = prune.clip_line("中" * 60)
        self.assertTrue(clipped.endswith("…"))
        self.assertLessEqual(prune.display_width(clipped), prune.MAX_WIDTH)

    def test_every_report_line_fits_in_100_columns(self):
        # 前缀与当前一致、只是数据版本不同 —— 这样它才是「陈旧」而不是「未知」。
        long_ns = "daily_bars_frozen:ba71fdf25724:bo1:" + STALE_FP + ":" + "n" * 90
        rows = _rows((CURRENT_NS, 100, ""), (long_ns, 1234567, STALE_FP))
        with _cli_env([rows]) as (_loader, deleter):
            rc, out, _err = _run_cli([])
        self.assertEqual(rc, 0)
        deleter.assert_not_called()
        lines = out.splitlines()
        self.assertTrue(lines)
        widths = [prune.display_width(line) for line in lines]
        self.assertLessEqual(max(widths), prune.MAX_WIDTH)
        self.assertTrue(any(line.endswith("…") for line in lines))
        self.assertIn("陈旧", out)


class ScoreCachePruneLegacyTest(unittest.TestCase):
    """``--include-legacy``：当前命名空间的严格段级前缀才算死数据。"""

    def test_is_legacy_prefix_shapes(self):
        self.assertTrue(prune.is_legacy_prefix(
            "daily_bars_frozen:ba71fdf25724", CURRENT_NS))
        self.assertTrue(prune.is_legacy_prefix(OLD_NS, CURRENT_NS))
        # 自己不是自己的前缀；换个集合的键也不是。
        self.assertFalse(prune.is_legacy_prefix(CURRENT_NS, CURRENT_NS))
        self.assertFalse(prune.is_legacy_prefix(
            "daily_bars:ba71fdf25724:bo1", CURRENT_NS))
        self.assertFalse(prune.is_legacy_prefix("r19_fresh_a", CURRENT_NS))

    def test_legacy_is_unknown_by_default(self):
        legacy = "daily_bars_frozen:ba71fdf25724"
        self.assertEqual(
            prune.classify_namespace(legacy, CURRENT_NS, CURRENT_FP, ""),
            prune.STATE_UNKNOWN)

    def test_legacy_becomes_stale_when_enabled(self):
        legacy = "daily_bars_frozen:ba71fdf25724"
        self.assertEqual(
            prune.classify_namespace(legacy, CURRENT_NS, CURRENT_FP, "",
                                     include_legacy=True),
            prune.STATE_STALE)
        self.assertEqual(
            prune.classify_namespace(OLD_NS, CURRENT_NS, CURRENT_FP, "",
                                     include_legacy=True),
            prune.STATE_STALE)

    def test_legacy_flag_never_touches_current_or_other_collections(self):
        self.assertEqual(
            prune.classify_namespace(CURRENT_NS, CURRENT_NS, CURRENT_FP,
                                     "", include_legacy=True),
            prune.STATE_CURRENT)
        self.assertEqual(
            prune.classify_namespace("daily_bars:ba71fdf25724:bo1", CURRENT_NS,
                                     CURRENT_FP, "", include_legacy=True),
            prune.STATE_UNKNOWN)

    def test_cli_counts_legacy_only_with_flag(self):
        legacy = "daily_bars_frozen:ba71fdf25724"
        rows = _rows((CURRENT_NS, 10, ""), (legacy, 500, ""),
                     ("r19_fresh_a", 7, ""))
        with _cli_env([rows]):
            rc, out, _err = _run_cli([])
        self.assertEqual(rc, 0)
        self.assertIn("可清理 0 个", out)
        with _cli_env([rows]):
            rc, out, _err = _run_cli(["--include-legacy"])
        self.assertEqual(rc, 0)
        self.assertIn("可清理 1 个（500 份文档）", out)

    def test_delete_legacy_requires_both_flags(self):
        legacy = "daily_bars_frozen:ba71fdf25724"
        rows = _rows((CURRENT_NS, 10, ""), (legacy, 500, ""))
        with _cli_env([rows], delete_returns=[500]) as (_loader, deleter):
            rc, _out, _err = _run_cli(["--delete-stale", "--include-legacy"])
        self.assertEqual(rc, 0)
        deleter.assert_called_once_with("score_cache", legacy)

    def test_delete_without_include_legacy_skips_it(self):
        legacy = "daily_bars_frozen:ba71fdf25724"
        rows = _rows((CURRENT_NS, 10, ""), (legacy, 500, ""))
        with _cli_env([rows]) as (_loader, deleter):
            rc, _out, _err = _run_cli(["--delete-stale"])
        deleter.assert_not_called()
        # 还有 unknown（这个老键），所以 rc 是 3。
        self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()
