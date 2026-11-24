"""``backend/scripts/audit_production.py`` 分数稳定性一节的单测。

全部离线：产物一律用 :mod:`tempfile` 现造，**不碰**仓库里的 ``data/``
——那一份是二十分钟回放的真实产物，可能不存在、也可能随时被重跑覆盖；
单测要的是「给定字节 → 给定读数」。

这一节的三条硬规矩，用例逐条钉住：

1. 读不到（文件不在 / 读不动 / JSON 坏 / ``ladders`` 不是列表）**不抛不打印**，
   整块退化成 ``available=False`` 的中性形状；
2. 不可用时文本报表**逐字节不变**（``format_report`` 只在 ``line`` 非空时追加），
   ``--json`` 里则如实多一个 ``"stability"`` 键（键在 = 这一节查过了）；
3. 这一节永远不进 ``warnings``、不动退出码。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from backend.scripts import audit_production as m

#: 不可用时的完整形状：任何一条降级路径都必须**正好**是这个 dict。
_UNAVAILABLE = {"available": False, "line": "",
                "ladders": [], "half_life": None}


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _ladder(lag, rho, days=20):
    """一条与 ``score_stability.py`` 产物同形的 ladder 条目（多带几个键）。"""
    item = {"lag": lag, "days": days, "usable": days, "rho_mean": rho,
            "rho_median": rho, "top_overlap_mean": 1.15}
    return item


def _payload(ladders, **params):
    """一整份多档产物：``params`` / ``rows`` / ``ladders`` 三键。"""
    base = {"end": "2026-11-24", "window": 20, "lags": [1, 2, 3, 5, 10, 20]}
    base.update(params)
    return {"params": base, "rows": [], "ladders": ladders}


def _green_kwargs():
    """一份全绿的 ``build_report`` 入参（与既有夹具同形，但自足）。"""
    today = date.today()
    return dict(
        screening_docs=[{
            "date": today.isoformat(),
            "summary": {"regime": "进攻"},
            "candidates": [{"code": "600000", "name": "测试600000",
                            "price": 10.0, "qbot_strategy_score": 0.80,
                            "instrument_type": "stock"}],
        }],
        bars_newest=today.isoformat(),
        bars_codes=["600000", "000001"],
        account={"total_investment": 10000.0, "available_cash": 5000.0,
                 "total_current_value": 5000.0},
        holdings=[{"code": "600000", "current_amount": 5000.0}],
        regime={"regime": "进攻", "allow_buy": True, "close": 4000.0,
                "ma20": 3900.0, "ma60": 3800.0, "drawdown_pct": 2.5},
        today=today,
        budget=2000.0,
    )


def _bare_report():
    """``format_report`` 的最小可渲染 report（不带 stability 键）。"""
    return {"bars": {}, "screening": {"days": 0, "per_day": []},
            "account": {}, "regime": {}, "budget": 0.0, "warnings": []}


@contextlib.contextmanager
def _stubbed():
    """把 ``main`` 的取数函数与两条旁路模块全部打桩；一条也不连库。

    与 ``test_audit_production._stubbed`` 同形，但只带本文件要用的那几个 ——
    这份用例不 import 另一个测试模块，单独跑也能过。
    """
    today = date.today().isoformat()
    shadow = mock.Mock()
    shadow.DEFAULT_WINDOWS = (20,)
    shadow._compute = mock.Mock(return_value={
        "days": 20, "basket_mean": 1.0, "strategy_ret": 4.0,
        "excess": 3.0, "invest": 0.65})
    mysql_db = mock.Mock()
    mysql_db.get_daily_equity = mock.Mock(return_value=[])
    modules = {"backend.scripts.shadow_benchmark": shadow,
               "backend.mysql_db": mysql_db}
    shim = mock.Mock()
    shim.import_module = mock.Mock(side_effect=lambda name: modules[name])
    account = {"total_investment": 10000.0, "available_cash": 5000.0,
               "total_current_value": 0.0}
    with mock.patch.multiple(
            m,
            load_screening_docs=mock.Mock(return_value=[]),
            load_bars_state=mock.Mock(return_value=(today, 1)),
            load_account_state=mock.Mock(return_value=(account, [])),
            load_regime=mock.Mock(return_value={"regime": "进攻"}),
            summarize_staleness=mock.Mock(return_value=None),
            load_track_state=mock.Mock(return_value=None),
            load_pairs=mock.Mock(return_value=([], None)),
            load_signal_rows=mock.Mock(return_value=None),
    ), mock.patch.object(m, "importlib", shim, create=True):
        yield


def _run(argv):
    """跑 ``main``，收走 stdout/stderr，返回 ``(rc, out, err)``。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _ArtifactCase(unittest.TestCase):
    """每个用例一个临时目录；``self.write()`` 把产物写进去并返回路径。"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name)

    def write(self, payload=None, *, raw=None):
        path = self.tmp / "score_stability_latest.json"
        if raw is None:
            text = json.dumps(payload, ensure_ascii=False)
        else:
            text = raw
        path.write_text(text, encoding="utf-8")
        return path


# ── 不可用：四条降级路径 ───────────────────────────────────────────────────

class StabilityUnavailableTest(_ArtifactCase):
    def test_missing_file_is_unavailable(self):
        summary = m.stability_summary(self.tmp / "nope.json")
        self.assertEqual(summary, _UNAVAILABLE)

    def test_unreadable_path_is_unavailable(self):
        # 目录：open() 会抛 IsADirectoryError（Windows 上是 PermissionError）。
        self.assertEqual(m.stability_summary(self.tmp), _UNAVAILABLE)

    def test_bad_json_is_unavailable(self):
        for raw in ("", "{", "not json", '{"ladders": [}'):
            with self.subTest(raw=raw):
                self.assertEqual(
                    m.stability_summary(self.write(raw=raw)), _UNAVAILABLE)

    def test_payload_that_is_not_an_object_is_unavailable(self):
        for raw in ("[]", "3", '"ladders"', "null"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    m.stability_summary(self.write(raw=raw)), _UNAVAILABLE)

    def test_ladders_not_a_list_is_unavailable(self):
        for value in ("nope", {"1": {"lag": 1}}, 3, None):
            with self.subTest(value=value):
                summary = m.stability_summary(
                    self.write(_payload(value)))
                self.assertEqual(summary, _UNAVAILABLE)

    def test_payload_without_ladders_is_unavailable(self):
        summary = m.stability_summary(self.write({"params": {}, "rows": []}))
        self.assertEqual(summary, _UNAVAILABLE)

    def test_unavailable_never_raises_or_prints(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            self.assertEqual(m.stability_summary(None), _UNAVAILABLE)
            self.assertEqual(m.stability_line(self.tmp / "nope.json"), "")
        self.assertEqual(out.getvalue(), "")


# ── 汇总形状：排序、去重、脏条目 ───────────────────────────────────────────

class StabilitySummaryTest(_ArtifactCase):
    def test_ladders_are_sorted_and_trimmed_to_three_fields(self):
        path = self.write(_payload([
            _ladder(10, 0.10), _ladder(1, 0.608), _ladder(5, 0.171)]))
        summary = m.stability_summary(path)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["ladders"], [
            {"lag": 1, "days": 20, "rho_mean": 0.608},
            {"lag": 5, "days": 20, "rho_mean": 0.171},
            {"lag": 10, "days": 20, "rho_mean": 0.10},
        ])
        # 半衰期取第一个跌破 0.5 的 lag，不是「第一个 lag」。
        self.assertEqual(summary["half_life"], 5)

    def test_duplicate_lag_keeps_the_last_one(self):
        path = self.write(_payload([
            _ladder(2, 0.90), _ladder(1, 0.61), _ladder(2, 0.20)]))
        ladders = m.stability_summary(path)["ladders"]
        self.assertEqual([item["lag"] for item in ladders], [1, 2])
        self.assertEqual(ladders[1]["rho_mean"], 0.20)   # 后者胜

    def test_lag_must_be_a_positive_integer(self):
        path = self.write(_payload([
            _ladder(1, 0.61),
            _ladder(0, 0.70),          # 0 不是「正」整数
            _ladder(-2, 0.70),
            _ladder("2", 0.70),        # 字符串：坏数据
            _ladder(2.5, 0.70),        # 小数：不认
            _ladder(None, 0.70),
            {"lag": True, "days": 20, "rho_mean": 0.70},   # bool 不是 lag
        ]))
        ladders = m.stability_summary(path)["ladders"]
        self.assertEqual([item["lag"] for item in ladders], [1])
        # 整值 float（JSON 里很常见）按整数认。
        self.assertEqual(
            m.stability_summary(self.write(_payload([_ladder(3.0, 0.4)])))
            ["ladders"][0]["lag"], 3)

    def test_rho_mean_must_be_finite(self):
        # NaN / Infinity 只能手写进 JSON（score_stability 用 allow_nan=False）。
        path = self.write(raw=json.dumps({"ladders": [
            {"lag": 1, "days": 20, "rho_mean": 0.61},
        ]}).replace("0.61", "NaN"))
        self.assertEqual(m.stability_summary(path)["ladders"], [])

        path = self.write(raw=json.dumps({"ladders": [
            {"lag": 1, "days": 20, "rho_mean": 0.61},
        ]}).replace("0.61", "Infinity"))
        self.assertEqual(m.stability_summary(path)["ladders"], [])

        path = self.write(_payload([
            _ladder(1, None), _ladder(2, "0.7"), _ladder(3, True),
            _ladder(4, 0.55)]))
        ladders = m.stability_summary(path)["ladders"]
        self.assertEqual([item["lag"] for item in ladders], [4])

    def test_missing_days_is_none_and_rendered_as_question_mark(self):
        path = self.write(_payload([{"lag": 1, "rho_mean": 0.61}]))
        summary = m.stability_summary(path)
        self.assertEqual(summary["ladders"],
                         [{"lag": 1, "days": None, "rho_mean": 0.61}])
        self.assertIn("（? 天）", summary["line"])

    def test_half_life_none_when_no_lag_is_below_the_threshold(self):
        path = self.write(_payload([
            _ladder(1, 0.90), _ladder(2, 0.70), _ladder(3, 0.50)]))
        summary = m.stability_summary(path)
        # 0.50 不满足「严格小于」：门槛上不算跌破。
        self.assertIsNone(summary["half_life"])
        self.assertIn("半衰期未测出", summary["line"])

    def test_half_life_is_the_first_lag_below_the_threshold(self):
        path = self.write(_payload([
            _ladder(1, 0.61), _ladder(2, 0.49), _ladder(5, 0.17)]))
        self.assertEqual(m.stability_summary(path)["half_life"], 2)

    def test_empty_ladders_is_available_but_lines_is_empty(self):
        # 文件确实在、形状也对 —— 只是没有一条能读的档位。这两件事分开说：
        # available 说的是「产物在不在」，line 说的是「有没有话要说」。
        summary = m.stability_summary(self.write(_payload([])))
        self.assertEqual(summary, {"available": True, "line": "",
                                   "ladders": [], "half_life": None})

    def test_default_path_is_the_documented_relative_path(self):
        self.assertEqual(m.STABILITY_DEFAULT_PATH,
                         Path("data/score_stability_latest.json"))
        # 不传参 == 显式传这个常量（仓库里没有产物时两者都是不可用）。
        self.assertEqual(m.stability_summary(),
                         m.stability_summary(m.STABILITY_DEFAULT_PATH))


# ── 那一行：文案、截断、半衰期 ─────────────────────────────────────────────

class StabilityLineTest(_ArtifactCase):
    def test_exact_text(self):
        path = self.write(_payload([
            _ladder(5, 0.171), _ladder(1, 0.608), _ladder(2, 0.517),
            _ladder(3, 0.49)]))
        self.assertEqual(
            m.stability_line(path),
            "分数稳定性：lag1 ρ=0.61（20 天）、lag2 ρ=0.52（20 天）、"
            "lag3 ρ=0.49（20 天）；半衰期约 3 个交易日")

    def test_only_the_first_three_lags_are_listed(self):
        path = self.write(_payload([
            _ladder(1, 0.61), _ladder(2, 0.51), _ladder(3, 0.41),
            _ladder(20, 0.05)]))
        line = m.stability_line(path)
        self.assertIn("lag3", line)
        self.assertNotIn("lag20", line)

    def test_half_life_missing_text(self):
        path = self.write(_payload([_ladder(1, 0.61), _ladder(2, 0.55)]))
        self.assertTrue(m.stability_line(path).endswith("；半衰期未测出"))

    def test_days_missing_writes_question_mark(self):
        path = self.write(_payload([_ladder(1, 0.61, days=None),
                                    _ladder(2, 0.55)]))
        line = m.stability_line(path)
        self.assertIn("lag1 ρ=0.61（? 天）", line)
        self.assertIn("lag2 ρ=0.55（20 天）", line)

    def test_line_is_empty_for_unavailable_artifact(self):
        self.assertEqual(m.stability_line(self.tmp / "nope.json"), "")
        self.assertEqual(m.stability_line(self.write(raw="{")), "")

    def test_line_fits_the_report_width(self):
        path = self.write(_payload([
            _ladder(1, 0.61), _ladder(2, 0.51), _ladder(3, 0.41)]))
        self.assertLessEqual(len(m.stability_line(path)), m.LINE_WIDTH)

    def test_report_mapping_is_rendered_without_touching_the_file(self):
        # ``format_report`` 走这条：只读块里现成的 line，渲染期不读产物。
        self.assertEqual(
            m.stability_line({"stability": {"available": True, "line": "现成的"}}),
            "现成的")
        # 块里只有 ladders（手写夹具）时按同一套口径现渲染。
        line = m.stability_line({"stability": {"available": True,
                                               "ladders": [_ladder(1, 0.42)]}})
        self.assertEqual(line, "分数稳定性：lag1 ρ=0.42（20 天）；半衰期约 1 个交易日")
        self.assertEqual(m.stability_line({"stability": _UNAVAILABLE}), "")
        self.assertEqual(m.stability_line({}), "")


# ── 文本报表：有产物多一行，没有就逐字节不变 ───────────────────────────────

class StabilityFormatReportTest(_ArtifactCase):
    def test_present_artifact_adds_exactly_one_line_at_the_end(self):
        report = _bare_report()
        before = m.format_report(report)
        report["stability"] = m.stability_summary(
            self.write(_payload([_ladder(1, 0.61)])))
        after = m.format_report(report)
        self.assertEqual(after, before + "\n" + report["stability"]["line"])

    def test_unavailable_artifact_keeps_the_output_byte_identical(self):
        report = _bare_report()
        before = m.format_report(report)
        report["stability"] = m.stability_summary(self.tmp / "nope.json")
        self.assertEqual(m.format_report(report), before)

    def test_missing_key_keeps_the_output_byte_identical(self):
        report = _bare_report()
        before = m.format_report(report)
        report["some_future_key"] = {"line": "不该出现"}
        self.assertEqual(m.format_report(report), before)

    def test_hand_written_block_with_ladders_only_is_rendered(self):
        report = _bare_report()
        before = m.format_report(report)
        report["stability"] = {"available": True, "ladders": [_ladder(2, 0.3)]}
        self.assertEqual(m.format_report(report),
                         before + "\n分数稳定性：lag2 ρ=0.30（20 天）；半衰期约 2 个交易日")


# ── build_report：不传不加键，传了（哪怕不可用）也挂在最末尾 ───────────────

class StabilityBuildReportTest(_ArtifactCase):
    def test_no_key_when_not_given(self):
        report = m.build_report(**_green_kwargs())
        self.assertNotIn("stability", report)
        # 既有八键契约：不传新参数时一个键都不许多。
        self.assertEqual(list(report), [
            "bars", "screening", "account", "regime", "budget", "warnings",
            "no_trade_reason", "resume"])

    def test_unavailable_block_is_still_present_and_last(self):
        report = m.build_report(**_green_kwargs(),
                                stability=m.stability_summary(self.tmp / "nope.json"))
        self.assertEqual(list(report)[-1], "stability")
        self.assertEqual(report["stability"], _UNAVAILABLE)

    def test_none_degrades_to_the_unavailable_block(self):
        report = m.build_report(**_green_kwargs(), stability=None)
        self.assertEqual(report["stability"], _UNAVAILABLE)
        self.assertEqual(list(report)[-1], "stability")

    def test_present_artifact_lands_in_the_block_and_does_not_touch_warnings(self):
        baseline = m.build_report(**_green_kwargs())
        summary = m.stability_summary(self.write(_payload([_ladder(1, 0.42)])))
        report = m.build_report(**_green_kwargs(), stability=summary)
        self.assertEqual(report["stability"], summary)
        # 这一节只是旁注：不进 warnings、不动别的读数。
        self.assertEqual(report["warnings"], baseline["warnings"])
        self.assertFalse(any("稳定性" in str(w) for w in report["warnings"]))


# ── CLI：--stability-json 真的被用上，坏路径安静降级 ───────────────────────

class StabilityCliTest(_ArtifactCase):
    def test_json_has_the_unavailable_shape_without_an_artifact(self):
        with _stubbed():
            rc, out, err = _run(["--json", "--no-shadow",
                                 "--stability-json", str(self.tmp / "nope.json")])
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["stability"], _UNAVAILABLE)
        self.assertIs(payload["stability"]["available"], False)

    def test_json_carries_the_line_and_ladders_with_an_artifact(self):
        path = self.write(_payload([_ladder(1, 0.61), _ladder(5, 0.17)]))
        with _stubbed():
            _rc, out, err = _run(["--json", "--no-shadow",
                                  "--stability-json", str(path)])
        self.assertEqual(err, "")
        block = json.loads(out)["stability"]
        self.assertEqual(block["line"],
                         "分数稳定性：lag1 ρ=0.61（20 天）、lag5 ρ=0.17（20 天）；"
                         "半衰期约 5 个交易日")
        self.assertEqual([item["lag"] for item in block["ladders"]], [1, 5])
        self.assertEqual(block["half_life"], 5)

    def test_bad_path_is_byte_identical_to_the_default_path(self):
        # 默认路径也不存在：两条命令的 JSON 必须一模一样（升/降级都安静）。
        with _stubbed():
            rc_default, out_default, err_default = _run(["--json", "--no-shadow"])
        with _stubbed():
            rc_bad, out_bad, err_bad = _run(
                ["--json", "--no-shadow", "--stability-json",
                 str(self.tmp / "nope.json")])
        self.assertEqual((err_default, err_bad), ("", ""))
        self.assertEqual(out_bad, out_default)
        self.assertEqual(rc_bad, rc_default)

    def test_stability_json_argument_is_really_used(self):
        block = {"available": True, "line": "来自桩",
                 "ladders": [], "half_life": None}
        with _stubbed(), mock.patch.object(
                m, "stability_summary", return_value=dict(block)) as spy:
            _rc, out, _err = _run(
                ["--json", "--no-shadow", "--stability-json", "custom/file.json"])
        spy.assert_called_once_with("custom/file.json")
        self.assertEqual(json.loads(out)["stability"], block)

    def test_text_report_gains_one_line_only_when_the_artifact_is_there(self):
        path = self.write(_payload([_ladder(1, 0.61), _ladder(4, 0.44)]))
        with _stubbed():
            _rc, out_without, _err = _run(
                ["--no-shadow", "--stability-json", str(self.tmp / "nope.json")])
        with _stubbed():
            _rc, out_with, _err = _run(
                ["--no-shadow", "--stability-json", str(path)])
        line = m.stability_line(path)
        self.assertTrue(line)
        # ``print`` 自带的行尾换行在两边都在：多出来的正是「那一行 + 换行」。
        self.assertEqual(out_with, out_without + line + "\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
