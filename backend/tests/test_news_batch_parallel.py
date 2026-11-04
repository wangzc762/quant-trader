"""LLM 新闻批量研判的批间并发 + 可配批大小。

生产 cProfile（2026-11-04）：run_screening('sim') 118.3s，其中
`_apply_llm_news_assessment` 32.7s —— 15 只候选拆成 2 批，两次
`ChatOpenAI.invoke` 各 15.2s，串行跑满 30.4s。批与批之间没有数据依赖，可以
并发；但单批内的 prompt 必须逐字不变（把两批并成一个 prompt 会改变输出语义）。

同日真机实测：`新闻批量评估：批次=2 并发=2 墙钟=46.5s 单批=46.5/12.4s` —— 批间
并发已生效，瓶颈变成「每批塞进一个 prompt 的标的数」。所以批大小提成
`QT_NEWS_LLM_BATCH_SIZE`（默认 `NEWS_LLM_BATCH_SIZE` = 8 = 旧常量，只接受
5..200，坏值回退默认）。

这里钉住这些行为：
- 2 批各睡 0.2s，墙钟必须接近 0.2s 而不是 0.4s（并发生效）；
- 结果顺序仍按输入批次顺序（并发完成顺序不定）；
- 单批失败只降级那一批，其余照常返回，整体不抛；
- `QT_NEWS_LLM_WORKERS` 的坏值/越界值回退默认，单批不建线程池；
- 并发结果与「串行伪实现」逐字段相等；
- 批大小：默认值等于旧常量、env 合法值按 ceil 切批、坏值/越界回退默认、
  120 只 + N=30 出 4 批且并发仍受 `QT_NEWS_LLM_WORKERS`（上限 4）限制、
  默认配置下的切批/prompt/输出与旧实现逐字节相同、日志里有 `批大小=`。
"""
import contextlib
import json
import os
import re
import threading
import time
import unittest
from unittest import mock

from backend.engine import news_sentiment as ns


def _cand(code: str, n: int = 2) -> dict:
    return {
        "code": code,
        "name": f"标的{code}",
        "news_headlines": [
            {"title": f"{code} 新闻 {i}", "time": "2026-11-04 09:00:00"}
            for i in range(n)
        ],
    }


_CODE_IN_PROMPT = re.compile(r"【(\d{6})\s")


def _codes_in(prompt: str) -> list[str]:
    """从 prompt 里按出现顺序抠出本批的 6 位代码。"""
    return _CODE_IN_PROMPT.findall(prompt)


def _response_for(prompt: str) -> str:
    """按 prompt 里出现的标的顺序，造一份合法的 LLM 返回。"""
    items = [
        {
            "code": code,
            "sentiment": "偏多" if i % 2 == 0 else "中性",
            "risk_flag": False,
            "summary": f"{code} 简报",
        }
        for i, code in enumerate(_codes_in(prompt))
    ]
    return json.dumps(items, ensure_ascii=False)


class ParallelBatchesTest(unittest.TestCase):
    def test_two_slow_batches_run_concurrently_and_keep_order(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        calls: list[str] = []

        def slow_llm(prompt):
            calls.append(prompt)
            time.sleep(0.2)
            return _response_for(prompt)

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=slow_llm):
            t0 = time.perf_counter()
            result = ns.llm_batch_news_assessment(candidates)
            elapsed = time.perf_counter() - t0

        self.assertEqual(len(calls), 2, "9 只标的必须拆成 2 批、每批一次调用")
        self.assertLess(elapsed, 0.35,
                        f"2 批各 sleep 0.2s，串行约 0.4s；实际 {elapsed:.3f}s")
        self.assertEqual(list(result), [c["code"] for c in candidates],
                         "结果顺序必须与输入批次顺序一致")

    def test_one_batch_failure_degrades_only_that_batch(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        failed_code = candidates[-1]["code"]

        def flaky_llm(prompt):
            if failed_code in _codes_in(prompt):
                raise RuntimeError("上游 429 限流 " + "x" * 300)
            return _response_for(prompt)

        with mock.patch.object(ns, "_call_news_llm", side_effect=flaky_llm), \
                self.assertLogs("backend.engine.news_sentiment", level="WARNING") as logs:
            result = ns.llm_batch_news_assessment(candidates)

        self.assertNotIn(failed_code, result)
        self.assertEqual(len(result), ns._NEWS_BATCH_SIZE,
                         "另一批的 8 只必须照常返回")
        joined = "\n".join(logs.output)
        self.assertIn("RuntimeError", joined, "失败 warning 必须带异常类型")
        self.assertIn("上游 429 限流", joined)
        self.assertNotIn("x" * 201, joined, "异常消息必须截断到 200 字符")

    def test_all_batches_failing_returns_empty_without_raising(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=TimeoutError("timed out")):
            result = ns.llm_batch_news_assessment(candidates)
        self.assertEqual(result, {}, "全部失败按原语义返回空 dict，不向上抛")

    def test_bad_worker_env_falls_back_to_default_without_raising(self):
        candidates = [_cand("510050")]
        for raw in ("0", "-1", "abc", "99", "", "2.5"):
            with self.subTest(raw=raw), \
                    mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": raw}), \
                    mock.patch.object(ns, "_call_news_llm", return_value="[]"):
                self.assertEqual(ns._resolve_news_llm_workers(5),
                                 ns._NEWS_LLM_DEFAULT_WORKERS,
                                 f"{raw!r} 必须回退默认 2")
                self.assertEqual(ns.llm_batch_news_assessment(candidates), {})

    def test_valid_worker_env_is_honored_and_capped_by_batch_count(self):
        candidates = [_cand("510050")]
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "4"}):
            self.assertEqual(ns._resolve_news_llm_workers(5), 4)
            self.assertEqual(ns._resolve_news_llm_workers(2), 2)
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "1"}), \
                mock.patch.object(ns, "_call_news_llm", return_value="[]"):
            self.assertEqual(ns._resolve_news_llm_workers(5), 1)
            self.assertEqual(ns.llm_batch_news_assessment(candidates), {})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QT_NEWS_LLM_WORKERS", None)
            self.assertEqual(ns._resolve_news_llm_workers(5),
                             ns._NEWS_LLM_DEFAULT_WORKERS)

    def test_single_batch_does_not_create_thread_pool(self):
        payload = json.dumps(
            [{"code": "510050", "sentiment": "偏多",
              "risk_flag": False, "summary": "资金流入"}],
            ensure_ascii=False)
        with mock.patch.object(ns, "_call_news_llm", return_value=payload), \
                mock.patch.object(ns, "ThreadPoolExecutor") as pool:
            result = ns.llm_batch_news_assessment([_cand("510050")])

        pool.assert_not_called()
        self.assertEqual(result, {"510050": {"sentiment": "偏多",
                                             "risk_flag": False,
                                             "summary": "资金流入"}})

    def test_matches_serial_reference_field_by_field(self):
        candidates = [_cand(f"51{i:04d}") for i in range(17)]

        def serial_reference(cands):
            """旧实现的逐字复刻：顺序 for 批 + 同样的解析/合并。"""
            blocks = ns._collect_news_blocks(cands)
            out: dict[str, dict] = {}
            for i in range(0, len(blocks), ns._NEWS_BATCH_SIZE):
                chunk = blocks[i:i + ns._NEWS_BATCH_SIZE]
                codes = [code for code, _ in chunk]
                prompt = ns._build_news_prompt([blk for _, blk in chunk], codes)
                items = ns._parse_news_items(_response_for(prompt))
                for item in items:
                    code = str(item.get("code", "")).split(".")[0].zfill(6)
                    if code not in codes:
                        continue
                    out[code] = {
                        "sentiment": item.get("sentiment", "中性"),
                        "risk_flag": bool(item.get("risk_flag", False)),
                        "summary": str(item.get("summary", ""))[:60],
                    }
            return out

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=_response_for):
            parallel = ns.llm_batch_news_assessment(candidates)

        serial = serial_reference(candidates)
        self.assertEqual(parallel, serial, "并发结果必须与串行伪实现逐字段相等")
        self.assertEqual(list(parallel), list(serial), "dict 顺序也必须一致")

    def test_timing_log_line(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=_response_for), \
                self.assertLogs("backend.engine.news_sentiment", level="INFO") as logs:
            ns.llm_batch_news_assessment(candidates)

        line = next(x for x in logs.output if "新闻批量评估：" in x)
        # 2026-11-04：日志新增「批大小=」字段（紧跟「批次=」之后），其余字段顺序不变
        self.assertRegex(
            line,
            r"新闻批量评估：批次=2 批大小=8 并发=2 墙钟=\d+\.\d+s "
            r"单批=\d+\.\d/\d+\.\ds 失败=0")

    def test_headlines_are_collected_before_dispatch_once_per_candidate(self):
        # _HEADLINES_CACHE_TTL 那一层仍由 _collect_news_blocks 在提交线程池之前
        # 串行走 score_news_sentiment，并发只发生在 LLM 调用上，缓存写入路径不变。
        candidates = [{"code": "510050", "name": "50ETF"},
                      {"code": "510300", "name": "300ETF"}]

        def fake_score(code, instrument_type=None):
            return {"headlines": [{"title": "资金净流入", "time": "2026-11-04"}]}

        payload = json.dumps(
            [{"code": "510050", "sentiment": "偏多",
              "risk_flag": False, "summary": "ok"},
             {"code": "510300", "sentiment": "中性",
              "risk_flag": False, "summary": "ok"}],
            ensure_ascii=False)
        with mock.patch.object(ns, "score_news_sentiment",
                               side_effect=fake_score) as score, \
                mock.patch.object(ns, "_call_news_llm", return_value=payload):
            result = ns.llm_batch_news_assessment(candidates)

        self.assertEqual(score.call_count, 2, "每只缺标题的候选只走一次打分入口")
        self.assertEqual([c.args[0] for c in score.call_args_list],
                         ["510050", "510300"], "打分仍按输入顺序、在派发之前完成")
        self.assertEqual(set(result), {"510050", "510300"})


# ═══════════════════════════════════════════════════════════════════════
#  批大小可配（NEWS_LLM_BATCH_SIZE / QT_NEWS_LLM_BATCH_SIZE）
# ═══════════════════════════════════════════════════════════════════════

# 改动前 news_sentiment._NEWS_BATCH_SIZE 的字面量，冻结在此当作「旧行为」基准。
# 不用 ns._NEWS_BATCH_SIZE 是因为那会跟着被测代码一起变 —— 快照就没意义了。
_LEGACY_BATCH_SIZE = 8

_NEWS_ENV_KEYS = ("QT_NEWS_LLM_BATCH_SIZE", "QT_NEWS_LLM_WORKERS")


@contextlib.contextmanager
def _news_env(**values):
    """临时设这两个环境变量：先清掉外部残留，退出时按原样恢复。"""
    saved = {k: os.environ.get(k) for k in _NEWS_ENV_KEYS}
    try:
        for k in _NEWS_ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in values.items():
            os.environ[k] = str(v)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _cands(n: int) -> list[dict]:
    return [_cand(f"51{i:04d}") for i in range(n)]


def _legacy_batches(blocks, size: int = _LEGACY_BATCH_SIZE):
    """旧实现的逐字复刻：``for i in range(0, len(blocks), N)`` + 同一份 prompt 构造。"""
    batches = []
    for i in range(0, len(blocks), size):
        chunk = blocks[i:i + size]
        codes = [code for code, _ in chunk]
        batches.append((codes, ns._build_news_prompt([blk for _, blk in chunk], codes)))
    return batches


def _merge_reference(batches, response):
    """按批次顺序合并的参考实现（与 llm_batch_news_assessment 的合并段同构）。"""
    out: dict[str, dict] = {}
    for codes, prompt in batches:
        for item in ns._parse_news_items(response(prompt)):
            code = str(item.get("code", "")).split(".")[0].zfill(6)
            if code not in codes:
                continue
            out[code] = {
                "sentiment": item.get("sentiment", "中性"),
                "risk_flag": bool(item.get("risk_flag", False)),
                "summary": str(item.get("summary", ""))[:60],
            }
    return out


def _log_line(logs) -> str:
    return next(x for x in logs.output if "新闻批量评估：" in x)


class BatchSizeConfigTest(unittest.TestCase):
    def test_default_batch_size_equals_legacy_constant(self):
        """① 默认值必须等于旧常量；``NEWS_LLM_BATCH_SIZE`` 与旧名指向同一值。"""
        self.assertEqual(ns.NEWS_LLM_BATCH_SIZE, _LEGACY_BATCH_SIZE,
                         "新常量的默认值必须等于改动前的 8")
        self.assertEqual(ns._NEWS_BATCH_SIZE, _LEGACY_BATCH_SIZE,
                         "旧常量名必须保留且仍等于 8（现有 9 条测试按它取默认）")

        with _news_env():
            self.assertEqual(ns._resolve_news_batch_size(), _LEGACY_BATCH_SIZE,
                             "不设环境变量时必须回退旧常量")
        with _news_env(QT_NEWS_LLM_BATCH_SIZE=""):
            self.assertEqual(ns._resolve_news_batch_size(), _LEGACY_BATCH_SIZE,
                             "空串按未配置处理，不抛异常")

    def test_valid_batch_size_env_is_honored_and_splits_by_ceil(self):
        """② 合法值 5/30/200 生效，批数 = ceil(60/N)，日志同步反映。"""
        candidates = _cands(60)
        for raw, expected_batches in (("5", 12), ("30", 2), ("200", 1)):
            with self.subTest(raw=raw), \
                    _news_env(QT_NEWS_LLM_BATCH_SIZE=raw,
                              QT_NEWS_LLM_WORKERS="2"), \
                    mock.patch.object(ns, "_call_news_llm",
                                      side_effect=_response_for), \
                    self.assertLogs("backend.engine.news_sentiment",
                                    level="INFO") as logs:
                self.assertEqual(ns._resolve_news_batch_size(), int(raw))
                result = ns.llm_batch_news_assessment(candidates)

            self.assertEqual(expected_batches, -(-60 // int(raw)),
                             "用例自身的期望值必须是 ceil(60/N)")
            self.assertEqual(len(result), 60, "所有标的都要被覆盖，一只不丢")
            self.assertEqual(list(result),
                             [c["code"] for c in candidates],
                             "默认假响应按 prompt 顺序返回，合并结果就是输入顺序")
            self.assertIn(f"批次={expected_batches} 批大小={int(raw)} ",
                          _log_line(logs))

    def test_bad_batch_size_env_falls_back_to_default_without_raising(self):
        """③ 越界（4/201）与脏值（abc/空/True/2.5…）一律回退默认 8。"""
        candidates = _cands(_LEGACY_BATCH_SIZE + 1)   # 默认 8 → 恰好 2 批
        for raw in ("4", "201", "abc", "", "   ", "True", "true", "2.5",
                    "0", "-1"):
            with self.subTest(raw=raw), \
                    _news_env(QT_NEWS_LLM_BATCH_SIZE=raw,
                              QT_NEWS_LLM_WORKERS="2"), \
                    mock.patch.object(ns, "_call_news_llm",
                                      side_effect=_response_for), \
                    self.assertLogs("backend.engine.news_sentiment",
                                    level="INFO") as logs:
                self.assertEqual(ns._resolve_news_batch_size(),
                                 _LEGACY_BATCH_SIZE,
                                 f"{raw!r} 必须回退默认 8，且不抛异常")
                result = ns.llm_batch_news_assessment(candidates)

            self.assertEqual(len(result), _LEGACY_BATCH_SIZE + 1)
            self.assertIn("批次=2 批大小=8 ", _log_line(logs),
                          f"{raw!r} 下的切批必须与默认配置一致")

        # 真正的布尔对象（不是字符串 "True"）：int(True) == 1 不能被当成合法批大小
        with mock.patch.object(ns.os, "environ",
                               {"QT_NEWS_LLM_BATCH_SIZE": True}):
            self.assertEqual(ns._resolve_news_batch_size(), _LEGACY_BATCH_SIZE)

    def test_120_codes_with_batch_size_30_gives_4_batches_and_capped_concurrency(self):
        """④ 120 只 + N=30 → 4 批；并发仍 = min(QT_NEWS_LLM_WORKERS, 4)。"""
        candidates = _cands(120)
        real_runner = ns._run_news_batches_concurrently

        for raw_workers, expected_workers in (("2", 2), ("4", 4), ("99", 2)):
            with self.subTest(workers=raw_workers):
                peak = {"now": 0, "max": 0}
                lock = threading.Lock()
                record: dict = {}

                def spy(batches, workers, _real=real_runner):
                    record["workers"] = workers
                    record["batches"] = len(batches)
                    return _real(batches, workers)

                def fake_llm(prompt):
                    with lock:
                        peak["now"] += 1
                        peak["max"] = max(peak["max"], peak["now"])
                    time.sleep(0.15)
                    try:
                        return _response_for(prompt)
                    finally:
                        with lock:
                            peak["now"] -= 1

                with _news_env(QT_NEWS_LLM_BATCH_SIZE="30",
                               QT_NEWS_LLM_WORKERS=raw_workers), \
                        mock.patch.object(ns, "_run_news_batches_concurrently",
                                          side_effect=spy), \
                        mock.patch.object(ns, "_call_news_llm",
                                          side_effect=fake_llm), \
                        self.assertLogs("backend.engine.news_sentiment",
                                        level="INFO") as logs:
                    result = ns.llm_batch_news_assessment(candidates)

                self.assertEqual(record, {"workers": expected_workers,
                                          "batches": 4},
                                 "120/30 必须切 4 批；99 这类越界 worker 回退默认 2")
                self.assertEqual(len(result), 120)
                self.assertLessEqual(peak["max"], expected_workers,
                                     "同时在跑的批次不能超过并发上限")
                self.assertGreaterEqual(peak["max"], 2,
                                        "4 批 / 2+ 线程必须真的并发起来")
                self.assertIn(f"批次=4 批大小=30 并发={expected_workers} ",
                              _log_line(logs))

    def test_default_batching_is_byte_identical_to_legacy_implementation(self):
        """⑤ 默认配置下切批、prompt、合并结果与旧实现逐字节相同。"""
        candidates = _cands(120)
        blocks = ns._collect_news_blocks(candidates)
        self.assertEqual(len(blocks), 120)

        with _news_env():
            batch_size = ns._resolve_news_batch_size()
            new_batches = []
            for chunk in ns._chunk_news_blocks(blocks, batch_size):
                codes = [code for code, _ in chunk]
                new_batches.append(
                    (codes, ns._build_news_prompt([blk for _, blk in chunk], codes)))
            legacy = _legacy_batches(blocks)

            self.assertEqual(batch_size, _LEGACY_BATCH_SIZE)
            self.assertEqual(len(new_batches), -(-120 // _LEGACY_BATCH_SIZE))
            self.assertEqual(len(new_batches), 15)
            self.assertEqual(len(legacy), 15)
            # codes 列表与 prompt 文本都必须逐字节相同
            self.assertEqual(new_batches, legacy)

            with mock.patch.object(ns, "_call_news_llm",
                                   side_effect=_response_for):
                result = ns.llm_batch_news_assessment(candidates)

        expected = _merge_reference(legacy, _response_for)
        self.assertEqual(len(result), 120)
        self.assertEqual(list(result), list(expected), "dict 顺序也必须一致")
        self.assertEqual(json.dumps(result, ensure_ascii=False),
                         json.dumps(expected, ensure_ascii=False),
                         "默认配置下的输出必须是旧实现的逐字节快照")

    def test_batch_size_appears_in_timing_log_after_batch_count(self):
        """⑥ 日志里有 `批大小=`，且紧跟 `批次=`，其余字段顺序不变。"""
        candidates = _cands(ns._NEWS_BATCH_SIZE + 1)
        with _news_env(QT_NEWS_LLM_WORKERS="2"), \
                mock.patch.object(ns, "_call_news_llm", side_effect=_response_for), \
                self.assertLogs("backend.engine.news_sentiment",
                                level="INFO") as logs:
            ns.llm_batch_news_assessment(candidates)

        line = _log_line(logs)
        self.assertIn("批大小=8", line)
        self.assertLess(line.index("批次="), line.index("批大小="),
                        "批大小必须排在批次之后")
        self.assertLess(line.index("批大小="), line.index("并发="),
                        "批大小必须排在并发之前，其余字段顺序不动")
        self.assertRegex(
            line,
            r"新闻批量评估：批次=2 批大小=8 并发=2 墙钟=\d+\.\d+s "
            r"单批=\d+\.\d/\d+\.\ds 失败=0")

    def test_merged_result_matches_serial_reference_under_smaller_batch_size(self):
        """⑦ 改了批大小之后，打分结果仍按输入顺序合并、与串行实现逐字段相等。"""
        candidates = _cands(23)

        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                def fake_llm(prompt, _reverse=reverse):
                    items = json.loads(_response_for(prompt))
                    if _reverse:            # 模型把同一批的顺序打乱，合并顺序不能跟着乱
                        items.reverse()
                    return json.dumps(items, ensure_ascii=False)

                with _news_env(QT_NEWS_LLM_BATCH_SIZE="5",
                               QT_NEWS_LLM_WORKERS="2"), \
                        mock.patch.object(ns, "_call_news_llm",
                                          side_effect=fake_llm):
                    parallel = ns.llm_batch_news_assessment(candidates)

                blocks = ns._collect_news_blocks(candidates)
                batches = []
                for chunk in ns._chunk_news_blocks(blocks, 5):
                    codes = [code for code, _ in chunk]
                    batches.append(
                        (codes, ns._build_news_prompt([blk for _, blk in chunk],
                                                      codes)))
                self.assertEqual(len(batches), 5, "ceil(23/5) == 5")
                serial = _merge_reference(batches, fake_llm)

                self.assertEqual(parallel, serial, "必须与串行伪实现逐字段相等")
                self.assertEqual(list(parallel), list(serial))
                if not reverse:
                    self.assertEqual(list(parallel),
                                     [c["code"] for c in candidates],
                                     "默认响应顺序下，合并顺序就是输入顺序")

    def test_chunk_helper_never_produces_empty_or_oversized_batch(self):
        """切批原语的边界：空输入 / 非法批大小都不能抛，也不能吞掉标的。"""
        self.assertEqual(ns._chunk_news_blocks([], 8), [])
        blocks = [("000001", "a"), ("000002", "b")]
        self.assertEqual(ns._chunk_news_blocks(blocks, 1),
                         [[blocks[0]], [blocks[1]]])
        self.assertEqual(ns._chunk_news_blocks(blocks, 0),
                         [[blocks[0]], [blocks[1]]], "0 按 1 处理，不能步长为 0")
        self.assertEqual(ns._chunk_news_blocks(blocks, "abc"),
                         [[blocks[0]], [blocks[1]]])
        self.assertEqual(ns._chunk_news_blocks(blocks, 200), [blocks])


if __name__ == "__main__":
    unittest.main(verbosity=2)
