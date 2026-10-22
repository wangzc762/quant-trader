"""TradingAgents 长期记忆开关（analysis.ta_memory）的测试。

背景：记忆靠 embeddings 检索，而当前 LLM 网关没有 /embeddings（403）。
真实现每次分析会发十几次注定失败的请求，再打十几条 ERROR + WARNING，
最后返回零向量 —— 等于「没有记忆」。所以默认换成空实现，行为等价但不刷日志。
"""
import types
import unittest
from unittest import mock

from backend.engine import analyst


class NoopMemoryContractTest(unittest.TestCase):
    def test_get_memories_returns_empty_list(self):
        mem = analyst._NoopSituationMemory("bull_memory", {})
        self.assertEqual(mem.get_memories("今天大盘下跌，是否继续持有？"), [])
        self.assertEqual(mem.get_memories("任意文本", n_matches=2), [])

    def test_add_situations_is_noop(self):
        mem = analyst._NoopSituationMemory()
        self.assertIsNone(mem.add_situations([("情境", "建议")]))

    def test_status_reports_disabled(self):
        status = analyst._NoopSituationMemory().get_embedding_config_status()
        self.assertFalse(status["enabled"])
        self.assertIn("ta_memory", status["reason"])

    def test_accepts_same_signature_as_real_memory(self):
        mem = analyst._NoopSituationMemory("bear_memory", {"llm_provider": "opencode"})
        self.assertEqual(mem.name, "bear_memory")
        self.assertEqual(mem.config["llm_provider"], "opencode")


class InstallNoopMemoryTest(unittest.TestCase):
    def test_replaces_module_attribute_once(self):
        module = types.SimpleNamespace(FinancialSituationMemory=object)
        self.assertTrue(analyst._install_noop_memory(module))
        self.assertIs(module.FinancialSituationMemory, analyst._NoopSituationMemory)
        # 幂等：第二次不再替换、返回 False
        self.assertFalse(analyst._install_noop_memory(module))


class MaybeDisableTAMemoryTest(unittest.TestCase):
    def _module(self):
        return types.SimpleNamespace(FinancialSituationMemory=object)

    def test_flag_default_false_installs_noop(self):
        module = self._module()
        with mock.patch.object(analyst, "get_config", return_value={"analysis": {}}):
            self.assertTrue(analyst._maybe_disable_ta_memory(module))
        self.assertIs(module.FinancialSituationMemory, analyst._NoopSituationMemory)

    def test_flag_true_keeps_real_memory(self):
        module = self._module()
        real = module.FinancialSituationMemory
        with mock.patch.object(
                analyst, "get_config",
                return_value={"analysis": {"ta_memory": True}}):
            self.assertFalse(analyst._maybe_disable_ta_memory(module))
        self.assertIs(module.FinancialSituationMemory, real)

    def test_missing_analysis_block_does_not_crash(self):
        module = self._module()
        with mock.patch.object(analyst, "get_config", return_value={}):
            self.assertTrue(analyst._maybe_disable_ta_memory(module))


if __name__ == "__main__":
    unittest.main()
