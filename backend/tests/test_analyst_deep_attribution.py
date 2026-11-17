"""``deep_signal`` 落库的标的归因（code / instrument_type / 结论）测试。

背景：``token_usage`` 里 ``scene="deep_signal"`` 共 57 条，``code`` 与
``signals`` 各 0 条。一次深析 ~50 万 token ~2 元、7 分钟，落库后归因不到标的，
「深析过的票后来涨没涨」「深析值不值」都答不了。``analyze_stock`` 记账时
``stock_code`` / ``instrument_type`` / ``decision`` 本来就在同一作用域里，
只是没写进 ``_extra``。修复后由 ``_deep_record_extra`` 组装这四个键，
``llm_usage.record`` 把它们**平铺**进文档。

这里验证四件事：
1. ``_deep_record_extra`` 的纯函数行为：code 归一化、类型透传、结论形态、
   confidence 类型矩阵、坏形状不抛、绝不写保留字段/None；
2. 接线：成功路径的 ``extra`` 带 code / instrument_type / decision_action /
   decision_confidence，且真的被平铺进 ``token_usage`` 文档（保留字段不被覆盖）；
3. ``decision`` 为 None / ``process_signal`` 抛异常 / ``propagate`` 失败时只写
   归因、不写结论键（宁缺勿造）；
4. 记账侧抛异常时 ``analyze_stock`` 不崩（``_record_llm`` 的旁路契约）。

**本文件顺手钉住的坑**：``analyze_stock`` 记账时手里的 ``decision`` 是
``SignalProcessor.process_signal`` 返回的 **dict**
（``{"action": "买入", "confidence": 0.7, ...}``），**不是**
``backend.models.Signal`` —— 后者要到函数末尾 ``signal = Signal(...)`` 才构造。
所以取值必须同时支持 ``dict.get`` 与 ``getattr``；只写 ``getattr`` 在生产上
永远拿到 None（这正是「code 一直是 0 条」之外更隐蔽的一半根因）。
``decision_action`` 落的是**枚举值**（``"买入"/"卖出"/"持有"``）而不是
``str(Action.BUY)``（3.12 上是 ``"Action.BUY"``，既不可读也不可查），
与 dict 路径的字符串口径一致。

全部打桩：不联网、不连库、不导入真实的 tradingagents / langchain_openai；
``tradingagents`` / ``langchain_openai`` / ``signal_history`` 的注入复用
``test_deep_signal_failure._install_stubs``。
跑法：``python -X utf8 -m unittest backend.tests.test_analyst_deep_attribution -v``
"""

import logging
import types
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst, llm_usage
from backend.models import Action, Signal
from backend.tests.test_deep_signal_failure import _install_stubs

# 默认值 sentinel：``decision=None`` 表示「让 process_signal 返回 None」，
# 不能和「没传、用 stub 默认结论」混为一谈。
_DEFAULT = object()

# 归因主键的期望值（analyze_stock 的入参固定为 600519 / stock）
CODE = "600519"


class _DeepAttrCollection:
    """只实现 record() 用到的 insert_one。"""

    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)
        return types.SimpleNamespace(inserted_id="fake-id")


class _DeepAttrDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


class _Exploding:
    """一取属性就抛错的 decision：形状异常只能少记，不能抛。"""

    @property
    def action(self):
        raise RuntimeError("action boom")

    @property
    def confidence(self):
        raise RuntimeError("confidence boom")


class _BadStr:
    """``str()`` 就抛错的值：归一化失败按「没有」处理。"""

    def __str__(self):
        raise RuntimeError("str boom")


def _run_analyze(*, decision=_DEFAULT, propagate=None, record_side_effect=None,
                 patch_record_llm=True):
    """跑一次 ``analyze_stock``，返回 ``(signal, recorder, docs)``。

    - ``decision`` 是返回值时让 ``process_signal`` 返回它（dict / None 都行）；
      是异常实例时让 ``process_signal`` 抛它。
    - ``patch_record_llm=True`` 时 ``recorder`` 是捕获 ``extra`` 的 mock；
      ``False`` 时走真实 ``_record_llm``，``docs`` 里是平铺后的落库文档。
    """
    if decision is _DEFAULT:
        process_signal = None          # 用 _install_stubs 的默认结论（持有 0.6）
    elif isinstance(decision, BaseException):
        process_signal = decision
    else:
        def process_signal(*_args, **_kwargs):
            return decision

    collection = _DeepAttrCollection()
    db = _DeepAttrDB(collection)
    with ExitStack() as stack:
        _cfg, recorder, _graph, _processor = _install_stubs(
            stack, propagate=propagate, process_signal=process_signal,
            patch_record_llm=patch_record_llm,
            record_side_effect=record_side_effect)
        stack.enter_context(patch("backend.engine.llm_usage.get_db",
                                  return_value=db))
        signal = analyst.analyze_stock(CODE, "2026-01-05",
                                       instrument_type="stock")
    return signal, recorder, collection.docs


class AnalystDeepAttrHelperTest(unittest.TestCase):
    """``_deep_record_extra``：纯函数，坏输入只能少记、不能抛。"""

    def test_code_normalized_to_upper(self):
        for raw, expected in (("600519", "600519"),
                              (" 600519 ", "600519"),
                              ("sh.600519", "SH.600519"),
                              ("sz000001", "SZ000001")):
            with self.subTest(raw=raw):
                extra = analyst._deep_record_extra(raw, None, None)
                self.assertEqual(extra["code"], expected)

    def test_code_none_empty_or_unprintable_omits_key(self):
        for raw in (None, "", "   ", "\t\n", _BadStr()):
            with self.subTest(raw=raw):
                extra = analyst._deep_record_extra(raw, None, None)
                self.assertNotIn("code", extra,
                                 msg="空/取不到就不写键，绝不写 None 或空串")

    def test_instrument_type_passthrough_and_blank_omitted(self):
        for raw, expected in (("stock", "stock"),
                              (" etf_broad ", "etf_broad"),
                              ("bond_convert", "bond_convert")):
            with self.subTest(raw=raw):
                extra = analyst._deep_record_extra(None, raw, None)
                self.assertEqual(extra["instrument_type"], expected)
        for raw in (None, "", "  ", _BadStr()):
            with self.subTest(raw=raw):
                extra = analyst._deep_record_extra(None, raw, None)
                self.assertNotIn("instrument_type", extra)

    def test_decision_none_writes_only_attribution(self):
        extra = analyst._deep_record_extra(" 600519 ", " stock ", None)

        self.assertEqual(extra, {"code": "600519",
                                 "instrument_type": "stock"})

    def test_enum_action_recorded_as_readable_value(self):
        for action, expected in ((Action.BUY, "买入"),
                                 (Action.SELL, "卖出"),
                                 (Action.HOLD, "持有")):
            with self.subTest(action=action):
                extra = analyst._deep_record_extra(CODE, "stock",
                                                   {"action": action})
                self.assertEqual(extra["decision_action"], expected)
                self.assertNotEqual(
                    extra["decision_action"], str(action),
                    msg="不能落成 str(Action.BUY)='Action.BUY'：既不可读也不可查")

    def test_string_action_kept_verbatim(self):
        for raw, expected in (("买入", "买入"), ("卖出", "卖出"),
                              ("持有", "持有"), (" 买入 ", "买入"),
                              ("buy", "buy")):
            with self.subTest(raw=raw):
                extra = analyst._deep_record_extra(CODE, "stock",
                                                   {"action": raw})
                self.assertEqual(extra["decision_action"], expected)

    def test_action_none_or_blank_omits_key(self):
        for action in (None, "", "   ", _BadStr()):
            with self.subTest(action=action):
                extra = analyst._deep_record_extra(
                    CODE, "stock", {"action": action})
                self.assertNotIn("decision_action", extra)

    def test_signal_object_attribute_path(self):
        # 记账点拿到的是 dict，但 Signal 对象（属性访问）也必须认：
        # 只写 getattr 或只写 dict.get 都会漏掉一半形状。
        signal = Signal(stock_code=CODE, instrument_type="stock",
                        action=Action.SELL, confidence=0.7, risk_score=0.2,
                        reasoning="x")

        extra = analyst._deep_record_extra(CODE, "stock", signal)

        self.assertEqual(extra["decision_action"], "卖出")
        self.assertEqual(extra["decision_confidence"], 0.7)

    def test_confidence_numeric_keeps_precision(self):
        for value in (0.6789, 0.123456789, 0.0, 1.0):
            with self.subTest(value=value):
                extra = analyst._deep_record_extra(
                    CODE, "stock", {"confidence": value})
                self.assertEqual(extra["decision_confidence"], value)
        # 不能被 round 成整数或两位小数
        extra = analyst._deep_record_extra(CODE, "stock",
                                           {"confidence": 0.6789})
        self.assertNotEqual(extra["decision_confidence"], 0.68)
        self.assertNotEqual(extra["decision_confidence"], 1)
        # int 原样保留
        extra = analyst._deep_record_extra(CODE, "stock", {"confidence": 1})
        self.assertIsInstance(extra["decision_confidence"], int)

    def test_confidence_bool_omits_key(self):
        # bool 是 int 子类：True 不是「置信度 1.0」，必须单独排除。
        for value in (True, False):
            with self.subTest(value=value):
                extra = analyst._deep_record_extra(
                    CODE, "stock", {"confidence": value})
                self.assertNotIn("decision_confidence", extra)
                self.assertIn("code", extra)

    def test_confidence_string_none_or_missing_omits_key(self):
        # "0.8" 不做 float() 转换：转坏了就抹掉了「模型给的是字符串」这个事实。
        for decision in ({"confidence": "0.8"}, {"confidence": "abc"},
                         {"confidence": None}, {"action": "买入"},
                         types.SimpleNamespace(confidence=None)):
            with self.subTest(decision=decision):
                extra = analyst._deep_record_extra(CODE, "stock", decision)
                self.assertNotIn("decision_confidence", extra)

    def test_garbage_decision_shapes_do_not_raise(self):
        for decision in (object(), 42, 3.14, [], (), "买入",
                         {"action": None}, _Exploding(),
                         {"action": _BadStr(), "confidence": _BadStr()}):
            with self.subTest(decision=decision):
                extra = analyst._deep_record_extra(CODE, "stock", decision)
                self.assertEqual(extra["code"], CODE,
                                 msg="形状再坏也要保住归因主键")

    def test_never_emits_reserved_or_none_values(self):
        # 手滑写 model/scene 会覆盖 record 的固定字段（_RESERVED_FIELDS），
        # 统计口径就被调用方污染了；写 None 则会在 record 里变成「静默丢键」，
        # 调用方看不出自己写错了。两条都不允许。
        for decision in (None, {"action": Action.BUY, "confidence": 0.7},
                         {"action": "卖出", "confidence": "0.8"},
                         {"action": None, "confidence": None}, _Exploding()):
            with self.subTest(decision=decision):
                extra = analyst._deep_record_extra(CODE, "stock", decision)
                self.assertFalse(set(extra) & set(llm_usage._RESERVED_FIELDS),
                                 msg=f"不能写保留字段：{sorted(extra)}")
                for key, value in extra.items():
                    self.assertIsNotNone(value, msg=f"{key} 不能写 None")


class AnalystDeepAttrWiringTest(unittest.TestCase):
    """接线：``analyze_stock`` 的 deep 记录必须带上归因与结论。"""

    def setUp(self):
        # analyze_stock 在 process_signal 失败 / 因子对照失败时会 warning 带栈，
        # 这些异常都是用例故意造的；关掉日志免得把 unittest 的输出淹掉
        # （与 test_universe_coverage / test_backfill_stock_bars 同款写法）。
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_success_extra_has_code_and_decision(self):
        _signal, rec, _docs = _run_analyze(
            decision={"action": "买入", "reasoning": "放量突破",
                      "confidence": 0.72})

        rec.assert_called_once()
        self.assertEqual(rec.call_args.args[2], "deep_signal")
        self.assertIs(rec.call_args.args[6], True)
        extra = rec.call_args.kwargs["extra"]
        self.assertEqual(extra["code"], CODE)
        self.assertEqual(extra["instrument_type"], "stock")
        self.assertEqual(extra["decision_action"], "买入")
        self.assertEqual(extra["decision_confidence"], 0.72)

    def test_extra_flattened_into_doc(self):
        _signal, _rec, docs = _run_analyze(
            decision={"action": "买入", "reasoning": "放量突破",
                      "confidence": 0.72},
            patch_record_llm=False)

        self.assertEqual(len(docs), 1, msg=f"应恰好 1 条，实际 {len(docs)} 条")
        doc = docs[0]
        # extra 是平铺进文档的（不是 doc["extra"]["code"]）
        self.assertEqual(doc["code"], CODE)
        self.assertEqual(doc["instrument_type"], "stock")
        self.assertEqual(doc["decision_action"], "买入")
        self.assertEqual(doc["decision_confidence"], 0.72)
        self.assertNotIn("extra", doc)
        # 保留字段不能被这次改动覆盖
        self.assertEqual(doc["scene"], "deep_signal")
        self.assertEqual(doc["model"], "deep-test-model")
        self.assertEqual(doc["provider"], "openai")
        self.assertTrue(doc["ok"])

    def test_enum_action_from_processor(self):
        # process_signal 理论上可能把 Action 枚举塞进 dict（str 子类），
        # 落库仍要是可读的枚举值而不是 "Action.SELL"。
        _signal, rec, _docs = _run_analyze(
            decision={"action": Action.SELL, "reasoning": "破位",
                      "confidence": 0.4})

        extra = rec.call_args.kwargs["extra"]
        self.assertEqual(extra["decision_action"], "卖出")
        self.assertEqual(extra["decision_confidence"], 0.4)

    def test_process_signal_none_omits_decision_keys(self):
        signal, rec, _docs = _run_analyze(decision=None)

        rec.assert_called_once()
        extra = rec.call_args.kwargs["extra"]
        self.assertEqual(extra["code"], CODE)
        self.assertEqual(extra["instrument_type"], "stock")
        self.assertNotIn("decision_action", extra)
        self.assertNotIn("decision_confidence", extra)
        self.assertIs(rec.call_args.args[6], False)
        self.assertEqual(rec.call_args.args[7], "process_signal 返回空")
        self.assertEqual(signal.action, Action.HOLD)

    def test_process_signal_raises_still_attributes_code(self):
        signal, rec, _docs = _run_analyze(decision=RuntimeError("ps boom"))

        rec.assert_called_once()
        extra = rec.call_args.kwargs["extra"]
        self.assertEqual(extra["code"], CODE)
        self.assertEqual(extra["instrument_type"], "stock")
        self.assertNotIn("decision_action", extra)
        self.assertNotIn("decision_confidence", extra)
        self.assertFalse(rec.call_args.args[6])
        self.assertIn("ps boom", rec.call_args.args[7])
        self.assertTrue(signal.reasoning.startswith("分析异常:"))

    def test_propagate_failure_records_code(self):
        # 失败路径（import / 构造 Graph / propagate 失败）同样要能归因到标的，
        # 否则「深析过的票」在数据层抽风的日子里仍然统计不到。
        signal, _rec, docs = _run_analyze(propagate=ConnectionError("boom"),
                                          patch_record_llm=False)

        self.assertEqual(len(docs), 1)
        doc = docs[0]
        self.assertFalse(doc["ok"])
        self.assertIn("ConnectionError", doc["error"])
        self.assertEqual(doc["code"], CODE)
        self.assertEqual(doc["instrument_type"], "stock")
        self.assertNotIn("decision_action", doc)
        self.assertNotIn("decision_confidence", doc)
        self.assertIn("boom", signal.reasoning)

    def test_record_llm_raise_does_not_break_analyze(self):
        """记账侧抛异常时 analyze_stock 不能崩（``_record_llm`` 的旁路契约）。

        现状：异常从 finally 里逸出，成功结论会被外层兜底降级成
        「分析异常」Signal（``_record_llm`` 自己保证不抛，所以这是双重故障才
        会走到的路径）。本用例钉的是**不崩、仍返回 Signal**，不是「结论不丢」。
        """
        signal, rec, _docs = _run_analyze(
            decision={"action": "持有", "confidence": 0.6},
            record_side_effect=RuntimeError("ledger down"))

        self.assertIsInstance(signal, Signal)
        self.assertEqual(signal.action, Action.HOLD)
        self.assertGreaterEqual(rec.call_count, 1,
                                msg="至少要尝试记账一次")


if __name__ == "__main__":
    unittest.main(verbosity=2)
