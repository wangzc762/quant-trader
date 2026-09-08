"""交易路由输入校验（A）：非法 mode/价格/日期在进入账本前就被拒绝，零写入。"""
import asyncio
import unittest
from unittest import mock

from fastapi import HTTPException

from backend.api import routes


def _body(**kw):
    base = {"code": "512690", "quantity": 100, "price": 1.5, "mode": "real",
            "purchase_date": None, "idempotency_key": None}
    base.update(kw)
    return routes.TradeRequest(**base)


class TradeRouteValidationTest(unittest.TestCase):

    def test_bad_mode_rejected_before_any_db_access(self):
        body = _body(mode="bogus", price=1.5)
        with mock.patch("backend.mysql_db.is_available") as avail:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(routes.trade_buy(body))
            self.assertEqual(ctx.exception.status_code, 400)
            with self.assertRaises(HTTPException):
                asyncio.run(routes.trade_sell(body))
            avail.assert_not_called()          # 根本没碰账本

    def test_zero_negative_nan_inf_price_rejected(self):
        for bad in (0, -1.0, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(HTTPException):
                asyncio.run(routes.trade_buy(_body(price=bad)))
            with self.assertRaises(HTTPException):
                asyncio.run(routes.trade_sell(_body(price=bad)))

    def test_non_numeric_price_rejected_at_model(self):
        # 非数字价格在 Pydantic 模型层就被拒，根本进不了处理函数
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            _body(price="abc")

    def test_quantity_must_be_positive(self):
        for bad in (0, -100):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(routes.trade_buy(_body(quantity=bad)))
            self.assertEqual(ctx.exception.status_code, 400)

    def test_future_purchase_date_rejected(self):
        from datetime import date, timedelta
        future = (date.today() + timedelta(days=2)).isoformat()
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(routes.trade_buy(_body(purchase_date=future)))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_bad_purchase_date_format_rejected(self):
        with self.assertRaises(HTTPException):
            asyncio.run(routes.trade_buy(_body(purchase_date="2026/09/08")))


if __name__ == "__main__":
    unittest.main(verbosity=2)