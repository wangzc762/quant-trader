"""`prewarm` 批量预热：去重、并发、失败隔离、整体超时。

背景：盘前 08:50 对 15 只候选**顺序**打分，单只冷启动实测 1.7~6.6s，串起来
30+ 秒，整条盘前流程堵在新闻上。并发跑能把这段压下来，但并发也带来了新风险，
这里逐一钉住：

- 去重必须在**归一之后**做：``600519`` 和 ``600519.SH`` 是同一只，否则同一只
  会在两个线程里各抓一次东财，并发不但没省时间还多打了一次接口；
- 单只失败不能传染：一只票抓不到新闻只是 ``failed + 1``，其它票照常出分；
- 超时必须真的「有界」：到点就返回，不能等慢线程跑完（否则超时形同虚设）；
- 出口只有一个固定 5 键的 dict，任何情况下都不向上抛。
"""
import threading
import time
import unittest
from unittest.mock import patch


class NewsPrewarmTest(unittest.TestCase):
    def setUp(self):
        from backend.engine import news_sentiment as ns

        self.ns = ns
        self._calls = []            # [(code, instrument_type)]
        self._lock = threading.Lock()

    # ── 打桩 ────────────────────────────────────────────────────────
    def _stub(self, fail_codes=(), delay=0.0):
        """计数桩：记录每次调用，可选延时/对指定代码抛异常。

        记录用 list + Lock 而不是 MagicMock.call_count —— 桩跑在多个工作线程里，
        ``+=`` 这种读改写跨线程不保证原子，计数会飘。
        """
        calls = self._calls
        lock = self._lock
        fail = set(fail_codes)

        def _fake(code, instrument_type=None, refresh=False):
            with lock:
                calls.append((code, instrument_type))
            if delay:
                time.sleep(delay)
            if code in fail:
                raise RuntimeError("东财新闻接口超时")
            return {"score": 0.5}

        return _fake

    def _patch(self, **kwargs):
        return patch.object(self.ns, "score_news_sentiment", new=self._stub(**kwargs))

    # ── 用例 ────────────────────────────────────────────────────────
    def test_calls_each_code_once(self):
        with self._patch():
            out = self.ns.prewarm(["600519", "600519.SH", "510880"], max_workers=4)

        self.assertEqual(len(self._calls), 2, "600519 与 600519.SH 归一后是同一只，只提交一次")
        self.assertEqual(sorted(code for code, _ in self._calls), ["510880", "600519"])
        self.assertEqual(out["requested"], 2)
        self.assertEqual(out["scored"], 2)
        self.assertEqual(out["failed"], 0)
        self.assertEqual(out["timeout"], 0)
        self.assertEqual(set(out),
                         {"requested", "scored", "failed", "timeout", "elapsed_s"},
                         "返回键名固定，下游按 key 取值")
        self.assertIsInstance(out["elapsed_s"], float)

    def test_failure_does_not_raise(self):
        with self._patch(fail_codes=("510880",)):
            out = self.ns.prewarm(["600519", "510880"], max_workers=2)

        self.assertEqual(len(self._calls), 2, "一只失败不能影响另一只被调用")
        self.assertEqual(out["requested"], 2)
        self.assertEqual(out["failed"], 1)
        self.assertEqual(out["scored"], 1, "剩余成功数照常计")
        self.assertEqual(out["timeout"], 0)

    def test_instrument_types_mapping(self):
        with self._patch():
            self.ns.prewarm(["510880"], {"510880": "etf_broad"}, max_workers=2)
        self.assertTrue(self._calls)
        self.assertEqual(self._calls[0][0], "510880")
        self.assertEqual(self._calls[0][1], "etf_broad", "6 位代码查表必须生效")

        # 键用带后缀的原始代码也要能查到
        self._calls.clear()
        with self._patch():
            self.ns.prewarm(["600519.SH"], {"600519.SH": "stock"}, max_workers=2)
        self.assertTrue(self._calls)
        self.assertEqual(self._calls[0][0], "600519", "提交给打分函数的是归一后的 6 位")
        self.assertEqual(self._calls[0][1], "stock")

        # 查不到 → None，不能瞎猜一个口径（口径是缓存键的一部分）
        self._calls.clear()
        with self._patch():
            self.ns.prewarm(["600036"], {"510880": "etf_broad"}, max_workers=2)
        self.assertEqual(self._calls[0][1], None)

    def test_timeout_is_bounded(self):
        start = time.monotonic()
        with self._patch(delay=0.3):
            out = self.ns.prewarm(["600001", "600002", "600003"],
                                  max_workers=2, timeout_s=0.05)
        elapsed = time.monotonic() - start

        self.assertLess(elapsed, 0.2,
                        "到 timeout_s 就必须返回，不能等 0.3s 的桩跑完")
        self.assertGreaterEqual(out["timeout"], 1, "没跑完的必须计进 timeout")
        self.assertEqual(out["requested"], 3)
        self.assertEqual(out["scored"] + out["failed"] + out["timeout"], 3,
                         "三桶必须闭合：每只标的落进且只落进一个")

    def test_empty_input(self):
        out = self.ns.prewarm([])
        self.assertEqual(out["requested"], 0)
        self.assertEqual(out["scored"], 0)
        self.assertEqual(out["failed"], 0)
        self.assertEqual(out["timeout"], 0)
        self.assertIsInstance(out["elapsed_s"], float)
        # None 也要能吃下（预热常从「没有候选」的路径上来）
        self.assertEqual(self.ns.prewarm(None)["requested"], 0)

    def test_log_line_uses_fixed_format(self):
        with self.assertLogs("backend.engine.news_sentiment", level="INFO") as cm:
            with self._patch():
                self.ns.prewarm(["600519"], max_workers=2)
        line = [r for r in cm.output if "新闻预热" in r]
        self.assertEqual(len(line), 1, "结束只打一条 INFO，便于盘前日志里 grep")
        self.assertRegex(line[0], r"新闻预热：请求 1 / 成功 1 / 失败 0 / 超时 0，耗时 \d+\.\d+s")


if __name__ == "__main__":
    unittest.main(verbosity=2)
