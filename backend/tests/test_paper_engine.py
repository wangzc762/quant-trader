"""模拟撮合的成交价口径（`matching.price_mode`）。

事故背景：配置写的是 `price_mode: ask1`（注释还明写「ask1=卖一价买入」），
但引擎从来没用过这个值，一律按最新价成交 —— 买卖价差没算进去，模拟收益
比真实成交乐观。

字段序来自腾讯行情实测（2026-10-21 茅台）：
0 市场 1 名称 2 代码 3 最新 4 昨收 5 今开 6 成交量 7 外盘 8 内盘
9 买一价 10 买一量 … 19 卖一价 20 卖一量
"""
import unittest
from unittest import mock

from backend.engine import paper as paper_mod
from backend.models import Action


def _engine(mode: str) -> paper_mod.PaperEngine:
    cfg = {"matching": {"commission_rate": 0.0003, "commission_min": 5.0,
                        "stamp_duty_rate": 0.0005, "lot_size": 100,
                        "price_mode": mode}}
    with mock.patch.object(paper_mod, "get_config", return_value=cfg):
        return paper_mod.PaperEngine()


class ExecPriceTest(unittest.TestCase):
    QUOTE = {"price": 10.00, "prev_close": 10.10, "bid1": 9.99, "ask1": 10.01,
             "name": "测试"}

    def _price(self, mode, action, quote=None):
        eng = _engine(mode)
        with mock.patch.object(paper_mod, "get_quote",
                               return_value=self.QUOTE if quote is None else quote):
            return eng._get_exec_price("600519", action)

    def test_ask1_crosses_the_spread(self):
        self.assertEqual(self._price("ask1", Action.BUY), 10.01)   # 吃卖一
        self.assertEqual(self._price("ask1", Action.SELL), 9.99)   # 砸买一

    def test_bid1_is_passive(self):
        self.assertEqual(self._price("bid1", Action.BUY), 9.99)
        self.assertEqual(self._price("bid1", Action.SELL), 10.01)

    def test_last_uses_last_price(self):
        self.assertEqual(self._price("last", Action.BUY), 10.00)
        self.assertEqual(self._price("last", Action.SELL), 10.00)

    def test_missing_book_falls_back_to_last(self):
        quote = {"price": 10.00, "prev_close": 10.10, "bid1": None, "ask1": None}
        self.assertEqual(self._price("ask1", Action.BUY, quote), 10.00)
        self.assertEqual(self._price("ask1", Action.SELL, quote), 10.00)

    def test_unknown_mode_warns_once_and_uses_last(self):
        eng = _engine("market")
        with mock.patch.object(paper_mod, "get_quote", return_value=self.QUOTE), \
                self.assertLogs("backend.engine.paper", level="WARNING") as logs:
            self.assertEqual(eng._get_exec_price("600519", Action.BUY), 10.00)
            self.assertEqual(eng._get_exec_price("600519", Action.BUY), 10.00)
        self.assertEqual(len(logs.output), 1, "同一个进程只该提醒一次")
        self.assertIn("market", logs.output[0])

    def test_no_quote_returns_none(self):
        eng = _engine("ask1")
        with mock.patch.object(paper_mod, "get_quote", return_value=None):
            self.assertIsNone(eng._get_exec_price("600519", Action.BUY))


class QuoteFieldsTest(unittest.TestCase):
    """腾讯返回的买一/卖一必须解析出来，否则 ask1 模式等于没实现。"""

    def test_tencent_payload_exposes_bid_ask(self):
        from backend import feed
        payload = ('v_sh600519="1~贵州茅台~600519~1309.69~1331.88~1331.88~33514~16345~'
                   '17169~1309.59~2~1309.35~1~1309.30~1~1309.26~2~1309.00~1~'
                   '1309.69~46~1309.80~10~1310.00~13~1310.05~";')
        fake = mock.Mock()
        fake.text = payload
        fake.raise_for_status = lambda: None
        with mock.patch("requests.get", return_value=fake):
            got = feed._try_tencent_quotes(["600519"])
        self.assertIn("600519", got)
        self.assertEqual(got["600519"]["bid1"], 1309.59)
        self.assertEqual(got["600519"]["ask1"], 1309.69)


if __name__ == "__main__":
    unittest.main()
