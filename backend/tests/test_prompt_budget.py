# -*- coding: utf-8 -*-
"""快速分析提示词体积的回归测试：逐字节不变 + 分段记账 + 计量失败不拖垮主流程。

为什么要有这个文件：

1. ``build_fast_prompt`` 是纯函数，入参就是 2026-11-03 那次真实快速分析（510880）
   喂进去的数据。它输出的每个字节都会影响线上模型行为，所以用**当前代码真实运行
   捕获的 sha256 + 字符数**做逐字节锁 —— 以后谁调换 payload 键序、改一句判断
   原则，这里会立刻红。
   **2026-11 起 payload 在「技术摘要」之后增加 `"数据缺口"` 键（evaluable 契约），
   prompt 体积从 1096 变为 1110，这是有意变更**：让模型分得清「真中性 0.5」与
   「K 线不足没数据」。金标 hash 已同步替换；旧值保留在下面的注释里便于追溯。
2. ``prompt_sections`` 的分段口径是「system = 第一个 payload 键之前的所有内容
   （指令 + 输出格式 + 输入JSON 头），之后按顶层键切段」。各段之和必须等于
   ``prompt_chars``，否则报表会少算/重复算，所以这里连 sum 一起断言。
3. 记账是旁路：Mongo 写失败必须被 ``_record_llm`` 吞掉，快速分析照常出结论。
"""
import hashlib
import types
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from backend.engine import analyst
from backend.engine.analyst import build_fast_prompt, fast_prompt_sections
from backend.engine.llm_usage import PROMPT_SECTION_KEYS, _as_sections, record
from backend.engine.signal_history import PROMPT_RULE

# 2026-11 增加「数据缺口」键后的当前 prompt 指纹：用与真实 analyze_stock_fast
# 相同的入参经 build_fast_prompt 捕获。相比旧金标（1096 字符 /
# ee5d72a5a71902440c596760d83d6ea73ee5423885ffce0ffb9e3940622226a0）只多了
# `, "数据缺口": null` 这 14 个字符，这是有意变更。注意是 Python 内存字符串
# （LF），不是 write_text 落的 CRLF 文件；长度 1110。
GOLDEN_LEN = 1110
GOLDEN_SHA256 = "49031baf702b5f8a93dbb11a2b2fb6951bc7d09e693cacf9507fded8a8754076"

TECH = {
    "score": 0.607,
    "summary": "八因子 5 多 3 空，EMA 多头、RSRS 偏弱",
    "signals": [
        {"name": "EMA", "vote": "多", "reason": "价格在 20 日线上方"},
        {"name": "RSRS", "vote": "空", "reason": "阻力支撑相对强度偏弱"},
        {"name": "MACD", "vote": "多", "reason": "柱线由负转正"},
    ],
    "coverage": 0.75,
}
NEWS = {
    "score": 0.12,
    "summary": "行业政策落地，情绪温和偏多",
    "headlines": [
        {"title": "政策利好推动板块上行"},
        {"title": "机构上调行业评级"},
    ],
}
HISTORY = [
    {"时间": "2026-11-02 14:30", "结论": "持有", "置信": 0.6},
    {"时间": "2026-11-01 09:45", "结论": "买入", "置信": 0.7},
]
CALIBRATION = "\n【历史战绩样例】\n- 买入 12 条，命中率 42%\n"


def _build(**overrides):
    """用黄金样例组装 prompt，允许按需替换某个入参。"""
    kwargs = dict(
        code="510880", name="红利ETF", instrument_type="etf_sector",
        analysis_date="2026-11-03", price=3.215, tech=TECH, news=NEWS,
        history=HISTORY, calibration=CALIBRATION, prompt_rule=PROMPT_RULE,
    )
    kwargs.update(overrides)
    return build_fast_prompt(**kwargs)


class FastPromptGoldenTests(unittest.TestCase):
    """输出字符串 = 当前金标，逐字节。"""

    def test_byte_identical_to_current_golden(self):
        prompt = _build()
        self.assertEqual(len(prompt), GOLDEN_LEN)
        self.assertEqual(hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                         GOLDEN_SHA256,
                         "prompt 文本变了：改结构前先确认不是无意改变模型行为")

    def test_required_sections_present_in_stable_order(self):
        prompt = _build()
        # 必需段落：判断原则 / 技术 / 新闻 / 历史结论，以及输出格式与输入 JSON。
        markers = [
            "判断原则：",
            '"技术综合评分": ',
            '"技术摘要": ',
            '"数据缺口": ',
            '"因子投票": ',
            '"新闻情绪分": ',
            '"新闻摘要": ',
            '"近期标题": ',
            '"历史结论": ',
        ]
        idxs = []
        for marker in markers:
            self.assertEqual(prompt.count(marker), 1, marker)
            idxs.append(prompt.index(marker))
        self.assertEqual(idxs, sorted(idxs), "段落顺序变了")
        self.assertIn("严格返回一个JSON对象", prompt)
        self.assertIn("输入JSON：\n{", prompt)
        # 本文件的 TECH 是旧返回值（没有 evaluable 键）→ 可评兼容，缺口为 null。
        self.assertIn('"数据缺口": null', prompt)

    def test_prompt_stays_within_char_budget(self):
        prompt = _build()
        # 实测 1110 字符（2026-11 增加「数据缺口」键后）。4000 是 3.6 倍余量：
        # payload 的硬上限是 6 条标题（每条截 60 字）+ 3 条历史 + 战绩文本，
        # 正常波动到 2k 封顶；4000 是「明显异常」的报警线，不是体验线（深度
        # 分析的报告 prompt 是 1 万+，快速分析必须保持一个数量级的差距）。
        self.assertLessEqual(len(prompt), 4000, f"prompt 超预算: {len(prompt)} 字符")


class FastPromptDegradedInputTests(unittest.TestCase):
    """新闻 0 条 / 历史为空 / 价格缺失时仍能组装，且不把 Python None 漏进文本。"""

    def test_empty_news_and_history_still_assembles(self):
        prompt = _build(news={}, history=[])
        # 缺失的新闻分要变成明确的「未获取」文案，不能是 null（模型会当 0 分中性）
        self.assertIn("未获取（没有新闻数据，不要当成中性偏正面）", prompt)
        self.assertIn('"历史结论": []', prompt)
        self.assertIn("输入JSON：", prompt)
        self.assertNotIn("None", prompt)

    def test_no_none_leaks_when_price_and_name_missing(self):
        prompt = _build(name=None, price=None)
        self.assertNotIn("None", prompt)      # json.dumps 输出 null，不是 None
        self.assertIn('"现价": null', prompt)

    def test_sections_sum_equals_prompt_chars(self):
        # 快速分析不含单独的「持仓」段（持仓不参与判断），资金流也只以八因子
        # 投票的形式出现，所以 fund/position 恒为 0；但所有段相加必须等于全文。
        # 数据缺口非 null 时「数据缺口」仍归在 tech 段，不能让分段记账漏字。
        gap_tech = {"score": 0.5, "summary": "历史K线不足，暂按中性处理",
                    "signals": [], "evaluable": False, "data_gap": "bars"}
        for prompt in (_build(), _build(news={}, history=[]),
                       _build(tech=gap_tech), ""):
            with self.subTest(length=len(prompt)):
                sections = fast_prompt_sections(prompt)
                self.assertEqual(set(sections), set(PROMPT_SECTION_KEYS))
                self.assertTrue(all(isinstance(v, int) and v >= 0
                                    for v in sections.values()))
                total = sum(sections.values())
                self.assertEqual(total, len(prompt))
                self.assertEqual(sections["fund"], 0)
                self.assertEqual(sections["position"], 0)
                if prompt:
                    # 允许分隔符误差 < 5%（口径本身是精确切分，这里只是兜底）
                    self.assertLess(abs(total - len(prompt)) / len(prompt), 0.05)


class _FakeCollection:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)


class _FakeDB:
    def __init__(self):
        self.coll = _FakeCollection()

    def __getitem__(self, name):
        return self.coll


class PromptSectionsRecordTests(unittest.TestCase):
    """``llm_usage.record`` 的 prompt_sections：可选、归一化、旧调用不写字段。"""

    def _record(self, **extra_kwargs):
        db = _FakeDB()
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            record(model="m", provider="p", scene="s", latency_ms=1,
                   prompt_chars=100, completion_chars=10, **extra_kwargs)
        self.assertEqual(len(db.coll.docs), 1)
        return db.coll.docs[0]

    def test_sections_are_normalized_and_stored(self):
        doc = self._record(prompt_sections={
            "system": 60, "tech": 20, "bogus": 999, "news": -3})
        self.assertEqual(doc["prompt_sections"], {
            "system": 60, "tech": 20, "news": 0,
            "fund": 0, "position": 0, "history": 0,
        })
        self.assertEqual(doc["prompt_chars"], 100)   # 旧字段语义不变

    def test_omitting_sections_keeps_legacy_document_shape(self):
        self.assertNotIn("prompt_sections", self._record())
        self.assertNotIn("prompt_sections",
                         self._record(prompt_sections=None))
        self.assertNotIn("prompt_sections",
                         self._record(prompt_sections={}))

    def test_extra_cannot_override_sections(self):
        doc = self._record(prompt_sections={"system": 1},
                           extra={"prompt_sections": {"system": 999}})
        self.assertEqual(doc["prompt_sections"]["system"], 1)

    def test_as_sections_accepts_only_non_empty_dict(self):
        for value in (None, 0, "60", [("system", 1)], {}):
            with self.subTest(value=value):
                self.assertEqual(_as_sections(value), {})


CFG = {"provider": "opencode", "api_key": "test",
       "base_url": "https://example.invalid",
       "quick_model": "quick-model", "quick_model2": "second-model",
       "timeout_s": 60, "second_timeout_s": 20}


class _FakeChatOpenAI:
    """最小 ChatOpenAI 替身：记下收到的 prompt，返回固定买入 JSON。"""

    last_prompt = ""

    def __init__(self, *args, **kwargs):
        pass

    def invoke(self, prompt):
        _FakeChatOpenAI.last_prompt = prompt
        return types.SimpleNamespace(
            content='{"action":"买入","confidence":0.7,"reasoning":"测试"}')


class AccountingResilienceTests(unittest.TestCase):
    """计量写库抛异常时，快速分析必须照常给出结论。"""

    def _run(self, usage_mock):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(
            "sys.modules",
            {"langchain_openai": types.SimpleNamespace(ChatOpenAI=_FakeChatOpenAI)}))
        stack.enter_context(patch("backend.engine.analyst.get_llm_config",
                                  return_value=dict(CFG)))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        stack.enter_context(patch.object(analyst, "_review_calibration",
                                         return_value=""))
        stack.enter_context(patch("backend.engine.qbot_strategies.evaluate_symbol",
                                  return_value={"score": 0.5}))
        stack.enter_context(patch("backend.engine.news_sentiment.score_news_sentiment",
                                  return_value={}))
        stack.enter_context(patch("backend.feed.get_batch_quotes", return_value={}))
        stack.enter_context(patch("backend.engine.signal_history.for_prompt",
                                  return_value=[]))
        stack.enter_context(patch("backend.engine.llm_usage.record", usage_mock))
        return analyst.analyze_stock_fast("512800", instrument_type="etf_sector")

    def test_mongo_write_failure_does_not_break_analysis(self):
        usage = MagicMock(side_effect=RuntimeError("mongo down"))
        signal = self._run(usage)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.stock_code, "512800")
        self.assertGreaterEqual(signal.confidence, 0.0)
        self.assertTrue(usage.called, "没有走到记账路径，测试没覆盖到目标")

    def test_analyze_passes_sections_to_record(self):
        usage = MagicMock()
        self._run(usage)
        quick = [c.kwargs for c in usage.call_args_list
                 if c.kwargs.get("scene") == "fast_quick"]
        self.assertTrue(quick, "快速分析的用量没有落库")
        prompt = _FakeChatOpenAI.last_prompt
        self.assertEqual(quick[0]["prompt_chars"], len(prompt))
        self.assertEqual(quick[0]["prompt_sections"],
                         fast_prompt_sections(prompt))


if __name__ == "__main__":
    unittest.main()
