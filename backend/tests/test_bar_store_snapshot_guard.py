# -*- coding: utf-8 -*-
"""实验快照默认拒写：`write_allowed()` 与 `save_bars()` 的那道闸。

只测闸门本身，不连 Mongo、不碰真实集合：所有 `save_bars()` 用例都把
`bar_store._coll` 换成 Mock，被拦的用例还要反过来断言它一次都没被调用。

背景（2026-11-20 实测）：`COLL` 是导入期常量，回测补数据时 `save_bars()`
察觉不到自己写的是冻结快照，于是 790 份 `date > 2026-11-06` 的线上行情被写进
`daily_bars_frozen`，涉及 195 个代码。
"""
import contextlib
import os
import unittest
from unittest import mock

import pandas as pd

from backend.engine import bar_store as bs


_UNSET = object()


@contextlib.contextmanager
def _without_allow_env():
    """临时移除开闸变量。

    `mock.patch.dict` 只能设置/覆盖键，删不掉一个「师傅机器上恰好已经设了」
    的环境变量；这里先摘掉再放回，保证「无变量」用例在任何 shell 下都成立。
    """
    old = os.environ.pop(bs.ALLOW_SNAPSHOT_WRITE_ENV, _UNSET)
    try:
        yield
    finally:
        if old is not _UNSET:
            os.environ[bs.ALLOW_SNAPSHOT_WRITE_ENV] = old


def _df(date="2026-11-09"):
    return pd.DataFrame({
        "date": [date],
        "open": [10.0], "high": [10.5], "low": [9.8],
        "close": [10.2], "volume": [1000.0], "amount": [10200.0],
    })


class BarStoreSnapshotGuardCase(unittest.TestCase):
    """公共复位：集合名与「已告警」标记都是模块级状态，会串到别的用例。"""

    def setUp(self):
        # 默认钉在线上集合；快照用例自己改成 daily_bars_frozen。
        patcher = mock.patch.object(bs, "COLL", bs.LIVE_COLLECTION)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, bs, "_write_warned", False)


class BarStoreSnapshotGuardWriteAllowed(BarStoreSnapshotGuardCase):
    def test_constants_pin_the_contract(self):
        # 这三个值是跨文件/跨脚本的约定（绕闸脚本靠它们），写错就等于没有闸。
        self.assertEqual(bs.LIVE_COLLECTION, "daily_bars")
        self.assertEqual(bs.ALLOW_SNAPSHOT_WRITE_ENV,
                         "QUANT_BARS_ALLOW_SNAPSHOT_WRITE")
        self.assertIs(bs._write_warned, False)

    def test_live_collection_allowed_even_when_env_is_zero(self):
        bs._write_warned = False
        with mock.patch.dict(os.environ,
                             {bs.ALLOW_SNAPSHOT_WRITE_ENV: "0"}, clear=False):
            with self.assertNoLogs("backend.engine.bar_store", level="WARNING"):
                self.assertTrue(bs.write_allowed())
                self.assertTrue(bs.write_allowed())
        self.assertFalse(bs._write_warned)

    def test_live_collection_does_not_read_env_at_all(self):
        class _ExplodingEnv(dict):
            def get(self, *args, **kwargs):
                raise AssertionError("线上集合不该读环境变量")

            def __getitem__(self, key):
                raise AssertionError("线上集合不该读环境变量")

        with mock.patch.object(bs.os, "environ", _ExplodingEnv()):
            self.assertTrue(bs.write_allowed())

    def test_snapshot_without_env_denies_and_warns_once(self):
        bs._write_warned = False
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                self.assertLogs("backend.engine.bar_store", level="WARNING") as cm:
            self.assertFalse(bs.write_allowed())
            self.assertFalse(bs.write_allowed())
        # 只告警一次：回测每写一只标的刷一行会把日志淹掉。
        self.assertEqual(len(cm.records), 1)
        msg = cm.output[0]
        self.assertIn("daily_bars_frozen", msg)      # 带集合名，能看出写的是哪份
        self.assertIn("daily_bars", msg)             # 说明线上集合是哪个
        self.assertIn("已拒写", msg)
        self.assertIn("QUANT_BARS_ALLOW_SNAPSHOT_WRITE=1", msg)
        self.assertTrue(bs._write_warned)

    def test_snapshot_truthy_env_allows(self):
        for value in ("1", "true", "YES", "on", "  True  "):
            with self.subTest(value=value), \
                    mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                    mock.patch.dict(os.environ,
                                    {bs.ALLOW_SNAPSHOT_WRITE_ENV: value},
                                    clear=False):
                self.assertTrue(bs.write_allowed())

    def test_snapshot_falsy_env_denies(self):
        for value in ("0", "no", "", "   ", "2"):
            bs._write_warned = False      # 每个值都独立复现「拒写」这一步
            with self.subTest(value=value), \
                    mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                    mock.patch.dict(os.environ,
                                    {bs.ALLOW_SNAPSHOT_WRITE_ENV: value},
                                    clear=False), \
                    self.assertLogs("backend.engine.bar_store",
                                    level="WARNING") as cm:
                self.assertFalse(bs.write_allowed())
                self.assertTrue(bs._write_warned)
                self.assertEqual(len(cm.records), 1)

    def test_snapshot_reads_env_at_call_time_not_import_time(self):
        # 同一个进程里先只读跑批、再显式开闸补数据：值必须在调用时读，
        # 缓存成模块常量的话第二次调用仍会拒写。
        bs._write_warned = False
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                self.assertLogs("backend.engine.bar_store", level="WARNING"):
            self.assertFalse(bs.write_allowed())
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                mock.patch.dict(os.environ,
                                {bs.ALLOW_SNAPSHOT_WRITE_ENV: "1"}, clear=False):
            self.assertTrue(bs.write_allowed())

    def test_warning_repeats_after_flag_reset(self):
        # `_write_warned` 是可复位的模块状态：长驻进程里换一次集合、或运维
        # 手工复位后，还应该能再看到一次告警（不是一次性的永久静音）。
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                self.assertLogs("backend.engine.bar_store", level="WARNING") as first:
            self.assertFalse(bs.write_allowed())
        self.assertEqual(len(first.records), 1)

        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                mock.patch("backend.engine.bar_store.logger.warning") as warning:
            self.assertFalse(bs.write_allowed())
        warning.assert_not_called()

        bs._write_warned = False
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                self.assertLogs("backend.engine.bar_store", level="WARNING") as again:
            self.assertFalse(bs.write_allowed())
        self.assertEqual(len(again.records), 1)


class BarStoreSnapshotGuardSaveBars(BarStoreSnapshotGuardCase):
    def test_blocked_snapshot_returns_zero_without_touching_collection(self):
        bs._write_warned = False
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                mock.patch.object(bs, "_coll") as coll, \
                self.assertLogs("backend.engine.bar_store", level="WARNING") as cm:
            self.assertEqual(bs.save_bars("600519", _df()), 0)
        # 被拦时连库都不碰：不建索引、不读已有行、不 upsert。
        coll.assert_not_called()
        self.assertEqual(len(cm.records), 1)

    def test_blocked_empty_df_returns_zero_without_warning(self):
        # 闸门在「空 df / 无 date 列」早退检查之后：空写入本来就是 0 且静默，
        # 不该因为集合名是快照就多打一条告警。
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                _without_allow_env(), \
                mock.patch.object(bs, "_coll") as coll, \
                self.assertNoLogs("backend.engine.bar_store", level="WARNING"):
            self.assertEqual(bs.save_bars("600519", None), 0)
            self.assertEqual(bs.save_bars("600519", pd.DataFrame()), 0)
            self.assertEqual(bs.save_bars("600519", pd.DataFrame({"date": []})), 0)
        coll.assert_not_called()

    def test_live_collection_passes_gate_to_collection(self):
        # 正向对照：线上集合不受影响，照旧走到 _coll()（这里返回 None → 0）。
        with mock.patch.object(bs, "COLL", bs.LIVE_COLLECTION), \
                mock.patch.dict(os.environ,
                                {bs.ALLOW_SNAPSHOT_WRITE_ENV: "0"}, clear=False), \
                mock.patch.object(bs, "_coll", return_value=None) as coll, \
                self.assertNoLogs("backend.engine.bar_store", level="WARNING"):
            self.assertEqual(bs.save_bars("600519", _df()), 0)
        coll.assert_called_once_with()

    def test_allowed_snapshot_passes_gate_to_collection(self):
        # 显式开闸后快照也能写：闸门只改默认值，不是把这条路封死。
        bs._write_warned = False
        with mock.patch.object(bs, "COLL", "daily_bars_frozen"), \
                mock.patch.dict(os.environ,
                                {bs.ALLOW_SNAPSHOT_WRITE_ENV: "yes"}, clear=False), \
                mock.patch.object(bs, "_coll", return_value=None) as coll, \
                self.assertNoLogs("backend.engine.bar_store", level="WARNING"):
            self.assertEqual(bs.save_bars("600519", _df()), 0)
        coll.assert_called_once_with()
        self.assertFalse(bs._write_warned)


if __name__ == "__main__":
    unittest.main()
