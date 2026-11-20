"""``build_report`` 的 JSON 键契约守卫。

为什么单开一个文件：``--json`` 的输出被日报、看板与外部脚本直接消费，键的
**名字、顺序、有无** 都是契约，却只写在代码注释（「新键只准追加在末尾」）和
``build_report`` 的 docstring 里，谁也没有真的断言过。这里把它钉成可执行契约：

1. 不传 ``track`` / ``signal_rows`` 时恰好 8 个键，顺序固定（六键主体 +
   ``no_trade_reason`` + ``resume``）；
2. ``track`` 是 Mapping 时追加到**最末尾**，前面 8 个键一个不动；``{}`` 也是
   Mapping（实现是 ``isinstance(track, Mapping)``），非 Mapping 一律不出现；
3. 文本报表的行数与标签顺序固定（标签顺序就是读者读到的顺序）；
4. ``build_report`` 的 docstring 必须按同一顺序列全所有键 —— 契约文档漏一个
   键，这里就红；
5. 未知键不影响 ``format_report``：新键只往后挂，老渲染器无视它们；
6. ``failures`` 只在近 7 天窗口里确实有分析失败行时出现，且永远在 ``track`` /
   ``funnel`` 之后（附加键的固定顺序：``track`` → ``funnel`` → ``failures``）；
   没有失败行时整块省略 —— 键集合仍是上面那 8 个。

全部在进程内跑：不打桩、不连库、不写文件、不依赖当前时钟（``today`` 由夹具
给定）。
"""

from __future__ import annotations

import unittest

from backend.scripts import audit_production as m

#: 契约键序：前六个是历史契约，后两个（``no_trade_reason`` / ``resume``）
#: 只准追加在末尾；``track`` / ``funnel`` / ``failures`` 再往它们后面挂，且都
#: 只在各自的输入存在时出现。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]


def _build(**overrides):
    """用一组固定的离线假数据组装报告；``overrides`` 覆盖任意入参。"""
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-14",
        "bars_codes": ["a", "b"],
        "account": {"total_investment": 5893.06, "available_cash": 5582.36,
                    "total_current_value": 0.0},
        "holdings": [],
        "regime": {"regime": "防御"},
        "today": "2026-11-18",
        "budget": 1116.47,
    }
    kwargs.update(overrides)
    return m.build_report(**kwargs)


def _rendered_lines():
    """``_build()`` 渲染出的非空行（报表本身没有空行，过滤只是防御）。"""
    return [line for line in m.format_report(_build()).split("\n") if line.strip()]


def _failure_row(day="2026-11-17", reasoning="分析异常: 端点没配"):
    """一条分析失败占位行（``reasoning`` 以「分析异常」开头，``mode`` 缺省 = real）。"""
    return {"stock_code": "600000", "action": "持有", "confidence": 0.0,
            "reasoning": reasoning, "created_at": f"{day} 09:31:00"}


def _healthy_row(day="2026-11-17"):
    """一条正常分析出来的信号行（不进失败数，也不构成当天的漏斗）。"""
    return {"stock_code": "600000", "action": "持有", "confidence": 0.63,
            "reasoning": "分析正常：防御档，减仓", "created_at": f"{day} 09:31:00"}


class AuditContractKeyOrder(unittest.TestCase):
    """键名与键序：不传 ``track`` 时 8 个键，顺序就是契约。"""

    def test_key_order_without_track(self):
        report = _build()
        self.assertEqual(list(report), CONTRACT_KEYS)
        self.assertNotIn("track", report)

    def test_track_is_appended_last(self):
        baseline = list(_build())
        report = _build(track={"rows": 1})
        keys = list(report)
        self.assertEqual(len(keys), len(baseline) + 1)
        self.assertEqual(keys[-1], "track")
        # 前 8 个键顺序不变（新键只准往后挂，既有位置一个都不许动）。
        self.assertEqual(keys[:-1], baseline)
        self.assertEqual(keys[:6], CONTRACT_KEYS[:6])

    def test_track_requires_mapping(self):
        # 实现是 ``isinstance(track, Mapping)``：空 dict 也是 Mapping，所以键会
        # 出现（值为 ``{}``），不能想当然地当它「没给」。
        empty = _build(track={})
        self.assertIn("track", empty)
        self.assertEqual(list(empty)[-1], "track")
        self.assertEqual(empty["track"], {})
        for junk in (None, [], "x"):
            self.assertNotIn("track", _build(track=junk))


class AuditContractFormat(unittest.TestCase):
    """文本报表：行数、标签顺序、尾随空格都不许漂。"""

    def test_format_report_line_order(self):
        lines = _rendered_lines()
        self.assertEqual(len(lines), 19)

        # 表头三行 → 八条标签行 → 分隔线 → 告警区 → 明细表头，顺序固定。
        # 假 regime 一个数字都没有，``resume.line`` 是空串，所以「大盘」后面
        # 直接接「单笔预算」——「先预算、后追加行」这个位置关系也在这里钉住。
        self.assertEqual(lines[0], m._HEADER)
        self.assertEqual(lines[1:3], ["生产体检报告", m._HEADER])
        labels = [line.split("  ")[0] for line in lines[3:11]]
        self.assertEqual(labels, ["日线", "筛选", "档位分布", "可执行", "账户",
                                  "大盘", "单笔预算", "为什么没买"])
        self.assertEqual(lines[11], m._DIVIDER)

        # 告警区：标题行 + 逐条 ``  - `` 明细，顺序即 ``warnings`` 的顺序。
        tail = len(lines) - 3               # 倒数第三行是收尾的分隔线
        self.assertEqual(lines[12].split("  ")[0], "告警")
        self.assertEqual(lines[tail], m._DIVIDER)
        bullets = lines[13:tail]
        self.assertEqual(len(bullets), 3)
        self.assertTrue(all(line.startswith("  - ") for line in bullets))
        self.assertEqual([line[4:] for line in bullets],
                         ["日线过期 4 天", "最近 0 天没有可执行买点", "空仓"])

        # 明细表头两行（当天 0 候选，所以没有逐日数据行）。
        self.assertTrue(lines[tail + 1].startswith("每日明细"))
        self.assertTrue(lines[tail + 2].startswith("日期        "))

        # 定宽报表靠格式串对齐，不靠尾随空格。
        self.assertEqual([index for index, line in enumerate(lines)
                          if line != line.rstrip()], [])

    def test_format_report_ignores_unknown_keys(self):
        report = _build()
        before = m.format_report(report)
        report["future_key"] = 1
        # 未知键必须被无视：新键只往后挂，老渲染器的输出逐字节不变。
        self.assertEqual(m.format_report(report), before)


class AuditContractFailures(unittest.TestCase):
    """``failures``（分析失败视图）是第 9 个键：有失败行才出现，且永远在最末尾。"""

    def test_no_failures_key_without_failed_rows(self):
        # 没信号行 / 空列表 / 有行但一条都没失败 —— 都整块省略，不写 0.0%。
        for rows in (None, [], [_healthy_row()], [_failure_row(day="2026-10-01")]):
            with self.subTest(signal_rows=rows):
                report = _build(signal_rows=rows)
                self.assertNotIn("failures", report)
                self.assertEqual(list(report), CONTRACT_KEYS)

    def test_failures_is_appended_last(self):
        report = _build(signal_rows=[_failure_row()])
        keys = list(report)
        self.assertEqual(keys[:8], CONTRACT_KEYS)      # 前 8 个键一个不动
        self.assertEqual(keys[8:], ["failures"])
        self.assertEqual(report["failures"]["total"], 1)
        self.assertEqual(report["failures"]["failures"], 1)
        self.assertEqual(report["failures"]["ratio"], 100.0)
        self.assertEqual(report["failures"]["line"],
                         "分析失败：近 7 天 1/1（100.0%）")

    def test_track_and_funnel_stay_before_failures(self):
        # 三个附加键的固定顺序：track → funnel → failures（都只往后挂）。
        rows = [_failure_row(day="2026-11-17"),
                {"stock_code": "600000", "action": "买入", "passed_risk": True,
                 "created_at": "2026-11-18 09:31:00"}]
        report = _build(track={"rows": 1}, signal_rows=rows)
        self.assertEqual(list(report)[-3:], ["track", "funnel", "failures"])

    def test_format_report_puts_the_line_last(self):
        plain = m.format_report(_build())
        text = m.format_report(_build(signal_rows=[_failure_row()]))
        self.assertEqual(text, plain + "\n分析失败：近 7 天 1/1（100.0%）")


class AuditContractDocstring(unittest.TestCase):
    """docstring 是给人读的契约：漏键、乱序都等于没有契约。"""

    def test_docstring_lists_every_key(self):
        doc = m.build_report.__doc__ or ""
        ordered = CONTRACT_KEYS + ["track", "funnel", "failures"]
        for key in ordered:
            self.assertIn(key, doc, f"build_report 的 docstring 漏了键 {key}")

        self.assertIn("Returns:", doc)
        tail = doc.split("Returns:", 1)[1]
        positions = [tail.index(key) for key in ordered]
        self.assertEqual(positions, sorted(positions),
                         "Returns 段的键顺序与契约不一致"
                         "（track → funnel → failures 必须在最后）")


class AuditContractDeepSlot(unittest.TestCase):
    """``deep_slot``（今日深析视图）是第 10 个键：有 deep 行才出现，且永远在最后。"""

    @staticmethod
    def _deep_row(day="2026-11-18", *, code="688772", kind="deep"):
        """一条深析行（默认日期与 ``_build()`` 的 ``today`` 同一天）。"""
        return {"stock_code": code, "analysis_kind": kind,
                "created_at": f"{day} 09:31:00"}

    def test_no_deep_slot_key_without_deep_rows(self):
        # 没信号行 / 空列表 / 只有 fast 行 / 只有前一天的 deep 行 —— 都整块省略。
        for rows in (None, [], [self._deep_row(kind="fast")],
                     [self._deep_row(day="2026-11-17")]):
            with self.subTest(signal_rows=rows):
                self.assertNotIn("deep_slot", _build(signal_rows=rows))

    def test_deep_slot_is_appended_after_failures(self):
        rows = [_failure_row(day="2026-11-17"), self._deep_row()]
        keys = list(_build(signal_rows=rows))
        self.assertEqual(keys[:8], CONTRACT_KEYS)      # 前 8 个键一个不动
        # 当天的 deep 行同时也是漏斗候选，所以只钉最后两个的相对位置。
        self.assertEqual(keys[-2:], ["failures", "deep_slot"])

    def test_deep_slot_stays_after_track_and_funnel(self):
        # 附加键的固定顺序再往后延一位：track → funnel → deep_slot。
        rows = [self._deep_row(),
                {"stock_code": "600000", "action": "买入", "passed_risk": True,
                 "created_at": "2026-11-18 09:31:00"}]
        report = _build(track={"rows": 1}, signal_rows=rows)
        self.assertEqual(list(report)[-3:], ["track", "funnel", "deep_slot"])

    def test_format_report_puts_deep_line_last(self):
        rows = [_failure_row(day="2026-11-17"), self._deep_row()]
        text = m.format_report(_build(signal_rows=rows))
        # 当天的 deep 行也是一条 real 信号行：失败率分母含它（1/2）。
        self.assertTrue(text.endswith(
            "\n分析失败：近 7 天 1/2（50.0%）\n深析：今日 1 只（688772）"))

    def test_docstring_mentions_deep_slot_last(self):
        doc = m.build_report.__doc__ or ""
        self.assertIn("deep_slot", doc)
        tail = doc.split("Returns:", 1)[1]
        self.assertLess(tail.index("failures"), tail.index("deep_slot"))


class AuditContractDeepDormant(unittest.TestCase):
    """``deep_dormant``（深析连续空转）排在 ``deep_slot`` 之后，且只在 days>=3 时出现。

    它是 ``build_report`` 目前最后一个键，规矩与前几个附加键完全一样：只在
    「确实有话要说」时追加 —— 连续空转没到 :data:`DEEP_DORMANT_MIN_DAYS` 天就
    一个键都不加（不拿 0 占位），既有夹具因此逐字节不变。

    注意：``deep_dormant`` 与 ``deep_slot`` 在真实数据下**互斥** —— 今天有 deep
    行时 ``days`` 必然是 0，``deep_slot`` 才会出现。所以「在 ``deep_slot`` 之后」
    这一条既钉运行时（它是最后一个键），也钉 ``build_report`` 里两次追加的先后。
    """

    #: 与 ``_build()`` 的 ``today``（2026-11-18）对得上的 5 天空转 + 1 天 deep。
    DORMANT_DAYS = ("2026-11-13", "2026-11-14", "2026-11-15",
                    "2026-11-16", "2026-11-17")
    DEEP_DAY = "2026-11-12"

    @classmethod
    def _dormant_rows(cls):
        """11-12 有 deep，之后 11-13..11-17 只有普通分析行 → 连续空转 5 天。

        每一行都要带 ``analysis_kind``：字段是 2026-11-19 才上线的，
        全为 ``NULL`` 的日子会被判成「不可判定」而不计入空转
        （否则会把「字段还不存在」说成「深析没跑」）。
        """
        rows = [{"stock_code": "688772", "analysis_kind": "deep",
                 "created_at": f"{cls.DEEP_DAY} 09:31:00"}]
        for day in cls.DORMANT_DAYS:
            row = _healthy_row(day)
            row["analysis_kind"] = "fast"
            rows.append(row)
        return rows

    @classmethod
    def _null_kind_rows(cls):
        """``analysis_kind`` 上线前的历史行：整日为 ``NULL`` → 不可判定。"""
        rows = [{"stock_code": "688772", "analysis_kind": "deep",
                 "created_at": f"{cls.DEEP_DAY} 09:31:00"}]
        rows.extend(_healthy_row(day) for day in cls.DORMANT_DAYS)
        return rows

    def test_no_key_below_threshold(self):
        cases = [
            None,
            [],
            [_healthy_row("2026-11-17")],                        # 1 天
            [_healthy_row("2026-11-16"), _healthy_row("2026-11-17")],  # 2 天
        ]
        for rows in cases:
            with self.subTest(signal_rows=rows):
                self.assertNotIn("deep_dormant", _build(signal_rows=rows))

    def test_key_is_appended_after_the_contract_keys(self):
        report = _build(signal_rows=self._dormant_rows())
        keys = list(report)
        self.assertEqual(keys[:8], CONTRACT_KEYS)        # 前 8 个键一个不动
        self.assertEqual(keys[8:], ["deep_dormant"])     # 挂在这 8 个之后
        self.assertEqual(report["deep_dormant"],
                         {"days": 5, "last_deep_day": self.DEEP_DAY,
                          "checked_days": 6})
        # 今天（11-18）没有 deep 行 → 今日深析整块缺席，两个键在真实数据下互斥。
        self.assertNotIn("deep_slot", report)

    def test_key_is_appended_after_deep_slot(self):
        import inspect
        src = inspect.getsource(m.build_report)
        self.assertLess(src.index('report["deep_slot"]'),
                        src.index('report["deep_dormant"]'),
                        "deep_dormant 必须追加在 deep_slot 之后")

    def test_format_report_puts_the_line_last(self):
        text = m.format_report(_build(signal_rows=self._dormant_rows()))
        self.assertTrue(text.endswith("\n深析空转：已连续 5 天 0 次（无深析行）"))

    def test_docstring_mentions_deep_dormant_last(self):
        doc = m.build_report.__doc__ or ""
        self.assertIn("deep_dormant", doc)
        tail = doc.split("Returns:", 1)[1]
        self.assertLess(tail.index("deep_slot"), tail.index("deep_dormant"))


class AuditContractPairs(unittest.TestCase):
    def test_pairs_key_is_appended_last(self):
        self.assertEqual(list(_build(pairs={"n": 1}))[-1], "pairs")
if __name__ == "__main__":
    unittest.main(verbosity=2)
