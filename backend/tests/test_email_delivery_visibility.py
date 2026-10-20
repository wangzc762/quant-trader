"""日报邮件的「发没发出去」必须可见。

邮件是这个系统唯一的外发通道。历史上 `send_analysis_email` 把异常吞成一行
日志，SMTP 出问题时用户那边就是「今天没收到」而系统一切正常 —— 这类静默
比报错难查得多，所以发送结果要能被调度器看到并升级成告警。
"""
import unittest
from unittest import mock

from backend import scheduler
from backend.engine import email_sender


class SendResultTest(unittest.TestCase):
    def setUp(self):
        self.signal = {"stock_code": "600519", "action": "持有",
                       "reasoning": "分析异常: 快速分析失败: 单次抖动"}

    def test_returns_false_when_email_disabled(self):
        with mock.patch.object(email_sender, "is_enabled", return_value=False):
            self.assertFalse(email_sender.send_analysis_email([self.signal]))

    def test_returns_false_when_smtp_raises(self):
        with mock.patch.object(email_sender, "is_enabled", return_value=True), \
             mock.patch.object(email_sender, "_cfg", return_value={
                 "sender": "a@b.c", "password": "x", "receiver": "d@e.f"}), \
             mock.patch.object(email_sender, "_smtp_send",
                               side_effect=OSError("SMTP 挂了")):
            self.assertFalse(email_sender.send_analysis_email([self.signal]))

    def test_returns_true_when_sent(self):
        with mock.patch.object(email_sender, "is_enabled", return_value=True), \
             mock.patch.object(email_sender, "_cfg", return_value={
                 "sender": "a@b.c", "password": "x", "receiver": "d@e.f"}), \
             mock.patch.object(email_sender, "_smtp_send", return_value=None) as send:
            self.assertTrue(email_sender.send_analysis_email([self.signal]))
        self.assertTrue(send.called)


class EmailFailureAlertTest(unittest.TestCase):
    """调度器必须把「没发出去」变成告警，发成功时自动清掉。"""

    def setUp(self):
        from backend import alerts as alerts_mod
        self.alerts = alerts_mod
        self.alerts.reset_state()
        self.addCleanup(self.alerts.reset_state)
        self.sent = []
        self.alerts.set_sender(lambda batch: (self.sent.append(list(batch)), True)[1])

    def test_failure_emits_warning_alert(self):
        scheduler._report_email_result(False, "real")
        keys = [a["key"] for a in self.alerts.active_alerts()]
        self.assertIn("email:daily_failed:real", keys)
        alert = [a for a in self.alerts.active_alerts()
                 if a["key"] == "email:daily_failed:real"][0]
        self.assertEqual(alert["severity"], self.alerts.SEV_WARNING)
        self.assertIn("邮件", alert["title"])

    def test_success_resolves_the_alert(self):
        scheduler._report_email_result(False, "sim")
        scheduler._report_email_result(True, "sim")
        self.assertEqual(self.alerts.active_alerts(), [])

    def test_same_failure_does_not_spam(self):
        scheduler._report_email_result(False, "sim")
        sent_before = len(self.sent)
        scheduler._report_email_result(False, "sim")
        self.assertEqual(len(self.sent), sent_before, "同一告警只发一次")

    def test_alert_failure_does_not_raise(self):
        self.alerts.set_sender(lambda batch: (_ for _ in ()).throw(RuntimeError("断网")))
        scheduler._report_email_result(False, "real")   # 不应抛异常

    def test_wiring_uses_the_observable_sender(self):
        import inspect
        src = inspect.getsource(scheduler._run_pre_market_impl)
        self.assertIn("_send_daily_email", src,
                      "盘前流程必须走带结果上报的发送包装")


if __name__ == "__main__":
    unittest.main()
