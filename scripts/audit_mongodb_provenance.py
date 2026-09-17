#!/usr/bin/env python3
"""MongoDB 数据归属只读审计（规格书 §5.1）。

**只读脚本**。它回答一个问题：旧容器 `mongodb_container` 的卷
`mongo_quant_data` 与测试容器 `qt-test-mongo` 的卷是否是同一份数据？

严格禁止（规格书 §5.1 逐条）：
- 启动 `mongodb_container`；
- 对 `mongo_quant_data` 执行 `mongod --repair`；
- 把旧卷挂给另一个可写 MongoDB；
- 输出密码、连接串、API Key、完整文档内容；
- 修改容器、网络、卷、文件权限或时间戳；
- 以测试 MongoDB 的集合内容推断它就是生产数据。

用法（服务器本机）：
    python scripts/audit_mongodb_provenance.py
    python scripts/audit_mongodb_provenance.py --output data/audit/
    python scripts/audit_mongodb_provenance.py --json     # 只输出 JSON 到 stdout

退出码：0 = 成功产出报告（无论结论如何）；2 = 环境不具备（无 docker CLI 等）。
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SHANGHAI = timezone(timedelta(hours=8))

OLD_CONTAINER = "mongodb_container"
OLD_VOLUME = "mongo_quant_data"
TEST_CONTAINER = "qt-test-mongo"

# 秘密扫描：这些模式出现在输出里就说明泄漏了
_SECRET_PATTERNS = (
    re.compile(r"(?i)(password|passwd|pwd|token|secret|api[_-]?key)\s*[=:]\s*\S+"),
    re.compile(r"(?i)\b(mongodb(?:\+srv)?|mysql|redis|postgres(?:ql)?)://[^\s\"']+"),
    re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]{8,}"),
)

_FORBIDDEN_SUBSTRINGS = ("/data/db", "mongod --repair", "--repair")


def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """跑一条只读命令。绝不拼接 shell，绝不回显敏感环境。"""
    if not shutil.which(cmd[0]):
        return 127, "", f"{cmd[0]} 不可用"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "命令超时"
    except Exception as e:
        return 1, "", f"{type(e).__name__}: {e}"


def _run_json(cmd: list[str]) -> object | None:
    """跑 `docker inspect --format '{{json .}}'` 之类的命令并解析 JSON。"""
    code, out, _ = _run(cmd)
    if code != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except (ValueError, TypeError):
        return None


def scrub(text: str) -> str:
    """抹掉可能夹带的凭据。"""
    out = str(text or "")
    out = _SECRET_PATTERNS[1].sub("***", out)
    out = _SECRET_PATTERNS[2].sub(lambda m: m.group(1) + " ***", out)
    out = _SECRET_PATTERNS[0].sub(lambda m: m.group(1) + "=***", out)
    return out


# ── 采集 ────────────────────────────────────────────────────────────────────

def collect_container(name: str) -> dict:
    """容器元数据（只读 inspect）。"""
    code, out, err = _run(["docker", "inspect", name])
    if code != 0:
        return {"available": False, "error": scrub(err.strip())[:200]}

    try:
        info = json.loads(out)[0]
    except (ValueError, IndexError, TypeError):
        return {"available": False, "error": "inspect 输出无法解析"}

    state = info.get("State") or {}
    host = info.get("HostConfig") or {}
    net = info.get("NetworkSettings") or {}

    mounts = []
    for m in info.get("Mounts") or []:
        mounts.append({
            "type": m.get("Type"),
            "name": m.get("Name"),
            "destination": m.get("Destination"),
            "source": _short_source(m.get("Source")),
            "rw": bool(m.get("RW")),
            "mode": m.get("Mode"),
        })

    return {
        "available": True,
        "id": (info.get("Id") or "")[:12],
        "image": info.get("Config", {}).get("Image"),
        "image_id": (info.get("Image") or "")[:19],
        "created": info.get("Created"),
        "status": state.get("Status"),
        "started_at": state.get("StartedAt"),
        "finished_at": state.get("FinishedAt"),
        "exit_code": state.get("ExitCode"),
        "restart_policy": (host.get("RestartPolicy") or {}).get("Name"),
        "networks": sorted((net.get("Networks") or {}).keys()),
        "mounts": mounts,
    }


def _short_source(src) -> str:
    """卷源路径只保留尾部特征，避免把宿主机完整路径写进报告。"""
    if not src:
        return ""
    s = str(src)
    if "/volumes/" in s:
        return "docker-volume:" + s.split("/volumes/")[-1]
    if "/var/lib/docker" in s:
        return "docker-internal:" + s.rsplit("/", 1)[-1][:16]
    return s[:40]


def collect_volume(name: str) -> dict:
    """卷元数据：创建时间、标签、挂载点摘要。不统计文件数（可能极慢）。"""
    code, out, err = _run(["docker", "volume", "inspect", name])
    if code != 0:
        return {"available": False, "error": scrub(err.strip())[:200]}
    try:
        info = json.loads(out)[0]
    except (ValueError, IndexError, TypeError):
        return {"available": False, "error": "volume inspect 输出无法解析"}

    opts = info.get("Options") or {}
    return {
        "available": True,
        "name": info.get("Name"),
        "driver": info.get("Driver"),
        "created_at": info.get("CreatedAt"),
        "mountpoint_short": _short_source(info.get("Mountpoint")),
        "labels": sorted((info.get("Labels") or {}).keys()),
        "scope": info.get("Scope"),
        "device": opts.get("device"),
        "type": opts.get("type"),
    }


def collect_container_logs(name: str, tail: int = 200) -> dict:
    """最后 N 行日志的错误类型与最后成功启动时间。不输出日志正文。"""
    code, out, err = _run(["docker", "logs", "--tail", str(tail), name], timeout=45)
    if code != 0:
        return {"available": False, "error": scrub(err.strip())[:200]}

    combined = scrub(out)
    lines = [ln for ln in combined.splitlines() if ln.strip()]

    error_types: dict[str, int] = {}
    for ln in lines:
        for kw in ("error", "fatal", "exception", "panic", "failed", "refused"):
            if kw in ln.lower():
                error_types[kw] = error_types.get(kw, 0) + 1
                break

    last_start = None
    for ln in reversed(lines):
        if "waiting for connections" in ln.lower() or "connection accepted" in ln.lower():
            m = re.search(r"(\d{4}-\d{2}-\d{2}T[\d:.]+)", ln)
            last_start = m.group(1) if m else "present(no-ts)"
            break

    return {
        "available": True,
        "lines_scanned": len(lines),
        "error_keyword_counts": error_types,
        "last_healthy_start_hint": last_start,
    }


def collect_env_target() -> dict:
    """当前生产 Compose / .env 中 MongoDB 目标的**脱敏**结果。"""
    result = {"mongo_host": None, "mongo_port": None, "mongo_db": None,
              "host_strict": None, "mongo_required": None, "source": None}

    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        result["source"] = ".env"
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k == "MONGODB_HOST":
                result["mongo_host"] = v
            elif k == "MONGODB_PORT":
                result["mongo_port"] = v
            elif k == "MONGODB_DATABASE":
                result["mongo_db"] = v
            elif k == "MONGODB_HOST_STRICT":
                result["host_strict"] = v
            elif k == "MONGODB_REQUIRED":
                result["mongo_required"] = v

    # 环境变量优先（部署时由 compose 注入）
    for key, field in (("MONGODB_HOST", "mongo_host"),
                       ("MONGODB_PORT", "mongo_port"),
                       ("MONGODB_DATABASE", "mongo_db"),
                       ("MONGODB_HOST_STRICT", "host_strict"),
                       ("MONGODB_REQUIRED", "mongo_required")):
        v = os.getenv(key)
        if v:
            result[field] = v
            result["source"] = result["source"] or "environment"

    # 绝不含用户名/密码
    return result


def collect_dns(host: str) -> dict:
    """后端实际 DNS 解析结果与 TCP 可达性。"""
    if not host:
        return {"host": None, "resolvable": False, "reason": "未配置主机"}
    out = {"host": host, "resolvable": False, "addresses": [], "tcp_reachable": None}
    try:
        infos = socket.getaddrinfo(host, None)
        addrs = sorted({i[4][0] for i in infos})
        out["resolvable"] = True
        out["addresses"] = addrs[:5]
    except Exception as e:
        out["reason"] = f"{type(e).__name__}"
        return out

    try:
        port = int(os.getenv("MONGODB_PORT", "27017"))
    except (TypeError, ValueError):
        port = 27017
    try:
        with socket.create_connection((host, port), timeout=3):
            out["tcp_reachable"] = True
    except Exception as e:
        out["tcp_reachable"] = False
        out["tcp_reason"] = f"{type(e).__name__}"
    return out


def collect_code_version() -> dict:
    repo = Path(__file__).resolve().parent.parent
    code, out, _ = _run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    sha = out.strip() if code == 0 else None
    code2, out2, _ = _run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"])
    return {"commit": sha, "commit_short": out2.strip() if code2 == 0 else None}


# ── 结论 ────────────────────────────────────────────────────────────────────

def _volume_name(container: dict, destination: str) -> str | None:
    if not container.get("available"):
        return None
    for m in container.get("mounts") or []:
        if m.get("destination") == destination:
            return m.get("name") or m.get("source")
    return None


def build_report() -> dict:
    old = collect_container(OLD_CONTAINER)
    test = collect_container(TEST_CONTAINER)

    old_db_vol = _volume_name(old, "/data/db")
    test_db_vol = _volume_name(test, "/data/db")
    old_cfg_vol = _volume_name(old, "/data/configdb")
    test_cfg_vol = _volume_name(test, "/data/configdb")

    # 判定「是否同一份数据」：卷名相同，或两者都指向同一个匿名卷 id
    same_db = bool(old_db_vol and test_db_vol and old_db_vol == test_db_vol)
    same_cfg = bool(old_cfg_vol and test_cfg_vol and old_cfg_vol == test_cfg_vol)

    env_target = collect_env_target()

    report = {
        "status": "decision_required",
        "generated_at": datetime.now(SHANGHAI).isoformat(),
        "host": socket.gethostname(),
        "code": collect_code_version(),

        # 规格书要求的结论字段
        "old_container": OLD_CONTAINER,
        "old_data_volume": old_db_vol or OLD_VOLUME,
        "test_container": TEST_CONTAINER,
        "same_data_volume": same_db or same_cfg,
        "old_volume_started": bool(old.get("status") == "running"),
        "production_target_changed": False,   # 本脚本只读，从不改连接

        "old_container_detail": old,
        "test_container_detail": test,
        "old_volume_detail": collect_volume(old_db_vol) if old_db_vol else
                             collect_volume(OLD_VOLUME),
        "test_volume_detail": collect_volume(test_db_vol) if test_db_vol else None,
        "old_container_logs": collect_container_logs(OLD_CONTAINER),
        "production_mongo_target": env_target,
        "dns": collect_dns(env_target.get("mongo_host") or ""),

        "safety": {
            "read_only": True,
            "old_container_started_by_script": False,
            "volume_modified": False,
            "repair_executed": False,
            "secrets_scrubbed": True,
        },
        "next_step": (
            "等待用户在方案 A/B/C/D 中明确选择（规格书 §5.2）。"
            "在此之前不得启动 quant-scheduler、不得改生产连接、不得触碰旧卷。"
        ),
    }
    return report


def _resolve_output_dir(raw: str) -> Path:
    """解析报告输出目录。

    相对路径按**优先级**解析：当前工作目录 → 脚本所在仓库根 → 用户家目录。
    不能只看脚本位置：脚本可能被拷到 /tmp 临时执行（部署现场常见），
    此时 `Path(__file__).parent.parent` 会变成 `/`，去写 `/data/audit` 直接 PermissionError。
    """
    p = Path(raw)
    if p.is_absolute():
        return p

    candidates = [
        Path.cwd() / p,                                  # 用户当前目录（最直觉）
        Path(__file__).resolve().parent.parent / p,      # 仓库根
        Path.home() / p,                                 # 兜底，家目录一定可写
    ]
    for cand in candidates:
        try:
            parent = cand if cand.exists() else cand.parent
            # 找到第一个「父目录已存在且可写」的候选
            probe = parent
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            if os.access(probe, os.W_OK):
                return cand
        except OSError:
            continue
    return candidates[-1]


def scan_for_secrets(report: dict) -> list[str]:
    """对即将写出的报告做秘密扫描。返回命中列表（应为空）。"""
    blob = json.dumps(report, ensure_ascii=False, default=str)
    hits = []
    for pat in _SECRET_PATTERNS:
        for m in pat.finditer(blob):
            frag = m.group(0)
            # 报告里允许出现 MONGODB_HOST/... 这类**键名**，但不得带值
            if "=***" in frag or frag.endswith("***"):
                continue
            hits.append(scrub(frag)[:60])
    # 明确禁止的敏感词（值层面的宽松检查）
    for bad in ("mongodb://", "mysql://", "Bearer ", "password="):
        if bad in blob:
            hits.append(bad)
    return hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="MongoDB 数据归属只读审计（不改动任何容器/卷）")
    ap.add_argument("--output", default="data/audit",
                    help="报告输出目录（默认 data/audit）")
    ap.add_argument("--json", action="store_true",
                    help="只把 JSON 打到 stdout，不写文件")
    ap.add_argument("--print", dest="do_print", action="store_true",
                    help="同时打印到 stdout")
    args = ap.parse_args(argv)

    if not shutil.which("docker"):
        print("错误：未找到 docker CLI。本脚本必须在能访问 Docker 的主机上运行。",
              file=sys.stderr)
        return 2

    report = build_report()

    hits = scan_for_secrets(report)
    report["secret_scan"] = {"clean": not hits, "hits": hits[:10]}
    if hits:
        # 宁可失败也不写出可能含秘密的报告
        print(f"错误：报告未通过秘密扫描，已中止写出。命中：{hits[:5]}",
              file=sys.stderr)
        return 3

    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)

    if args.json:
        print(text)
        return 0

    out_dir = _resolve_output_dir(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S")
    out_path = out_dir / f"mongodb-provenance-{stamp}.json"

    # 原子写：临时文件 + 重命名，避免留下半个报告
    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(out_path)

    if args.do_print:
        print(text)
    else:
        print(f"审计报告已写出: {out_path}")
        print(f"  旧容器 {OLD_CONTAINER}: {report['old_container_detail'].get('status')}")
        print(f"  旧数据卷: {report['old_data_volume']}")
        print(f"  测试容器数据卷: {test_volume_of(report)}")
        print(f"  same_data_volume: {report['same_data_volume']}")
        print(f"  old_volume_started: {report['old_volume_started']}")
        print(f"  production_target_changed: {report['production_target_changed']}")
        print(f"  秘密扫描: {'clean' if not hits else hits}")
        print()
        print("状态：decision_required —— 需用户在方案 A/B/C/D 中明确选择后"
              "方可继续（规格书 §5.2）。")
    return 0


def test_volume_of(report: dict) -> str | None:
    d = report.get("test_container_detail") or {}
    for m in d.get("mounts") or []:
        if m.get("destination") == "/data/db":
            return m.get("name") or m.get("source")
    return None


if __name__ == "__main__":
    sys.exit(main())
