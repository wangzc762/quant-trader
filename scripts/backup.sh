#!/usr/bin/env bash
# 每日数据备份：MySQL(实盘) + MongoDB(配置/回测/日志) + SQLite(模拟盘) + 裁判模型
# 用法: bash scripts/backup.sh   （在项目根目录执行；Git Bash / WSL 均可）
# 定时: Windows 任务计划程序每日运行，或 WSL crontab
set -euo pipefail

cd "$(dirname "$0")/.."
STAMP=$(date +%Y-%m-%d)
DEST="backups/$STAMP"
KEEP=14   # 保留最近 N 份

mkdir -p "$DEST"

echo "[1/4] MySQL (home 库) ..."
docker exec quant-mysql mysqldump -uroot -proot --single-transaction home > "$DEST/mysql_home.sql"

echo "[2/4] MongoDB (quant_trader 库) ..."
docker exec quant-mongodb mongodump --quiet -u root -p example \
  --authenticationDatabase admin --db quant_trader --archive > "$DEST/mongo_quant_trader.archive"

echo "[3/4] SQLite + 裁判模型 ..."
cp data/quant.db "$DEST/quant.db"
[ -f data/umpire_model.joblib ] && cp data/umpire_model.joblib "$DEST/" || true

echo "[4/4] 清理超过 $KEEP 份的旧备份 ..."
ls -1d backups/*/ 2>/dev/null | sort | head -n -$KEEP | xargs -r rm -rf

echo "备份完成 → $DEST"
ls -lh "$DEST"
