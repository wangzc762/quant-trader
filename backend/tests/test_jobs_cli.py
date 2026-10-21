"""任务 CLI 的运维子命令（`backfill` / `chip`）。

这两个子命令存在的理由：管理写接口默认关闭（`SCHEDULER_ADMIN_API=false`），
一次性写库操作过去只能手敲 `docker exec ... python -c`。2026-10 就因为没人
知道要敲，换手率历史只有 11 天，筹码因子连着几个月算不出东西。
"""
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from backend import jobs_cli


def _run(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = jobs_cli.main(argv)
    return rc, buf.getvalue()


class BackfillGuardTest(unittest.TestCase):
    def test_write_requires_yes(self):
        with mock.patch("backend.engine.metrics_ingest.backfill") as bf:
            rc, out = _run(["backfill", "--days", "30"])
        self.assertEqual(rc, 2)
        self.assertIn("--yes", out)
        bf.assert_not_called()

    def test_dry_run_does_not_write(self):
        with mock.patch("backend.engine.metrics_ingest.backfill") as bf:
            rc, out = _run(["backfill", "--dry-run", "--kinds", "basic"])
        self.assertEqual(rc, 0)
        self.assertIn("basic", out)
        bf.assert_not_called()

    def test_yes_calls_backfill(self):
        with mock.patch("backend.engine.metrics_ingest.backfill",
                        return_value={"done": 3}) as bf:
            rc, out = _run(["backfill", "--yes", "--days", "30",
                            "--kinds", "basic,fund_flow", "--force", "--json"])
        self.assertEqual(rc, 0)
        bf.assert_called_once_with(days=30, kinds=["basic", "fund_flow"], force=True)
        self.assertIn('"done": 3', out)


class ChipGuardTest(unittest.TestCase):
    def test_write_requires_yes(self):
        with mock.patch("backend.engine.chip_ingest.refresh") as rf:
            rc, out = _run(["chip"])
        self.assertEqual(rc, 2)
        self.assertIn("--yes", out)
        rf.assert_not_called()

    def test_dry_run_does_not_write(self):
        with mock.patch("backend.engine.chip_ingest.refresh") as rf:
            rc, _ = _run(["chip", "--dry-run"])
        self.assertEqual(rc, 0)
        rf.assert_not_called()

    def test_yes_calls_refresh(self):
        with mock.patch("backend.engine.chip_ingest.refresh",
                        return_value={"算出": 2, "ok": True}):
            rc, out = _run(["chip", "--yes"])
        self.assertEqual(rc, 0)
        self.assertIn("算出", out)


class ParserTest(unittest.TestCase):
    def test_subcommands_are_registered(self):
        parser = jobs_cli.build_parser()
        for name in ("list", "run", "status", "runs", "metrics", "backfill", "chip"):
            with self.subTest(name=name):
                args = parser.parse_args([name] + ([] if name not in
                                                   ("run", "status") else
                                                   {"run": ["x"], "status": ["y"]}[name]))
                self.assertEqual(args.command, name)


if __name__ == "__main__":
    unittest.main()
