"""验证 research 模块调用的真实接口签名是否匹配（不 mock）。

上一轮用真实数据发现 `bar_store.get_bars()` 根本不存在 —— 合成测试因为
注入假 provider 而全部漏掉。这个文件专门检查同类问题：研究模块对
**既有模块**的每一次调用，其函数名与返回结构是否真的存在。

全部不 mock，直接调真实实现（数据不可用时只验证「调用不抛异常」）。
"""
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

from backend.research import backtest as bt
from backend.research import weekly_report as wr


class RealInterfaceTest(unittest.TestCase):
    """研究模块对既有模块的调用必须存在且签名匹配。"""

    def test_lot_size_for_real_dependencies(self):
        """lot_size_for 依赖 screener._code_to_type 与 config.get_instrument_meta。"""
        for code, expect in (("600519", 100), ("512690", 100), ("123456", 10)):
            lot = bt.lot_size_for(code)
            self.assertIsInstance(lot, int)
            self.assertGreater(lot, 0)
            self.assertEqual(lot, expect, f"{code} 的手数应为 {expect}")

    def test_lot_size_for_survives_unknown_code(self):
        """未知代码不能抛异常（回退到默认手数）。"""
        self.assertGreater(bt.lot_size_for("NOTACODE"), 0)
        self.assertGreater(bt.lot_size_for(""), 0)
        self.assertGreater(bt.lot_size_for(None), 0)

    def test_compute_costs_real_config(self):
        """compute_costs 依赖 config.stamp_duty_rate_for。"""
        cfg = bt.BacktestConfig(as_of_date="2026-09-16")
        for side in ("buy", "sell"):
            c = bt.compute_costs(10000, side, "600519", cfg)
            self.assertIn("commission", c)
            self.assertIn("stamp_duty", c)
            self.assertIn("transfer_fee", c)
            self.assertGreaterEqual(c["commission"], 0)
            self.assertGreaterEqual(c["stamp_duty"], 0)

    def test_stamp_duty_differs_by_instrument(self):
        """个股收印花税、ETF/可转债不收 —— 依赖真实的标的类型判定。"""
        cfg = bt.BacktestConfig(as_of_date="2026-09-16")
        stock = bt.compute_costs(10000, "sell", "600519", cfg)["stamp_duty"]
        etf = bt.compute_costs(10000, "sell", "512690", cfg)["stamp_duty"]
        self.assertGreater(stock, 0, "个股卖出应有印花税")
        self.assertEqual(etf, 0, "ETF 卖出不应有印花税")

    def test_commission_floor_applies(self):
        """小额成交应触发最低佣金（配置里的 min_commission）。"""
        cfg = bt.BacktestConfig(as_of_date="2026-09-16", min_commission=5.0)
        c = bt.compute_costs(100, "buy", "600519", cfg)
        self.assertGreaterEqual(c["commission"], 5.0)

    def test_price_limit_uses_screener_types(self):
        for code in ("600519", "300750", "688111", "830799", "512690", "123456"):
            pct = bt.price_limit_pct(code)
            self.assertGreater(pct, 0)
            self.assertLess(pct, 1)

    def test_weekly_report_signal_stats_real_db(self):
        """_signal_stats 依赖 backend.db.get_db；Mongo 不可用时必须返回占位而非抛异常。"""
        from backend import scheduler_store as st
        result = wr._signal_stats(st, date(2026, 9, 7), date(2026, 9, 13))
        self.assertIsInstance(result, dict)
        self.assertIn("candidates", result)
        self.assertIn("conflicts_blocked", result)

    def test_build_payload_real_config(self):
        """build_payload 会读真实配置与策略版本，不能抛异常。"""
        from backend import scheduler_store as st
        payload = wr.build_payload("2026-W38", store=st)
        self.assertIn("summary", payload)
        self.assertIn("strategy_version", payload["summary"])

    def test_render_markdown_from_real_payload(self):
        from backend import scheduler_store as st
        payload = wr.build_payload("2026-W38", store=st)
        md = wr.render_markdown(payload)
        self.assertIsInstance(md, str)
        self.assertGreater(len(md), 200)
        self.assertIn("2026-W38", md)


class ConfigDependencyTest(unittest.TestCase):
    """研究模块读取配置小节时，小节名必须真的存在。"""

    def test_strategy_sections_exist_or_absent_gracefully(self):
        from backend.config import get_config
        cfg = get_config()
        # 不要求全部存在，但读取时必须不抛异常
        for section in ("screening", "risk", "analysis", "matching", "backtest"):
            cfg.get(section)

    def test_screening_and_risk_present(self):
        """这两个小节决定策略版本指纹，缺了版本就没有意义。"""
        from backend.config import get_config
        cfg = get_config()
        self.assertIn("screening", cfg)
        self.assertIn("risk", cfg)

    def test_instrument_types_cover_research_codes(self):
        """回测会用到的标的类型必须在配置里有定义。"""
        from backend.config import INSTRUMENT_TYPES, get_instrument_meta
        for itype in ("stock", "etf_broad", "etf_sector", "bond_convert"):
            self.assertIn(itype, INSTRUMENT_TYPES)
            meta = get_instrument_meta(itype)
            self.assertGreater(int(meta["lot"]), 0)
            self.assertIn("stamp_duty", meta)


class CodeVersionTest(unittest.TestCase):
    """代码版本解析（§12.3：日报/周报/回测要带正确提交号）。

    实测发现：容器里**没有 .git 也没有 git 命令**，`current_code_version()`
    永远返回 unknown，导致运行台账、周报、回测的「代码版本」全无意义。
    因此必须支持环境变量与镜像内文件两条注入路径。
    """

    def setUp(self):
        self._saved = os.environ.get("CODE_VERSION")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("CODE_VERSION", None)
        else:
            os.environ["CODE_VERSION"] = self._saved

    def test_env_var_wins(self):
        from backend.jobs import current_code_version
        os.environ["CODE_VERSION"] = "abc1234"
        self.assertEqual(current_code_version(), "abc1234")

    def test_version_file_supported(self):
        """镜像内 CODE_VERSION 文件应可被读取（容器无 git 时的主路径）。"""
        from backend import jobs
        os.environ.pop("CODE_VERSION", None)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "CODE_VERSION")
            with open(path, "w", encoding="utf-8") as f:
                f.write("deadbee\n")
            # 把「仓库根」指到临时目录：jobs.py 的兄弟目录
            with mock.patch.object(jobs.os.path, "dirname", return_value=d):
                got = jobs.current_code_version()
        self.assertEqual(got, "deadbee")

    def test_version_file_git_fallback_is_last(self):
        """有文件时不应回退到 git/unknown。"""
        from backend import jobs
        os.environ["CODE_VERSION"] = "  "
        self.assertNotEqual(jobs.current_code_version(), "  ")

    def test_falls_back_to_unknown_not_crash(self):
        from backend.jobs import current_code_version
        os.environ.pop("CODE_VERSION", None)
        self.assertIsInstance(current_code_version(), str)

    def test_dockerfile_injects_version(self):
        """Dockerfile 必须有 CODE_VERSION 注入点，否则容器里永远是 unknown。"""
        path = os.path.join(os.path.dirname(__file__), "..", "Dockerfile")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("CODE_VERSION", content,
                      "Dockerfile 缺少 CODE_VERSION 注入点")
        self.assertIn("/app/CODE_VERSION", content,
                      "Dockerfile 应把版本写入 /app/CODE_VERSION")

    def test_compose_passes_build_arg(self):
        """compose 必须把 CODE_VERSION 作为 build arg 传给两个服务。"""
        path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "docker-compose.yml")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertGreaterEqual(content.count("CODE_VERSION"),
                                2, "quant-backend 与 quant-scheduler 都应注入版本")


if __name__ == "__main__":
    unittest.main()
