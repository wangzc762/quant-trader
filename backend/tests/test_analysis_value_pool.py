# -*- coding: utf-8 -*-
"""``analysis_value --bench pool``（同日候选池基准）的边界测试。

实现由另一路并行落地，这里按 lead 给的契约**先写测试**：``pool_returns`` /
``BENCH_*`` / ``MIN_POOL_SIZE`` 还没出现在 ``backend/scripts/analysis_value.py``
里时，整块用 ``skipUnless`` 跳过、skip 原因里写明缺哪个符号 —— 不去改实现凑绿。

契约（本文件的验收口径）

* ``pool_returns(documents, series_for, calendar, horizons)`` →
  ``{day: {horizon: 等权均值}}``；某 ``(day, horizon)`` 可用候选 < ``MIN_POOL_SIZE``
  时该键不出现；收益取不到（缺价 / 停牌 / 持有期没走完）的候选不进均值；
  文档日期不在日历里则整份跳过；空输入返回 ``{}``；**任何异常都不抛出**。
* 收益是**百分点**（``10.0`` = +10%）。依据是同一个模块的 ``observations()`` /
  ``excess_rows()``：``excess = _round(ret - bench_ret, 6)`` 而后打印成 ``pp``，
  所以 ``--bench pool`` 的池子收益必须与个股 ``ret`` 同量纲，否则超额会差 100 倍。
* 同一天出现多份文档 → **以先出现的那份为准**（first-document-wins），后一份
  整体忽略，既不合并也不「后者覆盖」。理由见
  ``AnalysisValuePoolDocumentTest.test_duplicate_day_keeps_the_first_document``。

全部用假 documents + 假 ``series_for`` 注入，不连 Mongo/MySQL、不读真 K 线、
不依赖系统日期。
"""
from __future__ import annotations

import copy
import unittest

from backend.scripts import analysis_value as av


# ---------------------------------------------------------------------------
# 契约符号就绪探测：实现没落地就跳过，并写明缺的是什么
# ---------------------------------------------------------------------------

def _missing(names: tuple[str, ...]) -> tuple[str, ...]:
    """模块里还缺哪些契约符号（按模块属性探测，不 import 具体名字）。"""
    return tuple(name for name in names if not hasattr(av, name))


def _skip_reason(missing: tuple[str, ...]) -> str:
    return (
        "backend.scripts.analysis_value 尚未提供 "
        + "、".join(missing)
        + "（--bench pool 契约符号；实现由另一路并行落地，"
        "本测试按契约先写，不修改实现去凑绿）"
    )


_POOL_MISSING = _missing(("pool_returns",))
_MIN_POOL_MISSING = _missing(("MIN_POOL_SIZE",))
_BENCH_MISSING = _missing(("BENCH_INDEX", "BENCH_POOL", "BENCH_CHOICES"))

_POOL_READY = not _POOL_MISSING
POOL_SKIP = _skip_reason(_POOL_MISSING) if _POOL_MISSING else "pool_returns 已落地"
MIN_POOL_SKIP = (
    _skip_reason(_MIN_POOL_MISSING) if _MIN_POOL_MISSING else "MIN_POOL_SIZE 已落地"
)
BENCH_SKIP = (
    _skip_reason(_BENCH_MISSING) if _BENCH_MISSING else "BENCH_* 已落地"
)


# ---------------------------------------------------------------------------
# 夹具：手算可复核的日历与序列
# ---------------------------------------------------------------------------

# 2026-03-02（周一）起 11 个连续交易日：够 5 日与 10 日两个窗口。
# 日期写死是为了让均值可手算复核，不依赖系统日期 / 真实节假日。
CALENDAR = (
    "2026-03-02",
    "2026-03-03",
    "2026-03-04",
    "2026-03-05",
    "2026-03-06",
    "2026-03-09",
    "2026-03-10",
    "2026-03-11",
    "2026-03-12",
    "2026-03-13",
    "2026-03-16",
)
DAY = CALENDAR[0]

# 跨月窗口：信号日 2026-03-31（月末、周二），其后第 5 个交易日是
# 2026-04-07（次月、周二）；自然日 +5 会落在 2026-04-05（周日）。
CROSS_MONTH_CALENDAR = (
    "2026-03-27",
    "2026-03-30",
    "2026-03-31",
    "2026-04-01",
    "2026-04-02",
    "2026-04-03",
    "2026-04-06",
    "2026-04-07",
)
MONTH_END_DAY = "2026-03-31"


def _series_from(calendar, entry, overrides=None):
    """整段日历都有收盘价的 ``{day: close}``：默认 ``entry``，按日历下标覆盖。

    每个候选都给**全日历**的收盘价（而不是只给入场 / 出口两天），这样
    「按 calendar 定位」和「按序列自身日期表定位」两种实现读到的价格一致，
    测试只考察契约本身、不偷偷绑定某一种内部写法。
    """
    closes = {day: entry for day in calendar}
    for index, close in (overrides or {}).items():
        closes[calendar[index]] = close
    return closes


def _holding(calendar, entry, pct, horizon, index=0):
    """``index`` 日入场价 ``entry``、持有 ``horizon`` 个交易日、赚 ``pct`` 百分点。"""
    exit_price = entry * (1.0 + pct / 100.0)
    return _series_from(calendar, entry, {index + horizon: exit_price})


def _documents(day, codes, *, day_key="date", code_key="code"):
    """一份文档：``{"date": day, "candidates": [{"code": code}, ...]}``。"""
    return {day_key: day, "candidates": [{code_key: code} for code in codes]}


def _series_for(table):
    """``{code: {day: close}}`` → ``series_for(code)``；表里没有 = 这只没行情。"""

    def get(code):
        return table.get(code, {})

    return get


def _pool(documents, table, calendar, horizons):
    """按契约的位置参数调 ``pool_returns``（异常一律上抛，由用例判定）。"""
    return av.pool_returns(documents, _series_for(table), calendar, horizons)


# ---------------------------------------------------------------------------
# 等权均值与「可用候选不足」的边界
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POOL_READY, POOL_SKIP)
class AnalysisValuePoolAverageTest(unittest.TestCase):
    """池子均值的口径：等权、样本下限、停牌剔除、0 值、含「自己」。"""

    def test_six_candidates_mean_matches_hand_computation(self):
        """6 只候选、日历齐全 → 均值必须等于手算的 +4.0 个百分点。

        防的是「等权」褪成别的口径：只数到 5 只时均值是 4.8，把和当均值是
        24.0，按分数加权还要更离谱 —— 只有真正的 6 只等权才落在 4.0。
        """
        returns = {
            "C1": 10.0,
            "C2": 20.0,
            "C3": 0.0,
            "C4": -10.0,
            "C5": 4.0,
            "C6": 0.0,
        }
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in returns.items()
        }

        result = _pool([_documents(DAY, list(returns))], table, CALENDAR, (5,))

        self.assertEqual(sorted(result), [DAY])
        self.assertEqual(sorted(result[DAY]), [5])
        self.assertAlmostEqual(
            result[DAY][5],
            4.0,
            places=6,
            msg="6 只等权：(10+20+0-10+4+0)/6 = 4.0 个百分点",
        )

    def test_four_candidates_stay_below_the_floor(self):
        """只有 4 只能取到收益 → 该 ``(day, 5)`` 不出现；补到 5 只才出现。

        防的是「样本不足也出基准」：4 只的等权均值噪声极大，宁可留空让上游
        显示「基准不可用」。反过来 5 只必须出 —— 边界是 ``< 5`` 不是 ``<= 5``。
        """
        codes = ["C1", "C2", "C3", "C4"]
        table = {code: _holding(CALENDAR, 10.0, 5.0, 5) for code in codes}
        document = _documents(DAY, codes + ["M1", "M2"])  # 后两只没有行情

        thin = _pool([document], table, CALENDAR, (5,))
        self.assertNotIn(5, thin.get(DAY, {}), "4 只可用不该产出基准")

        table["M1"] = _holding(CALENDAR, 10.0, 5.0, 5)  # 第 5 只补上行情
        enough = _pool([document], table, CALENDAR, (5,))
        self.assertIn(DAY, enough, "5 只可用必须产出基准（边界是 < 5）")
        self.assertEqual(sorted(enough[DAY]), [5])
        self.assertAlmostEqual(enough[DAY][5], 5.0, places=6)

    def test_suspended_candidates_are_dropped_not_zero_filled(self):
        """停牌（缺入场日或出口日收盘）的候选退出均值，其余 5 只照算 5.0。

        防的是「停牌拿 0 或拿邻近日价格顶上」：这两只被造成 +50%，一旦被算进
        均值会跳到 12.5 / 17.86，与 5.0 一眼可分。
        """
        good = {"G1": 10.0, "G2": 20.0, "G3": 0.0, "G4": -10.0, "G5": 5.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in good.items()
        }

        entry_gap = _holding(CALENDAR, 10.0, 50.0, 5)
        del entry_gap[DAY]  # 入场日停牌：没有当天收盘
        table["SUSP_ENTRY"] = entry_gap

        exit_gap = _holding(CALENDAR, 10.0, 50.0, 5)
        del exit_gap[CALENDAR[5]]  # 出口日停牌：缺第 5 个交易日收盘
        table["SUSP_EXIT"] = exit_gap

        document = _documents(DAY, list(table))

        result = _pool([document], table, CALENDAR, (5,))

        self.assertIn(DAY, result, "剔掉两只停牌后仍有 5 只可用")
        self.assertAlmostEqual(
            result[DAY][5],
            5.0,
            places=6,
            msg="5 只可用：(10+20+0-10+5)/5 = 5.0；停牌被算进来会变成别的数",
        )

    def test_zero_return_is_a_valid_value(self):
        """收益 0 的候选照常进均值（0 是有效值，不是缺失）。

        防的是把 0 当假值的实现（``if ret:`` / ``ret or None``）：全 0 的池子会
        整个消失；混在非 0 样本里则把均值从 8.0 抬到 10.0。
        """
        all_zero = {
            code: _holding(CALENDAR, 10.0, 0.0, 5)
            for code in ("Z1", "Z2", "Z3", "Z4", "Z5")
        }
        flat = _pool([_documents(DAY, list(all_zero))], all_zero, CALENDAR, (5,))
        self.assertIn(DAY, flat, "全 0 收益也是 5 个有效样本，不该消失")
        self.assertEqual(flat[DAY][5], 0.0, "0 是有效收益值")

        mixed = {"M1": 10.0, "M2": 10.0, "M3": 10.0, "M4": 10.0, "M5": 0.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in mixed.items()
        }
        result = _pool([_documents(DAY, list(mixed))], table, CALENDAR, (5,))
        self.assertAlmostEqual(
            result[DAY][5],
            8.0,
            places=6,
            msg="(10*4+0)/5 = 8.0；把 0 当缺失会变成 10.0",
        )

    def test_pool_keeps_the_signal_being_evaluated(self):
        """被评估的信号自己也在当天池子里 → 它的收益照常计入，不许被剔除。

        契约里的池子是「当天全部候选」，被评估的那条信号本来就是其中一员；
        剔掉它等于把基准偷换成「其余候选」，单票重仓日的超额会系统性偏正。
        """
        evaluated = {"date": DAY, "code": "SELF", "ret_pct": 20.0}
        returns = {
            "SELF": evaluated["ret_pct"],
            "P2": 0.0,
            "P3": 0.0,
            "P4": 0.0,
            "P5": 0.0,
        }
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in returns.items()
        }
        document = _documents(DAY, list(returns))
        self.assertIn(
            evaluated["code"],
            [item["code"] for item in document["candidates"]],
            "夹具前提：被评估的信号自己就在当天池子里",
        )

        result = _pool([document], table, CALENDAR, (5,))

        self.assertAlmostEqual(
            result[DAY][5],
            4.0,
            places=6,
            msg="含自己：(20+0+0+0+0)/5 = 4.0；把自己剔掉就只剩 4 只",
        )


# ---------------------------------------------------------------------------
# 持有窗口：跨月、多 horizon、窗口没走完
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POOL_READY, POOL_SKIP)
class AnalysisValuePoolWindowTest(unittest.TestCase):
    """「day 之后第 n 个交易日」的定位口径。"""

    def test_cross_month_window_still_computes(self):
        """信号在月末、第 5 个交易日在次月 → 仍然要算出来，不能因跨月丢掉。

        防的是按自然日加天数（+5 会落在 2026-04-05 周日）或只在同月里找
        第 n 个交易日的实现。
        """
        self.assertEqual(
            CROSS_MONTH_CALENDAR[CROSS_MONTH_CALENDAR.index(MONTH_END_DAY) + 5],
            "2026-04-07",
            "夹具前提：第 5 个交易日必须落在次月",
        )
        returns = {"X1": 10.0, "X2": -10.0, "X3": 0.0, "X4": 20.0, "X5": 30.0}
        table = {
            code: _holding(CROSS_MONTH_CALENDAR, 10.0, pct, 5, index=2)
            for code, pct in returns.items()
        }

        result = _pool(
            [_documents(MONTH_END_DAY, list(returns))],
            table,
            CROSS_MONTH_CALENDAR,
            (5,),
        )

        self.assertEqual(sorted(result), [MONTH_END_DAY])
        self.assertAlmostEqual(
            result[MONTH_END_DAY][5],
            10.0,
            places=6,
            msg="(10-10+0+20+30)/5 = 10.0",
        )

    def test_horizons_use_their_own_exit_day(self):
        """每个 horizon 各按自己的第 n 个交易日取出口价；窗口没走完的列不出现。

        防的是「所有 horizon 共用一个出口价」或「10 日不够时拿 5 日凑数」：
        同一个池子的 5 日是 +20.0、10 日是 −10.0；从 index 5 起算时 10 日
        窗口已经越界，只能出 5 日（−25.0）。
        """
        codes = ["H1", "H2", "H3", "H4", "H5"]
        table = {
            code: _series_from(CALENDAR, 10.0, {5: 12.0, 10: 9.0})
            for code in codes
        }
        documents = [
            _documents(CALENDAR[0], codes),
            _documents(CALENDAR[5], codes),
        ]

        result = _pool(documents, table, CALENDAR, (5, 10))

        self.assertEqual(sorted(result), [CALENDAR[0], CALENDAR[5]])
        self.assertEqual(sorted(result[CALENDAR[0]]), [5, 10])
        self.assertAlmostEqual(result[CALENDAR[0]][5], 20.0, places=6)
        self.assertAlmostEqual(result[CALENDAR[0]][10], -10.0, places=6)
        self.assertEqual(
            sorted(result[CALENDAR[5]]), [5], "10 日窗口越界，不许拿 5 日凑数"
        )
        self.assertAlmostEqual(
            result[CALENDAR[5]][5],
            -25.0,
            places=6,
            msg="(9-12)/12 = -25%",
        )


# ---------------------------------------------------------------------------
# 文档 / 日历层面的跳过规则
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POOL_READY, POOL_SKIP)
class AnalysisValuePoolDocumentTest(unittest.TestCase):
    """文档筛选：日历外日期、缺字段、缺代码、同日重复、空输入。"""

    def test_day_outside_calendar_skips_whole_document(self):
        """文档日期不在 calendar 里 → 整份跳过，即使序列里那几天都有价。

        防的是拿「序列自己的日期表」定位入场日：夹具故意让 OUTSIDE_DAY 在
        序列中有完整收盘价，只按序列算的实现会算出 +50%，按日历算的必须留空。
        （留白：该日期是整条不出现还是留一个空 dict，下游都是「取不到基准」，
        所以这里断言的是不贡献任何 horizon，而不是死抠 day 键在不在。）
        """
        outside = "2026-04-20"
        wide = CALENDAR + (
            "2026-04-20",
            "2026-04-21",
            "2026-04-22",
            "2026-04-23",
            "2026-04-24",
            "2026-04-27",
        )
        self.assertEqual(wide[len(CALENDAR) + 5], "2026-04-27", "夹具前提：出口日")
        returns = {f"W{i}": 50.0 for i in range(1, 7)}
        table = {
            code: _holding(wide, 10.0, pct, 5, index=len(CALENDAR))
            for code, pct in returns.items()
        }

        result = _pool([_documents(outside, list(returns))], table, CALENDAR, (5,))

        self.assertEqual(
            result.get(outside, {}), {}, "日期不在日历里，不该贡献任何 horizon"
        )
        self.assertEqual(set(result) - {outside}, set(), "不该冒出别的日期")

    def test_documents_missing_fields_are_skipped(self):
        """缺 ``date`` / 缺 ``candidates`` / 空候选 / NULL 候选 → 跳过且不抛。

        防的是 ``doc["date"]`` 这类硬下标：一天里只要有一份半截文档，整份
        --bench pool 就崩，当天所有信号的基准都会空。

        断言口径按契约留白：只要求「不产出任何 horizon」，不要求 day 键必须
        缺席 —— 实现先建 ``{day: {}}`` 再往里填也合规，别把这种写法判红。
        """
        codes = ["D1", "D2", "D3", "D4", "D5"]
        table = {code: _holding(CALENDAR, 10.0, 5.0, 5) for code in codes}
        broken = [
            {"candidates": [{"code": code} for code in codes]},  # 缺 date
            {"date": DAY},  # 缺 candidates
            {"date": DAY, "candidates": []},  # 空候选
            {"date": DAY, "candidates": None},  # candidates 是 NULL
            {"trade_date": None, "candidates": [{"code": "D1"}]},  # 别名但值是 NULL
        ]

        for document in broken:
            with self.subTest(document=document):
                result = _pool([document], table, CALENDAR, (5,))
                self.assertFalse(
                    result.get(DAY), f"半截文档不该产出 horizon：{result!r}"
                )

        result = _pool(broken, table, CALENDAR, (5,))
        self.assertEqual(
            {day: rows for day, rows in result.items() if rows},
            {},
            f"一堆半截文档合起来也不该产出任何 horizon：{result!r}",
        )

    def test_candidates_without_code_are_skipped(self):
        """候选缺 ``code`` / ``code`` 是 NULL → 该候选跳过，其余 5 只照算 5.0。

        防的是 ``candidate["code"]`` 硬下标，以及把 ``None`` 当代码丢给取数器
        （真实实现收到 ``None`` 可能去查库 / 拼出脏 key）。
        """
        returns = {"K1": 10.0, "K2": 20.0, "K3": 0.0, "K4": -10.0, "K5": 5.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in returns.items()
        }
        document = {
            "date": DAY,
            "candidates": [
                *[{"code": code} for code in returns],
                {"name": "没有代码"},  # 缺 code
                {"code": None},  # code 是 NULL
            ],
        }

        result = _pool([document], table, CALENDAR, (5,))

        self.assertIn(DAY, result)
        self.assertAlmostEqual(
            result[DAY][5],
            5.0,
            places=6,
            msg="(10+20+0-10+5)/5 = 5.0，两个无代码候选不参与",
        )

    def test_duplicate_day_keeps_the_first_document(self):
        """同一天出现两份文档 → **以先出现的那份为准**，后一份整体忽略（不合并）。

        口径选择（必须挑一个并钉死）：first-document-wins。
        合并要按 code 去重，同一天里同一只票出现两次会不知不觉加权重，
        「等权」就不再是等权；「后者覆盖前者」把结果绑在迭代顺序上，一份后到
        的脏文档能静默挤掉干净的那份；「先到先得」不需要额外假设，且结果与
        后一份是否残缺无关。

        防的是「静默合并」：先到那份是 +10.0、后到那份是 −20.0、合并后是
        (50−120)/11 ≈ −6.36，三个数字两两不同，能区分开。
        """
        first = _documents(DAY, ["A1", "A2", "A3", "A4", "A5"])
        second = _documents(DAY, ["B1", "B2", "B3", "B4", "B5", "B6"])
        table = {}
        for code in ("A1", "A2", "A3", "A4", "A5"):
            table[code] = _holding(CALENDAR, 10.0, 10.0, 5)
        for code in ("B1", "B2", "B3", "B4", "B5", "B6"):
            table[code] = _holding(CALENDAR, 10.0, -20.0, 5)

        result = _pool([first, second], table, CALENDAR, (5,))
        self.assertAlmostEqual(
            result[DAY][5], 10.0, places=6, msg="先出现的那份（+10%）为准"
        )

        swapped = _pool([second, first], table, CALENDAR, (5,))
        self.assertAlmostEqual(
            swapped[DAY][5],
            -20.0,
            places=6,
            msg="顺序决定「先」，说明没有按合并 / 最大值等别的规则取值",
        )

    def test_empty_documents_return_empty_mapping(self):
        """空 documents（含空迭代器）→ ``{}``，不抛也不走取数。

        防的是空输入走进「对空列表求均值 / 除零」那条路：池子为空时应返回
        空 dict，上游据此显示「基准不可用」。
        """
        table = {"C1": _holding(CALENDAR, 10.0, 5.0, 5)}

        for empty in ([], (), iter([])):
            with self.subTest(documents=type(empty).__name__):
                self.assertEqual(_pool(empty, table, CALENDAR, (5,)), {})

    def test_empty_calendar_returns_empty_mapping(self):
        """空 calendar → ``{}``（任何一天都定位不到交易日）。

        防的是用序列自己的日期表兜底：日历为空时「当天之后第 n 个交易日」
        无定义，只能留空，不能拿序列里的下一条价格凑。
        """
        codes = ["E1", "E2", "E3", "E4", "E5"]
        table = {code: _holding(CALENDAR, 10.0, 5.0, 5) for code in codes}
        document = _documents(DAY, codes)

        for calendar in ([], ()):
            with self.subTest(calendar=type(calendar).__name__):
                self.assertEqual(_pool([document], table, calendar, (5,)), {})


# ---------------------------------------------------------------------------
# 契约不变量：纯函数、不抛异常、别名
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POOL_READY, POOL_SKIP)
class AnalysisValuePoolContractTest(unittest.TestCase):
    """契约里「任何异常都不能抛出」「纯函数」「别名」三条硬要求。"""

    def test_same_input_twice_gives_same_result(self):
        """纯函数守卫：同一份输入连调两次结果必须完全相同（无隐藏状态 / 无缓存）。

        拦的是「第一次调用把 documents 迭代器吃光」「缓存了上一批池子」「在外
        部攒状态」—— 一旦有隐藏状态，同一份数据的报告会随调用顺序漂，跨机器
        diff 就失去意义。顺手断言输入没被就地改写。
        """
        returns = {"C1": 10.0, "C2": -10.0, "C3": 0.0, "C4": 20.0, "C5": 5.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in returns.items()
        }
        documents = [_documents(DAY, list(returns))]
        snapshot = copy.deepcopy(documents)

        first = _pool(documents, table, CALENDAR, (5, 10))
        second = _pool(documents, table, CALENDAR, (5, 10))

        self.assertEqual(first, second, "两次调用结果必须完全一致")
        self.assertEqual(
            documents, snapshot, "pool_returns 不该就地改写调用方的 documents"
        )

    def test_garbage_inputs_never_raise(self):
        """契约「任何异常都不能抛出」：脏文档 / 脏候选 / 炸掉的取数器都不许抛。

        这一路数据是线上 documents 加 K 线取数器，坏一条记录只该少一个样本，
        不该让 --bench pool 整体失败（否则当天所有信号的基准都空）。5 只干净
        候选仍应算出 5.0。
        """
        good = {"G1": 10.0, "G2": 20.0, "G3": 0.0, "G4": -10.0, "G5": 5.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in good.items()
        }

        def series_for(code):
            if code == "BOOM":
                raise RuntimeError("K 线取数挂了")
            if code == "EMPTY":
                return None
            return table.get(code, {})

        document = {
            "date": DAY,
            "candidates": [
                *[{"code": code} for code in good],
                {"code": "BOOM"},  # 取数器直接抛
                {"code": "EMPTY"},  # 取数器返回 None
                {},  # 没有 code
                {"code": None},  # code 是 NULL
                None,  # 候选本身不是 dict
                "C9",  # 候选是裸字符串
            ],
        }
        documents = [None, "oops", 42, [], document]

        result = av.pool_returns(documents, series_for, CALENDAR, (5,))

        self.assertEqual(sorted(result), [DAY])
        self.assertAlmostEqual(result[DAY][5], 5.0, places=6)

    def test_non_positive_or_missing_close_is_not_a_return(self):
        """收盘价是 0 / 负数 / None 的候选按「取不到收益」跳过，不当 0% 也不当 -100%。

        仓库既有口径就是如此：``recommendation_track._price()`` 只认正的有限数，
        ``forward_return()`` 的 docstring 写明「任一端缺价或 ``entry <= 0`` 都返回
        ``None``」。0 价当分母会 ZeroDivisionError（违反「任何异常都不能抛出」），
        当 -100% 收益又会把整池均值拽下来 —— 这条把两种写法一起钉住。
        """
        good = {"N1": 10.0, "N2": 20.0, "N3": 0.0, "N4": -10.0, "N5": 5.0}
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in good.items()
        }
        table.update(
            {
                "N_ZERO_ENTRY": _series_from(CALENDAR, 10.0, {0: 0.0, 5: 10.0}),
                "N_ZERO_EXIT": _series_from(CALENDAR, 10.0, {5: 0.0}),
                "N_NONE_EXIT": _series_from(CALENDAR, 10.0, {5: None}),
                "N_NEG_ENTRY": _series_from(CALENDAR, 10.0, {0: -10.0, 5: 10.0}),
            }
        )
        dirty = ["N_ZERO_ENTRY", "N_ZERO_EXIT", "N_NONE_EXIT", "N_NEG_ENTRY"]
        document = _documents(DAY, list(good) + dirty)

        result = _pool([document], table, CALENDAR, (5,))

        self.assertAlmostEqual(
            result[DAY][5],
            5.0,
            places=6,
            msg="(10+20+0-10+5)/5 = 5.0；0 价 / 负价 / None 价都不是收益",
        )

    def test_trade_date_and_stock_code_aliases(self):
        """``trade_date`` / ``stock_code`` 别名也要认（documents 有两条上游来路）。

        防的是只认 ``date`` / ``code``：另一条来路的文档会静默变成空池，
        --bench pool 在生产上等于没有基准。
        """
        returns = {
            "A1": 10.0,
            "A2": 20.0,
            "A3": 0.0,
            "A4": -10.0,
            "A5": 4.0,
            "A6": 0.0,
        }
        table = {
            code: _holding(CALENDAR, 10.0, pct, 5)
            for code, pct in returns.items()
        }
        document = {
            "trade_date": DAY,
            "candidates": [
                {"stock_code": "A1"},
                {"stock_code": "A2"},
                {"stock_code": "A3"},
                {"code": "A4"},
                {"code": "A5"},
                {"code": "A6"},
            ],
        }

        result = _pool([document], table, CALENDAR, (5,))

        self.assertEqual(sorted(result), [DAY])
        self.assertAlmostEqual(
            result[DAY][5],
            4.0,
            places=6,
            msg="与 test_six_candidates_mean 同口径：(10+20+0-10+4+0)/6 = 4.0",
        )


# ---------------------------------------------------------------------------
# 口径常量守卫
# ---------------------------------------------------------------------------

class AnalysisValuePoolConstantTest(unittest.TestCase):
    """把「口径」本身钉住：常量被改，测试必须先红。"""

    @unittest.skipUnless(not _MIN_POOL_MISSING, MIN_POOL_SKIP)
    def test_min_pool_size_is_five(self):
        """口径守卫：``MIN_POOL_SIZE`` 一旦被改成 4 / 6 / 10，这条先红。

        前面「4 只不出、5 只才出」的边界用例把数字写进了夹具，常量被悄悄调小时
        它们仍然全绿（只是不再覆盖真实边界），所以单独钉一条提醒改口径的人。
        """
        self.assertEqual(
            av.MIN_POOL_SIZE, 5, "MIN_POOL_SIZE 是口径常量，改动要先改测试"
        )

    @unittest.skipUnless(not _BENCH_MISSING, BENCH_SKIP)
    def test_bench_choices_are_index_and_pool(self):
        """口径守卫：``--bench`` 的可选值必须恰好是 ``index`` / ``pool``。

        防的是新增第三臂时只改 CLI 忘了常量，或者把 ``pool`` 改名导致
        ``--bench pool`` 直接不被认 —— 测试夹具全按 ``BENCH_POOL`` 取值，
        改名之后脚本与报告会各说各话。
        """
        self.assertEqual(av.BENCH_INDEX, "index")
        self.assertEqual(av.BENCH_POOL, "pool")
        self.assertEqual(tuple(av.BENCH_CHOICES), ("index", "pool"))


if __name__ == "__main__":
    unittest.main()
