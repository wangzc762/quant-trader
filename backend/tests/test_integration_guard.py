"""集成测试入口防误清守卫（P1-1）。

验证：集成测试模块只有在「显式提供完整测试库参数 + 库名校验通过 + 落库校验
通过」时才会执行；任何一环节不满足都整模块跳过，绝不回退/沿用环境里已有的
MYSQL_* 生产变量。本文件自身不连任何数据库。
"""
import importlib
import os
import sys
import unittest

_MODULE = "backend.tests.integration.test_real_trade_mysql"

_TEST_ENVS = {
    "QT_INTEGRATION": "1",
    "QT_MYSQL_TEST_HOST": "127.0.0.1",
    "QT_MYSQL_TEST_PORT": "3306",
    "QT_MYSQL_TEST_USER": "root",
    "QT_MYSQL_TEST_PASSWORD": "pw",
    "QT_MYSQL_TEST_DATABASE": "qt_test_home",
}


def _reload_with(env: dict):
    """在给定环境下重新加载测试模块，返回模块对象。"""
    saved = {k: os.environ.get(k) for k in env}
    for k, v in env.items():
        os.environ[k] = v
    try:
        sys.modules.pop(_MODULE, None)
        return importlib.import_module(_MODULE)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sys.modules.pop(_MODULE, None)


class IntegrationGuardTest(unittest.TestCase):

    def test_without_flag_module_is_skipped(self):
        env = {k: v for k, v in _TEST_ENVS.items() if k != "QT_INTEGRATION"}
        m = _reload_with(env)
        self.assertFalse(m._RUN)
        self.assertFalse(hasattr(m, "mysql_db"))   # 未导入被测模块 = 不会连库

    def test_missing_any_param_module_is_skipped(self):
        env = dict(_TEST_ENVS)
        del env["QT_MYSQL_TEST_DATABASE"]
        m = _reload_with(env)
        self.assertFalse(m._RUN)

    def test_prod_like_database_name_rejected(self):
        # 库名命中生产前缀（home/quant/...）→ 拒绝，且在连接之前就拒绝
        env = dict(_TEST_ENVS, QT_MYSQL_TEST_DATABASE="home")
        m = _reload_with(env)
        self.assertFalse(m._RUN)
        env = dict(_TEST_ENVS, QT_MYSQL_TEST_DATABASE="quant_backup_test")
        m = _reload_with(env)
        self.assertFalse(m._RUN)

    def test_database_name_without_test_rejected(self):
        env = dict(_TEST_ENVS, QT_MYSQL_TEST_DATABASE="ledger")
        m = _reload_with(env)
        self.assertFalse(m._RUN)

    def test_unreachable_test_target_skipped(self):
        # 参数齐全、库名合法，但连不上 → 跳过（不执行任何清表）
        env = dict(_TEST_ENVS, QT_MYSQL_TEST_HOST="203.0.113.9",
                   QT_MYSQL_TEST_DATABASE="qt_test_home")
        m = _reload_with(env)
        self.assertFalse(m._RUN)

    def test_target_name_rules(self):
        m = importlib.import_module(_MODULE)
        old_ = m._TEST_DATABASE
        try:
            for name in ("qt_test_home", "test", "test_db", "integration_test"):
                m._TEST_DATABASE = name
                self.assertEqual(m._validate_test_target(), "", f"{name} 应放行")
            # quant_trader_test 与前缀 quant 的生产库名过于相似 → 保守拒绝
            for name in ("home", "quant_core", "ledger", "mysql_main",
                         "production_test", "backup_2026", "quant_trader_test"):
                m._TEST_DATABASE = name
                self.assertTrue(m._validate_test_target(), f"{name} 应被拒")
        finally:
            m._TEST_DATABASE = old_
        sys.modules.pop(_MODULE, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)