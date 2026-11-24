# -*- coding: utf-8 -*-
"""测试进程的 SQLite 库必须是临时库，生产 data/quant.db 一根毛都不能碰。

背景（2026-11-19）：`backend/storage.py` 的 `DB_PATH` 是 import 期常量，
`from backend import storage` 之后直接 `save_signal()` / `get_conn()` 的用例
写的其实是生产库。生产库里已经被测试顺手 ALTER 加过列 —— 这就是本文件的由来。

护栏本身在 `backend/tests/__init__.py`：包 `__init__` 先于第一个测试模块执行，
用 `QUANT_DB_PATH` 把 DB_PATH 指到 `%TEMP%/quant-trader-test-<pid>.db`
（带 pid：两套测试并发时不会互相删库，见那个文件里的注释）。
这里验证四件事：

1. 测试进程里的 DB_PATH 确实落在临时目录；
2. 生产路径没被指到，且环境变量与 DB_PATH 一致（说明护栏真的生效了，而不是
   被某个用例 reload 成了别的东西）；
3. 真的能写进去、读回来（不是「路径对了但根本连不上」）；
4. 负控：没有 `QUANT_DB_PATH` 的普通进程仍然回落到 data/quant.db ——
   证明护栏只在测试进程里生效，没改生产行为。

不读、不断言生产库的内容。
"""

import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import backend.storage as storage

# 改动前 `test_signal_decision_source.py` 里验证落库用的那条信号，必填键照抄：
# stock_code / action / confidence / risk_score 是 NOT NULL，其余可缺省。
_SIGNAL = {
    "stock_code": "510880", "action": "买入", "confidence": 0.7,
    "risk_score": 0.2, "reasoning": "DB 隔离用例", "passed_risk": True,
    "mode": "real",
}


class DbIsolationGuardTest(unittest.TestCase):
    """护栏生效的正面证据 + 一条负控。"""

    def setUp(self):
        # 同进程里别的模块可能把 DB_PATH reload 到自己的临时库后没还原
        # （例如 `test_t1_unlock.tearDown` 只清 _SCHEMA_READY、不 reload）。
        # 发现漂移就按当前环境变量恢复基线：若环境变量里根本没有
        # QUANT_DB_PATH，恢复出来的就是生产路径，下面的断言照样失败，
        # 不会把护栏失效本身掩盖掉。
        expected = os.environ.get("QUANT_DB_PATH")
        if expected and str(storage.DB_PATH) != expected:
            importlib.reload(storage)

    def test_test_process_uses_temp_database(self):
        """整个测试进程的库文件在临时目录，且文件名带 quant-trader-test。"""
        db_path = storage.DB_PATH
        temp_root = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(
            db_path.resolve().is_relative_to(temp_root),
            f"测试进程的 DB_PATH 不在临时目录下：{db_path}（临时目录 {temp_root}）")
        self.assertIn("quant-trader-test", db_path.name,
                      f"库文件名不像测试库：{db_path.name}")

    def test_production_path_is_untouched(self):
        """DB_PATH 既不是生产库，也和 QUANT_DB_PATH 这个环境变量完全一致。"""
        repo_root = Path(__file__).resolve().parents[2]
        production = repo_root / "data" / "quant.db"
        self.assertNotEqual(
            storage.DB_PATH.resolve(), production.resolve(),
            f"测试进程竟然指向了生产库：{storage.DB_PATH}")
        self.assertIn("QUANT_DB_PATH", os.environ,
                      "backend/tests/__init__.py 的 QUANT_DB_PATH 护栏没生效")
        self.assertEqual(
            Path(os.environ["QUANT_DB_PATH"]), storage.DB_PATH,
            "DB_PATH 与 QUANT_DB_PATH 不一致 —— 可能是某个用例 reload 后没还原")

    def test_writes_go_to_temp_database(self):
        """在临时库上真写一条信号再读回来，证明它不是只改了个路径。"""
        sid = storage.save_signal(dict(_SIGNAL))
        self.assertTrue(Path(storage.DB_PATH).exists(),
                        f"写完信号临时库文件还不存在：{storage.DB_PATH}")
        rows = storage.list_signals(limit=5)
        self.assertTrue(rows, "临时库里读不到任何信号")
        newest = rows[0]
        self.assertEqual(newest["id"], sid)
        self.assertEqual(newest["stock_code"], _SIGNAL["stock_code"])
        self.assertEqual(newest["action"], _SIGNAL["action"])

    def test_subprocess_without_env_falls_back_to_data_dir(self):
        """负控：去掉 QUANT_DB_PATH 的普通进程仍然用 data/quant.db。"""
        repo_root = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env.pop("QUANT_DB_PATH", None)
        result = subprocess.run(
            [sys.executable, "-c",
             "import backend.storage as st; print(st.DB_PATH)"],
            cwd=str(repo_root), env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0,
                         f"子进程导入失败：{result.stderr}")
        db_path = Path(result.stdout.strip())
        self.assertEqual(db_path.name, "quant.db",
                         f"默认库文件名不对：{result.stdout!r}")
        self.assertEqual(db_path.parent.name, "data",
                         f"默认库不在 data/ 下：{db_path}")
        self.assertNotIn("quant-trader-test", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
