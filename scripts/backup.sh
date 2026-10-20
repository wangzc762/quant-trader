#!/usr/bin/env bash
# 每日数据备份（生产：192.168.2.37，由宿主机 cron 调用）
#
# 为什么要有这个脚本
# ──────────────────
# `backup_verify` 任务只「验证」备份文件，不生产备份；旧版本的这个脚本写的是
# 开发机拓扑（quant-mysql / quant-mongodb 容器名、quant_trader 库名），在生产
# 上跑不起来，也从来没有进过 crontab —— 于是 2026-09-16 之后再也没有新备份，
# 而 backup_verify 每天 02:00 记一条 skipped，没人察觉。
#
# 备份什么（按数据丢失时的恢复顺序）
# ────────────────────────────────
# 1. MySQL  home 库         实盘账户、持仓、daily_profit_loss（最不可重建）
# 2. MongoDB quant_trader   配置、选股结果、回测、用户设置
# 3. SQLite quant.db        模拟盘账户 / 信号（走 sqlite3 在线备份 API，避免拷到 WAL 中间态）
# 4. SQLite scheduler.sqlite3  调度台账 / 告警状态
# 5. config.yaml + 提交号 + .env 的键名清单
#
# 刻意**不**备份 .env 的值：里面是 LLM / 数据源密钥，备份包不该成为新的密钥副本。
# 恢复时按 env-keys.txt 重新填入即可（密钥可从各平台重新签发）。
#
# 产物
# ────
# data/backups/<YYYY-MM-DD>/quant-<STAMP>.tar.gz
# 同名 .sha256 校验文件（`cd <目录> && sha256sum -c *.sha256` 可验）
#
# data/ 已挂载进容器（/app/data），所以 BACKUP_TARGET=/app/data/backups 时，
# 02:00 的 backup_verify 能看到并**真正校验**这个包。
#
# 用法
# ────
#   bash scripts/backup.sh              # 立即备份一次
#   BACKUP_KEEP=30 bash scripts/backup.sh
#
# 定时（宿主机 crontab，见 crontab -l）：
#   30 1 * * * cd /home/wzc/code/quant-trader && bash scripts/backup.sh >> data/backups/backup.log 2>&1
set -euo pipefail
umask 077   # 备份包含账户数据，只给属主读

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

STAMP="$(date +%Y%m%d-%H%M%S)"
DAY="$(date +%F)"
DEST_ROOT="${BACKUP_DIR:-data/backups}"
KEEP="${BACKUP_KEEP:-14}"
OUT_DIR="$DEST_ROOT/$DAY"
ARCHIVE="$OUT_DIR/quant-$STAMP.tar.gz"

log() { echo "[$(date '+%F %T')] $*"; }

command -v docker >/dev/null || { log "缺少 docker"; exit 1; }
command -v tar >/dev/null || { log "缺少 tar"; exit 1; }
command -v sha256sum >/dev/null || { log "缺少 sha256sum"; exit 1; }

# .env 在 Windows 上编辑过（CRLF），直接 source 会把 \r 混进密码里 —— 表现为
# 「凭据明明对却认证失败」，所以统一去掉 \r 再读。
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1090
  . <(tr -d '\r' < .env)
  set +a
fi

MONGO_CONTAINER="${BACKUP_MONGO_CONTAINER:-quant-mongo}"
MYSQL_CONTAINER="${BACKUP_MYSQL_CONTAINER:-mysql}"
APP_CONTAINER="${BACKUP_APP_CONTAINER:-quant-backend}"
MONGO_DB="${MONGODB_DATABASE:-quant_trader}"
MONGO_AUTH_DB="${MONGODB_AUTH_SOURCE:-admin}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$OUT_DIR"

log "开始备份 → $ARCHIVE"

# ── 1/5 MySQL（实盘）───────────────────────────────────────────────────────
# 用宿主机 .env 的凭据（与后端保持一致），通过位置参数传进容器：既不让密码
# 出现在宿主机命令行里，也不依赖容器内 env —— 实测 mysql 容器的 MYSQL_PASSWORD
# 与 .env 里的现用密码并不是同一个值，用它认证会失败。
# --no-tablespaces：非 root 账号没有 PROCESS 权限，不加这条会报
#   「Access denied; you need the PROCESS privilege(s) ... dumping tablespaces」。
MYSQL_USER_="${MYSQL_USER:?MYSQL_USER 未设置}"
MYSQL_PASS_="${MYSQL_PASSWORD:?MYSQL_PASSWORD 未设置}"
MYSQL_DB_="${MYSQL_DATABASE:-home}"
if ! docker exec "$MYSQL_CONTAINER" sh -c \
    'exec mysqldump -u"$1" -p"$2" --single-transaction --no-tablespaces --databases "$3"' \
    _ "$MYSQL_USER_" "$MYSQL_PASS_" "$MYSQL_DB_" \
    > "$WORK/mysql.sql" 2> "$WORK/mysql.err"; then
  log "MySQL 备份失败："; sed 's/^/    /' "$WORK/mysql.err" >&2; exit 1
fi
[ -s "$WORK/mysql.sql" ] || { log "MySQL 备份为空，中止"; sed 's/^/    /' "$WORK/mysql.err" >&2; exit 1; }
log "  MySQL  $MYSQL_DB_ -> $(du -h "$WORK/mysql.sql" | cut -f1)"

# ── 2/5 MongoDB（配置/选股/回测）────────────────────────────────────────────
# 同理用 .env 的凭据。mongodump 的 --archive --gzip 是单文件流式归档，
# 恢复用 mongorestore --archive --gzip（不需要先解包）。
MONGO_USER_="${MONGODB_USERNAME:?MONGODB_USERNAME 未设置}"
MONGO_PASS_="${MONGODB_PASSWORD:?MONGODB_PASSWORD 未设置}"
if ! docker exec "$MONGO_CONTAINER" sh -c \
    'exec mongodump --quiet -u "$1" -p "$2" --authenticationDatabase "$3" --db "$4" --archive --gzip' \
    _ "$MONGO_USER_" "$MONGO_PASS_" "$MONGO_AUTH_DB" "$MONGO_DB" \
    > "$WORK/mongo-$MONGO_DB.archive.gz" 2> "$WORK/mongo.err"; then
  log "MongoDB 备份失败："; sed 's/^/    /' "$WORK/mongo.err" >&2; exit 1
fi
[ -s "$WORK/mongo-$MONGO_DB.archive.gz" ] || { log "MongoDB 备份为空，中止"; sed 's/^/    /' "$WORK/mongo.err" >&2; exit 1; }
log "  MongoDB  $MONGO_DB -> $(du -h "$WORK/mongo-$MONGO_DB.archive.gz" | cut -f1)"

# ── 3/5 SQLite（模拟盘 + 调度台账）──────────────────────────────────────────
# 直接 cp 可能拷到 WAL 中间态；用 sqlite3 的在线备份 API 拿一致性快照。
snapshot_sqlite() {
  local name="$1" out="$2"
  [ -f "data/$name" ] || return 0
  if docker exec "$APP_CONTAINER" python -c "
import sqlite3
src = sqlite3.connect('/app/data/$name')
dst = sqlite3.connect('/app/data/.backup-$name')
try:
    src.backup(dst)
finally:
    dst.close(); src.close()
" >/dev/null 2>&1; then
    docker cp "$APP_CONTAINER:/app/data/.backup-$name" "$out" >/dev/null 2>&1 \
      || cp -f "data/$name" "$out"
    docker exec "$APP_CONTAINER" rm -f "/app/data/.backup-$name" >/dev/null 2>&1 || true
  else
    cp -f "data/$name" "$out"
  fi
}
snapshot_sqlite quant.db "$WORK/quant.db"
snapshot_sqlite scheduler.sqlite3 "$WORK/scheduler.sqlite3"
log "  SQLite   quant.db / scheduler.sqlite3 -> $(du -ch "$WORK"/quant.db "$WORK"/scheduler.sqlite3 2>/dev/null | tail -1 | cut -f1)"

# ── 4/5 配置与口径（复现所需）───────────────────────────────────────────────
[ -f config.yaml ] && cp -f config.yaml "$WORK/config.yaml"
git rev-parse --short HEAD > "$WORK/CODE_VERSION" 2>/dev/null || echo unknown > "$WORK/CODE_VERSION"
# 只留键名，不留值 —— 备份包不承担密钥副本的职责。
grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' .env 2>/dev/null | tr -d '=' | sort > "$WORK/env-keys.txt" || true

# ── 5/5 清单 + 打包 + 校验 ─────────────────────────────────────────────────
STAMP="$STAMP" MONGO_DB="$MONGO_DB" python3 - "$WORK" <<'PY'
import hashlib, json, os, sys
from datetime import datetime

root = sys.argv[1]
files = {}
for name in sorted(os.listdir(root)):
    path = os.path.join(root, name)
    if name == "manifest.json" or not os.path.isfile(path):
        continue
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    files[name] = {"bytes": os.path.getsize(path), "sha256": digest.hexdigest()}

manifest = {
    "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    "stamp": os.environ.get("STAMP", ""),
    "mongo_db": os.environ.get("MONGO_DB", ""),
    "files": files,
}
with open(os.path.join(root, "manifest.json"), "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
PY

# 打包时排除 *.err：那是排障用的中间产物（含密码告警之类的噪声），
# 不属于备份内容，留在包里只会让人误以为备份坏了。
tar -czf "$ARCHIVE" -C "$WORK" --exclude='*.err' .
[ -s "$ARCHIVE" ] || { log "备份包为空，中止"; exit 1; }
( cd "$OUT_DIR" && sha256sum "$(basename "$ARCHIVE")" > "$(basename "$ARCHIVE").sha256" )

log "完成：$ARCHIVE（$(du -h "$ARCHIVE" | cut -f1)，$(tar -tzf "$ARCHIVE" | wc -l) 个成员）"

# 保留最近 KEEP 天。**只在本次成功后**才清理：失败时绝不动历史备份。
ls -1d "$DEST_ROOT"/*/ 2>/dev/null | sort | head -n "-$KEEP" | xargs -r rm -rf
