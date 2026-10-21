#!/usr/bin/env bash
# 把生产密钥加密归档（`.env` + `config.yaml`）。
#
# 为什么需要：`.env` 里的 LLM / Tushare / SMTP 授权码 / Mongo / MySQL 密码
# 只有这一份，机器重建或误删就全丢；而明文绝不能进 git、进镜像、进普通备份。
# 归档本身可以随便放（甚至拷到云盘），没有口令打不开。
#
# 用法：
#   bash scripts/escrow_secrets.sh                     # 交互输入口令
#   ESCROW_PASSPHRASE='...' bash scripts/escrow_secrets.sh
#   ESCROW_PASS_FILE=~/.secrets/pw bash scripts/escrow_secrets.sh   # 从文件读（无人值守）
#   ESCROW_DIR=/mnt/usb/secrets bash scripts/escrow_secrets.sh
#
# 口令不会落盘、不会出现在命令行参数里（openssl 走 stdin）。恢复见
# BACKUP_AND_RECOVERY.md 第 9 节。
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
ENV_FILE="$REPO/.env"
DEST="${ESCROW_DIR:-/home/wzc/backups/secrets}"
PASS="${ESCROW_PASSPHRASE:-}"
PASS_FILE="${ESCROW_PASS_FILE:-}"

[ -f "$ENV_FILE" ] || { echo "找不到 $ENV_FILE" >&2; exit 2; }

if [ -n "$PASS_FILE" ]; then
  [ -f "$PASS_FILE" ] || { echo "找不到口令文件 $PASS_FILE" >&2; exit 2; }
  PASS="$(cat "$PASS_FILE")"
fi

if [ -z "$PASS" ]; then
  read -rsp "口令（不回显，至少 16 位）: " PASS
  echo
  read -rsp "再输一次: " PASS2
  echo
  [ "$PASS" = "$PASS2" ] || { echo "两次输入不一致" >&2; exit 2; }
fi
[ ${#PASS} -ge 16 ] || { echo "口令太短：至少 16 位（建议 32 位随机串）" >&2; exit 2; }

mkdir -p "$DEST"
chmod 700 "$DEST" 2>/dev/null || true

STAMP="$(date +%Y%m%d-%H%M%S)"
ARCHIVE="$DEST/quant-secrets-$STAMP.tar.gz.enc"

FILES=(".env")
[ -f "$REPO/config.yaml" ] && FILES+=("config.yaml")

# 口令走环境变量交给 openssl（-pass env:）：既不进 argv（ps 看不到），
# 也不和管道里的数据抢 stdin（用 -pass stdin 会把 tar 流的头几个字节
# 当成口令读掉，加密出一个永远解不开的包 —— 踩过）。
ESCROW_PW="$PASS" tar -czf - -C "$REPO" "${FILES[@]}" \
  | ESCROW_PW="$PASS" openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:ESCROW_PW -out "$ARCHIVE"
chmod 600 "$ARCHIVE"

# 立刻验证一次：解出来必须和原文件逐字节一致，否则这个归档等于没有
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
ESCROW_PW="$PASS" openssl enc -d -aes-256-cbc -pbkdf2 -pass env:ESCROW_PW \
  -in "$ARCHIVE" | tar -xzf - -C "$TMP"
if ! cmp -s "$ENV_FILE" "$TMP/.env"; then
  echo "校验失败：解出来的 .env 与原文件不一致，归档不可用" >&2
  exit 1
fi

echo "已加密归档: $ARCHIVE"
echo "大小: $(du -h "$ARCHIVE" | cut -f1)"
echo "sha256: $(sha256sum "$ARCHIVE" | cut -d' ' -f1)"
echo "校验: 解包后的 .env 与原文件逐字节一致"
echo
if [ -n "$PASS_FILE" ]; then
  echo "ℹ️  口令来自文件 $PASS_FILE —— 请确认它本身在密码管理器/离线介质里也有一份。"
else
  echo "⚠️  口令没有存在任何地方，请立刻存进密码管理器。丢了口令这个归档就打不开。"
fi
