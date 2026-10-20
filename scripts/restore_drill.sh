#!/usr/bin/env bash
# 备份可恢复性演练（restore drill）。
#
# 为什么需要它：`backup_verify` 只能证明「包在、摘要对、时间新」，
# 证明不了「这份包还能装回去」。备份只有真正恢复过一次才算备份。
#
# 安全边界（重要）：
#   * 恢复目标永远是 `<db>_restorecheck` / `home_restorecheck` 这类临时库，
#     名字写死，绝不落到生产库；
#   * 演练结束（无论成败）都会 DROP 临时库、删掉容器内临时文件；
#   * 只读生产库（SELECT COUNT(*) 用于对照），不做任何写入；
#   * MySQL 用容器内的 MYSQL_ROOT_PASSWORD（建/删临时库需要 DDL 权限，
#     业务账号一般没有），密码只在容器内展开，不出现在宿主机命令行。
#
# 用法：
#   bash scripts/restore_drill.sh                 # 用最新备份包
#   bash scripts/restore_drill.sh path/to/x.tar.gz
#
# 建议：每月跑一次（或在大版本上线前跑），结果贴到交接记录里。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

log() { echo "[$(date '+%F %T')] $*"; }
fail() { echo "❌ $*" >&2; exit 1; }

command -v docker >/dev/null || fail "缺少 docker"

if [ -f .env ]; then
  set -a; . <(tr -d '\r' < .env); set +a
fi

MONGO_CONTAINER="${BACKUP_MONGO_CONTAINER:-quant-mongo}"
MYSQL_CONTAINER="${BACKUP_MYSQL_CONTAINER:-mysql}"
APP_CONTAINER="${BACKUP_APP_CONTAINER:-quant-backend}"
MONGO_DB="${MONGODB_DATABASE:-quant_trader}"
MONGO_AUTH_DB="${MONGODB_AUTH_SOURCE:-admin}"
MONGO_SCRATCH="${MONGO_DB}_restorecheck"
MYSQL_DB="${MYSQL_DATABASE:-home}"
MYSQL_SCRATCH="${MYSQL_DB}_restorecheck"

ARCHIVE="${1:-$(ls -t data/backups/*/quant-*.tar.gz 2>/dev/null | head -1)}"
[ -n "$ARCHIVE" ] && [ -f "$ARCHIVE" ] || fail "找不到备份包（先跑 scripts/backup.sh）"

WORK="$(mktemp -d)"
cleanup() {
  rm -rf "$WORK"
  # 容器内临时文件 + 临时库：失败路径也要清干净，避免留垃圾库
  docker exec "$MYSQL_CONTAINER" rm -f /tmp/restore-drill.sql >/dev/null 2>&1 || true
  docker exec "$MONGO_CONTAINER" rm -f /tmp/restore-drill.archive.gz >/dev/null 2>&1 || true
  docker exec "$MYSQL_CONTAINER" sh -c \
    'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -e "DROP DATABASE IF EXISTS \`'"$MYSQL_SCRATCH"'\`"' \
    >/dev/null 2>&1 || true
  docker exec "$MONGO_CONTAINER" sh -c \
    'exec mongosh --quiet -u "$1" -p "$2" --authenticationDatabase "$3" --eval "db.getSiblingDB(\"'"$MONGO_SCRATCH"'\").dropDatabase()"' \
    _ "$MONGODB_USERNAME" "$MONGODB_PASSWORD" "$MONGO_AUTH_DB" >/dev/null 2>&1 || true
}
trap cleanup EXIT

log "演练备份包：$ARCHIVE（$(du -h "$ARCHIVE" | cut -f1)）"
tar -xzf "$ARCHIVE" -C "$WORK"
ls "$WORK" >/dev/null

RC=0

# ── 1/3 SQLite：能打开 + 完整性检查 + 关键表行数 ──────────────────────────
if [ -f "$WORK/quant.db" ]; then
  out=$(python3 - "$WORK/quant.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
ok = db.execute("PRAGMA integrity_check").fetchone()[0]
names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
required = {"signals", "positions", "nav_records", "account"}
missing = sorted(required - names)
def count(t):
    try:
        return db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    except Exception:
        return -1
print(f"{ok}|{count('signals')}|{count('nav_records')}|{','.join(missing)}")
PY
) || RC=1
  integrity="${out%%|*}"
  rest="${out#*|}"; signals="${rest%%|*}"; rest="${rest#*|}"
  navs="${rest%%|*}"; missing="${rest#*|}"
  if [ "$integrity" = "ok" ] && [ "${signals:-0}" -gt 0 ] && [ -z "$missing" ]; then
    log "  SQLite   integrity=$integrity signals=$signals nav_records=$navs ✓"
  else
    log "  SQLite   integrity=$integrity signals=$signals 缺失表=${missing:-无} ✗"; RC=1
  fi
else
  log "  SQLite   备份包里没有 quant.db ✗"; RC=1
fi

# ── 2/3 MongoDB：恢复到临时库并对照集合数/文档数 ──────────────────────────
if [ -f "$WORK/mongo-$MONGO_DB.archive.gz" ]; then
  docker cp "$WORK/mongo-$MONGO_DB.archive.gz" "$MONGO_CONTAINER:/tmp/restore-drill.archive.gz" >/dev/null
  if docker exec "$MONGO_CONTAINER" sh -c \
      'exec mongorestore --quiet --drop -u "$1" -p "$2" --authenticationDatabase "$3" \
       --nsFrom "'"$MONGO_DB"'.*" --nsTo "'"$MONGO_SCRATCH"'.*" \
       --archive=/tmp/restore-drill.archive.gz --gzip' \
      _ "$MONGODB_USERNAME" "$MONGODB_PASSWORD" "$MONGO_AUTH_DB" 2>"$WORK/mongo-restore.err"; then
    read -r live_cols re_cols live_bars re_bars < <(docker exec "$MONGO_CONTAINER" sh -c \
      'exec mongosh --quiet -u "$1" -p "$2" --authenticationDatabase "$3" --eval "
const a=db.getSiblingDB(\"'$MONGO_DB'\"); const b=db.getSiblingDB(\"'$MONGO_SCRATCH'\");
print(a.getCollectionNames().length+\" \"+b.getCollectionNames().length+\" \"+
      a.getCollection(\"daily_bars\").countDocuments()+\" \"+b.getCollection(\"daily_bars\").countDocuments());"' \
      _ "$MONGODB_USERNAME" "$MONGODB_PASSWORD" "$MONGO_AUTH_DB" 2>/dev/null || true)
    if [ -n "${re_bars:-}" ] && [ "${re_cols:-0}" -ge "${live_cols:-1}" ]; then
      log "  MongoDB  collections live=$live_cols restored=$re_cols，daily_bars live=$live_bars restored=$re_bars ✓"
    else
      log "  MongoDB  collections live=${live_cols:-?} restored=${re_cols:-?} ✗"; RC=1
    fi
  else
    log "  MongoDB  恢复失败 ✗"; sed 's/^/    /' "$WORK/mongo-restore.err" >&2; RC=1
  fi
else
  log "  MongoDB  备份包里没有 mongo-$MONGO_DB.archive.gz ✗"; RC=1
fi

# ── 3/3 MySQL：改用临时库名恢复（绝不覆盖生产库）────────────────────────────
if [ -f "$WORK/mysql.sql" ]; then
  # 把 dump 里的生产库名整体换成临时库名；替换不干净就不执行（防止误写生产）。
  sed "s/\`$MYSQL_DB\`/\`$MYSQL_SCRATCH\`/g" "$WORK/mysql.sql" > "$WORK/mysql-restore.sql"
  if grep -q "\`$MYSQL_DB\`" "$WORK/mysql-restore.sql"; then
    log "  MySQL    库名替换不干净，拒绝执行 ✗"; RC=1
  else
    docker cp "$WORK/mysql-restore.sql" "$MYSQL_CONTAINER:/tmp/restore-drill.sql" >/dev/null
    if docker exec "$MYSQL_CONTAINER" sh -c \
        'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4 < /tmp/restore-drill.sql' \
        2>"$WORK/mysql-restore.err"; then
      read -r live_t re_t live_rows re_rows < <(docker exec "$MYSQL_CONTAINER" sh -c \
        'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -N -e "
SELECT (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=\"'$MYSQL_DB'\") ,
       (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=\"'$MYSQL_SCRATCH'\") ,
       (SELECT COUNT(*) FROM \`'$MYSQL_DB'\`.\`daily_profit_loss\`) ,
       (SELECT COUNT(*) FROM \`'$MYSQL_SCRATCH'\`.\`daily_profit_loss\`);"' 2>/dev/null || true)
      if [ -n "${re_t:-}" ] && [ "${re_t:-0}" -eq "${live_t:-1}" ]; then
        log "  MySQL    tables live=$live_t restored=$re_t，daily_profit_loss live=$live_rows restored=$re_rows ✓"
      else
        log "  MySQL    tables live=${live_t:-?} restored=${re_t:-?} ✗"; RC=1
      fi
    else
      log "  MySQL    恢复失败 ✗"; sed 's/^/    /' "$WORK/mysql-restore.err" >&2; RC=1
    fi
  fi
else
  log "  MySQL    备份包里没有 mysql.sql ✗"; RC=1
fi

# ── 告警接线：演练失败必须有人看得见 ────────────────────────────────────────
# cron 的日志没人会主动看，所以走系统自己的告警通道（告警中心 + 邮件）。
# key 固定、成功后 resolve，靠 alerts 的上升沿语义避免反复轰炸。
notify_alert() {
  local action="$1" title="$2" detail="$3"
  docker exec -i -w /app "$APP_CONTAINER" python - "$action" "$title" "$detail" <<'PY' >/dev/null 2>&1 || true
import sys
from backend import alerts as a

action, title, detail = sys.argv[1], sys.argv[2], sys.argv[3]
if action == "resolve":
    a.resolve(["backup:restore_drill:failed"])
else:
    a.emit([a.Alert(key="backup:restore_drill:failed", severity=a.SEV_CRITICAL,
                    title=title, detail=detail)])
PY
}

if [ "$RC" -eq 0 ]; then
  log "演练通过：这份备份可以恢复到临时库（已自动删除临时库）。"
  notify_alert resolve "" ""
else
  log "演练失败：备份包不可用或与生产数据不符，请立即排查。"
  notify_alert emit "恢复演练失败：备份可能不可恢复" \
    "备份包 $ARCHIVE 未能完整恢复到临时库，请立即排查（见 data/backups/restore_drill.log）。"
fi
exit "$RC"
