"""backup_verify 必须证明「备份真的存在、可读、是新的」。

背景（2026-10）：`BACKUP_TARGET` 一直没配，这个任务每天 02:00 记一条
skipped；而 scripts/backup.sh 也从没进过 crontab —— 从 2026-09-16 起一个月
没有新备份，却没有任何告警。原来的实现还有两个让验证变成摆设的毛病：

1. 按 mtime 取「最新文件」，而备份脚本会写 .sha256 边车和 manifest ——
   最后被验证的往往是一个几百字节的文本，不是备份包本身；
2. 只检查「文件存在且非空」，文件损坏、备份停跑都发现不了。

所以现在：只认数据扩展名、有边车就比对摘要、超过 BACKUP_MAX_AGE_HOURS 判失败。
跑法：docker exec quant-backend python -m unittest backend.tests.test_backup_verify -v
"""
import hashlib
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from backend.job_defs import _job_backup_verify


def _write(path: str, data: bytes, mtime: float | None = None) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        digest.update(fh.read())
    return digest.hexdigest()


class BackupVerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bkverify-")
        self.src = os.path.join(self.tmp, "data")
        self.dst = os.path.join(self.tmp, "backups")
        os.makedirs(self.src)
        os.makedirs(self.dst)
        self.env = {
            "BACKUP_SOURCE": self.src,
            "BACKUP_TARGET": self.dst,
            "BACKUP_MAX_AGE_HOURS": "48",
        }

    def tearDown(self):
        for root, dirs, files in os.walk(self.tmp, topdown=False):
            for name in files:
                os.unlink(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.tmp)

    def _run(self):
        with patch.dict(os.environ, self.env, clear=False):
            return _job_backup_verify({"dry_run": False})

    # ── 基础 ────────────────────────────────────────────────────────────
    def test_unconfigured_target_is_visible_not_skipped(self):
        # 「没配就跳过」会让漏配看起来像健康状态（2026-09 藏了一个月），
        # 所以必须报 partial，让 backup_failure 告警规则抓到。
        with patch.dict(os.environ, {**self.env, "BACKUP_TARGET": ""}, clear=False):
            result = _job_backup_verify({"dry_run": False})
        self.assertEqual(result.status, "partial")
        self.assertNotEqual(result.status, "skipped")
        self.assertIn("BACKUP_TARGET 未配置", result.warnings[0])
        stage = result.summary["stages"]["backup"]
        self.assertEqual(stage["status"], "failed")
        self.assertIn("等于没有备份", stage["detail"])

    def test_missing_dir_fails(self):
        with patch.dict(os.environ, {**self.env, "BACKUP_TARGET": os.path.join(self.tmp, "nope")},
                        clear=False):
            result = _job_backup_verify({"dry_run": False})
        self.assertEqual(result.status, "partial")
        stage = result.summary["stages"]["backup"]
        self.assertEqual(stage["status"], "failed")
        self.assertIn("备份目标不存在", stage["error"])

    # ── 选对文件（别被边车 / manifest 骗了）────────────────────────────
    def test_prefers_data_file_over_newer_sidecar(self):
        archive = os.path.join(self.dst, "quant-20261020-013000.tar.gz")
        _write(archive, b"x" * 1024, mtime=time.time() - 3600)
        _write(archive + ".sha256",
               f"{_sha256_of(archive)}  quant-20261020-013000.tar.gz\n".encode(),
               mtime=time.time() - 60)          # 边车更新
        _write(os.path.join(self.dst, "manifest.json"), b"{}", mtime=time.time() - 30)

        result = self._run()
        self.assertEqual(result.status, "succeeded")
        detail = result.summary["stages"]["backup"]["detail"]
        self.assertEqual(detail["verified_file"], "quant-20261020-013000.tar.gz")
        self.assertTrue(detail["digest_checked"])
        self.assertEqual(result.warnings, [])

    def test_newest_data_file_wins(self):
        old = os.path.join(self.dst, "quant-old.tar.gz")
        new = os.path.join(self.dst, "quant-new.sql")
        _write(old, b"a" * 100, mtime=time.time() - 7200)
        _write(new, b"b" * 100, mtime=time.time() - 120)
        detail = self._run().summary["stages"]["backup"]["detail"]
        self.assertEqual(detail["verified_file"], "quant-new.sql")

    # ── 损坏 / 过期必须报失败 ───────────────────────────────────────────
    def test_digest_mismatch_fails(self):
        archive = os.path.join(self.dst, "quant.tar.gz")
        _write(archive, b"payload")
        _write(archive + ".sha256", ("0" * 64 + "  quant.tar.gz\n").encode())

        result = self._run()
        stage = result.summary["stages"]["backup"]
        self.assertEqual(result.status, "partial")
        self.assertEqual(stage["status"], "failed")
        self.assertIn("摘要不匹配", stage["error"])

    def test_stale_backup_fails(self):
        archive = os.path.join(self.dst, "quant-old.tar.gz")
        _write(archive, b"payload", mtime=time.time() - 72 * 3600)

        result = self._run()
        stage = result.summary["stages"]["backup"]
        self.assertEqual(stage["status"], "failed")
        self.assertIn("超过 48 小时阈值", stage["error"])

    def test_fresh_backup_without_sidecar_warns(self):
        _write(os.path.join(self.dst, "quant.tar.gz"), b"payload", mtime=time.time() - 60)

        result = self._run()
        self.assertEqual(result.status, "succeeded")
        self.assertFalse(result.summary["stages"]["backup"]["detail"]["digest_checked"])
        self.assertTrue(any("边车" in w for w in result.warnings))

    def test_empty_target_fails(self):
        result = self._run()
        stage = result.summary["stages"]["backup"]
        self.assertEqual(stage["status"], "failed")
        self.assertIn("没有可验证的备份文件", stage["error"])


if __name__ == "__main__":
    unittest.main()
