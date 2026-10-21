#!/usr/bin/env bash
# 宿主侧看门狗：检查「该发生的事」有没有真的发生。
#
# 为什么不在容器里跑：进程内的告警循环只能发现「自己还活着」时的问题。
# 调度线程停摆、领导租约卡住这类故障，/health 全绿、页面正常、告警一条没有 ——
# 只有容器外的人定时看一眼才抓得住。2026-10 因此漏过两次（选股零候选 5 个
# 交易日、备份停跑 34 天）。
#
# 由宿主 cron 每 20 分钟调一次（见 crontab 安装说明）：
#   */20 8-17 * * 1-5  bash scripts/watchdog.sh
#
# 三条路径，按「谁能干活」依次降级：
#   1. quant-backend 活着 → docker exec 进去跑（首选：共享台账与配置缓存）；
#   2. 只剩 quant-scheduler → 换成它（同一镜像、同一份挂载）；
#   3. 两个都没起来 → 用镜像起一个一次性容器跑。
#      这一条是必须的：两个应用容器同时挂掉正是最需要告警的时刻，
#      而老版本到这里只写一行日志就退出，等于静默。
#      注意必须显式 `-e TZ=Asia/Shanghai`：镜像里 /etc/localtime 是 UTC，
#      缺 TZ 时 environment 探针会（正确地）判失败。数据库网络也要接上，
#      否则 mysql/mongodb 探针失败会发出与实际无关的告警。
#
# 退出码：0 正常（无论有没有告警）；非 0 只表示脚本自身出问题。
set -u

cd "$(dirname "$0")/.." || exit 0
LOG="data/watchdog.log"
mkdir -p data
ts() { date '+%F %T'; }

IMAGE="quant-trader-quant-scheduler:latest"

run_via_container() {
  local target="$1"
  docker exec -w /app "$target" python -m backend.watchdog --check 2>&1
}

# 一次性容器：create → 接网络 → start -a（`docker run` 只允许一个 --network）
run_oneoff() {
  local cid
  cid=$(docker create --rm --env-file .env -e TZ=Asia/Shanghai -e APP_LOG_DIR=/tmp \
      --dns 223.5.5.5 --dns 114.114.114.114 \
      -v "$PWD/backend:/app/backend:ro" \
      -v "$PWD/config.yaml:/app/config/config.yaml:ro" \
      -v "$PWD/data:/app/data" \
      -w /app "$IMAGE" python -m backend.watchdog --check 2>&1) || return 1
  if ! echo "$cid" | grep -qE '^[0-9a-f]{12,64}$'; then
    echo "$cid"
    return 1
  fi
  local net
  for net in mysql_default mongodb_default quant-net; do
    docker network connect "$net" "$cid" >/dev/null 2>&1 || true
  done
  docker start -a "$cid" 2>&1
}

if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx quant-backend; then
  OUT=$(run_via_container quant-backend)
  RC=$?
  echo "$(ts) [quant-backend] $OUT" >> "$LOG"
elif docker ps --format '{{.Names}}' 2>/dev/null | grep -qx quant-scheduler; then
  OUT=$(run_via_container quant-scheduler)
  RC=$?
  echo "$(ts) [quant-scheduler] $OUT" >> "$LOG"
else
  echo "$(ts) 看门狗：两个应用容器都没在运行，改用一次性容器检查" >> "$LOG"
  OUT=$(run_oneoff)
  RC=$?
  echo "$(ts) [one-off] $OUT" >> "$LOG"
fi

if [ "$RC" -ne 0 ]; then
  echo "$(ts) 看门狗自身退出码 $RC（检查没能完成，不代表系统正常）" >> "$LOG"
fi
exit 0
