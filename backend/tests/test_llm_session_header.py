"""opencode x-opencode-session 头（Console Go 强制要求，缺失 400 MissingSessionID）。"""
import os
import re
import unittest
from unittest import mock

from backend import config


class OpenCodeSessionTest(unittest.TestCase):

    def setUp(self):
        self._saved = config._opencode_session
        config._opencode_session = None

    def tearDown(self):
        config._opencode_session = self._saved

    def test_default_session_is_stable_uuid_hex(self):
        s1 = config.get_opencode_session()
        s2 = config.get_opencode_session()
        self.assertEqual(s1, s2)                       # 同进程稳定（路由亲和）
        self.assertRegex(s1, r"^[0-9a-f]{32}$")

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "my-fixed-session"}):
            self.assertEqual(config.get_opencode_session(), "my-fixed-session")
        config._opencode_session = None
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENCODE_SESSION_ID", None)

    def test_llm_config_opencode_carries_header(self):
        cfg = {"llm": {"provider": "opencode", "deep_model": "deepseek-v4-pro",
                       "quick_model": "deepseek-v4-flash"}}
        with mock.patch.object(config, "get_config", return_value=cfg):
            llm_cfg = config.get_llm_config()
        self.assertEqual(llm_cfg["extra_headers"],
                         {"x-opencode-session": config.get_opencode_session()})

    def test_llm_config_non_opencode_no_header(self):
        cfg = {"llm": {"provider": "deepseek", "deep_model": "deepseek-reasoner",
                       "quick_model": "deepseek-chat"}}
        with mock.patch.object(config, "get_config", return_value=cfg):
            llm_cfg = config.get_llm_config()
        self.assertIsNone(llm_cfg.get("extra_headers"))


if __name__ == "__main__":
    unittest.main(verbosity=2)