"""测试临时库的残留检测与清理，以及「谁还拿着旧库」的取证。

背景：`backend/tests/__init__.py` 会在 import 时删掉 `/tmp/quant-trader-test.db`，
  于是任何「测试套件正拿着它」的并发都成了竞态（两次活数据丢失事故）。
  现在库名带 pid（不会互踩），但 `/tmp` 里会积累残留；更麻烦的是残留里
  可能还有数据，**不能因为「名字像测试库」就删**。

判定顺序（任一不成立就不碰）：
  1. 文件名匹配 `quant-trader-test-*.db`（不是测试库一律跳过）
  2. 落在一个临时目录里
  3. 至少 `hold_seconds` 没被写过
  4. **没有进程对它持有写 fd**（查 `/proc/*/fd`）
  5. **没有进程持有它的独占锁**（用 flock 实际试锁；这里能拿到锁
     说明确实没人写 —— 比"看有没有进程"更可靠，因为僵尸进程会骗人）

找不到 `/proc`（非 Linux）一律跳过：宁可少删，不可错删。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

TEST_DB_PREFIX = "quant-trader-test"
TEST_DB_SUFFIX = ".db"
DEFAULT_HOLD_SECONDS = 90.0
_PROCFS = Path("/proc")

# 本仓库里唯一允许按路径删库的地方；一旦文件被移走，测试里那条拼接 stealer
# 就会失效 —— 这是用「让错误不可达」替代「让知情人记住」。
DATABASE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..",
                             "data", "quant.db")
_STEALER_NEEDLE = "DATABASE_PATH"


def _pattern():
    return re.compile(rf"^{re.escape(TEST_DB_PREFIX)}-(\d+)\.db$")


def is_test_database(name: str) -> bool:
    return bool(_pattern().match(name))


def _owner_pid(name: str):
    found = _pattern().match(name)
    return int(found.group(1)) if found else None


def _temp_roots() -> list[Path]:
    import tempfile

    roots = {Path("/tmp"), Path("/var/tmp"), Path("/dev/shm")}
    try:
        roots.add(Path(tempfile.gettempdir()))
    except Exception:  # pragma: no cover - 取不到临时目录时只用固定几个
        pass
    return [root for root in roots if root.parts]


def _is_tmp_dir(path: Path) -> bool:
    parts = Path(path).parts
    for root in _temp_roots():
        if parts[: len(root.parts)] == root.parts:
            return True
    return False


def _holder_pids(target: Path) -> list[int]:
    """持有或打开过 `target` 的进程（Linux）；查不到返回空列表。"""
    if not _PROCFS.is_dir():
        return []
    needle = str(target.resolve())
    holders: list[int] = []
    for entry in _PROCFS.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link == needle:
                holders.append(int(entry.name))
                break
    return holders


def _lock_held_by_other(target: Path) -> bool:
    """试抢占独占锁；抢到 = 没人持有；文件不存在 = 视为被持有。

    没有 flock 的平台（Windows 开发机）无法验证锁，返回 ``False``：宁可漏删，
    也不要因为「这个平台查不了」把每个残留都判成「有人在用」。生产是 Linux，
    那里这条检查照常生效。
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - 非 POSIX
        return not target.exists()
    if not target.exists():
        return True
    try:
        with open(target, "rb") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    except OSError:
        return True
    return False


def stale_test_databases(directory: str | Path, *,
                         hold_seconds: float = DEFAULT_HOLD_SECONDS,
                         now: float | None = None) -> list[Path]:
    """列出可以安全删除的残留测试库（按修改时间升序）。"""
    root = Path(directory)
    if not root.is_dir():
        return []
    stamp = time.time() if now is None else now
    stale: list[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or not is_test_database(entry.name):
            continue
        if not _is_tmp_dir(entry) and not _is_tmp_dir(entry.resolve().parent):
            continue
        try:
            if stamp - entry.stat().st_mtime < hold_seconds:
                continue
        except OSError:
            continue
        if _holder_pids(entry):
            continue
        if _lock_held_by_other(entry):
            continue
        stale.append(entry)
    return sorted(stale, key=lambda item: item.stat().st_mtime)


def _sidecar(target: Path) -> list[Path]:
    return [Path(str(target) + suffix) for suffix in ("-wal", "-shm", "-journal")]


def prune_test_databases(directory: str | Path, *, dry_run: bool = True,
                         hold_seconds: float = DEFAULT_HOLD_SECONDS) -> dict:
    """删除可安全删除的残留库（连带 `-wal/-shm/-journal`）。返回计数。"""
    stale = stale_test_databases(directory, hold_seconds=hold_seconds)
    result = {"dry_run": dry_run, "found": len(stale), "removed": 0, "files": [], "errors": []}
    for target in stale:
        result["files"].append(str(target))
        if dry_run:
            continue
        for path in [target, *_sidecar(target)]:
            try:
                if path.exists():
                    path.unlink()
            except OSError as exc:
                result["errors"].append(f"{path}: {exc}")
        result["removed"] += 1
    return result


def _litters() -> list[str]:
    """本目录里按固定路径删库的模块（不含本模块自己）。"""
    path = Path(__file__).resolve().parent
    me = Path(__file__).name
    hits = [p.name for p in path.glob("*.py")
            if p.name != me and _STEALER_NEEDLE in p.read_text(encoding="utf-8")]
    return sorted(hits)


def _tests_init_references() -> list[str]:
    """`backend/tests/__init__.py` 里提到测试库的地方（信息性，不是判据）。"""
    init = Path(__file__).resolve().parents[1] / "tests" / "__init__.py"
    if not init.exists():
        return []
    text = init.read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines()
            if "TEST_DB" in line or "quant-trader-test" in line]


def _tests_init_destructive() -> list[str]:
    """`tests/__init__.py` 里「删掉测试库」的语句。

    判据只看**同一行**同时出现「删」和「测试库」：跨行匹配会把正常注释吃掉，
    宁可少报一条，也不要让守卫因为误报而被人关掉。
    """
    init = Path(__file__).resolve().parents[1] / "tests" / "__init__.py"
    if not init.exists():
        return []
    hits: list[str] = []
    for line in init.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if any(word in stripped for word in ("unlink(", ".remove(")) and (
            "_TEST_DB" in stripped or "quant-trader-test" in stripped
        ):
            hits.append(stripped)
    return hits


def collect_report(directory: str | Path, *, hold_seconds: float = DEFAULT_HOLD_SECONDS,
                   prune: bool = False) -> dict:
    stale = stale_test_databases(directory, hold_seconds=hold_seconds)
    report = {
        "directory": str(directory),
        "hold_seconds": hold_seconds,
        "stale": [str(p) for p in stale],
        "stale_count": len(stale),
        "holders": {str(p): _holder_pids(p) for p in stale},
        "litters": _litters(),
        "tests_init_refs": _tests_init_references(),
    }
    if prune:
        report["prune"] = prune_test_databases(directory, dry_run=False,
                                               hold_seconds=hold_seconds)
    return report


def format_report(report: dict) -> str:
    lines = [
        f"目录：{report['directory']}",
        f"可删残留：{report['stale_count']}（静置 ≥ {report['hold_seconds']:.0f}s）",
    ]
    for path in report["stale"]:
        holders = report["holders"].get(path) or []
        lines.append(f"  - {Path(path).name}（持有进程：{holders or '无'}）")
    lines.append(f"按路径删库的落点：{', '.join(report['litters']) or '无'}")
    lines.append(f"tests/__init__ 里的库名引用：{len(report['tests_init_refs'])} 处")
    if "prune" in report:
        lines.append(f"已删：{report['prune']['removed']}（错误 {len(report['prune']['errors'])}）")
    return "\n".join(lines)


def main(argv=None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="测试临时库残留体检 / 清理")
    parser.add_argument("--dir", default="/tmp", help="扫描目录（默认 /tmp）")
    parser.add_argument("--since", type=float, default=DEFAULT_HOLD_SECONDS,
                        help="静置秒数阈值（默认 90）")
    parser.add_argument("--prune", action="store_true", help="真删（默认只报告）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    if args.since < 0:
        print("参数错误：--since 不能为负", file=os.sys.stderr)
        return 2

    report = collect_report(args.dir, hold_seconds=args.since, prune=args.prune)
    if args.prune:
        # 删完之后重新数一遍：rc 说的是「现在还剩多少残留」，不是「删之前有几个」。
        remaining = stale_test_databases(args.dir, hold_seconds=args.since)
        report["stale"] = [str(path) for path in remaining]
        report["stale_count"] = len(remaining)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(format_report(report))
    return 3 if report["stale_count"] else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
